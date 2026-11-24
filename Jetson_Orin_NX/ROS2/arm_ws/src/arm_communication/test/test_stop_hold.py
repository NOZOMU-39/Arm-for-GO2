# -*- coding: utf-8 -*-
"""离线自检：停止保持（0x81 + V3 的 0xA4）、停止帧独立通道、失能顺序、驱动错误联锁。

2026-11-18 P0（日志/2026-11-18_新栈转产方案.md §1）之后新增。全部离线：
不打开设备、不发真帧、不需要 rclpy —— node.py 只做源码级防回归断言。

覆盖：
  1) V3 停止保持帧按旧栈 plan_hold_frame 语义生成（按协议能力，不按 motor_id）；
  2) StopRepeater 的 V3 行为：80 ms 后补 0xA4 保持帧、之后重发保持帧而不是 0x81；
  3) 停止帧独立通道：不受 TTL、不被 0x80 顶掉、不被普通帧替换、暂停照发；
  4) StopHoldTracker：只有**begin 之后的新角度帧**+低速才算停止，超时=报警；
  5) 0x9A 驱动错误位联锁：关键位拦运动、低压/过温只报警；
  6) node.py 接线：kind=3 立即回执、失能先停后 0x80、停止超时升级、0x70 只诊断。

    python -m pytest test/test_stop_hold.py -q
"""
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]          # .../arm_ws/src
PKG_ROOT = SRC / "arm_communication"
sys.path.insert(0, str(PKG_ROOT))
sys.path.insert(0, str(SRC / "arm_protocol"))
sys.path.insert(0, str(SRC / "arm_controller"))

from arm_controller.commands import (                                        # noqa: E402
    ANGLE_STALE_S, HOLD_SPD, absolute_angle_trust, plan_hold_frame,
)
from arm_controller.stop_guard import StopRepeater                          # noqa: E402
from arm_protocol.angles import out2rot, spd2rot                           # noqa: E402
from arm_protocol.bytes_ops import i32, u16                                # noqa: E402
from arm_protocol.capability import (                                       # noqa: E402
    ANGLE_SRC_MULTI_TURN, ANGLE_SRC_PHASE, from_registry,
)
from arm_communication.command import (                                    # noqa: E402
    CommandPort, PRIORITY_ALGORITHM, PRIORITY_REMOTE, PRIORITY_SAFETY, STOP_KIND,
)
from arm_communication.multi import MultiBusRunner                         # noqa: E402
from arm_communication.recovery import (                                   # noqa: E402
    HOLD_NONE, HOLD_PENDING, HOLD_STOPPED, HOLD_TIMEOUT, StopHoldTracker,)
from arm_communication.write_stats import (                                # noqa: E402
    CRITICAL_ERR_BITS, critical_drive_err, drive_err_block,)

NODE_PY = PKG_ROOT / "arm_communication" / "node.py"
T0 = 1000.0

STOP = bytes([0x81, 0, 0, 0, 0, 0, 0, 0])
DISABLE = bytes([0x80, 0, 0, 0, 0, 0, 0, 0])
POS = bytes.fromhex("A4002C01AFDBFFFF")
#: V3 停止保持帧（gear=1 dir=1 E0=0，当前角 10°，速度 60°/s）
HOLD_10 = bytes.fromhex("A4003C00E8030000")
#: 绝对位置帧要求「多圈来源 + 新鲜反馈」；单圈相位 / 陈旧的都该被拒
GOOD = {"angle_src": ANGLE_SRC_MULTI_TURN, "age_s": 0.05}


def _v3(**kw):
    m = {"proto": "V3", "gear": 1.0, "dir": 1, "E0": 0.0}
    m.update(kw)
    return m


