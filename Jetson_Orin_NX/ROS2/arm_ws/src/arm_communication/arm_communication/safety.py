# -*- coding: utf-8 -*-
"""安全层：谁该停、什么时候停、停完怎么复位。

这一层的职责很窄：**只看通信健康与指令时限，不碰电机语义**。
它产出的只有两类东西：`Event`（落记录 + 界面红字）与「待发停止帧」（0x81）。

规则（用户 2026-11-14 定 C 档）：
  1. 单台偶发丢帧 → 只降级该台（调度器降速重试），**不**全局停；
  2. 连续 3 轮没有该台任何回复，或静默超过 `lock_ms` → 全局 `0x81` 停止保持，**闩锁**；
  3. 闩锁只能由显式 `reset()` 解除；解除后要等所有台恢复心跳才允许继续；
  4. 停止帧最高优先级插队，但仍守「该台 ≥ 自身最小帧间隔」——不为了快把安全帧挤成丢帧；
  5. 所有安全动作落记录 + 界面红字，不许静默。

本模块不打开设备、不发帧：`poll()` 只返回建议，由 `runner`/节点决定何时发。
这样离线测试可以完全脱离硬件。线程安全（RLock）：总线线程 poll/note_*，ROS 回调线程 reset。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

# 事件种类（写进记录与界面）
STALE = "stale"            # 该台静默超过告警阈值
LOCKED = "locked"          # 全局停止保持已闩锁
RESET = "reset"            # 人工复位
STOP_SENT = "stop_sent"    # 已发出一轮停止帧
RECOVERED = "recovered"    # 该台恢复心跳


@dataclass
class Event:
    kind: str
    t_ns: int
    motor_id: int = 0      # 0 = 全局
    reason: str = ""

    def as_dict(self) -> dict:
        return {"kind": self.kind, "t_ns": self.t_ns,
                "motor_id": self.motor_id, "reason": self.reason}


@dataclass
class MotorHealth:
    last_rx_ns: int | None = None
    miss_rounds: int = 0        # 连续多少轮没有回复
    stale: bool = False
    waiting_since_ns: int | None = None   # 最近一次「发了查询还在等回复」的时刻


@dataclass
class StopFrame:
    motor_id: int
    at_ns: int                  # 不早于此刻（守住自身最小帧间隔）
    command: int = 0x81


class SafetySupervisor:
    def __init__(self, motors: dict[int, float], *, stale_ms: float = 100.0,
                 lock_ms: float = 250.0, miss_rounds_to_lock: int = 3,
                 stop_repeat_ms: float = 100.0):
        """motors: {motor_id: min_self_gap_ms}；阈值都可从档案覆盖。"""
        self._lock = threading.RLock()
        self.min_gap_ns = {mid: int(gap * 1e6) for mid, gap in motors.items()}
        self.stale_ns = int(stale_ms * 1e6)
        self.lock_ns = int(lock_ms * 1e6)
        self.miss_rounds_to_lock = miss_rounds_to_lock
        self.repeat_ns = int(stop_repeat_ms * 1e6)
        self.health = {mid: MotorHealth() for mid in motors}
        self.latched = False
        self.lock_reason = ""
        self.events: list[Event] = []
        self._last_stop_ns: dict[int, int] = {}

    # ---- 输入 ---------------------------------------------------------
    def note_query(self, motor_id: int, t_ns: int) -> None:
        """这台刚被问过；只有「本来没在等」时才起算，连续追问不会把计时器清零。"""
        with self._lock:
            h = self.health.get(motor_id)
            if h is not None and h.waiting_since_ns is None:
                h.waiting_since_ns = t_ns

    def note_rx(self, motor_id: int, t_ns: int) -> None:
        with self._lock:
            h = self.health.get(motor_id)
            if h is None:
                return
            recovered = h.stale
            h.last_rx_ns = t_ns
            h.miss_rounds = 0
            h.stale = False
            h.waiting_since_ns = None
            if recovered:
                self._emit(RECOVERED, t_ns, motor_id, "恢复心跳")

    def note_round(self, motor_id: int, replied: bool, t_ns: int) -> None:
        """一轮结束：该台这轮有没有过任何回复。"""
        with self._lock:
            h = self.health.get(motor_id)
            if h is None or replied:
                return
            h.miss_rounds += 1
            if h.miss_rounds >= self.miss_rounds_to_lock and not self.latched:
                self._lock_locked(t_ns, f"# {motor_id} 连续 {h.miss_rounds} 轮无回复")

    def request_stop(self, t_ns: int, reason: str) -> None:
        """外部（界面急停/算法/收尾）请求全局停止保持。"""
        with self._lock:
            if not self.latched:
                self._lock_locked(t_ns, reason)

    def reset(self, t_ns: int) -> bool:
        """人工复位：只清闩锁，不假装电机已经恢复。

        复位后第一轮就会重新查询；若那台仍无回复，2~3 轮内会再次闩锁——
        所以「复位」是操作者的决定，不是系统替电机作保。
        """
        with self._lock:
            self.latched = False
            self.lock_reason = ""
            for h in self.health.values():
                h.stale = False
                h.miss_rounds = 0
                # 2026-11-19 修复：复位必须重置静默计时基准，否则下一轮 poll 仍拿
                # **闩锁前**最后一次查询的 waiting_since_ns 去算 silence，一复位
                # 就立刻再闩（实测 20:52/21:00 两次复位后 0 秒内复发，#1 静默 254 ms）。
                # 语义上复位时刻"没有在等的查询"，故清空 waiting、last_rx 记作复位时刻；
                # 下一轮 note_tx 会重新计时，若那台仍不回，2~3 轮内该闩还是会闩。
                h.waiting_since_ns = None
                h.last_rx_ns = t_ns
            self._last_stop_ns.clear()
            self._emit(RESET, t_ns, 0, "人工复位")
            return True

    # ---- 输出 ---------------------------------------------------------
    def poll(self, now_ns: int) -> list[Event]:
        """周期检查：更新 stale 判定，必要时闩锁。返回本次新事件。"""
        with self._lock:
            fresh: list[Event] = []
            for mid, h in self.health.items():
                ref = h.waiting_since_ns if h.waiting_since_ns is not None else h.last_rx_ns
                if ref is None:
                    continue
                silence = now_ns - ref
                if not h.stale and silence > self.stale_ns:
                    h.stale = True
                    fresh.append(self._emit(STALE, now_ns, mid,
                                            f"静默 {silence / 1e6:.0f} ms"))
                if silence > self.lock_ns and not self.latched:
                    self._lock_locked(now_ns, f"# {mid} 静默 {silence / 1e6:.0f} ms 超过 {self.lock_ns / 1e6:.0f} ms")
                    break
            return fresh

    def stop_frames(self, now_ns: int) -> list[StopFrame]:
        """闩锁期间：按重复周期、守自身帧间隔，给出下一批停止帧。"""
        with self._lock:
            if not self.latched:
                return []
            out = []
            for mid, gap in self.min_gap_ns.items():
                last = self._last_stop_ns.get(mid, 0)
                at = max(now_ns, last + max(gap, self.repeat_ns))
                out.append(StopFrame(mid, at))
                self._last_stop_ns[mid] = at
            return out

    # ---- 内部 ---------------------------------------------------------
    def _lock_locked(self, t_ns: int, reason: str) -> None:
        self.latched = True
        self.lock_reason = reason
        self._emit(LOCKED, t_ns, 0, reason)

    def _emit(self, kind: str, t_ns: int, mid: int, reason: str) -> Event:
        ev = Event(kind, t_ns, mid, reason)
        self.events.append(ev)
        return ev

    # ---- 查询 ---------------------------------------------------------
    def snapshot(self) -> dict:
        with self._lock:
            return {
                "latched": self.latched,
                "lock_reason": self.lock_reason,
                "motors": {mid: {"stale": h.stale, "miss_rounds": h.miss_rounds,
                                 "last_rx_ns": h.last_rx_ns}
                           for mid, h in self.health.items()},
                "events": [e.as_dict() for e in self.events[-32:]],
            }
