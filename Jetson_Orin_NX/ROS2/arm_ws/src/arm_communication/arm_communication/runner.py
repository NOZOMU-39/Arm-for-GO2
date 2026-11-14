# -*- coding: utf-8 -*-
"""只读测量/验收内核（第 1 段：接管总线但只发查询，不发任何控制帧）。

它不是 ROS 节点，是一条能独立跑的最小闭环：
    能力档案 → 调度表 → 按表发查询 → 收帧解析 → 状态缓存 → 逐窗统计（AIMD）
                                               └→ 原始帧落盘（可选）

用法::

    PYTHONPATH=src python3 -m arm_communication.runner \
        --registry ~/ROS2/arm_ws/config/registry.json \
        --minutes 10 --record --tag readonly10

输出：每秒一行报表；结束时打印 JSON 摘要并写 sessions/<本次>/report.json。
安全：本模块**只发 0x9A/0x9C/0x92 查询**，代码路径里没有任何写命令字（0x80/0x81/0xA1…）。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

from arm_protocol.parse import parse_reply

from .capability import CapabilityBook, from_registry, load_profile, save_profile
from .device import CanDevice
from .recorder import SessionRecorder
from .scheduler import AdaptiveScale, Scheduler
from .state_cache import StateCache

QUERY_PREFIX = 0x140


def _sleep_until(t_target: float) -> None:
    """混合等待：>1.5 ms 先睡到差 1 ms，再自旋收尾（sleep 粒度不够细）。"""
    while True:
        remain = t_target - time.perf_counter()
        if remain <= 0:
            return
        if remain > 0.0015:
            time.sleep(remain - 0.001)
        else:
            while time.perf_counter() < t_target:
                pass
            return


def _load_registry(path: Path) -> list[dict]:
    if not path.exists():
        raise SystemExit(f"注册表不存在: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _stats(values: list[float]) -> dict:
    if not values:
        return {}
    return {
        "n": len(values),
        "mean": round(statistics.fmean(values), 3),
        "p95": round(sorted(values)[max(0, int(len(values) * 0.95) - 1)], 3),
        "max": round(max(values), 3),
    }


class ReadOnlyRunner:
    def __init__(self, book: CapabilityBook, device: str, budget: float | None,
                 record: bool, session_root: str, tag: str, keep: bool):
        self.book = book
        self.scheduler = Scheduler(max_bus_frames_per_s=budget)
        self.aimd = AdaptiveScale()
        self.cache = StateCache([m.motor_id for m in book.motors])
        self.dev = CanDevice(device)
        self.device_path = device
        self.recorder = SessionRecorder(session_root, meta={
            "device": device,
            "dynamic_hz": book.dynamic_hz,
            "motors": [{
                "id": m.motor_id, "name": m.name, "proto": m.proto,
                "model": m.model, "min_self_gap_ms": m.min_self_gap_ms,
                "commands": [{"command": c.command, "target_hz": c.target_hz}
                             for c in m.commands],
            } for m in book.motors],
        }, tag=tag, keep=keep) if record else None
        self._motor_cfg = {}
        self._sent: dict[tuple[int, int], int] = {}
        self._recv: dict[tuple[int, int], int] = {}
        self._send_times: list[float] = []
        self._reply_gaps: dict[int, list[float]] = {}
        self._last_reply_ns: dict[int, int] = {}
        self._drift: list[float] = []

    # ---- 收帧 -----------------------------------------------------------
    def _pump(self) -> int:
        n = 0
        for can_id, data, t_ns in self.dev.drain():
            if self.recorder:
                self.recorder.record(t_ns, can_id, data, tx=False)
            if 0x140 <= can_id <= 0x15F:
                mid = can_id - 0x140
            elif 0x240 <= can_id <= 0x25F:
                mid = can_id - 0x240
            else:
                continue
            cfg = self._motor_cfg.get(mid)
            parsed = parse_reply(_proto_of(can_id, self._motor_cfg), can_id, data, cfg)
            if not parsed or not self.cache.known(mid):
                continue
            cmd = int(parsed.get("cmd", 0))
            key = (mid, cmd)
            self._recv[key] = self._recv.get(key, 0) + 1
            self.cache.update(mid, parsed, t_ns, cmd)
            prev = self._last_reply_ns.get(mid)
            if prev:
                self._reply_gaps.setdefault(mid, []).append((t_ns - prev) / 1e6)
            self._last_reply_ns[mid] = t_ns
            n += 1
        return n

    # ---- 主循环 ---------------------------------------------------------
    def run(self, minutes: float, window_s: float) -> dict:
        self.dev.open()
        if self.recorder:
            self.recorder.start()
        t_start = time.perf_counter()
        t_end = t_start + minutes * 60.0
        cycle = 0
        reports = []
        try:
            while time.perf_counter() < t_end:
                plan = self.scheduler.plan(self.book, scale=self.aimd.factor)
                base = time.perf_counter()
                recv_start = dict(self._recv)
                win_sent: dict[tuple[int, int], int] = {}
                for slot in plan.slots:
                    if time.perf_counter() >= t_end:
                        break
                    _sleep_until(base + slot.at_s)
                    mid = slot.motor_id
                    t_tx = self.dev.send(QUERY_PREFIX + mid, bytes([slot.command, 0, 0, 0, 0, 0, 0, 0]))
                    if self.recorder:
                        self.recorder.record(t_tx, QUERY_PREFIX + mid,
                                             bytes([slot.command, 0, 0, 0, 0, 0, 0, 0]), tx=True)
                    self.cache.note_tx(mid, slot.command)
                    self._sent[(mid, slot.command)] = self._sent.get((mid, slot.command), 0) + 1
                    win_sent[(mid, slot.command)] = win_sent.get((mid, slot.command), 0) + 1
                    n = self._pump()
                    # 回复不需要逐帧等；有就收，没有就继续发下一帧
                    if len(self._drift) < 200_000:
                        self._drift.append(time.perf_counter() - (base + slot.at_s))
                # 窗口收尾：把运输中的回复收完
                time.sleep(0.002)
                self._pump()
                cycle += 1
                rep = self._window_report(cycle, win_sent, plan, recv_start)
                reports.append(rep)
                print(json.dumps(rep, ensure_ascii=False), flush=True)
                time.sleep(max(0.0, window_s - (time.perf_counter() - base)))
        finally:
            self._elapsed = time.perf_counter() - t_start
            self.dev.close()
            summary = self._summary(reports, minutes)
            if self.recorder:
                rec = self.recorder.stop()
                summary["recording"] = {"dir": str(self.recorder.dir), **rec}
                (self.recorder.dir / "report.json").write_text(
                    json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return summary

    # ---- 报表 -----------------------------------------------------------
    def _window_report(self, cycle: int, win_sent: dict, plan, recv_start: dict) -> dict:
        # 期望 vs 实收：只统计本窗口内的增量（窗口边界误差由长时间平均吸收）
        per_motor = {}
        for motor in self.book.motors:
            mid = motor.motor_id
            cmds = {}
            for spec in motor.commands:
                key = (mid, spec.command)
                exp = win_sent.get(key, 0)
                got = self._recv.get(key, 0) - recv_start.get(key, 0)
                cmds[f"{spec.command:#04x}"] = {"sent": exp, "got": got}
            per_motor[str(mid)] = cmds
        return {
            "cycle": cycle,
            "scale": round(self.aimd.factor, 4),
            "bus_hz": round(plan.bus_frames_per_s, 1),
            "plan_hz": {str(k): round(v, 1) for k, v in plan.per_motor_hz.items()},
            "tx_total": self.dev.tx_count,
            "rx_total": self.dev.rx_count,
            "per_motor": per_motor,
            "drift_ms": round(statistics.fmean(self._drift[-2000:]) * 1000 if self._drift else 0, 3),
        }

    def _achieved(self) -> dict:
        """按累计计数算每台每命令的达成率（窗口边界误差在长时间下可忽略）。"""
        return {f"{m}:{c:#04x}": v for (m, c), v in sorted(self._recv.items())}

    def _summary(self, reports: list[dict], minutes: float) -> dict:
        elapsed = max(1e-9, getattr(self, "_elapsed", minutes * 60.0))
        out = {
            "device": self.device_path,
            "minutes": minutes,
            "scale_final": round(self.aimd.factor, 4),
            "tx_frames": self.dev.tx_count,
            "rx_frames": self.dev.rx_count,
            "tx_hz": round(self.dev.tx_count / elapsed, 2),
            "rx_hz": round(self.dev.rx_count / elapsed, 2),
            "per_command": {f"{m}:{c:#04x}": {"sent": s, "got": self._recv.get((m, c), 0),
                                              "loss_pct": round(100.0 * (1 - self._recv.get((m, c), 0) / s), 2)
                                              if s else None}
                            for (m, c), s in sorted(self._sent.items())},
            "reply_gap_ms": {str(mid): _stats(gaps[-20000:]) for mid, gaps in self._reply_gaps.items()},
            "windows": reports[-3:],
        }
        if self.recorder:
            out["recording_dir"] = str(self.recorder.dir)
        return out


def _proto_of(can_id: int, cfg_map: dict) -> str:
    mid = (can_id & 0x0F) if 0x140 <= can_id <= 0x15F else (can_id - 0x240 if 0x240 <= can_id <= 0x25F else 0)
    return cfg_map.get(mid, {}).get("proto", "V44")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="只读测量内核（不发任何控制帧）")
    ap.add_argument("--registry", default="~/ROS2/arm_ws/config/registry.json")
    ap.add_argument("--profile", default="~/ROS2/arm_ws/config/profile.json")
    ap.add_argument("--device", default="/dev/pcanusb32")
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--window", type=float, default=1.0)
    ap.add_argument("--dynamic-hz", type=float, default=None)
    ap.add_argument("--budget", type=float, default=None, help="总线总帧率上限（帧/s）")
    ap.add_argument("--record", action="store_true")
    ap.add_argument("--session-root", default="~/arm_sessions")
    ap.add_argument("--tag", default="readonly")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args(argv)

    registry = _load_registry(Path(args.registry).expanduser())
    profile = load_profile(args.profile)
    book = from_registry(registry, profile,
                         dynamic_hz=args.dynamic_hz if args.dynamic_hz else 150.0)
    runner = ReadOnlyRunner(book, args.device, args.budget, args.record,
                            args.session_root, args.tag, args.keep)
    runner._motor_cfg = {int(e["id"]): e for e in registry}
    print(f"# 只读内核启动: {len(book.motors)} 台, device={args.device}, "
          f"计划 {book.total_requested_hz():.1f} 帧/s, 时长 {args.minutes} min", flush=True)
    summary = runner.run(args.minutes, args.window)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    out = Path(args.session_root).expanduser() / "last_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