# ---- 1. V3 停止保持帧（旧栈 plan_hold_frame 语义） ------------------------
def test_v3_hold_frame_bytes():
    frame, why = plan_hold_frame(_v3(), 10.0, v3_ready=True, **GOOD)
    assert frame == HOLD_10, frame.hex()
    assert "位置保持" in why
    # 0xA4 = 位置控制；DATA[1]=0；DATA[2..3]=速度 u16；DATA[4..7]=角度 i32(0.01°)
    assert frame[0] == 0xA4 and frame[1] == 0x00
    assert u16(frame, 2) == round(spd2rot(HOLD_SPD, _v3()))
    assert i32(frame, 4) == 1000


def test_v3_hold_frame_rejects_single_turn_phase_source():
    """单圈相位丢圈后差整圈 —— 绝不能拿来当保持目标（2026-11-24 #1 自转 60° 事故）。"""
    m = _v3()
    for src in (None, ANGLE_SRC_PHASE):
        frame, why = plan_hold_frame(m, 10.0, v3_ready=True,
                                     angle_src=src, age_s=0.05)
        assert frame is None, f"来源 {src} 不该生成保持帧"
        assert ("多圈" in why) or ("来源" in why), why


def test_v3_hold_frame_rejects_stale_angle():
    """陈旧角度 = 追一个过期目标：宁可只发 0x81。"""
    frame, why = plan_hold_frame(_v3(), 10.0, v3_ready=True,
                                 angle_src=ANGLE_SRC_MULTI_TURN,
                                 age_s=ANGLE_STALE_S + 0.5)
    assert frame is None and "陈旧" in why, why


def test_v3_hold_frame_prefers_multi_turn_firmware_angle():
    """给了 0x92 固件角就直接用它组帧：目标=电机自己报告的位置=零位移。"""
    m = _v3(gear=6.0, dir=-1, E0=-92.94)
    frame, why = plan_hold_frame(m, -0.72, v3_ready=True, rot_deg=-88.62, **GOOD)
    assert frame is not None, why
    assert abs(i32(frame, 4) / 100.0 - (-88.62)) < 0.01
    assert "0x92" in why, why


def test_v3_phase_does_not_clobber_calibrated_multi_turn():
    """0x92 先到 → 9C 首帧不得把多圈角压成单圈（否则整差 360° 电轴）。"""
    from arm_controller.track import V3Tracks, v3_apply_92, v3_on_phase
    m = _v3(gear=6.0, dir=-1, E0=-92.94)
    tr = V3Tracks()
    firmware = -88.62
    v3_apply_92(tr.of(1), m, firmware / 6.0 * (-1))
    enc = int(round((firmware % 360.0) / 360.0 * 65536))
    rot = v3_on_phase(tr.of(1), enc)
    assert abs(rot - firmware) < 1.0, f"首帧相位覆盖了多圈角: {rot} vs {firmware}"


def test_absolute_angle_trust_matrix():
    """协议能力决定"谁能当绝对目标"：V3 只认多圈角，V43/V44 两者都认。"""
    v3 = _v3()
    assert absolute_angle_trust(v3, ANGLE_SRC_MULTI_TURN, 0.01)[0] is True
    assert absolute_angle_trust(v3, ANGLE_SRC_PHASE, 0.01)[0] is False
    assert absolute_angle_trust(v3, None, 0.01)[0] is False
    assert absolute_angle_trust(v3, ANGLE_SRC_MULTI_TURN, None)[0] is False
    assert absolute_angle_trust(v3, ANGLE_SRC_MULTI_TURN, 99.0)[0] is False
    v44 = {"proto": "V44", "gear": 1.0, "dir": 1}
    assert absolute_angle_trust(v44, ANGLE_SRC_PHASE, 0.01)[0] is True
    unknown = {"proto": "XX9", "gear": 1.0, "dir": 1}
    assert absolute_angle_trust(unknown, ANGLE_SRC_PHASE, 0.01)[0] is False

def test_v4_v43_need_no_hold_frame():
    for proto in ("V44", "V43"):
        frame, why = plan_hold_frame({"proto": proto, "gear": 1.0, "dir": 1},
                                     10.0, v3_ready=True)
        assert frame is None and "本身即位置保持" in why


