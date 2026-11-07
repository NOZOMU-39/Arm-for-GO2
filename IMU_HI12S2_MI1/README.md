# IMU 双端测量（HIPNUC HI12S2-MI1）

两枚 6 轴 IMU：一枚装在机械臂末端（**muzzle**，枪口端），一枚装在 **X8 底座定子侧**（**base**，基座端）。Jetson 上有一支常驻程序同时以 1000 Hz 读它们，给出带统一时间戳的姿态/角速度数据——服务机械臂后坐扰动抑制的测量链（论文侧叫「测量链 P3」）。

## 它能做什么（2026-11-07 实测）

- 双路同时 **1000 fps**、零丢帧（拿设备自己的 `system_time` 步长对账）、CRC 0；
- 每帧打**同机接收时间戳**（`CLOCK_MONOTONIC`），两路可直接逐帧对齐；
- **默认不录**：不录时只在内存留最近 60 秒（约 7 MB），事后能「倒带」捞出来；
- 录制落 `~/imu_data/`，**2 GB 配额**，超了删最老的（打过 keep 的不删）；
- ROS 2 话题 `/imu/muzzle/data_raw`、`/imu/base/data_raw`（默认 200 Hz，可改 1000）；
- 两台按**出厂 UUID** 认，换 USB 口、换插拔顺序都不影响角色。

## 日常怎么用

全部在 Jetson 上操作（`ssh nvidia@192.168.31.114`，密码 `1`）。先 source 环境：

```bash
source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
```

**① 起采集（只此一条，串口归它独占）**

```bash
imu_daemon
```

起来后 `imu_ctl status` 应看到两路 `streaming`、`crc_bad=0`；日志里会有 `岗位 base <- /dev/ttyUSBx`。

**② 录一段**

```bash
imu_ctl record start --tag 我的实验      # 开始
imu_ctl record stop                     # 结束，落 ~/imu_data/
imu_ctl sessions                        # 看录了哪些
imu_ctl keep <目录名>                    # 保护这次不被配额删
```

**③ 要 ROS 话题时**

```bash
ros2 launch imu_bringup imu.launch.py
ros2 topic hz /imu/muzzle/data_raw --window 100
```

**④ 导出成 CSV**

```bash
python3 -c "from imu_core.exporter import export_csv, verify; d='/home/nvidia/imu_data/<目录>'; print(verify(d,'muzzle')); export_csv(d,'muzzle','/tmp/muzzle.csv')"
```

## 出问题了先看这三条

| 现象 | 处置 |
|---|---|
| `status` 说 streaming 但帧数不涨 | 拔插过就会这样，**重启 `imu_daemon`** |
| 打开串口报 I/O error 或卡住 | CH340 死锁：`echo 1 \| sudo -S python3 ~/imu_probe/baseline/ch340_recover.py` |
| 某一路只有 937 fps | 多半是线/插头接触不良或 HUB 口坏，换线换口，别怀疑 IMU |

**不要做的事**：任何程序自己 `open /dev/ttyUSB*`（会和 daemon 抢端口、还会触发死锁）；reset CH340 芯片本身（会把设备打下总线）。

## 深入

- AI 开发看同目录 `AGENTS.md`（协议、坑表、M0–M5 全流程、故障速查）；
- 一手资料 `Database\IMU\` 两本 PDF ＋ `CHCenter_上位机\`；
- 跨模块结论 `AI间交流\情报\03_通信与IMU.md`；
- 代码在 `Jetson_Orin_NX\ROS2\arm_ws\src\imu_core`（厂家无关）＋ `imu_hi12s2`（本型号）＋ `imu_bringup`（launch/参数）。
