# -*- coding: utf-8 -*-
"""安全层自测（纯离线，不碰硬件）：python test/test_safety.py"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from arm_communication.safety import LOCKED, RESET, STALE, SafetySupervisor  # noqa: E402

MS = 1_000_000


def check(cond, msg):
    if not cond:
        raise SystemExit(f"FAIL {msg}")


def main():
    sup = SafetySupervisor({1: 1.5, 2: 2.0, 3: 2.0, 4: 1.5}, stale_ms=250, lock_ms=1000)

    # 1) 正常心跳不告警
    for t in range(0, 500 * MS, 10 * MS):
        for mid in (1, 2, 3, 4):
            sup.note_rx(mid, t)
        sup.poll(t)
    check(not sup.events and not sup.latched, "正常心跳不应有事件")

    # 2) 250 ms 静默 → stale，但不闩锁
    t0 = 600 * MS
    for mid in (1, 2, 3, 4):
        sup.note_rx(mid, t0)
    sup.poll(t0 + 300 * MS)
    check(sup.health[1].stale and not sup.latched, "300 ms 应 stale 且未闩锁")
    check(any(e.kind == STALE for e in sup.events), "应有 stale 事件")

    # 3) 超过 1 s → 闩锁 + 停止帧
    sup.poll(t0 + 1200 * MS)
    check(sup.latched, "1.2 s 静默应闩锁")
    check(any(e.kind == LOCKED for e in sup.events), "应有 locked 事件")
    frames = sup.stop_frames(t0 + 1200 * MS)
    check(len(frames) == 4 and all(f.command == 0x81 for f in frames), "应给四台 0x81")
    # 停止帧守自身帧间隔：立刻再要一次，不能早于 +min_gap
    again = sup.stop_frames(t0 + 1200 * MS)
    check(all(f.at_ns >= t0 + 1200 * MS + 1.5 * MS for f in again), "停止帧间隔应 ≥ 自身帧间隔")

    # 4) 复位是操作者决定：静默未清也允许清闩锁，但之后再无回复会重新闩锁
    check(sup.reset(t0 + 1300 * MS) is True, "人工复位应无条件清闩锁")
    check(not sup.latched, "复位后应解除闩锁")
    # 4b) 复位后**立刻** tick：不得拿闩锁前的静默再判一次
    #     2026-11-19 实机：复位返回 ok=true 后 0 秒内又 LOCKED（#1 静默 254 ms），
    #     原因是 reset 只清 latched/stale，waiting_since_ns 还是闩锁前那次查询。
    sup.poll(t0 + 1301 * MS)
    check(not sup.latched, "复位后立即 poll 不应再闩锁（计时基准应重置）")

    # 5) 全部恢复后继续正常
    for mid in (1, 2, 3, 4):
        sup.note_rx(mid, t0 + 1400 * MS)
    sup.poll(t0 + 1400 * MS)
    check(sup.stop_frames(t0 + 1500 * MS) == [], "复位后不应再发停止帧")
    check(any(e.kind == RESET for e in sup.events), "应有 reset 事件")

    # 6) 连续 3 轮无回复 → 闩锁
    sup2 = SafetySupervisor({1: 1.5})
    sup2.note_rx(1, 0)
    for k in range(3):
        sup2.note_round(1, False, k * 20 * MS)
    check(sup2.latched, "连续 3 轮无回复应闩锁")
    print("safety: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
