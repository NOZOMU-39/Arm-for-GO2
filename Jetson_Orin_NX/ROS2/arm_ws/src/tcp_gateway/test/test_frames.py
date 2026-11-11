"""frames 编解码单测 —— 协议格式按 wifi_can_client.py(界面客户端) 手工推算的固定字节向量"""
import json
import socket

import pytest

from tcp_gateway.frames import (CMD_ENABLE_BATCH, FRAME_CAN_BATCH, FRAME_CAN_PUSH,
                                FRAME_CAN_SEND, FRAME_CMD_REQ, FRAME_CMD_RESP,
                                decode_batch, decode_can_block, decode_can_send,
                                decode_frame, decode_joint_cmd, decode_rest_fix,
                                decode_safety_reset,
                                decode_scan,
                                decode_set_limits, decode_set_registry,
                                encode_batch_push, encode_can_block, encode_frame,
                                encode_single_push)


def test_frame_envelope():
    """帧封装 [2B 总长][1B 类型][载荷]: 类型 0x04 + 载荷 6 字节 → 总长 7"""
    f = encode_frame(0x04, b"\x00\x00\x01\x45\x00\x00")
    assert f == b"\x00\x07\x04\x00\x00\x01\x45\x00\x00"


def test_can_block_format():
    """帧块: id 0x141 BE 00000141 + extd 00 + ts 1234 BE 000004D2 + dlc 08 + 8 字节"""
    b = encode_can_block(0x141, False, 1234, bytes([0x9A, 0, 0, 0, 0, 0, 0, 0]))
    assert b == b"\x00\x00\x01\x41\x00\x00\x00\x04\xD2\x08" + bytes([0x9A, 0, 0, 0, 0, 0, 0, 0])


def test_single_push_frame():
    f = encode_single_push(0x141, False, 1234, bytes(8))
    # 总长 0x13=19(1 类型 + 18 帧块), 类型 0x03 在 f[2]
    assert (f[0] << 8) | f[1] == 19 and f[2] == FRAME_CAN_PUSH


def test_batch_push_frame():
    f = encode_batch_push([(0x141, False, 1, bytes(8)), (0x242, False, 2, bytes(8))])
    assert f[2] == FRAME_CAN_BATCH
    total = (f[0] << 8) | f[1]
    assert total == 1 + 2 + 2 * 18    # 类型 + 帧数2B + 2×18B 帧块
    frames = decode_batch(f[3:])
    assert len(frames) == 2 and frames[0][0] == 0x141 and frames[1][0] == 0x242


def test_decode_set_limits_ok():
    payload = json.dumps({"seq": 7, "motor_id": 2, "lim_min_deg": -40,
                          "lim_max_deg": 95, "lim_max_spd": 5, "lim_max_iq": None}).encode()
    got = decode_set_limits(payload)
    assert got == {"seq": 7, "motor_id": 2, "lim_min_deg": -40.0, "lim_max_deg": 95.0,
                   "lim_max_spd": 5.0, "lim_max_iq": None}


def test_decode_set_limits_bad():
    assert decode_set_limits(b"{}") is None                  # 无 motor_id
    assert decode_set_limits(b"{\"motor_id\":2,\"lim_min_deg\":\"x\"}") is None
    assert decode_set_limits(b"{\"motor_id\":2,\"lim_min_deg\":NaN}") is None


def test_decode_can_send_implicit_dlc():
    """0x04 发送: id+extd+data(无 dlc 字段), 长度隐式"""
    payload = b"\x00\x00\x01\x45\x00" + bytes([0xA4, 0, 60, 0, 0, 0, 0, 0])
    cid, extd, data = decode_can_send(payload)
    assert (cid, extd) == (0x145, False) and len(data) == 8 and data[0] == 0xA4


def test_decode_can_send_oversize_rejected():
    assert decode_can_send(b"\x00\x00\x01\x45\x00" + bytes(12)) is None


def test_decode_batch_truncated_safe():
    frames = decode_batch(b"\x00\x02\x00\x00\x01\x41\x00\x00\x00\x01\x08")  # 截断
    assert isinstance(frames, list) and len(frames) == 0


def test_decode_can_block():
    blk = encode_can_block(0x242, False, 99, bytes([0x92, 0, 0, 0, 0, 0, 0, 0]))
    cid, extd, ts, data = decode_can_block(blk)
    assert (cid, extd, ts) == (0x242, False, 99) and data[0] == 0x92


def test_decode_joint_cmd():
    p = json.dumps({"seq": 7, "motor_id": 2, "kind": 1, "deg": 12.5, "spd_dps": 20}).encode()
    assert decode_joint_cmd(p) == {"seq": 7, "motor_id": 2, "kind": 1, "deg": 12.5, "spd_dps": 20.0}


