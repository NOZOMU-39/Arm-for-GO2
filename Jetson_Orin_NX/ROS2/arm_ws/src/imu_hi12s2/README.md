# imu_hi12s2 — HIPNUC HI12S2-MI1-000 驱动（UART / 0x91）

只负责和这台设备说话。身份、花名册、时间戳契约、录制格式都在 imu_core，这里不重复。

## 它管什么

| 模块 | 作用 |
|---|---|
| protocol | 0x91 帧：CRC-16/XMODEM、切帧（伪帧头重同步，payload 上限 128 B）、解析；纯逻辑，可单测 |
| link | 串口：裸 os 加 termios（Jetson 上没有 pyserial），lflag 全清，静音与恢复，带硬截止的 ASCII 命令 |
| driver | Hi12s2Driver：实现 imu_core.ImuDriver；read_records() 是 1 kHz 快路径（一次 unpack 直接出 64 B 记录） |
| daemon | 常驻采集进程：单线程 select 读两路、环形缓冲、录制、配额、控制 socket、给 ROS 节点推流 |
| ctl | 命令行控制端：imu_ctl status / record / dump / sessions / keep / quota / rescan / shutdown |
| ros_node | ROS 2 发布节点：订阅 daemon 的 socket，发 /imu/{role}/data_raw 与 5 Hz /imu/{role}/status，不碰串口 |
| identify_cli | imu_identify：认设备、派岗位、动臂判别、写花名册 |
| motion_probe | 分秒运动统计（现场判别用） |

## 主力用法

```bash
source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
imu_daemon                 # 起采集（串口唯一主人）
imu_ctl status             # 两路 streaming？crc_bad？帧数涨不涨
imu_ctl record start --tag 实验名
imu_ctl record stop
imu_ctl sessions           # 列录制
imu_ctl keep <目录名>       # 保护不被配额删
imu_ctl dump --last 30     # 倒带最近 30 s
imu_ctl rescan             # 拔插后重扫
imu_ctl shutdown           # 退出
```

ROS 侧：

```bash
ros2 launch imu_bringup imu.launch.py
ros2 topic hz /imu/muzzle/data_raw --window 100
```

## 掉线自己会回来

拔插线、USB 口重新枚举之后不用重启 daemon：它发现设备节点消失，或者 3 秒没有新帧，就会按这台设备原来的 USB 物理口去找，找到后再用 UUID 确认是同一台，然后接着采集。实测从拔到恢复约 7 秒。录制中的那一档不会换文件，中断的那几秒在数据的 sys_time 上表现为一个跳变。

如果日志写「打开 xxx 超时：疑似 CH340 楔死，停止自动重连」，那是芯片进入死锁、daemon 主动停手了：先跑 ch340_recover.py，再 imu_ctl rescan。

## 识别与绑定（装机或换件时用）

```bash
cd ~/ROS2/arm_ws/src
export PYTHONPATH=$PWD/imu_core:$PWD/imu_hi12s2

python3 -m imu_hi12s2.identify_cli                 # 谁在哪个口、UUID 多少、当前岗位
python3 -m imu_hi12s2.identify_cli --listen 6      # 采 6 s 给动臂判别建议（要先动一下臂）
python3 -m imu_hi12s2.identify_cli --bind uuid:243173AE3CCD8701=muzzle
```

花名册默认在 ~/.config/imu/imu_roles.json，可以用 --roster 指定别处。

## 安全说明

- daemon 在跑的时候不要用识别工具：识别会 open 串口，与 daemon 抢端口，还可能把 CH340 弄成死锁。先 imu_ctl shutdown 再识别。
- 识别工具不改设备配置（不写波特率、不改输出周期），唯一的写操作是你显式 --bind 时写花名册。
- open 和 close 本身就会触发 CH340 wedged。恢复命令：`echo 1 | sudo -S python3 ~/imu_probe/baseline/ch340_recover.py`（hub-first、零 open、禁 reset 芯片）。

## 状态

- M0–M5 完成（2026-11-07）：协议 9 个单测通过；真机双路 1000 fps、零丢帧、CRC 0；身份四场景（换口 / 换顺序 / 单插 / 全拔重插）实测通过；ROS 两个话题各 200 Hz 验收。
- 状态话题（2026-11-11）：`/imu/<role>/status` 5 Hz JSON（温度/质量位/UUID 等），供 tcp_gateway 合并进 0x06 遥测进界面；`status_hz` 参数默认 5.0。
- 未做：P3 标定与坐标系定案（base 的岗位绑定仍是装机前的临时判定，固定到 X8 定子侧后需要复验）。
