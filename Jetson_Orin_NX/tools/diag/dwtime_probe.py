#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""标定「驱动 dwTime」与「CLOCK_MONOTONIC」的偏置、抖动与漂移（只读）。

背景：recorder 落盘的时间戳是**收到帧那一刻**的 `time.monotonic_ns()`，含用户态排队
与 Python 调度抖动；驱动另给了到达时刻 `dwTime`(ms)+`wUsec`(µs)。要把电机帧和 IMU
（CLOCK_MONOTONIC）严格对齐、或事后重算真实到达时刻，先要量出两套时间基的关系。

做法（停 arm-motion 后跑）：轮流向每台发 0x92，只认「本次查询对应的回复帧」
（ID = 0x140+id 回显 或 0x240+id 数据），记录
  t_recv = recv 返回后的 monotonic（即我们落盘时能拿到的最早时刻）
  t_dev  = dwTime*1e6 + wUsec*1e3
  stamp_delay = t_recv - t_dev   （从驱动打戳到用户态拿到，含 ioctl 与调度）
输出 stamp_delay 的中位/σ/p05/p95/最小值、wUsec 取值分布、以及最小二乘斜率。

用法（务必先停旧栈，跑完记得起回）：
  sudo systemctl stop arm-motion
  PYTHONPATH=src/can_bridge python3 dwtime_probe.py --seconds 60 --ids 1,2,3,4
  sudo systemctl start arm-motion

怎么看：
- `stamp_delay_median_ns` ≈ 我们落盘时间戳相对驱动时间戳的固定滞后；
- `stamp_delay_sd_ns` 是逐帧抖动，决定「用用户态时间戳」最多差多少；
- `wusec_distinct` 若恒为 0，说明驱动只给毫秒分辨率，µs 位不可信；
- `drift_ppm` 是两套时钟的相对速度差；60 s 窗口的噪声约 ±7 ppm，**要判断漂移请跑更久**；
- 偏置随驱动加载/设备重插而变，**不要跨开机沿用**；`--write-config` 会落盘带上 `uptime_s`。
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from can_bridge.pcan_chardev import PcanChardev

QUERY = 0x140
CMD = 0x92


def pct(vals, q):
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="/dev/pcanusb32")
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--ids", default="1,2,3,4")
    ap.add_argument("--period-ms", type=float, default=10.0)
    ap.add_argument("--out", default="")
    ap.add_argument("--write-config", default="",
                    help="把偏置写到这个 json（例如 ~/ROS2/arm_ws/config/dwtime.json）")
    args = ap.parse_args()

    ids = [int(x) for x in args.ids.split(",") if x.strip()]
    dev = PcanChardev(args.device)
    dev.open()
    delays, pairs, wusecs = [], [], set()
    sent = matched = 0
    t_end = time.perf_counter() + args.seconds
    i = 0
    try:
        while time.perf_counter() < t_end:
            mid = ids[i % len(ids)]
            i += 1
            dev.send(QUERY + mid, bytes([CMD, 0, 0, 0, 0, 0, 0, 0]))
            sent += 1
            deadline = time.perf_counter() + 0.01
            while time.perf_counter() < deadline:
                got = dev.recv_ts(timeout=0.004)
                if got is None:
                    continue
                cid, data, t_dev, _dw_ms, wusec = got
                if not (cid in (0x140 + mid, 0x240 + mid) and data and data[0] == CMD):
                    continue
                t_recv = time.monotonic_ns()
                delays.append(t_recv - t_dev)
                pairs.append((t_recv, t_dev))
                wusecs.add(wusec)
                matched += 1
                break
            time.sleep(max(0.0, args.period_ms / 1000.0 - 0.006))
    finally:
        dev.close()

    if not delays:
        print("没匹配到任何回复：确认电机上电、arm-motion 已停、ID 正确")
        return 1

    n = len(delays)
    xs = [p[0] / 1e6 for p in pairs]
    ys = [p[1] / 1e6 for p in pairs]
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    a = sxy / sxx if sxx else 1.0
    b = my - a * mx

    mean = sum(delays) / n
    sd = (sum((o - mean) ** 2 for o in delays) / n) ** 0.5
    with open("/proc/uptime", encoding="utf-8") as f:
        uptime_s = float(f.read().split()[0])
    out = {
        "frames_matched": matched,
        "sent": sent,
        "duration_s": round(args.seconds, 2),
        "uptime_s": round(uptime_s, 1),
        "stamp_delay_median_ns": pct(delays, 0.5),
        "stamp_delay_mean_ns": int(mean),
        "stamp_delay_sd_ns": int(sd),
        "stamp_delay_p05_ns": pct(delays, 0.05),
        "stamp_delay_p95_ns": pct(delays, 0.95),
        "stamp_delay_min_ns": min(delays),
        "stamp_delay_max_ns": max(delays),
        "wusec_distinct": len(wusecs),
        "wusec_samples": sorted(wusecs)[:8],
        "drift_ppm": round((a - 1.0) * 1e6, 3),
        "model": "t_dev_ms = a*t_recv_ms + b",
        "a": a,
        "b_ms": b,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).expanduser().write_text(
            json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.write_config:
        cfg = {
            "offset_ns": out["stamp_delay_median_ns"],
            "jitter_sd_ns": out["stamp_delay_sd_ns"],
            "drift_ppm": out["drift_ppm"],
            "uptime_s": out["uptime_s"],
            "measured_at_unix": int(time.time()),
            "note": "偏置随驱动加载/设备重插而变；重启后必须重测",
        }
        p = Path(args.write_config).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"# 已写 {p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
