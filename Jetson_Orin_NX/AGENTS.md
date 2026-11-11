# Jetson_Orin_NX — AI 对接文档

> 本目录 = Jetson 主控（图为 T801 + Orin NX 16GB）开发侧；人看 `README.md`；AI 看本文件。
> **本文件是 Jetson 侧的事实与操作主文档（自足：本目录单独拷走也能干 Jetson 的活）**。`AI间交流\情报\02_硬件构型.md`、`03_通信与IMU.md` 只做跨模块索引；两边冲突时**以本文件为准**，并回头改情报册，不反向移植。
> **目录边界（2026-09-05 用户定案）**：本目录只放 Jetson 板上运行的内容（`ROS2\arm_ws\`＝ROS2 源码单一源，与 Jetson 侧 `~/ROS2/arm_ws` 同名镜像）；Windows 操作前端＝顶层 `机械臂操作交互界面\`，与本目录是客户端-服务端关系（tcp_gateway 接入），**不并入本目录**；其协议逻辑第 1 步单一源化时改指向 `ROS2\arm_ws\src\arm_protocol`。

## 系统部署件（2026-09-06 安装，源码归档 `Jetson_Orin_NX\deploy\`，勿忘勿乱改）

- **arm-stack.service**（/etc/systemd/system，旧界面主模式，can0/netdev）：can_bridge+tcp_gateway，等 can0 容错（缺失安静等待不崩）。**2026-11-11 起已 `disable`**：chardev 默认下 can0 不存在，它会永远等；运维见 `deploy/README.md`，不要与 `arm-telemetry` 同时开。
- **只读遥测自启（2026-11-11）**：`arm-telemetry.service` + `imu-daemon.service` + `imu-ros.service` + `jetson-performance.service`，四个都已 enable；Jetson 重启/崩溃后自动拉起。`jetson-performance` 在 `nvpmodel.service` 之后、IMU/臂栈之前把 governor 切 `performance`（nvpmodel 会把 governor 拉回 schedutil）。`arm-telemetry` 等 `/dev/pcanusb32`，执行 `ros2 launch arm_bringup arm_bringup.launch.py telemetry:=true read_only:=true allow_joint_cmd:=false backend:=chardev schedule:=serial poll_ms:=20 gap_ms:=1.5`（不再写 `poll_order`）；`imu-daemon` 常驻采集；`imu-ros` 发两路 `data_raw` 1000 Hz 与 `status` 5 Hz。源码在 `Jetson_Orin_NX\deploy\`，`install.sh` 安装只读四单元 + `gamepad`/`input-map-sync` 两单元，并 disable 旧 arm-stack。运维：`systemctl status arm-telemetry imu-daemon imu-ros`、`journalctl -u arm-telemetry -n 50`。
- **遥测模式（2026-11-10，P6.1 只读）**：正常由 `arm-telemetry.service` 自启（见上）；手动调试时才 `systemctl stop arm-telemetry` 后 `ros2 launch arm_bringup arm_bringup.launch.py telemetry:=true` → can_bridge + arm_controller（总线主）+ tcp_gateway（`allow_can_send=false`，丢弃一切 CAN 发送；controller 以 `read_only:=true` 只发 9A/9C/92 查询帧，不发 0x81、拒绝任何 JointCmd）+ imu_ros_node（2026-11-11 起一并起，IMU 遥测经网关进界面）。界面侧经 Windows 的 `机械臂操作交互界面/real_bridge.py` 订阅 0x06 遥测帧（SSE，127.0.0.1:8899），只读看图；**此时界面绝不能再用旧轮询通道连**（会双主）。测完按旧 can0/netdev 模式可 `systemctl start arm-stack` 还原；**当前 chardev 默认下 arm-stack 等不到 can0，不要用它还原，仍用 `arm-telemetry`**。
- **arm-ip**（/usr/local/bin）：查 Jetson 当前 IP+栈状态（野外第一步）；界面连哪个 IP 以它为准（DHCP 会变）
- **arm-net-watch**（用户自启服务）：网络三档策略哨兵——有线优先（NM 默认）/没线连 NOZOMU 热点（autoconnect）/双无桌面提醒。状态文件 /tmp/claude/net_state
- 网络策略文档与安装脚本：`deploy\README.md` + `deploy\install.sh`（换机/重刷一键恢复）
- ⚠️ SSH 地址随网络变：实验室 192.168.31.x（有线 DHCP）或 192.168.137.x（热点）——连不上先 `arm-ip`/扫网段

## 键鼠/手柄控制链路（2026-11-11）

- **controller**：`arm_controller/controller_node.py` 的 `/arm/joint_cmd`（算法/高优先级）与 `/arm/remote_cmd`（手柄键鼠）两个订阅都挂 `MutuallyExclusiveCallbackGroup`，stop/jog 串行，避免 MultiThreadedExecutor 乱序。
- **gateway**：`tcp_gateway/gateway_node.py` 的 `_send_lock` + `_send(conn,data)` 原子整帧发送；同一客户端连接会被遥测线程和命令线程同时 `sendall`，不加锁会帧交错（表现为 ACK 慢/命令丢）。
- **手柄/映射服务**：`gamepad.service`（`/home/nvidia/gamepad/gamepad_node.py`，`/dev/input/js0` 已打开，Flydigi Dune Fox）与 `input-map-sync.service`（8899，`/home/nvidia/gamepad/input_map_sync/server.py`）已 enable+start；源码在 `Jetson_Orin_NX/tools/gamepad/`、`tools/input_map_sync/`，unit 在 `deploy/`。**`gamepad.service` 不能加 `Wants=arm-telemetry.service`**：手动 motion 栈运行时启动手柄会把只读栈一起拉起，两个 controller/can_bridge 抢 `/dev/pcanusb32`，gateway 抢 8888；现在只保留 `After`。
- **Windows 桥**：`real_bridge.py` 用常驻命令连接（`_cmd_sock/_cmd_reader/_cmd_connect`），`send_joint_cmd` 写入即返回，不等 ACK；ACK 只用于错误日志，执行结果看 `/arm/cmd_result`。
- **实测**（2026-11-11，用户批准、手放急停）：#4 手腕 2°/s×0.8 s，-7.81°→-6.33°；键盘 E 300 ms（5°/s）走 1.52°；#1 +1°、#2 反向 -1°（94.12→93.52，error=2 锁存）、#3 +1°，均 queue 0。短连接改常驻后停止命令典型 6–13 ms（原 20–100 ms）。
- **Jetson 手柄实测（2026-11-11）**：Flydigi Dune Fox 插 Jetson，`/dev/input/js0` 打开；左摇杆左右切换 #2→#3→#4，界面选中与日志同步（`/arm/gamepad_event`/`gamepad_raw` 链路正常）；选中 #4 后左摇杆向上短推，-2.98°→-0.05°（+2.93°，用户推得略长），err=0。用户随后报告 #3 点动偶发一直动、双击回默认偶发不执行；已把点动刷新改为映射 `jog.rateHz`（当前/默认 **10 Hz**，100 ms，与旧界面键盘一致；2026-11-11 曾试 30 Hz 反而更卡，已回退）、双击窗口 0.42→0.90 s、点动基速默认 `baseDps=10`、`fast` 另加 A（button 0）兜底、D-pad 的 Linux axis 6/7 已补映射、`stopDisable` 在急停锁存中也允许执行、回默认队列改为摇杆持续过死区 0.18 s 才取消，并订阅 `/arm/cmd_result` 记录拒绝。**松手阈值最终为 `max(0.20, deadzone*0.8)`**（0.55 死区→0.44）；2026-11-11 曾错误降到 `max(0.12, dz*0.35)`，阈值越低越难松手，摇杆停在 0.2 仍锁存，是 #3 一直动的直接嫌疑。CAN 侧 `/proc/pcan` errors=0、status=0x0000；#3 30 Hz 速度+停止 10 轮探针停止后漂移 0，未发现 CAN 丢停止帧。探针中 #3 在 -171.14° 附近有到限拒绝；该轴上电位置本来就贴近下限，不作为通信/控制故障判据。待复测。Windows 手柄路径待测。
- **手柄↔电机诊断日志（2026-11-11）**：`Jetson_Orin_NX/tools/diag/hand_motor_log.py` 只读记录 js0 原始事件、`/arm/gamepad_event`、`/arm/remote_cmd`、`/arm/cmd_result`、`/arm/motor_states`；`hand_motor_report.py` 出摘要。首份 219 s 日志确认映射 `jog.rateHz` 仍是 30（命令间隔 40 ms）、`fast` 绑成 axis4，是之后改 10 Hz/A 兜底的依据；同时发现 stop 后 0.6 s 内 #3/#4 仍分别位移 +0.77°/−1.20°，作为点动停止尾巴的待查项。
- **2026-11-11 输入绑定事故（已停手柄）**：界面捕获把 `jog:+`/`jog:-` 同时绑成 LT−（扳机静止值 -1），点动常开；`gamepad_node` 的 `_stop_disable` 又只发 0x80、没清 jog 状态，下一 tick 会继续发 kind=6。已修：捕获先取基线、取变化最大轴、拒绝扳机/同轴同向；`_stop_disable` 清 jog/stop 队列并 `jog_locked` 到摇杆回中；映射加载校验不安全直接禁点动；`core.js` 急停/失能先 `jogStop`。事故后 **`gamepad.service` stop**，controller 曾 `mode=6 LOCKED`（全失联 ≥2s）；2026-11-11 08:1x 部署启用新代码时 controller 重启，LOCKED 被重启清掉，当前 `mode=1 normal`、四台仍 0x80 失能，未调 SafetyReset。失能无抱闸，但更关键的是 0x80 后仍可能有排队的 0x81 停止保持；0x81 会重新施加主动保持力矩，所以手感不是单纯重力。用户已确认电机有明显主动力，结论按 0x81 保持修正；残余位移还叠加了负载/反驱。
- **当前状态（2026-11-11 23:5x 起，用户断电重启后）**：用户已断电重启机械臂，并把 #3 放回上电位置。`arm-telemetry` **active**，只读遥测（controller `read_only:=true`、gateway `allow_joint_cmd:=false`/`allow_can_send:=false`）；tmux `ops:motion` 手动栈已停，未发运动命令。四台在线，约 **#1 0.275°、#2 93.72°、#3 -171.29°（显示已修正；上电位置档案 -171.46°）、#4 -3.26°**，速度/电流 0、error 0、`tx_frames=0`、`last_alarm` 空。**#3 当前是否可失能/掉力必须现场确认，不能仅凭角度判断；不要自行给 #3 发失能。** `gamepad.service` **active**，`/dev/input/js0` 已打开；controller 只读时手柄动作会被拒，起手动 motion 栈后才可用。此前 23:2x 已删除界面「使能」按钮，失能后首次运动由 UI/手柄先发 kind=3(stop-hold) 恢复上力；23:3x–23:4x 已在 #4 真机验证 controller、界面键盘、Jetson 手柄三层。**23:5x 用户提醒历来按键不灵敏、失能失效和回默认失效曾致严重安全事件；已审出并修改界面：急停按钮改锁存（第二次点不再解除，只由「解除急停」释放）、失能逐台等待确认（2.5 s 未确认红色常驻报警，安全指令清排队点动并保留停止→失能顺序）、顶栏回默认改末端→基座逐台 0.5 s 并加路径确认。界面改动尚未真机运动复测，当前仍只读。** **00:1x 显示偏移修正**：用户指出 #3 实际在上电位置而显示 -130；核查 restDeg=-171.46、E4 原为 0，差 4 整圈，判断为圈数丢失导致显示偏移；已将 E4 修为 -40.75（备份 ~/backups/2026-11-12/registry.json.before-restfix-20261112），重启只读栈后 #3 显示 -171.29°、四台电流 0。界面/文档中 -130 的旧记录作废。 起运动栈前必须清理残留测试脚本；停栈前必须确认高势能轴已回落或有人扶住。

- **2026-11-12 01:1x 交互界面标定/控制实装（代码完成，未真机运动）**：新增 controller `/set_calib` 服务与 `calib.py`，只改 registry 的 E0/E4 显示坐标，并把限位、restDeg、defaultPosDeg 按同一物理行程平移；**不发 0x64/0x76、不写 ROM、不动物机**。链路为界面确认 → `real_bridge /calib` → 网关 0x0B → `/set_calib`。界面标定按钮改为真机等控制器返回后才落本地；`applyCalibResult` 对 JSON null 做保护。点动速度上限 20→30°/s、rateHz 从输入映射读取；输入设备 enabled 开关真正生效。急停锁存/失能逐台确认/回默认逐台逻辑未改。验证：`node --check` 三 JS 通过；arm_controller pytest 113 passed（标定 4 项单跑）；无头 Edge 虚拟模式验证键盘点动、急停锁存/解除、标定确认框、真机分支用桩 `setCalib` 调通、无 console/page 错误。Jetson 已 scp 并 colcon build（arm_interfaces/arm_controller/tcp_gateway；CMake 曾误删 `ament_package()`，已补回并重建）；Windows bridge 已重启加载 /calib。**2026-11-12 01:2x 已停 `arm-telemetry` 并起手动运动栈（`read_only:=false`、`allow_joint_cmd:=true`）；新 controller/gateway 已加载，`/arm/status` mode=1、online=[1,2,3,4]、`/set_calib` 已在服务列表，bridge link_up=true；未发任何运动/设零/标定命令，四台保持原位，#3 约 -171.29°，不得失能。** 现场四台约 #1 0.27°、#2 93.71°、#3 -171.29°、#4 -4.74°，电流 0；#3 内部零位仍是上轮误设后的状态，不得再用设零去修。下一步由用户起 motion 栈，先用 #4 验证键盘/锁定，再显式用界面标定；#3 是否可失能必须现场确认。2026-11-12 01:3x 已用不存在的 32 号端到端探测 `/calib → 0x0B → /set_calib`，返回 `#32 不在注册表中`，registry md5 与备份一致，未写有效电机。

