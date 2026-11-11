# Jetson 部署件（系统级，不在 ROS2 工作区内）

开机自启与联网相关的系统级部署件（装到 /etc、/usr/local、用户目录），源码归档在此，换机/重刷后一键恢复。

## 清单

| 文件 | 装到 | 干什么 |
|---|---|---|
| `arm-telemetry.service` | `/etc/systemd/system/` | **2026-11-11 起主用**：只读遥测栈（chardev + controller `read_only=true` + gateway `allow_joint_cmd=false`）；等 `/dev/pcanusb32`，崩溃/重启后自动拉起 |
| `jetson-performance.service` | `/etc/systemd/system/` | 在 `nvpmodel.service` 之后、IMU/臂栈之前把 CPU governor 设成 `performance`；oneshot |
| `imu-daemon.service` | `/etc/systemd/system/` | 双路 IMU 1000 Hz 常驻采集（串口唯一主人），崩溃自动拉起 |
| `imu-ros.service` | `/etc/systemd/system/` | `/imu/<role>/data_raw` 1000 Hz + `/imu/<role>/status` 5 Hz |
| `gamepad.service` | `/etc/systemd/system/` | Jetson 手柄读 `/dev/input/js0` → `/arm/remote_cmd`；只 `After=arm-telemetry`，**不要加 `Wants`**（否则手动 motion 栈运行时启动手柄会把只读栈一起拉起，抢 pcan/8888） |
| `input-map-sync.service` | `/etc/systemd/system/` | 界面映射推送到 8899，落盘 `~/.config/armgo2/input-map.json`；独立于臂栈 |
| `arm-stack.service` | `/etc/systemd/system/` | **旧界面主模式（can0/netdev）**；2026-11-11 起 `disable`，chardev 下等不到 can0，不要与 `arm-telemetry` 同时开 |
| `arm-ip.sh` | `/usr/local/bin/arm-ip` | 查 Jetson 当前 IP + 控制栈状态（野外填界面 IP 用） |
| `arm-net-watch.sh` | `~/.local/bin/` | 网络哨兵：双无（无有线无 WiFi）时桌面提醒；恢复提醒 |
| `arm-net-watch.service` | `~/.config/systemd/user/` | 哨兵的用户自启服务 |

## 网络策略（三档，装完即生效）

1. 有网优先用网：插网线(路由器) → NetworkManager 默认走有线（metric 更低），热点待命不干扰
2. 没网等热点：WiFi 连 `NOZOMU` 热点（autoconnect=yes，开机自动连，热点网段 192.168.137.x）
3. 双无提醒：哨兵每 30s 查一次，无任何网络时桌面弹" 无网络"（状态变化才弹，不刷屏）

## 安装（在 Jetson 上跑 `install.sh`，需要 sudo 密码）

```bash
# 把整个 Jetson_Orin_NX 目录拷到 Jetson（install.sh 还要读 ../tools/gamepad 与 ../tools/input_map_sync）
cd ~/Jetson_Orin_NX/deploy
./install.sh
```

## 常用运维

```bash
arm-ip                                  # 查 IP/栈状态(野外第一步)
systemctl status arm-telemetry imu-daemon imu-ros jetson-performance gamepad input-map-sync
systemctl restart arm-telemetry         # 重启只读臂栈
systemctl restart imu-ros               # 重启 IMU 发布节点
systemctl restart gamepad                # 手柄节点（无 js0 时会等）
systemctl restart input-map-sync         # 映射同步服务
journalctl -u arm-telemetry -n 50       # 臂栈日志
journalctl -u imu-daemon -n 50          # IMU 采集日志
systemctl --user status arm-net-watch   # 网络哨兵状态
```

## 注意

- 默认自启的是**只读遥测栈**：controller `read_only=true`、gateway `allow_joint_cmd=false`，机械臂不会接受运动指令。
- `arm-telemetry` 启动时会等 `/dev/pcanusb32`；USB-CAN 没插时服务保持运行、安静等待，插上后自动开始。
- `imu-daemon` 是串口唯一主人；需要重启它时用 `sudo systemctl restart imu-daemon`，不要同时再手工起一个 `imu_daemon`。CH340 楔死时先按 IMU 文档恢复，不要反复重启。
- 旧的界面主模式（can0/netdev）仍保留 `arm-stack.service`，但默认 `disable`；要用时先 `systemctl stop arm-telemetry`，再 `systemctl start arm-stack`，两者不要同时开。
- `imu-daemon.service` 必须用绝对路径启动：`/home/nvidia/ROS2/arm_ws/install/imu_hi12s2/lib/imu_hi12s2/imu_daemon`；systemd 的 PATH 不含 workspace install 的 lib 目录。它的 `ExecStartPre` 也会切 `performance`，作为兜底。
- **`nvpmodel.service` 会在启动后把 governor 拉回 `schedutil`**，所以另设 `jetson-performance.service`（`After=nvpmodel`、`Before=imu-daemon/arm-telemetry`）；如果 `cat /sys/.../scaling_governor` 还是 `schedutil`，先 `sudo systemctl restart jetson-performance`。
- 重启后 IMU 服务可能短暂显示 `activating (auto-restart)`，那是在等 CH340/设备枚举；服务每 5 s 重试，`imu-ros` 启动前会等 daemon socket（最多 120 s），不要手工再起一份。
- `imu_ros_node` 的 subscribe 应答和二进制流可能同包：节点已按第一个换行切并保留 rest（2026-11-11 修复），不要再改回 `endswith` 写法。
- CH340 刚枚举时第一条 LOG VERSION 可能丢，daemon 会把设备降级成 `usb_path:...` 并记成 `unassigned`；`daemon.py` 现对弱身份多问两次 UUID，`imu-daemon.service` 也会等两个 `/dev/ttyUSB*` 后 settle 2 s。
- 手柄/映射服务：源码在 `Jetson_Orin_NX/tools/gamepad/gamepad_node.py` 与 `tools/input_map_sync/server.py`，`install.sh` 会装到 `~/gamepad/` 并复制两个 unit。手柄接收器插 Jetson 后才有 `/dev/input/js0`；没有设备时服务保持运行、每 2 s 重试打开，不要反复重启。
- 改服务文件后：`sudo systemctl daemon-reload && sudo systemctl restart <unit>`。
