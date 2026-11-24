#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把一段会话画成一张多子图 PNG（随手核对用，不用于论文）。

用法：
    python plot_session.py <会话目录>
    python plot_session.py <会话目录> -o 我自己的名字.png

口径（用户 2026-11-24 定）：
  - **画什么由 channels.json 决定**：清单里每一条「设备 × 数据项」= 一张子图，
    标题就是「设备名_数据项」（例：基座云台Yaw_位置），不是内部编号；
  - 时间轴覆盖**实际全部数据**：不截断、不降采样、不插值、不自动检测击发；
  - 每路数据的 x 都是同一 CLOCK_MONOTONIC：t = (t_ns - 全部数据的最小 t_ns) / 1e9；
  - 数据来源优先 export/*.csv（Jetson 用 export_session.py 解好的，唯一协议解析源）；
  - 清单缺失时照落盘实际文件画，但标题一律标「清单缺失」，不冒充你选的通道。

设备名：电机从 channels.json 的 name（控制器 registry 抄来的中文名）；IMU 角色用下面
IMU_NAMES 这张对照表——它与界面录制卡片 devices 下拉里显示的名字一致（demo/js/ui.js）。

依赖：Python 3 + numpy + Pillow（不需要 matplotlib）。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import struct
import sys
import warnings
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

# IMU 角色 -> 中文显示名（与 demo/js/ui.js 里 devices 下拉的写法一致）
IMU_NAMES = {"base": "基座 IMU", "muzzle": "枪口 IMU"}

# (kind, param) -> (数据项中文, 单位, 取值方式, 分量说明)
# 数据项编码来自界面录制卡片的选项（demo/js/ui.js paramOpts）：
#   电机 pos/vel/cur/tmp，IMU att/gyr/acc
PARAM_SPEC = {
    ("motor", "pos"): ("位置", "deg", "deg", ["角度"]),
    ("motor", "vel"): ("速度", "deg/s", "vel_dps", ["角速度"]),
    ("motor", "cur"): ("电流", "A", "current_a", ["电流"]),
    ("motor", "tmp"): ("温度", "℃", "temp", ["温度"]),
    ("imu", "att"): ("姿态", "deg", "euler", ["roll", "pitch", "yaw"]),
    ("imu", "gyr"): ("角速度", "deg/s", "gyro", ["gx", "gy", "gz"]),
    ("imu", "acc"): ("加计", "g", "accel", ["ax", "ay", "az"]),
}
PARAM_ORDER = {"pos": 0, "vel": 1, "cur": 2, "tmp": 3, "att": 0, "gyr": 1, "acc": 2}

WIDTH = 1600
PANEL_H = 240
MARGIN_L = 100
MARGIN_R = 40
MARGIN_T = 46
MARGIN_B = 40

_font_cache = {}


def font(size):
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


def read_export_csv(path):
    """读 export/ 下的 CSV；返回 (列名, 二维数组)。空文件（没勾该设备时导出器也会写个空壳）直接跳过。"""
    try:
        if os.path.getsize(path) < 16:
            return None
        with open(path, "r", encoding="utf-8", newline="") as fh:
            header = next(csv.reader(fh))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            arr = np.loadtxt(path, delimiter=",", skiprows=1, ndmin=2)
    except (OSError, ValueError, StopIteration):
        return None
    if arr.size == 0:
        return None
    return header, arr


def load_channels(session):
    path = session / "channels.json"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def load_export(session):
    """{t0_ns, motor: {mid: {col: array}}, imu: {role: {col: array}}}；没有 export 返回 None。"""
    export_dir = session / "export"
    if not export_dir.is_dir():
        return None
    out = {"t0_ns": None, "motor": {}, "imu": {}}
    t_mins = []

    # 新格式：一设备一文件 export/motor_<id>.csv
    for csv_path in sorted(export_dir.glob("motor_*.csv")):
        stem = csv_path.stem[len("motor_"):]
        if not stem.isdigit():
            continue
        got = read_export_csv(csv_path)
        if not got:
            continue
        header, arr = got
        col = {name: i for i, name in enumerate(header)}
        if "t_ns" not in col:
            continue
        t_mins.append(float(np.min(arr[:, col["t_ns"]])))
        out["motor"][int(stem)] = {name: arr[:, i] for name, i in col.items()}

    # 旧格式（2026-11-24 之前导出）：一台长表 motors_states.csv，按 motor_id 拆
    states = read_export_csv(export_dir / "motors_states.csv")
    if states:
        header, arr = states
        col = {name: i for i, name in enumerate(header)}
        if "t_ns" in col and int(arr.shape[0]) > 0:
            t_mins.append(float(np.min(arr[:, col["t_ns"]])))
            mid_col = col.get("motor_id")
            for mid in (sorted(set(arr[:, mid_col].astype(int).tolist())) if mid_col is not None else []):
                sel = arr[arr[:, mid_col] == mid]
                out["motor"].setdefault(int(mid), {
                    name: sel[:, col[name]] for name in col
                    if name not in ("motor_id",) and sel.shape[0]
                })
    for csv_path in sorted(export_dir.glob("imu_*.csv")):
        got = read_export_csv(csv_path)
        if not got:
            continue
        header, arr = got
        col = {name: i for i, name in enumerate(header)}
        if "t_ns" not in col:
            continue
        t_mins.append(float(np.min(arr[:, col["t_ns"]])))
        role = csv_path.stem.replace("imu_", "", 1)
        out["imu"][role] = {name: arr[:, i] for name, i in col.items()}
    if not out["motor"] and not out["imu"]:
        return None
    out["t0_ns"] = min(t_mins) if t_mins else 0.0
    return out


def quat_to_euler(qw, qx, qy, qz):
    """四元数(WXYZ) -> roll/pitch/yaw（度）。"""
    qw = np.asarray(qw, dtype=float)
    qx = np.asarray(qx, dtype=float)
    qy = np.asarray(qy, dtype=float)
    qz = np.asarray(qz, dtype=float)
    roll = np.arctan2(2 * (qw * qx + qy * qz), 1 - 2 * (qx * qx + qy * qy))
    s = np.clip(2 * (qw * qy - qz * qx), -1.0, 1.0)
    pitch = np.arcsin(s)
    yaw = np.arctan2(2 * (qw * qz + qx * qy), 1 - 2 * (qy * qy + qz * qz))
    return np.degrees(roll), np.degrees(pitch), np.degrees(yaw)


def series_for(kind, row, param):
    """按数据项取曲线：返回 (分量名列表, 二维数组 [分量][样本])；取不到返回 None。"""
    spec = PARAM_SPEC.get((kind, param))
    if spec is None:
        return None
    cn, unit, how, names = spec
    if kind == "motor":
        if how not in row:
            return None
        return [names[0]], np.asarray([row[how]], dtype=float)
    if how == "euler":
        need = ["qw", "qx", "qy", "qz"]
        if not all(k in row for k in need):
            return None
        r, p, y = quat_to_euler(row["qw"], row["qx"], row["qy"], row["qz"])
        return names, np.vstack([r, p, y])
    cols = {"gyro": ["gx", "gy", "gz"], "accel": ["ax", "ay", "az"]}[how]
    if not all(k in row for k in cols):
        return None
    return names, np.vstack([row[k] for k in cols])


def device_name(stream):
    kind = stream.get("kind")
    sid = stream.get("id")
    name = str(stream.get("name") or "").strip()
    if kind == "imu":
        # 清单里的 name 可能只是角色原名（base/muzzle），统一换成界面上的中文名
        if str(sid) in IMU_NAMES:
            return IMU_NAMES[str(sid)]
        return name or ("IMU %s" % sid)
    return name or ("电机 #%s" % sid)


def explode_series(title_base, unit, t, names, values):
    """一个分量一张图：多分量的项（姿态/角速度/加计的三轴）拆开，标题带轴名。"""
    n = int(values.shape[0])
    out = []
    for i in range(n):
        nm = names[i] if i < len(names) else ("#%d" % (i + 1))
        out.append({
            "title": ("%s_%s" % (title_base, nm)) if n > 1 else title_base,
            "unit": unit,
            "t": t,
            "names": [nm],
            "values": np.vstack([np.asarray(values[i], dtype=float)]),
        })
    return out


def available_params(kind, row):
    """该设备在这份 CSV 里真正画得出来的数据项（按界面顺序）。"""
    order = ("pos", "vel", "cur", "tmp") if kind == "motor" else ("att", "gyr", "acc")
    return [p for p in order if series_for(kind, row, p) is not None]


def build_panels(session, channels, exp):
    """按 channels.json 生成面板；清单缺失时按落盘全量生成并标注。"""
    panels = []
    t0 = exp["t0_ns"]
    streams = []
    missing = channels is None
    if not missing:
        streams = channels.get("streams") or []
    else:
        # 清单缺失：按「实际有列可画」的项生成，避免出一堆「没有该列」的空面板
        for mid in sorted(exp["motor"]):
            streams.append({"kind": "motor", "id": mid, "name": "",
                            "params": available_params("motor", exp["motor"][mid])})
        for role in sorted(exp["imu"]):
            streams.append({"kind": "imu", "id": role, "name": "",
                            "params": available_params("imu", exp["imu"][role])})

    if not streams:
        return panels

    for st in streams:
        kind = str(st.get("kind") or "")
        sid = st.get("id")
        params = [str(p) for p in (st.get("params") or []) if str(p).strip()]
        if not params:
            # 清单没写数据项（旧的 --record 全录会话）：画该设备能画的全部项，标题注明
            params = [p for (k, p) in PARAM_SPEC if k == kind]
            params.sort(key=lambda p: PARAM_ORDER.get(p, 9))
        if kind == "motor":
            try:
                row = exp["motor"].get(int(sid))
            except (TypeError, ValueError):
                row = None
        else:
            row = exp["imu"].get(str(sid))
        for param in params:
            spec = PARAM_SPEC.get((kind, param))
            title = "%s_%s" % (device_name(st), spec[0] if spec else param)
            if missing:
                title = "清单缺失·" + title
            elif not (st.get("params") or []):
                title += "（清单未写数据项）"
            if row is None:
                panels.append({"title": title, "unit": spec[1] if spec else "", "note": "本会话没有这台设备的数据"})
                continue
            got = series_for(kind, row, param)
            if got is None:
                col = spec[2] if spec else param
                panels.append({"title": title, "unit": spec[1] if spec else "",
                               "note": "导出 CSV 里没有「%s」这一列" % col})
                continue
            names, values = got
            t = (np.asarray(row["t_ns"], dtype=float) - t0) / 1e9
            panels.extend(explode_series(title, spec[1], t, names, values))
    return panels


def load_raw_intervals(session):
    """没有 export 时的退路：原始帧的到达间隔（ms）序列，不做协议解析。"""
    panels = []
    channels = load_channels(session)
    declared = (channels or {}).get("files") or {}
    for st in (channels or {}).get("streams") or []:
        rel = str(st.get("file") or "")
        path = session / rel
        if not path.is_file():
            continue
        name = device_name(st)
        if st.get("kind") == "motor":
            blob = path.read_bytes()
            if blob[:8] != MOTOR_FORMAT_PREFIX.encode():
                continue
            body = blob[12:]
            size = MOTOR_CONTAINER.size
            n = len(body) // size
            times = [MOTOR_CONTAINER.unpack_from(body, i * size)[0] for i in range(n)]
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
        if len(times) < 3:
            continue
        t = np.asarray(times, dtype=np.int64)
        dt_ms = np.diff(t) / 1e6
        panels.append({"title": name + "_帧间隔", "unit": "ms",
                       "x": np.arange(1, len(dt_ms) + 1), "xlabel": "帧序号",
                       "names": ["帧间隔"], "values": np.vstack([dt_ms])})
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


def fmt_tick(v):
    if abs(v) >= 1000:
        return "%.0f" % v
    s = ("%.4f" % v).rstrip("0").rstrip(".")
    return s or "0"


def draw_panel(draw, box, panel):
    x0, y0, x1, y1 = box
    draw.rectangle([x0, y0, x1, y1], outline=(190, 190, 190))
    draw.text((x0 + 8, y0 + 5), panel["title"], fill=(20, 20, 20), font=font(17))
    note = panel.get("note")
    if note:
        draw.text((x0 + MARGIN_L, y0 + 90), note, fill=(160, 60, 60), font=font(15))
        return
    t = np.asarray(panel["t"], dtype=float)
    values = np.asarray(panel["values"], dtype=float)
    names = panel.get("names") or []
    if t.size == 0 or values.size == 0:
        draw.text((x0 + MARGIN_L, y0 + 90), "没有样本", fill=(160, 60, 60), font=font(15))
        return
    xmin, xmax = float(np.min(t)), float(np.max(t))
    if xmax == xmin:
        xmax = xmin + 1e-3
    yticks, (ymin, ymax) = nice_ticks(float(np.nanmin(values)), float(np.nanmax(values)))
    xticks, (pxmin, pxmax) = nice_ticks(xmin, xmax, 6)
    plot_x0, plot_y0 = x0 + MARGIN_L, y0 + 32
    plot_x1, plot_y1 = x1 - MARGIN_R, y1 - MARGIN_B
    if plot_x1 <= plot_x0 or plot_y1 <= plot_y0:
        return

    def sx(v):
        return plot_x0 + (v - pxmin) / (pxmax - pxmin) * (plot_x1 - plot_x0)

    def sy(v):
        if ymax == ymin:
            return (plot_y0 + plot_y1) / 2
        return plot_y1 - (v - ymin) / (ymax - ymin) * (plot_y1 - plot_y0)

    for vy in yticks:
        if vy < ymin - 1e-12 or vy > ymax + 1e-12:
            continue
        py = sy(vy)
        draw.line([plot_x0, py, plot_x1, py], fill=(236, 236, 236))
        lbl = fmt_tick(vy)
        draw.text((plot_x0 - 8 - draw.textlength(lbl, font=font(13)), py - 8), lbl,
                  fill=(90, 90, 90), font=font(13))
    for vx in xticks:
        if vx < pxmin - 1e-12 or vx > pxmax + 1e-12:
            continue
        pxx = sx(vx)
        draw.line([pxx, plot_y0, pxx, plot_y1], fill=(246, 246, 246))
        lbl = fmt_tick(vx)
        draw.text((pxx - draw.textlength(lbl, font=font(13)) / 2, plot_y1 + 6), lbl,
                  fill=(90, 90, 90), font=font(13))
    draw.line([plot_x0, plot_y1, plot_x1, plot_y1], fill=(150, 150, 150))
    draw.line([plot_x0, plot_y0, plot_x0, plot_y1], fill=(150, 150, 150))

    for i in range(values.shape[0]):
        ys = values[i]
        color = COLORS[i % len(COLORS)]
        pts = []
        for k in range(t.size):
            if not np.isfinite(ys[k]):
                continue
            pts.append((sx(t[k]), sy(ys[k])))
        if len(pts) >= 2:
            draw.line(pts, fill=color, width=1)
        elif len(pts) == 1:
            draw.ellipse([pts[0][0] - 2, pts[0][1] - 2, pts[0][0] + 2, pts[0][1] + 2], fill=color)

    # 分量名直接写在各自曲线末端（不画图例框，避免和曲线抢地方）
    if values.shape[0] > 1:
        ends = []
        for i in range(values.shape[0]):
            ys = values[i]
            idx = np.where(np.isfinite(ys))[0]
            if idx.size == 0:
                continue
            k = idx[-1]
            ends.append((sy(ys[k]), i, names[i] if i < len(names) else ("#%d" % (i + 1))))
        ends.sort()
        used = []
        for py, i, nm in ends:
            ty = int(min(max(py - 8, plot_y0), plot_y1 - 16))
            for _ in range(12):
                if not any(abs(ty - q) < 15 for q in used):
                    break
                ty += 16
                if ty > plot_y1 - 16:
                    ty = plot_y0 + 2
            used.append(ty)
            draw.text((plot_x1 + 6, ty), nm, fill=COLORS[i % len(COLORS)], font=font(13))

    draw.text((x0 + 8, y1 - 26), panel.get("xlabel", "t（相对全部数据起点，s）"),
              fill=(110, 110, 110), font=font(13))
    draw.text((x0 + 8, y0 + 26), panel.get("unit", ""), fill=(110, 110, 110), font=font(13))


def render(panels, out_path, header_text):
    n = max(1, len(panels))
    height = MARGIN_T + n * PANEL_H + MARGIN_B
    img = Image.new("RGB", (WIDTH, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((MARGIN_L // 2, 12), header_text, fill=(20, 20, 20), font=font(19))
    if not panels:
        draw.text((MARGIN_L, MARGIN_T + 20), "这段会话里没有可画的数据", fill=(160, 60, 60), font=font(17))
    for i, p in enumerate(panels):
        top = MARGIN_T + i * PANEL_H
        draw_panel(draw, (0, top, WIDTH, top + PANEL_H - 8), p)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return len(panels)


def collect_csv_files(paths):
    """把参数摊平成 CSV 列表：目录取 export/*.csv（没有就取目录下的 *.csv），文件原样收。"""
    files = []
    for raw in paths:
        p = Path(raw).expanduser()
        if p.is_dir():
            exp = p / "export"
            files.extend(sorted((exp if exp.is_dir() else p).glob("*.csv")))
        elif p.suffix.lower() == ".csv" and p.is_file():
            files.append(p)
    return files


def load_channels_near(csv_path):
    """从 CSV 往上找 channels.json（export/channels.json 或会话根/channels.json）。

    拖单个 CSV 时也能按「你勾了哪些通道」过滤，不必非得拖整个会话目录。
    """
    d = Path(csv_path).parent
    for _ in range(3):
        cand = d / "channels.json"
        if cand.is_file():
            try:
                with open(cand, "r", encoding="utf-8") as fh:
                    ch = json.load(fh)
            except (OSError, ValueError):
                ch = None
            if ch:
                return ch, d
        if d.parent == d:
            break
        d = d.parent
    return None, None


def allowed_from_channels(channels):
    """清单 -> {'motor': {mid: {params}}, 'imu': {role: {params}}}；params 为空集表示「清单没写数据项」。"""
    allow = {"motor": {}, "imu": {}}
    for st in (channels or {}).get("streams") or []:
        kind = str(st.get("kind") or "")
        params = {str(x) for x in (st.get("params") or []) if str(x).strip()}
        if kind == "motor":
            try:
                allow["motor"][int(st.get("id"))] = params
            except (TypeError, ValueError):
                continue
        elif kind == "imu":
            allow["imu"][str(st.get("id"))] = params
    return allow


def motor_names_from_channels(channels):
    """清单 -> {motor_id: 中文设备名}（控制器 registry 抄来的，如「基座云台Yaw」）。"""
    out = {}
    for st in (channels or {}).get("streams") or []:
        if str(st.get("kind") or "") != "motor":
            continue
        try:
            mid = int(st.get("id"))
        except (TypeError, ValueError):
            continue
        nm = str(st.get("name") or "").strip()
        if nm:
            out[mid] = nm
    return out


def _pick_params(params, order):
    """清单里写了的项就只画那些；没写（旧会话）才退回全部。"""
    chosen = [x for x in order if x in params]
    return chosen if chosen else list(order)


def build_csv_panels(files):
    """拖进来的导出 CSV -> 面板。

    若 CSV 附近能找到 channels.json，就**只画清单里勾了的通道**（没勾的设备/数据项一律不出图）；
    找不到清单才按 CSV 里全部可画项出图，并在标题注明。
    """
    loaded = []
    t_mins = []
    for path in files:
        got = read_export_csv(path)
        if not got:
            continue
        header, arr = got
        col = {name: i for i, name in enumerate(header)}
        if "t_ns" not in col:
            continue
        t_mins.append(float(np.min(arr[:, col["t_ns"]])))
        loaded.append((path, col, arr))
    if not loaded:
        return [], None
    t0 = min(t_mins)
    channels, _ = load_channels_near(loaded[0][0])
    allow = allowed_from_channels(channels) if channels else None
    motor_names = motor_names_from_channels(channels)
    panels = []
    for path, col, arr in loaded:
        t_all = (np.asarray(arr[:, col["t_ns"]], dtype=float) - t0) / 1e9
        stem_mid = path.stem[len("motor_"):] if path.stem.startswith("motor_") else ""
        one_motor = stem_mid.isdigit()   # 一设备一文件：这个 CSV 就只装那一台
        if one_motor or "motor_id" in col:
            if one_motor:
                mids = [int(stem_mid)]
            else:
                mids = sorted(set(arr[:, col["motor_id"]].astype(int).tolist()))
            for mid in mids:
                params = allow["motor"].get(mid) if allow is not None else None
                if allow is not None and params is None:
                    continue      # 清单里没勾这台
                sel = (np.ones(arr.shape[0], dtype=bool) if one_motor
                       else arr[:, col["motor_id"]].astype(int) == mid)
                row = {k: arr[sel, i] for k, i in col.items() if k != "motor_id"}
                for param in _pick_params(params if params is not None else set(),
                                          ("pos", "vel", "cur", "tmp")):
                    spec = PARAM_SPEC[("motor", param)]
                    if series_for("motor", row, param) is None:
                        continue
                    label = motor_names.get(mid) or ("电机#%d" % mid)
                    panels.append({"title": "%s_%s" % (label, spec[0]),
                                   "unit": spec[1], "t": t_all[sel],
                                   "names": [spec[3][0]],
                                   "values": np.vstack([np.asarray(row[spec[2]], dtype=float)])})
        else:
            role = path.stem.replace("imu_", "", 1)
            if allow is not None and role not in allow["imu"]:
                continue
            params = allow["imu"].get(role) if allow is not None else None
            name = IMU_NAMES.get(role, role)
            row = {k: arr[:, i] for k, i in col.items()}
            for param in _pick_params(params if params is not None else set(), ("att", "gyr", "acc")):
                got2 = series_for("imu", row, param)
                if got2 is None:
                    continue
                names, values = got2
                spec = PARAM_SPEC[("imu", param)]
                panels.extend(explode_series("%s_%s" % (name, spec[0]), spec[1],
                                             t_all, names, values))
    return panels, channels


def main(argv=None):
    ap = argparse.ArgumentParser(description="会话或导出 CSV -> 多子图 PNG")
    ap.add_argument("paths", nargs="+", help="会话目录，或拖进来的导出的 CSV（可多个）")
    ap.add_argument("-o", "--out", default="", help="输出 PNG（默认会话目录/session_overview.png 或 CSV 旁的 采样总览.png）")
    args = ap.parse_args(argv)
    paths = [Path(p).expanduser() for p in args.paths]

    # 情况一：给了会话目录（有 export/ 或 channels.json）——按清单出图
    if len(paths) == 1 and paths[0].is_dir():
        session = paths[0]
        channels = load_channels(session)
        exp = load_export(session)
        if exp or channels is not None:
            if exp:
                panels = build_panels(session, channels, exp)
                source = "export/（Jetson 导出 CSV）"
            else:
                panels = load_raw_intervals(session)
                source = "原始帧到达间隔（没有 export/）"
            if channels is None:
                head = "会话 %s ｜ 清单缺失：按落盘实际文件画，这不是你选的通道 ｜ %s" % (session.name, source)
            else:
                head = "会话 %s ｜ 按 channels.json 出图 ｜ %s" % (session.name, source)
            out = Path(args.out).expanduser() if args.out else session / "session_overview.png"
            n = render(panels, out, head)
            print("已出图：%s（%d 个子图，%s）" % (out, n, source))
            return 0

    # 情况二：拖进来的 CSV（一个或多个）——合成一张图
    files = collect_csv_files(paths)
    if not files:
        print("没有找到可用的 CSV：给一个会话目录，或把 export/ 里的 .csv 拖进来", file=sys.stderr)
        return 2
    panels, channels = build_csv_panels(files)
    if not panels:
        if channels:
            print("清单里没有勾选这些 CSV 对应的通道（会话的 channels.json 在 %s）" % channels.get("session", "?"),
                  file=sys.stderr)
        else:
            print("这些 CSV 里没有认得出的数据列（需要 t_ns；电机再带 motor_id/deg，IMU 带 ax/ay/az 等）",
                  file=sys.stderr)
        return 2
    src = "按清单只画勾选的通道" if channels else "未找到清单：按 CSV 里全部可画项出图"
    if len(files) == 1:
        head = "%s ｜ %d 个子图 ｜ %s" % (files[0].name, len(panels), src)
    else:
        head = "%d 个 CSV（%s）｜ %d 个子图 ｜ %s" % (
            len(files), "、".join(x.name for x in files[:4]) + ("…" if len(files) > 4 else ""),
            len(panels), src)
    if args.out:
        out = Path(args.out).expanduser()
    elif len(files) == 1:
        # 拖一个 CSV 就生成同名 PNG（motors_states.csv -> motors_states.png）
        out = files[0].with_suffix(".png")
    else:
        out = files[0].parent / ("%s_等%d个.png" % (files[0].stem, len(files)))
    n = render(panels, out, head)
    print("已出图：%s（%d 个子图）" % (out, n))
    return 0


if __name__ == "__main__":
    sys.exit(main())