- **2026-11-12 02:0x 三号界面标定首次有效写入；网关日志崩溃已修**：用户选三号、设 0 后，controller 档案 E4 -171.21→-169.93、限位 -171.5~77→-170.22~78.28、默认位置 -166→-164.72；按档案回算标定前该运行栈读回三号 **-1.28°**（内部零位误设后的显示残留），所以是 -1.28→0 的 1.28° 平移。只读回读三号 0.0°、cur≈0.56、error 0、angle_src 0x92；四台 #1 0.425°、#2 **-6.29°**、#3 0.0°、#4 0.98°。**#2 从 93.7° 变到 -6.29°，标定只改选中电机，不能解释；需用户确认是否手动动过，确认前不要对 #2 发运动/失能。** 标定 ACK 后 `tcp_gateway` 因 `_done` 在 info/warn 间切换日志级别触发 `ValueError: Logger severity cannot be changed between calls` 退出，界面掉线；已改为固定 info（失败在文本标“失败”），`colcon build tcp_gateway` 后手动重启在 `ops:gw`，bridge `link_up=true`；32 号探测 409 后网关仍存活。界面 `applyCalibResult` 数值按两位小数取整，限位/默认位置/标定结果统一显示并默认保存两位小数。当前手动 motion 栈 controller/gateway 在运行，未发运动命令。

- **2026-11-12 02:1x 界面接口框架补齐（代码/构建完成，运行进程未重启）**：`RegistryEntry.msg` 增补 `note/rest_deg/rest_deg_date/turn_deg`；controller 的 `_entry_to_dict/_dict_to_entry` 映射这四项，`_on_set_registry` 对空值字段保留旧值（E0/E4/限位/默认位置/参考位等），避免整表 upsert 清空标定；设置页只同步名称/协议/减速比/方向。网关新增 `0x0C SET_REGISTRY`（`op=set/remove` → `/set_registry` 或 `/remove_registry_entry`）与 `0x0D SCAN`（→ `/scan`，只发 `0x9A` 只读探测），均回 `0x08 CMD_ACK`（kind registry/scan）。Windows `real_bridge` 新增 `POST /registry`、`POST /scan` 与同步 ACK 辅助；界面设置/增删电机/扫描在真机在线时调用。单测：tcp_gateway 30 passed（本地/Jetson），arm_controller 本地 117 passed、Jetson 113 passed；`node --check` 三 JS 通过；`colcon build --packages-select arm_interfaces arm_controller tcp_gateway` 成功并已 scp 部署。**当前运行的 controller/gateway 仍是旧进程，0x0C/0x0D 要下次起 motion 栈/重启网关才生效；本轮未发运动、停止、失能、标定或档案写入命令。**

- **2026-11-12 05:2x 网关新增 `0x0E SAFETY_RESET`，整臂锁定可从界面复位（真机验证）**：`frames.py` 加 `FRAME_SAFETY_RESET = 0x0E` 与 `decode_safety_reset(payload)`（空载荷→`{"seq":0}`；JSON dict 带 `0≤seq≤0xFFFFFFFF`）；`gateway_node.py` 加 `self.cli_safety_reset = self.create_client(SafetyReset, "/safety_reset")`、`_handle_safety_reset`（`call_async`，结果回 `0x08 CMD_ACK`，`{"kind":"safety", ok, error, seq, msg}`）、`_safety_ack`，`_client_loop` 分发 `FRAME_SAFETY_RESET`。**命名坑（重要）**：controller 用相对名 `create_service(..., "safety_reset", cb)` 且节点命名空间是 `/`，所以真实服务是 **`/safety_reset`**；`ros2 service list` 里还出现的 `/arm/safety_reset` 只是 `gamepad_node` 的客户端名（无服务器），客户端按它建 `service_is_ready()` 永远 false。改用 `/safety_reset` 后一次成功：`ros2 node info /arm_controller` 的 Service Servers 列表可证。单测 `test_frames.py` 加 2 条 → 本地/Jetson 均 32 passed；`colcon build --packages-select tcp_gateway` 后只重启网关（`ops:gw`，`allow_can_send:=false allow_joint_cmd:=true listen_port:=8888`），controller/can_bridge 未重启，故 LOCKED 状态保留；界面点「复位整臂锁定」→ `POST /reset` → 0x0E → controller 回「已复位回 MANUAL」，`/arm/status` mode 6→1、lock_reason 1→0，四台角度 0.345/93.47/-169.93/-5.69 不变（未发运动、未上力）。**注意**：`arm_bringup` 用 ExecuteProcess，杀掉某个子进程不会带走整个 launch（实测 controller/can_bridge 仍在），所以可单换网关而不清 LOCKED。

## 快速接入

- SSH：`192.168.31.114` / `nvidia` / 密码 `1`（登录界面有提示；sudo 密码同 `1`）；**免密已配（2026-09-05）**：Windows `~/.ssh/id_ed25519_jetson_go2`（无口令，`ssh -i` 直连；旧带口令密钥备份为 `.old-passphrase`）
- **远程操作可见性（用户规定）**：一切 Jetson 操作在 Jetson 的 tmux `ops` 会话内执行（send-keys + capture-pane），用户桌面「查看Claude操作」实时可见；不得旁路 SSH 直连（详见 `AI间交流\AGENTS.md` 规则 8）
- **文件整洁纪律（用户要求，电脑与 Jetson 同等待遇，2026-09-08 定案强化）**：①临时/诊断文件一律 `/tmp/claude/`（重启自动清），**任何日志/脚本不得落家目录根**（capture 渲染问题不是借口——结果直接读或落 /tmp/claude 用完即删）；②备份集中归档 `~/backups/<日期>/`（不散落家目录）；③每会话收尾自查家目录（`ls ~ | grep -cE "\.log|\.bak"` 应为 0）；④Jetson 重启后 tmux 会话需重建
- 日常写码环境：Jetson 上已装 VS Code + Claude Code（DeepSeek 供应商）