def test_v3_hold_frame_requires_feedback_and_phase():
    m = _v3()
    assert plan_hold_frame(m, None, v3_ready=True, **GOOD)[0] is None
    assert plan_hold_frame(m, float("nan"), v3_ready=True, **GOOD)[0] is None
    assert plan_hold_frame(m, 10.0, v3_ready=False, **GOOD)[0] is None


def test_hold_frame_follows_current_angle_and_gear():
    m = _v3(gear=2.0, dir=-1, E0=5.0)
    frame, _why = plan_hold_frame(m, 3.0, v3_ready=True, **GOOD)
    assert frame is not None
    # 目标角 = E0 + out2rot(当前显示角)，与 kind=1 的换算同一套
    assert abs(i32(frame, 4) / 100.0 - round(5.0 + out2rot(3.0, m), 2)) < 0.01


def test_hold_frame_ignores_limits():
    """越限位置也要顶得住：停止保持是安全指令，不走 limitBlock。"""
    m = _v3(limMinDeg=-1.0, limMaxDeg=1.0)
    frame, _why = plan_hold_frame(m, 40.0, v3_ready=True, **GOOD)
    assert frame is not None and frame[0] == 0xA4


# ---- 2. StopRepeater：V3 重发改发保持帧，不再发 0x81 ----------------------
def test_repeater_resends_hold_frame_for_v3():
    rep = StopRepeater(interval_s=0.05, repeats=3, hold_delay_s=0.08)
    rep.start(1, 100.0, hold_frame=HOLD_10)
    assert rep.pending() == [1]
    assert rep.tick(100.05) == [], "保持帧要等 80 ms（先让 0x81 生效）"
    assert rep.tick(100.09) == [1]
    assert rep.hold_of(1) == HOLD_10, "V3 重发必须是 0xA4 保持帧，不能再发 0x81"
    assert rep.tick(100.15) == [1]


def test_repeater_without_hold_resends_0x81():
    rep = StopRepeater(interval_s=0.05, repeats=2, hold_delay_s=0.08)
    rep.start(1, 100.0)
    assert rep.tick(100.05) == [1]
    assert rep.hold_of(1) is None


# ---- 3. 停止帧独立通道（CommandPort） --------------------------------------
def test_stop_frame_survives_ttl():
    port = CommandPort({1: 0.0}, default_ttl_ms=1.0)
    t0 = time.monotonic_ns()
    assert port.submit_ex(1, STOP, priority=PRIORITY_SAFETY,
                          kind=STOP_KIND, now_ns=t0).ok
    out = port.due(now_ns=t0 + 50_000_000)      # 50 ms 后：普通帧早该过期
    assert [it.frame for it in out] == [STOP], "停止帧不许被 TTL 静默过期"
    assert port.stats()["expired"] == 0
    assert port.stats()["stop_pending"] == 0


def test_disable_does_not_displace_queued_stop():
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    assert port.submit_ex(1, STOP, priority=PRIORITY_SAFETY, kind=STOP_KIND).ok
    assert port.submit_ex(1, DISABLE, priority=PRIORITY_SAFETY, kind="disable").ok
    first = port.due()
    assert [it.frame[0] for it in first] == [0x81], "先停止，后失能"
    assert port.stats()["stop_pending"] == 0 and port.stats()["queued"] == 1
    port.note_sent(1)
    second = port.due()
    assert [it.frame[0] for it in second] == [0x80], "0x81 发过之后 0x80 才许出"


def test_position_frame_rejected_while_stop_pending():
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    port.submit_ex(1, STOP, priority=PRIORITY_SAFETY, kind=STOP_KIND)
    res = port.submit_ex(1, POS, priority=PRIORITY_ALGORITHM)
    assert res.ok is False and res.reason == "outranked_by_priority_0"
    assert port.stats()["drop_reasons"]["outranked_by_stop"] == 1
    assert [it.frame[0] for it in port.due()] == [0x81]


