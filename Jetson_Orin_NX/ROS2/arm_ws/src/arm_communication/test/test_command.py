"""指令口单元测试（离线，不碰硬件）。

覆盖：优先级、时限、一台一条、同台最小间隔、闩锁拒绝。
"""

import time

from arm_communication.command import (
    CommandPort, PRIORITY_ALGORITHM, PRIORITY_REMOTE, PRIORITY_SAFETY,
)


def _f(cmd: int) -> bytes:
    return bytes([cmd, 0, 0, 0, 0, 0, 0, 0])


def test_priority_order():
    p = CommandPort({1: 0.0, 2: 0.0})
    now = time.monotonic_ns()
    assert p.submit(1, _f(0xA2), PRIORITY_ALGORITHM, now_ns=now)
    assert p.submit(2, _f(0x81), PRIORITY_SAFETY, now_ns=now)
    got = p.due(now_ns=now)
    assert [c.motor_id for c in got] == [2, 1], "安全帧必须先出"
    assert got[0].frame[0] == 0x81


def test_expired_dropped():
    p = CommandPort({1: 0.0}, default_ttl_ms=10.0)
    now = time.monotonic_ns()
    assert p.submit(1, _f(0xA2), now_ns=now)
    got = p.due(now_ns=now + int(20e6))     # 20 ms 后，已过期
    assert got == []
    assert p.stats()["expired"] == 1
    assert p.stats()["queued"] == 0


def test_one_per_motor_latest_wins():
    p = CommandPort({1: 0.0})
    now = time.monotonic_ns()
    assert p.submit(1, _f(0xA2), now_ns=now)
    assert p.submit(1, _f(0xA2), now_ns=now)   # 同级后来者替换
    got = p.due(now_ns=now)
    assert len(got) == 1
    assert p.stats()["replaced"] == 1
    assert p.stats()["queued"] == 0


def test_lower_priority_cannot_replace_queued_safety():
    p = CommandPort({1: 0.0})
    now = time.monotonic_ns()
    assert p.submit(1, _f(0x81), PRIORITY_SAFETY, now_ns=now)
    assert p.submit(1, _f(0xA2), PRIORITY_REMOTE, now_ns=now) is False
    got = p.due(now_ns=now)
    assert len(got) == 1 and got[0].frame[0] == 0x81


def test_min_gap_defers_then_releases():
    p = CommandPort({1: 0.002})            # 2 ms
    t0 = time.monotonic_ns()
    p.submit(1, _f(0xA2), now_ns=t0)
    first = p.due(now_ns=t0)
    assert len(first) == 1
    p.note_sent(1, now_ns=t0)
    p.submit(1, _f(0xA2), now_ns=t0 + int(0.5e6))
    assert p.due(now_ns=t0 + int(0.5e6)) == [], "间隔未到，不许发"
    later = p.due(now_ns=t0 + int(2.5e6))
    assert len(later) == 1, "过了间隔应放行"


def test_latch_rejects():
    p = CommandPort({1: 0.0})
    p.latch(True)
    now = time.monotonic_ns()
    assert p.submit(1, _f(0x81), PRIORITY_SAFETY, now_ns=now) is False
    assert p.stats()["rejected_latched"] == 1
    p.latch(False)
    assert p.submit(1, _f(0xA2), now_ns=now)


def test_clear():
    p = CommandPort({1: 0.0})
    p.submit(1, _f(0xA2), now_ns=time.monotonic_ns())
    p.clear()
    assert p.stats()["queued"] == 0
