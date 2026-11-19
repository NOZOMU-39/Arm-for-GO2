# -*- coding: utf-8 -*-
"""离线自检：盲发现 + 跨窗口调度（2026-11-17 修复的 1 Hz 突发）。

不需要设备：用假 BusPool 模拟“只回 0x92/同命令回复”的总线。
    python -m pytest Jetson_Orin_NX/ROS2/arm_ws/src/arm_communication/test/test_multi_router.py -q
"""
import ast
import errno
import re
import sys
import threading
import time
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2]      # .../arm_ws/src
sys.path.insert(0, str(SRC / "arm_communication"))
sys.path.insert(0, str(SRC / "arm_protocol"))

from arm_protocol.capability import from_registry
from arm_protocol.motor import (MotorDeviceAdapter, QUERY_ID_BASE,
                                build_command, probe_ex)
from arm_communication.bus import BusFaultError, BusPool, BusTransientError
from arm_communication.multi import MultiBusRunner
from arm_communication.router import assign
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
    tx = list(runner.tx_ns.get(1, []))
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


# ==== 2026-11-18 P0：自收判别 / EAGAIN / bus-off / 双总线隔离 / 静态红线 ====

class FakeCanDevice(object):
    """最小 chardev 替身：可选回灌 TX（模拟 PCAN 自收）、按 ID 回真实回复。"""

    registry = {}
    _next_fd = 100

    def __init__(self, path, baud=None):
        self.path = path
        self.baud = baud
        self._impl = None
        self.tx_count = 0
        self.rx_count = 0
        self.tx = []
        self.inbox = []
        self.echo = False
        self.reply_ids = set()
        self.v44_ids = set()
        self.drop = set()
        self.fail_eagain = 0
        self.fail_fatal = False
        self.drain_eagain = 0

    @classmethod
    def reset(cls):
        cls.registry = {}
        cls._next_fd = 100

    @classmethod
    def has_data(cls, fd):
        for d in cls.registry.values():
            if d._impl is not None and d._impl.fd == fd and d.inbox:
                return True
        return False

    def open(self):
        self._impl = types.SimpleNamespace(fd=FakeCanDevice._next_fd)
        FakeCanDevice._next_fd += 1
        FakeCanDevice.registry[self.path] = self

    def close(self):
        self._impl = None

    def _maybe_raise(self):
        if self.fail_fatal:
            raise OSError(errno.EIO, "Input/output error")
        if self.fail_eagain > 0:
            self.fail_eagain -= 1
            raise OSError(errno.EAGAIN, "Resource temporarily unavailable")

    @staticmethod
    def _mid_of(can_id):
        if 0x140 <= can_id <= 0x15F:
            return can_id - 0x140
        if 0x240 <= can_id <= 0x25F:
            return can_id - 0x240
        return None

    def send(self, can_id, data):
        self._maybe_raise()
        t = time.monotonic_ns()
        can_id = int(can_id)
        payload = bytes(data)
        self.tx_count += 1
        self.tx.append((t, can_id, payload))
        if self.echo:
            self.inbox.append((t, can_id, payload))
        mid = self._mid_of(can_id)
        if (mid is not None and mid in self.reply_ids and mid not in self.drop
                and payload):
            base = 0x240 if mid in self.v44_ids else 0x140
            self.inbox.append((t + 1_000_000, base + mid,
                               bytes([payload[0], 0, 0, 0, 0, 0, 0, 0])))
        return t

    def recv(self, timeout=0.0):
        if self.inbox:
            t, can_id, data = self.inbox.pop(0)
            return can_id, data, t
        if timeout:
            time.sleep(min(float(timeout), 0.001))
        return None

    def drain(self, limit=512):
        if self.drain_eagain > 0:
            self.drain_eagain -= 1
            raise OSError(errno.EAGAIN, "Resource temporarily unavailable")
        out = []
        while self.inbox and len(out) < limit:
            t, can_id, data = self.inbox.pop(0)
            out.append((can_id, data, t))
            self.rx_count += 1
        return out


