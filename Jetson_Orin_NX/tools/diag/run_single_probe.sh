#!/bin/bash
# 单台电机应答上限：systemd 停运动栈 → 逐台直连 chardev 测 → 原样起栈。
# 只发只读查询帧（9A/9C/92）。位置：Jetson_Orin_NX/tools/diag/，在 Jetson 上跑。
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
OUT="${OUT:-/tmp/claude/single_motor.json}"
MOTORS="${MOTORS:-1,2,3,4}"
DUR="${DUR:-2}"

restart() {
  if systemctl is-active --quiet arm-motion; then
    echo "[restart] arm-motion 已在运行"
    return
  fi
  echo "[restart] systemctl start arm-motion"
  echo 1 | sudo -S systemctl start arm-motion.service
  echo "[restart] is-active: $(systemctl is-active arm-motion)"
}
trap restart EXIT

# 1) 停栈。注意：arm-motion 是 Restart=always，kill 会被 5 s 后拉回来 -> 必须 systemctl stop
echo "=== 1) 停 systemd 运动栈 ==="
echo 1 | sudo -S systemctl stop arm-motion.service
echo "is-active: $(systemctl is-active arm-motion)"
sleep 1
echo 1 | sudo -S fuser -v /dev/pcanusb32 2>&1 | tail -3
pgrep -af 'controller_node|can_bridge|tcp_gateway' || echo "无残留进程"

# 2) 探针
echo "=== 2) 逐台单机上限 ==="
cd "$DIR"
python3 motor_single_probe.py --motors "$MOTORS" --dur "$DUR" --out "$OUT"

# 3) 起栈
echo "=== 3) 恢复 systemd 栈 ==="
restart
sleep 8
echo "=== 校验 ==="
systemctl is-active arm-motion
timeout 6 bash -lc 'source /opt/ros/humble/setup.bash; source ~/ROS2/arm_ws/install/setup.bash; ros2 topic echo /arm/status --once' 2>/dev/null \
  | grep -E "mode|online_ids|^- |rx_frames" | head -8
ss -tn | grep -c :8888
