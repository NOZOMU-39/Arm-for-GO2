# -*- coding: utf-8 -*-
"""0x70 runmode 恢复门：0x81「停止保持」不等于电机回到位置环。

2026-11-18 事故复盘（日志/2026-11-18_写路径事故.md）与 task-10 实测：
#2 在 0x80 之后 0x70 回 `70 00 00 00 00 00 00 00`（DATA[7]=0，用 DATA[1]=0xAA
判别排除了回显），即驱动已离开闭环；此时 node 若把 armed 置真，随后 kind=1 的
0xA4 位置帧会被驱动静默忽略——这正是事故同型。恢复的判据必须是驱动亲口说
"我在位置环"，不能由 node 自己推断。

协议依据（Database/脉塔电机/pdf_text_dump.txt 第 2.26 节「系统运行模式获取（0x70）」）：
- 发送域：DATA[0]=0x70、DATA[1..7]=0x00（8 字节 `70 00 00 00 00 00 00 00`），只读查询；
- 回复：runmode 为 uint8_t，0x01 电流环 / 0x02 速度环 / 0x03 位置环；
- 现场解析见 arm_protocol/parse.py:141 与 :247（`out["values"] = {"mode": data[7]}`）。
- 0x9A 的 err 字段在 DATA[6..7]（parse.py 的 `"err": u16(data, 6)`），非 0 即故障。

本模块不碰总线：只保存「已发 0x81、等待 runmode=3」的状态并给出结论；发帧与
回包仍由 node.py 驱动，因此可以完全离线单测（test/test_recovery.py）。
"""
from __future__ import annotations

import threading

#: 0x70「系统运行模式获取」请求帧（手册 2.26：D0=0x70，D1..D7=NULL）。
QUERY_70 = bytes([0x70, 0, 0, 0, 0, 0, 0, 0])

#: 位置环模式（手册 2.26：0x03 位置环）。
MODE_POSITION = 3

STATE_NONE = "none"
STATE_PENDING = "pending"
STATE_OK = "ok"
STATE_FAILED = "failed"


class _Rec(object):
    """一台电机的一次恢复等待（begin 时整条重置）。"""

    __slots__ = ("state", "begin_t", "deadline", "next_query", "mode", "err",
                 "reason", "queries")

    def __init__(self, now: float, timeout_s: float, interval_s: float):
        self.state = STATE_PENDING
        self.begin_t = float(now)
        self.deadline = float(now) + float(timeout_s)
        self.next_query = float(now)
        self.mode = None            # 最近一次 0x70 的 runmode（begin 之后）
        self.err = None             # 最近一次 0x9A 的 err（begin 之后）
        self.reason = ""
        self.queries = 0


