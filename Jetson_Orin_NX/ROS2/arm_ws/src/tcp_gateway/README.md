# tcp_gateway — 前端(公用) ↔ Jetson 统一入口

Windows 操作界面(公用前端)连 Jetson 的"门卫"：仿 ESP32 v2.1.3 TCP 协议，界面现有代码零改动（`wifi_can_client.py` 原样可用，IP 填 Jetson 即可）。一期 v1 帧透传；二期语义化接 arm_controller；三期外设监控接入（视频走独立流，不进本网关）。

## 模块

| 文件 | 干什么 |
|---|---|
| `tcp_gateway/frames.py` | ESP32 v2.1.3 帧协议编解码（纯 Python 零 ROS 依赖，单测覆盖） |
| `tcp_gateway/gateway_node.py` | ROS2 节点：TCP 8888 监听 / 0x04→/arm/can/tx / rx→0x03/0x05 推送 / 命令响应 / 0x06 遥测（电机、IMU、手柄、状态） |
| `test/` | frames 编解码单测（固定字节向量 + socket 往返 + 遥测帧） |

## 常用入口

```bash
python -m pytest test/ -q          # 本机
tcp_gateway                        # Jetson: 起网关(需 can_bridge 已跑)
# Windows 界面: 连接页"无线"通道 IP 填 Jetson 地址(192.168.31.114) 即连
```

## 注意（v1 期）

- 总线单主 = 界面：v1 界面自己轮询+安全链；controller 不要起（或 `poll_enable:=false` 只旁听）
- 帧协议细节（封装/批帧/命令码）以 `wifi_can_client.py` 为兼容基准，改动须与它互测
- 遥测（P6.1，2026-11-10）：客户端发命令 `0x0A20` 订阅后，网关把 `/arm/motor_states` 与 `/arm/status` 转成 `0x06` 帧即时推送（1B 版本 + UTF-8 JSON，字段 `type/id/online/deg/vel/cur/src/err` 或 `mode/lock_reason/online_ids/...`）；NaN 一律转 `null`，否则前端 `JSON.parse` 整帧失败。旧客户端不订阅就收不到，协议保持兼容。
- 只读模式：参数 `allow_can_send:=false` 时网关丢弃一切 `0x04` CAN 发送（连误发也不上总线）；同时 arm_controller 以 `read_only:=true` 运行，只发 9A/9C/92 查询帧，不发 0x81、拒绝任何 JointCmd。启动：`ros2 launch arm_bringup arm_bringup.launch.py telemetry:=true`（can_bridge + 只读 controller + 只读网关）。
- 语义控制（P6.2，2026-11-11）：帧类型 `0x07 JOINT_CMD` 载荷 JSON `{"motor_id","kind","deg","spd_dps"}`；参数 `allow_joint_cmd:=true` 时才转 `/arm/remote_cmd`（外部映射低频通道；`remote_topic` 可改，默认 `/arm/remote_cmd`），最终由 controller 做限幅/在线/急停安全链。`allow_can_send` 仍为 false，0x07 不直接发 CAN。网关收到 0x07 后回 `0x08 CMD_ACK`（JSON `ok/error/motor_id/seq`），只表示网关已收/已转，**不代表 controller 已执行**。controller 的最终结果由 `/arm/cmd_result`（`std_msgs/String` JSON）转成遥测 `type=cmd_result`（`ok/reason`），界面据此显示“控制器放行/拒绝”。启动示例：`telemetry:=true read_only:=false allow_joint_cmd:=true`；默认两者 false/true，保持只读。
- 配置帧（2026-11-12）：`0x0A SET_LIMITS` → `/set_limits`；`0x0B SET_CALIB` → `/set_calib`（只改 registry 显示坐标）；`0x0C SET_REGISTRY` → `/set_registry` 或 `/remove_registry_entry`（整台档案增改/删除）；`0x0D SCAN` → `/scan`（只发 `0x9A` 只读探测）。四者都回 `0x08 CMD_ACK`，`kind` 分别为 `limits/calib/registry/scan`；均不直接发运动帧。`0x0C` 载荷 `{"op":"set","entry":{...}}` 或 `{"op":"remove","motor_id":N}`；`0x0D` 载荷 `{"start_id":1,"end_id":32}`。
- 发布节流（2026-11-10 实测）：controller 只在样本变化时发布 MotorState，静止时 1 s 心跳；轮询 500 ms 下每台每周期约 2 个角度样本（约 4 Hz），不再按 10 Hz 重复推同一值。
- IMU 遥测（2026-11-11）：参数 `imu_enable`（默认 true）、`imu_rate_hz=50.0`、`imu_stale_s=1.0`、`imu_topics="base=/imu/base/data_raw,muzzle=/imu/muzzle/data_raw"`、`imu_status_topics="base=/imu/base/status,muzzle=/imu/muzzle/status"`；订阅 `sensor_msgs/Imu` 与 5 Hz status JSON，按 50 Hz 抽帧发 `0x06` `type="imu"`（role/t/quat/gyro deg/s/acc g/euler + temp/status/acc_sat/gyr_sat/static/uuid/rate_hz/t_rx_ns）。`frames.py` 的 `quat_to_euler_deg()` 用 ZYX；pitch ±90 为奇异点。设备/录制仍 1000 Hz，前端只看降频。
- 读超时 ≠ 断开（2026-09-06 修复）：客户端静默 >1s 曾被踢下线（界面设零节奏 0x64 后停 1s → 0x76 永远发不出，真机 03:16 事故）——现纯静默超时抛 TimeoutError 上层 continue，仅半帧超时/对端关闭才断开；回归测试 4 条在 `test/test_frames.py`
