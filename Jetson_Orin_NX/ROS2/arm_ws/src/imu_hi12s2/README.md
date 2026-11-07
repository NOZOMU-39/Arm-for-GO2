# imu_hi12s2 — HIPNUC HI12S2-MI1-000 驱动（UART / 0x91）

> 一句话：**只负责和这台设备说话**；身份/花名册/时间戳契约/录制格式在 `imu_core`，这里不重复。

## 它管什么

| 模块 | 作用 |
|---|---|
| `protocol` | 0x91 帧：CRC-16/XMODEM、切帧（伪帧头重同步，payload 上限 128 B）、解析；纯逻辑可单测 |
| `link` | 串口：裸 `os` + `termios`（Jetson 没有 pyserial），**lflag 全清**，静音/恢复，带硬截止的 ASCII 命令 |
| `driver` | `Hi12s2Driver`：实现 `imu_core.ImuDriver`；`read_records()` 是 1 kHz 快路径（一次 unpack 直接出 64 B 记录） |
| `daemon` | **常驻采集进程**：单线程 select 读两路、环形缓冲、录制、配额、控制 socket、给 ROS 节点推流 |
| `ctl` | 命令行控制端：`imu_ctl status/record/dump/sessions/keep/quota/rescan/shutdown` |
| `ros_node` | ROS 2 发布节点：订阅 daemon socket，发 `/imu/{role}/data_raw`（不碰串口） |
| `identify_cli` | `imu_identify`：认设备、派岗位、动臂判别、写花名册 |
| `motion_probe` | 分秒运动统计（现场判别用） |

## 主力用法（M2/M4 之后）

```bash
source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
imu_daemon                 # 起采集（串口唯一主人）
imu_ctl status             # 两路 streaming? crc_bad? 帧数涨不涨
imu_ctl record start --tag 实验名
imu_ctl record stop
imu_ctl sessions           # 列录制
imu_ctl keep <目录名>       # 保护不被配额删
imu_ctl dump --last 30     # 倒带最近 30 s
imu_ctl rescan             # 拔插后重扫
imu_ctl shutdown           # 退出
```

ROS：

```bash
ros2 launch imu_bringup imu.launch.py
ros2 topic hz /imu/muzzle/data_raw --window 100
```

## 识别 / 绑定（装机或换件时用）

```bash
cd ~/ROS2/arm_ws/src
export PYTHONPATH=$PWD/imu_core:$PWD/imu_hi12s2

python3 -m imu_hi12s2.identify_cli                 # 谁在哪个口、UUID 多少、当前岗位
python3 -m imu_hi12s2.identify_cli --listen 6      # 采 6 s 给动臂判别建议（要先动一下臂）
python3 -m imu_hi12s2.identify_cli --bind uuid:243173AE3CCD8701=muzzle
```

花名册默认 `~/.config/imu/imu_roles.json`，可用 `--roster` 指定。

## 安全说明（重要）

- **daemon 在跑时不要用识别工具**：识别会 open 串口，与 daemon 抢端口，还可能把 CH340 弄成死锁。先 `imu_ctl shutdown` 再识别。
- 识别工具不改设备配置（不写波特率/输出周期），唯一写操作是显式 `--bind` 写花名册。
- **open/close 本身会触发 CH340 wedged**。恢复：`echo 1 | sudo -S python3 ~/imu_probe/baseline/ch340_recover.py`（hub-first、零 open、禁 reset 芯片）。

## 状态

- M0–M5 完成（2026-11-07）：协议 9 单测通过；真机双路 1000 fps、零丢帧、CRC 0；身份四场景（换口/换顺序/单插/全拔重插）实测通过；ROS 两话题 200 Hz 验收。
- 未做：P3 标定与坐标系定案（base 的岗位绑定仍是「装机前临时判定」，装到 X8 定子侧后需复验）。
