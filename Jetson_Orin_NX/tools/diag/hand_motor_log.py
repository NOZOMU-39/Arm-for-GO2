#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""手柄 ↔ 电机变化检测记录器（只订阅，不发任何控制）。

用途（2026-11-11 用户要求）：把“手柄原始按键/轴 → gamepad_node 解码动作 →
JointCmd → controller 结果 → 电机状态变化”按同一时间轴写成 JSONL，用于判断
双击回默认、失能、点动停止、加速倍率、方向键映射和电机一顿一顿的真实原因。
本程序不写 /arm/remote_cmd，不碰 CAN；只读日志。

运行：
  source /opt/ros/humble/setup.bash
  source /home/nvidia/ROS2/arm_ws/install/setup.bash
  python3 hand_motor_log.py --out ~/logs/armgo2/hand_motor.jsonl

建议在 tmux ops 里跑；Ctrl-C 结束。日志目录自动创建。
"""
from __future__ import annotations

import argparse
import json
import os
import select
import signal
import struct
import sys
import threading
import time
from pathlib import Path

import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy
from std_msgs.msg import String

from arm_interfaces.msg import ArmStatus, JointCmd, MotorState


JS_EVENT = struct.Struct("=IhBB")   # Linux joystick_event: time, value, type, number
JS_BUTTON, JS_AXIS, JS_INIT = 0x01, 0x02, 0x00
JS_DEV = "/dev/input/js0"


def _qos() -> QoSProfile:
    return QoSProfile(depth=200, reliability=ReliabilityPolicy.RELIABLE)


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class HandMotorLog(Node):
    def __init__(self, out_path: Path):
        super().__init__("hand_motor_log")
        self.out_path = out_path
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        self.fp = open(self.out_path, "a", encoding="utf-8", buffering=1)
        self.counts = {}
        self.started = time.monotonic()
        self.last_summary = 0.0
        q = _qos()
        self.create_subscription(JointCmd, "/arm/remote_cmd", self._on_cmd, q)
        self.create_subscription(MotorState, "/arm/motor_states", self._on_motor, q)
        self.create_subscription(String, "/arm/cmd_result", self._on_result, q)
        self.create_subscription(String, "/arm/gamepad_event", self._on_pad_event, q)
        self.create_subscription(String, "/arm/gamepad_raw", self._on_pad_raw, q)
        self.create_subscription(ArmStatus, "/arm/status", self._on_status, q)
        self.write({"type": "session", "event": "start", "path": str(out_path)})
        self._js_stop = threading.Event()
        self._js_fd = -1
        try:
            self._js_fd = os.open(JS_DEV, os.O_RDONLY | os.O_NONBLOCK)
            self._js_thread = threading.Thread(target=self._js_loop, daemon=True, name="js-raw")
            self._js_thread.start()
        except OSError as exc:
            self.get_logger().warn(f"js0 原始事件打不开（手柄节点仍在正常读）：{exc}")
        self.get_logger().info(f"记录到 {out_path}（只读；Ctrl-C 结束）")

    def _write(self, rec: dict):
        rec["t_wall"] = round(time.time(), 6)
        rec["t_mono"] = round(time.monotonic(), 6)
        self.fp.write(_json(rec) + "\n")

    def write(self, rec: dict):
        self._write(rec)
        typ = rec.get("type", "?")
        self.counts[typ] = self.counts.get(typ, 0) + 1
        now = time.monotonic()
        if now - self.last_summary >= 5.0:
            self.last_summary = now
            print("[rec] " + " ".join(f"{k}={v}" for k, v in sorted(self.counts.items())), flush=True)

    def _js_loop(self):
        """独立读 /dev/input/js0；evdev 多读者不会抢走 gamepad_node 的事件。"""
        while not self._js_stop.is_set():
            try:
                r, _, _ = select.select([self._js_fd], [], [], 0.2)
            except OSError:
                break
            if not r:
                continue
            try:
                data = os.read(self._js_fd, 4096)
            except OSError:
                break
            for off in range(0, len(data) - len(data) % JS_EVENT.size, JS_EVENT.size):
                _t, value, typ, num = JS_EVENT.unpack_from(data, off)
                if typ == JS_INIT:
                    continue
                kind = "button" if typ == JS_BUTTON else ("axis" if typ == JS_AXIS else "other")
                self.write({"type": "js_raw", "linux_kind": kind, "linux_num": int(num),
                            "value": int(value)})

    def _on_cmd(self, msg: JointCmd):
        self.write({"type": "joint_cmd", "seq": int(msg.seq), "motor_id": int(msg.motor_id),
                    "kind": int(msg.kind), "deg": float(msg.deg), "spd_dps": float(msg.spd_dps)})

    def _on_motor(self, msg: MotorState):
        self.write({"type": "motor", "motor_id": int(msg.motor_id), "deg": float(msg.deg),
                    "vel_dps": float(msg.vel_dps), "current_a": float(msg.current_a),
                    "online": bool(msg.online), "error": int(msg.error),
                    "angle_src": int(msg.angle_src)})

    def _on_result(self, msg: String):
        try:
            obj = json.loads(msg.data)
        except Exception:
            obj = {"raw": msg.data}
        obj["type"] = "cmd_result"
        self.write(obj)

    def _on_pad_event(self, msg: String):
        try:
            obj = json.loads(msg.data)
        except Exception:
            obj = {"raw": msg.data}
        obj["type"] = "pad_event"
        self.write(obj)

    def _on_pad_raw(self, msg: String):
        try:
            obj = json.loads(msg.data)
        except Exception:
            obj = {"raw": msg.data}
        obj["type"] = "pad_raw"
        self.write(obj)

    def _on_status(self, msg: ArmStatus):
        self.write({"type": "arm_status", "mode": int(msg.mode),
                    "online_ids": [int(x) for x in msg.online_ids],
                    "tx_frames": int(msg.tx_frames), "rx_frames": int(msg.rx_frames),
                    "last_alarm": msg.last_alarm})

    def close(self):
        self._js_stop.set()
        try:
            if self._js_fd >= 0:
                os.close(self._js_fd)
                self._js_fd = -1
        except OSError:
            pass
        try:
            self.write({"type": "session", "event": "stop"})
        finally:
            self.fp.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path.home() / "logs/armgo2/hand_motor.jsonl"))
    args = ap.parse_args()
    rclpy.init()
    node = HandMotorLog(Path(os.path.expanduser(args.out)))
    stop = {"flag": False}

    def _sig(_signum, _frame):
        stop["flag"] = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    try:
        while rclpy.ok() and not stop["flag"]:
            rclpy.spin_once(node, timeout_sec=0.2)
    finally:
        node.close()
        node.destroy_node()
        rclpy.shutdown()
        print("[rec] 已停止", flush=True)


if __name__ == "__main__":
    main()