def test_queued_position_frame_dropped_when_stop_arrives():
    """停止之后不得再补发旧目标：队列里同台的低优先级帧作废。"""
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    port.submit_ex(1, POS, priority=PRIORITY_ALGORITHM, kind="1")
    port.submit_ex(1, STOP, priority=PRIORITY_SAFETY, kind=STOP_KIND)
    assert [it.frame[0] for it in port.due()] == [0x81]
    assert port.stats()["drop_reasons"]["superseded_by_stop"] == 1
    assert port.stats()["replaced"] == 1


def test_new_stop_replaces_old_stop():
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    port.submit_ex(1, STOP, priority=PRIORITY_SAFETY, kind=STOP_KIND)
    port.submit_ex(1, HOLD_10, priority=PRIORITY_SAFETY, kind=STOP_KIND)
    assert [it.frame for it in port.due()] == [HOLD_10]
    assert port.stats()["drop_reasons"]["stop_replaced"] == 1


def test_stop_frame_passes_pause_filter_but_position_does_not():
    port = CommandPort({1: 0.0, 2: 0.0}, default_ttl_ms=500.0)
    port.submit_ex(1, STOP, priority=PRIORITY_SAFETY, kind=STOP_KIND)
    port.submit_ex(2, POS, priority=PRIORITY_ALGORITHM, kind="1")
    out = port.due(max_priority=PRIORITY_SAFETY)   # 暂停中只放安全帧
    assert [it.frame[0] for it in out] == [0x81]
    assert port.stats()["queued"] == 1


def test_stop_lane_is_one_frame_per_tick():
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    port.submit_ex(1, STOP, priority=PRIORITY_SAFETY, kind=STOP_KIND)
    port.submit_ex(1, DISABLE, priority=PRIORITY_SAFETY, kind="disable")
    assert len(port.due()) == 1, "同一拍同一台只发一条：停止帧占位"


def test_stop_frame_priority_is_forced_to_safety():
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    port.submit_ex(1, STOP, priority=PRIORITY_REMOTE, kind=STOP_KIND)
    assert [it.priority for it in port.due()] == [PRIORITY_SAFETY]


# ---- 4. StopHoldTracker：停住没有 -----------------------------------------
def test_hold_confirmed_only_when_angle_and_speed_settle():
    tr = StopHoldTracker(timeout_s=1.0, settle_s=0.12, eps_deg=0.3, max_speed_dps=2.0)
    tr.begin(1, T0, angle=10.0)
    assert tr.state(1) == HOLD_PENDING and tr.active(1)
    # recv_ts 必须是 begin 之后的角度帧采样时刻（node 传 0x9C/0x92 到达时刻）
    assert tr.observe(1, T0 + 0.15, 10.9, spd=15.0,
                      recv_ts=T0 + 0.14) == HOLD_PENDING, "还在动，不能算停住"
    assert tr.observe(1, T0 + 0.30, 10.95, spd=0.2, recv_ts=T0 + 0.29) == HOLD_STOPPED
    assert tr.stopped(1) is True
    assert "位移" in tr.reason(1)


def test_hold_requires_speed_low_even_if_angle_stable():
    tr = StopHoldTracker(settle_s=0.1, eps_deg=0.5, max_speed_dps=2.0)
    tr.begin(1, T0)
    tr.observe(1, T0 + 0.05, 10.0, spd=0.0, recv_ts=T0 + 0.05)
    assert tr.observe(1, T0 + 0.2, 10.0, spd=40.0,
                      recv_ts=T0 + 0.19) == HOLD_PENDING