class RecoveryGate(object):
    """0x70 runmode 恢复门（按电机，线程安全）。

    用法（node.py）：
        gate.begin(mid, now)            # kind=3 的 0x81 已进队列
        if gate.due(mid, now):          # 5–10 Hz 轮询
            gate.note_query(mid, now); send(QUERY_70)
        gate.observe_mode(mid, mode)    # _on_reply 的 0x70
        gate.observe_err(mid, err)      # _on_reply 的 0x9A
        state = gate.poll(mid, now)     # pending / ok / failed

    放行条件唯一：**begin 之后**同时观测到 runmode==3 与 err==0。
    只读回包、无回包、字段不符（mode 不是 1/2/3）、err≠0、超时，一律不放行。
    """

    def __init__(self, timeout_s: float = 2.0, interval_s: float = 0.15):
        self.timeout_s = float(timeout_s)
        self.interval_s = max(0.05, float(interval_s))
        self._lock = threading.Lock()
        self._rec: dict[int, _Rec] = {}

    # ---- 生命周期 -------------------------------------------------------
    def begin(self, mid: int, now: float) -> None:
        """开始（或重新开始）一次恢复等待；重试=重新计时。"""
        with self._lock:
            self._rec[int(mid)] = _Rec(now, self.timeout_s, self.interval_s)

    def cancel(self, mid: int) -> str:
        """撤销等待，返回撤销前的状态（none/pending/ok/failed）。"""
        with self._lock:
            r = self._rec.pop(int(mid), None)
            return r.state if r is not None else STATE_NONE

    def active(self, mid: int) -> bool:
        """是否处于「已发 0x81、等待 runmode=3」的窗口内。"""
        with self._lock:
            r = self._rec.get(int(mid))
            return r is not None and r.state == STATE_PENDING

    def state(self, mid: int) -> str:
        with self._lock:
            r = self._rec.get(int(mid))
            return r.state if r is not None else STATE_NONE

    def reason(self, mid: int) -> str:
        with self._lock:
            r = self._rec.get(int(mid))
            return r.reason if r is not None else ""

    def pending_ids(self) -> list:
        with self._lock:
            return [mid for mid, r in self._rec.items() if r.state == STATE_PENDING]

    # ---- 查询节奏 -------------------------------------------------------
    def due(self, mid: int, now: float) -> bool:
        """该发下一帧 0x70 了吗（窗口内按 interval_s 节流）。"""
        with self._lock:
            r = self._rec.get(int(mid))
            return (r is not None and r.state == STATE_PENDING
                    and float(now) >= r.next_query)

    def note_query(self, mid: int, now: float) -> None:
        """记一次 0x70 查询已提交（用于算查询次数与下一次时点）。"""
        with self._lock:
            r = self._rec.get(int(mid))
            if r is not None and r.state == STATE_PENDING:
                r.next_query = float(now) + self.interval_s
                r.queries += 1

    # ---- 观测 -----------------------------------------------------------
    def observe_mode(self, mid: int, mode, now: float) -> str:
        """0x70 回包的 runmode（DATA[7]）。begin 之前的回包不算数。"""
        with self._lock:
            r = self._rec.get(int(mid))
            if r is None:
                return STATE_NONE
            if r.state != STATE_PENDING:
                return r.state
            try:
                r.mode = int(mode)
            except (TypeError, ValueError):
                r.state = STATE_FAILED
                r.reason = f"0x70 回包字段无法解析(mode={mode!r})"
                return r.state
            if r.mode == MODE_POSITION and r.err == 0:
                r.state = STATE_OK
                r.reason = "0x70 runmode=3 且 0x9A err=0"
            return r.state

    def observe_err(self, mid: int, err, now: float) -> str:
        """0x9A 回包的 err（DATA[6..7]）。非 0 立即判失败，不放行。"""
        with self._lock:
            r = self._rec.get(int(mid))
            if r is None:
                return STATE_NONE
            if r.state != STATE_PENDING:
                return r.state
            try:
                r.err = int(err)
            except (TypeError, ValueError):
                r.state = STATE_FAILED
                r.reason = f"0x9A 回包字段无法解析(err={err!r})"
                return r.state
            if r.err:
                r.state = STATE_FAILED
                r.reason = f"0x9A err=0x{r.err:04X}"
            elif r.mode == MODE_POSITION:
                r.state = STATE_OK
                r.reason = "0x70 runmode=3 且 0x9A err=0"
            return r.state

    # ---- 结算 -----------------------------------------------------------
    def poll(self, mid: int, now: float) -> str:
        """推进结算：pending 在成功或到期时转成 ok/failed，返回当前状态。"""
        with self._lock:
            r = self._rec.get(int(mid))
            if r is None:
                return STATE_NONE
            if r.state != STATE_PENDING:
                return r.state
            if r.mode == MODE_POSITION and r.err == 0:
                r.state = STATE_OK
                r.reason = "0x70 runmode=3 且 0x9A err=0"
            elif float(now) >= r.deadline:
                r.state = STATE_FAILED
                r.reason = self._timeout_reason(r)
            return r.state

    @staticmethod
    def _timeout_reason(r: _Rec) -> str:
        head = f"{r.deadline - r.begin_t:.1f}s 内"
        if r.mode is None:
            return f"{head}未收到 0x70 回包（已查询 {r.queries} 次）"
        if r.mode != MODE_POSITION:
            return f"{head}0x70 runmode={r.mode}（非位置环 3）"
        if r.err is None:
            return f"{head}0x9A 无新鲜回包（err 未知，按不放行处理）"
        return f"{head}未同时满足 runmode=3 且 err=0"

    # ---- 可观测性 -------------------------------------------------------
    def snapshot(self, now: float) -> dict:
        """给 /arm/write_stats 用：每台的等待状态、最近 mode/err、剩余时间。"""
        with self._lock:
            out = {}
            for mid, r in self._rec.items():
                out[str(mid)] = {
                    "state": r.state,
                    "mode": r.mode,
                    "err": r.err,
                    "queries": r.queries,
                    "left_ms": max(0.0, round((r.deadline - float(now)) * 1000.0, 1)),
                    "reason": r.reason,
                }
            return out
