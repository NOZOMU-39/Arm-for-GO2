"""stop_guard 单测 —— 0x81 停止重发(纯逻辑, 无 ROS)"""
from arm_controller.stop_guard import StopRepeater


def test_tick_repeats_at_interval_then_expires():
    r = StopRepeater(interval_s=0.2, repeats=2)
    assert r.start(3, now=0.0) == 2
    assert r.tick(0.19) == []
    assert r.tick(0.20) == [3]
    assert r.tick(0.39) == []
    assert r.tick(0.40) == [3]
    assert r.tick(0.60) == []
    assert r.pending() == []


def test_cancel_removes_pending():
    r = StopRepeater()
    r.start(2, now=0.0)
    r.start(3, now=0.0)
    r.cancel(2)
    assert r.pending() == [3]
    assert r.tick(0.2) == [3]


def test_restart_resets_count():
    r = StopRepeater(interval_s=0.1, repeats=3)
    r.start(3, now=0.0)
    assert r.tick(0.1) == [3]
    assert r.start(3, now=0.15) == 3
    assert r.tick(0.24) == []
    assert r.tick(0.25) == [3]


def test_invalid_params():
    for kwargs in ({"interval_s": 0}, {"repeats": 0}):
        try:
            StopRepeater(**kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError(f"should reject {kwargs}")
