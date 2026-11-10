#!/usr/bin/env python3
"""同台电机命令间隔下限探针（chardev，只读，2026-11-10）。

问题：controller 当前串行发 4 台×3 条，2 ms 是全局间隔；
      但协议约束是「同一台电机」的命令间隔。需要实测 2/3 号机同台间隔下限。
做法：一次只对一台电机发 9A/9C/92，三条命令之间用 spin-wait 精确控制 gap，
      统计 0 / 0.5 / 1.0 / 1.5 / 2.0 ms 下每条命令的回复数（每档 N 次）。
前提：停止 controller/can_bridge（chardev 独占）；只发读帧，不写参数。
"""
import argparse
import collections
import sys
import time

sys.path.insert(0, "/home/nvidia/ROS2/arm_ws/install/can_bridge/lib/python3.10/site-packages")
from can_bridge.pcan_chardev import PcanChardev  # noqa: E402

CMDS = (0x9A, 0x9C, 0x92)
GAPS_MS = (0.0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0)


def spin_until(t):
    while time.perf_counter() < t:
        pass


def drain(c, deadline):
    out = []
    while time.perf_counter() < deadline:
        got = c.recv(timeout=0.001)
        if got:
            out.append(got)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=80, help="每档每台样本数")
    ap.add_argument("--ids", default="2,3")
    ap.add_argument("--dev", default="/dev/pcanusb32")
    args = ap.parse_args()
    ids = [int(x) for x in args.ids.split(",")]

    c = PcanChardev(args.dev)
    c.open()
    print("dev", args.dev, "ids", ids, "N", args.n, flush=True)
    try:
        for mid in ids:
            for gap_ms in GAPS_MS:
                gap = gap_ms / 1000.0
                sent = collections.Counter()
                rx = collections.Counter()
                for _ in range(args.n):
                    t = time.perf_counter()
                    for cmd in CMDS:
                        c.send(0x140 + mid, bytes([cmd, 0, 0, 0, 0, 0, 0, 0]))
                        sent[cmd] += 1
                        t += gap
                        spin_until(t)
                    for cid, data in drain(c, time.perf_counter() + 0.008):
                        if data and data[0] in CMDS and (cid & 0x1FFFFFFF) in (0x140 + mid, 0x240 + mid):
                            rx[data[0]] += 1
                total_sent = sum(sent.values())
                total_rx = sum(rx.values())
                loss = 100.0 * (total_sent - total_rx) / total_sent if total_sent else 0.0
                print(f"id={mid} gap={gap_ms:.1f}ms sent={total_sent} rx={total_rx} loss={loss:.2f}% "
                      f"detail={dict(sorted(rx.items()))}", flush=True)
    finally:
        c.close()


if __name__ == "__main__":
    main()
