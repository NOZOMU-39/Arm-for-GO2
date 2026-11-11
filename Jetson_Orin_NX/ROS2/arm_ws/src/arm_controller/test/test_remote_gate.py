"""外部遥控隔离门单测（2026-11-11）。"""
from arm_controller.remote_gate import MOTION_KINDS, SAFETY_KINDS, RemoteMotionQueue


class Msg:
    def __init__(self, mid, seq, kind=6):
        self.motor_id = mid
        self.seq = seq
        self.kind = kind


def test_safety_and_motion_kinds_are_disjoint():
    assert SAFETY_KINDS == {3, 4, 7}
    assert MOTION_KINDS == {1, 2, 5, 6}
    assert not (SAFETY_KINDS & MOTION_KINDS)


def test_latest_per_motor_wins():
    q = RemoteMotionQueue(max_age_s=0.0)
    assert q.put(Msg(4, 1), now=10.0) is None
    old = q.put(Msg(4, 2), now=10.1)
    assert old.seq == 1
    assert len(q) == 1
    fresh, stale = q.pop_ready(now=10.2)
    assert [m.seq for m in fresh] == [2]
    assert stale == []


def test_multi_motor_and_clear():
    q = RemoteMotionQueue(max_age_s=0.0)
    q.put(Msg(1, 1), now=1.0)
    q.put(Msg(4, 2), now=1.0)
    assert len(q) == 2
    q.clear(1)
    fresh, _ = q.pop_ready(now=1.1)
    assert [m.motor_id for m in fresh] == [4]


def test_stale_is_separated():
    q = RemoteMotionQueue(max_age_s=0.25)
    q.put(Msg(4, 7), now=10.0)
    fresh, stale = q.pop_ready(now=10.3)
    assert fresh == []
    assert [m.seq for m in stale] == [7]
    assert len(q) == 0