class _FakeSelect(object):
    """把 select 换成“队列里有没有帧”，避免测试在无设备 fd 上空转。"""

    @staticmethod
    def select(rlist, wlist, xlist, timeout=None):
        ready = [fd for fd in rlist if FakeCanDevice.has_data(fd)]
        if not ready and timeout:
            time.sleep(min(float(timeout), 0.001))
        return ready, [], []


@contextmanager
def _fake_bus():
    import arm_communication.bus as busmod
    FakeCanDevice.reset()
    old_device, old_select = busmod.CanDevice, busmod.select
    busmod.CanDevice = FakeCanDevice
    busmod.select = _FakeSelect
    try:
        yield busmod
    finally:
        busmod.CanDevice = old_device
        busmod.select = old_select


def _echo_pool(path, echo=True, reply_ids=()):
    pool = BusPool([path])
    pool.set_devices([path])
    pool.open_all()
    dev = FakeCanDevice.registry[path]
    dev.echo = echo
    dev.reply_ids = set(reply_ids)
    return pool, dev


def test_pcan_self_echo_is_not_a_probe_reply():
    """空总线全回灌时：未判别 → 1–32 全在线；判别后 → 一台都不在线。"""
    scan = MotorDeviceAdapter().scan_ids([])
    assert len(scan) > 8

    with _fake_bus():
        # 对照组：模拟旧行为（不判自收），回灌的查询帧被当成回复。
        pool, dev = _echo_pool("/dev/fakeEchoRaw", echo=True)
        reach, _ = probe_ex(pool, scan, per_gap_s=0.0, settle_s=0.03)
        false_positive = [m for m in scan if reach.get(m)]
        assert false_positive, "假总线没有回灌，测试前提不成立"

    with _fake_bus():
        # 修复组：先判自收，再探测；逐字节回声被消费掉。
        pool, dev = _echo_pool("/dev/fakeEcho", echo=True)
        detected = pool.detect_self_echo(MotorDeviceAdapter().canary_frame(32))
        assert detected.get("/dev/fakeEcho") is True
        reach, _ = probe_ex(pool, scan, per_gap_s=0.0, settle_s=0.03)
        assert [m for m in scan if reach.get(m)] == []
        assert pool.echo_dropped_total >= len(scan)


def test_self_echo_filter_keeps_real_same_byte_reply():
    """每条 TX 只抵一条回声：真实回复即使与查询逐字节相同也必须留下。"""
    with _fake_bus():
        pool, dev = _echo_pool("/dev/fakeEchoMix", echo=True, reply_ids=(1,))
        canary = MotorDeviceAdapter().canary_frame(32)
        assert pool.detect_self_echo(canary).get("/dev/fakeEchoMix") is True
        reach, _ = probe_ex(pool, [1, 2], per_gap_s=0.0, settle_s=0.03)
        assert reach.get(1) == {"/dev/fakeEchoMix"}
        assert reach.get(2) == set()


# ==== 2026-11-18 P0（返工）：canary 必须是只读协议查询，不是裸诊断帧 ====

def test_canary_frame_is_readonly_9c_query():
    """canary 是 0x9C 读数查询：CAN ID 由适配器按 id 换算，载荷就是常规轮询帧。"""
    adapter = MotorDeviceAdapter()
    can_id, payload = adapter.canary_frame(5)
    assert can_id == QUERY_ID_BASE + 5          # 0x140+id 查询段，不是裸诊断地址
    assert payload == bytes([0x9C, 0, 0, 0, 0, 0, 0, 0])
    assert (can_id, payload) == build_command(5, 0x9C, "V44")


def test_runner_canary_never_targets_registered_motor():
    """canary 的地址必须选未登记 ID；已登记电机一台都不能被它碰到。"""
    runner = MultiBusRunner(_book(), quiet=True)
    canary = runner._canary_frame([1, 2, 3, 4])
    assert canary is not None
    can_id, payload = canary
    assert payload[0] == 0x9C
    assert can_id not in {QUERY_ID_BASE + mid for mid in (1, 2, 3, 4)}

