# -*- coding: utf-8 -*-
"""停止/恢复的**只读诊断**：0x70 runmode、0x9A err、停止到底有没有停住。

2026-11-18 P0 口径（日志/2026-11-18_新栈转产方案.md §1）：
  - 0x70 / 0x9A **只保留诊断**，不再作为放行门。此前 task-11 用 runmode=3 阻断
    preArm/位置帧、把 kind=3 的结果延迟 2 s，等于让"读不到 3"变成整体禁行；
    已定：正常 preArm/位置帧不因 0x70 判据被拦，诊断结论只写日志/快照。
  - 停止帧送达与否要**另行确认**（`StopHoldTracker`，按角度/速度反馈），
    不能因为"已入队/已发送"就当停住。

保留的历史事实（供台架继续取证，不作联锁）：task-10 实测 #2 在 0x80 之后 0x70 回
`70 00 00 00 00 00 00 00`（DATA[7]=0，用 DATA[1]=0xAA 判别排除了回显），即驱动
已离开闭环；该台位置帧是否被静默忽略仍需台架结论（R1 判据见日志）。

协议依据（Database/脉塔电机/pdf_text_dump.txt 第 2.26 节「系统运行模式获取（0x70）」）：
- 发送域：DATA[0]=0x70、DATA[1..7]=0x00（8 字节 `70 00 00 00 00 00 00 00`），只读查询；
- 回复：runmode 为 uint8_t，0x01 电流环 / 0x02 速度环 / 0x03 位置环；
- 现场解析见 arm_protocol/parse.py:141 与 :247（`out["values"] = {"mode": data[7]}`）。
- 0x9A 的 err 字段在 DATA[6..7]（parse.py 的 `"err": u16(data, 6)`），非 0 即故障。

本模块不碰总线：只保存状态并给出结论；发帧与回包仍由 node.py 驱动，
因此可以完全离线单测（test/test_recovery.py、test/test_stop_hold.py）。
"""

import math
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


