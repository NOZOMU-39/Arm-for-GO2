# 手柄 ↔ 电机变化记录（诊断用）

只读诊断，不发任何控制命令。Jetson 上运行：

```bash
source /opt/ros/humble/setup.bash
source /home/nvidia/ROS2/arm_ws/install/setup.bash
python3 hand_motor_log.py --out /tmp/claude/armgo2/hand_motor.jsonl
```

记录内容：`/dev/input/js0` 原始按键/轴、`/arm/gamepad_event` 解码动作、
`/arm/remote_cmd`、`/arm/cmd_result`、`/arm/motor_states`、`/arm/status`。
所有行共用 `t_mono`，可以直接看“按了什么→发了什么→电机怎么变”。

停止后生成摘要：

```bash
python3 hand_motor_report.py /tmp/claude/armgo2/hand_motor.jsonl
```

摘要包含：原始轴/按键分布（方向键、加速键到底是什么编号）、手柄动作计数、
点动命令间隔、cmd_result 拒绝、每台电机的速度/位置步长、stop 后 0.6 s 内位移。
注意：这是**诊断日志**，不是控制链的一部分；日志文件会持续增长，复现完即可停止。
