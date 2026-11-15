# -*- coding: utf-8 -*-
"""回放节点（D 段）：把录制的原始帧喂给算法，验证 `step()` 不动真机也能跑。

用途：后续算法 AI 在没有机械臂的机器上就能开发和回归——同一份 session，
重放出同样的状态序列与同样的调用节奏。

用法::

    python3 -m arm_controller.replay --session ~/arm_sessions/<名> \
        --registry ~/ROS2/arm_ws/config/registry.json --dt 0.01

输出：调用步数、平均 dt、算法返回的指令条数（透传算法在无指令口时应为 0）。
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

from arm_protocol.parse import parse_reply

from .algorithm import Algorithm, Passthrough
from .state import MotorView, update_from_parse
from .track import V3Tracks

RECORD = struct.Struct("<QIBB8s")


def _load_registry(path: Path) -> dict[int, dict]:
    return {int(e["id"]): e for e in json.loads(path.read_text(encoding="utf-8"))}


def replay(session: Path, cfg: dict[int, dict], algo: Algorithm, dt_s: float,
           limit_s: float | None = None) -> dict:
    blob = (session / "motors.bin").read_bytes()
    if blob[:8] != b"ARMREC01":
        raise SystemExit("motors.bin 头不对")
    body = blob[12:]
    tracks = V3Tracks()
    views = {mid: MotorView(mid) for mid in cfg}
    steps = 0
    cmds = 0
    t0 = None
    next_step = 0.0
    import time as _time
    for i in range(len(body) // 22):
        t_ns, can_id, dlc, flags, data = RECORD.unpack_from(body, i * 22)
        if flags & 1:
            continue
        if 0x140 <= can_id <= 0x15F:
            mid = can_id - 0x140
        elif 0x240 <= can_id <= 0x25F:
            mid = can_id - 0x240
        else:
            continue
        m = cfg.get(mid)
        if not m:
            continue
        t0 = t_ns if t0 is None else t0
        if limit_s is not None and (t_ns - t0) / 1e9 > limit_s:
            break
        pr = parse_reply(m.get("proto", "V44"), can_id, data, m)
        if not pr:
            continue
        update_from_parse(m, views[mid], pr, tracks, _time.time())
        elapsed = (t_ns - t0) / 1e9
        while elapsed >= next_step:
            snap = {k: {"deg": v.last_angle, "vel_dps": v.last_spd,
                        "current_a": v.last_iq, "angle_src": v.angle_src}
                    for k, v in views.items() if v.last_angle is not None}
            cmds += len(algo.step(snap, dt_s))
            steps += 1
            next_step += dt_s
    return {"steps": steps, "commands": cmds, "duration_s": round(next_step, 3)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="回放 session 喂算法")
    ap.add_argument("session")
    ap.add_argument("--registry", default="~/ROS2/arm_ws/config/registry.json")
    ap.add_argument("--dt", type=float, default=0.01, help="算法调用节奏（秒）")
    ap.add_argument("--limit", type=float, default=None, help="只回放前 N 秒")
    ap.add_argument("--algo", default="passthrough")
    args = ap.parse_args(argv)
    cfg = _load_registry(Path(args.registry).expanduser())
    algo: Algorithm = Passthrough() if args.algo == "passthrough" else Algorithm()
    out = replay(Path(args.session).expanduser(), cfg, algo, args.dt, args.limit)
    out["algorithm"] = algo.name
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
