#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话体检：只报客观事实，不下 PASS/WARN 判决。

用法：
    python check_session.py <会话目录>            # 打一份事实清单
    python check_session.py <会话目录> --json r.json

输入 = 界面「下载」下来的那个目录（含 channels.json / motors.bin / imu/ / export/）。

报什么（判断权在你，脚本只摆事实）：
  - 每个文件的 sha256；若目录里有下载时写的 manifest.json，逐项比对本地/远端
  - channels.json 声明的记录长度与条数 <-> 实际文件长度与条数
  - 电机帧：t_ns 单调性、间隔 p50/p95/p99/max 及出现位置、can_id 计数、tx/rx 计数
  - IMU 帧：t_rx_ns 单调性与回退次数、间隔统计、每轴 min/max/mean/std、status/temp 分布
  - export/ 下 CSV 的行数

不写死设备参数：记录长度一律从 channels.json 的 record_size 读（没有再退回 format 串），
IMU 字段名与结构一律从 meta.json 的 fmt/fields 读。电机原始帧容器只有 format 串以
ARMREC01 开头时才按 recorder.py 的容器契约解；别的格式只报文件级事实，不猜。
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    import numpy as np
except ImportError:  # 没有 numpy 也能跑，只是统计量改用纯 Python
    np = None

# recorder.py 的容器契约（不是设备协议）：<QIBB8s = t_ns, can_id, dlc, flags(bit0=tx), data[8]
MOTOR_CONTAINER = struct.Struct("<QIBB8s")
MOTOR_FORMAT_PREFIX = "ARMREC01"


def sha256_file(path: Path, chunk: int = 4 * 1024 * 1024) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(chunk), b""):
            h.update(blk)
    return h.hexdigest()


