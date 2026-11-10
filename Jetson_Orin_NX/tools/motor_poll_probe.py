#!/usr/bin/env python3
"""只读轮询上限探针（2026-11-10 实测工具，绝不发写帧）。

用途：测「电机反馈能跑多快」，为数据反馈/算法控制/遥控三条速率通道定预算。
只发 9A / 9C / 92 三种查询帧；不涉及 0x80/0x81/0x64/0x76/0x20 任何写操作。

使用前提（重要）：
  总线上只能有一个主。运行前必须停掉 controller / tcp_gateway / can_bridge / 界面轮询，
  否则两套轮询叠加，测到的是互相踩踏后的结果。

回复 ID 规律（2026-11-10 真机确认）：
  V3（X8，id=1）回复帧与请求同 ID：0x141（不是 0x241）。
  V4/V43/V44（id=2~4）回复帧为 0x240+id：0x242~0x244。
  探针按这两类分别计数，否则会把 V3 的 100% 回复误判成 25% 丢包。

用法（Jetson，单主状态下）：
  python3 motor_poll_probe.py [--duration 5]

2026-11-10 实测（4 台 × 3 命令，can0 1 Mbps，ERROR-ACTIVE，无总线错误）：
  cycle=100ms（10 Hz/台） 149 帧/s  丢 0.00%
  cycle=50ms （20 Hz/台） 290 帧/s  丢 0.00%
  cycle=33ms （30 Hz/台） 434 帧/s  丢 0.00%
  cycle=20ms （50 Hz/台） 694 帧/s  丢 2.13%（仅 #3 丢）
  cycle=10ms （100Hz/台）1104 帧/s  丢 12.93%
结论：当前 4 台下，30 Hz/台（每台每周期 3 帧）是零丢包上限；50 Hz 已开始丢，
      100 Hz 不可用。反馈要更高只能减少每台每周期查询帧数或提高总线/换协议。
"""
import argparse
import select
import socket
import struct
import time

IDS = [1, 2, 3, 4]
CMDS = (0x9A, 0x9C, 0x92)
RATES_MS = [100, 50, 33, 20, 10]
CAN_IFACE = "can0"


def frame(can_id, data):
    """Linux can_frame: u32 id + u8 dlc + 3 pad + 8 data."""
    return struct.pack("=IB3x8s", can_id, len(data), bytes(data))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float, default=5.0)
    ap.add_argument("--iface", default=CAN_IFACE)
    args = ap.parse_args()

    s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    s.bind((args.iface,))
    s.setblocking(False)

    def drain(rx):
        while True:
            r, _, _ = select.select([s], [], [], 0)
            if not r:
                return
            try:
                d = s.recv(16)
            except BlockingIOError:
                return
            cid, _dlc, data = struct.unpack("=IB3x8s", d)
            cid &= 0x1FFFFFFF
            cmd = data[0]
            if cmd not in CMDS:
                continue
            if 0x141 <= cid <= 0x144:      # V3 同 ID 回复
                rx[(cid - 0x140, cmd)] = rx.get((cid - 0x140, cmd), 0) + 1
            elif 0x241 <= cid <= 0x244:    # V4 0x240+id 回复
                rx[(cid - 0x240, cmd)] = rx.get((cid - 0x240, cmd), 0) + 1

    for cycle_ms in RATES_MS:
        interval = max(0.8, cycle_ms * 0.8 / (len(IDS) * len(CMDS)))
        sent, rx = {}, {}
        t_end = time.perf_counter() + args.duration
        while time.perf_counter() < t_end:
            for mid in IDS:
                for cmd in CMDS:
                    s.send(frame(0x140 + mid, bytes([cmd, 0, 0, 0, 0, 0, 0, 0])))
                    sent[(mid, cmd)] = sent.get((mid, cmd), 0) + 1
                    drain(rx)
                    time.sleep(interval / 1000.0)
        drain(rx)
        total_sent = sum(sent.values())
        total_rx = sum(rx.values())
        per_motor = {mid: sum(v for (m, _c), v in rx.items() if m == mid) for mid in IDS}
        loss = 100.0 * (total_sent - total_rx) / total_sent if total_sent else 0.0
        print(f"cycle={cycle_ms}ms interval={interval:.1f}ms sent={total_sent} "
              f"rx={total_rx} loss={loss:.2f}% per_motor={per_motor} "
              f"tx_rate={total_sent/args.duration:.0f}/s", flush=True)
    s.close()


if __name__ == "__main__":
    main()
