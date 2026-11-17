# -*- coding: utf-8 -*-
"""多总线只读内核：自动发现总线、自动分配电机、按总线各自排表。

与 `runner.py`（单总线）的分工：本模块是「第 1 段只读」的多总线版本。
纪律不变：只发 0x9A/0x9C/0x92。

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
from .imu_link import ImuSession
from .recorder import SessionRecorder
from .router import Assignment, assign
from .runner import _load_registry, _stats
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
                 stop_event=None, adapter: DeviceAdapter | None = None):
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

    # ---- 与单总线 runner 兼容的计数视图（node.py 用 _sent/_recv）---------
    @property
    def _sent(self) -> dict:
        return self.sent

    @property
    def _recv(self) -> dict:
        return self.recv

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
            if self.on_reply is not None:
                try:
                    self.on_reply(mid, parsed, t_ns)
                except Exception as exc:
                    if not self.quiet:
                        print(f"[multi] on_reply 异常：{type(exc).__name__}: {exc}", flush=True)
            n += 1
        return n

    def _send(self, bus: str, mid: int, cmd: int) -> None:
        can_id, payload = self.adapter.build_command(
            mid, cmd, self._proto.get(mid, "V44"))
        t_ns = self.pool.send(bus, can_id, payload)
        self.sent[(mid, cmd)] = self.sent.get((mid, cmd), 0) + 1
        self.tx_ns.setdefault(mid, []).append(t_ns)
        if self.recorder:
            self.recorder.record(t_ns, can_id, payload, tx=True)
        if self.blackbox:
            self.blackbox.record(t_ns, can_id, payload, tx=True)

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
            "mode": "multi-bus-readonly",
            "elapsed_s": round(elapsed, 1),
            "cpu_pct": self._cpu_pct,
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
    args = ap.parse_args(argv)

    devices = None if args.devices.strip().lower() == "auto" else \
        [p.strip() for p in args.devices.split(",") if p.strip()]
    registry = _load_registry(Path(args.registry).expanduser())
    profile = load_profile(args.profile)
    book = from_registry(registry, profile, dynamic_hz=args.dynamic_hz)
    runner = MultiBusRunner(book, devices, args.budget, record=args.record,
                            session_root=args.session_root, tag=args.tag, imu=args.imu)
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
