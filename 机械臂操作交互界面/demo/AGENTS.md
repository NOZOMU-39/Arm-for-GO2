# AGENTS.md — 机械臂操作交互界面 DEMO（AI 接手文档）

> 最后更新：2026-11-11
> 本文件只管 `机械臂操作交互界面\demo\`。上级 `机械臂操作交互界面\AGENTS.md` 的 §1–10 描述的是旧正式界面（`index.html` + `main.py` + pywebview），不是本 demo 现状；两边不要混读。
> 人类向说明见同目录 `README.md`（已同步：电机与 IMU 接真机；真机录制/部署未完成）；完成度以本文件 §4 为准。

## 1. 当前状态（2026-11-11）

- **主线**：IMU 真数据已接进 demo（本轮完成）；下一步桌面启动器/打包，再往后键鼠控制/使能，手柄最后。
- **机械臂**：`arm_controller read_only=true`，`gamepad_node` 已停止，机械臂不会接受运动指令。
- **Jetson 当前栈**：tmux `ops` 里手起 `ros2 launch arm_bringup arm_bringup.launch.py telemetry:=true read_only:=true allow_joint_cmd:=false backend:=chardev schedule:=serial poll_ms:=20 gap_ms:=1.5 poll_order:=3,2,1,4`；节点 `/arm_controller`、`/can_bridge`、`/imu_ros_node`、`/tcp_gateway`；`imu_daemon` 同时常驻（两路 1000 Hz streaming）。`can0` 不存在；`arm-stack.service` 仍 enabled 但 inactive（service 死等 can0，chardev 下永远等不到，Jetson 重启后不自启）。
- **Windows 桥**：`real_bridge.py` 已改为只读重启（不带 `--allow-commands`），127.0.0.1:8899；`/health` link_up=true、4 电机。
- **四台电机**：1 基座云台Yaw、2 大臂Pitch、3 小臂Pitch、4 手腕Pitch；#3 约 -170.35°，软下限 -171.5°，向下只剩约 1.15°。
- **IMU**：base=24B4EB573C480701、muzzle=243173AE3CCD8701；两 policy 的 governor 已切 performance；daemon 干净窗口约 1002 fps；`~/imu_data` 用量 2093 MB / 2 GB（超配额）。
- **最近提交**：`54268b8`（交接文档）。本轮 IMU 代码与文档改动尚未提交。

## 2. 文件地图

```text
机械臂操作交互界面\
├── demo\
│   ├── index.html          入口；file:// 可直接开，无构建链
│   ├── css\app.css
│   ├── js\
│   │   ├── core.js         配置/虚拟总线/真机 SSE/IMU 接收/指令发送/点动
│   │   ├── ui.js           侧栏/右侧设备页/曲线/录制/日志
│   │   ├── view3d.js       three.js 三维视图与拾取
│   │   ├── scene.js        场景树（joint/link/sensor）
│   │   ├── mesh.js         STL/OBJ 导入与几何
│   │   ├── input.js        键鼠/手柄输入与映射执行
│   │   └── inputui.js      输入映射面板
│   └── vendor\three.min.js three r152 UMD，离线内置
├── real_bridge.py          Jetson 0x06 遥测 → SSE；/cmd → 0x07
├── index.html              旧正式界面（不要改）
├── main.py                 旧 pywebview 宿主（不要改）
└── AGENTS.md               旧正式界面的 AI 文档（§1–10 已过时）
```

## 3. 真实数据链路

```text
电机：四台电机 —CAN—> Jetson arm_controller —0x06 motor—> tcp_gateway :8888
      —TCP—> Windows real_bridge.py :8899 —SSE—> demo（电机状态/曲线）
IMU： imu_daemon（Jetson，独占串口，1 kHz）
      —socket—> imu_ros_node —200 Hz /imu/<role>/data_raw—> tcp_gateway
      —50 Hz type="imu"—> real_bridge —SSE—> demo（默认 20 Hz 入图）
