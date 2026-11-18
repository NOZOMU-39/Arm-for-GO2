"""指令口：优先级队列 + 时限 + 执行侧闩锁（arm_communication 第三窄口）。

设计口径（与 AGENTS §二/§五一致，第 2 段透传接管前先冻结接口）：

- **优先级**：安全帧（0x81 停止保持）永远第一；算法帧第二；遥控/界面第三。
  同级内按提交顺序（FIFO）。
- **时限**：每条指令带 `expires_ns`。过期即丢，不补发、不积压——旧指令比没有指令更危险。
- **一台一条**：同一台只保留"最该发的那条"（优先级高者胜；同级后来者替换），
  避免队列里堆着几拍的旧目标值，一次性把电机甩出去。
- **停止帧独立通道**（2026-11-18 P0，日志/2026-11-18_新栈转产方案.md §1）：
  `kind="stop"` 的停止保持帧不进普通队列，单独一台一条。它**不受 TTL**（50 ms 的
  普通时效会把它静默过期）、**不被 0x80/位置帧顶掉**、永远排在普通指令之前。
  停止帧之后同台的旧位置帧作废（停止后不得补发旧目标），安全级的 0x80 保留，
  等停止帧真的发出去之后再发（失能顺序：先停止，后 0x80）。
  停止帧没有 TTL 就**没有"过期丢弃"这条退路**：发没发、什么时候发，必须由调用方
  用 `stats()["stop_pending"]` 与发送回执盯住，不能当成已生效。
- **用户停止让路（2026-11-18 P3-B）**：界面每条运动前先发 kind=3（preArm），
  停止帧进独立通道后，紧随的用户运动帧会被下面"停止帧还压着"直接判
  `outranked_by_priority_0` 丢掉（`test/test_prearm_order.py` 用真 CommNode
  复现：同一事件循环/相邻 tick 必现）。现在只给**同一台、同为用户来源**的停止与
  运动开一条窄缝：停止帧仍按原顺序先发（重新上力的 0x81 不丢），用户运动只是排到
  它后面，TTL 与"停止帧一出现同台其它帧本拍让路"的语义都不变。安全层/看门狗/
  失能/越限产生的停止没有 `USER_SOURCE` 标记，用户运动照旧一律被拒。
- **执行侧闩锁**：安全层闩锁期间 `submit()` 一律拒绝并计数；安全层自己产出的
  0x81 不经本队列（`SafetySupervisor.stop_frames()` 直接发），这里的停止通道
  供节点按"停止保持"语义（0x81 + V3 的 0xA4 保持帧）使用。
- **同台最小间隔**：`due()` 不返回尚未过 `min_gap` 的指令，把该台留到下一拍；
  间隔由能力档案给出，不在本模块写死。
- 本模块只管"什么时候该发哪条"，**不含任何具体命令字**：`frame` 是调用方拼好的
  8 字节载荷，`kind` 只是给人看的标签。

第 2 段接入时：`runner` 每拍 `port.due()` → 逐条 `dev.send(mid, frame)` → `note_sent()`；
`allow_write` 为空时只记录不发送。第 1 段（当前）不构造本对象。
"""

from __future__ import annotations

import heapq
import threading
import time
from dataclasses import dataclass

# 优先级数值越小越先发
PRIORITY_SAFETY = 0
PRIORITY_ALGORITHM = 10
PRIORITY_REMOTE = 20

#: 停止保持帧的 kind 标签（`CommandPort.submit_ex(kind=STOP_KIND)`）。
#: 用标签而不是命令字来标识通道：本模块不认识 0x81/0xA4，命令字由调用方组。
STOP_KIND = "stop"

#: "用户来源"的 source 标签（node.py 的 /arm/joint_cmd 通道逐帧带这个标签）。
#: 命令口本身不认识界面：它只按调用方给的 source 判断"这条停止/运动是不是用户发的"。
#: 只有同一台的**用户停止**与紧随的**用户运动**才允许让路；安全层、看门狗、
#: 失能序列、越限补停都不带这个标签，照旧拒绝一切插队。
USER_SOURCE = "joint"


