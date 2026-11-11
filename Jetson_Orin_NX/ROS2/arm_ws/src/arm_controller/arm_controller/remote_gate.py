"""外部映射遥控隔离门（手柄/键鼠/Windows 界面 → 低频遥控通道）。

背景（2026-11-11 用户口径）:
  - 机械臂主力运动控制是算法；遥控点动只是实机部署的最简 demo，够用/跟手/不出 bug 即可。
  - 射击实验的实时控制 50Hz 以上、100Hz 才算好用；手柄键鼠不得影响算法通信链路。

隔离语义:
  - /arm/joint_cmd 保留给高优先级/算法控制，controller 直接处理。
  - /arm/remote_cmd 只接外部映射设备；运动类 kind(1/2/5/6) 进本队列，
    由 controller 定时槽按“每台最新一条”下发；安全类 kind(3/4/7) 不排队，controller 直接处理。
  - 队列只保存每台最新一条，旧帧可被覆盖；过期帧由 controller 拒绝并回报，避免延迟运动。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

# 安全/状态类: 停止保持(3)、失能(4)、使能(7) 必须立即处理，不能被低频队列延迟。
SAFETY_KINDS = frozenset({3, 4, 7})
# 运动类: 绝对/相对/回默认/连续速度，允许低频排队与最新覆盖。
MOTION_KINDS = frozenset({1, 2, 5, 6})


@dataclass
class _Pending:
    msg: object
    at: float


class RemoteMotionQueue:
    """每台电机只保留最新一条运动指令；线程安全由调用方加锁。"""

    def __init__(self, max_age_s: float = 0.25):
        self.max_age_s = max(0.0, float(max_age_s))
        self._pending: dict[int, _Pending] = {}

    def put(self, msg, now: float | None = None):
        """存入/覆盖某台的最新运动指令，返回被覆盖的旧消息（无则 None）。"""
        mid = int(msg.motor_id)
        old = self._pending.get(mid)
        self._pending[mid] = _Pending(msg, time.monotonic() if now is None else float(now))
        return old.msg if old is not None else None

    def pop_ready(self, now: float | None = None):
        """取出当前所有待发指令，按入队时间分 (fresh, stale)。"""
        t = time.monotonic() if now is None else float(now)
        fresh, stale = [], []
        for mid, p in list(self._pending.items()):
            del self._pending[mid]
            if self.max_age_s > 0 and (t - p.at) > self.max_age_s:
                stale.append(p.msg)
            else:
                fresh.append(p.msg)
        return fresh, stale

    def clear(self, mid: int | None = None):
        if mid is None:
            self._pending.clear()
        else:
            self._pending.pop(int(mid), None)

    def __len__(self):
        return len(self._pending)