def test_detect_self_echo_without_canary_sends_nothing():
    """没有 canary 就不探、不发帧：禁止任何默认诊断帧悄悄回到总线。"""
    with _fake_bus():
        pool, dev = _echo_pool("/dev/fakeNoCanary", echo=True)
        assert pool.detect_self_echo() == {}
        assert dev.tx == []


def test_readonly_discovery_uses_readonly_canary_and_filters_echo():
    """allow_write=False 启动发现：只有 0x92 探针 + 一条 0x9C canary，回灌仍被过滤。"""
    with _fake_bus():
        path = "/dev/fakeCanary"
        pool, dev = _echo_pool(path, echo=True)
        runner = MultiBusRunner(_book(), quiet=True)
        runner.pool = pool
        runner._discover()

        cmds = {d[0] for _t, _cid, d in dev.tx}
        assert cmds <= {0x92, 0x9C}, f"只读发现出现非查询帧: {cmds}"
        canaries = [(cid, d) for _t, cid, d in dev.tx if d[0] == 0x9C]
        assert len(canaries) == 1, "自收判别应恰好发一条 canary"
        can_id, payload = canaries[0]
        assert payload == bytes([0x9C, 0, 0, 0, 0, 0, 0, 0])
        assert can_id not in {QUERY_ID_BASE + m.motor_id for m in runner.book.motors}
        assert pool.echo_dropped_total >= 1
        assert runner.assigned.mapping == {}, "回灌被误当成在线电机"


def test_readonly_run_sends_only_query_frames():
    """allow_write=False 全流程（发现 + 多窗口轮询）无任何控制/写帧。"""
    with _fake_bus():
        path = "/dev/fakeReadOnly"
        pool, dev = _echo_pool(path, echo=False, reply_ids=(1,))
        runner = MultiBusRunner(_book(), quiet=True)
        runner.pool = pool
        runner.run(0.01, window_s=0.2, rebalance_s=5.0)      # 约 0.6 s
        assert dev.tx, "只读运行没有发帧（测试前提不成立）"
        cmds = {d[0] for _t, _cid, d in dev.tx}
        assert cmds <= {0x9A, 0x9C, 0x92}, f"只读运行发出非查询帧: {cmds}"
        assert {0x9A, 0x9C, 0x92} <= cmds, f"轮询没有覆盖三类查询: {cmds}"


def test_transient_eagain_drops_frame_not_bus():
    with _fake_bus():
        path = "/dev/fakeEagain"
        pool, dev = _echo_pool(path, echo=False)
        dev.fail_eagain = 2
        base = pool.eagain_total
        pool.send(path, 0x141, b"\x92" + b"\x00" * 7)
        assert pool.eagain_total == base + 2
        assert pool.tx_dropped_total == 0
        assert path in pool.paths() and not pool.bus_off()

        dev.fail_eagain = 10 ** 6
        with pytest.raises(BusTransientError):
            pool.send(path, 0x141, b"\x92" + b"\x00" * 7)
        assert pool.tx_dropped_total == 1
        assert path in pool.paths() and not pool.bus_off()

        # 接收侧的瞬时 EAGAIN 也只计数，不摘总线
        dev.drain_eagain = 1
        dev.inbox.append((time.monotonic_ns(), 0x141, b"\x92" + b"\x00" * 7))
        pool.collect(timeout=0)
        assert path in pool.paths() and not pool.bus_off()


def test_bus_off_latches_and_needs_cooldown():
    with _fake_bus():
        path = "/dev/fakeOff"
        pool, dev = _echo_pool(path, echo=False)
        dev.fail_fatal = True
        with pytest.raises(BusFaultError):
            pool.send(path, 0x141, b"\x92" + b"\x00" * 7)
        assert path not in pool.paths()
        st = pool.stats()
        assert path in st["bus_off"] and st["bus_off_events"] == 1
        with pytest.raises(BusFaultError):       # latch 期间直接失败，不去碰硬件
            pool.send(path, 0x141, b"\x92" + b"\x00" * 7)
        opened, _ = pool.rescan()
        assert opened == []                       # 冷却中不反复重开
        pool.bus_off_cooldown_s = 0.0
        opened, _ = pool.rescan()
        assert opened == [path]
        assert not pool.bus_off()


