#!/usr/bin/env python3
"""通用电机轮询顺序自动搜索：不假设任何电机 ID 特殊，按实测丢包挑最优顺序。

候选顺序由传入 ids 的所有循环移位与反向循环移位生成；每个候选调用
motor_interleave_probe2.py 跑固定时长，按「最大单台丢包 + 0.25×平均丢包」评分。
输出 JSON：rate_hz / ctrl_frames / best_order / per_motor_loss。

用法：
  python3 motor_schedule_auto.py --ids 1,2,3,4 --rate-hz 100 --ctrl-frames 0 --duration 2
"""
import argparse
import json
import os
import re
import subprocess
import sys

PROBE = os.path.expanduser("~/p61_upload/motor_interleave_probe2.py")
LINE = re.compile(r"^id(\d+): sent=(\d+) rx=(\d+) loss=([\d.]+)%")


def candidates(ids):
    n = len(ids)
    seqs = []
    for base in (list(ids), list(reversed(ids))):
        for k in range(n):
            s = tuple(base[k:] + base[:k])
            if s not in seqs:
                seqs.append(s)
    return seqs


def run_order(ids, gap, period, ctrl, duration):
    cmd = [sys.executable, PROBE, "--scenario", "custom",
           "--ids", ",".join(str(x) for x in ids),
           "--gap-ms", f"{gap:.6f}", "--round-period-ms", f"{period:.6f}",
           "--ctrl-frames", str(ctrl), "--duration", str(duration)]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=duration + 20)
    if p.returncode != 0:
        return None, p.stderr.strip()
    loss = {}
    for line in p.stdout.splitlines():
        m = LINE.match(line.strip())
        if m:
            loss[int(m.group(1))] = float(m.group(4))
    return loss, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", required=True, help="逗号分隔电机 ID，顺序任意")
    ap.add_argument("--rate-hz", type=float, default=100.0)
    ap.add_argument("--ctrl-frames", type=int, default=0)
    ap.add_argument("--duration", type=float, default=2.0)
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()
    ids = [int(x) for x in args.ids.split(",") if x.strip()]
    n = len(ids)
    period = 1000.0 / args.rate_hz
    slots = n * (3 + args.ctrl_frames)
    gap = period / slots
    results = []
    for order in candidates(ids):
        loss, err = run_order(order, gap, period, args.ctrl_frames, args.duration)
        if loss is None:
            print(f"order={order} ERROR {err}", file=sys.stderr)
            continue
        vals = [loss.get(x, 100.0) for x in ids]
        score = max(vals) + 0.25 * (sum(vals) / len(vals))
        results.append({"order": list(order), "loss": loss, "score": score})
        print(f"order={order} loss={loss} score={score:.3f}")
    if not results:
        sys.exit(1)
    best = min(results, key=lambda r: r["score"])
    out = {
        "schema": "motor-schedule-v1",
        "rate_hz": args.rate_hz,
        "ctrl_frames_per_motor": args.ctrl_frames,
        "gap_ms": gap,
        "period_ms": period,
        "best_order": best["order"],
        "best_loss": best["loss"],
        "score": best["score"],
        "candidates": results,
    }
    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
