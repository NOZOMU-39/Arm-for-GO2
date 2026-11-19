#!/bin/bash
set -e
source /opt/ros/humble/setup.bash
source /home/nvidia/ROS2/arm_ws/install/setup.bash
ros2 topic pub --once /arm/joint_cmd arm_interfaces/msg/JointCmd "{seq: $1, motor_id: $2, kind: $3, deg: $4, spd_dps: $5}"