def test_decode_joint_cmd_rejects_bad():
    assert decode_joint_cmd(b"{}") is None
    assert decode_joint_cmd(b'{"motor_id":99,"kind":1}') is None
    assert decode_joint_cmd(b'{"motor_id":1,"kind":9}') is None
    assert decode_joint_cmd(b'{"motor_id":1,"kind":1,"deg":"NaN"}') is None
    assert decode_joint_cmd(b'{"seq":-1,"motor_id":1,"kind":1}') is None


def test_negotiate_command_payload():
    """协商命令载荷 = 2B 命令码 BE 0x0A13"""
    assert CMD_ENABLE_BATCH == 0x0A13
    f = encode_frame(FRAME_CMD_REQ, b"\x0A\x13")
    assert f == b"\x00\x03\x01\x0A\x13"
    # 响应 BATCH
    r = encode_frame(FRAME_CMD_RESP, b"BATCH")
    assert r == b"\x00\x06\x02BATCH"


def test_socket_roundtrip():
    """TCP 双端往返: 发端编码 → 收端 decode_frame 还原"""
    a, b = socket.socketpair()
    try:
        a.sendall(encode_batch_push([(0x245, False, 7, bytes([0x9C]) + bytes(7))]))
        got = decode_frame(b)
        assert got is not None and got[0] == FRAME_CAN_BATCH
        frames = decode_batch(got[1])
        assert frames[0][0] == 0x245 and frames[0][2] == 7
    finally:
        a.close()
        b.close()


# ---- 2026-09-06 回归: 客户端静默(设零节奏停发 >1s)不得被踢下线 ----
# 背景: recv_exact 旧实现把"超时"与"断开"都返回 None → gateway 1s 无数据即断客户端,
# 界面设零 0x64 后停 1s/0x76 后停 10s 必撞 → 0x76 发送失败(真机 03:16 事故)。
# 修后语义: 纯静默超时 → TimeoutError(上层 continue); 半帧超时/对端关闭 → None(断开)。


class _Sock:
    """可控 socket 替身: 按序返回数据, 空列表时抛 TimeoutError(静默)"""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self._timeout = None

    def settimeout(self, t):
        self._timeout = t

    def recv(self, n):
        if not self._chunks:
            raise TimeoutError("静默超时")
        c = self._chunks.pop(0)
        return c


def test_recv_exact_silent_timeout_raises():
    """纯静默(无任何字节)超时 → 抛 TimeoutError(上层继续等, 不踢)"""
    from tcp_gateway.frames import recv_exact
    with pytest.raises(TimeoutError):
        recv_exact(_Sock([]), 2, timeout=0.01)


def test_recv_exact_peer_close_returns_none():
    """对端关闭(recv 返回空) → None(断开)"""
    from tcp_gateway.frames import recv_exact

    class _Closed(_Sock):
        def recv(self, n):
            return b""

    assert recv_exact(_Closed([]), 2, timeout=0.01) is None


def test_recv_exact_half_frame_timeout_returns_none():
    """半帧超时(已读部分后静默) → None(流损坏, 断开等重连)"""
    from tcp_gateway.frames import recv_exact
    assert recv_exact(_Sock([b"\x00"]), 2, timeout=0.01) is None


def test_recv_exact_completes_across_chunks():
    """分片到达仍能读满"""
    from tcp_gateway.frames import recv_exact
    assert recv_exact(_Sock([b"\x00", b"\x07"]), 2, timeout=0.01) == b"\x00\x07"


def test_telemetry_roundtrip():
    import struct
    from tcp_gateway.frames import decode_telemetry, encode_telemetry, FRAME_TELEMETRY
    obj = {'type': 'motor', 't': 123, 'id': 2, 'online': True, 'deg': -1.5}
    frame = encode_telemetry(obj)
    assert frame[2] == FRAME_TELEMETRY
    assert frame[:2] == struct.pack('>H', len(frame) - 2)
    assert decode_telemetry(frame[3:]) == obj


def test_telemetry_rejects_bad_payload():
    from tcp_gateway.frames import decode_telemetry
    assert decode_telemetry(b'') is None
    assert decode_telemetry(b'\x09{}') is None
    assert decode_telemetry(b'\x01not-json') is None


def test_telemetry_keeps_unicode_readable():
    from tcp_gateway.frames import decode_telemetry, encode_telemetry
    obj = {'type': 'status', 'alarm': '整臂 LOCKED'}
    assert decode_telemetry(encode_telemetry(obj)[3:]) == obj


# ---- IMU: 四元数 → 显示欧拉角（UI 的 Roll/Pitch/Yaw；64 B 记录里没有设备欧拉）----

def test_quat_identity_is_zero_euler():
    from tcp_gateway.frames import quat_to_euler_deg
    assert quat_to_euler_deg((1.0, 0.0, 0.0, 0.0)) == (0.0, 0.0, 0.0)


