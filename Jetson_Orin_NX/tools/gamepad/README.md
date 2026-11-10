# Jetson 侧手柄执行程序

接收器插在 Jetson 上时，浏览器（Windows）的 Gamepad API 看不到设备，所以必须由这个程序直接读
`/dev/input/js0`，再把动作发成 ROS 2 `/arm/joint_cmd`。它不碰 CAN、不碰串口；限幅、在线、急停、
350 ms 速度看门狗仍由 `arm_controller` 负责。

## 跑之前

```bash
source /opt/ros/humble/setup.bash
source ~/ROS2/arm_ws/install/setup.bash
ls -l /dev/input/js0          # 应存在；nvidia 用户应对它可读
```

控制器必须已按可动方式启动（`read_only:=false`、`allow_joint_cmd:=true`），否则指令会被 controller
拒绝，节点仍会运行但机械臂不动。

## 启动

板上已由 `gamepad.service` 常驻（源码在 `deploy/gamepad.service`，安装到 `/etc/systemd/system/`）：

```bash
sudo systemctl status gamepad
sudo systemctl restart gamepad     # 接收器没插时服务会每 2 s 重试，不要反复重启
journalctl -u gamepad -n 50
```

手动调试也可以直接跑：

```bash
python3 ~/gamepad/gamepad_node.py
# 调试按键/轴：GAMEPAD_DEBUG=1 python3 ~/gamepad/gamepad_node.py
```

`gamepad.service` 只写 `After=arm-telemetry.service`，不要加 `Wants=arm-telemetry.service`：手动 motion 栈运行时启动手柄会把只读栈一起拉起，两个 controller/can_bridge 抢 `/dev/pcanusb32`，gateway 抢 8888。

## 默认映射（Xbox 360 布局，未同步映射文件时）

| 动作 | 手柄 |
|---|---|
| 点动 + / − | 左摇杆上 / 下 |
| 加速 | A |
| 切换↑ / 切换↓ | 左摇杆左 / 右 |
| 紧急停止(保持)/解除 | Start 双击 |
| 停止(失能) | Back 双击 |
| 回到默认位置 | Y |

按交互界面导出的 `~/.config/armgo2/input-map.json` 优先；没有文件才用上表。界面里的索引是浏览器
Gamepad API 布局，本程序在 `BROWSER_BUTTON_TO_LINUX` / `BROWSER_AXIS_TO_LINUX` 里转成 Linux
joystick 布局。

## 安全

- 急停是本地锁存：触发后挡住点动，再触发一次解除；触发瞬间给所有在线电机发 stop-hold。
- 手柄拔掉或读失败：立刻停当前速度，等待重新插上；controller 的 350 ms 看门狗是第二道保险。
- 本程序只发命令，不直接驱动电机；真正执行仍经 controller 的限幅/在线/急停/看门狗。

## 日志页

操作事件（切换电机、点动起停、急停、失能、回默认位置）发布到 `/arm/gamepad_event`；
`tcp_gateway` 把它并进 0x06 遥测，Windows 桥 SSE 转发，demo 日志区显示「手柄：…」。
`select` / `jog` 事件带 `motor_id`，界面会同步切换右侧「选中设备」，与键盘切换一致。

接收器插 Jetson 时，界面只做显示/按键绑定/日志，不再执行手柄动作；执行权归本节点。左摇杆 X/Y 互斥且必须回正后才能换方向。初始选中取最小电机 ID，不依赖控制器回报顺序；回默认位置按 ID 从高到低逐台、间隔 0.5s，执行中忽略重复触发；手动点动/急停/失能清队列；点动松手 stop-hold 重发 5 次。原始按键/轴发布到 `/arm/gamepad_raw`（已按浏览器索引转换），Windows 界面在接收器插 Jetson 时也能做「手柄按键设置」；捕获结果经 `Jetson_Orin_NX/tools/input_map_sync/server.py` 落盘到 `~/.config/armgo2/input-map.json`，本节点按 mtime 自动重载。

## 映射同步服务

交互界面把映射推到 Jetson 的 `tools/input_map_sync/server.py`（默认 8899），落盘到
`~/.config/armgo2/input-map.json`。服务没开时本程序使用默认映射，不影响基本操作。