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

#: 回执分级（2026-11-18 转产方案 §1）：**不许把前一级当成后一级**。
#:   queued   = 进了指令队列（CommandPort / runner.submit_command 返回 ok）
#:   wire     = 总线 send() 成功（multi.write_stats 的 tx_ok；仍不代表设备执行）
#:   echo     = 设备回显（0x80 回显等；回显只说明"收到了"，不说明"做到了"）
#:   feedback = 角度/速度/电流反馈证明动作已发生（0x92/0x9C/0x9A）
RECEIPT_LEVELS = ("queued", "wire", "echo", "feedback")

#: 驱动错误位 → 是否**禁止继续发位置/速度帧**（运动联锁）。
#: 2026-11-18 转产方案 §1 要求"0x9A 驱动错误接入运动联锁，至少关键位"。
#: 只拦**驱动保护类**故障：堵转/过压/过流/功率超限/超速/编码器异常。
#: 低压(0x0004)、过温(0x1000/0x0800)、标定写入(0x0080) 不拦运动：
#:   电池低电时操作者往往正需要把臂收回低势能位，拦了等于把人卡在半空；
#:   这几种继续报警（error_flag / MotorState.error 已经是 2），只不联锁。
_V44_CRITICAL = 0x0002 | 0x0008 | 0x0010 | 0x0040 | 0x0100 | 0x2000 | 0x4000
CRITICAL_ERR_BITS = {
    "V3": 0x0002 | 0x0008 | 0x0010 | 0x0040 | 0x0100 | 0x2000,   # V3 无 0x4000
    "V43": _V44_CRITICAL,
    "V44": _V44_CRITICAL,
}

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


def critical_drive_err(drive_err: int, proto: str = "V44") -> int:
    """返回落在"禁止运动"关键位上的错误位（0 = 不拦运动）。未知协议按 V44 处理。"""
    mask = CRITICAL_ERR_BITS.get(str(proto or "V44").upper(), _V44_CRITICAL)
    return int(drive_err or 0) & mask


def drive_err_block(drive_err: int, proto: str = "V44") -> tuple[bool, str]:
    """0x9A 驱动错误 → (是否禁止继续发位置/速度帧, 原因)。运动联锁的唯一入口。"""
    hit = critical_drive_err(drive_err, proto)
    if not hit:
        return False, ""
    return True, f"驱动保护未清(0x{hit:04X})"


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


class StatePubStats:
    """状态发布存活计数（2026-11-18 P2 复盘，给 /arm/write_stats 用）。

    事故里最说不清的一句话是"/arm/motor_states 不发了"——但节点到底发没发，
    不能由一条 2 s 就超时的 ros2 topic echo 来判定（Humble 的 echo 在启动时看不到
    publisher 会退化成 BEST_EFFORT，与节点的 RELIABLE 发布不兼容，见
    Jetson_Orin_NX/AGENTS.md 的 QoS 坑）。这里由节点自己数：每次 _publish_states
    结束时 published 增加，last_angle 还没到的台计入 skipped_no_angle。
    last_age_ms 直接回答"上一次成功发布是多久以前"，不依赖任何 CLI。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._published = 0
        self._skipped = 0
        self._last_t: float | None = None

    def published(self, n: int = 1, now: float | None = None) -> None:
        with self._lock:
            self._published += int(n)
            self._last_t = time.monotonic() if now is None else float(now)

    def skipped(self, n: int = 1) -> None:
        with self._lock:
            self._skipped += int(n)

    def snapshot(self, now: float | None = None) -> dict:
        with self._lock:
            t = time.monotonic() if now is None else float(now)
            age = None if self._last_t is None else max(0.0, t - self._last_t)
            return {
                "published": self._published,
                "skipped_no_angle": self._skipped,
                "last_age_ms": None if age is None else round(age * 1000.0, 1),
            }
