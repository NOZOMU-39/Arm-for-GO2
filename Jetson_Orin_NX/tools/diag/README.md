# 手柄 ↔ 电机变化记录（诊断用）

只读诊断，不发任何控制命令。Jetson 上运行：

```bash
source /opt/ros/humble/setup.bash
source /home/nvidia/ROS2/arm_ws/install/setup.bash
python3 hand_motor_log.py --out /tmp/claude/armgo2/hand_motor.jsonl
```

记录内容：`/dev/input/js0` 原始按键/轴、`/arm/gamepad_event` 解码动作、
`/arm/remote_cmd`、`/arm/cmd_result`、`/arm/motor_states`、`/arm/status`。
所有行共用 `t_mono`，可以直接看“按了什么→发了什么→电机怎么变”。

停止后生成摘要：

```bash
python3 hand_motor_report.py /tmp/claude/armgo2/hand_motor.jsonl
```

摘要包含：原始轴/按键分布（方向键、加速键到底是什么编号）、手柄动作计数、
点动命令间隔、cmd_result 拒绝、每台电机的速度/位置步长、stop 后 0.6 s 内位移。
注意：这是**诊断日志**，不是控制链的一部分；日志文件会持续增长，复现完即可停止。

# 采样频率测量（只读）

两个探针都只旁听已有话题，不发任何 CAN 帧、不改任何状态，臂栈不用停。

## 逐台电机：motor_rate_probe.py

```bash
source /opt/ros/humble/setup.bash
source /home/nvidia/ROS2/arm_ws/install/setup.bash
python3 motor_rate_probe.py 120 /tmp/claude/motor_rate.json
```

按 (电机号, 命令字) 统计 `/arm/can/tx` 与 `/arm/can/rx`：每台 0x9A（电压/温度/错误字）、
0x9C（电流/速度）、0x92（多圈角）各自的发送率、回复率、丢失率，以及角度采样的
dt 均/σ/p95/max。末尾用 `/arm/status` 的 rx_frames 做交叉校验，确认探针自己没漏收。
判读要点：**每台的"采样率"看 0x92 那一列**；丢失率明显的那台，对应量在该速率上不可信。

## 双路 IMU：imu_rate_trace.py

```bash
python3 imu_rate_trace.py 120 5 /tmp/claude/imu_trace.txt
```

每 5 s 读一次 `imu_ctl --json status`，用 frames 差算两路真实 fps，并记重连次数、idle。
**判 IMU 死活只看 frames 是否在涨**：CH340 楔死时 daemon 仍在 active、每 4 s 重连一次，
界面看到的就是"IMU 不在线"；按 Jetson 领域 AGENTS 的 CH340 SOP 恢复。

## 2026-11-14 实测基线

界面在线、IMU 双路 1 kHz 同时跑、`poll_ms=20 + gap_ms=1.5`：

| 对象 | 实际速率 | 备注 |
|---|---|---|
| 电机 #1 / #2 / #4 角度(0x92) | 39.1–39.2 Hz | 丢包 0% |
| 电机 #3 角度(0x92) | 36.7–38.0 Hz | 丢 3–5%，帧间 max 99 ms |
| #3 电流/速度(0x9C) | 31.5–33.9 Hz | 丢 13–20% |
| #3 电压/温度/错误字(0x9A) | 14.1–14.8 Hz | 丢 62–64% |
| IMU base / muzzle | 1000.0 / 1000.0 Hz | reconnects 0、crc 0 |
| ROS /imu/*/data_raw | 1006.5 / 1000.7 Hz | status 4.99 Hz |

即现行"50 Hz 档"实际是 ~39 Hz；IMU 停摆时同一配置能到 41.7 Hz，速率随整机负载浮动。

# 单台电机应答上限：motor_single_probe.py

> 与上面两个"只旁听"的探针不同，**这个要独占总线**：先把运动栈停干净。

```bash
# 一键：停栈 → 逐台测 → 起栈（内部就是下面的顺序）
bash /home/nvidia/.../tools/diag/run_single_probe.sh

# 或者手动
echo 1 | sudo -S systemctl stop arm-motion     # 必须 systemctl stop（见下）
python3 motor_single_probe.py --motors 1,2,3,4 --dur 2 --out /tmp/claude/single.json
echo 1 | sudo -S systemctl start arm-motion
```

**必须先 `systemctl stop arm-motion`，不能 `kill`**：该 unit 是 `Restart=always` /
`RestartSec=5`，kill 之后 5 s 就被 systemd 拉回来，变成两个主抢总线，测到的全是
"两家互相踩"的垃圾（2026-11-14 第一轮就是这么废掉的）。

它做什么：逐台单独轮询（其余三台不发言），每台扫两组：
`single`＝只问 0x92，帧间隔 10→2 ms；`triple`＝9A→9C→92（与生产同构），帧间隔 3→1.5 ms。
每个点输出发送率、回复率、丢失率、往返时延（均值/p95/max）。**判读：找零丢失的最快档**，
那就是"这台电机单独在总线上时我们问得动的上限"；把它和生产的 39 Hz 一对比，就知道
39 Hz 里多少是程序选的、多少是硬件不行。

结果依赖 `pcan_chardev.py`（仓库真源 `ROS2/arm_ws/src/can_bridge/can_bridge/pcan_chardev.py`）；
脚本会先找同目录副本，找不到就扫 `~/ROS2/arm_ws/install/can_bridge/lib/python*/site-packages`。
板上跑时若报找不到，`scp` 一份到脚本同目录即可。

## 2026-11-14 单台实测基线

单命令 0x92：四台都能到 **488 次/s（2.0 ms 间隔）零丢**，往返时延 ≈1.25–1.43 ms。

三命令一轮（自身帧间隔）：

| 电机 | 零丢上限 | 压到 1.5 ms 时 |
|---|---|---|
| #1 X8-PRO | 216.6 Hz @1.5 ms | 0% 丢 |
| #2 X6-40 | 162.9 Hz @2.0 ms | ~50% 丢 |
| #3 X6-40 | 162.4 Hz @2.0 ms | ~50% 丢 |
| #4 X2-7 | 216.6 Hz @1.5 ms | 0% 丢 |

结论：
1. **39 Hz 是程序选的工作点，不是硬件上限**——单台有 4–5 倍余量。
   算式：12 帧（4 台 × 3 命令）×（1.5 ms 刻意间隔 + ~0.62 ms ROS/Python 开销）＝25.5 ms。
2. **X6-40（#2/#3）需要 ≥2 ms 的自身帧间隔**，X8-PRO/X2-7 只要 1.5 ms。
3. `serial` 调度是按台成组发的（`controller_node.py:265-275`），同一台三帧只隔 1.5 ms，
   正好踩在 X6-40 的 2 ms 门槛下面——这是 #3 的 0x9A 丢 62% 的直接解释，不是 #3 坏了。
   现成的 `schedule:=interleaved`（`controller_node.py:247-264`，同台间隔＝全局×电机数，
   20 ms 周期下约 6.7 ms）理论上能解，但**尚未真机验证**。
