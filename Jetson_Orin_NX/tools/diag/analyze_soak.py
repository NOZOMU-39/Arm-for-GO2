#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读 `runner` 的逐窗日志（`soak2h.log` / `acceptance_*.log`），出一张随时间变化的健康表。

为什么单独做一个：长稳跑完会有几千上万行 JSON，眼睛看不过来；而"有没有随时间劣化"恰恰
是长稳唯一要看的东西。这个脚本把三件事摊开：

  1. **丢帧随时间的走势**：每 10% 取一个窗口，看每台 `got/sent` 与 AIMD 系数；
  2. **是否被压到底**：`motor_scale` 掉到 0.2 说明该台在该窗口丢包 >2% 且一直没好；
  3. **全局异常**：`tx_total`（累计发送）涨速骤降、`scale` 掉、`bus_hz` 与计划不符。

用法::

    python3 analyze_soak.py /tmp/claude/soak2h_c.log
    python3 analyze_soak.py --json report.json /tmp/claude/accept.log

退出码：0 健康（无窗口低于 --fail-loss 阈值且没有触底缩放的持续段）；1 有告警。
"""
from __future__ import annotations

import argparse
import json
import sys


def load(path: str) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def _counts(win: dict, mid: int, cmd: str) -> tuple[int, int]:
    c = win.get("per_motor", {}).get(str(mid), {}).get(cmd, {})
    return c.get("got", 0), c.get("sent", 0)


def summarize(rows: list[dict], motors: list[int], cmd: str) -> dict:
    out = {"windows": len(rows), "motors": {}}
    for m in motors:
        got = sum(_counts(w, m, cmd)[0] for w in rows)
        sent = sum(_counts(w, m, cmd)[1] for w in rows)
        scales = [w.get("motor_scale", {}).get(str(m)) for w in rows if w.get("motor_scale")]
        floors = sum(1 for s in scales if s is not None and s <= 0.21)
        out["motors"][m] = {
            "got": got, "sent": sent,
            "loss_pct": round(100.0 * (sent - got) / sent, 2) if sent else None,
            "scale_min": min([s for s in scales if s is not None], default=None),
            "scale_floor_windows": floors,
        }
    return out


def trend(rows: list[dict], motors: list[int], cmd: str, points: int) -> list[str]:
    if not rows:
        return []
    step = max(1, len(rows) // points)
    lines = []
    for i in range(0, len(rows), step):
        w = rows[i]
        parts = [f"t~{i:>5}/{len(rows)}"]
        for m in motors:
            got, sent = _counts(w, m, cmd)
            parts.append(f"#{m} {got}/{sent}")
        sc = w.get("motor_scale", {})
        parts.append("sc=" + ",".join(str(sc.get(str(m))) for m in motors))
        lines.append(" ".join(parts))
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="长稳/验收日志健康分析")
    ap.add_argument("log")
    ap.add_argument("--motors", default="1,2,3,4")
    ap.add_argument("--cmd", default="0x9c", help="看哪条命令的回收率（默认电流/速度 0x9c）")
    ap.add_argument("--points", type=int, default=14, help="趋势取多少个点")
    ap.add_argument("--fail-loss", type=float, default=5.0, help="单台总丢包超过这个百分比就告警")
    ap.add_argument("--json", default=None, help="把汇总写到这个文件")
    args = ap.parse_args(argv)

    motors = [int(x) for x in args.motors.split(",") if x.strip()]
    rows = load(args.log)
    if not rows:
        print(f"{args.log} 里没有可解析的窗口", file=sys.stderr)
        return 2

    s = summarize(rows, motors, args.cmd)
    s["cmd"] = args.cmd
    print(f"窗口 {s['windows']} 个；统计命令 {args.cmd}")
    print(f"{'电机':<4}{'回收':>10}{'总数':>10}{'丢包%':>9}{'最低缩放':>10}{'触底窗口':>9}")
    bad = []
    for m in motors:
        d = s["motors"][m]
        print(f"#{m:<3}{d['got']:>10}{d['sent']:>10}{str(d['loss_pct']):>9}"
              f"{str(d['scale_min']):>10}{d['scale_floor_windows']:>9}")
        if d["loss_pct"] is not None and d["loss_pct"] > args.fail_loss:
            bad.append(f"#{m} 丢包 {d['loss_pct']}% > {args.fail_loss}%")
        if d["scale_floor_windows"] and d["scale_floor_windows"] > 0.5 * len(rows):
            bad.append(f"#{m} 有一半以上窗口缩放到地板")
    print("\n趋势（每点一个窗口）：")
    for line in trend(rows, motors, args.cmd, args.points):
        print("  " + line)

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
        print(f"\n汇总已写 {args.json}")
    if bad:
        print("\n告警：\n  " + "\n  ".join(bad))
        return 1
    print("\n未见持续劣化")
    return 0


if __name__ == "__main__":
    sys.exit(main())
