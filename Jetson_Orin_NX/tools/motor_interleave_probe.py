#!/usr/bin/env python3
"""纯 chardev 交错收发上限探针（不经过 ROS，只读）。

目的：区分「ROS 每帧处理慢」还是「chardev/总线慢」。
顺序：命令优先 M1-9A,M2-9A,M3-9A,M4-9A,M1-9C,...，同台间隔 = 4×全局间隔。
只发 9A/9C/92，不写参数；运行前必须停 controller/can_bridge（chardev 独占）。
"""
import argparse
import collections
import sys
import time

sys.path.insert(0, "/home/nvidia/ROS2/arm_ws/install/can_bridge/lib/python3.10/site-packages")
from can_bridge.pcan_chardev import PcanChardev  # noqa: E402

IDS = [1, 2, 3, 4]
CMDS = (0x9A, 0x9C, 0x92)


def spin_until(t):
    while time.perf_counter() < t:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float, default=10.0)
    ap.add_argument("--gap-ms", type=float, default=0.5)
    ap.add_argument("--dev", default="/dev/pcanusb32")
    args = ap.parse_args()
    gap = args.gap_ms / 1000.0
    c = PcanChardev(args.dev)
    c.open()
    sent = collections.Counter()
    rx = collections.Counter()
    rounds = 0
    t_start = time.perf_counter()
    t_end = t_start + args.duration
    t = t_start
    try:
        while time.perf_counter() < t_end:
            for cmd in CMDS:
                for mid in IDS:
                    c.send(0x140 + mid, bytes([cmd, 0, 0, 0, 0, 0, 0, 0]))
                    sent[mid] += 1
                    t += gap
                    spin_until(t)
                    got = c.recv(timeout=0)
                    if got:
                        cid, data = got
                        if data and data[0] in CMDS:
                            rx[(cid & 0x1FFFFFFF, data[0])] += 1
            rounds += 1
    finally:
        c.close()
    dur = time.perf_counter() - t_start
    total_sent = sum(sent.values())
    total_rx = sum(rx.values())
    print(f"duration={dur:.2f}s gap={args.gap_ms}ms rounds={rounds} rounds/s={rounds/dur:.2f}")
    print(f"sent={total_sent} ({total_sent/dur:.1f}/s) rx={total_rx} ({total_rx/dur:.1f}/s) "
          f"loss={100.0*(total_sent-total_rx)/total_sent:.2f}%")
    per = collections.defaultdict(collections.Counter)
    for (cid, cmd), n in rx.items():
        per[cid][cmd] = n
    for cid in sorted(per):
        print("rx", hex(cid), dict(sorted(per[cid].items())))


if __name__ == "__main__":
    main()
