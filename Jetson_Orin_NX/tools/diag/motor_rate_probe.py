#!/usr/bin/env python3
"""逐台电机「本地采集速率」探针（只读；不往总线发任何帧，不改变任何状态）

干什么
------
统计 Jetson 侧每台电机**各自的**真实采集速率与丢帧，用来回答
「靶场实验前，每台电机的数据够不够用」。旁听两条已有的 ROS 话题：

  /arm/can/tx  arm_controller 发往总线的每一帧（can_id=0x140+id, data[0]=命令字）
  /arm/can/rx  can_bridge 收到的每一帧（V3 回 0x140+id；V4/V4.3/V4.4 回 0x240+id）

按 (电机号, 命令字) 计数即可得到每台的查询率、回复率、丢失率与角度采样间隔；
再用 /arm/status 的 rx_frames 累计值交叉校验「探针自己有没有漏收」。

轮询一轮 = 每台连发 3 条查询（见 controller_node.POLL_CMDS）：
  0x9A 温度/电压/抱闸/错误字 · 0x9C 温度/电流/速度(+V4 单圈角) · 0x92 多圈角
所以「每台采样率」= 0x92 回复率 = 一轮轮询的频率；三个量各自还有自己的回复率。

用法（Jetson 上，栈已经在跑，单主不动）
--------------------------------------
  source /opt/ros/humble/setup.bash
  source ~/ROS2/arm_ws/install/setup.bash
  python3 motor_rate_probe.py 120 /tmp/claude/motor_rate.json

基线（2026-11-14 21:1x，chardev+serial+poll_ms=20+gap_ms=1.5，界面在线、IMU 双路 1 kHz 同时跑）
--------------------------------------------------------------------------------------------
  总线 tx≈465–471 帧/s、rx≈433 帧/s；每台一轮 ≈25.5 ms → 39.1–39.2 Hz（不是 50 Hz）
  #1/#2/#4 0x92 39.2 Hz（丢 0%）、#3 0x92 36.7–38.0 Hz（丢 3–5%）
  #3 0x9C 31.5–33.9 Hz（丢 13–20%）、#3 0x9A 仅 14.1–14.8 Hz（丢 62–64%）
  #2 0x9A/0x9C 36.4–37.2 Hz（丢 4–6%）；#3 帧间 σ 6.9 ms、最大间隔 99 ms
  IMU 停摆时同配置曾测到 41.7 Hz → 该速率随整机负载浮动（IMU 1 kHz + 界面在线约 −6%）
"""
import json
import sys
import time
from collections import Counter, defaultdict

import rclpy
from rclpy.node import Node
from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy

from arm_interfaces.msg import ArmStatus, CanFrame, MotorState

DUR = float(sys.argv[1]) if len(sys.argv) > 1 else 60.0
OUT = sys.argv[2] if len(sys.argv) > 2 else "/tmp/claude/motor_rate.json"
# 每轮轮询的三条查询（与 arm_controller POLL_CMDS 一致）
CMDS = ((0x9A, "9A"), (0x9C, "9C"), (0x92, "92"))


def qos():
    """RELIABLE + 大 depth：旁听 500 帧/s 的二进制话题时不丢包（实测已交叉校验）"""
    return QoSProfile(depth=1000, history=HistoryPolicy.KEEP_LAST,
                      reliability=ReliabilityPolicy.RELIABLE)


def stamp_f(m):
    s = m.header.stamp
    return s.sec + s.nanosec * 1e-9


class Probe(Node):
    def __init__(self):
        super().__init__("motor_rate_probe")
        self.tx = defaultdict(int)
        self.rx = defaultdict(int)
        self.samp = defaultdict(list)      # 每台 0x92 回复的到达时刻
        self.status_first = None
        self.status_last = None
        self.mstate = Counter()            # (id, angle_src, online) -> 次数
        self.mstate_err = Counter()        # (id, error) -> 次数
        q = qos()
        self.create_subscription(CanFrame, "/arm/can/tx", self.on_tx, q)
        self.create_subscription(CanFrame, "/arm/can/rx", self.on_rx, q)
        self.create_subscription(ArmStatus, "/arm/status", self.on_status, q)
        self.create_subscription(MotorState, "/arm/motor_states", self.on_state, q)

    def on_tx(self, m):
        self.tx[(m.can_id - 0x140, int(m.data[0]))] += 1

    def on_rx(self, m):
        cid = m.can_id
        if 0x140 <= cid <= 0x15F:       # V3(X8) 回复沿用请求 ID
            mid = cid - 0x140
        elif 0x240 <= cid <= 0x25F:     # V4/V4.3/V4.4 回复 0x240+id
            mid = cid - 0x240
        else:
            return
        cmd = int(m.data[0])
        t = stamp_f(m) or time.time()   # header.stamp 由 can_bridge 在到达时打的钟
        self.rx[(mid, cmd)] += 1
        if cmd == 0x92:
            self.samp[mid].append(t)

    def on_status(self, m):
        rec = (time.time(), int(m.tx_frames), int(m.rx_frames), int(m.mode))
        if self.status_first is None:
            self.status_first = rec
        self.status_last = rec

    def on_state(self, m):
        self.mstate[(int(m.motor_id), int(m.angle_src), bool(m.online))] += 1
        if int(m.error):
            self.mstate_err[(int(m.motor_id), int(m.error))] += 1


