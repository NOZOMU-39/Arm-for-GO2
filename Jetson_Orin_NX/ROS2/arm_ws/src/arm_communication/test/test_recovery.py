# -*- coding: utf-8 -*-
"""离线自检：0x70/0x9A 诊断探针（2026-11-18 P0 之后**只诊断，不再当放行门**）。

背景：task-10/11 曾用"0x81 之后 0x70 读到 runmode==3 才放行 preArm/位置帧"当恢复门。
2026-11-18 转产方案 §1 判定这是回归（V3 的 0x81 只停不保持，拿 runmode 当硬门会把
正常 preArm 也挡掉）：门已删，node.py 只用 0x70/0x9A 记录驱动自报模式与错误位，
结果写日志与 /arm/write_stats，绝不改 armed、不压迟 cmd_result、不拒运动帧。

本文件验证 ModeProbe 的判据本身（runmode==3 且本窗口内 0x9A err==0 → ok，其余
failed/超时），以及 node.py 里它只做诊断：没有 recovering 拒绝、没有延迟回执。

    python -m pytest test/test_recovery.py -q
"""
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]          # .../arm_ws/src
PKG_ROOT = SRC / "arm_communication"
sys.path.insert(0, str(PKG_ROOT))
sys.path.insert(0, str(SRC / "arm_protocol"))
sys.path.insert(0, str(SRC / "arm_controller"))

from arm_protocol import build as arm_build                              # noqa: E402
from arm_protocol.capability import from_registry                       # noqa: E402
from arm_communication.command import CommandPort                       # noqa: E402
from arm_communication.multi import MultiBusRunner                      # noqa: E402
from arm_communication.recovery import (                                # noqa: E402
    MODE_POSITION, QUERY_70, STATE_FAILED, STATE_NONE, STATE_OK, STATE_PENDING,
    ModeProbe)

NODE_PY = SRC / "arm_communication" / "arm_communication" / "node.py"
T0 = 1000.0


def _probe(timeout_s=2.0, interval_s=0.15):
    return ModeProbe(timeout_s=timeout_s, interval_s=interval_s)


# ---- 协议帧本身 -----------------------------------------------------------
def test_query_frame_matches_manual_and_builders():
    """手册 2.26：D0=0x70，D1..D7=NULL；与 arm_protocol 的通用只读组帧同字节。"""
    assert QUERY_70 == bytes.fromhex("7000000000000000")
    assert QUERY_70 == arm_build.v3_q(0x70)
    assert QUERY_70 == arm_build.v44_q(0x70)


def test_mode_position_is_three():
    assert MODE_POSITION == 3


# ---- 成功 / 失败判据 ------------------------------------------------------
def test_runmode3_and_err0_passes():
    g = _probe()
    g.begin(2, T0)
    assert g.state(2) == STATE_PENDING and g.active(2)
    g.observe_err(2, 0, T0 + 0.02)
    assert g.poll(2, T0 + 0.05) == STATE_PENDING      # 只有 err 还不够
    g.observe_mode(2, 3, T0 + 0.06)
    assert g.poll(2, T0 + 0.10) == STATE_OK
    assert not g.active(2)
    assert "runmode=3" in g.reason(2) and "err=0" in g.reason(2)


def test_runmode0_fails_at_timeout_with_reason():
    g = _probe()
    g.begin(2, T0)
    g.observe_err(2, 0, T0 + 0.02)
    g.observe_mode(2, 0, T0 + 0.05)                  # 事故实测值
    assert g.poll(2, T0 + 1.0) == STATE_PENDING      # 没到期就不判死
    assert g.poll(2, T0 + 2.0) == STATE_FAILED
    assert "runmode=0" in g.reason(2)


def test_no_reply_times_out():
    g = _probe()
    g.begin(3, T0)
    assert g.poll(3, T0 + 1.99) == STATE_PENDING
    assert g.poll(3, T0 + 2.01) == STATE_FAILED
    assert "0x70" in g.reason(3)


def test_err_nonzero_fails_immediately():
    g = _probe()
    g.begin(1, T0)
    g.observe_mode(1, 3, T0 + 0.02)                  # 位置环也照样拒绝
    g.observe_err(1, 0x0002, T0 + 0.04)
    assert g.state(1) == STATE_FAILED
    assert "0x9A" in g.reason(1)
    assert g.poll(1, T0 + 0.05) == STATE_FAILED


def test_mode3_without_fresh_err_does_not_pass():
    """旧的 err=0 不能顶替本窗口内的回包：否则故障可能被历史值掩盖。"""
    g = _probe()
    g.observe_err(2, 0, T0 - 5.0)                    # begin 之前的观测不算数
    g.observe_mode(2, 3, T0 - 5.0)
    g.begin(2, T0)
    g.observe_mode(2, 3, T0 + 0.05)
    assert g.poll(2, T0 + 1.0) == STATE_PENDING
    assert g.poll(2, T0 + 2.0) == STATE_FAILED
    assert "0x9A" in g.reason(2)


