#!/bin/bash
# CPU 核分配（2026-11-19 定，Jetson Orin NX 8 核）
# 背景与检测方法见：src/arm_communication/日志/2026-11-19_CPU核分配与静默根因.md
#
# 分配表（实测有效，150 Hz + IMU 1 kHz 下最大空档 336ms → 62ms）：
#   CPU 0 : USB 中断（xhci-hcd:usb1，约 7000 次/s）+ 内核线程
#   CPU 1 : Xorg（桌面）
#   CPU 2 : CAN 通信节点（arm_communication.node，bus 线程约 75% 单核）
#   CPU 3 : imu_daemon（1 kHz 双串口，约 31% 单核）
#   CPU 4 : imu_ros_node（约 8% 单核）
#   CPU 5 : tcp_gateway（网关，约 25%）
#   CPU 6/7 : 预留（算法层接入时用）
#
# 用法：
#   bash cpu_affinity.sh apply    # 把当前运行的进程绑到对应核（可重复执行）
#   bash cpu_affinity.sh status   # 只查看现状，不改动
#   bash cpu_affinity.sh release  # 解除全部绑定（回到 0-7），出问题时的回滚
#
# 注意：本脚本只做运行时绑定；CAN 节点的绑定也写进了 start_node.sh 的 taskset，
# 重启 node 时自动生效。若新增高频 USB 设备或接入算法层，必须重新评估（见文档）。

CAN_CPU=2
IMU_DAEMON_CPU=3
IMU_ROS_CPU=4
GW_CPU=5

bind_tid() {  # $1=tid/pid  $2=cpu
    [ -n "$1" ] && [ -d "/proc/$1" ] && sudo taskset -pc "$2" "$1" >/dev/null 2>&1
}

apply_one() {
    P=$(pgrep -f 'arm_communication.node' | head -1)
    if [ -n "$P" ]; then
        for t in /proc/$P/task/*; do
            if [ "$(cat $t/comm 2>/dev/null)" = "bus" ]; then
                bind_tid "$(basename $t)" "$CAN_CPU"
            fi
        done
        echo "CAN node pid=$P bus -> CPU $CAN_CPU"
    fi
    ID=$(pgrep -f imu_daemon | head -1)
    bind_tid "$ID" "$IMU_DAEMON_CPU"; [ -n "$ID" ] && echo "imu_daemon pid=$ID -> CPU $IMU_DAEMON_CPU"
    IR=$(pgrep -f imu_ros_node | head -1)
    bind_tid "$IR" "$IMU_ROS_CPU"; [ -n "$IR" ] && echo "imu_ros_node pid=$IR -> CPU $IMU_ROS_CPU"
    GW=$(pgrep -f tcp_gateway | head -1)
    bind_tid "$GW" "$GW_CPU"; [ -n "$GW" ] && echo "tcp_gateway pid=$GW -> CPU $GW_CPU"
}

status_one() {
    echo "=== 各核负载 ==="
    for cpu in 0 1 2 3 4 5 6 7; do
        echo "--- CPU $cpu ---"
        ps -eo psr,pid,comm,%cpu --sort=-%cpu 2>/dev/null | awk -v c=$cpu '$1==c {printf "  %-18s pid=%-6s cpu=%.1f%%\n", $3, $2, $4}' | head -1
    done
    echo "=== USB 中断落点 ==="
    grep xhci-hcd:usb1 /proc/interrupts 2>/dev/null | head -1
    echo "=== 关键进程绑定 ==="
    for pat in arm_communication.node imu_daemon imu_ros_node tcp_gateway; do
        P=$(pgrep -f "$pat" | head -1)
        [ -n "$P" ] && echo "$pat: pid=$P affinity=$(grep Cpus_allowed_list /proc/$P/status 2>/dev/null | awk '{print $2}')"
    done
}

release_one() {
    for pat in arm_communication.node imu_daemon imu_ros_node tcp_gateway; do
        P=$(pgrep -f "$pat" | head -1)
        [ -n "$P" ] && sudo taskset -pc 0-7 "$P" >/dev/null 2>&1 && echo "$pat released"
    done
    echo "已解除（0-7）"
}

case "${1:-status}" in
    apply)   apply_one ;;
    status)  status_one ;;
    release) release_one ;;
    *) echo "用法: bash cpu_affinity.sh [apply|status|release]"; exit 1 ;;
esac
