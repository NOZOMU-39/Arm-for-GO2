#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键失能演练（0x80）：发一帧失能，量回显延迟，再发 0x81 停止保持恢复上力。

这是**演练工具**，不是控制通路——和 `send_one_frame.py` 一样留在核外，由人显式调用。
C 段验收要求「失能帧 ≤100 ms 发出」，本脚本就是量化这一条：

  1. 先读三次 0x92（基线角度）；
  2. 发 **一帧** 0x80，记录「从发出到驱动回显」的延迟（V3 回 0x140+id，V4/V43/V44 回 0x240+id）；
  3. 失能后再读角度，看数据面是否还在（失能不等于离线）；
  4. 发 0x81 停止保持，再读几拍，确认恢复上力后角度不再漂；
  5. 输出 JSON（含回显延迟、角度序列、漂移），便于贴进验收记录。

**危险**：0x80 会让该台失去保持力矩，高势能轴会掉。默认只允许对 #4（手腕，势能最低）做；
要动别的轴必须显式 `--allow-any`，且人必须在现场、手放急停。

用法（先停旧栈，跑完记得起回）::

    sudo systemctl stop arm-motion
    PYTHONPATH=src/can_bridge:src/arm_protocol python3 drill_disable.py --id 4 --yes-write
    sudo systemctl start arm-motion
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

_WS = Path(__file__).resolve().parents[2] / "ROS2" / "arm_ws" / "src"
SAFE_IDS = {4}          # 默认只允许手腕：势能最低，掉下来最不容易伤人
PROTO_BY_ID = {1: "V3", 2: "V43", 3: "V43", 4: "V44"}


def _angle(dev, mid: int, proto: str, entry: dict, timeout: float = 0.2):
    """问一次 0x92，返回 (角度, 往返 ms) 或 (None, None)。"""
    from arm_protocol.parse import parse_reply

    t0 = time.monotonic()
    dev.send(0x140 + mid, bytes([0x92]) + b"\x00" * 7)
    deadline = t0 + timeout
    while time.monotonic() < deadline:
        f = dev.recv(timeout=0.01)
        if not f:
            continue
        can_id, data = f
        pr = parse_reply(proto, can_id, data, entry)
        if not pr or pr["motor_id"] != mid or pr["cmd"] != 0x92:
            continue
        # 不同协议的角度键不同：V3/V44 的 0x92 是 pos，个别版本是 deg/ang
        vals = pr["values"]
        deg = vals.get("pos", vals.get("deg", vals.get("ang")))
        return deg, (time.monotonic() - t0) * 1000.0
    return None, None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="一键失能（0x80）演练")
    ap.add_argument("--id", type=int, default=4)
    ap.add_argument("--dev", default="/dev/pcanusb32")
    ap.add_argument("--yes-write", action="store_true")
    ap.add_argument("--allow-any", action="store_true", help="允许对非手腕轴做（人必须在场）")
    ap.add_argument("--hold-s", type=float, default=2.0, help="失能后观察时长")
    ap.add_argument("--json", default=None, help="结果写到这个文件")
    args = ap.parse_args(argv)

    if not args.yes_write:
        print("拒绝：这是写命令（会让电机失能），必须显式加 --yes-write", file=sys.stderr)
        return 2
    if args.id not in SAFE_IDS and not args.allow_any:
        print(f"拒绝：默认只允许 {sorted(SAFE_IDS)}（手腕）；其他轴请加 --allow-any 并确认人在现场",
              file=sys.stderr)
        return 2

    sys.path.insert(0, str(_WS / "can_bridge"))
    from can_bridge.pcan_chardev import PcanChardev

    mid = args.id
    proto = PROTO_BY_ID.get(mid, "V44")
    entry = {"id": mid, "proto": proto, "gear": 1, "dir": 1}

    dev = PcanChardev(args.dev, baud=0x0014)
    dev.open()
    out = {"motor_id": mid, "proto": proto}
    try:
        # 1) 基线
        base = []
        for _ in range(3):
            deg, rtt = _angle(dev, mid, proto, entry)
            base.append({"deg": deg, "rtt_ms": None if rtt is None else round(rtt, 3)})
            time.sleep(0.05)
        out["baseline"] = base
        if all(b["deg"] is None for b in base):
            out["result"] = "该台无应答，未发失能帧"
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 1

        # 2) 发一帧 0x80，量回显
        t_send = time.monotonic()
        dev.send(0x140 + mid, bytes([0x80]) + b"\x00" * 7)
        t_echo = None
        frames = []
        deadline = t_send + 0.3
        while time.monotonic() < deadline:
            f = dev.recv(timeout=0.01)
            if not f:
                continue
            can_id, data = f
            frames.append({"can_id": hex(can_id), "data": data.hex()})
            if data and data[0] == 0x80 and (can_id == 0x140 + mid or can_id == 0x240 + mid):
                t_echo = time.monotonic()
                break
        out["disable"] = {
            "sent": True,
            "echo_ms": None if t_echo is None else round((t_echo - t_send) * 1000.0, 3),
            "frames_after_send": frames[:6],
        }

        # 3) 失能后观察：数据面还在不在
        watch = []
        end = time.monotonic() + args.hold_s
        while time.monotonic() < end:
            deg, rtt = _angle(dev, mid, proto, entry)
            watch.append({"t": round(time.monotonic() - t_send, 3), "deg": deg})
            time.sleep(0.1)
        out["after_disable"] = watch

        # 4) 0x81 停止保持，恢复上力，再看角度是否稳住
        dev.send(0x140 + mid, bytes([0x81]) + b"\x00" * 7)
        time.sleep(0.3)
        hold = []
        for _ in range(5):
            deg, rtt = _angle(dev, mid, proto, entry)
            hold.append({"deg": deg, "rtt_ms": None if rtt is None else round(rtt, 3)})
            time.sleep(0.1)
        out["after_stop_hold"] = hold
        degs = [h["deg"] for h in hold if h["deg"] is not None]
        out["drift_deg"] = None if len(degs) < 2 else round(max(degs) - min(degs), 4)
        ok = (out["disable"]["echo_ms"] is not None and out["disable"]["echo_ms"] <= 100.0
              and len(degs) >= 3 and (out["drift_deg"] is not None and out["drift_deg"] <= 0.5))
        out["result"] = "PASS" if ok else "CHECK"
    finally:
        dev.close()
    text = json.dumps(out, ensure_ascii=False, indent=2)
    print(text)
    if args.json:
        Path(args.json).write_text(text + "\n", encoding="utf-8")
    return 0 if out.get("result") == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
