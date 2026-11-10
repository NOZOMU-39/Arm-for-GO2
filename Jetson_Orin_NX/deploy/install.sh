#!/bin/bash
# Jetson 部署件安装脚本(在 Jetson 上运行, 需 sudo 密码, 会弹提示输入)
# 安装: 只读遥测栈(arm-telemetry + imu-daemon + imu-ros) 开机自启 / arm-ip / arm-net-watch
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"

echo "== [1/4] 只读遥测自启 (arm-telemetry + imu-daemon + imu-ros) =="
sudo cp "$HERE/arm-telemetry.service" "$HERE/imu-daemon.service" "$HERE/imu-ros.service" "$HERE/jetson-performance.service" /etc/systemd/system/
sudo systemctl daemon-reload
# 旧 arm-stack 是 can0 主模式；chardev 下永远等不到 can0，停用避免混淆
sudo systemctl disable --now arm-stack.service 2>/dev/null || true
sudo systemctl enable imu-daemon.service imu-ros.service arm-telemetry.service jetson-performance.service
sudo systemctl start jetson-performance.service
sudo systemctl restart imu-daemon.service || echo "(IMU daemon 启动失败: journalctl -u imu-daemon -n 50)"
sudo systemctl restart imu-ros.service || echo "(IMU ROS 启动失败: journalctl -u imu-ros -n 50)"
sudo systemctl restart arm-telemetry.service || echo "(遥测栈启动失败: journalctl -u arm-telemetry -n 50)"

echo "== [2/4] arm-ip (IP/状态查询) =="
sudo cp "$HERE/arm-ip.sh" /usr/local/bin/arm-ip
sudo chmod +x /usr/local/bin/arm-ip

echo "== [3/4] arm-net-watch (网络哨兵, 用户自启) =="
mkdir -p ~/.local/bin ~/.config/systemd/user
cp "$HERE/arm-net-watch.sh" ~/.local/bin/arm-net-watch.sh
chmod +x ~/.local/bin/arm-net-watch.sh
cp "$HERE/arm-net-watch.service" ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable arm-net-watch.service
systemctl --user start arm-net-watch.service


echo "== [4/4] 验证 =="
arm-ip
systemctl --user status arm-net-watch --no-pager | head -3
for s in jetson-performance imu-daemon imu-ros arm-telemetry; do printf '%s: ' "$s"; systemctl is-active "$s" || true; done
echo "安装完成。文档见 deploy/README.md; 查询用 arm-ip"
