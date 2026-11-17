# -*- coding: utf-8 -*-
"""通信层的最小设备适配器协议。

这是 communication 与「具体设备协议」之间唯一的接缝：
  - communication 只负责总线发现、热插拔、排表、AIMD、状态缓存、录制；
  - 设备协议（命令字、探针帧、回复解析、默认档案）由 arm_protocol 实现；
  - 应用层（multi/node）负责把具体适配器注入进来。

新增设备族时，只写一个新的适配器实现这些方法，不改通信层代码。
"""
from __future__ import annotations

from typing import Iterable, Protocol

from arm_protocol.capability import MotorCapability


class DeviceAdapter(Protocol):
    """一台设备一个档案，一个设备族一个适配器。"""

    def scan_ids(self, known: Iterable[int]) -> list[int]:
        """本适配器要探测的 ID 全集（已知 ID + 协议盲扫范围）。"""
        ...

    def probe(self, pool, motor_ids: list[int]):
        """在总线上问这些 ID 在哪；返回 ({id: {bus_path}}, {id: proto})。"""
        ...

    def default_capability(self, motor_id: int, proto: str, dynamic_hz: float,
                           slow_factor: float, slow_min_hz: float) -> MotorCapability:
        """盲发现设备的默认档案（只读轮询用）。"""
        ...

    def build_command(self, motor_id: int, command: int,
                      proto: str = "V44") -> tuple[int, bytes]:
        """返回 (can_id, 8 字节帧)；查询与停止保持同构。"""
        ...

    def reply_ids(self, motor_id: int) -> tuple[int, ...]:
        """该设备可能回复的 CAN 地址集合（自标定/过滤用）。"""
        ...

    def parse_reply(self, proto: str, can_id: int, data, device=None):
        """解析一条回复；返回与 arm_protocol.parse_reply 相同的 dict。"""
        ...
