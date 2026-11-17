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

from arm_protocol.parse import parse_reply

from .blackbox import BlackBox
from .bus import BusPool
from .capability import CapabilityBook, from_registry, load_profile
from .imu_link import ImuSession
from .recorder import SessionRecorder
from .router import Assignment, assign, probe
from .runner import _load_registry, _stats
from .scheduler import AdaptiveScale, Scheduler
from .state_cache import StateCache

QUERY_PREFIX = 0x140


class MultiBusRunner:
    def __init__(self, book: CapabilityBook, devices: list[str] | None = None,
                 budget: float | None = None, record: bool = False,
                 session_root: str = "~/arm_sessions", tag: str = "", keep: bool = False,
                 imu: bool = False, imu_socket: str | None = None,
                 on_reply=None, drop_motor: int = 0, quiet: bool = False,
                 blackbox: bool = False,
                 blackbox_root: str = "~/arm_sessions/_blackbox",
                 stop_event=None):
        self.book = book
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
        self.aimd: dict[str, AdaptiveScale] = {}
        self.sent: dict[tuple[int, int], int] = {}
        self.recv: dict[tuple[int, int], int] = {}
        self.tx_ns: dict[int, list[int]] = {}
        self._subbook: dict[str, CapabilityBook] = {}
        self._sched: dict[str, Scheduler] = {}
        self._last_probe = 0.0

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
        ids = [m.motor_id for m in self.book.motors]
        reach = probe(self.pool, ids)
        self.assigned = assign(self.book, reach, prev=self.assigned.mapping)
        self._rebuild()
        if not self.quiet:
            print(f"[multi] 总线 {self.pool.paths()}；分配 {self.assigned.to_dict()}；"
                  f"未落位 {self.assigned.unmapped}", flush=True)
        self._last_probe = time.perf_counter()
        return self.assigned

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
            self.aimd.setdefault(b, AdaptiveScale())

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
            parsed = parse_reply(self._proto.get(mid, "V44"), can_id, data, None)
            if not parsed or not self.cache.known(mid):
                continue
            cmd = int(parsed.get("cmd", 0))
            self.recv[(mid, cmd)] = self.recv.get((mid, cmd), 0) + 1
            self.cache.update(mid, parsed, t_ns, cmd)
            if self.on_reply is not None:
                try:
                    self.on_reply(mid, parsed, t_ns)
                except Exception as exc:
                    if not self.quiet:
                        print(f"[multi] on_reply 异常：{type(exc).__name__}: {exc}", flush=True)
            n += 1
        return n

    def _send(self, bus: str, mid: int, cmd: int) -> None:
        payload = bytes([cmd, 0, 0, 0, 0, 0, 0, 0])
        t_ns = self.pool.send(bus, QUERY_PREFIX + mid, payload)
        self.sent[(mid, cmd)] = self.sent.get((mid, cmd), 0) + 1
        self.tx_ns.setdefault(mid, []).append(t_ns)
        if self.recorder:
            self.recorder.record(t_ns, QUERY_PREFIX + mid, payload, tx=True)
        if self.blackbox:
            self.blackbox.record(t_ns, QUERY_PREFIX + mid, payload, tx=True)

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
        t_end = t_start + minutes * 60.0
        reports = []
        try:
            while time.perf_counter() < t_end and not (
                    self.stop_event is not None and self.stop_event.is_set()):
                if time.perf_counter() - self._last_probe >= rebalance_s:
                    opened, removed = self.pool.rescan()
                    # 总线增减要重探测；**有电机暂时没落位时也要再探测**——
                    # 否则「总线刚回来、电机还没答话」的那一次探测失败会被永久记住。
                    if opened or removed or self.assigned.unmapped:
                        if not self.quiet and (opened or removed):
                            print(f"[multi] 总线变化 +{opened} -{removed}", flush=True)
                        self._discover()

                w0 = time.perf_counter()
                plan = {b: self._sched[b].plan(book, scale=self.aimd[b].factor)
                        for b, book in self._subbook.items()}
                idx = {b: 0 for b in plan}
                sent0 = dict(self.sent)
                recv0 = dict(self.recv)
                tx_log = []          # (发送时刻, 电机, 命令)：窗口末尾留 grace，避免把“还在路上”的回包算成丢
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
                        self._pump()
                        time.sleep(min(at - now, 0.0004))
                        continue
                    slot = plan[bus].slots[idx[bus]]
                    idx[bus] += 1
                    try:
                        self._send(bus, slot.motor_id, slot.command)
                    except Exception as exc:
                        if not self.quiet:
                            print(f"[multi] {bus} 发送失败，重新发现：{exc}", flush=True)
                        self._discover()
                        aborted = True
                        break
                    self._pump()
                    tx_log.append((time.perf_counter(), slot.motor_id,
                                   slot.command))

                GRACE_S = 0.02
                cutoff = time.perf_counter() - GRACE_S
                sent_ok = {}
                for t_tx, mid_tx, cmd_tx in tx_log:
                    if t_tx <= cutoff:
                        key = (mid_tx, cmd_tx)
                        sent_ok[key] = sent_ok.get(key, 0) + 1
                for bus in plan:
                    lost = got = 0
                    for (mid, cmd), d_sent in sent_ok.items():
                        if self.assigned.mapping.get(mid) != bus:
                            continue
                        d_recv = (self.recv.get((mid, cmd), 0)
                                  - recv0.get((mid, cmd), 0))
                        got += max(0, d_recv)
                        lost += max(0, d_sent - d_recv)
                    if got + lost > 0:
                        self.aimd[bus].on_window(lost, got + lost)
                    reports.append({
                        "t": round(time.perf_counter() - t_start, 1), "bus": bus,
                        "plan_hz": round(plan[bus].bus_frames_per_s, 1),
                        "sent": got + lost, "lost": lost,
                        "scale": round(self.aimd[bus].factor, 3),
                        "aborted": aborted,
                    })
                    # 诊断钩子：ARM_WINDOW_LOG=<path> 时逐窗写每台每命令的发送/回收数。
                    if os.environ.get("ARM_WINDOW_LOG"):
                        per = {}
                        for (mid, cmd), ds in sent_ok.items():
                            if self.assigned.mapping.get(mid) != bus:
                                continue
                            dr = (self.recv.get((mid, cmd), 0)
                                  - recv0.get((mid, cmd), 0))
                            if ds or dr:
                                per[f"{mid}:{cmd:#04x}"] = [ds, dr]
                        try:
                            with open(os.environ["ARM_WINDOW_LOG"], "a",
                                      encoding="utf-8") as fh:
                                fh.write(json.dumps({
                                    "t": reports[-1]["t"], "bus": bus,
                                    "scale": reports[-1]["scale"],
                                    "per": per}, ensure_ascii=False) + "\n")
                        except OSError:
                            pass
        finally:
            el = max(1e-9, time.perf_counter() - t_start)
            if self.imu:
                try:
                    self.imu.stop()
                except Exception:
                    pass
            if self.recorder:
                self.recorder.stop()
            if self.blackbox:
                self.blackbox.stop()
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
                        "commands": cmds, "tx_gap_ms": _stats(gaps)}
        return {
            "mode": "multi-bus-readonly",
            "elapsed_s": round(elapsed, 1),
            "buses": self.pool.stats(),
            "assignment": self.assigned.to_dict(),
            "per_motor": per,
            "windows": reports[-4:],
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
    out = Path(args.session_root).expanduser() / "last_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
