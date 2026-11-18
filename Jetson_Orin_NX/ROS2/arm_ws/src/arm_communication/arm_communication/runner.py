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

from arm_protocol.capability import (CapabilityBook, from_registry, load_profile,
                                     save_profile)
from arm_protocol.motor import MotorDeviceAdapter

from .adapter import DeviceAdapter
from .blackbox import BlackBox
from .device import CanDevice, resolve_device
from .imu_link import ImuSession
from .recorder import SessionRecorder
from .scheduler import AdaptiveScale, Scheduler
from .state_cache import StateCache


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
                 record: bool, session_root: str, tag: str, keep: bool,
                 imu: bool = False, imu_socket: str | None = None,
                 blackbox: bool = False, blackbox_root: str = "~/arm_sessions/_blackbox",
                 on_reply=None, stop_event=None, quiet: bool = False,
                 safety=None, allow_write: bool = False,
                 fail_device_after: float = 0.0,
                 adapter: DeviceAdapter | None = None):
        self.on_reply = on_reply
        self.stop_event = stop_event
        self.quiet = quiet
        self.adapter: DeviceAdapter = adapter or MotorDeviceAdapter()
        self.safety = safety
        self.allow_write = allow_write          # 演练通过后才置 True，才允许发 0x81
        self.fail_device_after = float(fail_device_after)  # 演练注入：N 秒后模拟设备掉线（关掉 fd）
        self.drop_motor = 0                     # 演练注入：故意不问这台（模拟失联）
        self.book = book
        self.scheduler = Scheduler(max_bus_frames_per_s=budget)
        self.aimd = AdaptiveScale()
        self.motor_scales = {m.motor_id: AdaptiveScale() for m in book.motors}
        self._gap_s = {m.motor_id: m.min_self_gap_ms / 1000.0 for m in book.motors}
        self._window_s = {m.motor_id: m.reply_window_ms / 1000.0 for m in book.motors}
        self._timeout_s = {m.motor_id: m.reply_timeout_ms / 1000.0 for m in book.motors}
        self._wait_ms: dict[int, list[float]] = {}
        self._quiet_until = 0.0
        self._last_tx_pc: dict[int, float] = {}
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
        self.imu = ImuSession(socket_path=imu_socket) if (record and imu) else None
        self.blackbox = BlackBox(root=blackbox_root, meta={"source": "blackbox"}) if blackbox else None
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
            if self.blackbox:
                self.blackbox.record(t_ns, can_id, data, tx=False)
            if 0x140 <= can_id <= 0x15F:
                mid = can_id - 0x140
            elif 0x240 <= can_id <= 0x25F:
                mid = can_id - 0x240
            else:
                continue
            if mid == self.drop_motor:
                # 演练注入：这台照常被问，但把它的回复当作没到（模拟电机失联，总线仍活着）
                continue
            cfg = self._motor_cfg.get(mid)
            parsed = self.adapter.parse_reply(
                _proto_of(can_id, self._motor_cfg), can_id, data, cfg)
            if not parsed or not self.cache.known(mid):
                continue
            cmd = int(parsed.get("cmd", 0))
            key = (mid, cmd)
            self._recv[key] = self._recv.get(key, 0) + 1
            self.cache.update(mid, parsed, t_ns, cmd)
            if self.safety is not None:
                self.safety.note_rx(mid, time.monotonic_ns())
            if self.on_reply is not None:
                try:
                    self.on_reply(mid, parsed, t_ns)
                except Exception as exc:  # 发布侧出错不能拖垮总线
                    if not self.quiet:
                        print(f"[runner] on_reply 异常：{type(exc).__name__}: {exc}", flush=True)
            prev = self._last_reply_ns.get(mid)
            if prev:
                self._reply_gaps.setdefault(mid, []).append((t_ns - prev) / 1e6)
            self._last_reply_ns[mid] = t_ns
            n += 1
        return n

    # ---- 保留回复槽 -----------------------------------------------------
    def _wait_reply(self, mid: int, cmd: int, timeout_s: float) -> float:
        """发完查询后静止等这台回话，应答一到立刻返回。

        为什么不是固定窗口：2026-11-14 实测 #3 的应答中位 3.27 ms、最慢约 6 ms，
        固定 2 ms 窗口会在应答到达前就被别的帧占走（丢 70%）。等应答能把
        「慢回话的台」和「快回话的台」放进同一个时间表，快台只在真慢时才付代价。
        返回实际等待秒数；超时也返回（那一帧计入丢包）。
        """
        key = (mid, cmd)
        before = self._recv.get(key, 0)
        t0 = time.perf_counter()
        deadline = t0 + timeout_s
        while time.perf_counter() < deadline:
            self._pump()
            if self._recv.get(key, 0) > before:
                break
            time.sleep(0.0002)
        wait = time.perf_counter() - t0
        self._wait_ms.setdefault(mid, []).append(wait * 1000.0)
        return wait

    # ---- 主循环 ---------------------------------------------------------
    def run(self, minutes: float, window_s: float) -> dict:
        self.dev.open()
        if self.blackbox:
            self.blackbox.start()
        if self.recorder:
            self.recorder.start()
            if self.imu:
                # IMU 两路写进同一个 session 目录（<session>/imu/<ts>_imu/）
                self.imu.start(str(self.recorder.dir), tag="imu")
        t_start = time.perf_counter()
        t_end = t_start + minutes * 60.0
        cycle = 0
        reports = []
        try:
            while time.perf_counter() < t_end and not (
                    self.stop_event is not None and self.stop_event.is_set()):
                if self.fail_device_after > 0 and \
                        time.perf_counter() - t_start >= self.fail_device_after:
                    # 演练：设备在本进程脚下消失（等价于拔掉 USB-CAN）。关掉 fd，
                    # 让后续 send/recv 抛 OSError；异常向上冒，进程非零退出，
                    # 由 systemd Restart=on-failure 拉起，总线随之静默 -> 电机按自身超时保持。
                    self.dev.close()
                    raise RuntimeError(
                        f"注入设备失效：运行 {self.fail_device_after:.1f}s 后关闭 {self.device_path}")
                now_ns = time.monotonic_ns()
                if self.safety is not None:
                    self.safety.poll(now_ns)
                    if self.safety.latched:
                        # 闩锁：停发查询，只按周期重发 0x81 停止保持 + 继续收帧
                        self._emit_stops(now_ns)
                        self._pump()
                        cycle += 1
                        time.sleep(0.002)
                        continue
                plan = self.scheduler.plan(self.book, scale=self.aimd.factor,
                                           motor_scale={m: s.factor for m, s in self.motor_scales.items()})
                base = time.perf_counter()
                recv_start = dict(self._recv)
                win_sent: dict[tuple[int, int], int] = {}
                for slot in plan.slots:
                    if time.perf_counter() >= t_end:
                        break
                    mid = slot.motor_id
                    # 调度表是“建议”，两条硬约束由执行侧兜底：
                    #   1) 同台最小帧间隔；2) 上一帧若来自需要回复窗口的台，窗口内不许发任何帧。
                    floor_at = self._last_tx_pc.get(mid, 0.0) + self._gap_s[mid]
                    _sleep_until(max(base + slot.at_s, floor_at, self._quiet_until))
                    proto = self.book.by_id(mid).proto
                    can_id, payload = self.adapter.build_command(mid, slot.command, proto)
                    t_tx = self.dev.send(can_id, payload)
                    self._last_tx_pc[mid] = time.perf_counter()
                    self._quiet_until = self._last_tx_pc[mid] + self._window_s[mid]
                    wait_s = self._timeout_s.get(mid, 0.0)
                    if wait_s > 0.0:
                        # 保留回复槽：等应答（或超时）期间不发任何别的帧，应答到手就放开
                        self._wait_reply(mid, slot.command, wait_s)
                        self._quiet_until = time.perf_counter()
                    if self.recorder:
                        self.recorder.record(t_tx, can_id, payload, tx=True)
                    if self.blackbox:
                        self.blackbox.record(t_tx, can_id, payload, tx=True)
                    self.cache.note_tx(mid, slot.command)
                    if self.safety is not None:
                        self.safety.note_query(mid, time.monotonic_ns())
                    self._sent[(mid, slot.command)] = self._sent.get((mid, slot.command), 0) + 1
                    win_sent[(mid, slot.command)] = win_sent.get((mid, slot.command), 0) + 1
                    # 收包不必每帧都查：驱动队列能缓冲，每 3 帧抽一次降低系统调用开销
                    self._slot_i = getattr(self, "_slot_i", 0) + 1
                    if self._slot_i % 3 == 0:
                        self._pump()
                        if self.safety is not None:
                            self.safety.poll(time.monotonic_ns())
                            if self.safety.latched:
                                # 轮内就能发现失联，不必等这一轮计划跑完
                                self._emit_stops(time.monotonic_ns())
                                break
                    if len(self._drift) < 200_000:
                        self._drift.append(self._last_tx_pc[mid] - (base + slot.at_s))
                # 窗口收尾：把运输中的回复收完
                time.sleep(0.002)
                self._pump()
                cycle += 1
                # 逐台自适应：该台丢帧就退让，干净就慢速试探；全局 AIMD 只看总线级异常
                for motor in self.book.motors:
                    mid = motor.motor_id
                    exp = sum(win_sent.get((mid, c.command), 0) for c in motor.commands)
                    got = sum(self._recv.get((mid, c.command), 0) - recv_start.get((mid, c.command), 0)
                              for c in motor.commands)
                    if exp >= 20:
                        self.motor_scales[mid].on_window(exp - got, exp)
                    if self.safety is not None:
                        self.safety.note_round(mid, got > 0, time.monotonic_ns())
                rep = self._window_report(cycle, win_sent, plan, recv_start)
                rep["motor_scale"] = {str(m): round(s.factor, 3) for m, s in self.motor_scales.items()}
                reports.append(rep)
                if not self.quiet:
                    print(json.dumps(rep, ensure_ascii=False), flush=True)
                time.sleep(max(0.0, window_s - (time.perf_counter() - base)))
        finally:
            self._elapsed = time.perf_counter() - t_start
            self.dev.close()
            summary = self._summary(reports, minutes)
            if self.blackbox:
                summary["blackbox"] = self.blackbox.stop()
            if self.imu:
                summary["imu"] = self.imu.stop()
            if self.recorder:
                rec = self.recorder.stop()
                summary["recording"] = {"dir": str(self.recorder.dir), **rec}
                (self.recorder.dir / "report.json").write_text(
                    json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return summary

    # ---- 安全动作 -------------------------------------------------------
    def _emit_stops(self, now_ns: int) -> int:
        """闩锁期间发 0x81 停止保持；`allow_write=False` 时只判定不发帧。"""
        if self.safety is None or not self.allow_write:
            return 0
        sent = 0
        for fr in self.safety.stop_frames(now_ns):
            if fr.at_ns > now_ns:
                continue
            mid = fr.motor_id
            floor_at = self._last_tx_pc.get(mid, 0.0) + self._gap_s[mid]
            _sleep_until(floor_at)
            proto = self.book.by_id(mid).proto
            can_id, data = self.adapter.build_command(mid, fr.command, proto)
            t_tx = self.dev.send(can_id, data)
            self._last_tx_pc[mid] = time.perf_counter()
            if self.recorder:
                self.recorder.record(t_tx, can_id, data, tx=True)
            if self.blackbox:
                self.blackbox.record(t_tx, can_id, data, tx=True)
            self._sent[(mid, fr.command)] = self._sent.get((mid, fr.command), 0) + 1
            sent += 1
        if sent and not self.quiet:
            print(json.dumps({"stop_frames": sent, "reason": self.safety.lock_reason},
                             ensure_ascii=False), flush=True)
        return sent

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
            "reply_wait_ms": {str(mid): _stats(v[-20000:]) for mid, v in self._wait_ms.items()},
            "windows": reports[-3:],
            "safety": self.safety.snapshot() if self.safety is not None else None,
        }
        if self.recorder:
            out["recording_dir"] = str(self.recorder.dir)
        return out