def load_json(path: Path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def percentile(values, q):
    """分位数（线性插值），返回 None 表示没有数据。"""
    if not values:
        return None
    if np is not None:
        return float(np.percentile(np.asarray(values, dtype=np.float64), q))
    xs = sorted(values)
    if len(xs) == 1:
        return float(xs[0])
    pos = (len(xs) - 1) * q / 100.0
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    return float(xs[lo] + (xs[hi] - xs[lo]) * (pos - lo))


def mean_std(values):
    if not values:
        return None, None
    if np is not None:
        a = np.asarray(values, dtype=np.float64)
        return float(a.mean()), float(a.std(ddof=0))
    m = sum(values) / len(values)
    var = sum((x - m) ** 2 for x in values) / len(values)
    return m, var ** 0.5


def gaps_stats(times_ns):
    """相邻时间戳间隔（ms）：p50/p95/p99/max 与 max 出现位置（0 基）。"""
    if len(times_ns) < 2:
        return {"n": max(0, len(times_ns) - 1), "p50": None, "p95": None,
                "p99": None, "max": None, "max_at": None, "backward": 0}
    diffs = [times_ns[i + 1] - times_ns[i] for i in range(len(times_ns) - 1)]
    backward = sum(1 for d in diffs if d < 0)
    ms = [d / 1e6 for d in diffs]
    imax = max(range(len(ms)), key=lambda i: ms[i])
    return {
        "n": len(ms),
        "p50": percentile(ms, 50), "p95": percentile(ms, 95),
        "p99": percentile(ms, 99), "max": ms[imax], "max_at": imax,
        "backward": backward,
        "total_s": (times_ns[-1] - times_ns[0]) / 1e9,
    }


def file_facts(session: Path):
    manifest = load_json(session / "manifest.json") or {}
    want = {}
    for item in (manifest.get("files") or []):
        name = str(item.get("name") or "")
        if name:
            want[name] = item
    rows = []
    for path in sorted(p for p in session.rglob("*") if p.is_file()):
        rel = path.relative_to(session).as_posix()
        try:
            size = path.stat().st_size
            digest = sha256_file(path)
        except OSError as exc:
            rows.append({"name": rel, "error": str(exc)})
            continue
        row = {"name": rel, "size": int(size), "sha256": digest}
        item = want.get(rel)
        if item:
            row["remote_sha256"] = item.get("sha256_remote")
            row["match"] = (digest == item.get("sha256_remote"))
        rows.append(row)
    return rows, manifest


def motor_facts(blob: bytes, declared_size: int | None, declared_records: int | None,
                mid: int | None = None):
    """电机原始帧：只解容器头，不算角度（角度是设备协议，导出器负责）。

    mid 给了就只统计这一台的帧（命令 0x140+mid / 回复 0x240+mid），
    否则统计整个容器的——**不同电机不能共用一份统计**，否则四台看起来一模一样。
    """
    out = {"container_ok": blob[:8] == MOTOR_FORMAT_PREFIX.encode(),
           "declared_record_size": declared_size, "declared_records": declared_records}
    if not out["container_ok"]:
        out["note"] = "format 不是 ARMREC01，未按容器解析"
        return out
    header = 12  # b"ARMREC01"(8) + version u32(4)
    body = blob[header:]
    size = MOTOR_CONTAINER.size
    n = len(body) // size
    out["record_size"] = size
    out["records"] = n
    out["tail_bytes"] = len(body) % size
    times = []
    can_ids = {}
    total = {"rx": 0, "tx": 0}
    mine = {"rx": 0, "tx": 0}
    scope = (0x140 + mid, 0x240 + mid) if mid is not None else None
    for i in range(n):
        t_ns, can_id, _dlc, flags, _data = MOTOR_CONTAINER.unpack_from(body, i * size)
        key = "tx" if flags & 1 else "rx"
        total[key] += 1
        slot = can_ids.setdefault("0x%03X" % can_id, {"tx": 0, "rx": 0})
        slot[key] += 1
        if scope is not None and can_id not in scope:
            continue
        mine[key] += 1
        times.append(t_ns)
    out["frames"] = total
    out["can_ids"] = {k: can_ids[k] for k in sorted(can_ids)}
    if scope is not None:
        # 这一台自己有哪几路 can_id（命令/回复未必同名：V3 老电机的回复可能和命令同 ID）
        out["scope"] = "、".join(sorted({k for k, v in can_ids.items() if v["tx"] or v["rx"]}
                                        & {"0x%03X" % c for c in scope})) or "无"
        out["scope_frames"] = mine
    out["time"] = gaps_stats(times)
    return out


def imu_facts(blob: bytes, meta: dict):
    """IMU 原始帧：字段名、结构、记录长度全部来自 meta.json（自描述）。"""
    fmt = str(meta.get("fmt") or "")
    fields = list(meta.get("fields") or [])
    size = int(meta.get("record_size") or 0)
    out = {"fmt": fmt, "record_size": size, "declared_records": None}
    if not fmt or not fields or size <= 0:
        out["note"] = "meta.json 缺 fmt/fields/record_size，未解析"
        return out
    try:
        st = struct.Struct(fmt)
    except struct.error as exc:
        out["note"] = "struct 格式非法：%s" % exc
        return out
    if st.size != size or len(fields) != len(st.unpack(b"\x00" * size)):
        out["note"] = "fmt 与 record_size/fields 对不上，未解析"
        return out
    n = len(blob) // size
    out["records"] = n
    out["tail_bytes"] = len(blob) % size
    rows = [st.unpack_from(blob, i * size) for i in range(n)]
    idx = {name: i for i, name in enumerate(fields)}
    times = [r[idx["t_rx_ns"]] for r in rows] if "t_rx_ns" in idx else []
    if times:
        out["time"] = gaps_stats(times)
    axis_stats = {}
    for name in fields:
        if name in ("t_rx_ns", "seq", "t_sys_ms", "status", "temp"):
            continue
        vals = [r[idx[name]] for r in rows]
        m, s = mean_std(vals)
        axis_stats[name] = {"min": min(vals), "max": max(vals), "mean": m, "std": s}
    if axis_stats:
        out["axes"] = axis_stats
    if "status" in idx:
        hist = {}
        for r in rows:
            hist[r[idx["status"]]] = hist.get(r[idx["status"]], 0) + 1
        out["status"] = {str(k): v for k, v in sorted(hist.items())}
    if "temp" in idx:
        temps = [r[idx["temp"]] for r in rows]
        out["temp"] = {"min": min(temps), "max": max(temps)}
    return out


def collect(session: Path) -> dict:
    channels = load_json(session / "channels.json")
    report = {
        "session_dir": str(session),
        "channels": channels,
        "session_meta": load_json(session / "session.json"),
    }
    files, manifest = file_facts(session)
    report["files"] = files
    report["manifest"] = {
        "present": bool(manifest),
        "all_match": manifest.get("all_match"),
        "export_ok": (manifest.get("export") or {}).get("ok"),
    }
    declared = (channels or {}).get("files") or {}
    streams = []
    for st in (channels or {}).get("streams") or []:
        rel = str(st.get("file") or "")
        path = session / rel
        item = {"kind": st.get("kind"), "id": st.get("id"), "file": rel,
                "params": st.get("params") or [], "record_size": st.get("record_size")}
        decl = declared.get(rel) or {}
        if not path.is_file():
            item["note"] = "文件不存在"
            streams.append(item)
            continue
        blob = path.read_bytes()
        if st.get("kind") == "motor":
            try:
                mid = int(st.get("id"))
            except (TypeError, ValueError):
                mid = None
            item["facts"] = motor_facts(blob, decl.get("record_size") or st.get("record_size"),
                                        decl.get("records"), mid=mid)
        else:
            meta = load_json(path.parent / "meta.json") or {}
            facts = imu_facts(blob, meta)
            facts["declared_records"] = decl.get("records")
            item["facts"] = facts
        streams.append(item)
    if not streams:
        # 2026-11-24：没有 channels.json（清单缺失/旧会话）不能就此不分析——那会让最该核对的
        # 原始帧反而没有报告（13:43 那次 IMU 未录且清单没写出来就是这种）。这里按磁盘实际
        # 文件回退：电机按容器头自解析、IMU 按各自 meta.json 的 fmt/record_size 解析，
        # 仍然不写死任何设备常量。
        motor_bin = session / "motors.bin"
        if motor_bin.is_file():
            streams.append({"kind": "motor", "id": "（未列清单）", "file": "motors.bin",
                            "params": [], "record_size": None,
                            "facts": motor_facts(motor_bin.read_bytes(), None, None)})
        imu_root = session / "imu"
        if imu_root.is_dir():
            for sub in sorted(p for p in imu_root.iterdir() if p.is_dir()):
                meta = load_json(sub / "meta.json") or {}
                for binf in sorted(sub.glob("*.bin")):
                    rel = str(binf.relative_to(session)).replace("\\", "/")
                    streams.append({"kind": "imu", "id": binf.stem, "file": rel,
                                    "params": [], "record_size": meta.get("record_size"),
                                    "facts": imu_facts(binf.read_bytes(), meta)})
    report["streams"] = streams
    export_dir = session / "export"
    if export_dir.is_dir():
        rows = {}
        for csv in sorted(export_dir.glob("*.csv")):
            try:
                with open(csv, "r", encoding="utf-8") as fh:
                    rows[csv.name] = max(0, sum(1 for _ in fh) - 1)
            except OSError:
                rows[csv.name] = None
        report["export"] = rows
    return report


def fmt_num(x, nd=3):
    return "—" if x is None else ("%.*f" % (nd, x))


def print_report(rep: dict) -> None:
    print("== 会话 %s ==" % Path(rep["session_dir"]).name)
    print("目录：%s" % rep["session_dir"])
    ch = rep.get("channels") or {}
    print("channels.json：schema=%s · 流数=%d" % (ch.get("schema") or "（缺）", len(ch.get("streams") or [])))
    man = rep.get("manifest") or {}
    if man.get("present"):
        print("manifest.json：逐文件 sha256 all_match=%s · Jetson 导出 ok=%s"
              % (man.get("all_match"), man.get("export_ok")))
    else:
        print("manifest.json：没有（这个目录不是从界面下载来的，跳过 sha256 比对）")

    print("\n-- 文件 --")
    for row in rep.get("files") or []:
        if row.get("error"):
            print("  %-44s 读取失败：%s" % (row.get("name"), row["error"]))
            continue
        tail = ""
        if "match" in row:
            tail = "  manifest=%s" % ("一致" if row["match"] else "不一致")
        print("  %-44s %10d B  sha256=%s%s"
              % (row.get("name"), row.get("size") or 0, (row.get("sha256") or "")[:16], tail))

    motor_can_shown = False
    for st in rep.get("streams") or []:
        f = st.get("facts") or {}
        print("\n-- %s %s（%s）--" % (st.get("kind"), st.get("id"), st.get("file")))
        if st.get("note"):
            print("  %s" % st["note"])
            continue
        if st.get("kind") == "motor":
            if not f.get("container_ok"):
                print("  %s" % (f.get("note") or "容器头不对"))
                continue
            print("  记录长度 %s B（清单声明 %s）· 实际条数 %d（声明 %s）· 尾部残片 %d B"
                  % (f.get("record_size"), fmt_num(f.get("declared_record_size"), 0),
                     f.get("records") or 0, fmt_num(f.get("declared_records"), 0),
                     f.get("tail_bytes") or 0))
            if not motor_can_shown:
                print("  can_id（含 tx/rx 分列，整个 motors.bin）：%s"
                      % json.dumps(f.get("can_ids") or {}, ensure_ascii=False))
                motor_can_shown = True
            sc = f.get("scope_frames")
            if sc is not None:
                print("  本台 can_id %s · 帧数 %d（rx %s / tx %s）"
                      % (f.get("scope"), sc.get("rx", 0) + sc.get("tx", 0), sc.get("rx"), sc.get("tx")))
            else:
                print("  rx/tx：%s / %s" % ((f.get("frames") or {}).get("rx"),
                                            (f.get("frames") or {}).get("tx")))
            t = f.get("time") or {}
            print("  时间：跨度 %s s · 间隔 p50=%s p95=%s p99=%s max=%s ms（max 在第 %s 条）· 回退 %s 次"
                  % (fmt_num(t.get("total_s")), fmt_num(t.get("p50")), fmt_num(t.get("p95")),
                     fmt_num(t.get("p99")), fmt_num(t.get("max")), fmt_num(t.get("max_at"), 0),
                     fmt_num(t.get("backward"), 0)))
        else:
            print("  format=%s · 记录长度 %s B · 实际条数 %s（声明 %s）· 尾部残片 %s B"
                  % (f.get("fmt"), f.get("record_size"), f.get("records"),
                     fmt_num(f.get("declared_records"), 0), f.get("tail_bytes")))
            t = f.get("time") or {}
            if t:
                print("  时间：跨度 %s s · 间隔 p50=%s p95=%s p99=%s max=%s ms（max 在第 %s 条）· 回退 %s 次"
                      % (fmt_num(t.get("total_s")), fmt_num(t.get("p50")), fmt_num(t.get("p95")),
                         fmt_num(t.get("p99")), fmt_num(t.get("max")), fmt_num(t.get("max_at"), 0),
                         fmt_num(t.get("backward"), 0)))
            for name, s in (f.get("axes") or {}).items():
                print("    %-4s min=%s max=%s mean=%s std=%s"
                      % (name, fmt_num(s.get("min"), 5), fmt_num(s.get("max"), 5),
                         fmt_num(s.get("mean"), 5), fmt_num(s.get("std"), 5)))
            if f.get("status"):
                print("  status：%s" % json.dumps(f.get("status"), ensure_ascii=False))
            if f.get("temp"):
                print("  temp：%s ~ %s" % (f["temp"].get("min"), f["temp"].get("max")))
    if rep.get("export"):
        print("\n-- export/ --")
        for name, n in rep["export"].items():
            print("  %-28s 行数 %s" % (name, fmt_num(n, 0)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="会话体检：只报事实")
    ap.add_argument("session", help="会话目录（下载后的那个目录）")
    ap.add_argument("--json", dest="json_out", default="", help="把同一份事实写进 JSON")
    args = ap.parse_args(argv)
    session = Path(args.session).expanduser()
    if not session.is_dir():
        print("目录不存在：%s" % session, file=sys.stderr)
        return 2
    rep = collect(session)
    print_report(rep)
    if args.json_out:
        out = Path(args.json_out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n事实报告已写入：%s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
