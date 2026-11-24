#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把一段会话原样画成一张多子图 PNG（随手核对用，不用于论文）。

用法：
    python plot_session.py <会话目录>
    python plot_session.py <会话目录> -o 我自己的名字.png

口径：
  - 时间轴覆盖**实际全部数据**：不截断、不降采样、不插值、不自动检测击发；
  - 每路数据的 x 都是同一 CLOCK_MONOTONIC：t = (t_ns - 全部数据的最小 t_ns) / 1e9；
  - 数据来源优先 export/*.csv（Jetson 用 export_session.py 解好的，唯一协议解析源）；
    没有 export/ 时退回原始帧的「到达间隔」图——那种图不解释角度，只看数据是否连续。

依赖：Python 3 + numpy + Pillow（不需要 matplotlib）。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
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
except ImportError:
    print("需要 numpy：pip install numpy", file=sys.stderr)
    sys.exit(2)

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    print("需要 Pillow：pip install pillow", file=sys.stderr)
    sys.exit(2)

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
]
COLORS = [
    (31, 119, 180), (214, 39, 40), (44, 160, 44), (148, 103, 189), (140, 86, 75),
    (227, 119, 194), (127, 127, 127), (188, 189, 34), (23, 190, 207), (255, 127, 14),
]
MOTOR_CONTAINER = struct.Struct("<QIBB8s")
MOTOR_FORMAT_PREFIX = "ARMREC01"

WIDTH = 1600
PANEL_H = 240
MARGIN_L = 100
MARGIN_R = 40
MARGIN_T = 46
MARGIN_B = 40

_font_cache: dict[int, ImageFont.FreeTypeFont] = {}


def font(size: int):
    if size in _font_cache:
        return _font_cache[size]
    f = None
    for p in FONT_CANDIDATES:
        if os.path.isfile(p):
            try:
                f = ImageFont.truetype(p, size)
                break
            except OSError:
                continue
    if f is None:
        f = ImageFont.load_default()
    _font_cache[size] = f
    return f


def read_export_csv(path: Path) -> tuple[list[str], np.ndarray] | None:
    """读 export/ 下的 CSV；返回 (列名, 二维数组)。"""
    try:
        with open(path, "r", encoding="utf-8", newline="") as fh:
            header = next(csv.reader(fh))
        arr = np.loadtxt(path, delimiter=",", skiprows=1, ndmin=2)
    except (OSError, ValueError, StopIteration):
        return None
    if arr.size == 0:
        return None
    return header, arr


def load_export(session: Path):
    """返回 {kind: [(label, t_ns, series{name: values})]}；没有 export 返回 None。"""
    export_dir = session / "export"
    if not export_dir.is_dir():
        return None
    out = {"motor": [], "imu": []}
    states = read_export_csv(export_dir / "motors_states.csv")
    if states:
        header, arr = states
        col = {name: i for i, name in enumerate(header)}
        if "t_ns" in col and "motor_id" in col and "deg" in col:
            mid = arr[:, col["motor_id"]].astype(int)
            for m in sorted(set(mid.tolist())):
                sel = arr[mid == m]
                out["motor"].append({
                    "label": "#%d" % m,
                    "t_ns": sel[:, col["t_ns"]],
                    "series": {
                        "deg": sel[:, col["deg"]],
                        "vel_dps": sel[:, col["vel_dps"]] if "vel_dps" in col else None,
                        "current_a": sel[:, col["current_a"]] if "current_a" in col else None,
                    },
                })
    for csv_path in sorted(export_dir.glob("imu_*.csv")):
        got = read_export_csv(csv_path)
        if not got:
            continue
        header, arr = got
        col = {name: i for i, name in enumerate(header)}
        if "t_ns" not in col:
            continue
        series = {}
        for name in ("ax", "ay", "az", "gx", "gy", "gz"):
            if name in col:
                series[name] = arr[:, col[name]]
        if series:
            out["imu"].append({"label": csv_path.stem.replace("imu_", ""),
                               "t_ns": arr[:, col["t_ns"]], "series": series})
    return out if (out["motor"] or out["imu"]) else None


def load_raw_intervals(session: Path):
    """没有 export 时的退路：原始帧的到达间隔（ms）序列，不做协议解析。"""
    panels = []
    channels = None
    try:
        with open(session / "channels.json", "r", encoding="utf-8") as fh:
            channels = json.load(fh)
    except (OSError, ValueError):
        channels = None
    declared = (channels or {}).get("files") or {}
    for st in (channels or {}).get("streams") or []:
        rel = str(st.get("file") or "")
        path = session / rel
        if not path.is_file():
            continue
        if st.get("kind") == "motor":
            blob = path.read_bytes()
            if blob[:8] != MOTOR_FORMAT_PREFIX.encode():
                continue
            body = blob[12:]
            size = MOTOR_CONTAINER.size
            n = len(body) // size
            times = [MOTOR_CONTAINER.unpack_from(body, i * size)[0] for i in range(n)]
            label = "电机 %s 帧间隔" % declared.get(rel, {}).get("format", "")
        else:
            meta = {}
            try:
                with open(path.parent / "meta.json", "r", encoding="utf-8") as fh:
                    meta = json.load(fh)
            except (OSError, ValueError):
                meta = {}
            fmt = meta.get("fmt")
            fields = meta.get("fields") or []
            size = int(meta.get("record_size") or 0)
            if not fmt or "t_rx_ns" not in fields or size <= 0:
                continue
            try:
                st_struct = struct.Struct(fmt)
            except struct.error:
                continue
            blob = path.read_bytes()
            n = len(blob) // size
            idx = fields.index("t_rx_ns")
            times = [st_struct.unpack_from(blob, i * size)[idx] for i in range(n)]
            label = "IMU %s 帧间隔" % st.get("id")
        if len(times) < 3:
            continue
        t = np.asarray(times, dtype=np.int64)
        dt_ms = np.diff(t) / 1e6
        panels.append({"label": label, "x": np.arange(1, len(dt_ms) + 1),
                       "series": {"gap_ms": dt_ms}, "xlabel": "帧序号"})
    return panels


def nice_ticks(vmin, vmax, count=5):
    if not np.isfinite(vmin) or not np.isfinite(vmax):
        return [0.0], (0.0, 1.0)
    if vmax == vmin:
        pad = abs(vmin) * 0.05 or 1.0
        vmin, vmax = vmin - pad, vmax + pad
    span = vmax - vmin
    step = span / max(1, count - 1)
    mag = 10 ** np.floor(np.log10(abs(step))) if step else 1.0
    for mult in (1, 2, 2.5, 5, 10):
        if step <= mult * mag:
            step = mult * mag
            break
    lo = np.floor(vmin / step) * step
    hi = np.ceil(vmax / step) * step
    ticks = []
    v = lo
    while v <= hi + step * 0.5 and len(ticks) < 20:
        ticks.append(float(v))
        v += step
    return ticks, (float(lo), float(hi))


def draw_panel(draw, box, title, lines, xlabel, ylabel, x_is_index=False):
    """lines: [(label, xs, ys, color)]；xs 若是绝对时间（秒）按时间轴画。"""
    x0, y0, x1, y1 = box
    draw.rectangle([x0, y0, x1, y1], outline=(190, 190, 190))
    draw.text((x0 + 6, y0 + 4), title, fill=(20, 20, 20), font=font(17))
    all_x = np.concatenate([np.asarray(l[1]) for l in lines if len(l[1])]) if any(len(l[1]) for l in lines) else np.array([0.0])
    all_y = np.concatenate([np.asarray(l[2]) for l in lines if len(l[2])]) if any(len(l[2]) for l in lines) else np.array([0.0])
    xmin, xmax = float(np.min(all_x)), float(np.max(all_x))
    yr = nice_ticks(float(np.min(all_y)), float(np.max(all_y)))
    (ymin, ymax) = yr[1]
    yticks = yr[0]
    xticks, (xmin2, xmax2) = nice_ticks(xmin, xmax, 6)
    plot_x0, plot_y0, plot_x1, plot_y1 = x0 + MARGIN_L, y0 + 30, x1 - MARGIN_R, y1 - MARGIN_B
    if plot_x1 <= plot_x0 or plot_y1 <= plot_y0:
        return
    # 网格 + 刻度
    for vy in yticks:
        if vy < ymin - 1e-12 or vy > ymax + 1e-12:
            continue
        py = plot_y1 - (vy - ymin) / (ymax - ymin) * (plot_y1 - plot_y0)
        draw.line([plot_x0, py, plot_x1, py], fill=(235, 235, 235))
        lbl = ("%.3f" % vy).rstrip("0").rstrip(".")
        draw.text((plot_x0 - 8 - draw.textlength(lbl, font=font(13)), py - 8), lbl,
                  fill=(90, 90, 90), font=font(13))
    for vx in xticks:
        if vx < xmin2 - 1e-12 or vx > xmax2 + 1e-12:
            continue
        px = plot_x0 + (vx - xmin2) / (xmax2 - xmin2) * (plot_x1 - plot_x0)
        draw.line([px, plot_y0, px, plot_y1], fill=(242, 242, 242))
        lbl = ("%.3f" % vx).rstrip("0").rstrip(".")
        draw.text((px - draw.textlength(lbl, font=font(12)) / 2, plot_y1 + 4), lbl,
                  fill=(90, 90, 90), font=font(12))
    draw.text((plot_x1, plot_y1 + 20), xlabel, fill=(90, 90, 90), font=font(13))
    draw.text((x0 + 6, y1 - 20), ylabel, fill=(90, 90, 90), font=font(13))
    # 折线（原样：每个采样点都映射到像素，不抽稀）
    lx = plot_x1 - plot_x0
    ly = plot_y1 - plot_y0
    for label, xs, ys, color in lines:
        xs = np.asarray(xs)
        ys = np.asarray(ys)
        if len(xs) < 2:
            continue
        px = plot_x0 + (xs - xmin2) / (xmax2 - xmin2) * lx
        py = plot_y1 - (ys - ymin) / (ymax - ymin) * ly
        pts = list(zip(px.tolist(), py.tolist()))
        draw.line(pts, fill=color, width=2)
    # 图例
    lx_cursor = plot_x0 + 8
    for label, _xs, _ys, color in lines:
        draw.line([lx_cursor, y0 + 16, lx_cursor + 18, y0 + 16], fill=color, width=3)
        draw.text((lx_cursor + 22, y0 + 8), label, fill=(30, 30, 30), font=font(13))
        lx_cursor += 26 + draw.textlength(label, font=font(13))


def build_panels(session: Path):
    """返回 [(title, lines, xlabel, ylabel, x_is_index)]。"""
    data = load_export(session)
    panels = []
    if data:
        motors = data["motor"]
        if motors:
            t0 = min(int(np.min(m["t_ns"])) for m in motors)
            for key, title, ylabel in (
                    ("deg", "电机角度（deg）", "deg"),
                    ("vel_dps", "电机速度（deg/s）", "deg/s"),
                    ("current_a", "电机电流（A）", "A")):
                lines = []
                for i, m in enumerate(motors):
                    ys = m["series"].get(key)
                    if ys is None:
                        continue
                    lines.append((m["label"], (m["t_ns"] - t0) / 1e9, ys, COLORS[i % len(COLORS)]))
                if lines:
                    panels.append((title, lines, "t 相对全部数据首帧（s）", ylabel, False))
        imus = data["imu"]
        if imus:
            t0 = min(int(np.min(im["t_ns"])) for im in imus)
            for key, title, ylabel in (("ax", "IMU 加速度 X（g）", "g"),
                                       ("ay", "IMU 加速度 Y（g）", "g"),
                                       ("az", "IMU 加速度 Z（g）", "g"),
                                       ("gx", "IMU 角速度 X（deg/s）", "deg/s"),
                                       ("gy", "IMU 角速度 Y（deg/s）", "deg/s"),
                                       ("gz", "IMU 角速度 Z（deg/s）", "deg/s")):
                lines = []
                for i, im in enumerate(imus):
                    ys = im["series"].get(key)
                    if ys is None:
                        continue
                    lines.append((im["label"], (im["t_ns"] - t0) / 1e9, ys, COLORS[i % len(COLORS)]))
                if lines:
                    panels.append((title, lines, "t 相对全部数据首帧（s）", ylabel, False))
        return panels, "export/（Jetson 导出 CSV）"
    # 退路：原始帧到达间隔
    raw = load_raw_intervals(session)
    for p in raw:
        panels.append((p["label"], [("gap_ms", p["x"], p["series"]["gap_ms"], COLORS[0])],
                       p["xlabel"], "ms", True))
    return panels, "原始帧（无 export/，只画到达间隔）"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="会话原样多子图")
    ap.add_argument("session", help="会话目录（下载后的那个目录）")
    ap.add_argument("-o", "--out", default="", help="输出 PNG（默认 <会话目录>/session_overview.png）")
    args = ap.parse_args(argv)
    session = Path(args.session).expanduser()
    if not session.is_dir():
        print("目录不存在：%s" % session, file=sys.stderr)
        return 2
    panels, source = build_panels(session)
    if not panels:
        print("没有可画的数据（没有 export/，也没有能解的原始帧）", file=sys.stderr)
        return 1
    height = MARGIN_T + PANEL_H * len(panels) + MARGIN_B
    img = Image.new("RGB", (WIDTH, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((MARGIN_L, 10), "会话 %s · 数据源：%s" % (session.name, source),
              fill=(20, 20, 20), font=font(20))
    for i, (title, lines, xlabel, ylabel, x_idx) in enumerate(panels):
        box = (20, MARGIN_T + i * PANEL_H, WIDTH - 20, MARGIN_T + (i + 1) * PANEL_H - 8)
        draw_panel(draw, box, title, lines, xlabel, ylabel, x_idx)
    out = Path(args.out).expanduser() if args.out else session / "session_overview.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    print("已出图：%s（%d 个子图，%s）" % (out, len(panels), source))
    return 0


if __name__ == "__main__":
    sys.exit(main())
