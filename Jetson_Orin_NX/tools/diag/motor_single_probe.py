#!/usr/bin/env python3
"""单台电机「应答上限」探针（只读；只发 0x9A/0x9C/0x92 查询帧，绝不发写帧）

干什么
------
回答「某台电机单独在总线上时，最多能以多快速度问它」，用来把「程序自己选的速率」
和「硬件真的答不过来」分开。逐台单独轮询（其余三台不发言），对每台扫两套模式：
  single : 每帧只问 0x92（多圈角）——单条查询的应答上限
  triple : 每轮问 0x9A → 0x9C → 0x92（与 controller 的 POLL_CMDS 同构）——一个完整采样轮的上限
每个点记录：实际发送率、回复率、丢失率、往返时延（发出→收到同命令回复，均值/p95/max）。
帧间隔从大到小扫，找零丢失的最快档。

运行前提（2026-11-14 血的教训）
-------------------------------
运动栈由 **systemd `arm-motion.service` 管理（Restart=always / RestartSec=5）**：
直接 `kill` 会在 5 s 后被 systemd 拉回来，变成双主抢总线，后面的数据全是垃圾。
必须先 `echo 1 | sudo -S systemctl stop arm-motion`，测完再 `systemctl start arm-motion`
（`tools/diag/run_single_probe.sh` 就是按这个顺序写的）。
另外本探针直接开 chardev，依赖同目录的 `pcan_chardev.py` 副本（仓库真源在
`ROS2/arm_ws/src/can_bridge/can_bridge/pcan_chardev.py`）。

2026-11-14 实测基线（chardev、1 Mbps、每点 2 s、四台在线但只轮询一台）
--------------------------------------------------------------------
单命令 0x92：四台都能到 **488 次/s（2.0 ms 间隔）零丢**，往返 ≈1.25–1.43 ms；
三命令一轮（自身帧间隔）：
  #1 X8-PRO : 216.6 Hz @1.5 ms，0% 丢
  #2 X6-40  : 162.9 Hz @2.0 ms，0% 丢；压到 1.5 ms 立刻 ~50% 丢
  #3 X6-40  : 162.4 Hz @2.0 ms，0% 丢；压到 1.5 ms 立刻 ~50% 丢
  #4 X2-7   : 216.6 Hz @1.5 ms，0% 丢
结论：X6-40 两条需要 ≥2 ms 的自身帧间隔，X8-PRO/X2-7 只要 1.5 ms。
生产 39 Hz = 12 帧 ×（1.5 ms 刻意间隔 + ~0.62 ms ROS/Python 开销）= 25.5 ms，
是程序选的工作点，不是硬件上限；serial 调度按台成组，同台三帧只隔 1.5 ms，
正好踩在 X6-40 的 2 ms 门槛下面 —— 这是 #3 的 0x9A 丢 62% 的直接解释。

回复 ID：V3(0x8/1) 回 0x140+id，V4/V43/V44 回 0x240+id —— 两类都按本机 id 计数。
"""
import argparse
import collections
import importlib.util
import json
import os
import statistics
import sys
import time

CMDS = {0x9A: "9A", 0x9C: "9C", 0x92: "92"}
HERE = os.path.dirname(os.path.abspath(__file__))


def load_pcan():
    """优先用同目录副本，其次用 ROS2 install 里的 can_bridge 包。"""
    cand = os.path.join(HERE, "pcan_chardev.py")
    if os.path.exists(cand):
        spec = importlib.util.spec_from_file_location("pcan_chardev", cand)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m.PcanChardev
    import glob
    for sp in glob.glob(os.path.expanduser("~/ROS2/arm_ws/install/can_bridge/lib/python*/site-packages")):
        if sp not in sys.path:
            sys.path.insert(0, sp)
    from can_bridge.pcan_chardev import PcanChardev  # noqa: E402
    return PcanChardev


def mid_of(can_id):
    if 0x140 <= can_id <= 0x15F:
        return can_id - 0x140
    if 0x240 <= can_id <= 0x25F:
        return can_id - 0x240
    return None


def drain_once(ch, mid, cmds, recv, fifo, lat):
    """收一帧（非阻塞）；只认本机 id + 本模式命令字，并把往返时延记到对应发送时刻。"""
    msg = ch.recv(timeout=0)
    if msg is None:
        return False
    cid, data = msg
    if not data or mid_of(cid) != mid:
        return True
    cmd = data[0]
    if cmd not in cmds:
        return True
    recv[cmd] += 1
    q = fifo[cmd]
    if q:
        lat[cmd].append((time.perf_counter() - q.popleft()) * 1e3)
    return True


