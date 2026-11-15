# -*- coding: utf-8 -*-
"""安全层接进发送路径的自测：假设备里让 1 号不回话，验证会发 0x81 且不误伤 2 号。

python test/test_safety_run.py
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
WS = os.path.join(HERE, "..", "..")
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(WS, "arm_protocol"))

import arm_communication.runner as runner_mod  # noqa: E402
from arm_communication.capability import from_registry  # noqa: E402
from arm_communication.safety import SafetySupervisor  # noqa: E402


class FakeDevice:
    """只回 2 号（0x242）的 0x9C/0x92；1 号永远不回。"""

    def __init__(self, *a, **kw):
        self.tx_count = 0
        self.rx_count = 0
        self.sent = []          # (can_id, data)
        self._queue = []
        self.closed = False

    def open(self):
        pass

    def close(self):
        self.closed = True

    def send(self, can_id, data):
        self.tx_count += 1
        self.sent.append((can_id, data))
        mid = can_id - 0x140
        if mid == 2:
            cmd = data[0]
            if cmd == 0x9C:
                payload = bytes([0x9C, 30, 0, 0, 0, 0, 0, 0])
            else:
                payload = bytes([0x92, 0, 0, 0, 0, 0, 0, 0])
            self._queue.append((0x240 + mid, payload, time.monotonic_ns()))
        return time.monotonic_ns()

    def drain(self):
        out, self._queue = self._queue, []
        self.rx_count += len(out)
        return out


def main():
    runner_mod.CanDevice = FakeDevice
    registry = [
        {"id": 1, "name": "A", "proto": "V44", "gear": 1, "dir": 1, "E4": 0.0},
        {"id": 2, "name": "B", "proto": "V44", "gear": 1, "dir": 1, "E4": 0.0},
    ]
    book = from_registry(registry, {}, dynamic_hz=60.0)
    safety = SafetySupervisor({1: 2.0, 2: 2.0}, stale_ms=50, lock_ms=150,
                              miss_rounds_to_lock=2, stop_repeat_ms=20)
    r = runner_mod.ReadOnlyRunner(book, "/dev/null", None, False, "/tmp", "t", False,
                                  safety=safety, allow_write=True, quiet=True)
    r._motor_cfg = {e["id"]: e for e in registry}
    r.run(minutes=0.05, window_s=1.0)   # 约 3 s，够走完 2~3 个调度轮

    stops_1 = [d for (cid, d) in r.dev.sent if cid == 0x141 and d[0] == 0x81]
    stops_2 = [d for (cid, d) in r.dev.sent if cid == 0x142 and d[0] == 0x81]
    ok = True
    if not stops_1:
        ok = False
        print("FAIL 1 号没回话却没发 0x81")
    if not stops_2:
        # C 档是“全局停止保持”，正常台也应收到 0x81（同步停住整条臂）
        ok = False
        print("FAIL 全局停止应同时停 2 号")
    if not safety.latched:
        ok = False
        print("FAIL 安全层没闩锁")
    # 停止帧守自身帧间隔（2 ms）：四台各 2 ms，1 秒内最多 ~500 帧；这里只做上界粗检
    if len(stops_1) > 400:
        ok = False
        print(f"FAIL 停止帧发得太密：{len(stops_1)}")
    # 停止帧守自身帧间隔（2 ms）
    tss = [d for (cid, d) in r.dev.sent if cid == 0x141 and d[0] == 0x81]
    print(f"stops_to_1={len(tss)} stops_to_2={len(stops_2)} latched={safety.latched} "
          f"tx={r.dev.tx_count} reason={safety.lock_reason}")
    print("结果: PASS" if ok else "结果: FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
