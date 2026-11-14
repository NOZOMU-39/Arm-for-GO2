#!/usr/bin/env python3
"""IMU 双路「本地采集速率」跟随采样（只读；只调 imu_ctl status，不动 daemon）

干什么
------
每 step 秒读一次 `imu_ctl --json status`，用 frames 计数差算每路真实 fps，
同时记 reconnects / idle_s / crc_bad / state。**判死活只看 frames 是否在涨**：
service active 不代表有数（CH340 楔死时 daemon 仍在跑、并在 ~4 s 一轮地重连）。

用法（Jetson 上，imu-daemon 已在跑）
----------------------------------
  python3 imu_rate_trace.py 120 5 /tmp/claude/imu_trace.txt

输出：每路的覆盖时长、采样次数、稳定窗口（同一 reconnect 计数内）fps min/mean/max、
重连增量、帧增量；明细行格式 `时间 role 设备 frames reconnects idle_s crc state`。

基线（2026-11-14 21:12–21:15，与电机 120 s 同一时窗）
--------------------------------------------------
  base /dev/ttyUSB2、muzzle /dev/ttyUSB3：115.1 s 内 992.0 / 1000.0 / 1008.9 fps，重连 +0，
  帧差各 +115088（≈999.9 fps/路）；ROS 侧 /imu/*/data_raw 1006.5 / 1000.7 Hz、status 4.99 Hz。
  同一台机当天的故障态：frames 冻结（34347/33737）、reconnects 每 ~4 s +1、
  journal 每 3.4 s 刷「无新帧：开始自动重连」→ 按 CH340 SOP（ch340_recover.py + 重启 daemon）恢复。
"""
import json
import subprocess
import sys
import time

IMUCTL = "/home/nvidia/ROS2/arm_ws/install/imu_hi12s2/lib/imu_hi12s2/imu_ctl"
dur = float(sys.argv[1]) if len(sys.argv) > 1 else 120.0
step = float(sys.argv[2]) if len(sys.argv) > 2 else 5.0
out = sys.argv[3] if len(sys.argv) > 3 else "/tmp/claude/imu_trace.txt"

rows = []
t0 = time.time()
while time.time() - t0 < dur:
    t = time.time()
    p = subprocess.run([IMUCTL, "--json", "status"], capture_output=True, text=True)
    try:
        d = json.loads(p.stdout)
    except Exception as e:  # noqa: BLE001 —— daemon 没起/忙，报一行继续，不中断整段测量
        print("status 解析失败:", e, p.stdout[:200])
        time.sleep(step)
        continue
    for x in d["devices"]:
        rows.append((t, x["role"], x["dev"], int(x["frames"]), int(x["reconnects"]),
                     float(x["idle_s"]), int(x["driver"]["crc_bad"]), x["state"]))
    time.sleep(max(0.0, step - (time.time() - t)))

with open(out, "w", encoding="utf-8") as f:
    for r in rows:
        f.write("%.3f %s %s %d %d %.2f %d %s\n" % r)

by = {}
for r in rows:
    by.setdefault(r[1], []).append(r)
for role in sorted(by):
    rs = by[role]
    # 只在 reconnect 计数不变的相邻两点之间算 fps，免得把重连空转算成 0 Hz
    rates = []
    for a, b in zip(rs, rs[1:]):
        dt = b[0] - a[0]
        if b[4] == a[4] and dt > 0:
            rates.append((b[3] - a[3]) / dt)
    if rates:
        print("%-7s %s 覆盖 %.1fs 采样 %d 次 | 稳定窗口 fps min/mean/max = %.1f / %.1f / %.1f | "
              "重连 +%d | 帧差 +%d" % (role, rs[0][2], rs[-1][0] - rs[0][0], len(rs),
                                       min(rates), sum(rates) / len(rates), max(rates),
                                       rs[-1][4] - rs[0][4], rs[-1][3] - rs[0][3]))
    else:
        print("%-7s 无稳定窗口（采样期间一直在重连）重连 +%d —— 按 CH340 SOP 恢复"
              % (role, rs[-1][4] - rs[0][4]))
