# -*- coding: utf-8 -*-
"""设备适配层：把 can_bridge 的 chardev 库包装成「带时间戳的收发」。

纪律：本层只做 I/O，不做解析、不做调度。

**独占性（2026-11-15 实测纠正）**：chardev **不保证**一个进程独占——旧栈和本框架
可以同时打开 /dev/pcanusb32，两边互相抢总线，表现是**每一台都大量丢帧**、AIMD 一路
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

import os
import time

DEFAULT_DEVICE = "/dev/pcanusb32"
LOCK_DIR = "/tmp"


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
    """chardev 设备；所有方法都不阻塞调用方超过 timeout。"""

    def __init__(self, dev_path: str = DEFAULT_DEVICE, baud: int | None = None):
        self.dev_path = dev_path
        self._baud = baud
        self._impl = None
        self._lock_fd = None
        self.tx_count = 0
        self.rx_count = 0

    def open(self) -> None:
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
