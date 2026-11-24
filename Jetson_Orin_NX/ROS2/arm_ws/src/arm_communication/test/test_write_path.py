# -*- coding: utf-8 -*-
"""离线自检：写路径回执 / 安全帧优先 / 暂停不丢安全帧 / 过期可见 / 事故四帧。

2026-11-18 写路径事故复盘（日志/2026-11-18_写路径事故.md）之后新增。全部离线：
不打开设备、不发真帧、不需要 rclpy——node.py 只做源码级防回归断言。

    python -m pytest test/test_write_path.py -q
"""
import json
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]          # .../arm_ws/src
PKG_ROOT = SRC / "arm_communication"
sys.path.insert(0, str(PKG_ROOT))
sys.path.insert(0, str(SRC / "arm_protocol"))
sys.path.insert(0, str(SRC / "arm_controller"))

from arm_protocol.capability import from_registry                       # noqa: E402
from arm_communication.command import (                                 # noqa: E402
    CommandPort, PRIORITY_ALGORITHM, PRIORITY_SAFETY, SubmitResult)
from arm_communication.multi import MultiBusRunner                      # noqa: E402
from arm_communication.write_stats import (                              # noqa: E402
    ERROR_ALARM, ERROR_COMM, ERROR_OK, TxStats, error_flag)

#: 事故当夜的四条位置帧（A4 00 ...），组帧由 arm_controller 负责，本层只透传。
GOLDEN_FRAMES = [
    bytes.fromhex("A4002C01AFDBFFFF"),
    bytes.fromhex("A400320038A7FFFF"),
    bytes.fromhex("A400320013CFFFFF"),
    bytes.fromhex("A400320046FDFFFF"),
]

STOP_FRAME = bytes([0x81, 0, 0, 0, 0, 0, 0, 0])
DISABLE_FRAME = bytes([0x80, 0, 0, 0, 0, 0, 0, 0])
ENABLE_FRAME = bytes([0x88, 0, 0, 0, 0, 0, 0, 0])


class WritePool(object):
    """假总线：记录发出的每一帧；可指定命令字抛 OSError（模拟单主冲突/EAGAIN）。"""

    def __init__(self, fail_on=()):
        self.tx = []                 # [(can_id, payload)]
        self.fail_on = set(fail_on)
        self.devices = ["/dev/fake32"]

    def set_devices(self, devices):
        pass

    def open_all(self):
        return {}

    def rescan(self):
        return [], []

    def paths(self):
        return list(self.devices)

    def down(self):
        return {}

    def stats(self):
        return {"buses": self.paths(), "down": {}, "tx": len(self.tx), "rx": 0,
                "per_bus": {}}

    def collect(self, timeout=0.0):
        return []

    def close(self):
        pass

    def send(self, path, can_id, data):
        if can_id in self.fail_on:
            raise OSError(11, "Resource temporarily unavailable")
        self.tx.append((can_id, bytes(data)))
        return time.monotonic_ns()

    def frames(self, mid):
        return [d for cid, d in self.tx if cid == 0x140 + mid]


def _book(motors=((1, "V3"), (2, "V44"), (3, "V44"), (4, "V44"))):
    reg = [{"id": mid, "name": f"m{mid}", "proto": proto} for mid, proto in motors]
    profile = {
        "version": 1,
        "defaults": {"dynamic_hz": 150.0},
        "motors": {str(mid): {"min_self_gap_ms": 0.0, "reply_window_ms": 0.0}
                   for mid, _ in motors},
    }
    return from_registry(reg, profile)


def _runner(allow_write=True, motors=((1, "V3"), (2, "V44"), (3, "V44"), (4, "V44"))):
    runner = MultiBusRunner(_book(motors), allow_write=allow_write, quiet=True)
    runner.pool = WritePool()
    runner.port = CommandPort({m[0]: 0.0 for m in motors}, default_ttl_ms=500.0)
    runner.assigned.mapping = {m[0]: "/dev/fake32" for m in motors}
    return runner


def _drain(runner, rounds=6):
    """反复服务写路径，直到队列空（每轮 1 ms 间隔，避免同台间隔/时钟粒度）。"""
    for _ in range(rounds):
        runner._service_write_path(time.perf_counter_ns())
        if not runner.port.stats()["queued"]:
            break
        time.sleep(0.001)


