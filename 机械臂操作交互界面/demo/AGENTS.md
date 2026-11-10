# AGENTS.md — 机械臂操作交互界面 DEMO（AI 接手文档）

> 最后更新：2026-11-11
> 本文件只管 `机械臂操作交互界面\demo\`。上级 `机械臂操作交互界面\AGENTS.md` 的 §1–10 描述的是旧正式界面（`index.html` + `main.py` + pywebview），不是本 demo 现状；两边不要混读。
> 人类向说明见同目录 `README.md`（已同步：电机与 IMU 接真机；真机录制/部署未完成）；完成度以本文件 §4 为准。

## 1. 当前状态（2026-11-11）

- **主线**：IMU 真数据已接进 demo；速率栏已按真机/虚拟拆开；键鼠点动链路已修到实测通过（#4 与 #1/#2/#3 小点动）；Jetson 手柄已实测（切换、界面日志、#4 点动），Windows 手柄待测；下一步桌面启动器/打包，再往后使能（kind=7 ENABLE）。
- **机械臂**：`arm_controller read_only=true`；`gamepad.service` 已运行，`/dev/input/js0` 已打开（Flydigi Dune Fox）；机械臂不接受运动指令。
- **Jetson 当前栈**：由 systemd 自启，重启/崩溃后自动拉起——`arm-telemetry.service`（`ros2 launch arm_bringup ... telemetry:=true read_only:=true allow_joint_cmd:=false backend:=chardev schedule:=serial poll_ms:=20 gap_ms:=1.5 poll_order:=3,2,1,4`）、`imu-daemon.service`（两路 1000 Hz 采集）、`imu-ros.service`（`/imu/<role>/data_raw` 200 Hz + status 5 Hz）；另有 `gamepad.service`（`/home/nvidia/gamepad/gamepad_node.py`，`/dev/input/js0` 已打开，Flydigi Dune Fox）与 `input-map-sync.service`（8899，界面推映射）。节点 `/arm_controller`、`/can_bridge`、`/imu_ros_node`、`/tcp_gateway`、`/gamepad_node`。`can0` 不存在；旧 `arm-stack.service` 已 disable（can0 模式，chardev 下等不到）。
- **Windows 桥**：`real_bridge.py` 当前以只读方式（不带 `--allow-commands`）运行，127.0.0.1:8899；`/health` link_up=true、4 电机。实机运动测试时才临时加 `--allow-commands`，并同时开 controller 的 `read_only:=false allow_joint_cmd:=true`。
- **四台电机**：1 基座云台Yaw（约 0.97°）、2 大臂Pitch（约 93.52°，error=2 为上限锁存，已反向退回）、3 小臂Pitch（约 -169.47°，软下限 -171.5°）、4 手腕Pitch（约 -0.05°）。部分「无响应」是方向/限位，不是通信；#2 上限 94°、#3 下限 -171.5°。
- **IMU**：base=24B4EB573C480701、muzzle=243173AE3CCD8701；`jetson-performance.service` 在 `nvpmodel` 之后把 governor 切 performance（否则会被拉回 schedutil）；daemon 干净窗口约 1002 fps；`~/imu_data` 用量 2093 MB / 2 GB（超配额）。
- **最近提交**：`b7862b8`（速率栏 + 键鼠点动链路）；本文件与 README 的手柄实测补充见后续提交。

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
- 指令下行：`core.js sendCommand（串行队列）→ real_bridge /cmd（常驻命令连接，写完即返回）→ tcp_gateway 0x07（整帧发送锁）→ /arm/joint_cmd（controller 回调组串行）→ arm_controller`；
- 当前 bridge 只读、网关 `allow_joint_cmd=false`、controller `read_only=true`，三层都拦运动指令；实机测试时三层要同时临时开，缺一层都不会动。

## 4. 模块完成度

| 模块 | 状态 |
|---|---|
| 布局、面板折叠/拖拽、配置保存/导入导出、日志 | 完成 |
| 电机列表、状态、设置、安全限位、标定、原始页 | 界面完成；真机已过 stop/失能/#4 小运动，#1/#2/#3 各 1° 小点动也通过 |
| 连接、电机遥测 | 完成：0x06→SSE→界面 |
| 速率与预算 | 完成：真机/虚拟分组，显示与界面间隔用 ms（最少 50），数据年龄；真机顶栏不再显示 24 帧/秒 |
| 曲线 | 电机位置/速度/电流真机；IMU 姿态/角速度真机（20 Hz 显示，设备仍 1000 Hz） |
| 三维、场景树、关节/连杆/传感器编辑器 | 完成代理几何与 FK；SLDPRT 未导入，STL 只在内存 |
| 输入映射 | 界面完成，键鼠可用；输入映射同步服务已常驻；Jetson 手柄已实测（切换/日志/#4 点动），Windows 手柄待测 |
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

## 5.1 键鼠/手柄命令链路（2026-11-11）

- **UI 命令串行队列**：`core.js` 的 `REAL.cmdQueue/cmdBusy`；`sendCommand` 一次只发一条，`kind=6`（点动）覆盖同电机旧点动，`kind=3/4`（停止/失能）先清同电机排队点动；fetch 带 2 s AbortController。目的：浏览器并发 fetch 的到达顺序不保证，保证「按下→松开」顺序，且停止不会被旧点动盖掉。
- **Windows 桥常驻命令连接**：`real_bridge.py` 的 `_cmd_sock/_cmd_reader/_cmd_connect`；`send_joint_cmd` 写入即返回，不等网关 ACK（ACK 只用于错误日志，执行结果看 `/arm/cmd_result`）；`_run_once` 遥测连上后预热命令连接。短连接每条 20–100 ms，常驻后典型 6–13 ms；第一条约 66 ms（预热/首包）。
- **网关整帧发送锁**：`tcp_gateway/gateway_node.py` 的 `_send_lock` + `_send(conn,data)`；遥测线程和命令线程不能交叉写同一客户端 socket，否则帧交错会表现为 ACK 慢/命令丢。
- **controller 回调组**：`controller_node.py` 的 `/arm/joint_cmd` 订阅挂 `MutuallyExclusiveCallbackGroup`，stop/jog 串行，避免 MultiThreadedExecutor 乱序。
- **实测**（2026-11-11，用户批准、手放急停）：#4 手腕 2°/s×0.8 s，-7.81°→-6.33°（+1.48°，期望 1.6°）；键盘 E 按住 300 ms（5°/s），-4.38°→-2.86°（+1.52°，无多余停止行程）；#1 +1°（0.42→0.97）、#2 反向 -1°（94.12→93.52，error 仍 2）、#3 +1°（-170.49→-169.47），均 queue 0、err=0（#2 为锁存）；Jetson 手柄选中 #4 后左摇杆向上短推，-2.98°→-0.05°（+2.93°），err=0。
- **手柄（2026-11-11 实测）**：`gamepad.service` 常驻，接收器插 Jetson 后 `/dev/input/js0` 打开（Flydigi Dune Fox）；左摇杆左右切换选中电机，界面 `APP.ui.sel` 跟着变、日志出现「手柄：切换电机 #N」，实测 #2→#3→#4 正常。选中 #4 后左摇杆向上短推，实测 #4 从 -2.98° 到 -0.05°（+2.93°，用户推得略长于 0.3 s），err=0；测完已回只读。`input-map-sync.service` 常驻 8899，界面改键位自动落盘 `~/.config/armgo2/input-map.json`，节点按 mtime 重载。接收器插 Jetson 时界面只显示/绑定/记日志，执行权归节点；插 Windows 时走浏览器 Gamepad API + 同一 `/cmd` 链路，Windows 路径待测。

## 6. 安全与操作纪律

- 机械臂当前只读（controller `read_only=true`、gateway `allow_joint_cmd=false`、bridge 不带 `--allow-commands`）；任何开运动前先向用户确认，手放急停旁；#3 向下接近限位，#2 已在上限 94° 附近锁存过。
- 实机运动测试时三层要同时临时开：controller `read_only:=false allow_joint_cmd:=true`、bridge `--allow-commands`；测前先 `systemctl stop gamepad`（避免手柄误触），测完先回只读栈，不要把手动 motion 栈和 `arm-telemetry.service` 同时留着（会抢 8888 和 `/dev/pcanusb32`）。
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
- `imu-daemon.service` 的 ExecStartPre 会在启动前把两 policy 切 `performance`；如果手工绕过服务起 daemon，仍要自己检查 governor（schedutil 下 1 kHz 可能掉到 937 fps）。systemd 的 PATH 不含 workspace install 的 lib 目录，服务里必须用绝对路径 `/home/nvidia/ROS2/arm_ws/install/imu_hi12s2/lib/imu_hi12s2/imu_daemon`。
- IMU ROS 节点开机竞态：subscribe 应答（第一行 JSON）和二进制流可能同包到达；旧 `endswith(b"\n")` 写法会卡死，现在按第一个换行切并保留 rest，`imu-ros.service` 启动前也等 daemon socket。若开机后 `/imu/*` 话题无发布者，先看 `journalctl -u imu-ros` 是否停在「连不上 daemon」或 `while not head...`。
- IMU 角色开机竞态：CH340 刚枚举时第一条 LOG VERSION 可能丢，设备会先按 `usb_path:...` 记成 `unassigned`（实测 base 被记成 `usb_path:1-3.2.3`，muzzle 数据被 `unassigned` 流叠加到 387 Hz）。`daemon.py` 的 `open_and_identify()` 现在对弱身份多问两次 UUID，`imu-daemon.service` 也会等两个 `/dev/ttyUSB*` 出现后再 settle 2 s。看到 `unassigned` 先 `ls -l /dev/ttyUSB*` 与 `journalctl -u imu-daemon` 的「已打开 ... -> usb_path」；必要时 `systemctl restart imu-daemon` 再识别。
- `file://` 与 `http://` 的 localStorage 是两份配置；换启动方式会“丢配置”，先导出 JSON。
- `real_bridge` 的 `--allow-commands` 不等于 controller 开放；看 `tcp_gateway allow_joint_cmd` 与 `read_only`。
- 手柄问题已经证明不是“轴反了/死区”，是双执行、队列覆盖、停止单帧、回默认顺序；不要再从轴反开始猜。
- `gamepad.service` 不能写 `Wants=arm-telemetry.service`：手动 motion 栈运行时启动手柄会把只读栈一起拉起，两个 controller/can_bridge 抢 `/dev/pcanusb32`，gateway 抢 8888（`OSError: Address already in use`）。现在只保留 `After=arm-telemetry.service`，不加 `Wants`。
- 启动只读栈前先确认手动 motion 栈的 launch/子节点全退；`kill -INT` 对 nohup 后台进程不可靠，用 `ps` 找到 PID 后 `kill -TERM`，并检查 8888 没有旧 listener。
- bridge 现在写入即返回：`/cmd` 的 `ok:true` 只表示「已写给网关」，不代表 controller 执行；执行结果看 `/arm/cmd_result` 日志。需要确认网关 ACK 时看 bridge stdout 的「网关拒绝命令」。
- #2 的 `error=2` 是上限锁存，反向点动后角度已回 93.52° 但锁存位不一定自动清；不要把这当成「电机没响应」。
- 真机点动的停止尾巴现在很小：键盘 E 按住 300 ms（5°/s）实测走 1.52°，与 1.5° 理论值基本一致；如果又出现明显超走，先查 UI 命令队列是否卡住和 bridge 命令连接是否在重连。
