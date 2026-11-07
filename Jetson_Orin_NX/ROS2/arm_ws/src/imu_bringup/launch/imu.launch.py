# -*- coding: utf-8 -*-
"""启动 IMU 双路 ROS 发布节点。

前置条件：常驻采集进程已经在跑（imu_daemon / python3 -m imu_hi12s2.daemon）。
本 launch 只负责把 daemon 的数据搬上 ROS 话题，不碰串口。
"""
import os

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch_ros.actions import Node


def generate_launch_description():
    cfg = os.path.join(get_package_share_directory("imu_bringup"),
                       "config", "imu.yaml")
    return LaunchDescription([
        Node(
            package="imu_hi12s2",
            executable="imu_ros_node",
            name="imu_ros_node",
            output="screen",
            parameters=[cfg],
        ),
    ])
