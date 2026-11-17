# -*- coding: utf-8 -*-
"""离线自检：盲发现 + 跨窗口调度（2026-11-17 修复的 1 Hz 突发）。

不需要设备：用假 BusPool 模拟“只回 0x92/同命令回复”的总线。
    python -m pytest Jetson_Orin_NX/ROS2/arm_ws/src/arm_communication/test/test_multi_router.py -q
"""
import sys
import threading
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]      # .../arm_ws/src
sys.path.insert(0, str(SRC / "arm_communication"))
sys.path.insert(0, str(SRC / "arm_protocol"))

from arm_protocol.capability import from_registry
from arm_protocol.motor import probe_ex
from arm_communication.multi import MultiBusRunner
from arm_communication.safety import SafetySupervisor


class FakePool(object):
    """一条假总线：按 ID 回包；send 后 1 ms 排一条同命令回复。"""

    def __init__(self, reply_ids=(1,), v44_ids=()):
        self.reply_ids = set(reply_ids)
        self.v44_ids = set(v44_ids)
        self.devices = ["/dev/fake32"]
        self.tx = []
        self.tx_total = 0
        self.rx_total = 0
        self._replies = []
        self._down = {}

    def set_devices(self, devices):
        pass

    def open_all(self):
        return {}

    def rescan(self):
        return [], []

    def paths(self):
        return list(self.devices)

    def down(self):
        return dict(self._down)

    def stats(self):
        return {"buses": self.paths(), "down": self.down(),
                "tx": self.tx_total, "rx": self.rx_total,
                "per_bus": {self.devices[0]: {"tx": self.tx_total,
                                              "rx": self.rx_total}}}

    def close(self):
        pass

    def send(self, path, can_id, data):
        now = time.perf_counter_ns()
        self.tx_total += 1
        self.tx.append((now, can_id, bytes(data)))
        mid = can_id - 0x140 if 0x140 <= can_id <= 0x15F else None
        if mid in self.reply_ids and data:
            rc = 0x240 + mid if mid in self.v44_ids else 0x140 + mid
            self._replies.append((now + 1_000_000, path, rc,
                                  bytes([data[0], 0, 0, 0, 0, 0, 0, 0])))
        return now

    def collect(self, timeout=0.0):
        now = time.perf_counter_ns()
        out, keep = [], []
        for due, bus, cid, data in self._replies:
            if due <= now:
                out.append((bus, cid, data, due))
                self.rx_total += 1
            else:
                keep.append((due, bus, cid, data))
        self._replies = keep
        if not out and timeout:
            time.sleep(min(timeout, 0.001))
        return out


def _book():
    return from_registry(
        [{"id": 1, "name": "m1", "proto": "V3"}],
        {"version": 1, "defaults": {"dynamic_hz": 150.0},
         "motors": {"1": {"min_self_gap_ms": 2.0}}})


def test_probe_blind_and_frame_validation():
    pool = FakePool(reply_ids=(1, 5), v44_ids=(5,))
    reach, protos = probe_ex(pool, list(range(1, 9)), per_gap_s=0.0, settle_s=0.05)
    assert reach.get(1) == {"/dev/fake32"}
    assert reach.get(5) == {"/dev/fake32"}
    assert reach.get(2) == set()
    assert protos.get(1) == "V3" and protos.get(5) == "V44"
    assert len(pool.tx) == 8                      # 盲扫确实问了 1–8


def test_blind_discovered_motor_is_readonly():
    book = _book()
    runner = MultiBusRunner(book, devices=None, quiet=True)
    runner.pool = FakePool(reply_ids=(1, 5), v44_ids=(5,))
    runner._discover()
    assert runner.book.by_id(5).proto == "V44"
    assert runner.cache.known(5)
    assert 5 not in runner.write_allowed          # 盲发现只入只读，不进写白名单
    assert 1 in runner.write_allowed


def test_no_same_motor_burst_across_windows():
    book = _book()
    runner = MultiBusRunner(book, devices=None, quiet=True)
    runner.pool = FakePool(reply_ids=(1,))
    summary = runner.run(0.02, window_s=0.2, rebalance_s=5.0)   # ~1.2 s
    # 只看主循环真正发出的帧（tx_ns 由 _send 记录；probe 的 0x92 不在这里）
    tx = runner.tx_ns.get(1, [])
    assert len(tx) > 50, len(tx)
    gaps = [(b - a) / 1e6 for a, b in zip(tx, tx[1:])]
    assert min(gaps) >= 1.9, f"同台最小间隔 {min(gaps):.3f} ms（应 ≥1.9）"
    assert max(gaps) < 100.0, f"最大间隔 {max(gaps):.1f} ms（不应有 100 ms 静默）"
    assert summary["buses"]["tx"] >= len(tx)
    assert summary["per_motor"][1]["aimd_scale"] == 1.0


