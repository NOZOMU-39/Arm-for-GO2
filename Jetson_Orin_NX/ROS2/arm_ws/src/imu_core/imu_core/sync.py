# -*- coding: utf-8 -*-
"""双路同步分析（M3）：给同一段物理激励下两路记录，算「谁先到、差多少」。

用途只有一个：**回答两路能不能当同一时间轴用**。
方法：把两路角速度取模、按 100 Hz 抽取、去均值归一化，在 +-300 ms 内扫归一化互相关，
峰值的横坐标就是时延（抛物线插值到亚采样）。另外单独给出「设备时钟 vs 接收时钟」的斜率，
用来判断两台 IMU 自己的晶振是否在相对漂移。

为什么必须用**共同物理激励**：两路是独立 USB 转串口、独立晶振，除了同一件东西同时带着它们
动，没有第二个可对齐的绝对事件（帧内 system_time 是各自的计数器，不可跨机比较）。

用法：
    python3 -m imu_core.sync <录制目录> [--role-a muzzle] [--role-b base] [--decim 10] [--window 0]
"""
import argparse
import json
import os
import sys

from . import record as record_mod

DECIM_HZ = 100.0


def _series(dirpath, role, meta, decim=10):
    """把一个岗位的记录抽成 (t_s 相对首帧, 角速度模长)。"""
    times = []
    vals = []
    acc = 0.0
    n = 0
    i = 0
    t0 = None
    for rec in record_mod.read_stream(dirpath, role, meta=meta):
        t = rec["t_rx_ns"]
        if t0 is None:
            t0 = t
        gx, gy, gz = rec["gx"], rec["gy"], rec["gz"]
        acc += (gx * gx + gy * gy + gz * gz) ** 0.5
        n += 1
        if n >= decim:
            times.append((t - t0) / 1e9)
            vals.append(acc / n)
            acc = 0.0
            n = 0
        i += 1
    return times, vals


def _clock_skew(dirpath, role, meta):
    """设备 system_time 与接收时钟的关系：斜率 ppm 表示「设备时钟相对接收时钟快多少」。

    做法：对每帧算 y = t_rx_ns - t_sys_ms*1e6，y 随时间线性漂移即钟差；斜率 × 1e6 = ppm。
    """
    ys = []
    ts = []
    t0 = None
    y0 = None
    for rec in record_mod.read_stream(dirpath, role, meta=meta):
        t = rec["t_rx_ns"]
        if t0 is None:
            t0 = t
        # 先减掉首帧再拟合：绝对值 ~1e15 ns，7e6 个样本求和会吃光 float64 的
        # 有效位（实测残差 σ 会被算成 29 ms，纯属数值误差）。
        y = t - rec["t_sys_ms"] * 1e6
        if y0 is None:
            y0 = y
        ts.append((t - t0) / 1e9)
        ys.append(y - y0)
    if len(ts) < 100:
        return None
    n = len(ts)
    mx = sum(ts) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in ts)
    if sxx <= 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(ts, ys))
    slope = sxy / sxx          # ns per s
    return {"n": n, "slope_ppm": slope / 1000.0,
            "span_s": ts[-1], "jitter_ns_std": _std([y - (my + slope * (x - mx)) for x, y in zip(ts, ys)])}


def _std(xs):
    n = len(xs)
    if n < 2:
        return 0.0
    m = sum(xs) / n
    return (sum((x - m) ** 2 for x in xs) / (n - 1)) ** 0.5


def _interp_times(times, vals, rate=DECIM_HZ):
    """把两路放到同一时间栅格上（线性插值到 1/rate 秒）。

    栅格步长必须跟着实际抽取率走：写死 100 Hz 会让 1 kHz 原始数据被降成
    10 ms 分辨率，真时延 6 ms 时峰值会横跨 -10~0 ms 两个格子、看起来「差不多」。
    """
    if not times:
        return [], []
    dt = 1.0 / rate
    t_start = max(times[0], 0.0)
    # 用两路共同覆盖的区间
    t_end = times[-1]
    grid = []
    out = []
    j = 0
    t = t_start
    n = len(times)
    while t <= t_end and j < n:
        while j + 1 < n and times[j + 1] < t:
            j += 1
        if j + 1 >= n:
            break
        t_a, t_b = times[j], times[j + 1]
        if t_b > t_a:
            w = (t - t_a) / (t_b - t_a)
            out.append(vals[j] + (vals[j + 1] - vals[j]) * w)
            grid.append(t)
        t += dt
    return grid, out


