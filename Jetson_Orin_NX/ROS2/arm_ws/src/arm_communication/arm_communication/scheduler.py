# -*- coding: utf-8 -*-
"""交错调度器：把「每台每命令的目标频率」压成一条可执行的发送时间表。

三条硬约束（都来自实测，不是猜的）：
  1) 同一台电机的自身帧间隔 ≥ 该台 min_self_gap_ms（X6-40 实测 2.0 ms 才零丢）；
  2) 帧在时间上尽量均匀铺开，禁止「连发一串再停一段」（用户 2026-11-14 明确要求）；
  3) 全局总帧率受总线预算约束，超了就统一降频，而不是让某些台饿死。

算法：单窗口贪心合并（每步取「最早可发」的那一条）。所有条目初始 due=0，
交错顺序天然形成轮转；之后每条按自己的周期推进。窗口默认 1 s，节点循环执行该表。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from arm_protocol.capability import CapabilityBook, MotorCapability

# 相邻两帧的全局最小间隔（秒）。chardev 单帧写约 0.04 ms，取 0.2 ms 留余量，
# 真正的工作点由各台的 min_self_gap_ms 与目标频率决定。
DEFAULT_GLOBAL_GAP_S = 0.0002
# 单帧在 1 Mbps CAN 上占用的总线时间（8 字节标准帧约 111 bit ≈ 0.11 ms，留余量）
FRAME_AIR_TIME_S = 0.00013
# 单窗口默认时长：1 s 足够让 5~200 Hz 的节奏稳定复现。
DEFAULT_WINDOW_S = 1.0


@dataclass(frozen=True)
class Slot:
    """一条待发帧：窗口内相对时刻 + 目标 + 所属轮次。

    `round` 是「覆盖轮」编号：从 0 开始，每当所有电机都至少被服务过一次就 +1。
    第 2 段的读→算→写要用它当屏障（一轮收齐快照再算、再下发），
    而第 1 段只读内核不看它，行为不变。
    """

    at_s: float
    motor_id: int
    command: int
    round: int = 0


@dataclass
class Plan:
    """一个窗口的发送表 + 预期达成率（供遥测/记录/验收对照）。"""

    slots: list[Slot]
    window_s: float
    per_motor_hz: dict[int, float] = field(default_factory=dict)
    per_command_hz: dict[tuple[int, int], float] = field(default_factory=dict)
    bus_frames_per_s: float = 0.0
    scale: float = 1.0
    rounds: int = 0

    def to_dict(self) -> dict:
        return {
            "window_s": round(self.window_s, 6),
            "scale": round(self.scale, 4),
            "bus_frames_per_s": round(self.bus_frames_per_s, 3),
            "rounds": self.rounds,
            "round_period_ms": round(1000.0 * self.window_s / self.rounds, 3) if self.rounds else None,
            "per_motor_hz": {str(k): round(v, 3) for k, v in sorted(self.per_motor_hz.items())},
            "per_command_hz": {f"{m}:{c:#04x}": round(v, 3)
                               for (m, c), v in sorted(self.per_command_hz.items())},
            "slots": len(self.slots),
        }


class Scheduler:
    """无状态地重算时间表；自适应系数由调用方（AIMD）传入。"""

    def __init__(self, window_s: float = DEFAULT_WINDOW_S,
                 global_gap_s: float = DEFAULT_GLOBAL_GAP_S,
                 max_bus_frames_per_s: float | None = None):
        self.window_s = max(0.05, float(window_s))
        self.global_gap_s = max(0.0, float(global_gap_s))
        self.max_bus_frames_per_s = max_bus_frames_per_s

    # ---- 预算裁决 -------------------------------------------------------
    def _budget_scale(self, book: CapabilityBook) -> float:
        """请求总率超预算时，按比例整体降频（所有台同比例，不让谁饿死）。"""
        requested = book.total_requested_hz()
        if not self.max_bus_frames_per_s or requested <= 0:
            return 1.0
        if requested <= self.max_bus_frames_per_s:
            return 1.0
        return self.max_bus_frames_per_s / requested

    # ---- 主入口 ---------------------------------------------------------
    def plan(self, book: CapabilityBook, scale: float = 1.0,
             motor_scale: dict[int, float] | None = None) -> Plan:
        scale = max(0.05, min(1.0, float(scale) * self._budget_scale(book)))
        motor_scale = motor_scale or {}
        # 回复窗口也吃总线时间：一帧的真实成本 = 自身间隔 + 该台回复窗口。
        # 成本超 100% 就再统一降一档，否则窗口会把别的台的速率挤没。
        cost = 0.0
        for motor in book.motors:
            mscale = max(0.05, min(1.0, float(motor_scale.get(motor.motor_id, 1.0))))
            per_frame = motor.reply_window_ms / 1000.0 + FRAME_AIR_TIME_S
            cost += sum(s.target_hz for s in motor.commands) * scale * mscale * per_frame
        if cost > 1.0:
            scale = max(0.05, scale / cost)
        items = []  # (motor_id, command, period_s, gap_s, due_s)
        for motor in book.motors:
            gap_s = max(motor.min_self_gap_ms / 1000.0, self.global_gap_s)
            mscale = max(0.05, min(1.0, float(motor_scale.get(motor.motor_id, 1.0))))
            for spec in motor.commands:
                hz = max(0.01, spec.target_hz * scale * mscale)
                period = 1.0 / hz
                # 该命令自身的最小间隔也不能破
                period = max(period, spec.min_gap_ms / 1000.0)
                items.append([motor.motor_id, spec.command, period, gap_s, 0.0])

        slots: list[Slot] = []
        last_sent: dict[int, float] = {}
        t = 0.0
        busy_until = 0.0   # 保护窗口：某些台的应答必须独占总线，窗口内不发任何帧
        horizon = self.window_s
        window_s = {m.motor_id: m.reply_window_ms / 1000.0 for m in book.motors}
        all_motors = {(m.motor_id, spec.command) for m in book.motors for spec in m.commands}
        served: set[tuple[int, int]] = set()
        round_no = 0
        # 安全阀：按请求率上限估算迭代数，防止极端参数下死循环
        max_slots = int(sum(1.0 / it[2] for it in items) * horizon * 2 + 16)
        while t < horizon and len(slots) < max_slots:
            best = None
            best_at = math.inf
            for it in items:
                motor_id, _cmd, _period, gap_s, due = it
                floor = last_sent.get(motor_id, -math.inf) + gap_s
                at = max(due, floor, t, busy_until)
                if at < best_at - 1e-12:
                    best_at = at
                    best = it
            if best is None or best_at >= horizon:
                break
            motor_id, cmd, period, _gap, _due = best
            best[4] = max(best[4] + period, best_at + period)
            last_sent[motor_id] = best_at
            busy_until = best_at + window_s.get(motor_id, 0.0)
            t = best_at
            slots.append(Slot(best_at, motor_id, cmd, round_no))
            served.add((motor_id, cmd))
            if all_motors and served >= all_motors:
                round_no += 1
                served.clear()

        # 统计达成率
        per_motor: dict[int, float] = {}
        per_cmd: dict[tuple[int, int], float] = {}
        for s in slots:
            per_motor[s.motor_id] = per_motor.get(s.motor_id, 0.0) + 1.0
            key = (s.motor_id, s.command)
            per_cmd[key] = per_cmd.get(key, 0.0) + 1.0
        inv = 1.0 / horizon
        return Plan(
            slots=slots,
            window_s=horizon,
            per_motor_hz={k: v * inv for k, v in per_motor.items()},
            per_command_hz={k: v * inv for k, v in per_cmd.items()},
            bus_frames_per_s=len(slots) * inv,
            scale=scale,
            rounds=round_no,
        )

    # ---- 可行性检查 -----------------------------------------------------
    @staticmethod
    def check(plan: Plan, book: CapabilityBook) -> list[str]:
        """返回问题清单（空 = 通过）：同台间隔、达成率偏差、总线预算。"""
        problems: list[str] = []
        last: dict[int, float] = {}
        for s in plan.slots:
            gap = (s.at_s - last.get(s.motor_id, -math.inf)) * 1000.0
            floor = book.by_id(s.motor_id).min_self_gap_ms
            if gap + 1e-6 < floor and s.motor_id in last:
                problems.append(f"#{s.motor_id} 帧间隔 {gap:.3f} ms < 下限 {floor} ms")
            last[s.motor_id] = s.at_s
        for motor in book.motors:
            got = plan.per_motor_hz.get(motor.motor_id, 0.0)
            want = motor.requested_hz() * plan.scale
            if want > 0 and got < want * 0.9:
                problems.append(f"#{motor.motor_id} 达成 {got:.1f} Hz < 目标 {want:.1f} Hz")
        # 回复窗口：上一帧之后、该台窗口结束之前，不允许出现别的帧
        for prev, cur in zip(plan.slots, plan.slots[1:]):
            win = book.by_id(prev.motor_id).reply_window_ms / 1000.0
            if win > 0 and cur.at_s < prev.at_s + win - 1e-9:
                problems.append(
                    f"#{cur.motor_id} 的帧落在 #{prev.motor_id} 的回复窗口内"
                    f"（{cur.at_s * 1000:.3f} < {prev.at_s * 1000:.3f}+{win * 1000:.3f} ms）")
        return problems


class AdaptiveScale:
    """逐台 AIMD：丢包即退让，稳定干净再缓慢试探。

    2026-11-17 改动：判据从「单窗丢包率」改成 EWMA。单窗 1 s 只有几百帧，
    0.1% 的门槛下 1 帧就是 0.3%，单窗判据要么误退、要么永远达不到「10 个干净窗」；
    #3 实测 601 窗里 69 窗 >2%，旧逻辑只退不进，末尾掉到 0.334。
    """

    def __init__(self, factor: float = 1.0, backoff: float = 0.8,
                 probe: float = 1.02, probe_every: int = 10,
                 min_factor: float = 0.4, ema_alpha: float = 0.3,
                 backoff_loss: float = 0.01, probe_loss: float = 0.002):
        self.factor = max(min_factor, min(1.0, factor))
        self.backoff = backoff
        self.probe = probe
        self.probe_every = probe_every
        self.min_factor = min_factor
        self.ema_alpha = ema_alpha
        self.backoff_loss = backoff_loss   # 持续 >1% 才退；设备底噪 0.05–0.07%，不应触发
        self.probe_loss = probe_loss       # <0.2% 才敢试探
        self.ema = 0.0
        self._clean = 0

    def on_window(self, lost_frames: int, sent_frames: int,
                  overrun: bool = False) -> float:
        if sent_frames <= 0:
            return self.factor
        loss = lost_frames / sent_frames
        self.ema = self.ema_alpha * loss + (1.0 - self.ema_alpha) * self.ema
        # 退让看「单窗 >1%」而不是 EWMA 超限：一次 5–10% 的坏窗（比如总线抖一下）
        # 若用 EMA 判据会连续退 6–8 个窗口，恢复太慢；单窗判据退一次就停。
        # EWMA 只用于「稳定干净才试探」这一侧。
        if overrun or loss > self.backoff_loss:
            self.factor = max(self.min_factor, self.factor * self.backoff)
            self._clean = 0
        elif self.ema < self.probe_loss:
            self._clean += 1
            if self._clean >= self.probe_every:
                self.factor = min(1.0, self.factor * self.probe)
                self._clean = 0
        else:
            self._clean = 0
        return self.factor
