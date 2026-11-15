#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发一帧写命令到指定电机——**只给现场演练用**，不是控制通路。

为什么单独写成一个工具，而不是塞进 arm_communication：
  `runner` 的红线是「只读内核只发 0x9A/0x9C/0x92」，写命令必须留在核外、
  由人显式调用、一次一帧，方便审计（0x80 会让电机失能，属危险操作）。

用法（必须有人在场；先停旧栈，否则双主）：
    sudo systemctl stop arm-motion
    PYTHONPATH=src/can_bridge python3 send_one_frame.py --id 4 --cmd 0x80 --yes-write
    sudo systemctl start arm-motion

安全约束（代码里硬写死，改要过评审）：
  * `--yes-write` 必填，否则拒绝发送；
  * 只发一帧，不重发、不循环；
  * 只允许手册里存在的写命令字（0x80 失能 / 0x81 停止保持 / 0x88 使能）；
  * 发送后等 200 ms 抓回显，原样打印，不做解释。
"""
from __future__ import annotations

import argparse
import struct
import sys
import time
from pathlib import Path

# 设备库只在 Linux 上能导入（依赖 fcntl）；先做参数校验再导入，
# 这样在 Windows 上也能验证「拒绝发送」这条安全路径。
_WS_SRC = Path(__file__).resolve().parents[2] / "ROS2" / "arm_ws" / "src" / "can_bridge"

ALLOWED = {0x80: "失能", 0x81: "停止保持", 0x88: "使能"}


def main() -> int:
    ap = argparse.ArgumentParser(description="发一帧写命令（演练用）")
    ap.add_argument("--id", type=int, required=True, help="电机号 1..32")
    ap.add_argument("--cmd", type=lambda s: int(s, 0), required=True, help="0x80 / 0x81 / 0x88")
    ap.add_argument("--dev", default="/dev/pcanusb32")
    ap.add_argument("--yes-write", action="store_true", help="确认要真发（必填）")
    ap.add_argument("--echo-ms", type=int, default=200, help="发送后等回显的时长")
    args = ap.parse_args()

    if not args.yes_write:
        print("拒绝：这是写命令，必须显式加 --yes-write", file=sys.stderr)
        return 2
    if args.cmd not in ALLOWED:
        print(f"拒绝：0x{args.cmd:02X} 不在允许清单 {[hex(c) for c in ALLOWED]}", file=sys.stderr)
        return 2
    if not (1 <= args.id <= 32):
        print("拒绝：电机号必须 1..32", file=sys.stderr)
        return 2

    payload = bytes([args.cmd]) + b"\x00" * 7
    sys.path.insert(0, str(_WS_SRC))
    from can_bridge.pcan_chardev import PcanChardev  # 延迟导入：Windows 上也能跑校验路径

    dev = PcanChardev(args.dev, baud=0x0014)  # PCAN_BAUD_1M
    dev.open()
    try:
        t0 = time.monotonic()
        dev.send(0x140 + args.id, payload)
        print(f"已发 #{args.id} 0x{args.cmd:02X}（{ALLOWED[args.cmd]}） data={payload.hex()} "
              f"t={t0:.3f}")
        deadline = time.monotonic() + args.echo_ms / 1000.0
        seen = 0
        while time.monotonic() < deadline:
            f = dev.recv(timeout=0.02)
            if not f:
                continue
            can_id, data = f[0], f[1]
            if can_id in (0x140 + args.id, 0x240 + args.id):
                seen += 1
                print(f"回显 id=0x{can_id:03X} data={data.hex()}")
        if seen == 0:
            print(f"{args.echo_ms} ms 内没有回显（0x80 可能不回复，属正常；0x81 应会回）")
        return 0
    finally:
        dev.close()


if __name__ == "__main__":
    raise SystemExit(main())