def _norm(xs):
    """去均值 + 按**均方根**归一：这样 sum(a*b)/n 直接就是相关系数。

    别改成按 L2 范数归一（除以 sqrt(Σv²)）——那样 sum(a*b)/n 会被 n 除掉，
    相关 0.9 的信号会显示成 0.0006（第一版就是这么把真峰埋掉的）。
    """
    n = len(xs)
    m = sum(xs) / n if n else 0.0
    d = [(x - m) for x in xs]
    e = (sum(v * v for v in d) / n) ** 0.5 if n else 1.0
    return [v / (e or 1.0) for v in d]


def cross_lag(dirpath, role_a="muzzle", role_b="base", decim=10, max_lag_ms=300.0, start_s=0.0, end_s=None):
    """返回时延估计：正数表示 A 比 B 晚（B 先动）。"""
    meta = record_mod.load_meta(dirpath)
    ta, va = _series(dirpath, role_a, meta, decim=decim)
    tb, vb = _series(dirpath, role_b, meta, decim=decim)
    if not ta or not tb:
        return {"ok": False, "error": "某一路没有数据"}
    t_lo = max(ta[0], tb[0], start_s)
    t_hi = min(ta[-1], tb[-1], end_s if end_s is not None else 1e18)
    if t_hi - t_lo < 1.0:
        return {"ok": False, "error": "重叠区间不足 1 秒"}
    # 实际速率从数据本身估：抽取率一变，分辨率与滞后搜索步长都要跟着变
    rate_a = (len(ta) - 1) / (ta[-1] - ta[0]) if len(ta) > 1 and ta[-1] > ta[0] else DECIM_HZ
    rate_b = (len(tb) - 1) / (tb[-1] - tb[0]) if len(tb) > 1 and tb[-1] > tb[0] else DECIM_HZ
    rate = min(rate_a, rate_b)
    ga, wa = _interp_times([t for t in ta if t_lo <= t <= t_hi],
                           [v for t, v in zip(ta, va) if t_lo <= t <= t_hi], rate)
    gb, wb = _interp_times([t for t in tb if t_lo <= t <= t_hi],
                           [v for t, v in zip(tb, vb) if t_lo <= t <= t_hi], rate)
    n = min(len(wa), len(wb))
    if n < DECIM_HZ:
        return {"ok": False, "error": "公共栅格点太少（%d）" % n}
    wa = _norm(wa[:n])
    wb = _norm(wb[:n])
    max_lag = int(round(max_lag_ms / 1000.0 * rate))
    best = None
    scores = []
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            a = wa[lag:]
            b = wb[:n - lag]
        else:
            a = wa[:n + lag]
            b = wb[-lag:]
        m = min(len(a), len(b))
        if m < 100:
            continue
        s = sum(x * y for x, y in zip(a[:m], b[:m])) / m
        scores.append((lag, s))
        if best is None or s > best[1]:
            best = (lag, s)
    if best is None:
        return {"ok": False, "error": "无有效滞后搜索"}
    lag, s = best
    # 抛物线插值
    frac = 0.0
    d = dict(scores)
    if (lag - 1) in d and (lag + 1) in d:
        y0, y1, y2 = d[lag - 1], d[lag], d[lag + 1]
        denom = (y0 - 2 * y1 + y2)
        if denom != 0:
            frac = 0.5 * (y0 - y2) / denom
    # 符号约定：相关系数 r(m)=Σ A[k+m]·B[k] 的峰在 m 处；
    # 若 B 是 A 的延迟拷贝（B 晚 d 秒），峰会落在 m = -d。所以 B 的延迟 = -m。
    lag_ms = -(lag + frac) / rate * 1000.0
    return {
        "ok": True,
        "role_a": role_a, "role_b": role_b,
        "lag_ms": round(lag_ms, 3),
        "lag_note": "lag_ms 为正表示 B(%s) 晚于 A(%s)" % (role_b, role_a),
        "lag_sign": ("%s 比 %s 晚 %.3f ms" % (role_b, role_a, lag_ms)) if lag_ms >= 0
                    else ("%s 比 %s 早 %.3f ms" % (role_b, role_a, -lag_ms)),
        "peak_ncc": round(s, 4),
        "n_points": n,
        "rate_hz": round(rate, 1),
        "overlap_s": round(t_hi - t_lo, 2),
        "clock_a": _clock_skew(dirpath, role_a, meta),
        "clock_b": _clock_skew(dirpath, role_b, meta),
        "top5": sorted(scores, key=lambda x: -x[1])[:5],
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="双路同步/时延分析")
    ap.add_argument("dir")
    ap.add_argument("--role-a", default="muzzle")
    ap.add_argument("--role-b", default="base")
    ap.add_argument("--decim", type=int, default=10)
    ap.add_argument("--max-lag-ms", type=float, default=300.0)
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--end", type=float, default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--scan", action="store_true", help="先扫全文件找最佳窗口，再在该窗口精细求时延")
    ap.add_argument("--win-s", type=float, default=8.0)
    ap.add_argument("--step-s", type=float, default=2.0)
    args = ap.parse_args(argv)
    if args.scan:
        wins = scan_windows(args.dir, args.role_a, args.role_b, decim=args.decim,
                            win_s=args.win_s, step_s=args.step_s,
                            max_lag_ms=min(args.max_lag_ms, 50.0))
        wins = [w for w in wins if w["ncc"] > 0]
        if not wins:
            print("扫描无结果")
            return 1
        print("最佳窗口（按 NCC 排序）:")
        for w in wins[:5]:
            print("  NCC=%.3f  窗口 %.1f~%.1f s  粗测时延 %.3f ms"
                  % (w["ncc"], w["start_s"], w["end_s"], w["lag_ms"]))
        best = wins[0]
        print("→ 用窗口 %.1f~%.1f s 精细计算（decim=1）" % (best["start_s"], best["end_s"]))
        args.start = max(0.0, best["start_s"] - 1.0)
        args.end = best["end_s"] + 1.0
        args.decim = 1
    res = cross_lag(args.dir, args.role_a, args.role_b, decim=args.decim,
                    max_lag_ms=args.max_lag_ms, start_s=args.start, end_s=args.end)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    if not res.get("ok"):
        print("失败：%s" % res.get("error"))
        return 1
    print("重叠 %.2f s（%d 点 @ %.0f Hz）" % (res["overlap_s"], res["n_points"], res["rate_hz"]))
    print("互相关峰值 NCC = %.3f" % res["peak_ncc"])
    print("时延：%s" % res["lag_sign"])
    for tag in ("clock_a", "clock_b"):
        c = res.get(tag)
        if c:
            print("%s 钟差斜率 %.2f ppm（σ %.0f ns，跨度 %.0f s）"
                  % (tag, c["slope_ppm"], c["jitter_ns_std"], c["span_s"]))
    return 0




