# -*- coding: utf-8 -*-
"""设备能力档案——调度器唯一认识的输入（协议侧数据）。

放在 arm_protocol 而不是 arm_communication：这里全部是「设备/协议」知识
（哪些命令、默认帧间隔、回复窗口、注册表→档案的换算），通信框架不拥有它。
换设备族只换这一层，communication 的调度/总线/热插拔代码不动。

设计纪律（2026-11-14 用户定）：
  - 调度器不认识 0x9A/0x9C/0x92 这些具体命令，只认识 (命令字, 目标频率, 最小间隔)；
  - 换型号、增删设备只换档案，不改调度代码；
  - 每台的自身帧间隔下限（X6-40 实测 ≥2 ms，X8-PRO/X2-7 ≥1.5 ms）是硬约束，
    来自 2026-11-14 单台零丢实测，不得凭手册覆盖。

档案来源：
  1) 注册表（registry.json，部署权威副本）给出 id / 名称 / 协议 / 减速比 / 方向；
  2) 标定档案（profile.json）给出每台 min_self_gap_ms、每命令往返时延、型号；
  3) 两者都没有时用协议默认值（默认值只是起点，运行期由自标定覆盖）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path

# 三类查询（本设备族的命令字），仅作为「默认档案」的种子；
# 调度器本身不引用这些常量。
COMMAND_STATUS = 0x9A   # 电压/温度/抱闸/错误字（慢变量）
COMMAND_MOTION = 0x9C   # 电流/速度/编码器
COMMAND_POSITION = 0x92  # 多圈角度

DEFAULT_DYNAMIC_HZ = 150.0   # 动态量目标速率（预算由调度器按实测裁决）
DEFAULT_SLOW_FACTOR = 0.25   # 慢变量相对动态量的比例
DEFAULT_SLOW_MIN_HZ = 5.0    # 慢变量下限（安全联锁要求 ≥5 Hz）

# 协议默认自身帧间隔（ms）：无实测档案时的保守起点
PROTOCOL_DEFAULT_GAP_MS = {"V3": 1.5, "V43": 2.0, "V44": 1.5}

# ---------------------------------------------------------------- 绝对角度来源
# 「哪些回复帧给的是可当绝对目标用的多圈角」是**协议族能力**，不按电机型号写死。
# 2026-11-24 #1 基座云台自转 60°+丢一圈事故的机理就出在这里：单圈绝对值编码器的
# 0x9C 相位（0~360°）被当成绝对角反算出 0xA4 目标，丢圈时目标与真实位置差 360° 的
# 整数倍 → 电机按 +360° 电轴（/gear = 60° 输出）转过去。
# 因此：显示/监控可以用相位兜底，**绝对位置目标只认多圈来源**。
ANGLE_SRC_NONE = 0          # 无角度来源
ANGLE_SRC_MULTI_TURN = 1    # 多圈固件角（V3/V4 的 0x92），可作绝对目标
ANGLE_SRC_PHASE = 2         # 单圈相位兜底（V3 的 0x9C），只可显示/监控

# 协议族 → 可作绝对位置目标的角度来源集合。
#   V3  : 转子侧单圈绝对值编码器，断电丢圈号；多圈角只有 0x92，0x9C 是单圈相位。
#   V43 : 0x92 与 0x9C 都属于同一套多圈绝对值（V4 系编码器，0x20 idx4 多圈掉电保存）。
#   V44 : 同上。
# 新协议族/新设备族在这里加一行即可；未登记的一律给最保守集合（只认多圈角）。
ABS_ANGLE_SOURCES: dict[str, frozenset[int]] = {
    "V3": frozenset({ANGLE_SRC_MULTI_TURN}),
    "V43": frozenset({ANGLE_SRC_MULTI_TURN, ANGLE_SRC_PHASE}),
    "V44": frozenset({ANGLE_SRC_MULTI_TURN, ANGLE_SRC_PHASE}),
}

# 未登记协议族的保守默认：只信多圈固件角
ABS_ANGLE_SOURCES_DEFAULT: frozenset[int] = frozenset({ANGLE_SRC_MULTI_TURN})


def absolute_angle_sources(proto: str) -> frozenset[int]:
    """该协议族可作**绝对位置目标**的角度来源；未知协议给最保守集合。"""
    return ABS_ANGLE_SOURCES.get(str(proto or "").strip().upper(), ABS_ANGLE_SOURCES_DEFAULT)



@dataclass(frozen=True)
class CommandSpec:
    """一条查询命令的目标。"""

    command: int
    target_hz: float
    min_gap_ms: float = 0.0   # 该命令自身的最小间隔；0 表示只受设备级约束


@dataclass
class MotorCapability:
    """一台设备的能力档案（本项目当前是麦塔电机）。"""

    motor_id: int
    name: str
    proto: str
    commands: list[CommandSpec] = field(default_factory=list)
    min_self_gap_ms: float = 2.0
    # 回复窗口：发完查询后，总线上必须保持安静这么久，等它把应答发出来。
    # 2026-11-14 实测：#3 在别的台持续发帧时，应答只有在总线静默 ≥1.5 ms 时才回来
    # （静默 0 ms → 66%，1.5 ms → 95%，3 ms → 99.8%）。默认 0 = 不需要保护。
    reply_window_ms: float = 0.0
    # 回复超时：执行侧发完这一帧后，静止等应答最多等这么久；应答一到就立刻放开总线。
    # 与 reply_window_ms 的分工：window 是「排计划时按多少毫秒占总线」的期望值，
    # timeout 是「最长允许占多久」的硬上限（要覆盖慢回话的台，如 #3 实测 3.3–6 ms）。
    reply_timeout_ms: float = 0.0
    model: str = ""
    round_trip_ms: dict[int, float] = field(default_factory=dict)
    # 该台是否声明 0x88「使能」帧（只有 MC 系列 V2.4 手册有定义；X 系列手册 0 命中、
    # 实测无回显）。默认 false = 明确不声明。**来源只有注册表**（registry.json 的
    # enable0x88），不从 profile 读：profile 是测量档案，不是能力声明。
    enable0x88: bool = False

    def with_commands(self, commands: list[CommandSpec]) -> "MotorCapability":
        return replace(self, commands=list(commands))

    def effective_gap_ms(self) -> float:
        """该台实际可用的帧间隔下限：设备级与命令级取最大。"""
        per_cmd = max((c.min_gap_ms for c in self.commands), default=0.0)
        return max(self.min_self_gap_ms, per_cmd)

    def requested_hz(self) -> float:
        return sum(c.target_hz for c in self.commands)


@dataclass
class CapabilityBook:
    """全部设备的能力档案 + 默认速率口径。"""

    motors: list[MotorCapability]
    dynamic_hz: float = DEFAULT_DYNAMIC_HZ
    slow_factor: float = DEFAULT_SLOW_FACTOR
    slow_min_hz: float = DEFAULT_SLOW_MIN_HZ

    def by_id(self, motor_id: int) -> MotorCapability:
        for m in self.motors:
            if m.motor_id == motor_id:
                return m
        raise KeyError(motor_id)

    def total_requested_hz(self) -> float:
        return sum(m.requested_hz() for m in self.motors)


def default_commands(proto: str, dynamic_hz: float = DEFAULT_DYNAMIC_HZ,
                     slow_factor: float = DEFAULT_SLOW_FACTOR,
                     slow_min_hz: float = DEFAULT_SLOW_MIN_HZ) -> list[CommandSpec]:
    """协议默认命令集：动态量（位置/电流速度）拉满，慢变量按比例降频。"""
    slow_hz = max(slow_min_hz, dynamic_hz * slow_factor)
    # 顺序 = 交错顺序的初值：慢变量先排，动态量均匀铺开
    return [
        CommandSpec(COMMAND_STATUS, slow_hz),
        CommandSpec(COMMAND_MOTION, dynamic_hz),
        CommandSpec(COMMAND_POSITION, dynamic_hz),
    ]


def from_registry(registry: list[dict], profile: dict | None = None,
                  dynamic_hz: float = DEFAULT_DYNAMIC_HZ) -> CapabilityBook:
    """注册表 + 标定档案 → 能力档案。

    profile 结构（profile.json）::

        {"version": 1,
         "defaults": {"dynamic_hz": 150.0, "slow_factor": 0.25, "slow_min_hz": 5.0},
         "motors": {"2": {"model": "X6-40", "min_self_gap_ms": 2.0,
                          "round_trip_ms": {"154": 1.43}}}}
    """
    profile = profile or {}
    defaults = dict(profile.get("defaults") or {})
    dyn = float(defaults.get("dynamic_hz", dynamic_hz))
    slow_factor = float(defaults.get("slow_factor", DEFAULT_SLOW_FACTOR))
    slow_min = float(defaults.get("slow_min_hz", DEFAULT_SLOW_MIN_HZ))
    per_motor = profile.get("motors") or {}

    motors: list[MotorCapability] = []
    for entry in registry:
        mid = int(entry["id"])
        proto = str(entry.get("proto", "V44"))
        prof = per_motor.get(str(mid)) or {}
        gap = float(prof.get("min_self_gap_ms", PROTOCOL_DEFAULT_GAP_MS.get(proto, 2.0)))
        window = float(prof.get("reply_window_ms", 0.0))
        timeout = float(prof.get("reply_timeout_ms", 0.0))
        rt = {int(k): float(v) for k, v in (prof.get("round_trip_ms") or {}).items()}
        motors.append(MotorCapability(
            motor_id=mid,
            name=str(entry.get("name", f"#{mid}")),
            proto=proto,
            commands=default_commands(proto, dyn, slow_factor, slow_min),
            min_self_gap_ms=gap,
            reply_window_ms=window,
            reply_timeout_ms=timeout,
            model=str(prof.get("model", entry.get("note", ""))),
            round_trip_ms=rt,
            # 只透传注册表里的显式声明（registry.normalize 已把非布尔归为 false），
            # 不替任何设备族"猜"支持 0x88。
            enable0x88=entry.get("enable0x88") is True,
        ))
    return CapabilityBook(motors=motors, dynamic_hz=dyn,
                          slow_factor=slow_factor, slow_min_hz=slow_min)


def load_profile(path: str | Path) -> dict:
    p = Path(path).expanduser()
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def save_profile(path: str | Path, book: CapabilityBook, measured_at: str = "") -> None:
    """把当前档案写成 profile.json（自标定结果落盘，供下次启动直接复用）。"""
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "version": 1,
        "measured_at": measured_at,
        "defaults": {
            "dynamic_hz": book.dynamic_hz,
            "slow_factor": book.slow_factor,
            "slow_min_hz": book.slow_min_hz,
        },
        "motors": {
            str(m.motor_id): {
                "model": m.model,
                "proto": m.proto,
                "min_self_gap_ms": m.min_self_gap_ms,
                "reply_window_ms": m.reply_window_ms,
                "reply_timeout_ms": m.reply_timeout_ms,
                "round_trip_ms": {str(k): v for k, v in sorted(m.round_trip_ms.items())},
            }
            for m in book.motors
        },
    }
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