def test_quat_yaw_90():
    import math
    from tcp_gateway.frames import quat_to_euler_deg
    h = math.sqrt(0.5)
    roll, pitch, yaw = quat_to_euler_deg((h, 0.0, 0.0, h))   # 绕 z 转 90°
    assert abs(roll) < 1e-9 and abs(pitch) < 1e-9 and abs(yaw - 90.0) < 1e-6


def test_quat_roll_90():
    import math
    from tcp_gateway.frames import quat_to_euler_deg
    h = math.sqrt(0.5)
    roll, pitch, yaw = quat_to_euler_deg((h, h, 0.0, 0.0))   # 绕 x 转 90°
    assert abs(roll - 90.0) < 1e-6 and abs(pitch) < 1e-9 and abs(yaw) < 1e-9


# 注意：pitch=±90° 是欧拉表示的万向锁奇异点，roll/yaw 不唯一，
# 所以这里用 30° 验证“纯 pitch”，不拿 90° 当断言。
def test_quat_pitch_30():
    import math
    from tcp_gateway.frames import quat_to_euler_deg
    a = math.radians(30.0) / 2.0
    roll, pitch, yaw = quat_to_euler_deg((math.cos(a), 0.0, math.sin(a), 0.0))
    assert abs(roll) < 1e-9 and abs(pitch - 30.0) < 1e-6 and abs(yaw) < 1e-9


def test_quat_normalizes_and_handles_zero():
    from tcp_gateway.frames import quat_to_euler_deg
    assert quat_to_euler_deg((2.0, 0.0, 0.0, 0.0)) == (0.0, 0.0, 0.0)
    assert quat_to_euler_deg((0.0, 0.0, 0.0, 0.0)) == (0.0, 0.0, 0.0)


def test_decode_set_registry_set():
    entry = {"id": 3, "name": "小臂", "proto": "V43", "gear": 1, "dir": 1,
             "e4_deg": -169.93, "lim_min_deg": -170.22, "lim_max_deg": 78.28}
    got = decode_set_registry(json.dumps({"seq": 7, "op": "set", "entry": entry}).encode())
    assert got == {"seq": 7, "op": "set", "motor_id": 3, "entry": entry}


def test_decode_set_registry_remove():
    got = decode_set_registry(json.dumps({"seq": 8, "op": "remove", "motor_id": 4}).encode())
    assert got == {"seq": 8, "op": "remove", "motor_id": 4, "entry": None}


def test_decode_set_registry_rejects_bad_shape():
    assert decode_set_registry(b"{}") is None
    assert decode_set_registry(json.dumps({"op": "set", "entry": {"id": 99}}).encode()) is None
    assert decode_set_registry(json.dumps({"op": "drop", "motor_id": 1}).encode()) is None


def test_decode_scan_range():
    assert decode_scan(json.dumps({"seq": 9, "start_id": 1, "end_id": 32}).encode()) == {
        "seq": 9, "start_id": 1, "end_id": 32}
    assert decode_scan(json.dumps({"seq": 9, "start_id": 5, "end_id": 3}).encode()) is None
    assert decode_scan(json.dumps({"seq": 9, "start_id": 0, "end_id": 32}).encode()) is None


def test_decode_safety_reset_seq():
    assert decode_safety_reset(json.dumps({"seq": 12}).encode()) == {"seq": 12}
    # 空载荷合法：bridge 只发序号，甚至可以不发
    assert decode_safety_reset(b"") == {"seq": 0}


def test_decode_safety_reset_rejects_bad_payload():
    assert decode_safety_reset(b"not-json") is None
    assert decode_safety_reset(b"[]") is None
    assert decode_safety_reset(json.dumps({"seq": -1}).encode()) is None
    assert decode_safety_reset(json.dumps({"seq": "x"}).encode()) is None


def test_decode_rest_fix():
    """0x0F: 只核对(apply 缺省 false) / 带 apply=true 才写档案"""
    assert decode_rest_fix(json.dumps({"seq": 3, "motor_id": 3}).encode()) == {
        "seq": 3, "motor_id": 3, "apply": False}
    assert decode_rest_fix(json.dumps({"seq": 4, "motor_id": 4, "apply": True}).encode()) == {
        "seq": 4, "motor_id": 4, "apply": True}


def test_decode_rest_fix_rejects_bad_payload():
    assert decode_rest_fix(b"not-json") is None
    assert decode_rest_fix(b"[]") is None
    assert decode_rest_fix(b"") is None
    assert decode_rest_fix(json.dumps({"seq": 1, "motor_id": 0}).encode()) is None
    assert decode_rest_fix(json.dumps({"seq": 1, "motor_id": 33}).encode()) is None
    assert decode_rest_fix(json.dumps({"seq": -1, "motor_id": 2}).encode()) is None
