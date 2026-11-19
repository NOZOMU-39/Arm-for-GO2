#!/bin/bash
# CAN 节点启动（2026-11-19 加 taskset：绑 CPU 2，避开 CPU 0 的 USB 中断）
# 核分配与检测方法见 src/arm_communication/日志/2026-11-19_CPU核分配与静默根因.md
cd /home/nvidia/ROS2/arm_ws
source /opt/ros/humble/setup.bash
source install/setup.bash
exec taskset -c 2 python3 -m arm_communication.node --ros-args \
  -p device:=auto -p blackbox:=true -p record:=false -p imu:=false \
  -p allow_write:=true -p remote_motion_enabled:=false \
  -p tag:=bench_20261119_194412
