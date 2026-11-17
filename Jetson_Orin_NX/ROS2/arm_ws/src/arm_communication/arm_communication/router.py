# -*- coding: utf-8 -*-
"""负载分配：只做「哪台设备放哪条总线」的均衡，不知道任何命令字。

探针本身属于设备协议，已移到 `arm_protocol.motor`；本模块只消费它给出的
`reach`（{设备: 可达总线集合}）。用户红线：不得把设备与 USB-CAN 写死对应；
配置里也不存总线绑定。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from arm_protocol.capability import CapabilityBook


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
