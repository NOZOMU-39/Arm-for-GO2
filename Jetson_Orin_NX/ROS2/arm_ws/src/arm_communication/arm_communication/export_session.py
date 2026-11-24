# -*- coding: utf-8 -*-
"""把一次 session 导出成「程序 / 论文 / 画图」都好用的格式（2026-11-15 用户要求）。

输入：一个 session 目录（`motors.bin` + `session.json` + 可选 `imu/`）
输出：`<session>/export/` 下

    motor_<id>.csv      每台电机一个文件（只给这次录了的台）：t_rel_s, t_ns, motor_id, deg, vel_dps, current_a, angle_src, cmd
    motors_frames.csv   总线原始帧（审计/回放）：t_rel_s, can_id, motor_id, cmd, dir, data_hex
                        **默认不写**（原始帧已在 motors.bin 里，逐条 dump 只对回放/审计有用，
                        需要时加 --frames；2026-11-24 用户反馈它属于多余产物）
    imu_<role>.csv      IMU 两路（若录制里有）：t_rel_s, ax..az, gx..gy, qw..qz, status, temp
    manifest.json       计数、时长、逐台逐命令的帧间隔统计（median/p95/max）
    motors_states.npz   NumPy 打包（t/motor_id/deg/vel/cur），画图直接 np.load

设计口径：
  - **不重采样、不插值**：每行就是一次真实到达，时间用 CLOCK_MONOTONIC 差；
  - 角度/速度/电流是**显示语义**（输出轴、含零点/方向），复用 `arm_controller.state`
    的唯一换算源（V3 双轨、V4 加 E4），不在导出器里另写一套；
  - 原始帧另存一份，解析口径变了也能重算。
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import sys
from pathlib import Path

RECORD = struct.Struct("<QIBB8s")
RECORD_SIZE = 22
IMU_RECORD = struct.Struct("<QII3f3f4fHb5x")
IMU_SIZE = 64


def _load_registry(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _motor_cfg(registry: list[dict]) -> dict[int, dict]:
    return {int(e["id"]): e for e in registry}


def export_motors(session: Path, registry: list[dict], frames: bool = False) -> dict:
    """解 motors.bin：长表状态（+ 需要时原始帧）。返回统计。"""
    from arm_controller.state import MotorView, update_from_parse
    from arm_controller.track import V3Tracks
    from arm_protocol.parse import parse_reply

    reg = _motor_cfg(registry)
    proto = {mid: e.get("proto", "V44") for mid, e in reg.items()}
    tracks = V3Tracks()
    views = {mid: MotorView(mid) for mid in reg}

    raw_path = session / "motors.bin"
    if not raw_path.is_file():
        raise SystemExit(f"没有 {raw_path}")
    blob = raw_path.read_bytes()
    if blob[:8] != b"ARMREC01":
        raise SystemExit("motors.bin 头不对（不是 ARMREC01）")
    body = blob[12:]
    n = len(body) // RECORD_SIZE
    if len(body) % RECORD_SIZE:
        print(f"警告：尾部有 {len(body) % RECORD_SIZE} 字节残片，已忽略", file=sys.stderr)

    t0 = None
    # 先扫一遍找最小时间戳，让 t_rel_s 从 0 开始
    for i in range(n):
        t_ns = RECORD.unpack_from(body, i * RECORD_SIZE)[0]
        t0 = t_ns if t0 is None else min(t0, t_ns)
    t0 = t0 or 0

    frames_f = (open(session / "export" / "motors_frames.csv", "w", encoding="utf-8", newline="")
                if frames else None)
    rows_by_mid: dict[int, list[tuple]] = {}
    if frames_f:
        frames_f.write("t_rel_s,t_ns,can_id,motor_id,cmd,dir,data_hex\n")

    gaps: dict[tuple[int, int], list[float]] = {}
    last_t: dict[tuple[int, int], int] = {}
    counts = {"rx": 0, "tx": 0}
    state_rows = 0

    import time as _time
    for i in range(n):
        t_ns, can_id, dlc, flags, data = RECORD.unpack_from(body, i * RECORD_SIZE)
        tx = bool(flags & 1)
        counts["tx" if tx else "rx"] += 1
        if 0x140 <= can_id <= 0x15F:
            mid = can_id - 0x140
        elif 0x240 <= can_id <= 0x25F:
            mid = can_id - 0x240
        else:
            mid = 0
        cmd = data[0] if dlc else 0
        if frames_f:
            frames_f.write(f"{(t_ns - t0) / 1e9:.6f},{t_ns},{can_id},{mid},{cmd},"
                           f"{'tx' if tx else 'rx'},{data[:dlc].hex()}\n")
        if mid and not tx:
            key = (mid, cmd)
            prev = last_t.get(key)
            if prev is not None:
                gaps.setdefault(key, []).append((t_ns - prev) / 1e6)
            last_t[key] = t_ns
        m = reg.get(mid)
        if not m or tx or mid == 0:
            continue
        parsed = parse_reply(proto.get(mid, "V44"), can_id, data, m)
        if not parsed:
            continue
        update_from_parse(m, views[mid], parsed, tracks, _time.time())
        v = views[mid]
        if v.last_angle is None:
            continue
        vel = v.last_spd if v.last_spd is not None else 0.0
        cur = v.last_iq if v.last_iq is not None else 0.0
        rows_by_mid.setdefault(mid, []).append(
            (t_ns, mid, v.last_angle, vel, cur, v.angle_src, cmd))
        state_rows += 1

    if frames_f:
        frames_f.close()

    # 一设备一文件：只有这次真的解出状态的台才有 CSV（没录/没数据的台不产生空文件）
    # 旧长表（motors_states.csv/.npz）在这里清掉，免得新旧两种产物同时躺在 export/ 里
    for stale in ("motors_states.csv", "motors_states.npz"):
        p = session / "export" / stale
        if p.is_file():
            p.unlink()
    motor_files = []
    for mid in sorted(rows_by_mid):
        path = session / "export" / f"motor_{mid}.csv"
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write("t_rel_s,t_ns,motor_id,deg,vel_dps,current_a,angle_src,cmd\n")
            for t_ns, m_id, deg, vel, cur, src, cmd in rows_by_mid[mid]:
                fh.write(f"{(t_ns - t0) / 1e9:.6f},{t_ns},{m_id},{deg:.4f},"
                         f"{vel:.4f},{cur:.4f},{src},{cmd}\n")
        motor_files.append(path.name)

    def _p95(xs: list[float]) -> float:
        if not xs:
            return 0.0
        ys = sorted(xs)
        return ys[min(len(ys) - 1, int(round(0.95 * (len(ys) - 1))))]

    gap_stats = {
        f"{mid}:{cmd:#04x}": {
            "n": len(xs),
            "median_ms": round(sorted(xs)[len(xs) // 2], 3) if xs else 0.0,
            "p95_ms": round(_p95(xs), 3),
            "max_ms": round(max(xs), 3) if xs else 0.0,
        }
        for (mid, cmd), xs in sorted(gaps.items())
    }
    return {"records": n, "tx": counts["tx"], "rx": counts["rx"],
            "state_rows": state_rows, "files": motor_files,
            "duration_s": round((max(last_t.values()) - t0) / 1e9, 3)
            if last_t else 0.0, "gaps": gap_stats}


def export_imu(session: Path) -> dict:
    imu_root = session / "imu"
    out = {}
    if not imu_root.is_dir():
        return out
    (session / "export").mkdir(exist_ok=True)
    for d in sorted(p for p in imu_root.iterdir() if p.is_dir()):
        meta_p = d / "meta.json"
        meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.is_file() else {}
        for role_file in sorted(d.glob("*.bin")):
            role = role_file.stem
            blob = role_file.read_bytes()
            n = len(blob) // IMU_SIZE
            if not n:
                continue
            rows = [IMU_RECORD.unpack_from(blob, i * IMU_SIZE) for i in range(n)]
            t0 = min(r[0] for r in rows)
            path = session / "export" / f"imu_{role}.csv"
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write("t_rel_s,t_ns,seq,ax,ay,az,gx,gy,gz,qw,qx,qy,qz,status,temp\n")
                for r in rows:
                    t_ns, seq, _t_sys, ax, ay, az, gx, gy, gz, qw, qx, qy, qz, status, temp = r
                    f.write(f"{(t_ns - t0) / 1e9:.6f},{t_ns},{seq},{ax:.5f},{ay:.5f},{az:.5f},"
                            f"{gx:.4f},{gy:.4f},{gz:.4f},{qw:.5f},{qx:.5f},{qy:.5f},{qz:.5f},"
                            f"{status},{temp}\n")
            out[role] = {"records": n, "duration_s": round((max(r[0] for r in rows) - t0) / 1e9, 3),
                         "file": str(path), "meta": meta.get("schema", "")}
    return out


def export_npz(session: Path) -> list[str]:
    """每台电机一个 npz（与 motor_<id>.csv 一一对应），画图时一行 np.load 就能用。"""
    try:
        import numpy as np
    except Exception:
        return []
    made = []
    for csv_path in sorted((session / "export").glob("motor_*.csv")):
        t, deg, vel, cur = [], [], [], []
        try:
            with open(csv_path, encoding="utf-8") as f:
                next(f)
                for line in f:
                    a = line.rstrip("\n").split(",")
                    if len(a) < 8:
                        continue
                    t.append(float(a[0]))
                    deg.append(float(a[3]))
                    vel.append(float(a[4]))
                    cur.append(float(a[5]))
        except OSError:
            continue
        if not t:
            continue
        out = csv_path.with_suffix(".npz")
        np.savez_compressed(out, t_s=np.asarray(t, dtype=np.float64),
                            deg=np.asarray(deg, dtype=np.float32),
                            vel_dps=np.asarray(vel, dtype=np.float32),
                            current_a=np.asarray(cur, dtype=np.float32))
        made.append(out.name)
    return made


def export_session(session: str | Path, registry_path: str, npz: bool = True,
                   frames: bool = False) -> dict:
    session = Path(session).expanduser()
    if not session.is_dir():
        raise SystemExit(f"session 目录不存在：{session}")
    (session / "export").mkdir(exist_ok=True)
    registry = _load_registry(registry_path)
    summary = {"session": str(session), "motors": export_motors(session, registry, frames=frames)}
    imu = export_imu(session)
    if imu:
        summary["imu"] = imu
    if npz:
        made = export_npz(session)
        if made:
            summary["npz"] = made
    (session / "export" / "manifest.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="把一次 session 导出成 CSV/NPZ")
    ap.add_argument("session", help="session 目录，例如 ~/arm_sessions/2026-11-15T14-42-22_imu_merge")
    ap.add_argument("--registry", default="~/ROS2/arm_ws/config/registry.json")
    ap.add_argument("--no-npz", action="store_true")
    ap.add_argument("--frames", action="store_true", help="额外导出 motors_frames.csv（原始帧逐条 dump）")
    args = ap.parse_args(argv)
    summary = export_session(args.session, os.path.expanduser(args.registry),
                             npz=not args.no_npz, frames=args.frames)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
