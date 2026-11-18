# -*- coding: utf-8 -*-
"""多总线池：发现、打开、热插拔、并发收发。

设计纪律（2026-11-17 用户定）：
- **不把电机绑定到某个 USB-CAN**。电机只按协议 ID 说话，落在哪条总线由发现结果决定；
- 总线的数量与路径都靠扫描得到，拔掉/插上都应自动收敛；
- 本层只做 I/O 与设备生命周期，不做调度、不做解析。

扫描口径：chardev（当前部署）只认 /dev/pcanusb* 的 usb 名字。旧别名会让驱动
判成“重复打开”并扰动同一条总线（实测把某台电机的 AIMD 一路退到 0.2），一律不扫。
socketcan 的 canN 走另一条实现，留接口不在此实现（README 已记）。

2026-11-18 P0（总线/探针）：
- **瞬时 EAGAIN 不摘总线**：有限重试后丢这一帧并计数；总线继续用，交给逐台 AIMD 退让。
- **bus-off/设备故障才摘除并闩锁**：stats()["bus_off"] 可见；冷却后 rescan() 才重试打开。
- **自收判别**：用一条**只读协议查询** canary（0x9C 读数查询，发往一个未登记/未占用的
  地址）探测该总线是否回灌 TX。canary 的 CAN ID 与载荷由设备/协议层（DeviceAdapter）给出，
  本层不造帧、不认识命令字；确认回灌后，只丢弃与近期 TX **逐字节相同**的接收帧，每条 TX
  至多抵一条回声；真实回复即使碰巧与查询同字节，也会因为 TX 已被回声消费而留下。
  判别与过滤都不依赖具体电机 ID，也不影响未确认自收的总线（避免把真实同字节回复误杀）。
"""
from __future__ import annotations

import errno
import glob
import select
import time
from collections import deque

from .device import CanDevice

# 2026-11-17：只认 chardev 的 usb 名字；同一批硬件的旧别名不扫，避免驱动把
# 同一条总线判成“重复打开”并扰动它。总线路径靠扫描得到，不写死。
DEVICE_GLOBS = ("/dev/pcanusb*",)

#: 可重试的瞬态 errno：写队列满/被信号打断，不代表总线坏了。
TRANSIENT_ERRNOS = frozenset({
    errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR, errno.ENOBUFS,
})


class BusTransientError(OSError):
    """单帧瞬时失败（典型 EAGAIN）：总线仍在，调用方丢这一帧继续。"""


class BusFaultError(OSError):
    """总线故障（bus-off/设备消失）：总线已被摘除并 latch，调用方只能改道。"""


def discover_devices() -> list[str]:
    seen: list[str] = []
    for pat in DEVICE_GLOBS:
        for p in sorted(glob.glob(pat)):
            if p not in seen:
                seen.append(p)
    return seen