def drain_all(ch, mid, cmds, recv, fifo, lat, budget=0.0):
    t_stop = time.perf_counter() + budget
    while True:
        hit = drain_once(ch, mid, cmds, recv, fifo, lat)
        if not hit or time.perf_counter() >= t_stop:
            return


def run_point(ch, mid, cmds, gap_ms, dur_s):
    """按固定帧间隔跑 dur_s 秒；等待期间持续收包，时延才是真往返（不是被 gap 量化后的值）。"""
    send_id = 0x140 + mid
    sent = {c: 0 for c in cmds}
    recv = {c: 0 for c in cmds}
    lat = {c: [] for c in cmds}
    fifo = {c: collections.deque() for c in cmds}
    gap = gap_ms / 1000.0
    t_end = time.perf_counter() + dur_s
    while time.perf_counter() < t_end:
        for cmd in cmds:
            ts = time.perf_counter()
            ch.send(send_id, bytes([cmd, 0, 0, 0, 0, 0, 0, 0]))
            sent[cmd] += 1
            fifo[cmd].append(ts)
            t_next = ts + gap
            while True:
                drain_once(ch, mid, cmds, recv, fifo, lat)
                rem = t_next - time.perf_counter()
                if rem <= 0:
                    break
                if rem > 0.002:
                    time.sleep(rem - 0.0012)
    drain_all(ch, mid, cmds, recv, fifo, lat, 0.05)

    spent = dur_s + 0.05
    total_sent = sum(sent.values())
    total_recv = sum(recv.values())
    out = {
        "gap_ms": gap_ms,
        "cmds": [CMDS[c] for c in cmds],
        "sent": total_sent,
        "recv": total_recv,
        "send_hz": round(total_sent / spent, 1),
        "recv_hz": round(total_recv / spent, 1),
        "loss_pct": round(100.0 * (total_sent - total_recv) / total_sent, 2) if total_sent else None,
        "cycle_hz": round(recv[0x92] / spent, 1) if 0x92 in recv else None,
        "per_cmd": {},
    }
    for c in cmds:
        L = lat[c]
        if L:
            L2 = sorted(L)
            out["per_cmd"][CMDS[c]] = {
                "sent": sent[c], "recv": recv[c],
                "loss_pct": round(100.0 * (sent[c] - recv[c]) / sent[c], 2) if sent[c] else None,
                "lat_mean_ms": round(statistics.fmean(L), 2),
                "lat_p95_ms": round(L2[int(0.95 * (len(L2) - 1))], 2),
                "lat_max_ms": round(L2[-1], 2),
            }
        else:
            out["per_cmd"][CMDS[c]] = {"sent": sent[c], "recv": recv[c],
                                       "loss_pct": 100.0 if sent[c] else None}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--motors", default="1,2,3,4")
    ap.add_argument("--dev", default="/dev/pcanusb32")
    ap.add_argument("--dur", type=float, default=2.0, help="每个测量点持续秒数")
    ap.add_argument("--out", default="/tmp/claude/single_motor.json")
    args = ap.parse_args()
    mids = [int(x) for x in args.motors.split(",") if x.strip()]

    ch = load_pcan()(args.dev)
    ch.open()
    print("chardev 打开 %s（单主、只读）" % args.dev, flush=True)
    res = {"dev": args.dev, "dur_s": args.dur,
           "single_gaps_ms": [10, 6, 4, 3, 2.5, 2.0],
           "triple_gaps_ms": [3.0, 2.0, 1.5], "motors": {}}

    for mid in mids:
        rec = {"single": [], "triple": []}
        for gap in res["single_gaps_ms"]:
            r = run_point(ch, mid, [0x92], gap, args.dur)
            rec["single"].append(r)
            pc = r["per_cmd"]["92"]
            print("  #%d single gap=%4.1fms 发%5.0f/s 收%5.0f/s 丢%6.2f%% 往返均%5.2f p95%5.2f max%6.2f"
                  % (mid, gap, r["send_hz"], r["recv_hz"], r["loss_pct"],
                     pc.get("lat_mean_ms", -1), pc.get("lat_p95_ms", -1), pc.get("lat_max_ms", -1)),
                  flush=True)
        for gap in res["triple_gaps_ms"]:
            r = run_point(ch, mid, [0x9A, 0x9C, 0x92], gap, args.dur)
            rec["triple"].append(r)
            print("  #%d triple gap=%4.1fms 轮频%5.1fHz 丢(9A/9C/92)=%5.1f/%5.1f/%5.1f%%"
                  % (mid, gap, r["cycle_hz"] or 0,
                     r["per_cmd"]["9A"]["loss_pct"] or 0, r["per_cmd"]["9C"]["loss_pct"] or 0,
                     r["per_cmd"]["92"]["loss_pct"] or 0), flush=True)
        res["motors"][str(mid)] = rec

    ch.close()
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print("JSON ->", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