class DualFakePool(object):
    """两块假总线：A=1/2/4，B=3；可整条拔掉、单台丢包、交换两块总线的电机。"""

    BUS_A = "/dev/fakeA"
    BUS_B = "/dev/fakeB"

    def __init__(self):
        self.devices = [self.BUS_A, self.BUS_B]
        self.motors = {self.BUS_A: {1, 2, 4}, self.BUS_B: {3}}
        self.proto = {1: "V3", 2: "V44", 3: "V43", 4: "V44"}
        self.drop = set()
        self.tx = []
        self.tx_total = 0
        self.rx_total = 0
        self._replies = []
        self._down = {}
        self._opened = []

    @staticmethod
    def _mid_of(can_id):
        if 0x140 <= can_id <= 0x15F:
            return can_id - 0x140
        if 0x240 <= can_id <= 0x25F:
            return can_id - 0x240
        return None

    def set_devices(self, devices):
        pass

    def open_all(self):
        return {}

    def rescan(self):
        opened, self._opened = self._opened, []
        return opened, []

    def paths(self):
        return sorted(b for b in self.devices if b not in self._down)

    def down(self):
        return dict(self._down)

    def close(self):
        pass

    def stats(self):
        return {"buses": self.paths(), "down": self.down(),
                "tx": self.tx_total, "rx": self.rx_total, "per_bus": {}}

    def send(self, path, can_id, data):
        if path in self._down:
            raise OSError(errno.ENODEV, "device removed")
        now = time.perf_counter_ns()
        can_id = int(can_id)
        payload = bytes(data)
        self.tx_total += 1
        self.tx.append((now, path, can_id, payload))
        mid = self._mid_of(can_id)
        if (mid is not None and mid in self.motors.get(path, set())
                and mid not in self.drop and payload):
            base = 0x240 if self.proto.get(mid) == "V44" else 0x140
            self._replies.append((now + 1_000_000, path, base + mid,
                                  bytes([payload[0], 0, 0, 0, 0, 0, 0, 0])))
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

    def unplug(self, bus):
        self._down[bus] = "设备已移除"
        self._replies = [r for r in self._replies if r[1] != bus]

    def replug(self, bus):
        self._down.pop(bus, None)
        if bus not in self._opened:
            self._opened.append(bus)

    def swap(self):
        a, b = self.BUS_A, self.BUS_B
        self.motors[a], self.motors[b] = self.motors[b], self.motors[a]
        self._replies = []


def _dual_runner():
    book = from_registry(
        [{"id": 1, "name": "m1", "proto": "V3"},
         {"id": 2, "name": "m2", "proto": "V44"},
         {"id": 3, "name": "m3", "proto": "V43"},
         {"id": 4, "name": "m4", "proto": "V44"}],
        {"version": 1, "defaults": {"dynamic_hz": 150.0},
         "motors": {"1": {"min_self_gap_ms": 1.5},
                    "2": {"min_self_gap_ms": 1.5},
                    "3": {"min_self_gap_ms": 1.5},
                    "4": {"min_self_gap_ms": 1.5}}})
    runner = MultiBusRunner(book, quiet=True)
    pool = DualFakePool()
    runner.pool = pool
    return runner, pool


def test_dual_bus_mapping_124_on_a_and_3_on_b():
    runner, pool = _dual_runner()
    runner._discover()
    a, b = DualFakePool.BUS_A, DualFakePool.BUS_B
    assert runner.assigned.mapping == {1: a, 2: a, 4: a, 3: b}
    assert set(runner._subbook) == {a, b}


def test_single_motor_loss_only_backs_off_its_bus():
    runner, pool = _dual_runner()
    a = DualFakePool.BUS_A
    runner._discover()

    def _drop():
        time.sleep(0.35)             # 让 run() 自己的启动发现先完成
        pool.drop.add(3)             # 只让 B 上的 #3 丢包

    threading.Thread(target=_drop, daemon=True).start()
    runner.run(0.02, window_s=0.1, rebalance_s=5.0)
    assert runner.aimd[3].factor < 0.5
    assert runner.aimd[1].factor == 1.0
    assert runner.aimd[2].factor == 1.0
    assert runner.aimd[4].factor == 1.0
    assert runner.assigned.mapping.get(1) == a
    assert runner.assigned.mapping.get(4) == a


