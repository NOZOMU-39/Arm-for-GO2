# -*- coding: utf-8 -*-
"""多总线只读内核：自动发现总线、自动分配电机、按总线各自排表。

与 `runner.py`（单总线）的分工：本模块是「第 1 段只读」的多总线版本。
第 1 段纪律：只发 0x9A/0x9C/0x92；第 2 段在 allow_write 下才发调用方组好的写帧。

热插拔语义（用户 2026-11-17 要求）：
- 总线清单周期性重扫；新增总线立刻纳入，消失的总线其电机重新探测落位；
- 电机在哪条总线由 `router.probe()` 当场问出来，配置里**不存总线绑定**。
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from arm_protocol.capability import CapabilityBook, from_registry, load_profile
from arm_protocol.motor import MotorDeviceAdapter

from .adapter import DeviceAdapter
from .blackbox import BlackBox
from .bus import BusPool
from .command import CommandPort, PRIORITY_ALGORITHM, PRIORITY_SAFETY, SubmitResult
from .imu_link import ImuSession
from .recorder import SessionRecorder
from .router import Assignment, assign
from .runner import _load_registry, _stats
from .safety import SafetySupervisor
from .scheduler import AdaptiveScale, Scheduler
from .state_cache import StateCache


class MultiBusRunner:
    def __init__(self, book: CapabilityBook, devices: list[str] | None = None,
                 budget: float | None = None, record: bool = False,
                 session_root: str = "~/arm_sessions", tag: str = "", keep: bool = False,
                 imu: bool = False, imu_socket: str | None = None,
                 on_reply=None, drop_motor: int = 0, quiet: bool = False,
                 blackbox: bool = False,
                 blackbox_root: str = "~/arm_sessions/_blackbox",
                 stop_event=None, adapter: DeviceAdapter | None = None,
                 allow_write: bool = False,
                 port: CommandPort | None = None,
                 safety: SafetySupervisor | None = None):
        self.book = book
        # 设备协议由应用层注入；默认是麦塔电机适配器。通信层不认识任何命令字。
        self.adapter: DeviceAdapter = adapter or MotorDeviceAdapter()
        # 由 node 注入的 registry 条目（gear/dir/E0/E4）；多总线独立跑时为空。
        # parse_reply 必须拿到它才能把 V3 的原始角换算成输出轴语义角。
        self._motor_cfg: dict[int, dict] = {}
        self.devices = list(devices) if devices else []
        self.budget = budget
        self.on_reply = on_reply
        self.drop_motor = drop_motor
        self.quiet = quiet
        self.stop_event = stop_event
        self._proto = {m.motor_id: m.proto for m in book.motors}
        self.cache = StateCache([m.motor_id for m in book.motors])
        self.recorder = SessionRecorder(session_root, meta={
            "device": "auto" if not devices else devices,
            "dynamic_hz": book.dynamic_hz,
            "motors": [{"id": m.motor_id, "name": m.name, "proto": m.proto,
                        "model": m.model, "min_self_gap_ms": m.min_self_gap_ms,
                        "commands": [{"command": c.command, "target_hz": c.target_hz}
                                     for c in m.commands]} for m in book.motors],
        }, tag=tag, keep=keep) if record else None
        self.imu = ImuSession(socket_path=imu_socket) if (record and imu) else None
        self.blackbox = BlackBox(root=blackbox_root, meta={"source": "blackbox"}) \
            if blackbox else None

        self.assigned = Assignment()
        self.pool = BusPool(self.devices or None)
        # 设零/复位等独占流程期间暂停调度，避免把复位中的电机当静默触发安全层。
        self._paused_until = 0.0
        # 写路径回执（2026-11-18 复盘）：此前 _send_frame 的返回值、bus 为 None、
        # 暂停丢帧全都是静默的，事故窗口无法证明帧是否上过总线。这里逐台逐命令
        # 记 tx_fail，并保留失败原因；tx_ok 就是 self.sent（真正交给总线的那一帧）。
        self.tx_fail: dict[tuple[int, int], int] = {}
        self.tx_fail_last: dict[tuple[int, int], str] = {}
        self.tx_fail_reasons: dict[str, int] = {}
        self.submit_rejects: dict[str, int] = {}
        # 逐台 AIMD（用户 2026-11-17 定）：退让只降某一台，不再让整条总线陪跑。
        self.aimd: dict[int, AdaptiveScale] = {}
        self.sent: dict[tuple[int, int], int] = {}
        self.recv: dict[tuple[int, int], int] = {}
        self.tx_ns: dict[int, list[int]] = {}
        self._last_tx: dict[int, float] = {}   # 每台最近一次「实际发出」的 perf_counter
        self._subbook: dict[str, CapabilityBook] = {}
        self._sched: dict[str, Scheduler] = {}
        self._last_probe = 0.0
        # 每台最近一次回复的 perf_counter。用于「电机换到另一条已打开的总线」时
        # 触发重探测：总线集合没变，rescan 看不出来，只能靠回复超时发现。
        self._last_rx: dict[int, float] = {}
        self._motor_timeout_s = 2.0
        self._last_bus_stats: dict = {}
        self._cpu_pct: float | None = None
        # 写帧白名单：只认 registry 里已有的 ID。盲发现只入只读轮询，永不进写路径
        # （第 2 段接写帧时，必须用这个集合做最后一道闸）。
        self.write_allowed = {m.motor_id for m in book.motors}
        # 已确认失能的电机：0x80 回显不等于真卸力，但上层一旦判定失能，任何
        # 0x81 停止保持都会把电机重新上力，必须在这里拦住（包括安全层插队帧）。
        self.disabled: set[int] = set()

        # ---- 第 2 段写路径：默认关闭；allow_write 才构造队列与安全层 ----
        # 写帧白名单仍是 registry（write_allowed），盲发现电机永远进不来。
        # 只读模式（默认）下这两个对象为 None，行为与第 1 段完全一致。
        self.allow_write = bool(allow_write)
        if self.allow_write:
            if port is None:
                port = CommandPort({m.motor_id: m.min_self_gap_ms / 1000.0
                                    for m in book.motors})
            if safety is None:
                safety = SafetySupervisor({m.motor_id: m.min_self_gap_ms
                                           for m in book.motors})
        self.port: CommandPort | None = port if self.allow_write else None
        self.safety: SafetySupervisor | None = safety if self.allow_write else None

    # ---- 与单总线 runner 兼容的计数视图（node.py 用 _sent/_recv）---------
    @property
    def _sent(self) -> dict:
        return self.sent

    @property
    def _recv(self) -> dict:
        return self.recv

    # ---- 写路径（第 2 段）------------------------------------------------
    def _reject(self, reason: str) -> SubmitResult:
        self.submit_rejects[reason] = self.submit_rejects.get(reason, 0) + 1
        return SubmitResult(False, reason)

    def submit_command(self, mid: int, frame: bytes,
                       priority: int = PRIORITY_ALGORITHM,
                       ttl_ms: float | None = None, source: str = "",
                       kind: str = "", now_ns: int | None = None,
                       reading: bool = False) -> SubmitResult:
        """把一条已组好的 8 字节写帧交给指令队列，返回明确回执（ok + 原因）。

        只读模式、非法 ID、盲发现电机一律拒绝**并说明原因**（不再静默 False）。
        队列按优先级/时限/一台一条决定何时发；真正发送仍在总线线程里。

        reading=True 表示"只读查询帧"（0x70 运行模式、0x9A 状态等）：
        失能闸只为挡住会重新上力的写帧（0x81 等）。若查询帧也被失能闸拦下，
        0x70 恢复门就永远读不到 runmode，恢复流程会把自己锁死。
        """
        if not self.allow_write or self.port is None:
            return self._reject("allow_write_off")
        if (not reading) and int(mid) in self.disabled \
                and bytes(frame[:1]) not in (b"\x80", b"\x88"):
            return self._reject("motor_disabled")
        if int(mid) not in self.write_allowed:
            return self._reject("blind_discovered")
        res = self.port.submit_ex(int(mid), bytes(frame), priority=priority,
                                  ttl_ms=ttl_ms, source=source, kind=kind,
                                  now_ns=now_ns)
        if not res.ok:
            self.submit_rejects[res.reason] = self.submit_rejects.get(res.reason, 0) + 1
        return res

    def reset_safety(self) -> bool:
        """人工复位安全闩锁；只清闩锁，不假装电机已恢复。"""
        if self.safety is None:
            return False
        ok = self.safety.reset(time.perf_counter_ns())
        if self.port is not None:
            self.port.latch(False)
        return ok

    def set_disabled(self, mid: int, on: bool) -> None:
        """上层确认失能/恢复时同步：失能期间不得再发 0x81（会重新上力）。"""
        if on:
            self.disabled.add(int(mid))
        else:
            self.disabled.discard(int(mid))

    # ---- 发现与分配 -----------------------------------------------------
    def _discover(self) -> Assignment:
        self.pool.set_devices(self.devices or None)
        self.pool.open_all()
        known = [m.motor_id for m in self.book.motors]
        # 盲扫范围由适配器给（当前 1–32）。只发适配器的探针命令（只读），
        # 回复做帧形校验；新 ID 只进只读轮询，写帧白名单仍是 registry。
        scan = self.adapter.scan_ids(known)
        reach, protos = self.adapter.probe(self.pool, scan)
        for mid in sorted(m for m in set(reach) - set(known) if reach.get(m)):
            self._add_discovered(mid, protos.get(mid, "V3"))
        self.assigned = assign(self.book, reach, prev=self.assigned.mapping)
        # 探测刚确认过可达的电机先记一个基准时刻；之后若不再回包，超时才会触发
        # 重探测。不能用 0 做缺省，否则「刚发现、第一帧还没到」会被误判成静默。
        now = time.perf_counter()
        for mid in self.assigned.mapping:
            self._last_rx.setdefault(mid, now)
        self._rebuild()
        if not self.quiet:
            print(f"[multi] 总线 {self.pool.paths()}；分配 {self.assigned.to_dict()}；"
                  f"未落位 {self.assigned.unmapped}", flush=True)
        self._last_probe = time.perf_counter()
        return self.assigned

    def _add_discovered(self, mid: int, proto: str) -> None:
        """盲扫到的电机：按协议默认档案接入只读轮询（不落盘、不进写白名单）。"""
        if any(m.motor_id == mid for m in self.book.motors):
            return
        cap = self.adapter.default_capability(
            mid, proto, self.book.dynamic_hz,
            self.book.slow_factor, self.book.slow_min_hz)
        self.book.motors.append(cap)
        self._proto[mid] = proto
        self.cache.add_motor(mid)
        self.aimd.setdefault(mid, AdaptiveScale(min_factor=0.4))
        if not self.quiet:
            print(f"[multi] 盲发现电机 #{mid}（{proto}），按默认档案接入只读轮询",
                  flush=True)

    def _rebuild(self) -> None:
        from dataclasses import replace

        groups: dict[str, list] = {}
        for mid, bus in self.assigned.mapping.items():
            groups.setdefault(bus, []).append(self.book.by_id(mid))
        # 独占总线的电机不需要「回复保护窗口」：没有别人跟它抢，帧间隔本身已 ≥ 自身最小间隔。
        # 这是通用规则（不是对某台特判）：窗口只在同总线有别的电机时才有意义。
        self._subbook = {}
        for b, ms in groups.items():
            if len(ms) == 1:
                ms = [replace(ms[0], reply_window_ms=0.0)]
            self._subbook[b] = CapabilityBook(ms, self.book.dynamic_hz,
                                              self.book.slow_factor, self.book.slow_min_hz)
        for b in self._subbook:
            self._sched.setdefault(b, Scheduler(window_s=1.0,
                                                max_bus_frames_per_s=self.budget))
        for m in self.book.motors:
            self.aimd.setdefault(m.motor_id, AdaptiveScale(min_factor=0.4))

    def _stale_motors(self, now: float | None = None) -> list[int]:
        """已落位但超过 _motor_timeout_s 没有回复的电机。

        电机从一条已打开的总线换到另一条时，总线集合不变、rescan 无变化；
        只能靠回复超时发现，然后重探测（_discover 会扫所有总线并重分配）。
        """
        now = time.perf_counter() if now is None else now
        return sorted(
            mid for mid in self.assigned.mapping
            if now - self._last_rx.get(mid, 0.0) > self._motor_timeout_s)

    # ---- 收发 -----------------------------------------------------------
    def _pump(self) -> int:
        n = 0
        for bus, can_id, data, t_ns in self.pool.collect(timeout=0):
            if self.recorder:
                self.recorder.record(t_ns, can_id, data, tx=False)
            if self.blackbox:
                self.blackbox.record(t_ns, can_id, data, tx=False)
            mid = None
            if 0x140 <= can_id <= 0x15F:
                mid = can_id - 0x140
            elif 0x240 <= can_id <= 0x25F:
                mid = can_id - 0x240
            if mid is None or mid == self.drop_motor:
                continue
            cfg = self._motor_cfg.get(mid)
            parsed = self.adapter.parse_reply(
                self._proto.get(mid, "V44"), can_id, data, cfg)
            if not parsed or not self.cache.known(mid):
                continue
            cmd = int(parsed.get("cmd", 0))
            self.recv[(mid, cmd)] = self.recv.get((mid, cmd), 0) + 1
            self.cache.update(mid, parsed, t_ns, cmd)
            self._last_rx[mid] = time.perf_counter()
            if self.safety is not None:
                self.safety.note_rx(mid, t_ns)
            if self.on_reply is not None:
                try:
                    self.on_reply(mid, parsed, t_ns)
                except Exception as exc:
                    if not self.quiet:
                        print(f"[multi] on_reply 异常：{type(exc).__name__}: {exc}", flush=True)
            n += 1
        return n

    def pause(self, seconds: float) -> None:
        """暂停总线调度（设零等独占流程）；0 表示立即恢复。

        暂停只停「查询轮询 + 普通写帧」：安全帧（PRIORITY_SAFETY，0x80/0x81 等）
        与已闩锁的停止帧必须照发——否则设零流程自己的 0x80 会被暂停吞掉，
        0x81 停止也会在暂停窗口里静默丢失。
        """
        self._paused_until = time.monotonic() + max(0.0, float(seconds))

    @property
    def paused(self) -> bool:
        return time.monotonic() < self._paused_until

    def _note_tx_fail(self, mid: int, cmd: int, reason: str) -> None:
        key = (int(mid), int(cmd) & 0xFF)
        self.tx_fail[key] = self.tx_fail.get(key, 0) + 1
        self.tx_fail_last[key] = reason
        self.tx_fail_reasons[reason] = self.tx_fail_reasons.get(reason, 0) + 1

    def write_stats(self) -> dict:
        """写路径回执快照（给 /arm/write_stats 与 report.json）。"""
        return {
            "allow_write": self.allow_write,
            "paused": self.paused,
            "paused_left_ms": max(0.0, round((self._paused_until - time.monotonic()) * 1000.0, 1)),
            "tx_ok": sum(self.sent.values()),
            "tx_fail": sum(self.tx_fail.values()),
            "tx_fail_reasons": dict(self.tx_fail_reasons),
            "tx_fail_by_motor_cmd": {
                f"{mid}:0x{cmd:02X}": {"fail": n, "last_reason": self.tx_fail_last.get((mid, cmd), "")}
                for (mid, cmd), n in sorted(self.tx_fail.items())},
            "submit_rejects": dict(self.submit_rejects),
            "queue": self.port.stats() if self.port is not None else None,
            "safety": ({"latched": self.safety.latched,
                        "lock_reason": self.safety.lock_reason}
                       if self.safety is not None else None),
            "disabled": sorted(self.disabled),
        }

    def _send(self, bus: str, mid: int, cmd: int) -> bool:
        """发一帧查询；失败要计数后**继续抛**（调用方据此重新发现总线）。"""
        if self.paused:
            self._note_tx_fail(mid, cmd, "paused")
            return False
        can_id, payload = self.adapter.build_command(
            mid, cmd, self._proto.get(mid, "V44"))
        try:
            t_ns = self.pool.send(bus, can_id, payload)
        except Exception as exc:
            self._note_tx_fail(mid, cmd, f"bus_error:{type(exc).__name__}")
            raise
        self.sent[(mid, cmd)] = self.sent.get((mid, cmd), 0) + 1
        self.tx_ns.setdefault(mid, []).append(t_ns)
        if self.recorder:
            self.recorder.record(t_ns, can_id, payload, tx=True)
        if self.blackbox:
            self.blackbox.record(t_ns, can_id, payload, tx=True)
        if self.safety is not None:
            self.safety.note_query(mid, t_ns)
        return True

    def _send_frame(self, bus: str, mid: int, frame: bytes,
                    priority: int = PRIORITY_ALGORITHM) -> SubmitResult:
        """发一条调用方拼好的写帧（0x9C/0x92/0x81 等，8 字节），返回明确回执。

        与查询共用同一套「实际同台间隔」硬约束：宁可等，也不把同一台的帧连发。
        can_id 仍由适配器按协议给出，通信层不认识命令字以外的语义。
        失败（暂停/失能闸/总线异常）一律计数并带原因返回，不再静默 return。
        """
        cmd = int(frame[0]) if frame else 0
        if self.paused and priority > PRIORITY_SAFETY:
            # 暂停窗口里普通写帧不发；正常路径下调用方已按 max_priority 过滤，
            # 走到这里说明是 due() 到 send 之间刚好进暂停的竞态，计数即可。
            self._note_tx_fail(mid, cmd, "paused")
            return SubmitResult(False, "paused")
        motor = self.book.by_id(mid)
        gap_s = (max(motor.min_self_gap_ms, motor.reply_window_ms) / 1000.0
                 if motor is not None else 0.002)
        earliest = self._last_tx.get(mid, -1e9) + gap_s
        if time.perf_counter() < earliest:
            self._wait_until(earliest)
        if cmd == 0x81 and int(mid) in self.disabled:
            # 失能后 0x81 会把电机重新上力；拦下但必须记账（不能当没发生）。
            self._note_tx_fail(mid, cmd, "motor_disabled")
            return SubmitResult(False, "motor_disabled")
        can_id, _ = self.adapter.build_command(mid, cmd, self._proto.get(mid, "V44"))
        payload = bytes(frame[:8]).ljust(8, b"\x00")
        try:
            t_ns = self.pool.send(bus, can_id, payload)
        except Exception as exc:
            self._note_tx_fail(mid, cmd, f"bus_error:{type(exc).__name__}")
            return SubmitResult(False, f"bus_error:{type(exc).__name__}")
        self.sent[(mid, cmd)] = self.sent.get((mid, cmd), 0) + 1
        self.tx_ns.setdefault(mid, []).append(t_ns)
        self._last_tx[mid] = time.perf_counter()
        if self.recorder:
            self.recorder.record(t_ns, can_id, payload, tx=True)
        if self.blackbox:
            self.blackbox.record(t_ns, can_id, payload, tx=True)
        return SubmitResult(True, "sent")

    @staticmethod
    def _wait_until(t: float) -> None:
        """等到 perf_counter 的 t；最后 ~0.5 ms 忙等。

        1 s 窗口里有 1000+ 帧，全局间隔只有 0.2 ms；若每帧都 time.sleep(0.2 ms)，
        内核睡眠粒度（~0.5 ms）会把有效帧率压到 120 Hz 以下。忙等只发生在最后 0.5 ms，
        整机 4 核、实测内核进程 CPU 仍 <70%。
        """
        while True:
            now = time.perf_counter()
            d = t - now
            if d <= 0:
                return
            if d > 0.0008:
                time.sleep(d - 0.0005)

    # ---- 第 2 段写路径服务（正常/暂停共用） ------------------------------
    def _service_write_path(self, now_perf_ns: int, poll_silence: bool = True) -> None:
        """安全层优先于指令队列；安全帧永远不被暂停吞掉。

        2026-11-18 复盘：暂停窗口里原来的实现直接 return，导致
          (a) 设零流程自己发的 0x80 被丢（"安全"帧被当成普通帧）；
          (b) 已闩锁的 0x81 停止帧在暂停期间不再重发；
          (c) bus 为 None 的到期指令静默 continue，谁都不知道它没发。
        poll_silence=False 只在暂停时用：不把复位中的电机判成静默闩锁。
        """
        if self.safety is not None:
            if poll_silence:
                for ev in self.safety.poll(now_perf_ns):
                    if not self.quiet:
                        print(f"[multi] 安全 {ev.kind} #{ev.motor_id} "
                              f"{ev.reason}", flush=True)
            if self.port is not None:
                self.port.latch(self.safety.latched)
            if self.safety.latched:
                for fr in self.safety.stop_frames(now_perf_ns):
                    bus = self.assigned.mapping.get(fr.motor_id)
                    if bus is None:
                        self._note_tx_fail(fr.motor_id, fr.command, "unmapped_bus")
                        continue
                    self._wait_until(fr.at_ns / 1e9)
                    self._send_frame(
                        bus, fr.motor_id,
                        bytes([fr.command, 0, 0, 0, 0, 0, 0, 0]),
                        priority=PRIORITY_SAFETY)

        if self.port is None or self.port.latched:
            return
        # 暂停期间只放安全帧；普通指令留在队列里，由 TTL 决定去留（不在这里丢）。
        max_priority = PRIORITY_SAFETY if self.paused else None
        # 注意时基：指令队列的 TTL 用 monotonic_ns（submit 侧同一时基）；
        # 安全层用 perf_counter_ns（NOTE: Linux 上两者同为 CLOCK_MONOTONIC，Windows
        # 单测里不是——所以这里不能把两个时基混用一个参数）。
        for it in self.port.due(time.monotonic_ns(), max_priority=max_priority):
            bus = self.assigned.mapping.get(it.motor_id)
            if bus is None:
                # 电机没落位（离线/未发现）：这一帧发不出去，必须留痕。
                self._note_tx_fail(it.motor_id, int(it.frame[0]) if it.frame else 0,
                                   "unmapped_bus")
                continue
            res = self._send_frame(bus, it.motor_id, it.frame, priority=it.priority)
            if res.ok:
                self.port.note_sent(it.motor_id)

    # ---- 主循环 ---------------------------------------------------------
    def run(self, minutes: float, window_s: float = 1.0,
            rebalance_s: float = 5.0) -> dict:
        if self.blackbox:
            self.blackbox.start()
        if self.recorder:
            self.recorder.start()
            if self.imu:
                self.imu.start(str(self.recorder.dir), tag="imu")
        self._discover()
        t_start = time.perf_counter()
        try:
            import resource
            _ru0 = resource.getrusage(resource.RUSAGE_SELF)
        except Exception:                       # Windows 单测环境没有可用的 resource
            _ru0 = None
        t_end = t_start + minutes * 60.0
        reports = []
        try:
            while time.perf_counter() < t_end and not (
                    self.stop_event is not None and self.stop_event.is_set()):
                now = time.perf_counter()
                if now - self._last_probe >= rebalance_s:
                    opened, removed = self.pool.rescan()
                    stale = self._stale_motors(now)
                    # 总线增减要重探测；有电机暂时没落位、或有已落位电机静默
                    # （可能换到另一条已打开的总线）时也要再探测。
                    if opened or removed or self.assigned.unmapped or stale:
                        if not self.quiet and (opened or removed):
                            print(f"[multi] 总线变化 +{opened} -{removed}", flush=True)
                        if not self.quiet and stale:
                            print(f"[multi] 电机静默 {stale}，重探测总线", flush=True)
                        self._discover()

                win_book = dict(self._subbook)
                plan = {b: self._sched[b].plan(
                            book, scale=1.0,
                            motor_scale={m.motor_id: self.aimd[m.motor_id].factor
                                         for m in book.motors})
                        for b, book in win_book.items()}
                # 计划算完再取窗口起点：plan() 要 5–10 ms，先取 w0 会让前几个槽
                # “出生即过期”，被连续补发成 1 Hz 一次的突发（2026-11-17 P1 实测
                # 每台约 600 段 5 连发，X6-40 在这些帧上丢 36–49%）。
                w0 = time.perf_counter()
                idx = {b: 0 for b in plan}
                sent0 = dict(self.sent)
                recv0 = dict(self.recv)
                win_end = w0 + window_s
                aborted = False
                while time.perf_counter() < win_end:
                    if self.paused:
                        # 暂停（设零/复位等独占流程）：不排查询、不做静默判定，
                        # 但仍要抽包（0x80 回显要靠它），并且安全帧必须照发——
                        # 设零流程自己的 0x80 就是安全帧，不能一边暂停一边把它吞掉。
                        self._pump()
                        self._service_write_path(time.perf_counter_ns(),
                                                 poll_silence=False)
                        time.sleep(0.01)
                        continue
                    self._service_write_path(time.perf_counter_ns())
                    best = None
                    for bus, p in plan.items():
                        if idx[bus] < len(p.slots):
                            at = w0 + p.slots[idx[bus]].at_s
                            if best is None or at < best[0]:
                                best = (at, bus)
                    if best is None:
                        break
                    at, bus = best
                    now = time.perf_counter()
                    if now < at:
                        self._wait_until(at)
                        now = time.perf_counter()
                    slot = plan[bus].slots[idx[bus]]
                    mid = slot.motor_id
                    # 用本窗口 subbook 的档案（独占总线时 reply_window 已被 _rebuild 置 0），
                    # 不能用原始 book：否则 #3 独占总线也会被 3.5 ms 窗口卡在 ~285 帧/s。
                    motor = win_book[bus].by_id(mid)
                    # 实际同台间隔硬约束：计划槽晚到时宁可等，也不把同一台的帧连发出去。
                    gap_s = max(motor.min_self_gap_ms,
                                motor.reply_window_ms) / 1000.0
                    earliest = self._last_tx.get(mid, -1e9) + gap_s
                    if now < earliest:
                        if earliest >= win_end:
                            idx[bus] += 1       # 这一槽已来不及；丢掉，不补发
                            continue
                        self._wait_until(earliest)
                        now = time.perf_counter()
                    idx[bus] += 1
                    try:
                        self._send(bus, mid, slot.command)
                    except Exception as exc:
                        if not self.quiet:
                            print(f"[multi] {bus} 发送失败，重新发现：{exc}", flush=True)
                        self._discover()
                        aborted = True
                        break
                    self._last_tx[mid] = time.perf_counter()
                    self._pump()

                # 窗口末尾留 20 ms 让在途回包落地，再用「未回包数」的增量判丢：
                # 不再用 sent_ok/recv 差值——那会把上一窗的迟到回包算成本窗丢包，
                # 出现负丢包（2026-11-17 P1 实锤）。
                GRACE_S = 0.02
                t_grace = time.perf_counter() + GRACE_S
                while time.perf_counter() < t_grace:
                    self._pump()
                    time.sleep(0.0005)
                for bus, subbook in win_book.items():
                    for motor in subbook.motors:
                        mid = motor.motor_id
                        if self.safety is not None:
                            dr = sum(self.recv.get((mid, c.command), 0)
                                     for c in motor.commands) - \
                                 sum(recv0.get((mid, c.command), 0)
                                     for c in motor.commands)
                            self.safety.note_round(mid, dr > 0,
                                                   time.perf_counter_ns())
                        cmds = [c.command for c in motor.commands]
                        sent_now = sum(self.sent.get((mid, c), 0) for c in cmds)
                        recv_now = sum(self.recv.get((mid, c), 0) for c in cmds)
                        sent_prev = sum(sent0.get((mid, c), 0) for c in cmds)
                        recv_prev = sum(recv0.get((mid, c), 0) for c in cmds)
                        d_sent = sent_now - sent_prev
                        lost = max(0, (sent_now - recv_now) - (sent_prev - recv_prev))
                        if d_sent > 0:
                            self.aimd[mid].on_window(lost, d_sent)
                        if not (d_sent or lost or aborted):
                            continue
                        reports.append({
                            "t": round(time.perf_counter() - t_start, 1),
                            "bus": bus, "motor": mid,
                            "plan_hz": round(plan[bus].per_motor_hz.get(mid, 0.0), 1),
                            "sent": d_sent, "lost": lost,
                            "scale": round(self.aimd[mid].factor, 3),
                            "aborted": aborted,
                        })
                        # 诊断钩子：ARM_WINDOW_LOG=<path> 时逐窗写每台每命令的发送/回收数。
                        if os.environ.get("ARM_WINDOW_LOG"):
                            per = {}
                            for c in cmds:
                                ds = self.sent.get((mid, c), 0) - sent0.get((mid, c), 0)
                                dr = self.recv.get((mid, c), 0) - recv0.get((mid, c), 0)
                                if ds or dr:
                                    per[f"{mid}:{c:#04x}"] = [ds, dr]
                            try:
                                with open(os.environ["ARM_WINDOW_LOG"], "a",
                                          encoding="utf-8") as fh:
                                    fh.write(json.dumps({
                                        "t": reports[-1]["t"], "bus": bus,
                                        "motor": mid,
                                        "scale": reports[-1]["scale"],
                                        "per": per}, ensure_ascii=False) + "\n")
                            except OSError:
                                pass
        finally:
            el = max(1e-9, time.perf_counter() - t_start)
            if _ru0 is not None:
                try:
                    import resource
                    _ru1 = resource.getrusage(resource.RUSAGE_SELF)
                    cpu_s = ((_ru1.ru_utime - _ru0.ru_utime)
                             + (_ru1.ru_stime - _ru0.ru_stime))
                    self._cpu_pct = round(100.0 * cpu_s / el, 1)
                except Exception:
                    self._cpu_pct = None
            if self.imu:
                try:
                    self.imu.stop()
                except Exception:
                    pass
            if self.recorder:
                self.recorder.stop()
            if self.blackbox:
                self.blackbox.stop()
            # stats() 依赖打开的 fd；必须在 close() 之前快照，否则 report 里的 buses 永远是空。
            self._last_bus_stats = self.pool.stats()
            self.pool.close()
        return self._summary(reports, el)

    def _summary(self, reports: list[dict], elapsed: float) -> dict:
        per = {}
        for m in self.book.motors:
            mid = m.motor_id
            cmds = {}
            for c in m.commands:
                s = self.sent.get((mid, c.command), 0)
                g = self.recv.get((mid, c.command), 0)
                cmds[f"0x{c.command:02X}"] = {
                    "sent": s, "recv": g, "hz": round(g / elapsed, 1),
                    "loss_pct": round(100.0 * (1 - g / s), 2) if s else None,
                }
            ts = self.tx_ns.get(mid, [])
            gaps = [(b - a) / 1e6 for a, b in zip(ts, ts[1:])]
            per[mid] = {"bus": self.assigned.mapping.get(mid), "name": m.name,
                        "model": m.model, "proto": m.proto,
                        "aimd_scale": round(self.aimd[mid].factor, 3),
                        "commands": cmds, "tx_gap_ms": _stats(gaps)}
        return {
            "mode": "multi-bus-write" if self.allow_write else "multi-bus-readonly",
            "elapsed_s": round(elapsed, 1),
            "cpu_pct": self._cpu_pct,
            "safety": self.safety.snapshot() if self.safety is not None else None,
            "command_port": self.port.stats() if self.port is not None else None,
            "write_path": self.write_stats(),
            "buses": self._last_bus_stats,
            "assignment": self.assigned.to_dict(),
            "per_motor": per,
            "windows": reports[-8:],
        }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="多总线只读内核（自动发现/分配，不发写帧）")
    ap.add_argument("--registry", default="~/ROS2/arm_ws/config/registry.json")
    ap.add_argument("--profile", default="~/ROS2/arm_ws/config/profile.json")
    ap.add_argument("--devices", default="auto",
                    help="auto=扫描 /dev/pcan*；或逗号分隔的路径列表")
    ap.add_argument("--minutes", type=float, default=1.0)
    ap.add_argument("--window", type=float, default=1.0)
    ap.add_argument("--budget", type=float, default=None, help="单条总线帧率上限")
    ap.add_argument("--dynamic-hz", type=float, default=150.0)
    ap.add_argument("--record", action="store_true")
    ap.add_argument("--session-root", default="~/arm_sessions")
    ap.add_argument("--tag", default="multi")
    ap.add_argument("--imu", action="store_true")
    ap.add_argument("--allow-write", action="store_true",
                    help="第 2 段：构造指令队列/安全层（CLI 无指令源，默认关闭）")
    args = ap.parse_args(argv)

    devices = None if args.devices.strip().lower() == "auto" else \
        [p.strip() for p in args.devices.split(",") if p.strip()]
    registry = _load_registry(Path(args.registry).expanduser())
    profile = load_profile(args.profile)
    book = from_registry(registry, profile, dynamic_hz=args.dynamic_hz)
    runner = MultiBusRunner(book, devices, args.budget, record=args.record,
                            session_root=args.session_root, tag=args.tag, imu=args.imu,
                            allow_write=args.allow_write)
    summary = runner.run(args.minutes, args.window)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    text = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    if runner.recorder is not None and runner.recorder.dir is not None:
        (Path(runner.recorder.dir) / "report.json").write_text(text, encoding="utf-8")
    out = Path(args.session_root).expanduser() / "last_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())