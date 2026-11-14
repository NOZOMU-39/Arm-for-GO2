# -*- coding: utf-8 -*-
"""设备适配层：把 can_bridge 的 chardev 库包装成「带时间戳的收发」。

纪律：本层只做 I/O，不做解析、不做调度。设备独占性由 can_bridge 保证
（同一时刻只允许一个进程打开 /dev/pcanusbN）。

时间戳口径：接收时刻用 CLOCK_MONOTONIC 纳秒（time.monotonic_ns），与 IMU 的
t_rx_ns 同一时基，便于两类数据事后对齐。驱动 dwTime 是毫秒计数、基准待标定，
暂不参与（见 AGENTS.md 的待办）。

注意：`can_bridge.pcan_chardev` 依赖 Linux 的 fcntl，因此这里**延迟导入**，
让本模块与其上层（调度、状态、录制）在 Windows 上也能被导入和单测。
"""
from __future__ import annotations

import time

DEFAULT_DEVICE = "/dev/pcanusb32"


class CanDevice:
    """chardev 设备；所有方法都不阻塞调用方超过 timeout。"""

    def __init__(self, dev_path: str = DEFAULT_DEVICE, baud: int | None = None):
        self.dev_path = dev_path
        self._baud = baud
        self._impl = None
        self.tx_count = 0
        self.rx_count = 0

    def open(self) -> None:
        from can_bridge.pcan_chardev import PCAN_BAUD_1M, PcanChardev  # Linux-only
        baud = self._baud if self._baud is not None else PCAN_BAUD_1M
        self._impl = PcanChardev(self.dev_path, baud)
        self._impl.open()

    def close(self) -> None:
        if self._impl is not None:
            self._impl.close()
            self._impl = None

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
