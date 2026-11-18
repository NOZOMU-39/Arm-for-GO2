# -*- coding: utf-8 -*-
"""设备适配层：把 can_bridge 的 chardev 库包装成「带时间戳的收发」。

纪律：本层只做 I/O，不做解析、不做调度。

**设备路径（2026-11-18 P0）**：不写死某一块 USBCAN。`--device` 不传或传 `auto`
时扫描 `/dev/pcanusb*`，按**名字**排序；只有**唯一**一块才自动采用，0 块或多块
都直接报错、要求显式 `--device`——多块适配器的 `pcanusbN` 编号并不固定，替
调用方猜一条总线就是「静默选错」。扫描只发生在 `open()` 里，import 本模块不会
碰文件系统，没有设备的机器上也能被导入和单测。

**独占性（2026-11-15 实测纠正）**：chardev **不保证**一个进程独占——旧栈和本框架
可以同时打开同一块 USBCAN，两边互相抢总线，表现是**每一台都大量丢帧**、AIMD 一路
退到 0.2 地板。所以这里自己加两道闸：
  1. `flock` 锁文件：挡「本框架自己起第二份」（runner / node 同时跑）；
  2. 扫 `/proc/*/fd`：挡「别的进程（含旧栈 arm-motion）已经打开同一设备」。
失败即关闭：打不开就报错退出，不带着别人跑。

时间戳口径：接收时刻用 CLOCK_MONOTONIC 纳秒（time.monotonic_ns），与 IMU 的
t_rx_ns 同一时基，便于两类数据事后对齐。驱动 dwTime 是毫秒计数、基准待标定，
暂不参与（见 AGENTS.md 的待办）。

注意：`can_bridge.pcan_chardev` 依赖 Linux 的 fcntl，因此这里**延迟导入**，
让本模块与其上层（调度、状态、录制）在 Windows 上也能被导入和单测。
"""
from __future__ import annotations

import glob
import os
import time

#: chardev 的扫描口径；与上层 bus.py 同一套（bus.py 依赖本模块，故此处独立定义）。
DEVICE_GLOBS = ("/dev/pcanusb*",)

#: `--device` 的自动发现取值；None / 空串等价于它。
AUTO_DEVICE = "auto"

LOCK_DIR = "/tmp"


def discover_devices() -> list[str]:
    """扫描 DEVICE_GLOBS，返回按路径名排序的设备列表（可能为空）。

    不抛异常、不打开设备：机器上没有匹配设备时返回 []，由调用方决定怎么报；
    import 本模块不会触发扫描，也不会因为没有设备而崩溃。
    """
    seen: list[str] = []
    for pat in DEVICE_GLOBS:
        for path in sorted(glob.glob(pat)):
            if path not in seen:
                seen.append(path)
    return seen


def resolve_device(dev_path: str | None = None) -> str:
    """把 `--device` 的取值解析成一条**具体**设备路径。

    - 显式路径：原样返回（是否存在、是否被占用交给 open() 报错，这里不改写用户意图）；
    - None / "" / "auto"：扫描 DEVICE_GLOBS 并按名字排序，只接受**唯一**一块：
      0 块 → RuntimeError（提示查驱动/接线或显式 --device），
      多块 → RuntimeError 并列出全部候选（单总线内核不替调用方猜，避免静默选错）。
    """
    if dev_path is not None:
        explicit = dev_path.strip()
        if explicit and explicit.lower() != AUTO_DEVICE:
            return explicit
    found = discover_devices()
    if not found:
        raise RuntimeError(
            "未发现 CAN 设备：扫描 " + "、".join(DEVICE_GLOBS) + " 为空。"
            "先确认 PCAN chardev 驱动已加载、USB-CAN 已插好；"
            "或用 --device 显式指定设备路径（并用 fuser 确认没有别的进程占用）。")
    if len(found) > 1:
        raise RuntimeError(
            f"发现 {len(found)} 条 CAN 设备（{', '.join(found)}），单总线内核不自动选择；"
            "请用 --device 显式指定其中一条。")
    return found[0]


def _lock_path(dev_path: str) -> str:
    return os.path.join(LOCK_DIR, "arm_communication_" + dev_path.strip("/").replace("/", "_") + ".lock")


def _foreign_holders(dev_path: str) -> list[int]:
    """扫 /proc，找出**除自己以外**打开着这个设备的进程。"""
    mine = os.getpid()
    holders = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == mine:
            continue
        fd_dir = f"/proc/{pid}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"{fd_dir}/{fd}") == dev_path:
                    holders.append(int(pid))
                    break
            except OSError:
                continue
    return sorted(holders)


class CanDevice:
    """chardev 设备；所有方法都不阻塞调用方超过 timeout。

    `dev_path` 留空 / 传 "auto" 时在 open() 里按 resolve_device() 自动发现；
    构造对象与 import 都不会碰文件系统。
    """

    def __init__(self, dev_path: str | None = None, baud: int | None = None):
        self.dev_path = dev_path
        self._baud = baud
        self._impl = None
        self._lock_fd = None
        self.tx_count = 0
        self.rx_count = 0

    def open(self) -> None:
        # 先解析设备路径（可能是 auto）再碰驱动：没设备/多块时给的是本层的清楚报错，
        # 而不是 fcntl 或 chardev 的间接失败。
        self.dev_path = resolve_device(self.dev_path)

        import fcntl

        from can_bridge.pcan_chardev import PCAN_BAUD_1M, PcanChardev  # Linux-only

        # 闸 1：本框架自己的第二份实例
        self._lock_fd = os.open(_lock_path(self.dev_path), os.O_CREAT | os.O_RDWR, 0o666)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self._lock_fd)
            self._lock_fd = None
            raise RuntimeError(
                f"另一个 arm_communication 进程已占用 {self.dev_path}（锁文件 {_lock_path(self.dev_path)}）；"
                "先停掉它再起本进程") from None

        # 闸 2：别的进程（典型是旧栈 arm-motion 的 can_bridge）已经打开同一设备
        holders = _foreign_holders(self.dev_path)
        if holders:
            os.close(self._lock_fd)
            self._lock_fd = None
            raise RuntimeError(
                f"{self.dev_path} 已被 pid {holders} 打开（多半是旧栈 arm-motion）；"
                "chardev 不互斥，两边同时跑会互相抢总线。先 systemctl stop arm-motion 再起本进程")

        baud = self._baud if self._baud is not None else PCAN_BAUD_1M
        self._impl = PcanChardev(self.dev_path, baud)
        self._impl.open()

    def close(self) -> None:
        if self._impl is not None:
            self._impl.close()
            self._impl = None
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)
            finally:
                self._lock_fd = None

    def __enter__(self) -> "CanDevice":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def send(self, can_id: int, data: bytes) -> int:
        """发送一帧；返回发送时刻（monotonic ns）。"""
        if self._impl is None:
            raise RuntimeError("设备未打开")
        self._impl.send(can_id, data)
        self.tx_count += 1
        return time.monotonic_ns()

    def recv(self, timeout: float = 0.0):
        """收一帧 → (can_id, data, t_ns)；无帧返回 None。"""
        if self._impl is None:
            raise RuntimeError("设备未打开")
        got = self._impl.recv(timeout=timeout)
        if got is None:
            return None
        t_ns = time.monotonic_ns()
        self.rx_count += 1
        return got[0], got[1], t_ns

    def drain(self, limit: int = 256) -> list:
        """非阻塞抽干接收队列，返回 [(can_id, data, t_ns), ...]。"""
        out = []
        for _ in range(limit):
            got = self.recv(timeout=0.0)
            if got is None:
                break
            out.append(got)
        return out
