# -*- coding: utf-8 -*-
"""静态标定（P3）：吃一段静止录制，出零偏、噪声底、Allan 方差、温漂。

输入是 daemon 录的会话目录（见 record.py 的数据契约），**只读**，不改原始数据。
输出一份 JSON（schema=imu-calib-v3 里的 v1）+ 一张人读表。

能算什么、不能算什么（别超范围解读）：
  * 陀螺零偏：三轴均值（deg/s）——陀螺零偏与姿态无关，这个是干净的。
  * 加计**只能报均值，不能报零偏**：静止时加计测到的是「重力投影 + 零偏」，
    没有已知水平姿态就分不开（2026-11-08 用户纠正：狗趴着时整机就倾斜，
    反推的倾角既不是安装偏置、也不能当启动基准）。所以表里写「加计均值」。
  * 噪声底：逐轴标准差；陀螺另给角度随机游走 ARW（deg/sqrt(hr)）。
  * Allan 方差：重叠式（overlapping）计算，tau 取 2 的幂；给出最小 ADEV 与
    零偏不稳定性估计 BI ≈ min(ADEV)/0.664（IEEE 常用近似）。**要可信的 BI 需要
    数小时静止数据**，10 分钟只够看 1~100 s 这一段，报告里会标注覆盖到的 tau 范围。
  * 温漂：按分钟分箱，做「陀螺零偏 ~ 温度」线性回归，给斜率（dps/℃）与相关系数。

不做：量程/带宽/URFR 的读取（那要现场查设备，见 imu_hi12s2.identify_cli），
也不做跨天重复性（需要多天数据）。

跑法：
    python3 -m imu_core.calib <会话目录>                    # 两路都算，打印表
    python3 -m imu_core.calib <会话目录> --json /tmp/c.json
    python3 -m imu_core.calib <会话目录> --roles base        # 只算一路
"""
import argparse
import json
import math
import os
import struct
import sys

SCHEMA = "imu-calib-v1"
REC = struct.Struct("<QII3f3f4fHb5x")


def read_records(path):
    """读定长记录流，返回 (t_ns 列表, ts_ms 列表, acc 列表, gyr 列表, temp 列表)。"""
    t_ns, ts_ms, acc, gyr, temp = [], [], [], [], []
    with open(path, "rb") as fh:
        data = fh.read()
    n = len(data) // REC.size
    unpack = REC.unpack_from
    for i in range(n):
        r = unpack(data, i * REC.size)
        t_ns.append(r[0])
        ts_ms.append(r[2])
        acc.append((r[3], r[4], r[5]))
        gyr.append((r[6], r[7], r[8]))
        temp.append(r[14])
    return t_ns, ts_ms, acc, gyr, temp


def _mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def _std(xs, mu=None):
    if len(xs) < 2:
        return 0.0
    mu = _mean(xs) if mu is None else mu
    return math.sqrt(sum((x - mu) ** 2 for x in xs) / (len(xs) - 1))


def _col(rows, k):
    return [r[k] for r in rows]


def allan_adev(xs, dt, max_taus=24):
    """重叠式 Allan 偏差 ADEV(tau)，tau 取 dt*2^k，用累积和算，O(N) per tau。"""
    n = len(xs)
    if n < 16:
        return [], []
    cs = [0.0]
    s = 0.0
    for x in xs:
        s += x
        cs.append(s)
    taus, adev = [], []
    for k in range(0, max_taus):
        step = 1 << k
        if step * 4 > n:
            break
        m = n // step
        clique = [(cs[(i + 1) * step] - cs[i * step]) / step for i in range(m)]
        acc = 0.0
        cnt = 0
        for i in range(len(clique) - 1):
            d = clique[i + 1] - clique[i]
            acc += d * d
            cnt += 1
        if cnt:
            taus.append(step * dt)
            adev.append(math.sqrt(acc / (2.0 * cnt)))
    return taus, adev


def _interp_at(taus, adev, target):
    """在 log-log 上线性插值取 tau=target 的 ADEV。"""
    if not taus:
        return None
    for i in range(len(taus) - 1):
        if taus[i] <= target <= taus[i + 1]:
            x0, x1 = math.log(taus[i]), math.log(taus[i + 1])
            y0, y1 = math.log(adev[i]), math.log(adev[i + 1])
            t = (math.log(target) - x0) / (x1 - x0)
            return math.exp(y0 + t * (y1 - y0))
    return None


