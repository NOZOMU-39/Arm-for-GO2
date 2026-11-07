# imu_bringup

IMU 双路 ROS 2 的**启动与参数**包：只有 launch 与 yaml，没有业务代码。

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

## 改参数

只改 config/imu.yaml：publish_rate_hz（默认 200，可到 1000）、socket_path、
frame_prefix、协方差占位值。**不要为了改频率去改源码。**

> 录制始终是全速 1 kHz（在 daemon 里），publish_rate_hz 只影响话题。
