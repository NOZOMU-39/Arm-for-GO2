#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hand_motor_log.py 的离线摘要：不推测原因，只把日志里的事实列出来。

用法：
  python3 hand_motor_report.py ~/logs/armgo2/hand_motor.jsonl
重点看：
- js_raw：方向键/加速键到底是 Linux button 还是 axis；
- pad_event：gamepad_node 实际识别成什么动作；
- joint_cmd / cmd_result：双击回默认、失能是否真的发出并被 controller 放行；
- motor：点动时速度/位置是否连续，stop 后是否还有位移。
"""
from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path


def load(path: Path):
    rows = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--min-gap-ms", type=float, default=3.0)
    args = ap.parse_args()
    rows = load(Path(args.path).expanduser())
    print("rows", len(rows), "span_s", round(rows[-1]["t_mono"] - rows[0]["t_mono"], 2) if rows else 0)
    print("types", dict(Counter(r.get("type") for r in rows)))

    js = [r for r in rows if r.get("type") == "js_raw"]
    if js:
        print("\n[js_raw] Linux 原始事件（direction/加速键看这里）")
        cnt = Counter((r.get("linux_kind"), r.get("linux_num")) for r in js)
        for (k, n), c in sorted(cnt.items(), key=lambda x: (str(x[0][0]), x[0][1])):
            vals = [r.get("value") for r in js if r.get("linux_kind") == k and r.get("linux_num") == n]
            print(f"  {k} #{n}: n={c} min={min(vals)} max={max(vals)}")

    pe = [r for r in rows if r.get("type") == "pad_event"]
    if pe:
        print("\n[pad_event] gamepad_node 解码动作")
        c = Counter(str(r.get("text")) for r in pe)
        for k, v in c.most_common(30):
            print(f"  {v:4d}  {k}")

    cmds = [r for r in rows if r.get("type") == "joint_cmd"]
    if cmds:
        print("\n[joint_cmd]")
        c = Counter((r.get("kind"), r.get("motor_id")) for r in cmds)
        for (kind, mid), v in sorted(c.items()):
            print(f"  kind={kind} #{mid}: {v}")
        for mid in sorted({r.get("motor_id") for r in cmds}):
            last = None; gaps = []
            for r in cmds:
                if r.get("motor_id") != mid or r.get("kind") != 6:
                    continue
                t = r["t_mono"]
                if last is not None: gaps.append((t - last) * 1000)
                last = t
            if gaps:
                print(f"  jog #{mid} interval_ms median={statistics.median(gaps):.1f} min={min(gaps):.1f} max={max(gaps):.1f}")

    res = [r for r in rows if r.get("type") == "cmd_result"]
    if res:
        print("\n[cmd_result]")
        ok = sum(1 for r in res if r.get("ok"))
        print("  ok", ok, "reject", len(res) - ok)
        for r in [x for x in res if not x.get("ok")][-20:]:
            print("  reject", r.get("motor_id"), "kind", r.get("kind"), r.get("reason"))

    motors = [r for r in rows if r.get("type") == "motor"]
    if motors:
        print("\n[motor] 电机反馈（看一顿一顿）")
        by = defaultdict(list)
        for r in motors:
            by[r.get("motor_id")].append(r)
        for mid in sorted(by):
            rs = by[mid]
            vels = [r.get("vel_dps") for r in rs if isinstance(r.get("vel_dps"), (int, float))]
            degs = [r.get("deg") for r in rs if isinstance(r.get("deg"), (int, float))]
            ds = [degs[i + 1] - degs[i] for i in range(len(degs) - 1)]
            print(f"  #{mid}: n={len(rs)} deg=[{min(degs):.2f},{max(degs):.2f}] "
                  f"vel mean={statistics.mean(vels):.2f} std={statistics.pstdev(vels):.2f} "
                  f"d step median={statistics.median(ds):.4f} max={max(ds):.4f} min={min(ds):.4f}")
        # stop 后 300 ms 还有没有位移
        print("  stop-hold 后 300ms 位移（有跳变说明 stop 未及时/未生效）")
        for mid in sorted(by):
            rs = by[mid]
            for i, r in enumerate(rs):
                if r.get("type") != "motor":
                    continue
            for c in cmds:
                if c.get("kind") != 3:
                    continue
                t = c["t_mono"]
                after = [x for x in rs if t <= x["t_mono"] <= t + 0.6]
                if len(after) >= 2:
                    d = after[-1]["deg"] - after[0]["deg"]
                    if abs(d) > 0.02:
                        print(f"    #{mid} stop@{c.get('seq')} 0.6s 内位移 {d:+.3f}°（{len(after)} 点）")
                        break

    print("\n[命令时间线（最后 80 条手柄/命令事件）]")
    for r in [x for x in rows if x.get("type") in ("pad_event", "pad_raw", "js_raw", "joint_cmd", "cmd_result")][-80:]:
        print(" ", round(r["t_mono"], 3), r.get("type"), {k: v for k, v in r.items() if k not in ("type", "t_wall", "t_mono")})


if __name__ == "__main__":
    main()