def temperature_drift(t_ns, gyr, temp, axes=3, bin_s=60.0):
    """按 bin_s 分箱，回归每个陀螺轴零偏随温度的变化。"""
    if not t_ns:
        return {"bins": 0, "dps_per_c": [None] * axes, "r": [None] * axes}
    t0 = t_ns[0]
    buckets = {}
    for i, t in enumerate(t_ns):
        b = int((t - t0) / 1e9 / bin_s)
        acc = buckets.setdefault(b, [0.0, 0.0, 0.0, 0.0, 0])
        g = gyr[i]
        acc[0] += g[0]
        acc[1] += g[1]
        acc[2] += g[2]
        acc[3] += temp[i]
        acc[4] += 1
    keys = sorted(buckets)
    means = [[buckets[k][j] / buckets[k][4] for j in range(3)] for k in keys]
    temps = [buckets[k][3] / buckets[k][4] for k in keys]
    out = {"bins": len(keys), "dps_per_c": [], "r": []}
    if len(keys) < 3:
        out["dps_per_c"] = [None] * axes
        out["r"] = [None] * axes
        return out
    tm = _mean(temps)
    tss = sum((x - tm) ** 2 for x in temps)
    for ax in range(axes):
        ys = [m[ax] for m in means]
        ym = _mean(ys)
        if tss <= 0:
            out["dps_per_c"].append(None)
            out["r"].append(None)
            continue
        slope = sum((temps[i] - tm) * (ys[i] - ym) for i in range(len(ys))) / tss
        yss = sum((y - ym) ** 2 for y in ys)
        r = 0.0
        if yss > 0 and tss > 0:
            r = sum((temps[i] - tm) * (ys[i] - ym) for i in range(len(ys))) / math.sqrt(yss * tss)
        out["dps_per_c"].append(round(slope, 6))
        out["r"].append(round(r, 4))
    return out


def analyse_role(binpath, role, meta=None):
    t_ns, ts_ms, acc, gyr, temp = read_records(binpath)
    n = len(t_ns)
    if n < 10:
        return {"role": role, "error": "记录太少（%d 条）" % n}
    dur = (t_ns[-1] - t_ns[0]) / 1e9
    rate = (n - 1) / dur if dur > 0 else 0.0
    dt = dur / (n - 1) if n > 1 else 0.001
    gax = [_col(gyr, k) for k in range(3)]
    aax = [_col(acc, k) for k in range(3)]
    g_mean = [round(_mean(g), 6) for g in gax]
    g_std = [round(_std(gax[k], _mean(gax[k])), 6) for k in range(3)]
    a_mean = [round(_mean(a), 6) for a in aax]
    a_std = [round(_std(aax[k], _mean(aax[k])), 6) for k in range(3)]
    # 倾角：由平均比力反推（静止时比力指向天顶）
    ax, ay, az = a_mean
    norm = math.sqrt(ax * ax + ay * ay + az * az)
    roll = math.degrees(math.atan2(ay, az)) if norm else 0.0
    pitch = math.degrees(math.asin(max(-1.0, min(1.0, ax / norm)))) if norm else 0.0
    taus, adev = allan_adev(gax[0], dt)   # 只为看覆盖范围，逐轴下面再算
    per_axis = []
    for k in range(3):
        t_k, a_k = allan_adev(gax[k], dt)
        bi = min(a_k) if a_k else None
        arw = _interp_at(t_k, a_k, 1.0)
        per_axis.append({
            "tau_s": [round(t, 3) for t in t_k],
            "adev_dps": [round(v, 6) for v in a_k],
            "min_adev_dps": round(bi, 6) if bi is not None else None,
            "bias_instability_dps": round(bi / 0.664, 6) if bi is not None else None,
            "arw_dps_sqrts": round(arw, 8) if arw is not None else None,
            "arw_dps_sqrthr": round(arw * math.sqrt(3600.0), 6) if arw is not None else None,
        })
    drift = temperature_drift(t_ns, gyr, temp)
    return {
        "role": role,
        "frames": n,
        "duration_s": round(dur, 3),
        "rate_hz": round(rate, 3),
        "temperature_c": {"min": min(temp), "max": max(temp), "delta": max(temp) - min(temp)},
        "gyro": {"mean_dps": g_mean, "std_dps": g_std,
                 "rms_dps": [round(math.sqrt(m * m + s * s), 6) for m, s in zip(g_mean, g_std)],
                 "allan_max_tau_s": round(taus[-1], 3) if taus else None,
                 "axes": per_axis},
        "acc": {"mean_g": a_mean, "std_g": a_std, "norm_mean_g": round(norm, 6),
                "note": "均值含重力投影；未知姿态时不能当零偏（见模块 docstring）",
                "implied_roll_deg": round(roll, 3), "implied_pitch_deg": round(pitch, 3)},
        "temp_drift": drift,
    }


