# imu_bringup

IMU 双路 ROS 2 的启动与参数包：只有 launch 与 yaml，没有业务代码。

## 前置条件

常驻采集进程必须先在跑（串口由它独占）：

    source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
    python3 -m imu_hi12s2.daemon        # 或 imu_daemon

## 启动

    ros2 launch imu_bringup imu.launch.py

发布两个话题（sensor_msgs/msg/Imu，默认 200 Hz）：

| 话题 | frame_id |
|---|---|
| /imu/muzzle/data_raw | imu_muzzle_link |
| /imu/base/data_raw | imu_base_link |

## 故障排查

| 现象 | 原因 | 处置 |
|---|---|---|
| 节点日志每 2 s 报「连不上 daemon」 | daemon 没起，或 socket 路径不符 | 先 imu_ctl status；再核对本包 config/imu.yaml 里的 socket_path |
| ros2 launch 找不到包 | 没 source | source ~/ROS2/arm_ws/install/setup.bash（每个新终端都要） |
| 话题在，但没数据 | daemon 空转（USB 重枚举） | 重启 daemon |
| 频率低于设定值 | 订阅端或 hz 的窗口太短 | ros2 topic hz ... --window 100 |

## 改参数

只改 config/imu.yaml：publish_rate_hz（默认 200，可到 1000）、socket_path、frame_prefix、协方差占位值。不要为了改频率去改源码。

config/imu_roles.json 是花名册模板（UUID 到岗位的映射），部署时拷到 `~/.config/imu/imu_roles.json`；换件后按新 UUID 改模板再拷。


录制始终是全速 1 kHz（在 daemon 里），publish_rate_hz 只影响话题。
