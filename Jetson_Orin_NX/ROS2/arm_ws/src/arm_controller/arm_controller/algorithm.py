# -*- coding: utf-8 -*-
"""算法框架契约（D 段）——`arm_controller` 只做「输入状态 → 计算 → 输出指令」三步。

用户 2026-11-14 定：算法是研究主线，会空缺相当长时间；所以这里**只冻结接口**，
不放任何策略，也不假装有策略。`arm_communication` 在同一进程里调用 `step()`，
把状态快照与实测 `dt` 交给算法，拿回指令列表（空列表 = 这一步什么都不发）。

接口约定（改动要用户点头）：
  - `step(snapshot, dt_s) -> list[Command]`
  - `snapshot` 是冻结的只读快照：`{motor_id: {"deg","vel_dps","current_a","t_ns","angle_src"}}`
  - `dt_s` 是**实测**的上一轮到这一轮的间隔，不是理论值
  - 返回的 `Command` 只是「意图」；限幅、使能闩锁、0x81 停止保持都在通信层的执行侧，
    算法不能绕过——这是安全边界，不是建议。
"""
from __future__ import annotations

from dataclasses import dataclass

# 指令类型：与通信层的执行侧对应
KIND_STOP = "stop"          # 0x81 停止保持
KIND_SPEED = "speed"        # 0xA2 速度
KIND_POSITION = "position"  # 0xA9/0xA6 位置
KIND_TORQUE = "torque"      # 0xA1 力矩/电流
KIND_HOLD = "hold"          # 不发新指令，维持当前


@dataclass(frozen=True)
class Command:
    motor_id: int
    kind: str
    value: float = 0.0      # speed: °/s；position: °；torque: A


class Algorithm:
    """算法基类：默认什么都不做。"""

    name = "base"

    def step(self, snapshot: dict, dt_s: float) -> list[Command]:
        return []

    def reset(self) -> None:
        """换实验/回放开始时清内部状态（积分、滤波器…）。"""


class Passthrough(Algorithm):
    """透传实现：把「指令口最近一次给的指令」原样交回去。

    没有指令口输入时返回空列表——**不猜、不补、不维持**，维持是通信层的事。
    这样算法空缺期框架照样能跑，且行为可预期。
    """

    name = "passthrough"

    def __init__(self) -> None:
        self._pending: list[Command] = []

    def submit(self, commands: list[Command]) -> None:
        """指令口（界面/遥控）来的指令先放这里，下一步原样交给执行侧。"""
        self._pending = list(commands)

    def step(self, snapshot: dict, dt_s: float) -> list[Command]:
        out, self._pending = self._pending, []
        return out
