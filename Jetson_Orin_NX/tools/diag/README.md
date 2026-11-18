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

## 口径纪律：采样率 ≠ 闭环频率，单台 ≠ 多台共总线（2026-11-15 定）

下面三组数含义完全不同，引用时必须带场景，不许混着比：

| 场景 | 来源 | 数字 | 能说明什么 |
|---|---|---|---|
| 单台独占总线 | `motor_single_probe.py`（2026-11-14） | 单问 0x92 到 488 次/s；三命令一轮 162–217 Hz 零丢 | 这台电机**自己**的应答上限 |
| 四台同总线（只读） | `arm_communication` 只读内核（2026-11-15，3 min） | #1/#2/#4 各 295/295/256 帧/s 零丢；总线 917.6 帧/s | 四台**共用一条 1 Mbps 总线**时拿到的采样率 |
| 闭环控制（读→算→写） | **尚未实测** | 只有推算值 | 不得当作测量结果引用 |

口径细节：

- "295 Hz" 是**每台三种查询合计**（0x92 124.6 + 0x9C 133.6 + 0x9A 37.3），不是每条命令 295 Hz；位置/电流各约 110–135 Hz。
- 四台同总线那组里，#3 同时被限流到 71 帧/s 且丢 18–39%；其余三台的"零丢"是在这个前提下取得的。
- 917.6 帧/s = 165,176 帧 ÷ 180 s（四台查询帧合计），是可复算的实测值，不是估算。

闭环频率推算（**模型，不是实测**）：

- 一轮 = 读位置 + 读电流 + 写一条控制帧 = 3 帧；计算按透传 ≈0.02 ms 计。
- **周期 ≈ 帧数 × 实测帧间隔**（往返 1.25–1.43 ms 小于同台间隔，不额外叠加；早前把两者相加的算法重复计入了）：
  帧间隔实测 X8-PRO/X2-7 **1.54 ms**、X6-40 **2.05 ms** → 3 帧/轮 = **≈217 Hz / ≈162 Hz**。
  实测旁证：#2 在 2.0 ms 档三命令一轮 **162.9 Hz 零丢**、#3 单台 **162.4 Hz 零丢**。
- 若 #3 保持现在的慢应答（每帧等 3.27 ms）而不是正常回话，则 3 帧/轮 ≈ **117 Hz**。
- 若一轮只需 1 读 + 1 写（V4 的 `0x9C` 同时带单圈角/电流/速度，多圈由软件解算），2 帧/轮 = **≈244–324 Hz**。
- 四台同总线：12 帧/轮 → 914 帧/s 时 ≈76 Hz，按 ~1300 帧/s 天花板 ≈108 Hz。
- 交叉验证：295 帧/s ÷ 3 帧 = 98 Hz，落在 76–108 区间，说明模型自洽。

未测项（不得含糊过去）：

1. **写帧从未上过总线**——0xA1/0xA2/0xA9/0xA6 一条都没发过；驱动器会不会回帧、要不要等 ACK，全未知。
2. 算法为空，计算耗时按 0 计；算法接入后循环频率会下降。
3. 调度器目前按"每条命令各自周期"排期，**没有"轮"语义**（round 屏障），读与写会错拍。
4. 只跑了 3 分钟，不是验收要求的 10 分钟。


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

## 10 分钟验收：acceptance_10min.sh

新版 `arm_communication` 的第 1 段验收一键跑（会停旧栈、跑完 trap 起回）：

```
scp acceptance_10min.sh nvidia@<jetson>:/tmp/claude/
bash /tmp/claude/acceptance_10min.sh 10
```
判据见 `ROS2/arm_ws/src/arm_communication/AGENTS.md` §五；报告落 `~/arm_sessions/last_report.json`。
被 #3 卡住时脚本照样出报告，但结论只能是「第 1 段未通过」。

## 驱动时间戳：dwtime_probe.py

`pcan_chardev.recv_ts()` 能拿到驱动打的到达时刻（`dwTime` ms + `wUsec` µs）。本脚本量它和
`time.monotonic_ns()` 的关系——也就是「我们用用户态时间戳记数据，最多会错多少」。

```
sudo systemctl stop arm-motion
PYTHONPATH=src/can_bridge python3 dwtime_probe.py --seconds 60 --ids 1,2,3,4 \
    --out /tmp/claude/dwtime.json --write-config ~/ROS2/arm_ws/config/dwtime.json
sudo systemctl start arm-motion
```

