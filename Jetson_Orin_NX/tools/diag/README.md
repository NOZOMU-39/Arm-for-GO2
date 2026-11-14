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
