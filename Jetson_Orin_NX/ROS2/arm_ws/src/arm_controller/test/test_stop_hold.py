"""V3 STOP_HOLD 位置保持单测 —— 0x81 停止 + 0xA4 当前角保持(纯逻辑, 无 ROS)

真机背景(2026-11-18 #1, X8-Pro V3): 顶栏"锁定"只发 0x81 时手能推动、停在哪算哪;
解除锁定后用 kind=1 绝对定位到当前角(0xA4) 能顶住手扳。V4/V43 的 0x81 本身即保持。
验收: V3 首帧 0x81、随后重发 0xA4 当前角; V4/V43 字节不变; 当前角未知只发 0x81。
"""
from arm_protocol.bytes_ops import hx

from arm_controller.commands import plan_command, plan_hold_frame
from arm_controller.stop_guard import StopRepeater

# 与 registry.json 一致的 #1(V3)、#2(V43)、#4(V44) 档案
V3 = {"id": 1, "proto": "V3", "gear": 6, "dir": -1, "E0": -92.97,
      "limMinDeg": -91, "limMaxDeg": 91}
V43 = {"id": 2, "proto": "V43", "gear": 1, "dir": 1, "E4": 170.01,
       "limMinDeg": -40, "limMaxDeg": 94}
V44 = {"id": 4, "proto": "V44", "gear": 1, "dir": 1, "E4": -0.01,
       "limMinDeg": -124, "limMaxDeg": 85}
STOP_81 = "81 00 00 00 00 00 00 00"
# 当前 12.34° 的 V3 保持帧: E0 -92.97 + out2rot(12.34)=12.34×6×-1=-74.04 → -167.01
# 速度 spd2rot(60)=360=0x0168; 角度 -16701=0xFFFFBEC3 → LE C3 BE FF FF
HOLD_1234 = "A4 00 68 01 C3 BE FF FF"


# ---------- kind=3 首帧(停止路径不削弱) ----------

def test_v3_stop_hold_first_frame_is_still_081():
    ok, why, frame = plan_command(V3, None, 3, 0, 0, cur_angle=12.34, v3_ready=True)
    assert ok, why
    assert hx(frame) == STOP_81


def test_v3_stop_hold_first_frame_081_even_without_angle():
    """当前角未知也必须先发 0x81(停止优先)"""
    ok, why, frame = plan_command(V3, None, 3, 0, 0, cur_angle=None, v3_ready=False)
    assert ok, why
    assert hx(frame) == STOP_81


# ---------- V3 保持帧 ----------

def test_v3_hold_frame_targets_current_display_angle():
    hold, why = plan_hold_frame(V3, 12.34, v3_ready=True)
    assert hold is not None, why
    assert hx(hold) == HOLD_1234, hx(hold)


def test_v3_hold_frame_zero_angle_without_e0():
    m = dict(V3, E0=None)
    hold, why = plan_hold_frame(m, 0.0, v3_ready=True)
    assert hold is not None, why
    assert hx(hold) == "A4 00 68 01 00 00 00 00", hx(hold)   # 协议角 0, 速度 360


def test_v3_hold_frame_speed_capped_by_lim_max_spd():
    """保持帧速度与 kind=1 同规则: 请求 60 °/s 与 limMaxSpd 取小"""
    m = dict(V3, limMaxSpd=10.0)
    hold, why = plan_hold_frame(m, 0.0, v3_ready=True)
    assert hold is not None, why
    # spd2rot(10)=60=0x3C; 目标仍是当前角 0°(E0 -92.97 → 固件角 -9297)
    assert hx(hold) == "A4 00 3C 00 AF DB FF FF", hx(hold)


def test_v3_hold_frame_needs_known_angle():
    for bad in (None, float("nan"), float("inf"), float("-inf"), "0"):
        hold, why = plan_hold_frame(V3, bad, v3_ready=True)
        assert hold is None and "当前角" in why, (bad, why)


def test_v3_hold_frame_needs_phase_ready():
    hold, why = plan_hold_frame(V3, 0.0, v3_ready=False)
    assert hold is None and "相位" in why


# ---------- V4/V43 行为不变 ----------

def test_v4_v43_no_hold_frame_and_bytes_unchanged():
    for m in (V43, V44):
        hold, _ = plan_hold_frame(m, 10.0, v3_ready=True)
        assert hold is None                       # 不补保持帧
        ok, why, frame = plan_command(m, None, 3, 0, 0, cur_angle=10.0, v3_ready=True)
        assert ok, why
        assert hx(frame) == STOP_81               # 仍只有 0x81, 字节不变


def test_v3_abs_motion_path_unchanged():
    """保持帧只影响 kind=3; V3 的 kind=1 路径字节不变"""
    m = dict(V3, limMaxSpd=1000.0)
    ok, why, frame = plan_command(m, None, 1, 0, 60, cur_angle=0, v3_ready=True)
    assert ok, why
    assert hx(frame) == "A4 00 68 01 AF DB FF FF", hx(frame)


# ---------- STOP 重发: 不覆盖保持 ----------

def test_stop_repeat_resends_hold_frame_not_081():
    r = StopRepeater(interval_s=0.05, repeats=2)
    hold = bytes.fromhex("A4006801C3BEFFFF")
    assert r.start(1, now=0.0, hold_frame=hold) == 2
    assert r.hold_of(1) == hold
    assert r.tick(0.05) == []          # 0x81 之后 80ms 才补第一帧保持
    assert r.tick(0.08) == [1]
    assert r.hold_of(1) == hold        # 重发取的是 0xA4 保持帧, 不是 0x81
    assert r.tick(0.13) == [1]
    assert r.hold_of(1) == hold        # 最后一次重发也仍是保持帧(不回落 0x81)
    assert r.tick(0.20) == []


def test_stop_repeat_without_hold_keeps_081():
    """V4/V43(或 V3 无当前角) 走原路径: 每 50ms 重发 0x81"""
    r = StopRepeater(interval_s=0.05, repeats=2)
    r.start(3, now=0.0)
    assert r.hold_of(3) is None
    assert r.tick(0.05) == [3]
    assert r.hold_of(3) is None
    assert r.tick(0.10) == [3]


def test_restart_or_cancel_clears_old_hold():
    r = StopRepeater(interval_s=0.05, repeats=2)
    hold = bytes.fromhex("A4006801C3BEFFFF")
    r.start(1, now=0.0, hold_frame=hold)
    r.cancel(1)
    assert r.hold_of(1) is None
    r.start(1, now=1.0, hold_frame=hold)
    r.start(1, now=2.0)                # 新一次无保持帧的停止必须清掉旧保持
    assert r.hold_of(1) is None
    assert r.tick(2.05) == [1]