def test_retry_restarts_window():
    g = _probe()
    g.begin(2, T0)
    g.observe_mode(2, 0, T0 + 0.05)
    g.begin(2, T0 + 0.5)                             # kind=3 重试
    g.observe_err(2, 0, T0 + 0.55)
    g.observe_mode(2, 3, T0 + 0.6)
    assert g.poll(2, T0 + 0.7) == STATE_OK


def test_cancel_reports_previous_state():
    g = _probe()
    assert g.cancel(9) == STATE_NONE
    g.begin(9, T0)
    assert g.cancel(9) == STATE_PENDING
    assert g.active(9) is False
    assert g.state(9) == STATE_NONE


def test_query_throttle_and_counter():
    g = _probe(interval_s=0.15)
    g.begin(4, T0)
    assert g.due(4, T0) is True
    g.note_query(4, T0)
    assert g.due(4, T0 + 0.10) is False
    assert g.due(4, T0 + 0.15) is True
    g.note_query(4, T0 + 0.15)
    snap = g.snapshot(T0 + 0.30)
    assert snap["4"]["queries"] == 2
    assert snap["4"]["state"] == STATE_PENDING
    assert snap["4"]["mode"] is None and snap["4"]["err"] is None


def test_never_passes_without_reply_even_if_polled_many_times():
    g = _probe()
    g.begin(1, T0)
    g.note_query(1, T0)
    for k in range(12):
        assert g.poll(1, T0 + k * 0.15) == STATE_PENDING
    assert g.poll(1, T0 + 2.0) == STATE_FAILED


# ---- multi.submit_command 的"查询帧不受失能闸影响" -------------------------
class _Pool(object):
    """假总线：只记录帧，不碰设备。"""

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
        return 0


def _runner():
    reg = [{"id": 2, "name": "m2", "proto": "V44"}]
    profile = {"version": 1, "defaults": {"dynamic_hz": 150.0},
               "motors": {"2": {"min_self_gap_ms": 0.0, "reply_window_ms": 0.0}}}
    runner = MultiBusRunner(from_registry(reg, profile), allow_write=True, quiet=True)
    runner.pool = _Pool()
    runner.port = CommandPort({2: 0.0}, default_ttl_ms=500.0)
    runner.assigned.mapping = {2: "/dev/fake32"}
    return runner


def test_reading_query_passes_disabled_gate_but_write_frame_does_not():
    runner = _runner()
    runner.set_disabled(2, True)
    denied = runner.submit_command(2, bytes.fromhex("A4002C01AFDBFFFF"))
    assert not denied and denied.reason == "motor_disabled"
    ok = runner.submit_command(2, QUERY_70, reading=True)
    assert ok, ok.reason
    runner._service_write_path(0)
    assert (0x142, QUERY_70) in runner.pool.tx       # V44 回复 ID 0x140+2


# ---- node.py 的接线（源码级防回归：探针只诊断，不放行） -------------------
def test_node_starts_probe_after_sending_stop_as_diagnostic_only():
    src = NODE_PY.read_text(encoding="utf-8")
    block = src[src.index("if kind == 3:\n            # 停止保持即恢复上力"):]
    send_at = block.index("sent = self._send(")
    begin_at = block.index("self._probe.begin(mid", send_at)
    assert send_at < begin_at, "先发 0x81，再做 0x70 诊断；探针不参与放行"
    assert "self._recovery" not in src, "0x70 恢复门必须删干净"


def test_node_no_longer_blocks_motion_while_probing():
    src = NODE_PY.read_text(encoding="utf-8")
    assert "recovering" not in src, "recovering 拒绝必须删掉"
    assert "_recovery.active" not in src and "_recovery_seq" not in src
    # _send 里不得再有探针窗口拦截（否则 preArm/位置帧又被 0x70 卡住）
    send = src[src.index("def _send(self"):src.index("def _report_send_fail")]
    assert "_probe" not in send and "_recovery" not in send


def test_probe_conclusion_never_touches_armed_or_results():
    src = NODE_PY.read_text(encoding="utf-8")
    tick = src[src.index("def _tick_probe"):src.index("def _tick_disables")]
    for banned in ("self._armed", "_cmd_result", "set_disabled"):
        assert banned not in tick, banned + " 不属于诊断路径"
    assert "仅诊断" in tick
    assert "QUERY_70" in tick and "reading=True" in tick


def test_no_0x88_anywhere_in_wiring():
    """0x88 只在注释/能力档案门里出现；不得再有组帧或自动补发。"""
    for path in (NODE_PY, SRC / "arm_communication" / "arm_communication" / "recovery.py"):
        text = path.read_text(encoding="utf-8")
        assert "bytes([0x88" not in text, f"{path.name} 仍在组 0x88 帧"
        assert "0x88\x00" not in text
