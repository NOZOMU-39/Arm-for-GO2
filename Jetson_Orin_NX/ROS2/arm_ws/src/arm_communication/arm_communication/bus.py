# -*- coding: utf-8 -*-
"""多总线池：发现、打开、热插拔、并发收发。

设计纪律（2026-11-17 用户定）：
- **不把电机绑定到某个 USB-CAN**。电机只按协议 ID 说话，落在哪条总线由发现结果决定；
- 总线的数量与路径都靠扫描得到，拔掉/插上都应自动收敛；
- 本层只做 I/O 与设备生命周期，不做调度、不做解析。

扫描口径：chardev（当前部署）是 /dev/pcanusbN；同时接受 /dev/pcanN（同一驱动族）。
socketcan 的 canN 走另一条实现，留接口不在此实现（README 已记）。
"""
from __future__ import annotations

import glob
import select
import time

from .device import CanDevice

# 2026-11-17：# 只认 chardev 的 usb 名字。`/dev/pcan32`、`/dev/pcan33` 是同一批硬件的
# 旧别名，打开它们会被驱动判为“重复打开”并在内核里报错，还会扰动同一条总线（实测
# 让 #3 在 10 分钟里被 AIMD 一路退到 0.2）。别名一律不扫。
DEVICE_GLOBS = ("/dev/pcanusb*",)


def discover_devices() -> list[str]:
    seen: list[str] = []
    for pat in DEVICE_GLOBS:
        for p in sorted(glob.glob(pat)):
            if p not in seen:
                seen.append(p)
    return seen


class BusPool:
    """一组 CAN 设备；按路径索引，自动处理增减。"""

    def __init__(self, devices: list[str] | None = None):
        self.devices = list(devices) if devices else []
        self._devs: dict[str, CanDevice] = {}
        self._down: dict[str, str] = {}
        self.tx_total = 0
        self.rx_total = 0

    # ---- 生命周期 -------------------------------------------------------
    def open_all(self) -> dict[str, str]:
        """打开扫描到的（或指定的）设备；返回 {path: 错误}。"""
        if not self.devices:
            self.devices = discover_devices()
        for p in self.devices:
            if p in self._devs:
                continue
            try:
                d = CanDevice(p)
                d.open()
                self._devs[p] = d
                self._down.pop(p, None)
            except Exception as exc:  # 单条总线失败不拖垮其它总线
                self._down[p] = f"{type(exc).__name__}: {exc}"
        return dict(self._down)

    def rescan(self) -> tuple[list[str], list[str]]:
        """对齐设备清单：返回 (新打开, 已消失)。不抛异常。"""
        now = discover_devices() if not self.devices or self._auto else list(self.devices)
        opened: list[str] = []
        removed: list[str] = []
        for p in list(self._devs):
            if now and p not in now:
                self._devs[p].close()
                del self._devs[p]
                removed.append(p)
        for p in now:
            if p in self._devs:
                continue
            try:
                d = CanDevice(p)
                d.open()
                self._devs[p] = d
                self._down.pop(p, None)   # 重新打开成功后清掉旧的失败记录
                opened.append(p)
            except Exception as exc:
                self._down[p] = f"{type(exc).__name__}: {exc}"
        return opened, removed

    _auto = True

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

    # ---- I/O -----------------------------------------------------------
    def paths(self) -> list[str]:
        return sorted(self._devs)

    def down(self) -> dict[str, str]:
        return dict(self._down)

    def send(self, path: str, can_id: int, data: bytes) -> int:
        d = self._devs.get(path)
        if d is None:
            raise RuntimeError(f"{path} 不可用：{self._down.get(path, '未打开')}")
        try:
            t = d.send(can_id, data)
            self.tx_total += 1
            return t
        except OSError as exc:
            self._drop(path, f"发送失败：{exc}")
            raise

    def collect(self, timeout: float = 0.0) -> list[tuple[str, int, bytes, int]]:
        """收一轮，返回 [(bus_path, can_id, data, t_ns), ...]。"""
        if not self._devs:
            return []
        fds = {p: d._impl.fd for p, d in self._devs.items() if d._impl is not None}
        if not fds:
            return []
        try:
            ready, _, _ = select.select(list(fds.values()), [], [], timeout)
        except OSError:
            ready = []
        rev = {fd: p for p, fd in fds.items()}
        out: list[tuple[str, int, bytes, int]] = []
        for fd in ready:
            p = rev.get(fd)
            d = self._devs.get(p) if p else None
            if d is None:
                continue
            try:
                for can_id, data, t_ns in d.drain(limit=512):
                    out.append((p, can_id, data, t_ns))
                    self.rx_total += 1
            except OSError as exc:
                self._drop(p, f"接收失败：{exc}")
        return out

    def _drop(self, path: str, why: str) -> None:
        d = self._devs.pop(path, None)
        if d is not None:
            try:
                d.close()
            except Exception:
                pass
        self._down[path] = why

    def stats(self) -> dict:
        return {
            "buses": self.paths(),
            "down": self.down(),
            "tx": self.tx_total,
            "rx": self.rx_total,
            "per_bus": {p: {"tx": d.tx_count, "rx": d.rx_count}
                        for p, d in self._devs.items()},
        }
