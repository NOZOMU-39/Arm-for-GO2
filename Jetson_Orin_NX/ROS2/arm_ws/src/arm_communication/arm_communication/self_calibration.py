# -*- coding: utf-8 -*-
"""自标定：给每台电机测出它自己真实的应答能力，不写死任何常数。

设计纪律（2026-11-14 用户定，续）：
  - 只发 0x9A/0x9C/0x92 查询帧；代码路径里没有写命令字，标定永远不改变电机状态；
  - 不信任协议默认值，也不信任手册：一切以本机实测为准；
  - 每台独立标定，其它台静默；结果写 profile.json，下次启动直接复用。

方法（逐台，二分式逼近）：
  1) 从 GAP_START_MS 起，按固定间隔连发 N 帧，统计「本间隔内能否收到应答」；
  2) 丢包 ≤ LOSS_TOL → 继续往下压（×0.75）；否则退让（×1.5）；
  3) 收敛到「能稳住的最小自身帧间隔」，再在该间隔旁边量每条命令的往返时延；
  4) reply_window_ms = 往返 p95（排计划时的成本），reply_timeout_ms = p99（执行侧硬上限）。

为什么用「本间隔内是否回话」而不是「发完等应答」：协议是一问一答，调度器真正
受限于「两个发送时刻之间能不能把答案收回来」；用等待式统计会把慢台的代价藏起来。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

from arm_protocol.capability import (COMMAND_MOTION, COMMAND_POSITION, COMMAND_STATUS,
                                     CapabilityBook, from_registry, load_profile,
                                     save_profile)
from arm_protocol.motor import build_command, reply_ids

# 只读白名单：任何时刻都不得出现写命令字
QUERY_COMMANDS = (COMMAND_STATUS, COMMAND_MOTION, COMMAND_POSITION)

GAP_START_MS = 8.0        # 起点：足够保守，任何型号都答得过来
GAP_FLOOR_MS = 1.2        # 低于这个间隔没有意义（协议与帧时间）
GAP_CEIL_MS = 20.0        # 高于这个间隔说明这台基本没救，不再往下试
LOSS_TOL = 0.02           # 允许 2% 丢包（窗口边界与偶发仲裁抖动）
FRAMES_PER_TRIAL = 40     # 每个档位发多少帧（40 帧约 0.05–0.8 s）
MAX_ROUNDS = 8
RTT_TIMEOUT_S = 0.012     # 量往返时最多等 12 ms
CONVERGE_RATIO = 0.85     # good/bad 比值超过它就算收敛


def _sleep_until(t_target: float) -> None:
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


def _reply_ids(motor_id: int) -> tuple[int, ...]:
    return reply_ids(motor_id)


class SelfCalibrator:
    """逐台标定自身帧间隔、往返时延与回复窗口。"""

    def __init__(self, book: CapabilityBook, device_factory, log=print,
                 frames: int = FRAMES_PER_TRIAL):
        self.book = book
        self._factory = device_factory
        self.log = log
        self.frames = frames
        self.results: dict[int, dict] = {}

    # ---- 单档测量 -------------------------------------------------------
    def _trial_gap(self, dev, motor_id: int, gap_ms: float) -> tuple[int, int, float]:
        """按固定间隔连发 query，统计「下一个发送时刻之前收到应答」的比例。"""
        proto = self.book.by_id(motor_id).proto
        can_id, payload = build_command(motor_id, COMMAND_POSITION, proto)
        accept = reply_ids(motor_id)
        period = gap_ms / 1000.0
        sent = got = 0
        rtts: list[float] = []
        # 首帧也要等一个间隔：上一档/上一台刚发过帧，立刻再发会被电机当成「太密」
        t_next = time.perf_counter() + period
        for _ in range(self.frames):
            dev.drain()  # 丢掉上一拍残留
            _sleep_until(t_next)
            dev.send(can_id, payload)
            t_send = time.perf_counter()
            t_send_ns = time.perf_counter_ns()   # Linux 上与 monotonic_ns 同源
            replied = False
            while time.perf_counter() < t_send + period:
                for rid, _data, t_ns in dev.drain():
                    # 只认「本次发送之后到达」的应答：间隔压到边界时，上一拍的
                    # 应答会恰好在这次发送后落地，不过滤就会把丢包误判成成功。
                    if rid in accept and t_ns >= t_send_ns:
                        replied = True
                        rtts.append((time.perf_counter() - t_send) * 1000.0)
                        break
                if replied:
                    break
                time.sleep(0.0001)
            sent += 1
            got += 1 if replied else 0
            # 以「实际发送时刻」为锚重新排下一拍：否则一旦落后，等待窗口会被
            # t_next 推成负数，把真实能力误判成丢包（离线测试里踩过）。
            t_next = t_send + period
        return sent, got, (statistics.median(rtts) if rtts else -1.0)

    def _measure_rtt(self, dev, motor_id: int, gap_ms: float) -> dict[int, float]:
        """在安全间隔下逐命令量往返时延（发完静止等，最多 RTT_TIMEOUT_S）。"""
        proto = self.book.by_id(motor_id).proto
        accept = _reply_ids(motor_id)
        out: dict[int, float] = {}
        for cmd in QUERY_COMMANDS:
            assert cmd in QUERY_COMMANDS
            samples: list[float] = []
            for _ in range(12):
                dev.drain()
                can_id, payload = build_command(motor_id, cmd, proto)
                dev.send(can_id, payload)
                t_send = time.perf_counter()
                while time.perf_counter() - t_send < RTT_TIMEOUT_S:
                    hit = False
                    for rid, _d, _t in dev.drain():
                        if rid in accept:
                            samples.append((time.perf_counter() - t_send) * 1000.0)
                            hit = True
                            break
                    if hit:
                        break
                    time.sleep(0.0001)
                # 命令之间留足自身间隔，避免把「来不及」当成「回得慢」
                _sleep_until(time.perf_counter() + gap_ms / 1000.0)
            if samples:
                out[cmd] = round(statistics.median(samples), 3)
        return out

    # ---- 单台标定 -------------------------------------------------------
    def _calibrate_one(self, dev, motor_id: int) -> dict:
        good_gap: float | None = None   # 已证明能稳住的最小间隔
        bad_gap: float | None = None    # 已证明稳不住的最大间隔
        gap = GAP_START_MS
        trials: list[dict] = []
        for _ in range(MAX_ROUNDS):
            sent, got, med = self._trial_gap(dev, motor_id, gap)
            loss = 1.0 - got / max(1, sent)
            trials.append({"gap_ms": round(gap, 2), "sent": sent, "got": got,
                           "loss_pct": round(loss * 100, 2),
                           "rtt_med_ms": None if med < 0 else round(med, 3)})
            self.log(f"  #{motor_id} gap={gap:.2f} ms → 收 {got}/{sent}，"
                     f"丢 {loss * 100:.1f}%")
            if loss <= LOSS_TOL:
                good_gap = gap
            else:
                bad_gap = gap
            # 收敛判据：already 夹在一个「能稳」和一个「稳不住」之间且差距 <15%
            if good_gap is not None and bad_gap is not None \
                    and bad_gap > good_gap and bad_gap / good_gap - 1.0 < 0.15:
                break
            if good_gap is None:
                gap = min(GAP_CEIL_MS, gap * 1.5)      # 还没找到能稳的点，往上退
            elif bad_gap is None:
                gap = max(GAP_FLOOR_MS, gap * 0.75)    # 一路都稳，往下压
            else:
                gap = (good_gap + bad_gap) / 2.0       # 夹在中间，二分
            if gap <= GAP_FLOOR_MS and bad_gap is not None:
                break
        if good_gap is None:
            # 连 20 ms 都答不利索：按上限记，并在结果里标 unverified
            result_gap = GAP_CEIL_MS
            verified = False
        else:
            result_gap = good_gap
            verified = True
        # 在结果间隔的 1.2 倍上量往返，避免测量本身踩线
        rtt = self._measure_rtt(dev, motor_id, max(result_gap * 1.2, 2.0))
        rtt_vals = [v for v in rtt.values() if v > 0]
        window = round(statistics.quantiles(rtt_vals, n=20)[-1], 2) if len(rtt_vals) >= 2 else 0.0
        timeout = round(min(10.0, max(window * 1.5, 2.0)), 2) if rtt_vals else 0.0
        return {
            "motor_id": motor_id,
            "min_self_gap_ms": round(result_gap, 2),
            "verified": verified,
            "round_trip_ms": rtt,
            "reply_window_ms": window,
            "reply_timeout_ms": timeout,
            "trials": trials,
        }

    # ---- 入口 -----------------------------------------------------------
    def calibrate(self, motor_ids: list[int] | None = None) -> CapabilityBook:
        dev = self._factory()
        dev.open()
        try:
            targets = [m for m in self.book.motors
                       if motor_ids is None or m.motor_id in motor_ids]
            for motor in targets:
                self.log(f"标定 #{motor.motor_id}（{motor.model or motor.name}）")
                res = self._calibrate_one(dev, motor.motor_id)
                motor.min_self_gap_ms = res["min_self_gap_ms"]
                motor.round_trip_ms = dict(res["round_trip_ms"])
                motor.reply_window_ms = res["reply_window_ms"]
                motor.reply_timeout_ms = res["reply_timeout_ms"]
                self.results[motor.motor_id] = res
                self.log(f"  → 自身帧间隔 {res['min_self_gap_ms']} ms"
                         f"（{'已验证' if res['verified'] else '未验证，按上限记'}），"
                         f"窗口 {res['reply_window_ms']} ms，超时 {res['reply_timeout_ms']} ms")
                # 台与台之间留 0.3 s，让驱动器状态表恢复
                time.sleep(0.3)
        finally:
            dev.close()
        return self.book


def _load_registry(path: Path) -> list[dict]:
    if not path.exists():
        raise SystemExit(f"注册表不存在: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="逐台自标定（只发查询帧，不改变电机状态）")
    ap.add_argument("--registry", default="~/ROS2/arm_ws/config/registry.json")
    ap.add_argument("--profile", default="~/ROS2/arm_ws/config/profile.json")
    ap.add_argument("--device", default=None,
                    help="CAN 设备路径；不传或 auto=扫描 /dev/pcanusb*，"
                         "仅唯一一块时自动采用（多块必须显式指定）")
    ap.add_argument("--motors", default="", help="只标定这几台，逗号分隔；空=全部")
    ap.add_argument("--frames", type=int, default=FRAMES_PER_TRIAL)
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写 profile.json")
    return ap


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)

    from .device import CanDevice, resolve_device  # 延迟导入，Windows 上也能 import 本模块

    try:
        device = resolve_device(args.device)
    except RuntimeError as exc:
        # 找不到设备 / 多块时不能替用户猜一条总线跑
        raise SystemExit(f"错误：{exc}") from None

    registry = _load_registry(Path(args.registry).expanduser())
    profile = load_profile(args.profile)
    book = from_registry(registry, profile)
    ids = [int(x) for x in args.motors.split(",") if x.strip()] or None
    cal = SelfCalibrator(book, lambda: CanDevice(device), frames=args.frames)
    cal.calibrate(ids)
    out = {
        "measured_at": datetime.now().isoformat(timespec="seconds"),
        "device": device,
        "motors": {str(k): v for k, v in cal.results.items()},
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if not args.dry_run:
        save_profile(args.profile, book, measured_at=out["measured_at"])
        print(f"已写 {Path(args.profile).expanduser()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
