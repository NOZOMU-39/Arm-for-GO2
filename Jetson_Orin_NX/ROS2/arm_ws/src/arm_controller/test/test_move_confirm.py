"""move_confirm 单测：位置帧确认与丢帧重发（待办 #24）。"""

import pytest

from arm_controller.move_confirm import MoveConfirm

FRAME = bytes([0xA4, 0x00, 0x0A, 0x00, 0x17, 0x03, 0x00, 0x00])


def _mk(**kw):
    m = MoveConfirm(**kw)
    m.arm(3, target_deg=-162.0, start_deg=-166.0, now=0.0, frame=FRAME, seq=7)
    return m


def test_arrived_is_not_resent():
    m = _mk()
    got = m.tick(1.0, lambda mid: -162.2)
    assert got == []
    assert m.pending() == []


def test_resend_after_timeout_without_progress():
    m = _mk()
    assert m.tick(0.2, lambda mid: -166.0) == []      # 还没到截止时间
    got = m.tick(0.5, lambda mid: -166.02)
    assert len(got) == 1
    action, mid, tries, seq, frame = got[0]
    assert (action, mid, tries, seq, frame) == ("resend", 3, 1, 7, FRAME)


def test_moving_refreshes_deadline():
    m = _mk()
    assert m.tick(0.4, lambda mid: -165.0) == []      # 已动 1°，算被执行
    assert m.tick(0.6, lambda mid: -164.2) == []
    assert m.tick(1.2, lambda mid: -163.0) == []
    assert m.pending() == [3]


def test_progress_then_stall_resends():
    m = _mk()
    assert m.tick(0.3, lambda mid: -165.0) == []      # 动了 1°，刷新 deadline=0.75
    got = m.tick(1.0, lambda mid: -165.05)            # 已过 deadline 且无进展
    assert [a[0] for a in got] == ["resend"]


def test_gives_up_after_max_resends():
    m = _mk()
    acts = []
    for t in (0.5, 1.0, 1.5, 2.0):
        acts += [(a[0], a[2]) for a in m.tick(t, lambda mid: -166.0)]
    assert acts == [("resend", 1), ("resend", 2), ("gaveup", 2)]
    assert m.pending() == []


def test_cancel_stops_plan():
    m = _mk()
    m.cancel(3)
    assert m.pending() == []
    assert m.tick(1.0, lambda mid: -166.0) == []


def test_unknown_angle_still_resends():
    m = _mk()
    assert [a[0] for a in m.tick(0.6, lambda mid: None)] == ["resend"]


def test_invalid_args():
    with pytest.raises(ValueError):
        MoveConfirm(timeout_s=0)
    with pytest.raises(ValueError):
        MoveConfirm(max_resends=-1)
