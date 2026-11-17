# -*- coding: utf-8 -*-
"""状态缓存：把回复帧解析结果按「值 + 接收时刻 + 来源命令」存起来。

给算法的永远是一份**冻结快照**（不可变、可比较、带每项年龄），不暴露内部字典，
避免算法线程与总线线程共享可变状态。时钟一律 CLOCK_MONOTONIC 纳秒。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field


def now_ns() -> int:
    return time.monotonic_ns()


@dataclass(frozen=True)
class Sample:
    """一个量的最新值与它是什么时候、由哪条命令带回来的。"""

    value: float
    t_ns: int
    command: int

    def age_ms(self, at_ns: int) -> float:
        return (at_ns - self.t_ns) / 1e6


@dataclass(frozen=True)
class MotorSnapshot:
    motor_id: int
    online: bool
    last_rx_ns: int
    values: dict[str, Sample] = field(default_factory=dict)

    def age_ms(self, at_ns: int) -> float:
        return (at_ns - self.last_rx_ns) / 1e6

    def get(self, key: str, default: float | None = None) -> float | None:
        s = self.values.get(key)
        return default if s is None else s.value


@dataclass(frozen=True)
class Snapshot:
    """一次读取的整臂快照。算法只拿到它。"""

    t_ns: int
    motors: dict[int, MotorSnapshot]

    def get(self, motor_id: int) -> MotorSnapshot | None:
        return self.motors.get(motor_id)


class StateCache:
    """总线线程写、算法线程读；写只更新叶子，读返回新快照。"""

    def __init__(self, motor_ids: list[int], offline_after_s: float = 2.0):
        self.offline_after_ns = int(offline_after_s * 1e9)
        self._values: dict[int, dict[str, Sample]] = {m: {} for m in motor_ids}
        self._last_rx: dict[int, int] = {m: 0 for m in motor_ids}
        # 计数（只增不减，供遥测与丢帧统计）
        self.rx_frames: dict[tuple[int, int], int] = {}
        self.tx_frames: dict[tuple[int, int], int] = {}

    # ---- 写 -------------------------------------------------------------
    def update(self, motor_id: int, parsed: dict | None, t_ns: int,
               command: int | None = None) -> bool:
        """写入一条解析结果；返回是否真的更新了状态。"""
        if motor_id not in self._values or not parsed:
            return False
        values = parsed.get("values") or {}
        cmd = int(command if command is not None else parsed.get("cmd", 0))
        self.rx_frames[(motor_id, cmd)] = self.rx_frames.get((motor_id, cmd), 0) + 1
        if not values:
            return False
        bucket = self._values[motor_id]
        for key, val in values.items():
            try:
                bucket[key] = Sample(float(val), t_ns, cmd)
            except (TypeError, ValueError):
                continue
        self._last_rx[motor_id] = t_ns
        return True

    def note_tx(self, motor_id: int, command: int) -> None:
        self.tx_frames[(motor_id, command)] = self.tx_frames.get((motor_id, command), 0) + 1

    def known(self, motor_id: int) -> bool:
        return motor_id in self._values

    def add_motor(self, motor_id: int, offline_after_s: float = 2.0) -> None:
        """盲发现的新电机：补一个空槽，之后 update() 才会收它的回包。"""
        if motor_id in self._values:
            return
        self._values[motor_id] = {}
        self._last_rx[motor_id] = 0

    # ---- 读 -------------------------------------------------------------
    def snapshot(self, at_ns: int | None = None) -> Snapshot:
        at_ns = now_ns() if at_ns is None else at_ns
        motors: dict[int, MotorSnapshot] = {}
        for mid, bucket in self._values.items():
            last = self._last_rx.get(mid, 0)
            online = last > 0 and (at_ns - last) <= self.offline_after_ns
            motors[mid] = MotorSnapshot(motor_id=mid, online=online,
                                        last_rx_ns=last, values=dict(bucket))
        return Snapshot(t_ns=at_ns, motors=motors)

    def freshness_ms(self, motor_id: int, at_ns: int | None = None) -> float:
        at_ns = now_ns() if at_ns is None else at_ns
        last = self._last_rx.get(motor_id, 0)
        return float("inf") if last <= 0 else (at_ns - last) / 1e6

    def reset(self) -> None:
        """切换来源/重连时清空，避免把旧值当新值（用户 2026-11-10 的曲线教训）。"""
        for bucket in self._values.values():
            bucket.clear()
        for mid in self._last_rx:
            self._last_rx[mid] = 0