2026-11-15 实测（60 s + 30 s 两次）：

| 量 | 值 | 含义 |
|---|---|---|
| 匹配率 | 9,691 / 9,692 | 只认「本次查询对应的回复帧」 |
| `stamp_delay_sd_ns` | 65–108 µs | 用户态落盘时刻的抖动 |
| `stamp_delay` p05–p95 | ≈ 0.33 ms | 最坏偏差量级 |
| `wusec_distinct` | 1000（0–999） | 驱动确实是 µs 分辨率，不是只给毫秒 |
| `drift_ppm` | −1.0 … +1.7 | 30–60 s 窗口噪声约 ±2–7 ppm，判不出真实漂移 |

结论：录制的 `monotonic_ns()` 时间戳误差约 ±0.1–0.2 ms，10 ms 采样周期下约 1–2%；
电机帧与 IMU 直接共用 `monotonic_ns()` 即可。**常数偏置每次驱动加载/重插都会变**
（实测约 −3.721×10¹⁵ ns，驱动时间基比 monotonic 大 43 天），要跨会话对齐必须重测，
配置文件 `~/ROS2/arm_ws/config/dwtime.json` 里带 `uptime_s` 供核对。

## 现场演练：runbook_drills.md + send_one_frame.py

另外两个写命令工具：`drill_disable.py`（一键失能演练：默认只允许 #4 手腕、必须 `--yes-write`，
量回显延迟后自动发 0x81 恢复保持）与 `send_one_frame.py`（单帧，0x80/0x81/0x88）。
两者都留在核外、一次一帧、参数硬校验，不属于控制通路。

靶场当天怎么起停、怎么录、怎么收工、怎么应急，看 [runbook_field.md](runbook_field.md)——
那里是操作顺序，这里只是工具清单。

剩下两项必须用户在场的演练（物理拔 CAN、一键失能 0x80）的完整操作单在
[runbook_drills.md](runbook_drills.md)：前提检查、命令、期望值、通过判据、失败处置。

**IMU 断线的无网络现场处置**见 [runbook_imu_offline.md](runbook_imu_offline.md)：30 秒判断
（`imu_ctl status` 看 frames 是否在涨）→ 端口复位 + 重启 daemon → 换口/重启的最后手段，
以及「不要反复 rescan」等三条禁令。

写帧工具是 [send_one_frame.py](send_one_frame.py)——**只给演练用**，不是控制通路：
只允许 `0x80/0x81/0x88` 三个命令字、必须 `--yes-write`、只发一帧不重发、发完抓 200 ms 回显。

```bash
sudo systemctl stop arm-motion
PYTHONPATH=src/can_bridge python3 send_one_frame.py --id 4 --cmd 0x80 --yes-write
sudo systemctl start arm-motion
```

## 第 1 段 10 分钟验收：acceptance_10min.sh

```bash
bash acceptance_10min.sh 10
```

停旧栈 → 只读内核 `--record` → 自动判定表（逐命令 Hz/丢包、台间差距、整机 CPU、
`/proc/pcan` 新增错误）→ 无论成败 `trap` 起回 `arm-motion`。
2026-11-15 15:18–15:28 实跑：919.4 帧/s、录制零丢、#1/#4 零丢、#2 0.1–0.2%、#3 仅 30 Hz 且 `0x9C` 丢 21.8%
→ **第 1 段未通过**，卡点仍是 #3（等第二块 USB-CAN）。

## 单主预检：single_master_preflight.sh（P3-D）

新栈两个 unit 带 `Conflicts=arm-motion.service`，但那只对 systemd 管的旧栈有效；
手动起的 arm_bringup、临时探针、残留 node 它都看不见。起 systemd 新栈之前先跑：

```bash
sudo -v
bash single_master_preflight.sh
```

它只读检查：两个 unit 的互斥与只读参数（allow_write/blackbox/device、
allow_can_send/allow_joint_cmd）、三服务状态、残留进程、两路 /dev/pcanusb* 的 fuser、
8888 监听、/proc/pcan 基线；任一失败退出码 1，不改系统。起栈前落基线、跑完对比用
`--baseline-out` / `--compare`。用法、检查项与双主演练见
[single_master_preflight.md](single_master_preflight.md)。
台架起停的前后检查仍走 stack_preflight.sh。

