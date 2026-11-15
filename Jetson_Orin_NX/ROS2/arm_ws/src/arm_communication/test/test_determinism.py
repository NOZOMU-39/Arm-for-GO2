# -*- coding: utf-8 -*-
"""确定性自检（第 0 段验收的一半）：同一份配置必须重放出同一张调度表、同一份数据必须回放出同一条指令序列。

用户定的第 0 段判据是「同一份数据重放出同样的调度表与解析值」。这里钉住三件事：

1. 同一 registry/profile 连续两次 plan()，槽位序列逐条相同（时间、电机、命令、轮次）；
2. 同一份录制 bin 连续两次 replay()，步数与指令条数相同；
3. 同一批原始帧写两次缓存，快照逐字段相同（解析层不引入随机/顺序依赖）。

不碰设备、不依赖 ROS：
    python -m pytest test/test_determinism.py -q
"""
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arm_communication.capability import from_registry
from arm_communication.scheduler import Scheduler
from arm_communication.state_cache import StateCache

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
        "1": {"model": "X8-PRO", "min_self_gap_ms": 1.66},
        "2": {"model": "X6-40", "min_self_gap_ms": 2.64},
        "3": {"model": "X6-40", "min_self_gap_ms": 2.64},
        "4": {"model": "X2-7", "min_self_gap_ms": 1.42},
    },
}


def _plan_key(plan) -> list[tuple]:
    return [(round(s.at_s, 9), s.motor_id, s.command, s.round) for s in plan.slots]


def test_plan_is_deterministic():
    a = Scheduler().plan(from_registry(REGISTRY, PROFILE))
    b = Scheduler().plan(from_registry(REGISTRY, PROFILE))
    assert _plan_key(a) == _plan_key(b)
    assert a.bus_frames_per_s == b.bus_frames_per_s
    assert a.rounds == b.rounds
    # 缩放是显式入参，必须真的改变结果（否则"降频"是假的）
    c = Scheduler().plan(from_registry(REGISTRY, PROFILE), scale=0.5)
    assert len(c.slots) < len(a.slots)


def _write_session(d: Path) -> None:
    d.mkdir(parents=True, exist_ok=True)
    with (d / "motors.bin").open("wb") as f:
        f.write(b"ARMREC01" + struct.pack("<I", 1))
        t = 0
        for _ in range(20):
            for mid in (1, 2, 3, 4):
                for cmd in (0x9A, 0x9C, 0x92):
                    t += 5_000_000  # 5 ms 一帧
                    f.write(struct.pack("<QIBB8s", t, 0x240 + mid, 8, 0,
                                        bytes([cmd, 0, 0, 0]) + struct.pack("<i", 1000)[:4]))


def test_replay_is_deterministic(tmp_path):
    from arm_controller.algorithm import Passthrough
    from arm_controller.replay import replay

    sess = tmp_path / "sess"
    _write_session(sess)
    cfg = {e["id"]: e for e in REGISTRY}
    a = replay(sess, cfg, Passthrough(), dt_s=0.05)
    b = replay(sess, cfg, Passthrough(), dt_s=0.05)
    assert a == b, (a, b)
    assert a["steps"] > 0


def test_cache_snapshot_is_deterministic():
    def run():
        cache = StateCache([1, 2, 3, 4])
        parsed = {"cmd": 0x9C, "values": {"current_a": 1.5, "vel_dps": -2.0}}
        for k in range(3):
            cache.update(1, parsed, 1_000 + k, 0x9C)
        return cache.snapshot(at_ns=2_000)

    assert run() == run()


if __name__ == "__main__":
    import tempfile

    test_plan_is_deterministic()
    print("ok  plan")
    with tempfile.TemporaryDirectory() as td:
        test_replay_is_deterministic(Path(td))
        print("ok  replay")
    test_cache_snapshot_is_deterministic()
    print("ok  cache")
    print("ALL PASS")
