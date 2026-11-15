# -*- coding: utf-8 -*-
"""离线验证自标定：假设备模拟「间隔小于阈值就答不过来」，看标定能不能收敛到真值。

不碰真设备、不需要 ROS；Windows 上也能跑：
    python Jetson_Orin_NX/ROS2/arm_ws/src/arm_communication/test/test_self_calibration.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "arm_protocol"))

from arm_communication.capability import (COMMAND_MOTION, COMMAND_POSITION,
                                          COMMAND_STATUS, from_registry)
from arm_communication.self_calibration import QUERY_COMMANDS, SelfCalibrator

REGISTRY = [
    {"id": 1, "name": "slow", "proto": "V43", "gear": 36, "dir": 1},
    {"id": 2, "name": "fast", "proto": "V44", "gear": 28.17, "dir": 1},
]

# 假设备：自身帧间隔 ≥ min_gap_ms 才回话，回话延迟 latency_ms
FAKE = {1: {"min_gap_ms": 2.0, "latency_ms": 0.8},
        2: {"min_gap_ms": 1.5, "latency_ms": 0.6}}


class FakeDevice:
    def __init__(self):
        self.tx_count = 0
        self.rx_count = 0
        self.sent = []          # [(can_id, data)]
        self._last = {}         # motor_id -> 上次发送时刻
        self._pending = []      # [(ready_at, rid, data)]

    def open(self):
        pass

    def close(self):
        pass

    def send(self, can_id, data):
        self.tx_count += 1
        self.sent.append((can_id, bytes(data)))
        mid = can_id - 0x140
        cfg = FAKE.get(mid)
        now = time.perf_counter()
        prev = self._last.get(mid)
        self._last[mid] = now
        interval_ms = 1e9 if prev is None else (now - prev) * 1000.0
        if cfg and interval_ms >= cfg["min_gap_ms"] - 0.05:
            self._pending.append((now + cfg["latency_ms"] / 1000.0,
                                  0x240 + mid, bytes([data[0], 0, 0, 0, 0, 0, 0, 0])))
        return now * 1e9

    def drain(self):
        now = time.perf_counter()
        out, keep = [], []
        for ready_at, rid, payload in self._pending:
            if ready_at <= now:
                out.append((rid, payload, int(ready_at * 1e9)))
            else:
                keep.append((ready_at, rid, payload))
        self._pending = keep
        self.rx_count += len(out)
        return out


def main() -> int:
    dev = FakeDevice()
    book = from_registry(REGISTRY, {})
    logs = []
    cal = SelfCalibrator(book, lambda: dev, log=logs.append, frames=12)
    cal.calibrate()

    ok = True
    for mid, truth in FAKE.items():
        res = cal.results[mid]
        gap = res["min_self_gap_ms"]
        lo, hi = truth["min_gap_ms"] * 0.9, truth["min_gap_ms"] * 1.6
        good = lo <= gap <= hi and res["verified"]
        ok &= good
        print(f"#{mid} 标定 {gap} ms（真值 {truth['min_gap_ms']} ms，允许 {lo:.2f}–{hi:.2f}）"
              f" → {'通过' if good else '不通过'}；窗口 {res['reply_window_ms']} ms，"
              f"超时 {res['reply_timeout_ms']} ms")
        ok &= res["reply_window_ms"] > 0

    # 只读纪律：发出去的帧必须是三条查询之一
    cmds = {d[0] for _cid, d in dev.sent}
    readonly = cmds.issubset(set(QUERY_COMMANDS))
    ok &= readonly
    print(f"只读纪律：发出命令 {sorted(hex(c) for c in cmds)} → "
          f"{'通过' if readonly else '违反'}")

    # 写盘往返
    import tempfile
    from arm_communication.capability import save_profile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "profile.json"
        save_profile(p, book, measured_at="test")
        text = p.read_text(encoding="utf-8")
        ok &= '"min_self_gap_ms"' in text
        print(f"profile.json 往返 → {'通过' if '"min_self_gap_ms"' in text else '不通过'}")

    print("结果:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
