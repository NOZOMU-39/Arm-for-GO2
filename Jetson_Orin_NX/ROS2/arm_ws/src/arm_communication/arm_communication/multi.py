# -*- coding: utf-8 -*-
"""多总线只读内核：自动发现总线、自动分配电机、按总线各自排表。

与 `runner.py`（单总线）的分工：本模块是「第 1 段只读」的多总线版本。
第 1 段纪律：只发 0x9A/0x9C/0x92；第 2 段在 allow_write 下才发调用方组好的写帧。

热插拔语义（用户 2026-11-17 要求）：
- 总线清单周期性重扫；新增总线立刻纳入，消失的总线其电机重新探测落位；
- 电机在哪条总线由适配器当场问出来，配置里**不存总线绑定**。

2026-11-18 P0（总线/探针）：
- 探测先判总线是否回灌 TX（PCAN 自收），避免把盲扫范围内的 ID 全部当成在线；
  判别用的 canary 是一条只读查询（0x9C 读数，发往未登记/未占用地址），由适配器组帧；
- 重探测拆成窗口末尾的小分片，只探候选总线/候选 ID，其它总线不再停 ≥100 ms；
- 瞬时 EAGAIN 只丢单帧并计数；bus-off 才摘总线并闩锁，单次错误不触发整栈重探。
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import threading
import time
from collections import deque
from pathlib import Path

from arm_protocol.capability import CapabilityBook, from_registry, load_profile
from arm_protocol.motor import MotorDeviceAdapter

from .adapter import DeviceAdapter
from .blackbox import BlackBox
from .bus import BusFaultError, BusPool, BusTransientError
from .command import CommandPort, PRIORITY_ALGORITHM, PRIORITY_SAFETY, SubmitResult
from . import record_channels
from .imu_link import ImuSession
from .recorder import SessionRecorder
from .router import Assignment, assign
from .runner import _load_registry, _stats
from .safety import SafetySupervisor
from .scheduler import AdaptiveScale, Scheduler
from .state_cache import StateCache


# 与 bus.py 同一口径：这些 errno 只代表这一帧没挤进发送队列，不代表总线坏了。
_TRANSIENT_ERRNOS = frozenset({
    errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR, errno.ENOBUFS,
})


def _is_transient_tx(exc: BaseException) -> bool:
    return isinstance(exc, BusTransientError) or \
        getattr(exc, "errno", None) in _TRANSIENT_ERRNOS


class _BusProbeView:
    """把总线池收窄成「一条总线 + 一个探测者」的视图。

    探测必须**只碰候选总线**：其它总线的帧仍由 runner 正常抽包/解析，不能因为
    一条总线在探测就把别的总线晾着（2026-11-18：其它总线不得出现 ≥100 ms 空洞）。
    """

    def __init__(self, runner: "MultiBusRunner", bus: str):
        self.runner = runner
        self.bus = bus

    def paths(self) -> list[str]:
        return [self.bus]

    def send(self, path: str, can_id: int, data: bytes) -> int:
        return self.runner.pool.send(path, can_id, data)

    def collect(self, timeout: float = 0.0):
        frames = self.runner.pool.collect(timeout=timeout)
        if frames:
            self.runner._ingest(frames)
        # 安全帧不因探测而延迟；普通指令保持排队，由窗口内的正常路径发。
        if self.runner.allow_write and self.runner.safety is not None:
            try:
                self.runner._service_write_path(
                    time.perf_counter_ns(), poll_silence=False)
            except Exception:
                pass
        return [f for f in frames if f[0] == self.bus]

    def down(self) -> dict:
        return self.runner.pool.down()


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
                 rate_scale: float = 1.0,
                 safety: SafetySupervisor | None = None,
                 probe_chunk_ids: int = 8, motor_timeout_s: float = 2.0,
                 probe_retry_s: float = 5.0):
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
        # 录制改为运行时可开关（2026-11-24 录制框架）：构造时只记参数，session 由
        # start_record() 现开、stop_record() 现收；record=True 时 run() 开头自动开一段全录，
        # 保持旧 CLI 行为。self.recorder 保留最近一次的对象（停止后仍能读 .dir）。
        self.recorder = None
        self.imu = None
        self._recording = False
        self._rec_motors = None          # None = 不按电机过滤（全录）
        self._rec_sel = None
        self._rec_channels = None      # 界面原始清单（None = 全录）
        self._rec_lock = threading.Lock()
        self._rec_cfg = {
            "root": session_root, "tag": tag, "keep": keep,
            "imu_socket": imu_socket, "auto": bool(record), "auto_imu": bool(imu),
            "meta": {
                "device": "auto" if not devices else devices,
                "dynamic_hz": book.dynamic_hz,
                "motors": [{"id": m.motor_id, "name": m.name, "proto": m.proto,
                            "model": m.model, "min_self_gap_ms": m.min_self_gap_ms,
                            "commands": [{"command": c.command, "target_hz": c.target_hz}
                                         for c in m.commands]} for m in book.motors],
            },
        }
        self.blackbox = BlackBox(root=blackbox_root, meta={"source": "blackbox"}) \
            if blackbox else None

        self.assigned = Assignment()
        self.pool = BusPool(self.devices or None)
        # 设零/复位等独占流程期间暂停调度，避免把复位中的电机当静默触发安全层。
        self._paused_until = 0.0
        # 2026-11-19 用户假设（两个 PCAN 共享 USB 2.0）验证用：全局降频开关，
        # 只按比例缩放查询频率，不改窗口/安全阈值（默认 1.0 不动）。
        self.rate_scale = max(0.05, min(1.0, float(rate_scale)))
        # 写路径回执（2026-11-18 复盘）：此前 _send_frame 的返回值、bus 为 None、
        # 暂停丢帧全都是静默的，事故窗口无法证明帧是否上过总线。这里逐台逐命令
        # 记 tx_fail，并保留失败原因；tx_ok 就是 self.sent（真正交给总线的那一帧）。
        self.tx_fail: dict[tuple[int, int], int] = {}
        self.tx_fail_last: dict[tuple[int, int], str] = {}
        self.tx_fail_reasons: dict[str, int] = {}
        # 安全层/停止帧真正上总线失败的次数（per motor）。入队成功 ≠ 已发出：
        # node 的 StopHoldTracker 需要拿到这个反馈，否则会拿"已入队"当"已发"。
        self.stop_tx_fail: dict[int, int] = {}
        self.submit_rejects: dict[str, int] = {}
        # 逐台 AIMD（用户 2026-11-17 定）：退让只降某一台，不再让整条总线陪跑。
        self.aimd: dict[int, AdaptiveScale] = {}
        self.sent: dict[tuple[int, int], int] = {}
        self.recv: dict[tuple[int, int], int] = {}
        # 2026-11-19：原来是无上限 list，每帧 append 一次（约 580 条/s），
        # 跑 1.5 h 累积约 310 万个 int 常驻 gen2，Python 全量 GC 扫这些对象
        # 就是总线上 240–260 ms 的空洞（实测：跑 7 min 时最大空洞 77 ms，
        # 跑 1.5 h 时 260 ms，超过安全层 250 ms 就闩锁）。只在 _summary()
        # 退出时用来算 tx_gap_ms，因此只保留最近一段即可。
        self.tx_ns: dict[int, deque] = {}
        self._last_tx: dict[int, float] = {}   # 每台最近一次「实际发出」的 perf_counter
        self._subbook: dict[str, CapabilityBook] = {}
        self._sched: dict[str, Scheduler] = {}
        self._last_probe = 0.0
        # 每台最近一次回复的 perf_counter。用于「电机换到另一条已打开的总线」时
        # 触发重探测：总线集合没变，rescan 看不出来，只能靠回复超时发现。
        self._last_rx: dict[int, float] = {}
        self._motor_timeout_s = float(motor_timeout_s)
        self._last_bus_stats: dict = {}
        self._cpu_pct: float | None = None

        # ---- 协作式重探测（2026-11-18 P0）---------------------------------
        # 旧实现一发现掉线/新增/静默就在窗口之间调阻塞式 _discover()，整栈一起停
        # 1 s 以上；现在只把候选 ID 排队，每个窗口末尾只探一个 chunk（≤8 个 ID），
        # 其它总线只被推迟一个 chunk 的时间（约 60 ms，< 100 ms）。
        self._probe_requests: list[dict] = []
        self._probe_blind_buses: set[str] = set()
        # 已落位但总线掉线/拔掉的电机；总线再出现时要绕过冷却立刻重探，
        # 否则「唯一一条总线拔掉再插回」会永远找不到原来的电机。
        self._lost_ids: set[int] = set()
        self._probe_task: dict | None = None
        self._probe_chunk_ids = max(1, int(probe_chunk_ids))
        self._probe_retry_s = max(0.0, float(probe_retry_s))
        self._last_probe_cycle_end = 0.0
        self._probe_cycles = 0
        self._probe_chunks = 0
        self._probe_chunk_failures = 0
        self._probe_last_error = ""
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
                       reading: bool = False,
                       allow_stop_when_disabled: bool = False) -> SubmitResult:
        """把一条已组好的 8 字节写帧交给指令队列，返回明确回执（ok + 原因）。

        只读模式、非法 ID、盲发现电机一律拒绝**并说明原因**（不再静默 False）。
        队列按优先级/时限/一台一条决定何时发；真正发送仍在总线线程里。

        reading=True 表示"只读查询帧"（0x70 运行模式、0x9A 状态等）：
        失能闸只为挡住会重新上力的写帧（0x81 等）。若查询帧也被失能闸拦下，
        0x70 恢复门就永远读不到 runmode，恢复流程会把自己锁死。
        """
        if not self.allow_write or self.port is None:
            return self._reject("allow_write_off")
        # 2026-11-19 修：显式停止（操作者 kind=3 / 看门狗重发）必须能穿过失能闸。
        # 原来只放行 0x80/0x88，导致失能过程中补发的 0x81/0xA4 被拦，
        # 停止永远发不出去 → stop_guard 判"未确认停住" → 整臂闩锁（自锁）。
        _stop_like = bytes(frame[:1]) in (b"\x81", b"\xA4")
        if (not reading) and int(mid) in self.disabled \
                and bytes(frame[:1]) not in (b"\x80", b"\x88") \
                and not (allow_stop_when_disabled and _stop_like):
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
    def _canary_frame(self, known) -> tuple[int, bytes] | None:
        """让适配器给一条只读查询 canary，地址选未登记/未占用的 ID。

        通信层不写死命令字与地址换算：候选 ID 来自适配器给的扫描集合，
        canary 的 CAN ID/payload 由适配器的 canary_frame() 组；已登记电机的
        ID 一律跳过——canary 绝不发往任何一台真实登记的电机。
        """
        builder = getattr(self.adapter, "canary_frame", None)
        if builder is None:
            return None
        try:
            scan = self.adapter.scan_ids(known)
        except Exception:
            scan = list(known)
        occupied = {int(m) for m in known}
        for mid in scan:
            try:
                mid = int(mid)
            except (TypeError, ValueError):
                continue
            if mid in occupied:
                continue
            try:
                frame = builder(mid)
                return int(frame[0]), bytes(frame[1])
            except Exception:
                continue
        return None

    def _detect_self_echo(self, paths: list[str] | None = None) -> None:
        """让总线池判断自己是否回灌 TX；旧假池/WritePool 没有该方法就跳过。

        canary 必须是**只读协议查询**（0x9C 读数），CAN ID/payload 由适配器给，
        地址选一个未登记/未占用的 ID；本层不造帧、不发往已登记电机。
        """
        detect = getattr(self.pool, "detect_self_echo", None)
        if detect is None:
            return
        canary = self._canary_frame([m.motor_id for m in self.book.motors])
        if canary is None:
            return
        try:
            out = detect(canary, paths=paths) if paths is not None else detect(canary)
        except Exception as exc:
            self._probe_last_error = f"echo:{type(exc).__name__}: {exc}"
            return
        if not self.quiet:
            echo_buses = [p for p, v in out.items() if v]
            if echo_buses:
                print(f"[multi] 检测到自收回灌 {echo_buses}，已启用逐字节回显过滤",
                      flush=True)

    def _discover(self) -> Assignment:
        self.pool.set_devices(self.devices or None)
        self.pool.open_all()
        # 先判自收，再探测：PCAN 若把 TX 回灌到 RX，盲扫会把全部 ID 都当成在线。
        self._detect_self_echo()
        known = [m.motor_id for m in self.book.motors]
        # 盲扫范围由适配器给（通信层不写死台数/ID）。只发适配器的探针命令（只读），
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
        self._last_probe = now
        self._last_probe_cycle_end = now
        self._probe_requests = []
        self._probe_blind_buses = set()
        self._probe_task = None
        self._lost_ids = set(self.assigned.unmapped)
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
        只能靠回复超时发现，然后只把这些候选 ID 排队重探（不扫全栈）。
        """
        now = time.perf_counter() if now is None else now
        return sorted(
            mid for mid in self.assigned.mapping
            if now - self._last_rx.get(mid, 0.0) > self._motor_timeout_s)

    def _queue_probe(self, ids, reason: str, buses=None) -> None:
        """只把候选 ID 排进队列；真正的探测在窗口末尾分片执行。"""
        ids = sorted({int(m) for m in ids})
        if not ids:
            return
        self._probe_requests.append({
            "ids": ids,
            "buses": sorted(buses) if buses is not None else None,
            "reason": reason,
        })

    def _detach_bus(self, bus: str) -> list[int]:
        """把一条故障/拔掉的总线从分配里摘掉，返回需要重找落位的电机。"""
        lost = sorted(mid for mid, b in list(self.assigned.mapping.items())
                      if b == bus)
        for mid in lost:
            self.assigned.mapping.pop(mid, None)
        self._lost_ids.update(lost)
        if lost:
            self._rebuild()
        return lost

    def _build_probe_task(self) -> dict | None:
        """把排队请求合并成 (候选总线, ID 片) 队列；重复 ID 只探一次。"""
        live = self.pool.paths()
        if not live or not (self._probe_requests or self._probe_blind_buses):
            return None
        known = {m.motor_id for m in self.book.motors}
        per_bus: dict[str, set[int]] = {}
        blind = sorted(self._probe_blind_buses & set(live))
        if blind:
            try:
                blind_ids = [m for m in self.adapter.scan_ids(sorted(known))
                             if m not in known]
            except Exception:
                blind_ids = []
            for b in blind:
                per_bus.setdefault(b, set()).update(blind_ids)
        reasons = []
        for req in self._probe_requests:
            reasons.append(req.get("reason", ""))
            buses = req["buses"] if req["buses"] is not None else live
            for b in buses:
                if b in live:
                    per_bus.setdefault(b, set()).update(req["ids"])
        self._probe_requests = []
        self._probe_blind_buses = set()
        parts = {}
        for b, ids in per_bus.items():
            sids = sorted(ids)
            parts[b] = [sids[i:i + self._probe_chunk_ids]
                        for i in range(0, len(sids), self._probe_chunk_ids)]
        # 轮转：A 的第一片、B 的第一片、A 的第二片…… 后一条总线不会被前一条的
        # 盲扫（多片）饿到最后。
        chunks = deque()
        for i in range(max((len(v) for v in parts.values()), default=0)):
            for b, pp in parts.items():
                if i < len(pp):
                    chunks.append((b, pp[i]))
        if not chunks:
            return None
        return {"chunks": chunks, "reach": {}, "protos": {}, "targets": set(),
                "started": time.perf_counter(), "chunks_done": 0,
                "reasons": sorted(set(r for r in reasons if r))}

    def _probe_step(self) -> bool:
        """执行一个探测分片（≤ probe_chunk_ids 个 ID），返回是否处理了任务。"""
        task = self._probe_task
        if task is None:
            return False
        live = set(self.pool.paths())
        while task["chunks"]:
            bus, ids = task["chunks"].popleft()
            if bus not in live:
                continue
            view = _BusProbeView(self, bus)
            try:
                reach, protos = self.adapter.probe(view, ids)
            except Exception as exc:
                self._probe_chunk_failures += 1
                self._probe_last_error = f"{type(exc).__name__}: {exc}"
                live = set(self.pool.paths())
                if isinstance(exc, BusFaultError) or bus not in live:
                    lost = self._detach_bus(bus)
                    if lost:
                        self._queue_probe(lost, "bus_fault",
                                          buses=sorted(live))
                continue
            self._probe_chunks += 1
            task["chunks_done"] += 1
            # 只有真正问过（无论回没回）才把 ID 计入 targets：探测抛异常时保留
            # 旧映射，避免一次 EAGAIN 把整台电机判成未落位。
            task["targets"].update(ids)
            for mid, buses in reach.items():
                if buses:
                    task["reach"].setdefault(int(mid), set()).update(buses)
            task["protos"].update(protos)
            if not task["chunks"]:
                self._finish_probe(task)
            return True
        # 队列里全是已消失的总线：直接收尾，别让任务永远挂着。
        self._finish_probe(task)
        return True

    def _finish_probe(self, task: dict) -> None:
        """把探测结果合并进分配：保留未涉及且仍活着的映射，其余按本次结果重排。"""
        live = set(self.pool.paths())
        targets = set(task["targets"])
        prev = dict(self.assigned.mapping)
        reach: dict[int, set[str]] = {}
        for mid, bus in prev.items():
            if mid not in targets and bus in live:
                reach[mid] = {bus}
        for mid, buses in task["reach"].items():
            reach.setdefault(int(mid), set()).update(
                b for b in buses if b in live)
        known = {m.motor_id for m in self.book.motors}
        for mid in sorted(m for m, bs in reach.items() if bs and m not in known):
            self._add_discovered(mid, task["protos"].get(mid, "V3"))
        self.assigned = assign(self.book, reach, prev=prev)
        self._lost_ids.difference_update(self.assigned.mapping)
        self._lost_ids.update(self.assigned.unmapped)
        now = time.perf_counter()
        for mid in self.assigned.mapping:
            # 探测刚确认可达的电机重新记基准；不能让它继承“静默了 10 s”的旧基准。
            if mid in targets or mid not in self._last_rx:
                self._last_rx[mid] = now
        self._rebuild()
        self._probe_task = None
        self._last_probe_cycle_end = now
        self._probe_cycles += 1
        if not self.quiet:
            print(f"[multi] 重探测 {sorted(targets)} 完成；分配 "
                  f"{self.assigned.to_dict()}；未落位 {self.assigned.unmapped}",
                  flush=True)

    def _service_probe(self) -> bool:
        """窗口末尾最多执行一个探测分片；暂停/安全闩锁期间不探测。"""
        if self.paused:
            return False
        if self.safety is not None and self.safety.latched:
            return False
        if self.stop_event is not None and self.stop_event.is_set():
            return False
        if self._probe_task is None:
            self._probe_task = self._build_probe_task()
            if self._probe_task is None:
                return False
        return self._probe_step()

    def _rebalance(self, now: float) -> None:
        """周期对账：总线增减、掉线迁移、静默/未落位重探；全部后台化。"""
        opened, removed = self.pool.rescan()
        live = self.pool.paths()
        live_set = set(live)
        if opened:
            if not self.quiet:
                print(f"[multi] 总线新增 {opened}", flush=True)
            # 新总线先判自收，并盲扫一次未知 ID（同样分片，不阻塞其它总线）。
            self._detect_self_echo(paths=opened)
            self._probe_blind_buses.update(opened)
            # 重插/新增的总线：掉线/未落位的电机要立刻在这条新总线上重探，
            # 不受 5 s 冷却限制，否则「唯一总线拔插」永远回不来。仍在别的活总线上
            # 的已知电机不在这里扫，交给 2 s 静默检测（避免把 A 上的电机误摘）。
            missing = sorted(self._lost_ids | set(self.assigned.unmapped))
            if missing:
                self._queue_probe(missing, "bus_open", buses=opened)
        down = self.pool.down()
        for bus in sorted(set(down) | set(removed)):
            if bus in live_set:
                continue
            lost = self._detach_bus(bus)
            if lost:
                if not self.quiet:
                    print(f"[multi] 总线 {bus} 不可用，{lost} 待重落位", flush=True)
                self._queue_probe(lost, "bus_down", buses=sorted(live_set))
        due = (now - self._last_probe_cycle_end) >= self._probe_retry_s
        stale = self._stale_motors(now)
        candidates = sorted(set(stale) | self._lost_ids
                            | set(self.assigned.unmapped))
        if candidates and due:
            if not self.quiet:
                print(f"[multi] 电机静默/未落位 {candidates}，排队重探", flush=True)
            self._queue_probe(candidates,
                              "stale" if stale else "unmapped",
                              buses=sorted(live_set))

    def probe_stats(self) -> dict:
        return {"cycles": self._probe_cycles, "chunks": self._probe_chunks,
                "chunk_failures": self._probe_chunk_failures,
                "active": self._probe_task is not None,
                "queued": len(self._probe_requests),
                "blind_buses": sorted(self._probe_blind_buses),
                "last_error": self._probe_last_error}

    # ---- 录制（运行时开关；2026-11-24 录制框架）--------------------------
    def start_record(self, tag: str = "", channels=None, imu: bool | None = None) -> dict:
        """开一段录制：新 session 目录 + 按通道清单挂接 IMU。

        channels 形如 {"items": [{"kind": "imu"|"motor", "id": ..., "param": ...}]}；
        None = 不裁剪（全部电机 + 全部 IMU 岗位），保持旧 --record 行为。
        imu 显式 True/False 覆盖「清单里有没有 IMU 行」的推断；失败了也只记原因，不碰总线。
        """
        with self._rec_lock:
            if self._recording:
                d = self.recorder.dir if self.recorder is not None else ""
                return {"ok": False, "error": "已在录制：%s" % d}
            sel = None
            motors = None
            want_imu = None
            if channels is not None:
                try:
                    sel = record_channels.normalize(channels)
                except ValueError as exc:
                    return {"ok": False, "error": str(exc)}
                # 设备级真生效（用户 2026-11-24）：清单里没写的电机那一路就不写盘。
                # 所以空清单电机 = 空集（丢弃全部电机帧），而不是「没选=全录」；
                # 只有 channels=None（旧 --record 全录路径）才是不过滤。
                motors = set(sel["motor"])
                if not sel["motor"] and not sel["imu"]:
                    return {"ok": False, "error": "清单里没有任何通道：至少选一台设备"}
                if sel["imu"]:
                    want_imu = True
                elif sel["motor"]:
                    want_imu = False
                known = {m.motor_id for m in self.book.motors}
                unknown = sorted(motors - known) if motors else []
                if unknown:
                    return {"ok": False, "error": "未知电机 id：%s" % unknown}
            if imu is None:
                imu = bool(want_imu)
            meta = dict(self._rec_cfg["meta"])
            if sel is None:
                meta["selection"] = {"motors": "all", "imu": "all"}
            else:
                meta["selection"] = {
                    "motors": sorted(motors) if motors else "none",
                    "imu": list(sel["imu"]),
                }
            rec = SessionRecorder(self._rec_cfg["root"], meta=meta,
                                  tag=tag or self._rec_cfg["tag"],
                                  keep=self._rec_cfg["keep"])
            try:
                rec.start()
            except Exception as exc:
                return {"ok": False, "error": "开会话失败：%s: %s" % (type(exc).__name__, exc)}
            self.recorder = rec
            self._rec_motors = motors
            self._rec_sel = sel
            self._rec_channels = channels
            self._recording = True
            imu_info = {"enabled": False}
            if imu:
                self.imu = ImuSession(socket_path=self._rec_cfg["imu_socket"])
                roles = sel["imu"] if sel else None
                resp = self.imu.start(str(rec.dir), tag="imu", roles=roles)
                imu_info = {"enabled": True, "ok": bool(resp.get("ok")),
                            "dir": resp.get("dir"), "error": resp.get("error")}
                if not bool(resp.get("ok")):
                    # fail-closed（用户 2026-11-24 定的红线）：清单勾了 IMU 却没起来，
                    # **宁可这段不录**，也不产出"看起来正常、实际没有 IMU"的数据。
                    # 理由：每次实验都打实弹、弹是有限的；打完才发现缺 IMU = 整组白打。
                    # 旧行为只把 ok=False 塞进 imu_info 就继续录，界面照样显示"录制中"，
                    # 操作者事后看导出才发现只有 4 路电机（2026-11-24T23-01-44 会话实况）。
                    why = str(resp.get("error") or "IMU 未就绪")
                    self.imu = None
                    self.recorder = None
                    self._recording = False
                    self._rec_motors = None
                    self._rec_sel = None
                    self._rec_channels = None
                    try:
                        rec.stop()      # 收尾电机侧，避免半开文件
                    except Exception:
                        pass
                    return {"ok": False,
                            "error": ("IMU 未就绪（%s）：已拒绝开始录制，先恢复 base/muzzle 两路再录" % why),
                            "dir": str(rec.dir), "imu": imu_info}
            # 显示口径与语义一致：有清单且没选电机 = none（那一路不写盘），
            # 只有无清单（旧全录路径）才是 all。
            shown = "all" if sel is None else (sorted(motors) if motors else "none")
            return {"ok": True, "dir": str(rec.dir), "tag": rec.tag,
                    "motors": shown,
                    "imu": imu_info, "started_ns": rec._t0_ns}

    def stop_record(self) -> dict:
        """收一段录制：先停 IMU、再停电机侧，最后按实际落盘写 channels.json。"""
        with self._rec_lock:
            if not self._recording or self.recorder is None:
                return {"ok": False, "error": "当前没有录制"}
            rec = self.recorder
            self._recording = False
            self._rec_motors = None
            imu_resp = {}
            if self.imu is not None:
                imu_resp = self.imu.stop()
                self.imu = None
            motor_meta = rec.stop()
            out = {"ok": True, "dir": str(rec.dir),
                   "duration_s": motor_meta.get("duration_s"),
                   "counts": dict(rec.counts), "imu": imu_resp}
            try:
                imu_dir = imu_resp.get("dir") if imu_resp.get("ok") else None
                imu_meta = None
                if imu_dir:
                    with open(os.path.join(imu_dir, "meta.json"), encoding="utf-8") as fh:
                        imu_meta = json.load(fh)
                doc = record_channels.build(str(rec.dir), self._rec_channels,
                                            motor_meta=motor_meta, imu_meta=imu_meta,
                                            imu_dir=imu_dir, created_ns=rec._t0_ns)
                record_channels.write(str(rec.dir), doc)
                out["channels"] = doc
            except Exception as exc:
                out["channels_error"] = "%s: %s" % (type(exc).__name__, exc)
            self._rec_sel = None
            self._rec_channels = None
            return out

    def record_status(self) -> dict:
        with self._rec_lock:
            rec = self.recorder
            return {"ok": True, "recording": self._recording,
                    "dir": str(rec.dir) if rec is not None and rec.dir else None,
                    "counts": dict(rec.counts) if rec is not None else None,
                    "motors": sorted(self._rec_motors) if self._rec_motors else "all"}

    def _record_frame(self, t_ns, can_id, data, mid=None, tx=False) -> None:
        """总线线程热路径：没在录直接返回；选了电机就只落选中电机的帧。"""
        rec = self.recorder
        if not self._recording or rec is None:
            return
        motors = self._rec_motors
        if motors is not None and mid not in motors:
            return
        rec.record(t_ns, can_id, data, tx=tx)

    # ---- 收发 -----------------------------------------------------------
    def _ingest(self, frames) -> int:
        """解析一批原始帧；正常轮询与探测视图共用，探测时其它总线的帧也照常入缓存。"""
        n = 0
        for bus, can_id, data, t_ns in frames:
            mid = None
            if 0x140 <= can_id <= 0x15F:
                mid = can_id - 0x140
            elif 0x240 <= can_id <= 0x25F:
                mid = can_id - 0x240
            self._record_frame(t_ns, can_id, data, mid=mid, tx=False)
            if self.blackbox:
                self.blackbox.record(t_ns, can_id, data, tx=False)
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

    def _pump(self) -> int:
        _t0 = time.perf_counter()
        try:
            return self._ingest(self.pool.collect(timeout=0))
        finally:
            _dt = time.perf_counter() - _t0
            if _dt > 0.03:
                try:
                    with open("/tmp/claude/armgo2/slow.log", "a", encoding="utf-8") as _f:
                        _f.write(f"pump {_dt*1000:.1f}ms\n")
                except Exception:
                    pass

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
        """发一帧查询；失败计数后**继续抛**，由调用方按瞬时/故障分流。

        瞬时（EAGAIN 等）只丢这一帧、本窗口继续；故障才摘该总线并排队重探。
        """
        if self.paused:
            self._note_tx_fail(mid, cmd, "paused")
            return False
        can_id, payload = self.adapter.build_command(
            mid, cmd, self._proto.get(mid, "V44"))
        try:
            t_ns = self.pool.send(bus, can_id, payload)
        except BusTransientError as exc:
            # 瞬时 EAGAIN：只丢这一帧，总线不摘、不重探；调用方本窗口继续。
            self._note_tx_fail(mid, cmd, "bus_transient")
            raise
        except BusFaultError as exc:
            self._note_tx_fail(mid, cmd, f"bus_fault:{type(exc).__name__}")
            raise
        except Exception as exc:
            if _is_transient_tx(exc):
                self._note_tx_fail(mid, cmd, "bus_transient")
            else:
                self._note_tx_fail(mid, cmd, f"bus_error:{type(exc).__name__}")
            raise
        self.sent[(mid, cmd)] = self.sent.get((mid, cmd), 0) + 1
        self.tx_ns.setdefault(mid, deque(maxlen=4096)).append(t_ns)
        self._record_frame(t_ns, can_id, payload, mid=mid, tx=True)
        if self.blackbox:
            self.blackbox.record(t_ns, can_id, payload, tx=True)
        if self.safety is not None:
            self.safety.note_query(mid, t_ns)
        return True

    def _send_frame(self, bus: str, mid: int, frame: bytes,
                    priority: int = PRIORITY_ALGORITHM,
                    allow_stop_when_disabled: bool = False) -> SubmitResult:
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
        if (cmd == 0x81 and int(mid) in self.disabled
                and not allow_stop_when_disabled):
            # 失能后 0x81 会把电机重新上力；拦下但必须记账（不能当没发生）。
            # 2026-11-20：#1 点动自锁的根因就在这道闸——入队侧 submit_command 已放行
            # 显式停止帧，但真正上总线时又在这里被拦，StopHoldTracker 拿"入队成功"
            # 当"已发出"，1 s 后判"未确认停住"→ 整臂闩锁。安全层/显式停止必须能穿。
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
        self.tx_ns.setdefault(mid, deque(maxlen=4096)).append(t_ns)
        self._last_tx[mid] = time.perf_counter()
        self._record_frame(t_ns, can_id, payload, mid=mid, tx=True)
        if self.blackbox:
            self.blackbox.record(t_ns, can_id, payload, tx=True)
        return SubmitResult(True, "sent")

    def _wait_until(self, t: float) -> None:
        """等到 perf_counter 的 t；最后 ~0.5 ms 忙等。"""
        _t0 = time.perf_counter()
        self._wait_until_inner(t)
        _dt = time.perf_counter() - _t0
        if _dt > 0.05:
            try:
                with open("/tmp/claude/armgo2/slow.log", "a", encoding="utf-8") as _f:
                    _f.write(f"wait_until {_dt*1000:.1f}ms\n")
            except Exception:
                pass

    @staticmethod
    def _wait_until_inner(t: float) -> None:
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
        _t0 = time.perf_counter()
        try:
            self._service_write_path_inner(now_perf_ns, poll_silence)
        finally:
            _dt = time.perf_counter() - _t0
            if _dt > 0.03:
                try:
                    with open("/tmp/claude/armgo2/slow.log", "a", encoding="utf-8") as _f:
                        _f.write(f"write_path {_dt*1000:.1f}ms\n")
                except Exception:
                    pass

    def _service_write_path_inner(self, now_perf_ns: int, poll_silence: bool = True) -> None:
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
                        priority=PRIORITY_SAFETY,
                        allow_stop_when_disabled=True)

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
            # 安全层（priority=0）的停止帧是唯一允许穿过"已失能"闸的写帧：
            # 失能后不补 0x81/0xA4，停止确认永远拿不到证据，只会把整臂闩死。
            res = self._send_frame(bus, it.motor_id, it.frame, priority=it.priority,
                                   allow_stop_when_disabled=(it.priority <= PRIORITY_SAFETY))
            if res.ok:
                self.port.note_sent(it.motor_id)
            elif it.priority <= PRIORITY_SAFETY:
                mid = int(it.motor_id)
                self.stop_tx_fail[mid] = self.stop_tx_fail.get(mid, 0) + 1

    # ---- 主循环 ---------------------------------------------------------
    def run(self, minutes: float, window_s: float = 1.0,
            rebalance_s: float = 5.0) -> dict:
        if self.blackbox:
            self.blackbox.start()
        if self._rec_cfg["auto"]:
            # 旧 CLI 行为：--record 时 run() 开头自动开一段全录；开录失败不阻断总线。
            resp = self.start_record(tag=self._rec_cfg["tag"], imu=self._rec_cfg["auto_imu"])
            if not resp.get("ok"):
                print("[record] 自动开录失败：%s" % resp.get("error"))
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
                    # 只做对账并把候选 ID 排队；真正的探测在窗口末尾分片执行，
                    # 不再在窗口之间阻塞式重扫整栈（2026-11-18：其它总线 ≥100 ms 空洞）。
                    self._rebalance(now)
                    self._last_probe = now

                win_book = dict(self._subbook)
                plan = {b: self._sched[b].plan(
                            book, scale=self.rate_scale,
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
                dead: set[str] = set()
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
                        if bus in dead:
                            continue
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
                        if _is_transient_tx(exc):
                            # 单帧 EAGAIN：丢这一帧，本窗口继续；不摘总线、不重探。
                            continue
                        if not self.quiet:
                            print(f"[multi] {bus} 发送失败，摘除该总线：{exc}",
                                  flush=True)
                        dead.add(bus)
                        lost = self._detach_bus(bus)
                        if lost:
                            self._queue_probe(lost, "bus_fault",
                                              buses=self.pool.paths())
                        if all(b in dead for b in plan):
                            aborted = True
                            break
                        continue
                    self._last_tx[mid] = time.perf_counter()
                    self._pump()

                # 窗口末尾：先执行一个探测分片（≤8 个 ID，约 60 ms），把重探测
                # 摊到多个窗口；其它总线只被推迟这一片，不会停整栈。没有分片要做时
                # 仍留 20 ms 让在途回包落地，再用「未回包数」的增量判丢：
                # 不再用 sent_ok/recv 差值——那会把上一窗的迟到回包算成本窗丢包，
                # 出现负丢包（2026-11-17 P1 实锤）。
                did_probe = False
                if (self._probe_task is not None or self._probe_requests
                        or self._probe_blind_buses):
                    did_probe = self._service_probe()
                t_after = time.perf_counter() + (0.002 if did_probe else 0.02)
                while time.perf_counter() < t_after:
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
            try:
                self.stop_record()
            except Exception as exc:
                print("[record] 收尾停止失败：%s: %s" % (type(exc).__name__, exc))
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
            ts = list(self.tx_ns.get(mid, []))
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
            "probe": self.probe_stats(),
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