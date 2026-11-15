# 靶场操作单（新栈只读：界面看得见 + 原始数据同时落盘）

> 这份只讲"到了场地怎么用"，不讲为什么。判据与设计在 `arm_communication/AGENTS.md`，
> 演练（拔线/失能）另见 `runbook_drills.md`——**那两项必须在有人在场时单独做，不要和靶场实验混在一起。**

## 一、出发前（在实验室做完）

```bash
# 1) 标定是最新的吗？换过电机/减速比才需要重跑；否则跳过
sudo systemctl stop arm-motion && arm_calibrate --registry config/registry.json \
     --profile config/profile.json && sudo systemctl start arm-motion

# 2) 驱动时间戳偏移（换过 USB 口、重插过 CAN 盒才需要）
sudo systemctl stop arm-motion && PYTHONPATH=src/can_bridge python3 \
     tools/diag/dwtime_probe.py --seconds 30 --write-config config/dwtime.json && \
     sudo systemctl start arm-motion

# 3) 磁盘：至少留 1 GB 余量；旧的实验先导出再删
arm_session quota
```

## 二、到场：上电后先做健康检查（2 分钟）

```bash
systemctl is-active imu-daemon          # 期望 active
imu_ctl status | grep -E "frames|reconnects"   # frames 必须在涨、reconnects=0
ls /dev/pcanusb32                       # 期望存在
awk '/^32/{print $10}' /proc/pcan       # errors，记下当前值
```

IMU 若 `frames` 不动、`reconnects` 每秒涨：按 `Jetson_Orin_NX/AGENTS.md` 的 CH340 手法恢复
（`~/imu_probe/baseline/ch340_recover.py` → 重启 `imu-daemon`），**别急着怀疑软件**。

## 三、起新栈（只读 + 录制 + IMU 同一进程）

设备只能被一个进程占用，所以必须先停旧栈：

```bash
sudo systemctl stop arm-motion
cd ~/ROS2/arm_ws && source install/setup.bash
PYTHONPATH=src/arm_communication:src/arm_controller:src/arm_protocol:src/can_bridge \
  python3 -m arm_communication.node --ros-args \
    -p record:=true -p imu:=true -p tag:=range_$(date +%H%M) -p keep:=false
```

- 界面照常连 8888（`tcp_gateway` 单独起，`allow_can_send=false`），数据会正常刷新；
- 录制目录：`~/arm_sessions/<时间戳>_<tag>/`，含 `motors.bin`、`report.json`、`imu/<时间戳>_imu/`；
- **要"这段一定不能删"就加 `-p keep:=true`**（或事后 `arm_session keep <会话名>`）；
- 默认每 10 分钟约 **120 MB**（电机 110 MB + IMU 两路 ~10 MB），5 GiB 配额约 7 小时。

长期跑用 systemd drop-in（避免 SSH 断开）：

```bash
sudo systemctl edit arm-communication
# [Service]
# ExecStart=
# ExecStart=/bin/bash -lc 'source ~/ROS2/arm_ws/install/setup.bash && \
#   PYTHONPATH=~/ROS2/arm_ws/src/arm_communication:~/ROS2/arm_ws/src/arm_controller:~/ROS2/arm_ws/src/arm_protocol:~/ROS2/arm_ws/src/can_bridge \
#   exec python3 -m arm_communication.node --ros-args -p record:=true -p imu:=true -p tag:=range'
sudo systemctl daemon-reload && sudo systemctl start arm-communication
```

## 四、实验期间只看三件事

| 看什么 | 正常 | 异常怎么办 |
|---|---|---|
| 界面曲线 | 四台都在动、无大面积断线 | 某台停了先看 `report.json` 的那台丢包 |
| `arm_session quota` | < 80% | 先导出再删；或给关键会话 `keep` |
| `/proc/pcan` `errors` | 不变 | 变了就停实验，记下数值，别硬跑 |

**#3 的特殊性要提前知道**：它在别人发帧时答得慢，实测只有约 30 Hz、`0x9C` 丢 20% 上下。
**这不是故障态的新变化**，实验照常做，但它那一路的电流/速度数据要按"成簇缺失"处理，
后处理不能按均匀 25 ms 插值。等第二块 USB-CAN 到了再按另一套配置跑。

## 五、收工（顺序别反）

```bash
# 1) 停新栈（Ctrl-C 或 systemctl stop arm-communication），确认 report.json 已写
# 2) 交回旧栈
sudo systemctl start arm-motion && systemctl is-active arm-motion
# 3) 保护本次数据（强烈建议）
arm_session keep <本次会话名>
# 4) 导出到电脑（Windows 侧一条命令）
powershell -File Jetson_Orin_NX\tools\pull_session.ps1      # 不给 -Session 就拉最新
```

导出产物在 `D:\CodexCache\arm_sessions\<会话名>\export\`：`motors_states.csv`、`motors_frames.csv`、
`imu_*.csv`、`manifest.json`（逐台逐命令的帧间隔 median/p95/max）、`motors_states.npz`。

## 六、应急

| 现象 | 处置 |
|---|---|
| 进程挂了 / systemd 反复重启 | `journalctl -u arm-communication -n 50`；先 `systemctl start arm-motion` 恢复可用状态，再查 |
| 拔了/碰了 CAN 线 | 停进程、插回、`ls /dev/pcanusb32`、重新起；该段数据在断点处会跳变，导出时按真实时间戳看 |
| 需要立刻回旧栈 | `sudo systemctl stop arm-communication && sudo systemctl start arm-motion`（两栈互斥，不会双主） |
| 怀疑 #3 掉线 | 界面该台变灰 + `report.json` 里该台 `got` 骤降；不影响其余三台 |