def test_unplug_b_keeps_a_gaps_under_100ms():
    runner, pool = _dual_runner()
    a, b = DualFakePool.BUS_A, DualFakePool.BUS_B
    runner._discover()

    def _cut():
        time.sleep(0.8)
        pool.unplug(b)

    threading.Thread(target=_cut, daemon=True).start()
    runner.run(0.05, window_s=0.1, rebalance_s=0.1)     # ~3 s
    tx = list(runner.tx_ns.get(1, []))
    assert len(tx) > 100, len(tx)
    gaps = [(y - x) / 1e6 for x, y in zip(tx, tx[1:])]
    assert max(gaps) < 100.0, f"A 上 #1 最大间隔 {max(gaps):.1f} ms"
    assert runner.assigned.mapping.get(1) == a
    assert 3 not in runner.assigned.mapping


def test_replugging_b_restores_its_motor():
    """唯一一条总线拔掉再插回：已摘掉的电机要能绕过 5 s 冷却立刻重落位。"""
    runner, pool = _dual_runner()
    b = DualFakePool.BUS_B
    runner._discover()

    def _cut_and_back():
        time.sleep(0.4)
        pool.unplug(b)
        time.sleep(0.8)
        pool.replug(b)

    threading.Thread(target=_cut_and_back, daemon=True).start()
    runner.run(0.03, window_s=0.1, rebalance_s=0.1)     # ~1.8 s
    assert runner.assigned.mapping.get(3) == b
    assert 3 not in runner._lost_ids


def test_swapping_fake_paths_reverses_mapping():
    runner, pool = _dual_runner()
    a, b = DualFakePool.BUS_A, DualFakePool.BUS_B
    runner._motor_timeout_s = 0.25
    runner._probe_retry_s = 0.0
    runner._discover()

    def _swap():
        time.sleep(0.7)
        pool.swap()

    threading.Thread(target=_swap, daemon=True).start()
    runner.run(0.04, window_s=0.1, rebalance_s=0.1)     # ~2.4 s
    mapping = runner.assigned.mapping
    assert mapping.get(3) == a
    assert mapping.get(1) == b
    assert mapping.get(2) == b
    assert mapping.get(4) == b


def test_static_no_hardcoded_bus_or_motor_three():
    root = SRC / "arm_communication" / "arm_communication"
    banned_paths = ("pcanusb32", "pcanusb33", "/dev/pcan32", "/dev/pcan33")
    for name in ("bus.py", "router.py", "multi.py"):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        docstrings = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef,
                                 ast.AsyncFunctionDef, ast.ClassDef)):
                doc = ast.get_docstring(node, clean=False)
                if doc:
                    docstrings.add(doc)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and node.value not in docstrings):
                for bad in banned_paths:
                    assert bad not in node.value, (name, node.lineno, node.value)
            if isinstance(node, ast.Constant) and node.value in (32, 33):
                assert False, f"{name}:{node.lineno} 出现写死的 32/33"
            if isinstance(node, ast.Compare):
                text = ast.unparse(node)
                assert not re.search(
                    r"\b(motor_id|mid)\b\s*(==|!=)\s*3\b", text
                ), f"{name} 出现按 #3 特判：{text}"


def test_registry_bus_hint_is_ignored():
    book = from_registry(
        [{"id": 1, "proto": "V3", "bus": "/dev/fakeB"},
         {"id": 2, "proto": "V44"}],
        {"version": 1, "defaults": {"dynamic_hz": 150.0}})
    assert not hasattr(book.by_id(1), "bus")
    a = assign(book, {1: {"/dev/fakeA"}, 2: {"/dev/fakeA"}})
    assert a.mapping == {1: "/dev/fakeA", 2: "/dev/fakeA"}
    b = assign(book, {1: {"/dev/fakeB"}, 2: {"/dev/fakeB"}})
    assert b.mapping == {1: "/dev/fakeB", 2: "/dev/fakeB"}