# ---- 1. error 语义（0/1/2，不再恒 0） ------------------------------------
def test_error_flag_semantics():
    assert error_flag(online=True, alarm=None, drive_err=0) == ERROR_OK == 0
    assert error_flag(online=False, alarm=None, drive_err=0) == ERROR_COMM == 1
    assert error_flag(online=True, alarm={"ang": True}, drive_err=0) == ERROR_ALARM == 2
    assert error_flag(online=True, alarm={"ang": False, "iq": False}, drive_err=0) == 0
    # 0x9A 的 err 位：在线但有驱动错误位 → 2（不另开档位，沿用旧 controller 契约）
    assert error_flag(online=True, alarm=None, drive_err=0x0002) == ERROR_ALARM == 2


# ---- 2. 回执计数 ----------------------------------------------------------
def test_tx_stats_counts_and_snapshot_is_json():
    st = TxStats()
    st.ok(1, 0xA4)
    st.ok(1, 0xA4)
    st.fail(2, 0x81, "motor_disabled", "stop")
    snap = st.snapshot()
    assert (snap["tx_ok"], snap["tx_fail"]) == (2, 1)
    assert snap["per_motor"]["1"]["0xA4"] == {"ok": 2, "fail": 0}
    assert snap["per_motor"]["2"]["0x81"] == {"ok": 0, "fail": 1}
    assert snap["fail_reasons"]["motor_disabled"] == 1
    assert snap["recent_fail"][0]["reason"] == "motor_disabled"
    json.dumps(snap, ensure_ascii=False)      # 必须能直接发布


# ---- 3. 入队回执：每种拒绝都带原因 ---------------------------------------
def test_submit_receipts_are_explicit():
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    assert isinstance(port.submit_ex(1, STOP_FRAME), SubmitResult)
    assert port.submit_ex(1, STOP_FRAME).ok is True
    assert port.submit_ex(9, STOP_FRAME).reason == "unknown_motor"
    assert port.submit_ex(1, b"").reason == "empty_frame"
    port.latch(True)
    assert port.submit_ex(1, STOP_FRAME).reason == "latched"
    assert port.stats()["drop_reasons"]["latched"] == 1
    assert port.stats()["rejected_latched"] == 1


def test_runner_submit_rejects_are_explicit():
    ro = _runner(allow_write=False)
    res = ro.submit_command(1, GOLDEN_FRAMES[0])
    assert res.ok is False and res.reason == "allow_write_off"

    rw = _runner()
    rw.write_allowed = {1}          # 盲发现电机不进写白名单
    res = rw.submit_command(2, GOLDEN_FRAMES[1])
    assert res.ok is False and res.reason == "blind_discovered"

    rw.set_disabled(1, True)
    assert rw.submit_command(1, GOLDEN_FRAMES[0]).reason == "motor_disabled"
    # 失能闸只拦 0x81；0x80(重复失能) 仍放行
    assert rw.submit_command(1, DISABLE_FRAME).ok is True
    assert rw.submit_rejects["motor_disabled"] == 1


# ---- 4. 队列语义：安全帧优先、0x88 顶不掉 0x81、TTL 过期可见 -------------
def test_safety_frame_wins_over_position_frame():
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    port.submit_ex(1, GOLDEN_FRAMES[0], priority=PRIORITY_ALGORITHM, kind="1")
    port.submit_ex(1, STOP_FRAME, priority=PRIORITY_SAFETY, kind="3")
    out = port.due()
    assert [it.frame[0] for it in out] == [0x81]


def test_same_priority_later_stop_replaces_enable():
    """事故同型：0x88 先入队、0x81 后到，同级后来者必须赢，不能反过来。"""
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    port.submit_ex(1, ENABLE_FRAME, priority=PRIORITY_SAFETY, kind="enable")
    port.submit_ex(1, STOP_FRAME, priority=PRIORITY_SAFETY, kind="3")
    out = port.due()
    assert [it.frame[0] for it in out] == [0x81]
    assert port.stats()["replaced"] == 1


def test_lower_priority_submit_is_dropped_with_reason():
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    port.submit_ex(1, STOP_FRAME, priority=PRIORITY_SAFETY, kind="3")
    res = port.submit_ex(1, GOLDEN_FRAMES[0], priority=PRIORITY_ALGORITHM, kind="1")
    assert res.ok is False and res.reason.startswith("outranked_by_priority_")
    stats = port.stats()
    assert stats["dropped_outranked"] == 1
    assert stats["drop_reasons"]["outranked"] == 1


def test_ttl_expiry_is_visible():
    # 用显式 now_ns 判过期：Windows 的 monotonic 粒度约 15 ms，sleep 5 ms 不可靠。
    port = CommandPort({1: 0.0}, default_ttl_ms=1.0)
    t0 = time.monotonic_ns()
    port.submit_ex(1, GOLDEN_FRAMES[0], kind="1", now_ns=t0)
    assert port.due(now_ns=t0 + 50_000_000) == []
    stats = port.stats()
    assert stats["expired"] == 1
    drop = stats["recent_drops"][-1]
    assert drop["reason"] == "expired" and drop["motor_id"] == 1
    assert drop["cmd"] == 0xA4 and drop["kind"] == "1"


