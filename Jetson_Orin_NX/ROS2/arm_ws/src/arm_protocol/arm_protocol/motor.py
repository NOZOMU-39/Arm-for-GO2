# -*- coding: utf-8 -*-
"""麦塔电机设备适配器：探针、命令组帧、回复解析。

通信层（arm_communication）只依赖 `DeviceAdapter` 协议，不 import 本模块；
本模块是它的默认实现，由应用层（multi/node）注入。所有设备族相关的知识
（0x92 探针、0x140/0x240 回复地址、V3/V44 组帧）都收在这里，通信层不出现。

新增设备族：在 arm_protocol 里再写一个适配器实现同样的方法即可；
通信层、调度器、总线池都不用改。
"""
from __future__ import annotations

import time

from .build import build_frame
from .capability import (COMMAND_MOTION, COMMAND_POSITION,
                         PROTOCOL_DEFAULT_GAP_MS, MotorCapability,
                         default_commands)
from .parse import parse_reply

QUERY_ID_BASE = 0x140
REPLY_BASES = (0x140, 0x240)
PROBE_CMD = COMMAND_POSITION
#: 自收判别 canary 用的只读命令字：0x9C 读数查询（与常规轮询同一类查询）。
CANARY_CMD = COMMAND_MOTION
SCAN_ID_MIN = 1
SCAN_ID_MAX = 32


def motor_id_of(can_id: int) -> int | None:
    if 0x140 <= can_id <= 0x15F:
        return can_id - 0x140
    if 0x240 <= can_id <= 0x25F:
        return can_id - 0x240
    return None


def reply_ids(motor_id: int) -> tuple[int, ...]:
    """V3 用 0x140+id，V4 用 0x240+id，两种都认。"""
    return tuple(base + motor_id for base in REPLY_BASES)


def build_command(motor_id: int, command: int, proto: str = "V44") -> tuple[int, bytes]:
    """一条单字节命令帧（查询与停止保持同构：pad8([command])）。"""
    return QUERY_ID_BASE + motor_id, build_frame(proto, "Q", command)


def query_canary(motor_id: int, proto: str = "V44") -> tuple[int, bytes]:
    """只读查询 canary：向一个**未被占用**的地址发一条 0x9C 读数查询。

    与正常轮询的组帧完全一致（没有额外诊断载荷、不改变电机状态）；
    地址由发现层选一个未登记/未占用的 ID，调用方不得把它发往已登记电机。
    """
    return build_command(motor_id, CANARY_CMD, proto)


def probe_ex(pool, motor_ids: list[int], per_gap_s: float = 0.0025,
             settle_s: float = 0.04) -> tuple[dict[int, set[str]], dict[int, str]]:
    """返回 ({motor_id: {bus_path, ...}}, {motor_id: proto})。

    探测本身只发 0x92，不发任何写帧。盲扫时 `motor_ids` 可以包含 1–32 里没入册的 ID；
    回复必须是以 0x92 为首字节、至少 4 字节的帧，才认作「这台在总线上」。
    """
    reach: dict[int, set[str]] = {m: set() for m in motor_ids}
    protos: dict[int, str] = {}
    for bus in pool.paths():
        for mid in motor_ids:
            try:
                can_id, payload = build_command(mid, PROBE_CMD)
                pool.send(bus, can_id, payload)
            except Exception:
                break
            time.sleep(per_gap_s)
        t_end = time.monotonic() + settle_s
        while time.monotonic() < t_end:
            for bus2, cid, data, _t in pool.collect(timeout=0.005):
                m = motor_id_of(cid)
                if m is None or not data or data[0] != PROBE_CMD or len(data) < 4:
                    continue
                reach.setdefault(m, set()).add(bus2)
                if 0x140 <= cid <= 0x15F:
                    protos[m] = "V3"
                elif 0x240 <= cid <= 0x25F:
                    protos[m] = "V44"
    return reach, protos


class MotorDeviceAdapter:
    """麦塔电机的默认设备适配器（通信层接口的最小实现）。"""

    name = "meta-motor"

    def scan_ids(self, known) -> list[int]:
        return sorted(set(known) | set(range(SCAN_ID_MIN, SCAN_ID_MAX + 1)))

    def probe(self, pool, motor_ids: list[int]):
        return probe_ex(pool, motor_ids)

    def default_capability(self, motor_id: int, proto: str, dynamic_hz: float,
                           slow_factor: float, slow_min_hz: float) -> MotorCapability:
        return MotorCapability(
            motor_id=motor_id, name=f"#{motor_id}", proto=proto,
            commands=default_commands(proto, dynamic_hz, slow_factor, slow_min_hz),
            min_self_gap_ms=PROTOCOL_DEFAULT_GAP_MS.get(proto, 2.0),
            model="auto",
        )

    def build_command(self, motor_id: int, command: int,
                      proto: str = "V44") -> tuple[int, bytes]:
        return build_command(motor_id, command, proto)

    def canary_frame(self, motor_id: int,
                     proto: str = "V44") -> tuple[int, bytes]:
        """只读查询 canary（0x9C 读数）：给自收判别用，不改变电机状态。"""
        return query_canary(motor_id, proto)

    def reply_ids(self, motor_id: int) -> tuple[int, ...]:
        return reply_ids(motor_id)

    def parse_reply(self, proto: str, can_id: int, data, device=None):
        return parse_reply(proto, can_id, data, device)
