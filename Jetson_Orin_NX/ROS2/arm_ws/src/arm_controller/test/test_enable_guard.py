"""enable_guard 单测 —— 失能闩锁与 0x80 回显确认(纯逻辑, 无 ROS)"""
from arm_controller.enable_guard import DisableTracker, command_allowed


def test_unknown_armed_allows_motion():
    for kind in (1, 2, 3, 5, 6):
        assert command_allowed(kind, None) is True
        assert command_allowed(kind, True) is True


def test_disarmed_blocks_movelike():
    for kind in (1, 2, 5, 6):
        assert command_allowed(kind, False) is False


def test_disarmed_allows_disable_and_enable():
    assert command_allowed(4, False) is True
    assert command_allowed(7, False) is True


def test_disarmed_allows_stop_hold_rearm():
    # 停止保持(kind=3)是失能后的恢复上力动作；界面不再提供「使能」按钮。
    assert command_allowed(3, False) is True


def test_tracker_echo_confirms():
    t = DisableTracker(interval=0.12, max_tries=3)
    assert t.start(4, 101, now=10.0) is None
    assert t.tick(10.05) == []
    assert t.on_echo(4) == 101
    assert t.on_echo(4) is None


def test_tracker_retries_then_fails():
    t = DisableTracker(interval=0.12, max_tries=3)
    t.start(4, 102, now=0.0)
    assert t.tick(0.11) == []
    assert t.tick(0.12) == [("retry", 4, 1, 102)]
    assert t.tick(0.24) == [("retry", 4, 2, 102)]
    assert t.tick(0.36) == [("retry", 4, 3, 102)]
    assert t.tick(0.48) == [("fail", 4, 3, 102)]
    assert t.pending() == {}


def test_tracker_cancel_and_replace():
    t = DisableTracker()
    t.start(4, 1, now=0.0)
    assert t.start(4, 2, now=0.01) == 1      # 被新命令取代
    assert t.cancel(4) == 2
    assert t.cancel(4) is None
