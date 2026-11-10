#!/usr/bin/env python3
"""交错探针 v2：独立接收线程持续收，避免「每条命令只收一次」漏掉迟到回复。

用法：--scenario id3|all4，--gap-ms 全局间隔，--duration 秒。
只读 9A/9C/92；运行前停 controller/can_bridge（chardev 独占）。
"""
import argparse
import collections
import sys
import threading
import time

sys.path.insert(0, "/home/nvidia/ROS2/arm_ws/install/can_bridge/lib/python3.10/site-packages")
from can_bridge.pcan_chardev import PcanChardev  # noqa: E402

CMDS = (0x9A, 0x9C, 0x92)


def spin_until(t):
    # 关键修复：原实现纯 Python 忙等会一直持有 GIL，接收线程被饿死，
    # PCAN 缓冲区溢出后表现为「随机 70~99% 丢包」。这里分段 sleep 释放 GIL，
    # 最后 200us 再自旋保证精度。
    while True:
        remain = t - time.perf_counter()
        if remain <= 0:
            return
        if remain > 0.0002:
            time.sleep(min(remain - 0.0001, 0.0005))
        else:
            time.sleep(0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", choices=["id1", "id2", "id3", "id4", "all4", "custom"], required=True)
    ap.add_argument("--ids", default="", help="自定义电机顺序，如 3,2；优先级=先后")
    ap.add_argument("--gap-ms", type=float, default=0.5)
    ap.add_argument("--duration", type=float, default=5.0)
    ap.add_argument("--round-period-ms", type=float, default=0.0,
                    help="每轮结束后的最小周期(ms); 0=连续不等, 20=50Hz/台")
    ap.add_argument("--ctrl-frames", type=int, default=0,
                    help="每台每轮插入的占位控制帧数(只用 0x300+id 哑帧，不碰电机)")
    ap.add_argument("--dev", default="/dev/pcanusb32")
    args = ap.parse_args()
    sys.setswitchinterval(0.0005)
    ids = [int(x) for x in args.ids.split(",") if x.strip()] if args.ids else ([1, 2, 3, 4] if args.scenario == "all4" else [int(args.scenario[2:])])
    gap = args.gap_ms / 1000.0
    c = PcanChardev(args.dev)
    c.open()
    rx = collections.Counter()
    sent = collections.Counter()
    send_times = {}
    lat = collections.defaultdict(list)
    stop = threading.Event()

    def recv_loop():
        while not stop.is_set():
            got = c.recv(timeout=0.0005)
            if got:
                cid, data = got
                if data and data[0] in CMDS:
                    now = time.perf_counter()
                    mid = cid - 0x140 if 0x141 <= cid <= 0x144 else (cid - 0x240 if 0x241 <= cid <= 0x244 else None)
                    key = (mid, data[0])
                    t0 = send_times.get(key)
                    if t0 is not None:
                        lat[mid].append((now - t0) * 1000.0)
                    rx[(cid & 0x1FFFFFFF, data[0])] += 1

    th = threading.Thread(target=recv_loop, daemon=True)
    th.start()
    rounds = 0
    t_start = time.perf_counter()
    t_end = t_start + args.duration
    t = t_start
    try:
        while time.perf_counter() < t_end:
            round_start = time.perf_counter()
            for _ in range(args.ctrl_frames):
                for mid in ids:
                    c.send(0x300 + mid, b"\x00" * 8)
                    t += gap
                    spin_until(t)
            for cmd in CMDS:
                for mid in ids:
                    send_times[(mid, cmd)] = time.perf_counter()
                    c.send(0x140 + mid, bytes([cmd, 0, 0, 0, 0, 0, 0, 0]))
                    sent[mid] += 1
                    now = time.perf_counter()
                    if t < now:
                        t = now
                    t += gap
                    spin_until(t)
            rounds += 1
            if args.round_period_ms > 0:
                now = time.perf_counter()
                if t < now:
                    t = now
                t = max(t, round_start + args.round_period_ms / 1000.0)
                spin_until(t)
    finally:
        stop.set()
        th.join(timeout=1.0)
        c.close()
    dur = time.perf_counter() - t_start
    print(f"scenario={args.scenario} ids={ids} gap={args.gap_ms}ms ctrl={args.ctrl_frames}/motor duration={dur:.2f}s rounds={rounds} ({rounds/dur:.1f}/s)")
    def motor_of(cid):
        if 0x141 <= cid <= 0x144:
            return cid - 0x140
        if 0x241 <= cid <= 0x244:
            return cid - 0x240
        return None

    for mid in ids:
        n = sum(v for (cid, _), v in rx.items() if motor_of(cid) == mid)
        exp = sent[mid]
        print(f"id{mid}: sent={exp} rx={n} loss={100.0*(exp-n)/exp if exp else 0:.2f}%")
        if lat[mid]:
            a = sorted(lat[mid])
            print(f"  latency ms: mean={sum(a)/len(a):.3f} p95={a[int(len(a)*0.95)-1]:.3f} max={a[-1]:.3f} n={len(a)}")
    for cid in sorted({cid for cid, _ in rx}):
        print("rx", hex(cid), {cmd: rx[(cid, cmd)] for cmd in CMDS if (cid, cmd) in rx})


if __name__ == "__main__":
    main()