def main():
    rclpy.init()
    n = Probe()
    deadline = time.time() + 10
    while time.time() < deadline and n.count_publishers("/arm/can/rx") == 0:
        rclpy.spin_once(n, timeout_sec=0.2)
    if n.count_publishers("/arm/can/rx") == 0:
        print("ERROR: /arm/can/rx 没有发布者——臂栈没在跑？先查 arm-telemetry / 手动 motion 栈")
        n.destroy_node()
        rclpy.shutdown()
        return 2

    t0 = time.time()
    while time.time() - t0 < DUR:
        rclpy.spin_once(n, timeout_sec=0.05)
    span = time.time() - t0
    mids = sorted({m for (m, _c) in list(n.tx) + list(n.rx)})

    out = {"span_s": round(span, 2), "motors": {}, "cross_check": {}}
    tx_total = rx_total = 0
    for mid in mids:
        d = {}
        for cmd, name in CMDS:
            ntx = n.tx.get((mid, cmd), 0)
            nrx = n.rx.get((mid, cmd), 0)
            tx_total += ntx
            rx_total += nrx
            d[name] = {"tx": ntx, "rx": nrx,
                       "tx_hz": round(ntx / span, 2),
                       "rx_hz": round(nrx / span, 2),
                       # 负值 = 窗口边界上的 1–2 帧差，按 0 处理
                       "loss_pct": round(100.0 * (1 - nrx / ntx), 2) if ntx else None}
        st = n.samp.get(mid, [])
        if len(st) > 2:
            gaps = sorted((st[i + 1] - st[i]) * 1e3 for i in range(len(st) - 1))
            mean = sum(gaps) / len(gaps)
            d["angle"] = {"hz": round(len(st) / span, 2),
                          "dt_mean_ms": round(mean, 2),
                          "dt_std_ms": round((sum((x - mean) ** 2 for x in gaps) / len(gaps)) ** 0.5, 2),
                          "dt_p05_ms": round(gaps[int(0.05 * (len(gaps) - 1))], 2),
                          "dt_p95_ms": round(gaps[int(0.95 * (len(gaps) - 1))], 2),
                          "dt_max_ms": round(gaps[-1], 2),
                          "gaps_gt_2x": sum(1 for x in gaps if x > 2 * mean)}
        out["motors"][str(mid)] = d
    out["bus"] = {"tx_hz": round(tx_total / span, 1), "rx_hz": round(rx_total / span, 1)}

    # 交叉校验：控制器自己的 rx 计数（1 Hz）/ 本探针计数 —— 判断旁听有没有漏收
    if n.status_first and n.status_last:
        f, l = n.status_first, n.status_last
        d_rx = l[2] - f[2]
        out["cross_check"] = {
            "controller_rx_delta": d_rx, "probe_rx_count": rx_total,
            "probe_miss_pct": round(100.0 * (1 - rx_total / d_rx), 2) if d_rx else None,
            "controller_tx_counter_delta": l[1] - f[1],
            "probe_tx_count": tx_total,
            "status_window_s": round(l[0] - f[0], 2),
            "mode": l[3],
            "motor_states": {"%s/src%s/online%s" % k: v for k, v in sorted(n.mstate.items())},
            "motor_states_error": {"%s/err%s" % k: v for k, v in sorted(n.mstate_err.items())},
        }

    with open(OUT, "w", encoding="utf-8") as fp:
        json.dump(out, fp, ensure_ascii=False, indent=1)

    print(f"窗口 {span:.1f}s 总线 tx={out['bus']['tx_hz']}/s rx={out['bus']['rx_hz']}/s")
    print("电机  角度Hz  dt均/σ/p95/max(ms)  9A(丢%)  9C(丢%)  92(丢%)")
    for mid in mids:
        d = out["motors"][str(mid)]
        a = d.get("angle", {})
        print(f" #{mid}  {a.get('hz', 0):6.2f}  {a.get('dt_mean_ms', '-')}/{a.get('dt_std_ms', '-')}/"
              f"{a.get('dt_p95_ms', '-')}/{a.get('dt_max_ms', '-')}   "
              f"{d['9A']['rx_hz']:5.1f}({d['9A']['loss_pct']:5.2f}%)  "
              f"{d['9C']['rx_hz']:5.1f}({d['9C']['loss_pct']:5.2f}%)  "
              f"{d['92']['rx_hz']:5.1f}({d['92']['loss_pct']:5.2f}%)")
    cc = out["cross_check"]
    print(f"交叉校验: 控制器 rx+{cc.get('controller_rx_delta')} vs 探针 {cc.get('probe_rx_count')} "
          f"(探针漏收 {cc.get('probe_miss_pct')}%)  mode={cc.get('mode')}")
    print("motor_states 分布:", cc.get("motor_states"))
    print("motor_states 异常:", cc.get("motor_states_error") or "无")
    print("JSON ->", OUT)
    n.destroy_node()
    rclpy.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