# ---- 5. 暂停：安全帧照发，普通帧留在队列（不丢） -------------------------
def test_pause_keeps_safety_frame_and_defers_position_frame():
    runner = _runner()
    runner.pause(60.0)
    # 走两台：0x80 给 #1（安全级，暂停中照发），0xA4 给 #2（普通级，推迟不丢）。
    # 同台时普通帧会被"一台一条"顶掉并回 outranked —— 那是可见拒绝，不属于本用例。
    assert runner.submit_command(1, DISABLE_FRAME, priority=PRIORITY_SAFETY,
                                 kind="4").ok is True
    assert runner.submit_command(2, GOLDEN_FRAMES[0], priority=PRIORITY_ALGORITHM,
                                 kind="1").ok is True
    runner._service_write_path(time.perf_counter_ns(), poll_silence=False)

    assert [f[0] for f in runner.pool.frames(1)] == [0x80], "暂停期间安全帧必须照发"
    assert runner.pool.frames(2) == []
    assert runner.port.stats()["queued"] == 1, "普通帧不能被丢掉"
    assert runner.port.stats()["deferred_priority"] >= 1

    runner.pause(0.0)
    _drain(runner)
    assert runner.pool.frames(2) == [GOLDEN_FRAMES[0]], "恢复后普通帧应补发"
    assert [f[0] for f in runner.pool.frames(1)] == [0x80]


def test_pause_does_not_swallow_stop_frame():
    """设零/复位暂停窗口里，已闩锁的 0x81 停止也必须照发（原实现直接 return）。"""
    runner = _runner()
    runner.pause(60.0)
    runner.safety = None            # 只看队列路径：安全优先级就是 0x81
    runner.submit_command(1, STOP_FRAME, priority=PRIORITY_SAFETY, kind="3")
    runner._service_write_path(time.perf_counter_ns(), poll_silence=False)
    assert [f[0] for f in runner.pool.frames(1)] == [0x81]


# ---- 6. 失败可见：bus 为空 / 总线异常 ------------------------------------
def test_unmapped_bus_is_counted_not_silent():
    runner = _runner()
    runner.assigned.mapping.clear()          # 该台没有落位总线
    runner.submit_command(1, GOLDEN_FRAMES[0], kind="1")
    runner._service_write_path(time.perf_counter_ns())
    assert runner.pool.tx == []
    assert runner.tx_fail[(1, 0xA4)] == 1
    assert runner.tx_fail_last[(1, 0xA4)] == "unmapped_bus"
    assert runner.write_stats()["tx_fail"] == 1
    assert runner.port.stats()["queued"] == 0


def test_bus_error_is_counted_not_raised():
    runner = _runner()
    runner.pool = WritePool(fail_on={0x141})   # 该台发送抛 OSError（EAGAIN/单主冲突）
    assert runner.submit_command(1, GOLDEN_FRAMES[0], kind="1").ok is True
    runner._service_write_path(time.perf_counter_ns())   # 不能把总线线程抛死
    assert runner.tx_fail[(1, 0xA4)] == 1
    assert runner.tx_fail_last[(1, 0xA4)].startswith("bus_error:")
    assert runner.pool.tx == []


# ---- 7. 事故四帧：逐帧字节不变、无任何附加帧 -----------------------------
def test_golden_frames_pass_through_unchanged():
    """事故当夜发往 #1 的四条位置帧：顺序、字节都不许被写路径改动/插队。"""
    runner = _runner()
    for i, frame in enumerate(GOLDEN_FRAMES, start=1):
        res = runner.submit_command(1, frame, priority=PRIORITY_ALGORITHM,
                                    kind="1", source="joint")
        assert res.ok, f"第 {i} 帧未进队列: {res.reason}"
        for _ in range(4):
            runner._service_write_path(time.perf_counter_ns())
            if len(runner.pool.frames(1)) >= i:
                break
            time.sleep(0.001)
        assert runner.pool.frames(1)[i - 1] == frame, f"第 {i} 帧字节被改动"

    assert len(runner.pool.tx) == 4, "写路径不得自己补任何帧（尤其 0x88）"
    assert [d for _, d in runner.pool.tx] == GOLDEN_FRAMES
    assert [d[0] for _, d in runner.pool.tx] == [0xA4] * 4
    assert runner.write_stats()["tx_ok"] == 4
    assert runner.write_stats()["tx_fail"] == 0
    assert runner.port.stats()["sent"] == 4