def test_hold_ignores_repeated_angle_frames():
    """角度帧断了、值停在原处：不能当成"停住"证据（否则拿假证据去放行 0x80）。"""
    tr = StopHoldTracker(timeout_s=1.0, settle_s=0.1, eps_deg=0.3, max_speed_dps=2.0)
    tr.begin(1, T0, angle=10.0)
    # 第一帧新角度：位移 0.5° > eps → 窗口前移（还在动）
    assert tr.observe(1, T0 + 0.1, 10.5, spd=1.0,
                      recv_ts=T0 + 0.09) == HOLD_PENDING
    # 之后角度帧断了：同一个 recv_ts 的旧值反复喂，不许当成"角度没变=停住"
    for k in range(6):
        assert tr.observe(1, T0 + 0.2 + 0.1 * k, 10.5, spd=0.0,
                          recv_ts=T0 + 0.09) == HOLD_PENDING
    assert tr.stopped(1) is False, "没有新的角度帧就不许判停住"
    assert tr.poll(1, T0 + 1.01) == HOLD_TIMEOUT


def test_hold_accepts_fresh_angle_frames():
    tr = StopHoldTracker(settle_s=0.1, eps_deg=0.3, max_speed_dps=2.0)
    tr.begin(1, T0, angle=10.0)
    assert tr.observe(1, T0 + 0.12, 10.05, spd=0.1,
                      recv_ts=T0 + 0.11) == HOLD_STOPPED


def test_hold_requires_frame_timestamp():
    """recv_ts 缺失 = 这一拍没有新角度帧：不许用旧角度累出"停住"窗口。

    2026-11-18 P2 复盘补的洞：旧实现把 recv_ts=None 当成"不去重"，同一个旧角度
    反复喂也能判 STOPPED，再拿它放行 0x80（无抱闸=自由落体）。
    """
    tr = StopHoldTracker(timeout_s=0.5, settle_s=0.1)
    tr.begin(1, T0, angle=10.0)
    for k in range(8):
        assert tr.observe(1, T0 + 0.1 * (k + 1), 10.0, spd=0.0) == HOLD_PENDING
    assert tr.stopped(1) is False, "没有角度帧采样时刻就不许判停住"
    assert tr.poll(1, T0 + 0.51) == HOLD_TIMEOUT


def test_hold_rejects_frame_sampled_before_begin():
    """begin 之前的旧角度帧不能证明"发完停止帧之后没动"（慢一拍的兜底）。"""
    tr = StopHoldTracker(timeout_s=1.0, settle_s=0.1)
    tr.begin(1, T0, angle=10.0)
    assert tr.observe(1, T0 + 0.15, 10.0, spd=0.0,
                      recv_ts=T0 - 0.05) == HOLD_PENDING
    assert tr.stopped(1) is False
    assert tr.poll(1, T0 + 1.01) == HOLD_TIMEOUT


def test_hold_timeout_without_feedback():
    tr = StopHoldTracker(timeout_s=1.0)
    tr.begin(1, T0)
    tr.note_frame(1, ok=False)
    assert tr.poll(1, T0 + 0.5) == HOLD_PENDING
    assert tr.poll(1, T0 + 1.01) == HOLD_TIMEOUT
    assert "无角度反馈" in tr.reason(1)
    assert "停止帧 1 次" in tr.reason(1) and "发送失败 1 次" in tr.reason(1)
    assert tr.stopped(1) is False, "超时不等于停住，失能门槛必须关着"


def test_hold_cancel_clears_gate():
    tr = StopHoldTracker()
    tr.begin(1, T0, angle=1.0)
    tr.cancel(1)
    assert tr.state(1) == HOLD_NONE and tr.stopped(1) is False


def test_hold_snapshot_counts_online_only():
    tr = StopHoldTracker(settle_s=0.05)
    tr.begin(1, T0, angle=1.0)
    tr.observe(1, T0 + 0.1, 1.0, spd=0.0, recv_ts=T0 + 0.09)   # 1 号：停住
    tr.begin(2, T0, angle=2.0)                     # 2 号：还在等
    tr.begin(3, T0, angle=3.0)                     # 3 号：离线
    tr.poll(1, T0 + 0.1)
    snap = tr.snapshot(T0 + 0.2, online=[1, 2])
    assert snap["stopped"] == 1 and snap["pending"] == 2
    assert snap["online"] == 2
    assert snap["online_pending"] == 1 and snap["offline_pending"] == 1
    assert snap["online_stopped"] == 1


