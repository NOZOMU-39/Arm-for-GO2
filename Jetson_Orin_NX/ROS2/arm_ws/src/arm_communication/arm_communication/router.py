# -*- coding: utf-8 -*-
"""发现与分配：这台电机在哪条总线上，由探测结果决定。

两步：
1. `probe()`：对每条总线上的每个电机 ID 发一帧只读查询（0x92），谁回话就说明它在哪；
2. `assign()`：在「可达」约束下做负载均衡——某台电机若在多条总线上都能回话
   （多条 USB-CAN 并到同一段 CAN），就把它的轮询压到当前更空闲的那条；
   只在一处回话的，就落在那一处。

用户红线（2026-11-17）：不得把电机与 USB-CAN 写死对应；配置里也不存总线绑定。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from .bus import BusPool
from .capability import CapabilityBook

QUERY_ID = 0x140          # 发送基址（与探针一致）
PROBE_CMD = 0x92


def _reply_motor(can_id: int) -> int | None:
    if 0x140 <= can_id <= 0x15F:
        return can_id - 0x140
    if 0x240 <= can_id <= 0x25F:
        return can_id - 0x240
    return None


def probe_ex(pool: BusPool, motor_ids: list[int], per_gap_s: float = 0.0025,
             settle_s: float = 0.04) -> tuple[dict[int, set[str]], dict[int, str]]:
    """返回 ({motor_id: {bus_path, ...}}, {motor_id: proto})。

    探测本身只发 0x92，不发任何写帧。盲扫时 `motor_ids` 可以包含 1–32 里没入册的 ID；
    回复必须是以 0x92 为首字节、至少 4 字节的帧，才认作「这台在总线上」。
    """
    reach: dict[int, set[str]] = {m: set() for m in motor_ids}
    protos: dict[int, str] = {}
    for bus in pool.paths():
        for mid in motor_ids:
            try:
                pool.send(bus, QUERY_ID + mid, bytes([PROBE_CMD, 0, 0, 0, 0, 0, 0, 0]))
            except Exception:
                break
            time.sleep(per_gap_s)
        t_end = time.monotonic() + settle_s
        while time.monotonic() < t_end:
            for bus2, cid, data, _t in pool.collect(timeout=0.005):
                m = _reply_motor(cid)
                if m is None or not data or data[0] != PROBE_CMD or len(data) < 4:
                    continue
                reach.setdefault(m, set()).add(bus2)
                if 0x140 <= cid <= 0x15F:
                    protos[m] = "V3"
                elif 0x240 <= cid <= 0x25F:
                    protos[m] = "V44"
    return reach, protos


def probe(pool: BusPool, motor_ids: list[int], per_gap_s: float = 0.0025,
          settle_s: float = 0.04) -> dict[int, set[str]]:
    """兼容旧调用：只要 {motor_id: {bus_path, ...}}。"""
    return probe_ex(pool, motor_ids, per_gap_s, settle_s)[0]


@dataclass
class Assignment:
    mapping: dict[int, str] = field(default_factory=dict)      # motor -> bus
    unmapped: list[int] = field(default_factory=list)
    load_hz: dict[str, float] = field(default_factory=dict)    # bus -> 已分配需求
    reach: dict[int, set[str]] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "mapping": {str(k): v for k, v in sorted(self.mapping.items())},
            "unmapped": self.unmapped,
            "load_hz": {k: round(v, 1) for k, v in sorted(self.load_hz.items())},
            "reach": {str(k): sorted(v) for k, v in sorted(self.reach.items())},
        }


def assign(book: CapabilityBook, reach: dict[int, set[str]],
           prev: dict[int, str] | None = None,
           capacity_hz: float = 3000.0) -> Assignment:
    """贪心均衡：需求大的先落位，尽量压到当前占用率最低的可达总线。

    `prev` 是上一次的分配，用来抑制抖动：只要旧总线仍在可达集合里，
    且不比重载更划算，就保持不动。
    """
    prev = prev or {}
    load: dict[str, float] = {}
    out = Assignment(reach={m: set(v) for m, v in reach.items()})
    order = sorted(book.motors, key=lambda m: -m.requested_hz())
    for m in order:
        cands = sorted(reach.get(m.motor_id, set()))
        if not cands:
            out.unmapped.append(m.motor_id)
            continue
        for b in cands:
            load.setdefault(b, 0.0)
        keep = prev.get(m.motor_id)
        best = min(cands, key=lambda b: load[b])
        if keep in cands and load[keep] <= load[best] + capacity_hz * 0.25:
            best = keep
        out.mapping[m.motor_id] = best
        load[best] += m.requested_hz()
    out.load_hz = load
    return out