def test_silent_motor_is_detected_for_rediscovery():
    """电机换到另一条已打开的总线：总线集合不变，只能靠回复超时发现。"""
    book = _book()
    runner = MultiBusRunner(book, devices=None, quiet=True)
    runner.pool = FakePool(reply_ids=(1,))
    runner._discover()
    assert runner.assigned.mapping.get(1) == "/dev/fake32"
    assert runner._stale_motors() == []           # 刚探测到，不应算静默
    runner._last_rx[1] = time.perf_counter() - 10.0
    assert runner._stale_motors() == [1]          # 超过 2 s 无回复 → 触发重探测


# ---- 第 2 段写路径（离线接线）：默认只读零写帧、允许写才发、静默闩锁 ----------

def test_write_disabled_sends_no_command_frame():
    book = _book()
    runner = MultiBusRunner(book, quiet=True)
    runner.pool = FakePool(reply_ids=(1,))
    assert not runner.submit_command(1, bytes([0x9C, 0x05, 0, 0, 0, 0, 0, 0]))
    runner.run(0.02, window_s=0.2, rebalance_s=5.0)
    bad = [d for _, _cid, d in runner.pool.tx
           if d and d[0] in (0x9C, 0x92) and len(d) > 1 and d[1] == 0x05]
    assert bad == [], "只读模式发出了写帧"


def test_write_enabled_sends_queued_command():
    book = _book()
    runner = MultiBusRunner(book, allow_write=True, quiet=True)
    runner.pool = FakePool(reply_ids=(1,))
    assert runner.submit_command(
        1, bytes([0x9C, 0x05, 0, 0, 0, 0, 0, 0]), ttl_ms=300)
    runner.run(0.02, window_s=0.2, rebalance_s=5.0)
    writes = [d for _, cid, d in runner.pool.tx
              if cid == 0x141 and d and d[0] == 0x9C and d[1] == 0x05]
    assert writes, "写帧没有通过指令队列发出"
    assert runner.port.stats()["sent"] >= 1


def test_silence_locks_and_sends_stop_frame():
    book = _book()
    safety = SafetySupervisor({1: 2.0}, stale_ms=20.0, lock_ms=60.0,
                              miss_rounds_to_lock=2)
    runner = MultiBusRunner(book, allow_write=True, safety=safety, quiet=True)
    pool = FakePool(reply_ids=(1,))
    runner.pool = pool

    def _cut():
        time.sleep(0.15)
        pool.reply_ids.discard(1)

    threading.Thread(target=_cut, daemon=True).start()
    runner.run(0.02, window_s=0.1, rebalance_s=5.0)
    assert safety.latched
    assert [d for _, _cid, d in pool.tx if d and d[0] == 0x81], "闩锁后没有发 0x81"
    assert not runner.submit_command(1, bytes([0x9C, 0x01, 0, 0, 0, 0, 0, 0]))
    assert runner.port.latched


def test_safety_reset_clears_latch():
    book = _book()
    safety = SafetySupervisor({1: 2.0})
    runner = MultiBusRunner(book, allow_write=True, safety=safety, quiet=True)
    safety.request_stop(time.perf_counter_ns(), "test")
    assert safety.latched
    assert runner.reset_safety()
    assert not safety.latched


def test_blind_discovered_motor_cannot_be_commanded():
    book = _book()
    runner = MultiBusRunner(book, allow_write=True, quiet=True)
    runner.pool = FakePool(reply_ids=(1, 5), v44_ids=(5,))
    runner._discover()
    assert runner.cache.known(5)
    assert not runner.submit_command(5, bytes([0x9C, 0x01, 0, 0, 0, 0, 0, 0]))


def test_command_port_submit_is_thread_safe():
    """ROS 回调线程 submit 与总线线程 due/note_sent 并发不炸、不丢结构。"""
    from arm_communication.command import CommandPort
    port = CommandPort({1: 0.002})
    stop = threading.Event()

    def worker():
        while not stop.is_set():
            port.submit(1, bytes([0x9C, 0, 0, 0, 0, 0, 0, 0]))

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        for _ in range(500):
            port.due()
            port.note_sent(1)
    finally:
        stop.set()
        t.join(timeout=2.0)
    assert port.stats()["sent"] >= 0


def test_safety_reset_is_thread_safe():
    """人工复位与总线线程 poll/note_rx 并发不炸。"""
    sup = SafetySupervisor({1: 2.0})
    stop = threading.Event()

    def worker():
        while not stop.is_set():
            sup.reset(time.monotonic_ns())

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        for _ in range(500):
            sup.poll(time.monotonic_ns())
            sup.note_rx(1, time.monotonic_ns())
    finally:
        stop.set()
        t.join(timeout=2.0)
    assert sup.snapshot()["latched"] in (True, False)