class ModeProbe(object):
    """0x70 runmode + 0x9A err 的**诊断探针**（按电机，线程安全）。

    用法（node.py）：
        probe.begin(mid, now)           # 发了 0x81 之后开一次诊断窗口
        if probe.due(mid, now):         # 5–10 Hz 查询（只读帧）
            probe.note_query(mid, now); send(QUERY_70)
        probe.observe_mode(mid, mode)   # _on_reply 的 0x70
        probe.observe_err(mid, err)     # _on_reply 的 0x9A
        state = probe.poll(mid, now)    # pending / ok / failed

    **只诊断，不放行**（2026-11-18 P0）：结论只用于日志与 /arm/write_stats，
    不改变 armed、不拦运动帧、不延迟 cmd_result。判据仍是"begin 之后同时看到
    runmode==3 与 err==0"，但"没看到"只代表"这一轮没读到"，不再等于禁行。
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


# ---- 停止保持确认（0x81 / V3 的 0xA4 到底停没停住） -------------------------
#: `begin` 之后的四种状态：没在跟踪 / 等确认 / 确认停住 / 超时。
HOLD_NONE = "none"
HOLD_PENDING = "pending"
HOLD_STOPPED = "stopped"
HOLD_TIMEOUT = "timeout"


def _finite(v) -> bool:
    """数值且有限（NaN/None/字符串都不算证据）。"""
    return isinstance(v, (int, float)) and math.isfinite(float(v))


class _Hold(object):
    """一台电机的一次停止确认窗口（begin 时整条重置）。"""

    __slots__ = ("state", "begin_t", "deadline", "win_t", "win_angle", "angle",
                 "spd", "frames", "frames_failed", "moved_deg", "reason", "recv_ts")

    def __init__(self, now: float, timeout_s: float):
        self.state = HOLD_PENDING
        self.begin_t = float(now)
        self.deadline = float(now) + float(timeout_s)
        self.win_t = None          # 当前滑动窗口起点（秒）
        self.win_angle = None      # 窗口起点角度
        self.angle = None          # 最近一次反馈角度
        self.spd = None            # 最近一次反馈速度（°/s）
        self.frames = 0            # 这段时间里发过几次停止帧（发送回执）
        self.frames_failed = 0     # 其中入队失败/发送异常的次数
        self.moved_deg = None      # 最近一次结算的窗口位移
        self.reason = ""
        self.recv_ts = None        # 最近一条**角度帧**的到达时刻（去重用，防"没新数据"被当成"没动"）


class StopHoldTracker(object):
    """停止保持确认器 + 失能顺序门槛（纯 Python，无 ROS/设备依赖）。

    为什么需要（2026-11-18 事故 / 日志/2026-11-18_新栈转产方案.md §1）：
      - "0x81 已入队/已发送" ≠ "电机停住"；旧栈靠连发 10 帧兜底，但从未确认结果。
      - 无抱闸的臂上 0x80 会把电机变成自由落体：必须先确认停住，再失能。

    判据只用**新的角度帧**（角度/速度），不用"已入队/已回显"，也不认 0x9A/0x70 心跳
    （心跳只证明总线活着，不证明角度新鲜）：
      - begin 之后用 settle_s 长的滑动窗口比较角度：窗口内 |Δ角度| ≤ eps_deg
        且 |速度| ≤ max_speed_dps（速度缺失时只看角度）→ HOLD_STOPPED；
      - 超过 timeout_s 仍未确认 → HOLD_TIMEOUT（调用方据此报警 + 升级停止）。
    电流**不作**判据：保持力矩下电流可以不为 0（无抱闸），拿它判"停住"会误判。

    线程安全（Lock）。node.py 用：begin / note_frame / observe / poll / snapshot；
    失能顺序用 stopped() 作门槛（先停住，再发 0x80）。
    """

    def __init__(self, timeout_s: float = 1.0, settle_s: float = 0.12,
                 eps_deg: float = 0.30, max_speed_dps: float = 2.0):
        if timeout_s <= 0:
            raise ValueError("timeout_s must be > 0")
        if settle_s <= 0:
            raise ValueError("settle_s must be > 0")
        self.timeout_s = float(timeout_s)
        self.settle_s = float(settle_s)
        self.eps_deg = float(eps_deg)
        self.max_speed_dps = float(max_speed_dps)
        self._lock = threading.Lock()
        self._rec: dict[int, _Hold] = {}

    # ---- 生命周期 -------------------------------------------------------
    def begin(self, mid: int, now: float, angle=None) -> None:
        """开一次停止确认；重复 begin 重新计时（新的 kind=3 取代旧的）。"""
        with self._lock:
            h = _Hold(now, self.timeout_s)
            if _finite(angle):
                h.win_t = float(now)
                h.win_angle = float(angle)
            self._rec[int(mid)] = h

    def cancel(self, mid: int) -> None:
        with self._lock:
            self._rec.pop(int(mid), None)

    def active(self, mid: int) -> bool:
        with self._lock:
            h = self._rec.get(int(mid))
            return h is not None and h.state == HOLD_PENDING

    def state(self, mid: int) -> str:
        with self._lock:
            h = self._rec.get(int(mid))
            return h.state if h is not None else HOLD_NONE

    def reason(self, mid: int) -> str:
        with self._lock:
            h = self._rec.get(int(mid))
            return h.reason if h is not None else ""

    def stopped(self, mid: int) -> bool:
        """失能门槛：只有确认停住才允许发 0x80（无抱闸，失能=自由下落）。"""
        return self.state(mid) == HOLD_STOPPED

    def pending_ids(self) -> list:
        with self._lock:
            return [mid for mid, h in self._rec.items() if h.state == HOLD_PENDING]

    # ---- 发送回执 -------------------------------------------------------
    def note_frame(self, mid: int, ok: bool) -> None:
        """记一帧停止帧的发送结果（入队失败/总线异常都要记，不能只报"发过"）。"""
        with self._lock:
            h = self._rec.get(int(mid))
            if h is None or h.state != HOLD_PENDING:
                return
            h.frames += 1
            if not ok:
                h.frames_failed += 1

    # ---- 反馈观测 -------------------------------------------------------
    def observe(self, mid: int, now: float, angle, spd=None, recv_ts=None) -> str:
        """喂一次反馈（角度/速度）。返回当前状态；缺角度=没有证据，等超时。

        recv_ts：这条角度反馈的采样时刻（node 传角度帧的到达时刻，与 now 同一时钟，
                即 time.monotonic 秒）。
        同一时刻的回包重复喂**不算新证据**——否则"角度帧断了、值停在原处"会被
        误判成"角度没变 = 停住"，然后拿这条假证据去放行 0x80（自由落体）。

        2026-11-18 P2 复盘补的一个洞：recv_ts=None 曾被视为"不去重"直接放行，
        于是同一个旧角度值反复喂也能累出一个"停住"窗口——这与上面的安全承诺
        相反。现在 recv_ts 缺失一律按"这一拍没有新的角度帧"处理，只等超时。
        """
        with self._lock:
            h = self._rec.get(int(mid))
            if h is None:
                return HOLD_NONE
            if h.state != HOLD_PENDING:
                return h.state
            if recv_ts is None:
                # 没有采样时刻就无法证明这是 begin 之后的新帧：不作"停住"证据。
                # node 总是传 0x9C/0x92 的到达时刻，缺失即"这一拍没有新角度帧"。
                return h.state
            if float(recv_ts) < h.begin_t:
                # 这条角度帧采样于 begin 之前：它是"发停止帧之前的状态"，不能拿它
                # 证明"发完之后没动"。正常 50 Hz 的 _tick_hold 会让它自然过期；
                # 这是给"写路径被卡住 ≥settle_s 后才第一次 observe"的兜底。
                return h.state
            if h.recv_ts == recv_ts:
                return h.state              # 没有新的角度帧，不作"停住"证据
            h.recv_ts = recv_ts
            h.spd = float(spd) if _finite(spd) else None
            if not _finite(angle):
                return h.state
            a = float(angle)
            h.angle = a
            if h.win_t is None:
                h.win_t = float(now)
                h.win_angle = a
                return h.state
            if float(now) - h.win_t < self.settle_s:
                return h.state
            drift = abs(a - h.win_angle)
            h.moved_deg = round(drift, 3)
            slow = h.spd is None or abs(h.spd) <= self.max_speed_dps
            if drift <= self.eps_deg and slow:
                h.state = HOLD_STOPPED
                h.reason = (f"{self.settle_s:.2f}s 内位移 {drift:.3f}°(<={self.eps_deg}°)，"
                            + ("速度未知" if h.spd is None
                               else f"速度 {h.spd:+.2f}°/s"))
            else:
                # 还在动：窗口前移，下一段 settle_s 再看
                h.win_t = float(now)
                h.win_angle = a
            return h.state

    # ---- 结算 -----------------------------------------------------------
    def poll(self, mid: int, now: float) -> str:
        with self._lock:
            h = self._rec.get(int(mid))
            if h is None:
                return HOLD_NONE
            if h.state != HOLD_PENDING:
                return h.state
            if float(now) >= h.deadline:
                h.state = HOLD_TIMEOUT
                h.reason = self._timeout_reason(h)
            return h.state

    def _timeout_reason(self, h) -> str:
        head = f"{self.timeout_s:.1f}s 内未确认停住"
        bits = [f"停止帧 {h.frames} 次"
                + (f"（发送失败 {h.frames_failed} 次）" if h.frames_failed else "")]
        if h.angle is None:
            bits.append("无角度反馈")
        else:
            bits.append(f"角度 {h.angle:.2f}°")
            if h.moved_deg is not None:
                bits.append(f"最近窗口位移 {h.moved_deg:.3f}°")
        if h.spd is not None:
            bits.append(f"速度 {h.spd:+.2f}°/s")
        return head + "：" + "，".join(bits)

    # ---- 可观测性 -------------------------------------------------------
    def snapshot(self, now: float, online=None) -> dict:
        """给 /arm/write_stats：逐台状态 + **按真正上线电机**汇总。

        online: 可选的可迭代 motor_id 集合。传了才算 online_* 计数；
        离线电机的等待不算"还没停住"（它连反馈都没有），单独计在 offline_pending。
        """
        with self._lock:
            motors = {}
            for mid, h in self._rec.items():
                motors[str(mid)] = {
                    "state": h.state,
                    "frames": h.frames,
                    "frames_failed": h.frames_failed,
                    "age_ms": round(max(0.0, (float(now) - h.begin_t) * 1000.0), 1),
                    "left_ms": max(0.0, round((h.deadline - float(now)) * 1000.0, 1)),
                    "angle": h.angle,
                    "spd": h.spd,
                    "moved_deg": h.moved_deg,
                    "reason": h.reason,
                }
        states = [v["state"] for v in motors.values()]
        out = {
            "motors": motors,
            "pending": states.count(HOLD_PENDING),
            "stopped": states.count(HOLD_STOPPED),
            "timeout": states.count(HOLD_TIMEOUT),
        }
        if online is not None:
            on = {int(m) for m in online}
            out["online"] = len(on)
            out["online_pending"] = sum(
                1 for mid, v in motors.items()
                if v["state"] == HOLD_PENDING and int(mid) in on)
            out["online_timeout"] = sum(
                1 for mid, v in motors.items()
                if v["state"] == HOLD_TIMEOUT and int(mid) in on)
            out["online_stopped"] = sum(
                1 for mid, v in motors.items()
                if v["state"] == HOLD_STOPPED and int(mid) in on)
            out["offline_pending"] = out["pending"] - out["online_pending"]
        return out