class BusPool:
    """一组 CAN 设备；按路径索引，自动处理增减。"""

    #: 自收回声与 TX 的最大匹配年龄。探针一批 ID 时，最早一帧的 echo 可能在
    #: ~80 ms 后才被抽到，所以窗口必须覆盖整批探测；每条 TX 只抵一条回声，不会无限误杀。
    ECHO_WINDOW_S = 0.25
    #: EAGAIN 的立即重试次数与间隔；仍失败则丢这一帧（计数，不摘总线）。
    TX_RETRY = 2
    TX_RETRY_DELAY_S = 0.0005

    def __init__(self, devices: list[str] | None = None):
        self.devices = list(devices) if devices else []
        self._devs: dict[str, CanDevice] = {}
        self._down: dict[str, str] = {}
        # 显式给了路径就不再 glob；只有 set_devices(None)/空列表才回到自动扫描。
        self._auto = not self.devices
        self.tx_total = 0
        self.rx_total = 0

        # ---- 自收判别（2026-11-18） ------------------------------------
        # path -> True/False/None；True 才启用逐字节回显过滤。
        self._echo: dict[str, bool | None] = {}
        # path -> deque[[t_ns, can_id, data, 已被回声消费]]
        self._recent_tx: dict[str, deque] = {}
        self.echo_dropped_total = 0
        self._echo_dropped_by_bus: dict[str, int] = {}
        # 检测 canary 时读到的非 canary 帧，留给下一次 collect()，不丢。
        self._epoch_rx: list[tuple[str, int, bytes, int]] = []

        # ---- 错误分类与可见计数（2026-11-18） --------------------------
        self.eagain_total = 0
        self._eagain_by_bus: dict[str, int] = {}
        self.tx_dropped_total = 0
        self._tx_dropped_by_bus: dict[str, int] = {}
        # path -> {"reason", "since", "count"}；latch 只有成功重开或显式 clear 才清。
        self._bus_off: dict[str, dict] = {}
        self.bus_off_events = 0
        #: bus-off 后多久才允许 rescan 重开，避免一坏就以 5 s 节奏反复打开。
        self.bus_off_cooldown_s = 5.0

    # ---- 生命周期 -------------------------------------------------------
    def _open_path(self, path: str) -> None:
        d = CanDevice(path)
        d.open()
        self._devs[path] = d
        self._down.pop(path, None)
        # 重开后的总线必须重新判别自收；旧 ring 也已失效。
        self._echo.pop(path, None)
        self._recent_tx.pop(path, None)
        self._bus_off.pop(path, None)

    def open_all(self) -> dict[str, str]:
        """打开扫描到的（或指定的）设备；返回 {path: 错误}。"""
        if not self.devices:
            self.devices = discover_devices()
        for p in self.devices:
            if p in self._devs:
                continue
            rec = self._bus_off.get(p)
            if rec is not None and (time.monotonic() - rec["since"]) < self.bus_off_cooldown_s:
                continue
            try:
                self._open_path(p)
            except Exception as exc:  # 单条总线失败不拖垮其它总线
                self._down[p] = f"{type(exc).__name__}: {exc}"
        return dict(self._down)

    def rescan(self) -> tuple[list[str], list[str]]:
        """对齐设备清单：返回 (新打开, 已消失)。不抛异常。"""
        now = discover_devices() if (not self.devices or self._auto) else list(self.devices)
        opened: list[str] = []
        removed: list[str] = []
        for p in list(self._devs):
            if now and p not in now:
                try:
                    self._devs[p].close()
                except Exception:
                    pass
                del self._devs[p]
                removed.append(p)
                self._down[p] = "设备已移除"
                self._recent_tx.pop(p, None)
        for p in now:
            if p in self._devs:
                continue
            rec = self._bus_off.get(p)
            if rec is not None and (time.monotonic() - rec["since"]) < self.bus_off_cooldown_s:
                continue
            try:
                self._open_path(p)
                opened.append(p)
            except Exception as exc:
                self._down[p] = f"{type(exc).__name__}: {exc}"
        return opened, removed

    def set_devices(self, devices: list[str] | None) -> None:
        self._auto = not devices
        self.devices = list(devices) if devices else []

    def close(self) -> None:
        for d in self._devs.values():
            try:
                d.close()
            except Exception:
                pass
        self._devs.clear()
        self._recent_tx.clear()

    # ---- I/O -----------------------------------------------------------
    def paths(self) -> list[str]:
        return sorted(self._devs)

    def down(self) -> dict[str, str]:
        return dict(self._down)

    def bus_off(self) -> dict[str, dict]:
        return {p: dict(v) for p, v in self._bus_off.items()}

    def clear_bus_off(self, path: str | None = None) -> None:
        """人工清除 latch（正常情况下成功重开会自动清）。"""
        if path is None:
            self._bus_off.clear()
        else:
            self._bus_off.pop(path, None)

    # ---- 瞬时/故障分类 --------------------------------------------------
    @staticmethod
    def _errno_of(exc: BaseException) -> int | None:
        e = getattr(exc, "errno", None)
        return e if isinstance(e, int) else None

    @classmethod
    def _is_transient(cls, exc: BaseException) -> bool:
        return cls._errno_of(exc) in TRANSIENT_ERRNOS

    def _note_eagain(self, path: str | None) -> None:
        self.eagain_total += 1
        if path:
            self._eagain_by_bus[path] = self._eagain_by_bus.get(path, 0) + 1

    def _latch(self, path: str, exc: BaseException) -> None:
        """摘除总线并闩锁；只能由 rescan 重开或人工 clear。"""
        d = self._devs.pop(path, None)
        if d is not None:
            try:
                d.close()
            except Exception:
                pass
        reason = f"{type(exc).__name__}: {exc}"
        prev = self._bus_off.get(path)
        self._bus_off[path] = {
            "reason": reason,
            "since": time.monotonic(),
            "count": (int(prev.get("count", 0)) + 1) if prev else 1,
        }
        self.bus_off_events += 1
        self._down[path] = "bus_off: " + reason
        self._recent_tx.pop(path, None)
        self._echo.pop(path, None)

    # ---- 发送 -----------------------------------------------------------
    def send(self, path: str, can_id: int, data: bytes) -> int:
        rec = self._bus_off.get(path)
        if rec is not None:
            raise BusFaultError(
                f"{path} bus-off 闩锁中（{rec.get('reason')}）；rescan 冷却后重试")
        d = self._devs.get(path)
        if d is None:
            raise BusFaultError(f"{path} 不可用：{self._down.get(path, '未打开')}")
        payload = bytes(data)
        attempt = 0
        while True:
            try:
                t = d.send(can_id, payload)
            except OSError as exc:
                if self._is_transient(exc):
                    self._note_eagain(path)
                    if attempt < self.TX_RETRY:
                        attempt += 1
                        time.sleep(self.TX_RETRY_DELAY_S)
                        continue
                    # 退避后仍满：只丢这一帧。绝不因为一次 EAGAIN 摘整条总线。
                    self.tx_dropped_total += 1
                    self._tx_dropped_by_bus[path] = \
                        self._tx_dropped_by_bus.get(path, 0) + 1
                    raise BusTransientError(
                        f"{path} 瞬时发送失败（{exc}），丢 1 帧") from exc
                self._latch(path, exc)
                raise BusFaultError(f"{path} 总线故障：{exc}") from exc
            except Exception as exc:      # 设备已关闭等非 errno 错误：fail-closed
                self._latch(path, exc)
                raise BusFaultError(f"{path} 发送失败：{exc}") from exc
            self.tx_total += 1
            self._remember_tx(path, can_id, payload, t)
            return t

    # ---- 接收 -----------------------------------------------------------
    def collect(self, timeout: float = 0.0) -> list[tuple[str, int, bytes, int]]:
        """收一轮，返回 [(bus_path, can_id, data, t_ns), ...]。"""
        out = self._epoch_rx
        self._epoch_rx = []
        if not self._devs:
            return out
        fds = {p: d._impl.fd for p, d in self._devs.items() if d._impl is not None}
        if not fds:
            return out
        try:
            ready, _, _ = select.select(list(fds.values()), [], [], timeout)
        except OSError as exc:
            if self._is_transient(exc):
                self._note_eagain(None)
                ready = []
            else:
                for p in list(self._devs):
                    self._latch(p, exc)
                return out
        rev = {fd: p for p, fd in fds.items()}
        for fd in ready:
            p = rev.get(fd)
            d = self._devs.get(p) if p else None
            if d is None:
                continue
            try:
                for can_id, data, t_ns in d.drain(limit=512):
                    if self._is_echo(p, can_id, data, t_ns):
                        continue
                    out.append((p, can_id, data, t_ns))
                    self.rx_total += 1
            except OSError as exc:
                if self._is_transient(exc):
                    self._note_eagain(p)
                    continue
                self._latch(p, exc)
            except Exception as exc:
                self._latch(p, exc)
        return out

    # ---- 自收判别与过滤（2026-11-18） -----------------------------------
    def _remember_tx(self, path: str, can_id: int, data: bytes, t_ns: int) -> None:
        ring = self._recent_tx.setdefault(path, deque())
        ring.append([int(t_ns), int(can_id), data, False])
        cutoff = int(t_ns) - int(self.ECHO_WINDOW_S * 1e9)
        while ring and ring[0][0] < cutoff:
            ring.popleft()
        while len(ring) > 4096:        # 防御性上限：异常时钟也不让内存涨
            ring.popleft()

    def _is_echo(self, path: str, can_id: int, data, t_ns: int) -> bool:
        """该帧是否为本进程 TX 在自收总线上的回灌。

        只对**已确认自收**的总线生效；每条 TX 最多匹配一条 RX，因此真实回复即使
        与查询逐字节相同，也会在回声消费掉 TX 之后被保留下来。
        """
        if self._echo.get(path) is not True:
            return False
        ring = self._recent_tx.get(path)
        if not ring:
            return False
        window_ns = int(self.ECHO_WINDOW_S * 1e9)
        payload = bytes(data)
        for ent in ring:
            if ent[3]:
                continue
            if ent[1] != can_id or ent[2] != payload:
                continue
            age = int(t_ns) - ent[0]
            if 0 <= age <= window_ns:
                ent[3] = True
                self.echo_dropped_total += 1
                self._echo_dropped_by_bus[path] = \
                    self._echo_dropped_by_bus.get(path, 0) + 1
                return True
        return False

    def detect_self_echo(self, canary=None, paths: list[str] | None = None,
                         settle_s: float = 0.02) -> dict[str, bool | None]:
        """用调用方给的**只读协议查询帧**判断驱动是否把 TX 回灌到 RX。

        canary 由设备/协议层构造：(can_id, payload) 或返回该元组的 callable。
        本层不造帧、不认识命令字、也不选设备 ID——只发这一次查询，等回灌里
        **逐字节相同**的一条；没有 canary 就返回空字典（不探、不发任何帧）。
        返回 {path: True/False/None}；None 表示没法判定（此时不启用过滤，宁可不误杀）。
        """
        if canary is None:
            return {}
        try:
            raw = canary() if callable(canary) else canary
            canary_id, payload = int(raw[0]), bytes(raw[1])
        except Exception:
            return {}
        out: dict[str, bool | None] = {}
        for p in list(paths if paths is not None else self.paths()):
            if p in self._echo:
                out[p] = self._echo[p]
                continue
            d = self._devs.get(p)
            if d is None:
                out[p] = None
                continue
            found = False
            try:
                d.send(canary_id, payload)
                deadline = time.monotonic() + max(0.0, float(settle_s))
                while time.monotonic() < deadline:
                    got = d.recv(timeout=0.002)
                    if got is None:
                        continue
                    cid, data, t_ns = got
                    if int(cid) == canary_id and bytes(data) == payload:
                        found = True
                        break
                    # 不是 canary 的帧留给下一次 collect()，尤其新插总线时不能吞。
                    self._epoch_rx.append((p, int(cid), bytes(data), int(t_ns)))
            except OSError as exc:
                if self._is_transient(exc):
                    self._note_eagain(p)
                    self._echo[p] = None
                else:
                    self._latch(p, exc)
                out[p] = None
                continue
            except Exception:
                self._echo[p] = None
                out[p] = None
                continue
            self._echo[p] = bool(found)
            out[p] = bool(found)
        return out

    # ---- 状态 -----------------------------------------------------------
    def stats(self) -> dict:
        return {
            "buses": self.paths(),
            "down": self.down(),
            "tx": self.tx_total,
            "rx": self.rx_total,
            "per_bus": {p: {"tx": d.tx_count, "rx": d.rx_count}
                        for p, d in self._devs.items()},
            # 2026-11-18：探针自收、EAGAIN、bus-off 都必须能在报告里看见。
            "echo": {p: v for p, v in self._echo.items()},
            "echo_dropped": {
                "total": self.echo_dropped_total,
                "by_bus": dict(self._echo_dropped_by_bus),
            },
            "eagain": {
                "total": self.eagain_total,
                "by_bus": dict(self._eagain_by_bus),
            },
            "tx_dropped": {
                "total": self.tx_dropped_total,
                "by_bus": dict(self._tx_dropped_by_bus),
            },
            "bus_off": self.bus_off(),
            "bus_off_events": self.bus_off_events,
        }