def analyse_session(dirpath, roles=None):
    meta = None
    mp = os.path.join(dirpath, "meta.json")
    if os.path.exists(mp):
        with open(mp, encoding="utf-8") as fh:
            meta = json.load(fh)
    out = {"schema": SCHEMA, "session": os.path.abspath(dirpath),
           "meta": {"tag": (meta or {}).get("tag"),
                    "created_utc": (meta or {}).get("created_utc"),
                    "duration_s": (meta or {}).get("duration_s")},
           "roles": []}
    bins = sorted(f for f in os.listdir(dirpath) if f.endswith(".bin"))
    for b in bins:
        role = os.path.splitext(b)[0]
        if roles and role not in roles:
            continue
        out["roles"].append(analyse_role(os.path.join(dirpath, b), role, meta))
    return out


def fmt_table(res):
    lines = []
    for r in res["roles"]:
        if "error" in r:
            lines.append("%-7s ERR %s" % (r["role"], r["error"]))
            continue
        lines.append("== %s ==" % r["role"])
        lines.append("  时长 %.1f s / %d 帧 / %.2f Hz" % (r["duration_s"], r["frames"], r["rate_hz"]))
        g = r["gyro"]
        a = r["acc"]
        lines.append("  陀螺零偏 [dps]      %+9.5f %+9.5f %+9.5f" % tuple(g["mean_dps"]))
        lines.append("  陀螺噪声 σ [dps]     %9.5f %9.5f %9.5f" % tuple(g["std_dps"]))
        lines.append("  加计均值 [g]（含重力投影，非零偏）  %+9.5f %+9.5f %+9.5f" % tuple(a["mean_g"]))
        lines.append("  加计噪声 σ [g]       %9.5f %9.5f %9.5f" % tuple(a["std_g"]))
        lines.append("  |a| %.4f g，反推 roll %+.2f° pitch %+.2f°"
                     % (a["norm_mean_g"], a["implied_roll_deg"], a["implied_pitch_deg"]))
        for k, ax in enumerate(g["axes"]):
            if ax["min_adev_dps"] is None:
                continue
            lines.append("  轴%d Allan: 最小 ADEV %.5f dps @tau≤%.1f s，BI≈%.5f dps，ARW %.4f dps/√hr"
                         % (k, ax["min_adev_dps"], g["allan_max_tau_s"] or 0,
                            ax["bias_instability_dps"] or 0, ax["arw_dps_sqrthr"] or 0))
        d = r["temp_drift"]
        lines.append("  温度 %.0f~%.0f ℃（Δ%+.0f），分钟分箱 %d 个"
                     % (r["temperature_c"]["min"], r["temperature_c"]["max"],
                        r["temperature_c"]["delta"], d["bins"]))
        if d["dps_per_c"][0] is not None:
            lines.append("  温漂 [dps/℃]        %+9.6f %+9.6f %+9.6f（r = %.2f/%.2f/%.2f）"
                         % (d["dps_per_c"][0], d["dps_per_c"][1], d["dps_per_c"][2],
                            d["r"][0] or 0, d["r"][1] or 0, d["r"][2] or 0))
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="IMU 静态标定（零偏/噪声/Allan/温漂）")
    ap.add_argument("session", help="会话目录，如 ~/imu_data/20261108T..._static10m")
    ap.add_argument("--roles", default="", help="只算这几路，逗号分隔（muzzle,base）")
    ap.add_argument("--json", default="", help="把结果写到这个 JSON 文件")
    args = ap.parse_args(argv)
    roles = [r.strip() for r in args.roles.split(",") if r.strip()] or None
    res = analyse_session(os.path.expanduser(args.session), roles)
    print(fmt_table(res))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=1)
        print("\nJSON -> %s" % args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
