# -*- coding: utf-8 -*-
"""只读查询 canary：自收判别用 0x9C 读数查询，不改变电机状态、不新增命令语义。"""
from arm_protocol.capability import COMMAND_MOTION
from arm_protocol.motor import (MotorDeviceAdapter, QUERY_ID_BASE,
                                build_command, query_canary)


def test_query_canary_is_readonly_9c_query():
    can_id, payload = query_canary(5)
    assert can_id == QUERY_ID_BASE + 5
    assert payload == bytes([COMMAND_MOTION]) + b"\x00" * 7
    assert payload[0] == 0x9C


def test_adapter_canary_frame_matches_normal_query():
    adapter = MotorDeviceAdapter()
    for proto in ("V3", "V44"):
        assert adapter.canary_frame(7, proto) == build_command(7, 0x9C, proto)
