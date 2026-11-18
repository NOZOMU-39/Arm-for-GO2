"""停止保持(0x81)重发器。

真机实测(2026-11-11 #3): 单帧 0x81 可能被电机忽略/漏执行；1.5 s 后仍以
+10°/s 继续走，而同一停止分 6 帧发出后 0.74° 内停住。因此 kind=3、
点动看门狗超时、越限补停都不能只发一帧，必须由 controller 自己重发。

V3 特例(2026-11-18 真机 #1): 0x81 对 V3 只"停"、不保持位置，手能推动。所以 V3 的
首帧 0x81 之后改发同一条 0xA4 位置保持帧(plan_hold_frame 组装)而不是继续发 0x81——
再发 0x81 会把位置环打掉，等于"停一下再松手"，顶不住手扳。V4/V43 不传保持帧，行为不变。
"""

from __future__ import annotations

from typing import Dict, List

DEFAULT_INTERVAL_S = 0.05
DEFAULT_REPEATS = 10
# 0x81 之后多久补第一帧位置保持(与 _tick_moves 的"0x81 唤醒 → 80ms 补位置帧"同节奏)
DEFAULT_HOLD_DELAY_S = 0.08


class StopRepeater:
    """每台电机独立的 0x81 重发计划。

    start() 只登记"首帧之后"的重发；首帧由调用方立即发出。tick() 返回
    当前到期、需要补发的电机 id；重发次数用尽后自动移除。
    """

    def __init__(self, interval_s: float = DEFAULT_INTERVAL_S,
                 repeats: int = DEFAULT_REPEATS,
                 hold_delay_s: float = DEFAULT_HOLD_DELAY_S):
        if interval_s <= 0:
            raise ValueError("interval_s must be > 0")
        if repeats < 1:
            raise ValueError("repeats must be >= 1")
        if hold_delay_s < 0:
            raise ValueError("hold_delay_s must be >= 0")
        self.interval_s = float(interval_s)
        self.repeats = int(repeats)
        self.hold_delay_s = float(hold_delay_s)
        self._next: Dict[int, float] = {}
        self._left: Dict[int, int] = {}
        self._hold: Dict[int, bytes] = {}

    def start(self, mid: int, now: float, hold_frame: bytes | None = None) -> int:
        """登记一台电机的重发；返回剩余重发次数。重复 start 会重置。

        hold_frame 非空 = V3 位置保持帧: 首次重发在 hold_delay_s 后, 之后与 0x81
        同节奏重发同一条保持帧, 带保持帧的重发期间不再发 0x81(否则会把保持打掉)。
        hold_frame=None = 原行为(每 interval_s 重发 0x81)并清掉旧的保持帧。
        """
        key = int(mid)
        self._next[key] = float(now) + (self.hold_delay_s if hold_frame is not None
                                        else self.interval_s)
        self._left[key] = self.repeats
        if hold_frame is not None:
            self._hold[key] = bytes(hold_frame)
        else:
            self._hold.pop(key, None)
        return self.repeats

    def hold_of(self, mid: int) -> bytes | None:
        """该台重发时应发的保持帧；None = 仍发 0x81。
        保持帧保留到 cancel/重新 start，重发次数用尽后最后一次重发也仍取得到。"""
        return self._hold.get(int(mid))

    def cancel(self, mid: int) -> None:
        self._next.pop(int(mid), None)
        self._left.pop(int(mid), None)
        self._hold.pop(int(mid), None)

    def cancel_all(self) -> None:
        self._next.clear()
        self._left.clear()
        self._hold.clear()

    def pending(self) -> List[int]:
        return sorted(self._next)

    def tick(self, now: float) -> List[int]:
        """返回到期需重发的电机 id，并推进各自的计划。"""
        due: List[int] = []
        for mid in list(self._next):
            if now < self._next[mid]:
                continue
            due.append(mid)
            self._left[mid] -= 1
            if self._left[mid] <= 0:
                self._next.pop(mid, None)
                self._left.pop(mid, None)
            else:
                self._next[mid] = float(now) + self.interval_s
        return due