@dataclass(frozen=True)
class SubmitResult:
    """入队回执：ok=False 时 reason 说明为什么没进队列（不许静默丢）。"""
    ok: bool
    reason: str = ""

    def __bool__(self) -> bool:
        return self.ok

    def as_dict(self) -> dict:
        return {"ok": self.ok, "reason": self.reason}


class _Item:
    __slots__ = ("priority", "seq", "motor_id", "frame", "expires_ns", "source", "kind",
                 "user_origin")

    def __init__(self, priority: int, seq: int, motor_id: int, frame: bytes,
                 expires_ns: int, source: str, kind: str):
        self.priority = priority
        self.seq = seq
        self.motor_id = motor_id
        self.frame = frame
        self.expires_ns = expires_ns
        self.source = source
        self.kind = kind
        # 只有"用户从 /arm/joint_cmd 发来的"停止/运动才置真（node.py 用 source 标）。
        # 安全层、看门狗、失能序列、越限补停一律为假——它们不得被用户运动让路。
        self.user_origin = source == USER_SOURCE

    def order_key(self):
        return (self.priority, self.seq)


class CommandPort:
    """线程安全（RLock）：ROS 回调线程可 `submit`，总线线程 `due`/`note_sent`。"""

    def __init__(self, min_gap_s: dict[int, float], default_ttl_ms: float = 50.0):
        self._lock = threading.RLock()
        self._gap_s = dict(min_gap_s)
        self._ttl_ns = int(default_ttl_ms * 1e6)
        self._heap: list[tuple[tuple[int, int], _Item]] = []
        self._by_motor: dict[int, tuple[int, int]] = {}
        self._seq = 0
        self._last_tx_ns: dict[int, int] = {}
        self._latched = False
        self._rejected = 0
        self._expired = 0
        self._replaced = 0
        self._sent = 0
        # 可观测性（2026-11-18 写路径复盘）：入队失败/被替换/过期/因暂停被推迟
        # 都必须留下原因，不能只有一句「返回 False」。
        self._outranked = 0        # 队列里的旧指令更急，新指令被丢
        self._deferred_priority = 0  # 因 max_priority 过滤而留在队列里（暂停期间）
        self._drop_reasons: dict[str, int] = {}
        self._recent_drops: list[dict] = []
        # 停止帧独立通道：{motor_id: _Item}，没有 TTL、不被普通指令替换。
        # 2026-11-18：停止保持帧原来和位置帧同队列，50 ms 的 TTL 会把它静默过期，
        # 同优先级的 0x80 又会把它顶掉；事故里的"停止没送到"就是这样发生的。
        self._stops: dict[int, _Item] = {}
        self._stop_handed = 0      # 交给发送侧的次数（≠ 上线，见 note_sent 调用方）
        # 用户运动排到"用户停止帧"后面的次数（P3-B）。这不是丢弃，只是同一拍让停止先走。
        self._queued_behind_stop = 0

    # ---- 状态 -------------------------------------------------------
    @property
    def latched(self) -> bool:
        with self._lock:
            return self._latched

    def latch(self, on: bool = True) -> None:
        with self._lock:
            self._latched = bool(on)

    def stats(self) -> dict:
        with self._lock:
            return {
                # queued 含停止通道：只报普通队列会让"停止帧还压着"看不见。
                "queued": len(self._heap) + len(self._stops),
                "stop_pending": len(self._stops),
                "stop_handed": self._stop_handed,
                "queued_behind_stop": self._queued_behind_stop,
                "sent": self._sent,
                "expired": self._expired,
                "replaced": self._replaced,
                "dropped_outranked": self._outranked,
                "rejected_latched": self._rejected,
                "deferred_priority": self._deferred_priority,
                "drop_reasons": dict(self._drop_reasons),
                "recent_drops": list(self._recent_drops),
            }

    def _note_drop(self, reason: str, item: "_Item | None" = None,
                   now_ns: int | None = None) -> None:
        """记一次丢弃/推迟；调用方必须已持锁。"""
        self._drop_reasons[reason] = self._drop_reasons.get(reason, 0) + 1
        self._recent_drops.append({
            "t_ns": int(time.monotonic_ns() if now_ns is None else now_ns),
            "motor_id": int(item.motor_id) if item is not None else 0,
            "kind": item.kind if item is not None else "",
            "cmd": int(item.frame[0]) if item is not None and item.frame else 0,
            "priority": int(item.priority) if item is not None else -1,
            "reason": reason,
        })
        if len(self._recent_drops) > 32:
            del self._recent_drops[:-32]

    # ---- 提交 -------------------------------------------------------
    def submit(self, motor_id: int, frame: bytes, priority: int = PRIORITY_ALGORITHM,
               ttl_ms: float | None = None, source: str = "", kind: str = "",
               now_ns: int | None = None) -> bool:
        """入队一条指令；兼容旧调用（只要真假）。回执详情走 submit_ex。"""
        return bool(self.submit_ex(motor_id, frame, priority=priority, ttl_ms=ttl_ms,
                                   source=source, kind=kind, now_ns=now_ns))

    def submit_ex(self, motor_id: int, frame: bytes, priority: int = PRIORITY_ALGORITHM,
                  ttl_ms: float | None = None, source: str = "", kind: str = "",
                  now_ns: int | None = None) -> SubmitResult:
        """入队一条指令并返回明确回执（ok + 原因）。闩锁/参数非法一律带原因。"""
        with self._lock:
            if self._latched:
                self._rejected += 1
                self._note_drop("latched", now_ns=now_ns)
                return SubmitResult(False, "latched")
            if motor_id not in self._gap_s:
                self._note_drop("unknown_motor", now_ns=now_ns)
                return SubmitResult(False, "unknown_motor")
            if not frame:
                self._note_drop("empty_frame", now_ns=now_ns)
                return SubmitResult(False, "empty_frame")
            now_ns = time.monotonic_ns() if now_ns is None else now_ns
            ttl = self._ttl_ns if ttl_ms is None else int(ttl_ms * 1e6)
            item = _Item(int(priority), 0, int(motor_id), bytes(frame),
                         now_ns + ttl, source, kind)

            if item.kind == STOP_KIND:
                return self._submit_stop(item, now_ns)
            if item.motor_id in self._stops and item.priority > PRIORITY_SAFETY:
                pending = self._stops[item.motor_id]
                # 界面 preArm：同一台的"用户停止"还没发出去，紧随的"用户新运动"不拒、
                # 不插队——入普通队列，due() 保证停止帧先发、这一拍同台其它帧让路。
                # 停止帧本身不丢（重新上力的 0x81 必须发出），运动帧仍受自己的 TTL。
                # 安全层/看门狗/失能/越限的停止没有 user_origin，照旧直接作废。
                if not (item.user_origin and pending.user_origin):
                    self._replaced += 1
                    self._outranked += 1
                    self._note_drop("outranked_by_stop", item, now_ns)
                    return SubmitResult(False, "outranked_by_priority_0")
                self._queued_behind_stop += 1

            # 一台一条：已有待发指令时按优先级替换（同级后来者胜）
            old = self._by_motor.get(item.motor_id)
            if old is not None:
                old_item = next((it for key, it in self._heap if key == old), None)
                if old_item is not None:
                    if item.priority <= old_item.priority:
                        # 新指令更急（或同级更新）：替换掉队列里的旧指令
                        self._replaced += 1
                        self._note_drop("replaced", old_item, now_ns)
                        self._heap = [(k, it) for k, it in self._heap if k != old]
                        heapq.heapify(self._heap)
                        self._by_motor.pop(item.motor_id, None)
                    else:
                        # 队列里那条更急，新的直接丢掉（记录旧指令是谁，便于复盘）
                        self._replaced += 1
                        self._outranked += 1
                        self._note_drop("outranked", item, now_ns)
                        return SubmitResult(
                            False, f"outranked_by_priority_{old_item.priority}")

            self._seq += 1
            item.seq = self._seq
            key = item.order_key()
            heapq.heappush(self._heap, (key, item))
            self._by_motor[item.motor_id] = key
            return SubmitResult(True, "queued")

    def _submit_stop(self, item: "_Item", now_ns: int) -> SubmitResult:
        """停止帧入独立通道：无 TTL、不被 0x80/普通帧替换、优先于队列发送。

        同台已有停止帧时**新停止帧胜**（V3 的 0xA4 保持帧要跟着最新角度走）。
        队列里同台的低优先级旧帧一并作废（停止之后不得再补发旧位置目标）；
        安全级的 0x80 保留 —— 它必须在停止帧真正发出去之后再发。
        调用方已持锁。
        """
        old = self._stops.get(item.motor_id)
        if old is not None:
            self._replaced += 1
            self._note_drop("stop_replaced", old, now_ns)
        item.priority = PRIORITY_SAFETY
        self._seq += 1
        item.seq = self._seq
        self._stops[item.motor_id] = item
        key = self._by_motor.get(item.motor_id)
        if key is not None:
            old_item = next((it for k, it in self._heap if k == key), None)
            if old_item is not None and old_item.priority > PRIORITY_SAFETY:
                self._replaced += 1
                self._note_drop("superseded_by_stop", old_item, now_ns)
                self._heap = [(k, it) for k, it in self._heap if k != key]
                heapq.heapify(self._heap)
                self._by_motor.pop(item.motor_id, None)
        return SubmitResult(True, "queued_stop")

    # ---- 取到期指令 ---------------------------------------------------
    def due(self, now_ns: int | None = None,
            max_priority: int | None = None) -> list[_Item]:
        """取出此刻允许发送的指令（优先级序），并清掉过期项。

        max_priority 不为 None 时，只放行 priority ≤ 该值的指令（暂停期间只放安全帧），
        其余留在队列里（不丢），并计数 deferred_priority，供上层观察。
        """
        with self._lock:
            now_ns = time.monotonic_ns() if now_ns is None else now_ns
            # 先清过期（TTL 到期即丢，不补发；每一笔都留原因）
            alive: list[tuple[tuple[int, int], _Item]] = []
            for key, it in self._heap:
                if it.expires_ns < now_ns:
                    self._expired += 1
                    self._note_drop("expired", it, now_ns)
                    self._by_motor.pop(it.motor_id, None)
                else:
                    alive.append((key, it))
            if len(alive) != len(self._heap):
                self._heap = alive
                heapq.heapify(self._heap)

            out: list[_Item] = []
            deferred: list[tuple[tuple[int, int], _Item]] = []
            blocked: set[int] = set()

            # 1) 停止帧独立通道优先：这里**不过期**（TTL 不适用于停止帧），
            #    只守同台最小间隔；停止帧一出现，同台其它帧本拍一律让路。
            for mid in sorted(self._stops):
                it = self._stops[mid]
                gap_ns = int(self._gap_s.get(int(mid), 0.0) * 1e9)
                last = self._last_tx_ns.get(int(mid))
                if last is not None and now_ns - last < gap_ns:
                    blocked.add(int(mid))          # 间隔未到：本拍不发给台任何帧
                    continue
                del self._stops[int(mid)]
                out.append(it)
                self._stop_handed += 1
                blocked.add(int(mid))

            # 2) 普通队列：停止帧压着的台 / 本拍已经发过的台整体推迟到下一拍。
            while self._heap:
                key, it = heapq.heappop(self._heap)
                if max_priority is not None and it.priority > max_priority:
                    # 暂停期间普通指令不丢，只是暂时不发；恢复后照常到期或过期。
                    self._deferred_priority += 1
                    deferred.append((key, it))
                    continue
                if it.motor_id in blocked:
                    deferred.append((key, it))
                    continue
                gap_ns = int(self._gap_s.get(it.motor_id, 0.0) * 1e9)
                last = self._last_tx_ns.get(it.motor_id)
                if last is not None and now_ns - last < gap_ns:
                    deferred.append((key, it))   # 还没到这台的最小间隔，留到下一拍
                    continue
                out.append(it)
                self._by_motor.pop(it.motor_id, None)
                blocked.add(it.motor_id)
            for key, it in deferred:
                heapq.heappush(self._heap, (key, it))
            return out

    def note_sent(self, motor_id: int, now_ns: int | None = None) -> None:
        with self._lock:
            self._last_tx_ns[int(motor_id)] = time.monotonic_ns() if now_ns is None else now_ns
            self._sent += 1

    def clear(self) -> None:
        with self._lock:
            self._heap.clear()
            self._by_motor.clear()
            self._stops.clear()