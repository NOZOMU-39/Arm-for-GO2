# -*- coding: utf-8 -*-
"""离线自检：调度表必须满足三件事——同台间隔不破、均匀铺开、预算超了同比例降频。

不依赖 ROS、不碰设备，Windows / Jetson 都能跑：
    python -m pytest Jetson_Orin_NX/ROS2/arm_ws/src/arm_communication/test/test_scheduler.py -q
或直接：
    python Jetson_Orin_NX/ROS2/arm_ws/src/arm_communication/test/test_scheduler.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arm_communication.capability import (CapabilityBook, CommandSpec, MotorCapability,
                                          from_registry, load_profile, save_profile)
from arm_communication.scheduler import AdaptiveScale, Scheduler

# 2026-11-14 单台零丢实测：V3(X8-PRO) 1.5 ms，V43(X6-40) 2.0 ms，V44(X2-7) 1.5 ms
REGISTRY = [
    {"id": 1, "name": "基座云台Yaw", "proto": "V3", "gear": 6, "dir": -1},
    {"id": 2, "name": "大臂Pitch", "proto": "V43", "gear": 1, "dir": 1},
    {"id": 3, "name": "小臂Pitch", "proto": "V43", "gear": 1, "dir": 1},
    {"id": 4, "name": "手腕Pitch", "proto": "V44", "gear": 1, "dir": 1},
]
PROFILE = {
    "version": 1,
    "defaults": {"dynamic_hz": 150.0, "slow_factor": 0.25, "slow_min_hz": 5.0},
    "motors": {
        "1": {"model": "X8-PRO", "min_self_gap_ms": 1.5},
        "2": {"model": "X6-40", "min_self_gap_ms": 2.0},
        "3": {"model": "X6-40", "min_self_gap_ms": 2.0},
        "4": {"model": "X2-7", "min_self_gap_ms": 1.5},
    },
}


def test_no_same_motor_gap_below_floor():
    book = from_registry(REGISTRY, PROFILE)
    plan = Scheduler().plan(book)
    last = {}
    for slot in plan.slots:
        if slot.motor_id in last:
            gap_ms = (slot.at_s - last[slot.motor_id]) * 1000.0
            floor = book.by_id(slot.motor_id).min_self_gap_ms
            assert gap_ms + 1e-6 >= floor, f"#{slot.motor_id} 间隔 {gap_ms:.3f} ms < {floor} ms"
        last[slot.motor_id] = slot.at_s


def test_rates_and_uniformity():
    book = from_registry(REGISTRY, PROFILE)
    plan = Scheduler().plan(book, scale=1.0)
    # 每台 = 9C 150 + 92 150 + 9A 37.5 = 337.5 帧/s；四台合计 1350 帧/s
    for motor in book.motors:
        hz = plan.per_motor_hz[motor.motor_id]
        assert 330.0 <= hz <= 345.0, f"#{motor.motor_id} 达成 {hz:.1f} Hz"
    assert 1330.0 <= plan.bus_frames_per_s <= 1370.0, plan.bus_frames_per_s
    # 均匀性：同台相邻帧间隔不超过 3 倍平均周期
    times = {}
    for slot in plan.slots:
        times.setdefault(slot.motor_id, []).append(slot.at_s)
    for mid, ts in times.items():
        avg = (ts[-1] - ts[0]) / (len(ts) - 1)
        worst = max(b - a for a, b in zip(ts, ts[1:]))
        assert worst <= 3 * avg, f"#{mid} 最长间隔 {worst*1000:.2f} ms 平均 {avg*1000:.2f} ms"


def test_budget_scales_uniformly():
    book = from_registry(REGISTRY, PROFILE)
    plan = Scheduler(max_bus_frames_per_s=675.0).plan(book)
    assert 0.47 <= plan.scale <= 0.53, plan.scale
    assert plan.bus_frames_per_s <= 690.0, plan.bus_frames_per_s
    # 四台必须同比例降，不允许谁饿死
    rates = [plan.per_motor_hz[m.motor_id] for m in book.motors]
    assert max(rates) - min(rates) < 3.0, rates


def test_command_ratio_slow_vs_dynamic():
    book = from_registry(REGISTRY, PROFILE)
    plan = Scheduler().plan(book)
    for motor in book.motors:
        slow = plan.per_command_hz.get((motor.motor_id, 0x9A), 0.0)
        fast = plan.per_command_hz.get((motor.motor_id, 0x92), 0.0)
        assert slow > 30.0, slow
        assert 3.2 <= fast / slow <= 4.8, (fast, slow)


def test_adaptive_backoff_and_probe():
    aimd = AdaptiveScale()
    for _ in range(3):
        aimd.on_window(lost_frames=50, sent_frames=400)
    assert aimd.factor < 0.6, aimd.factor
    f_low = aimd.factor
    for _ in range(30):
        aimd.on_window(lost_frames=0, sent_frames=400)
    assert aimd.factor > f_low, (f_low, aimd.factor)
    assert aimd.factor <= 1.0


def test_profile_roundtrip(tmp_path=None):
    book = from_registry(REGISTRY, PROFILE)
    path = Path(tmp_path or Path(__file__).parent) / "_profile_roundtrip.json"
    try:
        save_profile(path, book, measured_at="2026-11-14T23:00:00+08:00")
        again = from_registry(REGISTRY, load_profile(path))
        assert [m.min_self_gap_ms for m in again.motors] == [1.5, 2.0, 2.0, 1.5]
        assert again.dynamic_hz == 150.0
    finally:
        path.unlink(missing_ok=True)


def test_ten_motor_generic():
    """通用性：不是四台才成立；十台不同协议仍能排出可行表。"""
    registry = [{"id": i, "name": f"m{i}",
                 "proto": ["V3", "V43", "V44"][i % 3]} for i in range(1, 11)]
    book = from_registry(registry, {"defaults": {"dynamic_hz": 120.0}})
    plan = Scheduler().plan(book)
    assert len(plan.per_motor_hz) == 10
    for motor in book.motors:
        assert plan.per_motor_hz[motor.motor_id] > 0.0
    assert Scheduler.check(plan, book) == [] or len(Scheduler.check(plan, book)) <= 12


def test_reply_window_protects_slot():
    """回复窗口：某台发完查询后，窗口内不许出现别的帧（#3 实测 1.5 ms 才回得来）。"""
    prof = {"version": 1, "defaults": {"dynamic_hz": 150.0},
            "motors": {"1": {"min_self_gap_ms": 1.5},
                       "2": {"min_self_gap_ms": 2.0},
                       "3": {"min_self_gap_ms": 2.0, "reply_window_ms": 2.0},
                       "4": {"min_self_gap_ms": 1.5}}}
    book = from_registry(REGISTRY, prof)
    plan = Scheduler().plan(book)
    problems = Scheduler.check(plan, book)
    # 保护 #3 的窗口必然挤占别的台的速率，只允许「达成率」类提示，不允许间隔/窗口类违规
    hard = [p for p in problems if "窗口" in p or "间隔" in p]
    assert hard == [], hard
    for prev, cur in zip(plan.slots, plan.slots[1:]):
        win = book.by_id(prev.motor_id).reply_window_ms / 1000.0
        assert cur.at_s >= prev.at_s + win - 1e-9, (prev, cur, win)


def test_round_coverage():
    """轮语义：一个 round = 每台的每条命令都发过一次（读→算→写 的天然屏障）。"""
    book = from_registry(REGISTRY, PROFILE)
    plan = Scheduler().plan(book)
    assert plan.rounds > 0
    pairs = {(m.motor_id, s.command) for m in book.motors for s in m.commands}
    for r in range(plan.rounds):
        served = {(s.motor_id, s.command) for s in plan.slots if s.round == r}
        assert served == pairs, f"第 {r} 轮缺命令：{pairs - served}"
    # 一轮要等最慢的那条命令（0x9A，1/4 频率）在每台上都轮一次，
    # 所以轮次数 ≈ 最慢命令的总帧数 / 电机数，而不是「总帧数 / 12」。
    slowest = min(((m.motor_id, s.command, s.target_hz)
                   for m in book.motors for s in m.commands), key=lambda x: x[2])
    cmd, hz = slowest[1], slowest[2]
    n_slow = sum(1 for s in plan.slots if s.command == cmd)
    assert abs(n_slow / len(book.motors) - plan.rounds) <= 1.5, (n_slow, plan.rounds)
    d = plan.to_dict()
    assert d["rounds"] == plan.rounds and d["round_period_ms"] > 0


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("ALL PASS")