# ---- 5. 0x9A 驱动错误联锁 -------------------------------------------------
def test_critical_drive_errors_block_motion():
    for bit in (0x0002, 0x0008, 0x0010, 0x0040, 0x0100, 0x2000):
        blocked, why = drive_err_block(bit, "V3")
        assert blocked, hex(bit)
        assert why.startswith("驱动保护未清")
    blocked, _ = drive_err_block(0x4000, "V44")
    assert blocked


def test_low_voltage_and_overtemp_do_not_block_motion():
    for bit in (0x0004, 0x1000, 0x0800, 0x0080):
        assert drive_err_block(bit, "V44")[0] is False, hex(bit)
    assert drive_err_block(0, "V44")[0] is False


def test_v3_mask_excludes_v44_only_bits():
    assert critical_drive_err(0x4000, "V3") == 0
    assert critical_drive_err(0x4000, "V44") == 0x4000
    assert CRITICAL_ERR_BITS["V3"] & 0x0010 and CRITICAL_ERR_BITS["V44"] & 0x0010


# ---- 6. 经 MultiBusRunner 的端到端顺序（假总线） ---------------------------
class _Pool(object):
    def __init__(self):
        self.tx = []

    def set_devices(self, devices):
        pass

    def open_all(self):
        return {}

    def rescan(self):
        return [], []

    def paths(self):
        return ["/dev/fake32"]

    def stats(self):
        return {"buses": self.paths(), "down": {}, "tx": len(self.tx), "rx": 0,
                "per_bus": {}}

    def collect(self, timeout=0.0):
        return []

    def close(self):
        pass

    def send(self, path, can_id, data):
        self.tx.append((can_id, bytes(data)))
        return time.monotonic_ns()

    def frames(self, mid):
        return [d for cid, d in self.tx if cid == 0x140 + mid]


def _runner(motors=((1, "V3"),)):
    reg = [{"id": mid, "name": "m%d" % mid, "proto": proto} for mid, proto in motors]
    profile = {"version": 1, "defaults": {"dynamic_hz": 150.0},
               "motors": {str(mid): {"min_self_gap_ms": 0.0, "reply_window_ms": 0.0}
                          for mid, _ in motors}}
    runner = MultiBusRunner(from_registry(reg, profile), allow_write=True, quiet=True)
    runner.pool = _Pool()
    runner.port = CommandPort({mid: 0.0 for mid, _ in motors}, default_ttl_ms=50.0)
    runner.assigned.mapping = {mid: "/dev/fake32" for mid, _ in motors}
    return runner


def test_runner_sends_stop_then_disable_in_order():
    runner = _runner()
    assert runner.submit_command(1, STOP, priority=PRIORITY_SAFETY,
                                 kind=STOP_KIND).ok
    assert runner.submit_command(1, DISABLE, priority=PRIORITY_SAFETY,
                                 kind="disable").ok
    runner._service_write_path(time.perf_counter_ns())
    assert [d[0] for d in runner.pool.frames(1)] == [0x81]
    runner._service_write_path(time.perf_counter_ns())
    assert [d[0] for d in runner.pool.frames(1)] == [0x81, 0x80]


def test_runner_stop_frame_not_expired_by_port_ttl():
    """端口 TTL=1 ms：停止帧仍然发得出去；同批的普通帧照常过期（对照）。"""
    runner = _runner(((1, "V3"), (2, "V44")))
    runner.port = CommandPort({1: 0.0, 2: 0.0}, default_ttl_ms=1.0)
    assert runner.submit_command(1, STOP, priority=PRIORITY_SAFETY,
                                 kind=STOP_KIND).ok
    assert runner.submit_command(2, POS, priority=PRIORITY_ALGORITHM,
                                 kind="1").ok
    time.sleep(0.02)                       # 远超 1 ms TTL
    runner._service_write_path(time.perf_counter_ns())
    assert [d[0] for d in runner.pool.frames(1)] == [0x81], "停止帧不许被 TTL 过期"
    assert runner.pool.frames(2) == [], "普通帧过期是预期行为"
    assert runner.port.stats()["expired"] == 1