## 系统现状速查（2026-09-05）

| 项 | 状态 |
|---|---|
| 密码 | `1`（用户定案，keyring 无密码） |
| 桌面 | 自动登录 nvidia（GDM），ToDesk 远程 |
| CAN | **当前 chardev 直用 `/dev/pcanusb32`，can0 不存在**（2026-11-10 起 chardev 为默认模块；旧 netdev/can0 档案见 §CAN）；板载 mttcan 已 blacklist；**PCAN 经 USB HUB 可用；CH340 直插或经 HUB 均可（2026-11-06 双路 1000Hz/30min，见 IMU AGENTS 2.7）** |

> **⚠️ 用户使用提醒（2026-09-07 定论，AI 见到务必提醒，勿静默）**：**交互界面(TCP 8888 满速轮询)与 ToDesk 客户端进程不可共存**——实测 ToDesk 进程在场(即使空挂无人连)叠加界面轮询,十几分钟~小时级必触发内核崩溃(hang/oops,pcan 收包路径缺陷,8.15.2/8.20.0 均未根治);纯界面(无 ToDesk 进程)1h37m+ 稳定。**当前部署(2026-09-07 用户定案)：ToDesk 客户端不自启**(桌面 autostart 已删 + config autostart=0),日常无 ToDesk 进程、界面随时用;用户需要远程看 Jetson 时**由 AI 启动 ToDesk**(`export DISPLAY=:0 XAUTHORITY=/run/user/1000/gdm/Xauthority; nohup /opt/todesk/bin/ToDesk &`),**用完退出**(kill 客户端;todeskd 服务可留,安全且存设置)。AI 见用户要求开 ToDesk 时顺带提醒"用完退出";根治方向 = 收发器到货后启用板载 mttcan。详见情报 03（ToDesk/PCAN）。
| 串口 | CH340 插上即用（IMU 921600→1000Hz）；ttyUSB 编号随插口/枚举变，勿按编号认设备；按 UUID 派角色（IMU AGENTS 2.7） |
| 禁更新 | 图为约束已配（NVIDIA 源停用/apt-daily 禁/6 内核包 hold）——**不得擅自升级 JetPack/L4T/内核/rootfs/BSP** |
| 开机/关机 | 短按两下开机；**关机=长按 10 秒（优雅）**；桌面短按弹 60 秒框；电源键非 input 设备，logind 收不到，勿再折腾短按直关 |

## CAN 技术档案（干活必读）

