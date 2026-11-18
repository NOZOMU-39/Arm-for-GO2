# -*- coding: utf-8 -*-
"""写路径回执计数 + MotorState.error 语义（纯 Python，无 ROS、无设备依赖）。

为什么单独成模块（2026-11-18 写路径复盘）：
  - 事故窗口里**没有任何办法判断帧到底上没上总线**：node 忽略 _send 返回值、
    submit 静默 False、bus 为 None 直接 continue、st.error 硬编码 0。
  - 这些事实必须可计数、可导出、可离线单测；放在 node.py 里就只能连着 rclpy
    一起测，Windows 开发机跑不起来。这里只做纯计数与语义换算。

error 语义沿用旧 controller 的契约（controller_node.py:651-654）：
  0 = 正常；1 = 本台通信超时；2 = 越限报警或驱动错误位（0x9A 的 err）。
  不新增档位，避免改 arm_interfaces 契约。

本模块不判断「该不该发」，只记录「发了没有、为什么没发」。
"""
from __future__ import annotations

import threading
import time

ERROR_OK = 0
ERROR_COMM = 1
ERROR_ALARM = 2

MAX_RECENT = 32


def error_flag(online: bool, alarm=None, drive_err: int = 0) -> int:
    """0/1/2 语义换算。alarm 可传 bool 或 MotorView.alarm 那种 dict。"""
    if not online:
        return ERROR_COMM
    if isinstance(alarm, dict):
        alarm = any(bool(v) for v in alarm.values())
    if alarm or int(drive_err or 0):
        return ERROR_ALARM
    return ERROR_OK


def _cmd_key(cmd: int) -> str:
    return f"0x{int(cmd) & 0xFF:02X}"


class TxStats:
    """逐台逐命令计发送回执：tx_ok / tx_fail + 失败原因 + 最近失败明细。

    线程安全（RLock）：ROS 回调线程记账，1 Hz 状态定时器取快照。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._ok = 0
        self._fail = 0
        self._per_motor: dict[int, dict[str, dict[str, int]]] = {}
        self._fail_reasons: dict[str, int] = {}
        self._recent: list[dict] = []

    # ---- 记账 ---------------------------------------------------------
    def ok(self, motor_id: int, cmd: int) -> None:
        with self._lock:
            self._ok += 1
            slot = self._slot(motor_id, cmd)
            slot["ok"] += 1

    def fail(self, motor_id: int, cmd: int, reason: str, kind: str = "") -> None:
        with self._lock:
            self._fail += 1
            slot = self._slot(motor_id, cmd)
            slot["fail"] += 1
            self._fail_reasons[reason] = self._fail_reasons.get(reason, 0) + 1
            self._recent.append({
                "t": round(time.time(), 3),
                "motor_id": int(motor_id),
                "cmd": _cmd_key(cmd),
                "kind": str(kind),
                "reason": str(reason),
            })
            if len(self._recent) > MAX_RECENT:
                del self._recent[:-MAX_RECENT]

    def _slot(self, motor_id: int, cmd: int) -> dict:
        per = self._per_motor.setdefault(int(motor_id), {})
        return per.setdefault(_cmd_key(cmd), {"ok": 0, "fail": 0})

    # ---- 查询 ---------------------------------------------------------
    def totals(self) -> tuple[int, int]:
        with self._lock:
            return self._ok, self._fail

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "tx_ok": self._ok,
                "tx_fail": self._fail,
                "fail_reasons": dict(self._fail_reasons),
                "per_motor": {
                    str(mid): {cmd: dict(v) for cmd, v in cmds.items()}
                    for mid, cmds in self._per_motor.items()
                },
                "recent_fail": list(self._recent),
            }