def scan_windows(dirpath, role_a="muzzle", role_b="base", decim=10,
                 win_s=8.0, step_s=2.0, max_lag_ms=20.0):
    """扫全文件，找出「两路确实在感受同一段运动」的窗口。

    存在的理由：共同激励不一定落在振幅最大的那几秒（2026-11-06 实测：
    按峰值 RMS 选窗得到 NCC 0.26，换个窗口同一条数据是 NCC 0.998）。
    直接信峰值 RMS 会把「各自乱动」当成同步结果。
    """
    meta = record_mod.load_meta(dirpath)
    ta, va = _series(dirpath, role_a, meta, decim=decim)
    tb, vb = _series(dirpath, role_b, meta, decim=decim)
    if not ta or not tb:
        return []
    rate_a = (len(ta) - 1) / (ta[-1] - ta[0]) if len(ta) > 1 and ta[-1] > ta[0] else DECIM_HZ
    rate_b = (len(tb) - 1) / (tb[-1] - tb[0]) if len(tb) > 1 and tb[-1] > tb[0] else DECIM_HZ
    rate = min(rate_a, rate_b)
    ga, wa = _interp_times(ta, va, rate)
    gb, wb = _interp_times(tb, vb, rate)
    n = min(len(wa), len(wb))
    wa, wb = wa[:n], wb[:n]
    w = int(round(win_s * rate))
    step = max(1, int(round(step_s * rate)))
    max_lag = max(1, int(round(max_lag_ms / 1000.0 * rate)))
    out = []
    start = 0
    while start + w <= n:
        seg_a = _norm(wa[start:start + w])
        seg_b = _norm(wb[start:start + w])
        best = None
        for lag in range(-max_lag, max_lag + 1):
            if lag >= 0:
                a, b = seg_a[lag:], seg_b[:w - lag]
            else:
                a, b = seg_a[:w + lag], seg_b[-lag:]
            m = min(len(a), len(b))
            if m < w // 2:
                continue
            c = sum(x * y for x, y in zip(a[:m], b[:m])) / m
            if best is None or c > best[0]:
                best = (c, lag)
        if best is not None:
            out.append({"start_s": round(start / rate, 2),
                        "end_s": round((start + w) / rate, 2),
                        "ncc": round(best[0], 4),
                        "lag_ms": round(-best[1] / rate * 1000.0, 3)})
        start += step
    out.sort(key=lambda r: -r["ncc"])
    return out


if __name__ == "__main__":
    sys.exit(main())