def test_no_enable_frame_injected_by_write_path():
    """0x88 不是自动帧：不提交就不该出现在总线上（事故的触发条件之一）。"""
    runner = _runner()
    runner.submit_command(1, GOLDEN_FRAMES[0], kind="1")
    _drain(runner)
    assert [f[0] for f in runner.pool.frames(1)] == [0xA4]


# ---- 8. node.py 源码级防回归（node 需要 rclpy，不能直接导入） ------------
def test_node_source_has_no_auto_enable_injection():
    src = (PKG_ROOT / "arm_communication" / "node.py").read_text(encoding="utf-8")
    assert "bytes([0x88" not in src, "本层不得自己拼 0x88 帧"
    assert "自动补一帧 0x88" in src, "删除处应留复盘注释，防止再被加回来"
    assert "if kind in (1, 2, 3, 5, 6) and self._armed.get(mid) is False" not in src
    assert "enable0x88" in src, "显式使能必须由能力档案声明"
    # 安全帧优先级：kind=3/4/7 走 PRIORITY_SAFETY
    assert "if kind in (3, 4, 7) else PRIORITY_ALGORITHM" in src
    # 失败必须回 cmd_result（ok=false 带原因）
    assert "未发出：" in src and "self._cmd_result(seq, mid, int(kind_num" in src


def test_multi_source_has_no_auto_enable_frame():
    src = (PKG_ROOT / "arm_communication" / "multi.py").read_text(encoding="utf-8")
    assert "bytes([0x88" not in src


# ---- 9. 失能闸：停止帧必须能上总线（2026-11-20 #1 点动自锁回归） -----------
def test_stop_frame_passes_disabled_gate_on_bus():
    """失能状态下，安全级 0x81 必须真的发出去，而不是只"进了队列"。

    2026-11-20 现场（/arm/write_stats: 0x81 ok18/fail10、latched=26、整臂
    mode=6/lock_reason=4）：入队侧 submit_command 已放行停止帧，但发送侧
    _send_frame 的失能闸没有 allow 参数，帧在总线上被拦；node 的
    StopHoldTracker 拿"入队成功"当"已发出"，1 s 后判"未确认停住"→ 整臂闩锁，
    界面再把它误报成"掉电"。这条用例锁死"入队成功 == 真的上总线"。
    """
    runner = _runner()
    runner.set_disabled(1, True)
    assert runner.submit_command(1, STOP_FRAME, priority=PRIORITY_SAFETY,
                                 kind="3", allow_stop_when_disabled=True).ok is True
    _drain(runner)
    assert [f[0] for f in runner.pool.frames(1)] == [0x81], "停止帧必须真的上总线"
    assert runner.stop_tx_fail.get(1, 0) == 0


def test_stop_frame_still_blocked_when_priority_is_not_safety():
    """非安全优先级的 0x81 仍必须被失能闸拦下：那才是"会重新上力"的那一帧。"""
    runner = _runner()
    runner.set_disabled(1, True)
    assert runner.submit_command(1, STOP_FRAME, priority=PRIORITY_ALGORITHM,
                                 kind="1", allow_stop_when_disabled=True).ok is True
    _drain(runner)
    assert runner.pool.frames(1) == []
    assert runner.tx_fail_last.get((1, 0x81)) == "motor_disabled"


def test_stop_bus_failure_is_visible_to_hold_tracker():
    """停止帧真没上总线时，stop_tx_fail 必须记账（node 拿它回喂 StopHoldTracker）。"""
    runner = _runner()
    runner.pool = WritePool(fail_on={0x141})      # #1 发送抛 OSError
    assert runner.submit_command(1, STOP_FRAME, priority=PRIORITY_SAFETY,
                                 kind="3", allow_stop_when_disabled=True).ok is True
    runner._service_write_path(time.perf_counter_ns())
    assert runner.pool.tx == []
    assert runner.stop_tx_fail.get(1, 0) == 1


def test_tick_stops_short_circuits_when_port_latched():
    """闩锁后 StopRepeater 不再重发：否则每 tick 刷一条假 SEND-FAIL（#1 现场 11 条）。

    node.py 需要 rclpy 不能直接导入，这里做源码级防回归（与本节其它用例同一手法）。
    """
    src = (PKG_ROOT / "arm_communication" / "node.py").read_text(encoding="utf-8")
    assert 'getattr(_port, "latched", False)' in src
    assert "runner.stop_tx_fail" in src or "self.runner.stop_tx_fail" in src