# ---- 7. node.py 接线（源码级防回归） -------------------------------------
def _node_src():
    return NODE_PY.read_text(encoding="utf-8")


def test_node_uses_plan_hold_frame_for_v3_stop():
    src = _node_src()
    assert "from arm_controller.commands import plan_command, plan_hold_frame" in src
    assert "rot_deg=st.rotDeg" in src, "保持帧必须优先用 0x92 多圈固件角"
    assert "age_s=self._angle_age(mid)" in src, "保持帧必须带反馈新鲜度"
    assert "self._warp.get(int(mid)) is not None" in src, "丢圈判决必须拦住保持帧"
    assert "hold_frame=hold" in src, "重发必须把保持帧交给 StopRepeater"
    assert "hold_of(mid)" in src, "重发时要取保持帧而不是永远发 0x81"
    assert "0xA4 位置保持帧" in src


def test_node_stop_frames_use_independent_channel_and_check_receipt():
    src = _node_src()
    assert "kind=STOP_KIND" in src
    assert src.count("allow_stop_when_disabled=True") >= 2
    assert "self._hold.note_frame(mid, sent)" in src
    assert "STOP 重发" in src and "未发出" in src


def test_node_has_no_0x70_gate_and_no_delayed_kind3_result():
    src = _node_src()
    assert "_recovery" not in src, "0x70 恢复门必须删干净"
    assert "recovering" not in src
    assert "self.probe_timer" in src and "def _tick_probe" in src
    k3 = src[src.index("if kind == 3:\n            # 停止保持即恢复上力"):]
    assert "self._armed[mid] = True" in k3
    assert "self._recovery" not in k3
    sent_at = k3.index("sent = self._send(mid, frame,")
    ok_at = k3.index("self._cmd_result(seq, mid, kind, True, why)")
    assert sent_at < ok_at, "kind=3 的 ok 回执在帧发出后立刻给，不延迟"


def test_node_probe_is_diagnostic_only():
    src = _node_src()
    tp = src[src.index("def _tick_probe"):src.index("def _tick_disables")]
    assert "reading=True" in tp
    assert "self._armed" not in tp and "_cmd_result" not in tp
    assert "仅诊断" in tp


def test_node_disable_sends_stop_before_0x80():
    src = _node_src()
    i4 = src.index("if kind == 4:")
    block = src[i4:src.index("if kind == 7:", i4)]
    assert "_send_stop_and_repeat(mid)" in block
    assert "_disable_wait[mid]" in block
    assert "bytes([0x80" not in block, "kind=4 不得直接发 0x80，必须先停并确认"
    finish = src[src.index("def _finish_disable"):src.index("def _tick_moves")]
    assert "bytes([0x80" in finish
    assert "_cancel_stop_repeat(mid)" in finish, "0x80 之后不能再补 0x81"
    assert finish.index("_cancel_stop_repeat(mid)") < finish.index("bytes([0x80")


def test_node_hold_tick_escalates_and_counts_online():
    src = _node_src()
    th = src[src.index("def _tick_hold"):src.index("def _finish_disable")]
    assert "HOLD_STOPPED" in th and "HOLD_TIMEOUT" in th and "HOLD_NONE" in th
    assert "request_stop(" in th, "停止未确认要升级整臂停止"
    assert "物理断电" in th or "急停" in th
    assert "online" in th and "无抱闸" in th


def test_node_motion_blocked_by_drive_err_and_disable_wait():
    src = _node_src()
    assert src.count("drive_err_block(") >= 2, "命令通道与算法通道都要联锁"
    assert "失能流程进行中" in src
    assert "motor_id == 3" not in src and "mid == 3" not in src, "不许给 #3 开特判"
