# -*- coding: utf-8 -*-
"""离线冒烟：用假设备把只读内核跑 0.3 秒，验证「发—收—解析—计数—落盘」整条链路。

不碰真设备、不需要 ROS；Windows 上也能跑：
    python Jetson_Orin_NX/ROS2/arm_ws/src/arm_communication/test/test_runner_smoke.py
"""
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "arm_protocol"))  # arm_protocol 包

import arm_communication.runner as runner_mod
from arm_communication.capability import from_registry
from arm_communication.runner import ReadOnlyRunner

REGISTRY = [
    {"id": 1, "name": "m1", "proto": "V3", "gear": 6, "dir": -1},
    {"id": 4, "name": "m4", "proto": "V44", "gear": 1, "dir": 1},
]
PROFILE = {"motors": {"1": {"min_self_gap_ms": 1.5}, "4": {"min_self_gap_ms": 1.5}},
           "defaults": {"dynamic_hz": 200.0, "slow_factor": 0.25}}


class FakeDevice:
    """发送即产生一条对应回复；接收队列按 FIFO 吐出。"""

    def __init__(self, dev_path="/dev/fake", baud=None):
        self.dev_path = dev_path
        self.tx_count = 0
        self.rx_count = 0
        self.sent = []
        self._rx = []

    def open(self):
        pass

    def close(self):
        pass

    def send(self, can_id, data):
        self.tx_count += 1
        cmd = data[0]
        self.sent.append((can_id, cmd))
        mid = can_id - 0x140
        if mid == 1:  # V3 回复在 0x140+n
            payload = {0x9A: bytes([0x9A, 40, 0, 1, 0x50, 0x00, 0x00, 0x00]),
                       0x9C: bytes([0x9C, 40, 0x10, 0x27, 0x64, 0, 0, 0]),
                       0x92: bytes([0x92, 0x10, 0x27, 0, 0, 0, 0, 0])}[cmd]
            self._rx.append((0x140 + mid, payload))
        else:      # V44 回复在 0x240+n
            payload = {0x9A: bytes([0x9A, 40, 45, 1, 0xE0, 0x01, 0, 0]),
                       0x9C: bytes([0x9C, 40, 0x10, 0x27, 0x64, 0, 0, 0]),
                       0x92: bytes([0x92, 0, 0, 0, 0x10, 0x27, 0, 0])}[cmd]
            self._rx.append((0x240 + mid, payload))
        return time.monotonic_ns()

    def recv(self, timeout=0.0):
        if not self._rx:
            return None
        can_id, payload = self._rx.pop(0)
        self.rx_count += 1
        return can_id, payload, time.monotonic_ns()

    def drain(self, limit=256):
        out = []
        for _ in range(limit):
            got = self.recv(0.0)
            if got is None:
                break
            out.append(got)
        return out


def main():
    runner_mod.CanDevice = FakeDevice
    book = from_registry(REGISTRY, PROFILE)
    tmp = Path(tempfile.mkdtemp(prefix="armcomm_"))
    r = ReadOnlyRunner(book, "/dev/fake", budget=None, record=True,
                       session_root=str(tmp), tag="smoke", keep=False)
    r._motor_cfg = {e["id"]: e for e in REGISTRY}
    summary = r.run(minutes=0.3 / 60.0, window_s=0.05)

    assert r.dev.tx_count > 100, r.dev.tx_count
    assert summary["rx_frames"] > 100, summary["rx_frames"]
    # 每台都应收到 0x92 与 0x9C
    for mid in (1, 4):
        assert summary["per_command"][f"{mid}:0x92"]["got"] > 0
        assert summary["per_command"][f"{mid}:0x9c"]["got"] > 0
    # 会话落盘
    rec_dir = Path(summary["recording_dir"])
    assert (rec_dir / "motors.bin").stat().st_size > len("ARMREC01") + 22 * 100
    meta = json.loads((rec_dir / "session.json").read_text(encoding="utf-8"))
    assert meta["counts"]["tx"] > 100
    print("ok  smoke:", summary["tx_frames"], "tx /", summary["rx_frames"], "rx /",
          summary["tx_hz"], "Hz")
    print("ALL PASS")


if __name__ == "__main__":
    main()