- 驱动：**PEAK 官方 peak-linux-driver 8.20.0 `make netdev`** 编译的 SocketCAN 版 pcan.ko（2026-09-07 升级；源码 8.13~8.20 在 `Database\USBCAN卡资料_PCAN\02-Linux下驱动\`；chardev 版≠SocketCAN 版）。**⚠️ 8.15.2 有收包缺陷（详见情报 03）：CAN 流量下偶发 pcan_netdev_rx Oops/hang，曾致整机反复重启循环——勿降回 8.15.2**；旧 ko 备份 ~/pcan.ko.bak_8.15.2 仅存档勿用
- 开机服务：`/etc/systemd/system/can0.service`（modprobe can/can_raw/pcan + up can0 1M）
- 热插拔：`/etc/udev/rules.d/99-can0-autoup.rules` + `/usr/local/bin/can0-autoup.sh`（KERNEL can* 匹配 + %k 接口名，多块 USB-CAN 各自触发）
- **已知坑**：
  - can 接口是**虚拟 net 设备**（DEVPATH virtual）——udev 厂商属性匹配不上，只能 KERNEL 名匹配
  - 写脚本别用 shell 嵌套转义（`$1` 会被外层吃掉）——用 sftp 直接写文件
  - brltty 服务抢 USB 串口（已 mask brltty.service + brltty-udev.service + udev 规则禁用）——新装系统要重做
  - 链路验证方法：与 Windows ZLG 分析仪双向对发 1000 帧零丢帧（Jetson cansend / candump）
  - **⚠️ 高 CAN 速率会触发 pcan 驱动 Oops（2026-11-10 实测，整机重启）**：只读自适应探针（4 台 reply-driven 流水线、约 3000 总线帧/s、约 185 Hz/台）运行约 1 分钟后内核崩溃重启；pstore `dmesg-ramoops-0` 记录 `Unable to handle kernel write to read-only memory`、`Internal error: Oops ... pc : pcan_netdev_rx+0x3b8/0x704 [pcan]`，调用链 `pcan_netdev_rx → pcan_usb_decode_msgs → pcan_usb_read_notify`。**8.20.0 仍有此缺陷；提高 CAN 速率前必须从低速率逐步长稳。2026-11-10 第二次实测：31 Hz/台、约 746 帧/s 仅 2 分钟就再次 Oops 重启（同 pc 偏移），所以 30 Hz 也不是安全点。** 当前默认 100ms/5ms 保守档；要上 30Hz 必须先解决驱动（chardev/mttcan/补丁），不能靠压 SocketCAN 频率。
- 电机协议帧：与上位机/交互界面同协议（ID=0x140+电机号，0xA4/0x92 等）——移植协议库时参考 `电机上位机开发\` 与 `机械臂操作交互界面\`
- **CAN 驱动专项（2026-11-10 用户批准，进行中）**：背景=netdev pcan 在高流量下两次 `pcan_netdev_rx` Oops 重启（3000 帧/s 与 746 帧/s 均触发），30Hz 目标暂不可达。方案=备份现有 netdev 模块到 `~/backups/2026-11-10/`，用 8.20.0 源码默认构建 chardev 驱动，卸载 netdev 后加载 chardev，先在 `/dev/pcanusb*` 上用独立只读程序验证 30Hz，稳定后再改 can_bridge 的收发后端；验证完恢复 netdev 与 can0。**2026-11-10 20:55~20:58 已完成离线验证：chardev 下 4 台×3 查询、约 30Hz/台、总 71856 帧/180s，rx=71857（多 1 条状态帧），3 分钟无 Oops、无重启；同负载 netdev 约 2 分钟必崩。** 现 netdev 已恢复、can0 正常、遥测回 100ms 保守档。下一步=把 can_bridge 的收发后端改成 chardev（`/dev/pcanusb32`，`PCAN_INIT`/`PCAN_WRITE_MSG`/`PCAN_READ_MSG`），再端到端 30Hz 长稳。**2026-11-10 21:05~21:09 已完成端到端：can_bridge 新增 `backend:=chardev`，实测 poll_ms=30 约 31Hz、poll_ms=20/10 均约 37Hz（rx 约 448 帧/s、总线约 900 帧/s），无 Oops；说明 chardev 后端可用，当前上限已转到 controller→ROS 路径（每帧约 2ms 开销），不再是驱动。** 另有一条操作坑：chardev↔netdev 切换时**不要直接 rmmod/insmod**——2026-11-10 实测 chardev 卸载过程中 PCAN USB 设备掉线（dmesg `device descriptor read/64, error -110`、`error -71`），`pcan` 长时间停在 Unloading，最后只能重启恢复；以后换驱动模式用「改默认模块 + 重启」而不是热切换。** **2026-11-10 21:35 已把 chardev 模块装为默认**（`/lib/modules/5.15.185-tegra/misc/pcan.ko`，md5 `7d104db3a3da2d219d9a65f44bd61e60`；原 netdev 备份 `~/backups/2026-11-10/pcan.ko.netdev.before-chardev`，md5 `00443b2c…`），重启后 `/dev/pcanusb32` 正常、can0 不存在；`telemetry:=true backend:=chardev poll_ms:=20 gap_ms:=2.0` 实测约 37.6 Hz/台（`/arm/status` rx 451.6 帧/s）、四台在线、0 Oops；随后把 `gap_ms` 降到 **1.5**（仍 poll_ms=20）短测约 **45.7 Hz/台**（rx 548.5 帧/s，回包与发帧匹配）、约 2 分钟 0 Oops。**同台命令间隔实测（`tools/motor_gap_probe.py`，chardev，单台只发 9A/9C/92，每档 50 次）：0/0.2 ms 丢 66.7%；0.5 ms 丢约 46~47%；0.75 ms 丢 33.3%；1.0 ms 时 id2 0%、id3 0.67%（1 条 9C 丢）；1.5 ms 起 id2/id3 均 0%；2.0 ms 0%。所以 1.5 ms 是「当前探针下首个双台全零丢」的保守下限，1.0 ms 已出现偶发丢，0.75 ms 不成立；2 ms 是留余量的安全值，不是实测硬边界。** 另已实现 `schedule=interleaved`（跨电机交错，同台间隔由 `same_motor_gap_ms` 控制，默认 serial 不启用）：`same_motor_gap_ms=2.0`、`poll_ms=20` 实测约 38.3 Hz/台，与 serial 2 ms 差不多；`poll_ms=6` 反而降到约 5 Hz/台（过载）。结论：**交错调度当前不能部署提速，瓶颈是每帧 ROS/Python 处理（约 2 ms/帧），不是帧间等待；下一步必须先做批量/直写路径，再谈交错。** 纯 chardev 交错探针（`tools/motor_interleave_probe.py`，不经 ROS，4 台×3 条）实测：全局 0.5 ms（同台 2 ms）165.5 轮/s、丢 11.29%；全局 0.75/1.0 ms 总丢 25%；全局 1.667 ms（同台 6.67 ms）49.4 轮/s、总丢 0.67%。**id3 有问题的结论已撤回**：v2 线程收包探针（`tools/motor_interleave_probe2.py`）显示 **id3 单独 2 ms、50 Hz 时 0% 丢**；四台 50 Hz 若「6 ms 连发 12 条 + 14 ms 空闲」，id3 丢 12.53%、其他约 2%；同参数把 12 条**均匀铺满 20 ms**（全局 1.667 ms、同台 6.67 ms）总丢 0.67%。→ **id3 不是固有故障，是「突发后空闲」模式的受害者；正解是均匀铺满周期，不是 gap=same/N 后空等。2 ms 只是同台命令下限；50 Hz 时同台自然间隔 6.67 ms，远高于下限。** 50 Hz 四台约 1200 帧/s（1 Mbps 的约 15%），控制带宽充足；更高频需在均匀模式下重新验证 id3 余量。 **2026-11-10 夜 100Hz 尝试（未通过）**：ROS `schedule=interleaved poll_ms=10 same_motor_gap_ms=2.0` 实测仅约 4.8 样本/s/台（/arm/status 的 rx 10s 仅增 576），逐帧 ROS 路径先过载；纯 chardev 直写 `all4 gap=0.833ms round=10ms` 达 98.6 轮/s，id1/2/4 丢 0.20/0.27/0.27%，**id3 丢 51.20%**；id3 单台 100Hz（命令 3.33ms、周期10ms）丢 51.6%，改成命令 2ms、周期10ms 反而 71.6%，而 50Hz（命令2ms、周期20ms）为 0%。→ **不能把 100Hz 失败归因于 #3 本身：单台复测中 id2 在 75/80/90Hz 也出现 0.18%/46.58%/99.41% 的剧烈跳变，id3 在 75/80Hz 改用突发（同台2ms）则为 1.24%/0%，而均匀模式为 99.2%/98.6%；`/proc/pcan` errors=0、status=0。故障随采样率/命令间隔模式跳变，接触不良与电机故障均未证实，当前探针/时序需复核；100Hz 四台统一仍不可部署。** **2026-11-10 23:0x 换线实验（对调 #2/#3 CAN 线与接头）结果不可重复**：all4 100Hz 两次分别 4.1%/4.2%/4.2%/43.8% 与 97.4%/97.4%/97.4%/97.4% 的丢包；单台 100Hz id3 45~64%、id2 88~99%；all4 50Hz 由换线前 0.67% 升到 1.2~5.7%，id3 单台 50Hz 仍 0%；`/proc/pcan` 每次 open 会重置，末次 errors=0。→ **换线没有把故障干净地转移，反而总线低速也变差；不能据此判 #3 电机或线材，先检查两端 120Ω 终端电阻与所有接头是否插实，并改用带序号/回复延迟的探针重测。** **换回原线序后仍不可重复（2026-11-10 23:1x）**：all4 50Hz 两次为 **97.7% 全丢** 与 2.1/2.3/4.4/2.3%；all4 100Hz 两次为 91.3~96.0% 与 0.11/0.11/31.89/0.11%；单台100Hz id3 61.9%、id2 13.7%。→ **同一线序、同一参数，run-to-run 差异比换线前后还大，当前探针在高速下不可重复，不能再拿它判 #3/线材/终端**；先查终端与接头，并把探针改成“每条命令带序号 + 记录回复延迟 + 每轮时间戳”后重测。 **2026-11-10 23:1x 换新分电板与 CAN 端子后仍不可重复**：all4 50Hz 两次 97.3% 与 70.4%；all4 100Hz 两次 41.7/41.8/57.3/41.8% 与 0.00/0.11/31.00/0.11%；单台100Hz id3 0.11%（好）、id2 99.78%（坏）。→ **新硬件没有恢复可重复性，run-to-run 仍可差 70~99 个百分点；不能再让用户按这种数据换硬件。先停硬件排查，改用带序号/延迟的探针，在 20Hz/50Hz 各重复 3 次验证可重复性。**2026-11-10 23:2x 找到探针根因并修复**：`tools/motor_interleave_probe2.py` 的 `spin_until()` 原来用纯 Python 忙等，**一直持有 GIL，接收线程被饿死**，PCAN 缓冲区溢出后表现为随机 70~99% 丢包；改为分段 `time.sleep()` 释放 GIL、最后 200us 自旋，并设 `sys.setswitchinterval(0.0005)`。修复后结果可重复：all4 50Hz 三次 id1/2/4 均 0%、id3 3.1/3.3/4.3%；all4 100Hz 两次 id1/2/4 0/0.11/0.11%、**id3 42.3/44.2%**；单台 100Hz id3 与 id2 均 **0%**。→ **之前的 70~99% 是探针假象，换线/换分电板/换端子都没有必要；#3 单台 100Hz 正常，只在四台并发时丢包，下一步查 #3 并发丢包（配对/命令顺序/回复延迟），不再归因线材或端子。 **2026-11-10 23:3x 命令顺序实验（关键）**：all4 50Hz 把 #3 放最前（ids 3,1,2,4）跑 30s：四台各 4428/4428、全部 **0%**；all4 100Hz 同顺序 3s：id3 4.48%、id1/2/4 0%；100Hz 两两配对（2+3、3+4、1+3）id3 0~0.23%。→ **50Hz 零丢可通过「#3 优先」实现；100Hz 只剩 #3 在四台并发下略丢，是顺序/并发问题，不是电机或线材。** **2026-11-10 23:4x 速率上限扫描**：all4（#3优先）70Hz id3 0.65%、80Hz 2.58%、90Hz 5.62%；100Hz 相位实验为 #3 第一 4.96%、第二 19.31%、第三 41.84%、最后 3.59%；120Hz 38.4%、150Hz 60.3%、200Hz 70.5%。**三台 #1/#2/#4 在 203Hz 实际样本率下仅 0.05/0.11/0.11% 丢包；#3 单台 191Hz 为 0%**。→ **总线/框架对三台可到约 200Hz；全四台的瓶颈是 #3 并发/相位，不是代码间隔或带宽；下一步做相位搜索/专用回复窗口，或把 #3 分到第二 CAN 通道。** **2026-11-11 00:0x 通用自动搜索框架（首版）**：新增 `tools/motor_schedule_auto.py`，输入任意电机 ID，自动试循环移位/反序顺序，按「最大丢包 + 0.25×平均丢包」评分，输出 `motor-schedule-v1` JSON（rate/gap/period/best_order/per_motor_loss），不含任何 ID 特判。实测：50Hz + 每台1个控制占位帧，best=[3,2,1,4] 四台全 **0%**；100Hz 无控制帧 auto best #3 14.16%、100Hz+1控制帧 #3 31.59%。→ **50Hz+控制帧可零丢；100Hz+控制帧仍不行；auto 每候选只跑2s、重复性不足，且控制帧用 0x300+id 哑帧放在状态前，不是真实控制时序，下一步需延长/重复并接真实控制槽位。******注意：**arm-stack 默认仍按 socketcan 启 can_bridge，在 chardev 默认下会连不上 can0**；用 chardev 时必须用 telemetry 模式手动带 `backend:=chardev`，或改 arm-stack 的启动参数。**主线不变**：论文第2章模态/IMU 数据链与机械臂反馈-算法-遥控三通道仍是优先级，本专项只是支撑。
- **只读轮询上限（2026-11-10 实测，工具 `tools\motor_poll_probe.py`）**：4 台各发 9A/9C/92，can0 1 Mbps、ERROR-ACTIVE 无总线错误。周期 100 ms（10 Hz/台）149 帧/s 零丢；50 ms（20 Hz/台）290 帧/s 零丢；33 ms（30 Hz/台）434 帧/s 零丢；20 ms（50 Hz/台）694 帧/s 丢 2.13%（仅 #3）；10 ms（100 Hz/台）1104 帧/s 丢 12.93%。**当前 4 台零丢包上限 = 30 Hz/台；再往上不仅有丢包，还会触发上条 pcan 驱动 Oops，不能当长期工作点**。2026-11-10 曾把 controller 降到 30ms/2ms，实测 **31 Hz/台、约 746 帧/s、3 分钟窗口零丢**，但**同配置约 2 分钟后又触发同一 pcan Oops 重启**——所以 31Hz 也**不是**安全点，默认已退回 100ms/5ms 保守档；18Hz 的元凶确实是 can_bridge 逐帧 INFO 日志（已降 debug），但降日志只解决吞吐，不解决驱动的稳定性。回复 ID 有分叉：**V3（X8）回复与请求同 ID（0x141），V4/V43/V44 回复 0x240+id（0x242~0x244）**——统计时别只看 0x240 段，否则会把 V3 的 100% 回复误判成丢包。跑探针前必须停掉 controller/gateway/界面轮询（单主）。

- **2026-11-12 04:0x 反馈速度报警线加余量（真机教训，已建已重启，04:11:24 起生效）**：`limMaxSpd` 既是命令速度上限，也是 `arm_controller/limit.py` 的反馈速度报警线；旧实现 `over = abs(spd) > lim_spd` 一比就触发，按上限运动（回默认/定位都按 50 度每秒）时驱动器加减速超调必然偶发越线，controller 立刻 `_send_stop_and_repeat`（日志 `反馈速度越限, 已发 0x81 停止保持并重发`，随后十几帧 `STOP 重发`），本次运动被中止，表现为「回默认位置偶发失效」。实测（命令 50 度每秒，`/arm/motor_states` 30 Hz 采样）：#1 基座反馈峰值 **62.2–65.8 度每秒**、#2 大臂 5 度短行程峰值 42，即超调约 1.25–1.32 倍。修法：新增 `speed_trip_level(lim) = lim + max(10.0, 0.6*lim)`（50 → 报警线 80），`monitor_limit` 改用它；`limit_block`（命令侧）仍严格按 `lim_spd` 拦截，命令 55 仍被拒。单测 `test_limit.py` 的 `test_speed_margin_does_not_trip_at_command_cap` 覆盖（50/66/79.9 不触发、81 触发、命令 55 拦截、50 放行），`python -m pytest test/test_limit.py -q` 22 passed。界面 `demo/js/core.js` 的 `LIMIT.spdTrip` 同步同余量；两侧必须一起改。重建后按原参数在 tmux `ops:motion` 重启，重启后 5 轮 6↔0.29 度、3 轮 83.01↔88 度全部到位、**0 次**速度报警。**另：controller 档案的 `defaultPosDeg` 现在是「手柄脱离界面回默认」的唯一目标来源，界面「设为默认位置」会逐台 `POST /registry` 下发（只带 `default_pos_deg`，其余留空保留）；四台当前 0.29 / 83.01 / -166.00 / 0.00。**
- **2026-11-12 03:1x 点动速度上限 30→50**：`controller_node.py` 的 kind=6 分支在 registry 未设 `limMaxSpd` 时的默认上限由 `30.0` 改为 `50.0`（与界面「基础 10°/s × 倍率 1–5」对齐，避免倍率被静默截断），已 scp + `colcon build --packages-select arm_controller`（2.02 s 成功），**当前运行栈未重启，此默认值下次起栈才生效**。同一轮用 `POST /limits` 给四台写入 `limMaxSpd=50`（角度限位保持原值 #1 -91/91、#2 -40/95、#3 -171/90、#4 -124/85，`limMaxIq` 仍 null），运行中的 controller 由 `/set_limits` 直接生效，registry.json 已回读核对。`~/.config/armgo2/input-map.json` 的 `fast` 原本是 `axis4, dir:-1`：扳机静止值 -1 经 `val*dir` 恒过死区，永远判「按住」，这就是「不按加速反而更快、按住加速反而变慢」的根因；界面侧已把轴 4/5 的绑定强制 `dir=1` 并回推，Jetson 侧未改代码。**给扳机绑负方向一定复现该现象。**

## P6.2 语义控制通路（2026-11-11 首段打通）

- `tcp_gateway` 新增帧类型 **0x07 JOINT_CMD**（JSON：`motor_id/kind/deg/spd_dps`）；默认 `allow_joint_cmd=false`，只有显式打开才转 `/arm/remote_cmd`（外部映射低频通道）。
- 指令不直接发 CAN：`allow_can_send` 仍为 false；controller 负责限幅、在线、急停与 0x81 安全链，拒绝时不落总线。
- 启动：`ros2 launch arm_bringup arm_bringup.launch.py telemetry:=true read_only:=false allow_joint_cmd:=true ...`；默认 `read_only=true`、`allow_joint_cmd=false`，即仍只读。
- Windows 桥 `real_bridge.py` 默认只读；只有 `--allow-commands` 才接受 `POST /cmd`。网关回 `0x08 CMD_ACK`（只表示已转 `/arm/remote_cmd`，不代表已执行）。已实测 stop-hold 通路与 ACK；9999° 越限被 controller 拦截。
- P6.3：`/arm/cmd_result`（`std_msgs/String` JSON `motor_id/kind/ok/reason`）随遥测回界面，区分“网关 ACK”与“controller 最终放行/拒绝”；实测 read_only 下 `ok:false reason=read_only=true`。
- **0x0A 软限幅写入（2026-11-11 实现，gateway/controller 已联测）**：`tcp_gateway` 收到 0x0A JSON（`seq/motor_id/lim_min_deg/lim_max_deg/lim_max_spd/lim_max_iq`，null=清除）后转 controller `/set_limits` 服务，controller 写 `registry.json`；不经过 CAN、不碰电机。界面安全页保存限幅时由 `real_bridge /limits` 触发。
- **kind=7 ENABLE（2026-11-11 已部署/已验证）**：`JointCmd.kind=7` → controller `0x88`（V2.4 使能，手册无回复，速度清零）；controller LOCKED 仍允许 kind=7；`real_bridge` 放行 1..7。2026-11-11 实测四台 `0x88 → 0x80` 的 CAN tx/rx，0x80 后无 0x81。**2026-11-11 23:2x 起 demo 顶部「使能」按钮已删除；kind=7 只保留协议兼容。失能后首次运动由 UI/手柄先发 kind=3(stop-hold) 恢复上力，23:3x–23:4x 已真机运动栈复测通过（controller、界面键盘、Jetson 手柄）。**
- **失能回显确认 + 使能闩锁（2026-11-11 20:35 部署/真机验证）**：`arm_controller/enable_guard.py` 的 `DisableTracker` 跟踪 0x80 回显（0x244，约 2 ms；120 ms 超时、≤3 次重发），`controller_node.py` 用 `_armed` 记每台使能态；kind=4 后 kind=6/1/2/5 一律拒，**kind=3(stop-hold) 允许并恢复上力，kind=7 也可恢复**；越限补 0x81 与点动看门狗在失能态跳过；V4 设零后记失能。旧版真机 #4：0x80 后 kind=3/6 无 0x81/0xA2 上总线；重复失能也回显。**2026-11-11 23:2x 改成 kind=3 可恢复后，23:3x–23:4x 已做真机运动验证（controller、界面键盘、Jetson 手柄均通过）；单测 113 passed、colcon build 成功、已部署。**失败时 `/arm/cmd_result` 回 `ok=false “失能未回显（已重发 3 次）”`。
- **2026-11-11 00:48 首次真实小运动通过**：#4 手腕Pitch `-6.67° → -3.66°`（3.01°，5°/s），再回 `-6.67°`，最后 stop-hold；全程 ACK `ok:true`、controller 放行、遥测 deg 与目标一致、err=0。**副作用坑**：0x07 短连接也会被网关当普通 TCP 客户端收到 CAN 推送帧，桥原实现读到第一帧不是 0x08 就报“ACK 类型异常”；已改为循环跳过非 0x08 帧直到 ACK。
- **命令序号与超时（2026-11-11）**：`JointCmd` 增 `uint32 seq`；桥每条命令自增序号，网关 ACK 与 `/arm/cmd_result` 原样带回，桥校验 ACK 序号；桥在 `link_up=false` 或最近 2 s 无遥测时直接拒绝命令。实测 ACK `seq:1`、结果 `seq:1`。
- **按住点动（2026-11-11，真机首测后修正）**：旧 `index.html` 的点动是 **0xA2 速度模式**（每 100 ms 重发速度，松手 0x81）；新 demo 首版误用 0.5° 相对位置增量，真机“一帧一帧”。已改回同语义：`JointCmd.kind=6`（JOG_SPEED，`spd_dps` 带符号），controller 发 `0xA2`（V3 直接速度，V4/V43/V44 力矩上限 50%），demo 经 `/arm/remote_cmd` 每 100 ms 发一次 ±spd，松手/失焦发 kind=3（低优先级遥控通道）。限幅用注册表 limMaxSpd 与软限位，越限拒发。
- **防失控（2026-11-11，真机“偶尔一直运动”后加）**：①controller 速度看门狗——kind=6 每帧续 350 ms，超时自动发 0x81（实测 2°/s 单帧后角度停在 -5.18° 不再变化）；②demo 松手 stop-hold 立即发一次，并在 1 s 内每 200 ms 重发，共 5 次，新一次点动会取消旧重发。
- **停止重发（2026-11-11 23:0x 部署/真机验证）**：单帧 0x81 可能被电机忽略；#3 在 10°/s 下只发 1 帧时 1.5 s 后仍 +10°/s、继续走约 15°。新增 `arm_controller/stop_guard.py` 的 `StopRepeater`：kind=3 首帧后由 controller 补 **10 帧 0x81（50ms，约 0.5s）**，点动看门狗超时与越限补停同路径；kind=4/7 和新运动/位置命令取消待重发。先按 200ms×5 实测：遥控路径 AT_STOP -137.00°，停止后仍到 -131.94°，**5.06° 过冲**；改为 50ms×10 后同一遥控路径 `AT_STOP -118.09°`，`0x81` 从 6.953 至 7.550 共 10 帧，t=7.055 vel=0，最终 **-117.49°、0.60° 过冲、cur 0.60、err 0**。单测 113 passed（新增停止保持恢复用例）。测后 #3 保持使能未失能，避免高势能位置重力砸落。
- **按键点动接真机（2026-11-11）**：控制页的「按住 ± 点动」按钮已删除；`input.js` 的 `jog:+ / jog:-` 在真机模式改为按住调用 `APP.jogStart(id, dir, 10×加速倍率)`、松开 `APP.jogStop`，不再逐帧调 mock；虚拟模式行为不变。真机键鼠点动经 gateway 的 0x07 → `/arm/remote_cmd`。
- **Jetson 侧手柄（2026-11-11）**：接收器插 Jetson 时浏览器看不到设备，改由 `Jetson_Orin_NX/tools/gamepad/gamepad_node.py` 直接读 `/dev/input/js0`，通过 `/arm/remote_cmd` 控臂；不碰 CAN，保留 controller 安全链。默认 Xbox 360 映射，优先读 `~/.config/armgo2/input-map.json`；摇杆死区按映射文件的 `gamepad.deadzone`，带回差；同一根摇杆 X/Y 互斥：一旦某方向过死区就锁住，必须回正到死区 40% 以内才能换方向（不能从上直接转到右完成切换）；初始选中取已发现电机的最小 ID（不依赖控制器回报顺序），切电机 180ms 冷却（遥控够用即可，不追高频）；回默认位置按 ID 从高到低逐台下发、间隔 0.5s（执行中忽略重复触发；手动点动/急停/失能清队列）；点动松手 stop-hold 重发 5 次（与旧界面一致）；急停本地锁存、拔线即停；操作事件发布到 `/arm/gamepad_event`，tcp_gateway 转 0x06 遥测，Windows 桥 SSE 推给 demo 日志页（显示「手柄：…」）；`select`/`jog` 事件带 `motor_id`，界面据此同步右侧选中设备；接收器在 Jetson 时界面只显示/绑定/记日志，不再执行手柄动作，执行权只归 gamepad_node（避免界面与板上各执行一遍）。用法见同目录 `README.md`；原始按键/轴发布到 `/arm/gamepad_raw`，界面可远程捕获键位；映射同步服务 `Jetson_Orin_NX/tools/input_map_sync/server.py` 监听 8899，界面捕获后自动 POST 落盘。
- **2026-11-12 03:3x 手柄「第一次点动被拒」修复（已部署 + 已重启 service）**：真机现象是切换电机后第一次推摇杆必被控制器拒（`已失能，需先停止保持或使能`），松手时补发的 kind=3 反而把上力恢复，所以第二次才动。根因是 controller 侧 `_armed=false`、而界面/手柄节点不知道（界面刷新后本地 `disabled` 归零，或失能是在别处发的）。`gamepad_node.py` 新增 `_auto_rearm(mid, kind)`：`_on_cmd_result` 收到拒绝且 reason 含「失能」时，先 `_publish(mid, 3)` 补一帧停止保持，再按类型重发（kind=6 且正在点动该台 → 立即补一帧同速度点动；kind=5 → 塞回 home_queue 0.2 s 后重试；其余只补停止保持）；每台 1.5 s 防抖（`self._rearm_at`）。同时回默认排队间隔 0.5 s → **1.0 s**。已 scp 到 `/home/nvidia/gamepad/gamepad_node.py` 并 `systemctl restart gamepad.service`（03:29:59 起，pid 45043，js0 已打开）。
- **2026-11-12 03:5x 运动帧前先补一帧停止保持（回默认/点动不再“接受但不动”）**：真机实测同一条 kind=1（目标 83.01°）controller 已接受并打出「V4 绝对定位」，电机却纹丝不动；在它前面补一帧 kind=3 后同一目标立刻到位（#2 93.83→83.01、#3 -169.99→-166.00、#1→0.0、#4→-6.98）。结论：controller 的 `_armed` 闩锁为 true 不等于电机真的带力，位置帧必须在电机已上力时才执行。`gamepad_node.py` 现在在**每台回默认下发前**（`home_queue` 的 due 循环里）与**每次点动开始时**（`_jog` 的 `jog_dir/jog_id` 切换分支）各补一帧 `_publish(mid, 3)`；controller 收到紧随其后的运动帧会自动取消停止重发，不会互相打架。已 scp 到 `/home/nvidia/gamepad/gamepad_node.py` 并 `systemctl restart gamepad.service`（2026-11-12 03:49:46 起 active）。保留 `_auto_rearm` 作兜底（拒绝后才救）。
- **外部映射控制隔离（2026-11-11）**：Windows 界面/键鼠（gateway 0x07）与 Jetson 手柄只发 `/arm/remote_cmd`；controller 侧运动类 kind 1/2/5/6 以 20Hz 槽、每台只保留最新一条排队（`remote_rate_hz=20`、`remote_max_age_ms=250`），安全类 kind 3/4/7 直通；`/arm/joint_cmd` 保留为算法/高优先级直通；`remote_motion_enabled=false` 时遥控运动被拒绝（安全类仍可用）。实现见 `arm_controller/remote_gate.py`；只读态实测 remote kind=6 返回 `read_only=true`，未发 CAN。
- 回滚基线：本地 `D:\CodexCache\backups\arm-go2\2026-11-11-p62\`；Jetson `~/backups/2026-11-11-p62/`。

## 通信冻结（2026-11-11）

- 当前生产：**chardev + serial + poll_ms=20 + gap_ms=1.5，poll_order 不写死（默认档案顺序）**；/arm/status 实测 553 帧/s ≈ **45.5 样本/s/台**，按“50Hz 档”使用，不追精确 50。
- `arm_controller` 有参数 **poll_order**（逗号分隔电机 ID，空=档案顺序；未列出的 ID 自动追加，不丢电机），`arm_bringup.launch.py` 透传；**当前部署不传该参数**。历史 `poll_order:=3,2,1,4` 是把 #3 提到最前、用轮询顺序掩盖 #3 并发丢包的样机特例，用户 2026-11-11 明确指为地雷，已从 service/文档撤下。以后若做顺序优化，必须由通用自动搜索生成并只作实验参数，不得按电机 ID 把特例写进部署。
- **100Hz + 每台 1 控制帧未通过**（最差单台约 31.6% 丢包）；暂停通信优化，回 demo 实装。恢复时先做“每候选 5~10s、重复 3 次取中位数”，并接真实控制槽位，不再用哑帧结论定案。
- 50Hz + 哑控制帧 30s 实测：四台 1467 轮，单台最差 4399/4401（0.05%），可作当前保底。

## 工程约束（本领域）

- **图为禁更新约束**：不升级 JetPack/L4T/内核/设备树/启动链；不替换 rootfs/BSP；任何升级先备份并核对图为兼容包（详见情报）
- **开发提醒（用户 2026-09-04 要求）**：写外设程序（IMU/摄像头/手柄/电机）必须考虑热插拔——udev 事件/固定设备名＋应用层重连，**禁止轮询检测设备**
- **代码注释纪律（用户 2026-09-05 规定，所有 ROS 包模块强制）**：每个功能模块必须有**模块级 docstring**——干什么/移植自哪（JS 源与函数名）/关键语义；移植函数逐句保留 JS 行为注释（不许"看起来等价"擅自简化——limit.py 教训：自以为是优化分支链被测试逮住）；常量带单位与来源（实测档案/手册节号）；真机实证结论就地注日期；节点类/回调注明职责与调用频率；**controller 未来内容量大（流程/算法模块陆续入住），不留注释默认看不懂——新增模块无注释不入库**
- **包内 README 纪律（用户 2026-09-05 规定，所有 ROS 包强制）**：`src/` 下每个 ROS 包目录放一个 `README.md`（人看）——简单介绍包内各模块作用（一句话定位 + 模块表：文件→干什么 + 常用入口/命令），随模块增减同步更新；AI 开发对接仍以 Jetson AGENTS 为准，包 README 不替代 AGENTS
- **领域边界**：IMU 域工作归 IMU 会话（`Database\IMU`），跨域只讨论不定案不落盘；情报写入按「技术事实落盘不必逐条问；改口径/删事实须用户过目」
- 禁更新包列表（hold）：nvidia-l4t-display-kernel / nvidia-l4t-kernel / -dtbs / -headers / -oot-headers / -oot-modules

## V4 零点漂移机制（2026-09-06 确诊 → 已根治，勿再走弯路）

- **机制（历史教训）**：V4 电机 0x20 索引 4（多圈掉电保存）= 0 未开 → 恶性掉电（急停/亏电/卡死重启）→ 多圈计数丢失 → 上电重建 → 显示角离散偏差。X8(V3) 不受影响（无此功能，界面 0x92/E0 校准兜底）
- **✅ 已根治（2026-09-06）+ 物理边界**：ID2/3/4/5 索引 4 全部按手册时序持久开启 + V4 四台重新设零完成——详情见情报 04（V4 零点/上电位置）与 03。**静止掉电/急停 → 重启角度纹丝不动（对照实验通过）**；**急停瞬间关节剧烈甩动 → 丢圈为无抱闸物理极限**（无电甩动的圈数无法记录）
- **✅ 上电参考位校正（2026-09-06 已实现并真机验证：物理急停→摆位→dry-run 判 N=+1/-1→apply E4 折回→界面角度恢复）**：V4 急停甩动丢圈 = 掉电后无电运动的转子整圈（索引 4 只保断电瞬间）→ **规范：人上电前必须把臂人工摆到上电参考位**（界面「记为上电位置」按钮记录；建议低势能安全位 + 刻度/凸点辅助——人工摆放让结构异常在摆位时即暴露，非依赖掉电自落）→ 档案 restDeg（参考位期望显示角）+ turnDeg（转子 1 圈输出角：X6 36:1=10°、X2 28.17:1≈12.78°）→ 读 0x92 比对：**显示差 ≈ N×turnDeg（残差 ≤ tol 2°）＝丢圈 N → E4 = restDeg − raw 直设软件折回（零 ROM，2026-09-06 修正非叠加）**；非整圈残差 = 不在参考位/结构异常 → 不校交人工。代码：arm_controller/rest.py（纯函数 9 单测）+ tools/rest_calib.py（dry-run/--apply/--mark-rest，自动备份）；界面 index.html 每台 V4 卡片「上电位置」显示/记录/设零后失效提示
  - **⚠️ restDeg = 参考位显示角（显示语义, 2026-09-06 修正定论）**: 界面 markRest 直接存 lastAngle(勿减 E4); 校正 **E4 = restDeg − raw 直设**(不叠加——叠加曾致重复补偿大臂多 10°, 真机抓出已修); lost_turns 按显示差判圈(N 正=丢圈)仅防误校。三处 registry(板上/界面/种子) 同步此语义
  - **⚠️ restDeg 是结构参数非永久常量（2026-09-06 用户规定）**：结构更改/重新设零/换电机 → 参考位显示角变 → 档案失效。**必须显式重标**：设零完成后 → 界面「记为上电位置」或 `rest_calib.py --mark-rest`。档案带 restDegDate 时效字段；判定残差超容差时报"档案过期？结构更改？→ 重标"，不许静默错校。后来人/AI 接手先查 restDegDate 与结构变更史；界面设零完成会自动提示重标
  - **SOP 环节（人参与的固定点）**：失能/急停 → **人把臂摆到上电参考位** → 上电 → ①跑 rest_calib dry-run（判 N）②--apply 折回 + 同步 Windows 界面 registry E4 ③参考位显示 ≈ restDeg 后 → 移 defaultPosDeg 作业。总线独占：校正前断开界面 TCP/轮询
  - 自动化方向（controller 二期）：上电自检 = 参考位核对 + 校正 + 状态上报一条龙
- **写入时序（真机验证过，照抄）**：`0x80 失能 → 等 500ms+ → 写 [0x20, 0x04, 0, 0] + i32(1) → 0x76 → 等 12s → 0x92 验证`；**验证判据 = 0x76 前后 0x92 读数连续（0.00° 差值 = 生效）；跳变 = 未生效**
- **⚠️ 0x20 无读命令**（回复=原帧回显），**发值 0 帧 = 写关闭**——"读"索引 4/6/7 只能发幂等写帧观察回复，勿发明值 0 读法（前任 read_idx4.py 每跑一次都在关，此为历史教训）
- **⚠️ 0x20 索引 1（清多圈）真机实验教训（2026-09-06）**：锁态/失能态发送均**无回复**——但**无回复 ≠ 未执行**（0x20 静默写族；实验后 X6 ID3 漂 3 圈疑似其副作用）——**勿拿清多圈当测试/归位手段**；"校正自动归位固件"路线已放弃（E4 累计校正溢出界 ~16 年，够用）；若发现 0x20 帧排队"重启生效"，下次重启 raw 跳变时由界面自动校正处理（整圈差）
- **仅失能态能写 ROM**（手册 2.36.1）：V4 上电自动闭环锁定态写 ROM 被拒（只进 RAM，0x76 后回 0 = 前任"持久失败"根因）
- 排查"V4 全不动/V3 正常"先看 9A 电压与 err 位（~19.4V 时 V4 报 0x0004 低压锁存拒运动——电源亏电乌龙教训）
- 卡死事件（2026-09-06 已定论一次，其余未定论）：**GPU（nvgpu）SM machine check → oops → panic**（ramoops 实锤，非冷死非 WiFi 网卡）；对策 = `sudo nvpmodel -m 4`（40W 档，MAXN_SUPER 降档）——当前用 40W；重启后以 `nvpmodel -q` 确认（是否需重设未定论）；复现时抓 pstore（/sys/fs/pstore/ ramoops）+ journalctl -k + tegrastats

## ROS2 控制栈（2026-11-07：九包＝臂六包 + IMU 三包，全部完成）

- **包地图与边界规则（2026-09-05 架构决议，勿破）**：
  - **命名规律**：`arm_` 前缀 = 臂脉塔电机域专属（interfaces/protocol/can_bridge/controller）；**外设（IMU/摄像头/手柄）独立 driver 包、用自己的名**（如 `imu_hi12s2`；**类型在前、型号在后**，旧写法 hi12s2_imu 作废），不并入臂域；ROS 惯例=协议随设备走，**arm_protocol 只装脉塔电机协议**，其余设备协议归各自 driver，不得并入（边界声明在包 README）
  - **arm_controller = 臂主控总包，一名到底**（命名决议：曾议拆 supervisor+controller，撤销——中小型项目一包演进更常用）：一期=档案/轮询/安全链/流程服务；**二期控制算法模块（后坐抑制等）挂入本包 control/ 或作扩展节点**，届时安全语义=controller 持总闸与授权包络、算法在包络内自主（生成 vs 执行判据写架构文档）
  - **tcp_gateway = Windows 前端（公用）↔ Jetson 统一入口**（非 arm 专属，故不叫 arm_gateway）：一期 v1 帧透传（臂域）→ 二期语义化接 controller → 三期接入外设监控（**2026-11-11 起 IMU 曲线已接入、手柄回显已有，摄像头未接**）；**边界：视频走独立流不进帧网关；实验高频数据不出 Jetson（1kHz 采样本地 rosbag），前端只看降频**
  - **单主纪律**：任何时刻总线只有一个轮询/命令主（Windows 界面或 Jetson 栈，二选一，v1 透传期=界面主、controller 只旁听不轮询）
- **六包全部完成（2026-09-06）**：arm_interfaces → arm_protocol(pytest 5228) → can_bridge → arm_controller(88 单测+真机全路径) → tcp_gateway(v1 帧透传界面零改动实测过) → arm_bringup(launch 双模式)；系统部署件 arm-ip/arm-net-watch 已装；**arm-stack.service 是旧 can0 模式，2026-11-11 起已 disable**；当前开机自启是 `arm-telemetry.service` + `imu-daemon.service` + `imu-ros.service` + `jetson-performance.service`（见 §系统部署件；源码与安装见 deploy\README.md）
- **九个包（2026-11-07）**：上面六包之外，`src/` 里还有 IMU 三包——`imu_core`（厂家无关：identity/roster/record/ring/quota/exporter/sync + 47 单测）、`imu_hi12s2`（protocol/link/driver/daemon/ctl/ros_node/identify_cli）、`imu_bringup`（launch + config/imu.yaml）。**两个 bringup 不通用**：`arm_bringup` 只管臂，`imu_bringup` 只管 IMU。
- **同步机制（已实践）**：Windows 改源码 → `scp -i ~/.ssh/id_ed25519_jetson_go2 -r ROS2/arm_ws/src/<包> nvidia@…:~/ROS2/arm_ws/src/` → tmux ops 内 `cd ~/ROS2/arm_ws && source /opt/ros/humble/setup.bash && colcon build --packages-select <包>` → `source install/setup.bash`
- **registry 三处同步（2026-11-10 教训）**：界面 `机械臂操作交互界面\dist\机械臂操作交互界面\机械臂注册表.json`（用户标定时的最新 E4/restDeg）与 Jetson `~/ROS2/arm_ws/config/registry.json`、源码种子 `src/arm_controller/config/registry.json` 必须同版。本次 Jetson 仍是 2026-09-06 旧档案（#2 的 E4=89.98），界面已是 2026-11-07（E4=170.01），差 80.03° 正好等于大臂显示角误差；已用界面版覆盖 Jetson（备份 `~/backups/2026-11-10/registry.json.before-sync`）并同步种子。改标定后先同步 registry 再看角度，否则会误判电机/编码器。
- **⚠️ 新终端环境**：bashrc 未配 ROS——每个新 tmux 会话必须显式 `source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash`（否则 ros2 命令找不到）
- **⚠️ Humble 兼容（2026-09-05 真机踩坑）**：无 `QoSPresetProfile`（用 `QoSProfile(depth=100, history=HistoryPolicy.KEEP_LAST)`）；CLI `topic pub/echo` 默认 BEST_EFFORT 与节点 RELIABLE 不匹配——CLI 测试要加 `--qos-reliability reliable`；接口包构建需 rosidl_default_generators（已装）
- **ROS2 节点跑法**：`ros2 run` 找 executable 有兼容怪癖（setuptools 新版装 bin/）→ 直接跑命令名（`can_bridge`）更稳
- **can_bridge 真机验证工具链**：tools/real_probe.py（0x9A/0x92 快速探测）、tools/full_read_probe.py（全只读命令 static/dynamic 两段）；跑法见文件头注释
- **协议改动联动纪律**：改交互界面 index.html（JS 源）→ 界面 Node 回归 → arm_protocol 重跑 `tools/gen_golden.js` + `gen_rand_vectors.js` → pytest 全绿 → 同步 Jetson
- **tcp_gateway 演进备忘（不许止步 v1）**：v1 帧透传(ESP32 TCP 兼容，界面零改动) → 二期界面语义化+安全链下沉 arm_controller → 三期多前端接入（详见情报）
- V3 相位跟踪/限幅判定（v3TrackOf/v3PosDual/limitBlock）归 arm_controller 轮移植（见界面测试文件）；电机闭环运动验证按 SOP 待 controller 阶段
- **✅ 已完成（2026-09-05，0x9D 教训派生）**：arm_protocol 解析分支**逐分支盘点**（黄金向量只保证"两实现一致"，不保证"实现正确"；已对照 V3.9/V4.4 手册原文 + 真机帧库复核，结果见情报 05）

## IMU 外设（2026-11-07；器件与协议事实见 `IMU_HI12S2_MI1\AGENTS.md`）

IMU 不归臂域，但和臂共用同一个 workspace。结构是「daemon 独占串口 ＋ ROS 节点只订阅」，所以启动顺序和边界都不能错。

### 起停

```bash
source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
imu_daemon            # 常驻采集，等价 python3 -m imu_hi12s2.daemon
imu_ctl status        # 两路 streaming、crc_bad=0 才算正常
imu_ctl shutdown      # 停
```

判据：日志出现「岗位 base <- /dev/ttyUSBx」与「采集循环启动（select 单线程）」。

### 掉线自愈（2026-11-07 起）

daemon 自己会发现设备掉线并把它找回来，**不用再重启进程**。判据两条，任一成立即触发：

- 设备节点消失（USB 重新枚举；实测掉线后 `ttyUSB2` 会变成 `ttyUSB0`）；
- 节点还在但 **3 s** 没有新帧（fd 死掉时 `select` 仍返回可读、读回 0 字节，就是过去那种「假活」）。

找回方式：先按这台设备原来的 **USB 物理口**（如 `1-3.2`）找，再扫其它没被另一路占用的口，**并用 UUID 确认还是它**；认不上就关掉继续找。实测从拔到恢复约 7 s，日志会写「设备已重连（第 N 次）」。录制不受影响：录制按岗位写文件，岗位不变，帧直接续写同一个 bin，中断那段在 `sys_time` 上表现为一个明显跳变（实测 6.58 s）。

如果日志出现「打开 xxx 超时：疑似 CH340 楔死，停止自动重连」，说明芯片真死了，自动重连会主动停手——先跑 `ch340_recover.py`，再 `imu_ctl rescan`。

可调参数在 `~/.config/imu/daemon.json`：`stall_s`（默认 3.0，判掉线的静默时长）、`open_timeout_s`（默认 4.0，open 超时即判挂起）、`reconnect_s`（首次重试间隔，之后按 1.5 倍退避到 30 s）。

### 录制、倒带、导出

| 目的 | 命令 |
|---|---|
| 开始录制 | `imu_ctl record start --tag 实验名` |
| 停止录制 | `imu_ctl record stop` |
| 列出录制 | `imu_ctl sessions` |
| 保护某次不被配额删 | `imu_ctl keep <目录名>` |
| 立刻执行配额 | `imu_ctl quota` |
| 倒带最近 30 s | `imu_ctl dump --last 30 --tag 补录` |
| 拔插后重新扫口 | `imu_ctl rescan` |
| 导出 CSV | `python3 -c "from imu_core.exporter import export_csv, verify; d='/home/nvidia/imu_data/<目录>'; print(verify(d,'muzzle')); export_csv(d,'muzzle','/tmp/m.csv')"` |
| 界面控制录制 | 0x09 JSON → `tcp_gateway` → `imu_daemon` ctl.sock；支持 `start/stop/sessions/keep/status`，每秒广播 `type="record"`；不经过 controller 或运动链（2026-11-11 接入） |
| 静态标定（零偏/噪声/Allan/温漂） | `python3 -m imu_core.calib <会话目录> --json /tmp/c.json` |

`imu_ctl` 的 `--json` 是全局参数，要写在子命令前面。

### ROS 话题

```bash
ros2 launch imu_bringup imu.launch.py
ros2 topic hz /imu/muzzle/data_raw --window 100   # 不加 --window 默认窗口 10000，很久不出数
ros2 topic echo /imu/muzzle/status --once         # 5 Hz 状态 JSON
```

daemon 没起时节点每 2 s 重试；daemon 起来后自动接上。

### 进界面（2026-11-11）

`imu_ros_node` 每个 role 另发 `/imu/<role>/status`（5 Hz，`std_msgs/String` JSON：role/uuid/t_rx_ns/temp/status/acc_sat/gyr_sat/static/utc_unsync/sout_pulse/seq/rate_hz），参数 `status_hz` 默认 5.0。`tcp_gateway` 订阅两路 `data_raw` 与 status，按 **50 Hz** 抽帧合并成 `type="imu"` 遥测（role/t/quat/gyro deg/s/acc g/euler/temp/status/...），经 Windows `real_bridge.py` SSE 推到 demo；界面默认 **20 Hz** 入图，设备与录制始终 1000 Hz。gateway 参数：`imu_enable`、`imu_rate_hz`、`imu_stale_s`、`imu_topics`、`imu_status_topics`。实现与验证见 `机械臂操作交互界面\demo\AGENTS.md` §5。

当前运行态（2026-11-11）：`imu_daemon` 与 `imu_ros_node` 由 systemd 管理（`imu-daemon.service` / `imu-ros.service`），重启后自动拉起；**`imu_ros_node` 在双路 1000 Hz 下约占单核 90%（Python/GIL 单线程），是整体完成后的优化项**（拆分 base/muzzle、C++ 发布，或给界面单独 50 Hz 话题）；`jetson-performance.service` 在 `nvpmodel` 之后把 governor 切 `performance`（`imu-daemon` 的 ExecStartPre 兜底），daemon 干净窗口约 1002 fps；`~/imu_data` 用量 2093 MB / 2 GB（超配额），只读验收用 `imu_ctl dump --last 30`，不要再 `record start` 触发清理。

开机竞态（2026-11-11 实锤并修复）：`imu_ros_node` 的 subscribe 应答第一行 JSON 后面紧跟二进制流，二者可能落在同一个 `recv`；旧代码 `while not head.endswith(b"\n")` 会在 ACK+二进制同包时一直读二进制、永远等不到结尾换行（表现为开机后节点卡住、话题无发布者）。现在按第一个换行切、`rest` 保留进 `self.buf`，并在 `imu-ros.service` 启动前等 `/home/nvidia/.local/share/imu/ctl.sock`。

IMU 角色开机竞态（2026-11-11 实锤并修复）：CH340 刚枚举时第一条 LOG VERSION 可能丢，`Hi12s2Driver.identify()` 会降级成 `usb_path:...`，`assign_roles` 把它记为 `unassigned`（实测 base 被记成 `usb_path:1-3.2.3`，unassigned 流按 muzzle 角色发，`/imu/muzzle/data_raw` 从 200 Hz 变成 387 Hz）。现在 `DeviceWorker.open_and_identify()` 对弱身份多问两次 UUID（`identify(force=True)`），`imu-daemon.service` 的 ExecStart 也会等两个 `/dev/ttyUSB*` 出现后 settle 2 s。若已出现 `unassigned`，重启 `imu-daemon` 再识别；不要按 ttyUSB 编号认设备。

### 文件地图

| 东西 | 路径 |
|---|---|
| 代码（板上） | `~/ROS2/arm_ws/src/imu_{core,hi12s2,bringup}`，真源为 Windows 仓库同路径 |
| 串口级工具（板上） | `~/imu_probe/baseline/`：`ch340_recover.py`（恢复）、`baseline_run.py`（30 s 健康长测）、`hi12_link.py`（链路层） |
| 串口级工具（仓库） | `Jetson_Orin_NX\tools\imu\`：上面三个脚本的源码，另有 `ttydiag.py`（应急诊断，会独占串口） |
| 花名册运行态 | `~/.config/imu/imu_roles.json`；模板在 `src/imu_bringup/config/imu_roles.json` |
| 录制数据 | `~/imu_data/<UTC>_<tag>/`，默认 2 GB 配额 |
| daemon 日志 | `~/imu_probe/daemon.log` |
| 拓扑缓存 | `~/imu_probe/topology.json`，HUB 换口后用 `ch340_recover.py --cache-topology` 刷新 |

### 故障速查

| 症状 | 根因 | 处置 |
|---|---|---|
| `status` 说 streaming 但帧数不涨且 `idle_s` 一直涨 | 设备掉线但检测还没到期，或旧版本 daemon（无自愈） | 等 3 s 让它自动重连；仍是老版本就重启 daemon |
| 角色 `unassigned` 且报 WARN | 花名册里没有这个 UUID（换件或新设备） | `imu_identify --bind uuid:<UUID>=muzzle`（base 同理） |
| 日志「打开 xxx 超时：疑似 CH340 楔死，停止自动重连」 | open 挂起（楔死），自动重连已主动停手 | `ch340_recover.py` 恢复后 `imu_ctl rescan`，不用重启 daemon |
| open 报 `[Errno 5] I/O error` 或 open 超时 | CH340 wedged | `echo 1 | sudo -S python3 ~/imu_probe/baseline/ch340_recover.py` |
| 某一路 937~940 fps、`sys_time` 每 16 帧缺 1，CRC 仍 0 | 线材接触不良或 HUB 口坏 | 换线换口，别先怀疑主频 |
| 两路都 0 帧但 open 正常 | 0x91 输出被静音（查询或探测后没恢复） | 重发 `LOG HI91 ONTIME 0.001`，或重启 daemon |
| ROS 话题没数据 | daemon 没起或 socket 路径不符 | 先 `imu_ctl status`，再查 `imu.yaml` 的 `socket_path` |

### 边界与禁止

- 串口只能由 daemon 独占：任何工具都不要自己 `open` `/dev/ttyUSB*`（会抢端口，还会触发死锁）。
- 不要 reset CH340 芯片本身（会把设备整条打下 USB 总线），恢复一律走 `ch340_recover.py` 的 hub-first 链。
- 不要用 ttyUSB 编号或 by-path 当身份，身份只按出厂 UUID。
- 帧级时间基准是 `t_rx_ns`（CLOCK_MONOTONIC 接收时刻），不要用帧内 `system_time`（u32 ms、24 h 回绕）；数据契约见 `IMU_HI12S2_MI1\AGENTS.md` §2。
- 报两路时差或相位时必须同时给 NCC 与激励位置；NCC < 0.8 时互相关峰会给出 ±2~4 ms 假值。

## 日志与验证

- 操作监控：用户桌面「查看Claude操作」→ tmux ops 会话
- 内核/系统日志：`journalctl`（sudo）；CAN 错误看 `ip -d link show can0` 的 berr-counter
- **2026-11-10 21:13 启动的异常记录（已由 21:25 干净重启恢复，未复现）**：该次启动后 GNOME Shell 起不来（`journalctl -b`：`Failed to start GNOME Shell on X11`、`Unrecoverable failure in required component org.gnome.Shell.desktop`）；同一启动 85~87 s 另有 3 次 `m_next+0x44` / `seq_read` Oops，`Comm: fuser`，**不是 pcan 签名**。21:25 重启后 GUI 与 100 ms 只读遥测连续 5 分钟正常、0 Oops；根因未定，再遇到先抓 `journalctl -b -1` 与 `dmesg`，不要归因到电机。
- 串口读 IMU：**不要**直接 `stty`/`cat /dev/ttyUSB0`（会与 daemon 抢端口并可能触发死锁）→ 用 `imu_ctl status` 看帧数、`imu_ctl dump --last 30` 取数据；健康检查用 `python3 ~/imu_probe/baseline/baseline_run.py --duration 30`（需先停 daemon）