状态：imu_ros_node —5 Hz /imu/<role>/status JSON—> tcp_gateway 合并进同一条 imu 事件
```

- 真机遥测 `type`：`motor`、`cmd_result`、`gamepad`、`gamepad_raw`、`status`、`link`、`hello`、`imu`。
- `imu` 字段：`role`、`t`、`quat`、`gyro`（deg/s）、`acc`（g）、`euler`（deg）、`temp`、`status`、`acc_sat`、`gyr_sat`、`static`、`uuid`、`rate_hz`、`t_rx_ns`。
- 指令下行：`core.js sendRealCmd → real_bridge /cmd → tcp_gateway 0x07 → /arm/joint_cmd → arm_controller`；
- 当前 bridge 只读、网关 `allow_joint_cmd=false`、controller `read_only=true`，三层都拦运动指令。

## 4. 模块完成度

| 模块 | 状态 |
|---|---|
| 布局、面板折叠/拖拽、配置保存/导入导出、日志 | 完成 |
| 电机列表、状态、设置、安全限位、标定、原始页 | 界面完成；真机部分已过 stop/失能/#4 小运动验证 |
| 连接、电机遥测 | 完成：0x06→SSE→界面 |
| 曲线 | 电机位置/速度/电流真机；IMU 姿态/角速度真机（20 Hz 显示，设备仍 1000 Hz） |
| 三维、场景树、关节/连杆/传感器编辑器 | 完成代理几何与 FK；SLDPRT 未导入，STL 只在内存 |
| 输入映射 | 界面完成，键鼠可用；手柄执行不可靠，已停 |
| IMU 面板 | 完成：真机姿态/角速度/加计/温度/质量位/UUID；掉线或 >2 s 无新样本显示「—」 |
| 录制 | 只有界面和模拟会话；真机 IMU 录制没接进界面 |
| 桌面启动器、正式打包、并入旧界面 | 未做 |
| 使能（enable） | 未做 |

## 5. IMU 实装（2026-11-11 完成）

- **链路**：`imu_daemon`（1 kHz）→ `imu_ros_node`（200 Hz 两话题 + 5 Hz status）→ `tcp_gateway`（50 Hz 抽帧）→ `real_bridge`（SSE）→ demo（20 Hz 分桶显示）。
- **gateway**：`gateway_node.py` 参数 `imu_enable=True`、`imu_rate_hz=50.0`、`imu_stale_s=1.0`、`imu_topics`、`imu_status_topics`；订阅 `sensor_msgs/Imu` 与 status JSON，0x06 发 `type="imu"`；`frames.py` 的 `quat_to_euler_deg(q)` 用 ZYX（pitch ±90 为奇异点）；`package.xml` 加 `sensor_msgs`。
- **imu_ros_node**：`ros_node.py` 的 `status_hz=5.0`，发 `/imu/<role>/status`（std_msgs/String JSON：role/uuid/t_rx_ns/temp/status/acc_sat/gyr_sat/static/utc_unsync/sout_pulse/seq/rate_hz）；`query_uuids()` 从 daemon status 取 role→UUID；`package.xml` 加 `std_msgs`。不改 data_raw 话题与 64 B 记录格式。
- **demo**：`core.js` 的 `U.quatEuler`（与 Jetson 同口径）；`APP.real.start()` 清 `realSeen/lastRealMs/realUuid/_lastBucket`；`_apply` 的 `imu` 分支按样本时间戳分桶（默认 `rates.imuDisplayHz=20`）调 `UI.pushRealImu`；UUID 不一致只告警一次。`ui.js` 的 `chartChannels` 中 `igyr` 改取 gx/gy/gz、`iatt` 取 roll/pitch/yaw；`UI.pushRealImu` 按图表选中通道入图；`updateLive` 真机无数据/超 2 s 显示「—」，`imu_rate` 用 `realRateHz/rateHz`。
- **bridge**：`real_bridge.py` 缓存 `self.imus`，SSE 新订阅者先补一帧最近 IMU。
- **验证**：`tcp_gateway/test/test_frames.py` 24 passed（含四元数→欧拉；pitch=90 万向锁用例改用 30°）；`colcon build tcp_gateway imu_hi12s2` 成功；Windows SSE 3 秒 302 条 imu（50 Hz×2 路）；无头 Edge 真机模式 IMU 面板显示真实 roll 20.20/pitch 0.47/yaw 1.52、temp 26.0、rate 1000、UUID 正确、STATIC 是；igyr 曲线 60 点/3 s=20 Hz；无 console/page 错误。
- **验收未做**：30 min 只读比对，等用户睡觉时跑；用 `imu_ctl dump --last 30` 取样（不要 `record start`，当前配额 2093 MB / 2 GB，会触发清理），比对两路 UUID/role、时间戳、角度/角速度与 dump 抽查。

## 6. 安全与操作纪律

- 机械臂当前只读；任何开运动前先向用户确认，手放急停旁；#3 向下接近限位。
- 不碰旧 `index.html` / `main.py`；demo 是独立试验版。
- Jetson 操作走 tmux `ops`，base64+paste；命令里不能出现 `#`；不要用 heredoc 配 `sudo -S`。
- 出问题先记数据：命令 seq、发送/到达时间、controller result、电机反馈；不要只凭现象改代码。
- 改 README 前先通读；README 只给人看，不要粗体/⚠️。
- `imu_daemon` 独占串口；识别工具（`identify_cli`）会抢口，先 `imu_ctl shutdown` 再跑。

## 7. 已知坑

- `demo/README.md` 顶部已同步为“电机与 IMU 接真机、真机录制/部署未完成”；不要再按旧版本“全部虚拟”理解 demo。
- `imu_ctl` 不在 PATH；用 `ros2 run imu_hi12s2 imu_ctl ...` 或 install 全路径。
- 旧结论「0x06 遥测没有 IMU」已作废：2026-11-11 起 gateway 会发 `type="imu"`（50 Hz 抽帧）。
- 界面显示降频按**样本时间戳分桶**，不按网络到达时刻；SSE 会突发（实测 3 s 内 151 条/路、间隔 0–91 ms），按到达时刻抽帧会把 20 Hz 打成 13 Hz。
- `~/imu_data` 已 2093 MB / 2 GB；再 `record start` 会触发配额清理，验收用 dump。
- governor 默认 schedutil，Jetson 重启后要检查；不是 performance 时 1 kHz 可能掉到 937 fps。
- `file://` 与 `http://` 的 localStorage 是两份配置；换启动方式会“丢配置”，先导出 JSON。
- `real_bridge` 的 `--allow-commands` 不等于 controller 开放；看 `tcp_gateway allow_joint_cmd` 与 `read_only`。
- 手柄问题已经证明不是“轴反了/死区”，是双执行、队列覆盖、停止单帧、回默认顺序；不要再从轴反开始猜。