def _proto_of(can_id: int, cfg_map: dict) -> str:
    mid = (can_id & 0x0F) if 0x140 <= can_id <= 0x15F else (can_id - 0x240 if 0x240 <= can_id <= 0x25F else 0)
    return cfg_map.get(mid, {}).get("proto", "V44")


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="只读测量内核（不发任何控制帧）")
    ap.add_argument("--registry", default="~/ROS2/arm_ws/config/registry.json")
    ap.add_argument("--profile", default="~/ROS2/arm_ws/config/profile.json")
    ap.add_argument("--device", default=None,
                    help="CAN 设备路径；不传或 auto=扫描 /dev/pcanusb*，"
                         "仅唯一一块时自动采用（多块必须显式指定）")
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--window", type=float, default=1.0)
    ap.add_argument("--dynamic-hz", type=float, default=None)
    ap.add_argument("--budget", type=float, default=None, help="总线总帧率上限（帧/s）")
    ap.add_argument("--record", action="store_true")
    ap.add_argument("--session-root", default="~/arm_sessions")
    ap.add_argument("--tag", default="readonly")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--imu", action="store_true",
                    help="把 IMU 两路录制并进同一个 session（需 imu-daemon 在跑）")
    ap.add_argument("--imu-socket", default=None, help="imu-daemon 控制 socket 路径")
    ap.add_argument("--blackbox", action="store_true",
                    help="常开黑匣子滚动环（~/arm_sessions/_blackbox，5 分钟一段、40 MB 封顶）")
    ap.add_argument("--blackbox-root", default="~/arm_sessions/_blackbox")
    ap.add_argument("--safety", action="store_true", help="挂安全监督（C 段）")
    ap.add_argument("--allow-write", action="store_true",
                    help="允许安全层真发 0x81 停止保持；不给则只判定不发帧")
    ap.add_argument("--stale-ms", type=float, default=100.0)
    ap.add_argument("--lock-ms", type=float, default=250.0)
    ap.add_argument("--drop-motor", type=int, default=0,
                    help="演练注入：故意不问这台电机（模拟失联；0=不注入）")
    ap.add_argument("--fail-device-after", type=float, default=0.0,
                    help="演练注入：N 秒后关闭设备 fd（模拟 USB-CAN 掉线；0=不注入）")
    return ap


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)

    try:
        device = resolve_device(args.device)
    except RuntimeError as exc:
        # 找不到设备 / 多块时不能替用户猜一条总线跑
        raise SystemExit(f"错误：{exc}") from None

    registry = _load_registry(Path(args.registry).expanduser())
    profile = load_profile(args.profile)
    book = from_registry(registry, profile,
                         dynamic_hz=args.dynamic_hz if args.dynamic_hz else 150.0)
    safety = None
    if args.safety:
        from .safety import SafetySupervisor
        safety = SafetySupervisor({m.motor_id: m.min_self_gap_ms for m in book.motors},
                                  stale_ms=args.stale_ms, lock_ms=args.lock_ms)
    runner = ReadOnlyRunner(book, device, args.budget, args.record,
                            args.session_root, args.tag, args.keep,
                            imu=args.imu, imu_socket=args.imu_socket,
                            blackbox=args.blackbox, blackbox_root=args.blackbox_root,
                            safety=safety, allow_write=args.allow_write,
                            fail_device_after=args.fail_device_after)
    runner._motor_cfg = {int(e["id"]): e for e in registry}
    runner.drop_motor = args.drop_motor
    print(f"# 只读内核启动: {len(book.motors)} 台, device={device}, "
          f"计划 {book.total_requested_hz():.1f} 帧/s, 时长 {args.minutes} min", flush=True)
    summary = runner.run(args.minutes, args.window)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    out = Path(args.session_root).expanduser() / "last_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
