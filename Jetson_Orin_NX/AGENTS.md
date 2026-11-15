# Jetson_Orin_NX — AI 对接文档

> 本目录 = Jetson 主控（图为 T801 + Orin NX 16GB）开发侧；人看 `README.md`；AI 看本文件。
> **本文件是 Jetson 侧的事实与操作主文档（自足：本目录单独拷走也能干 Jetson 的活）**。`AI间交流\情报\02_硬件构型.md`、`03_通信与IMU.md` 只做跨模块索引；两边冲突时**以本文件为准**，并回头改情报册，不反向移植。
> **目录边界（2026-09-05 用户定案）**：本目录只放 Jetson 板上运行的内容（`ROS2\arm_ws\`＝ROS2 源码单一源，与 Jetson 侧 `~/ROS2/arm_ws` 同名镜像）；Windows 操作前端＝顶层 `机械臂操作交互界面\`，与本目录是客户端-服务端关系（tcp_gateway 接入），**不并入本目录**；其协议逻辑第 1 步单一源化时改指向 `ROS2\arm_ws\src\arm_protocol`。

## 系统部署件（2026-09-06 安装，源码归档 `Jetson_Orin_NX\deploy\`，勿忘勿乱改）

- **arm-stack.service**（/etc/systemd/system，旧界面主模式，can0/netdev）：can_bridge+tcp_gateway，等 can0 容错（缺失安静等待不崩）。**2026-11-11 起已 `disable`**：chardev 默认下 can0 不存在，它会永远等；运维见 `deploy/README.md`，不要与 `arm-telemetry` 同时开。
- **只读遥测自启（2026-11-11）**：`arm-telemetry.service` + `imu-daemon.service` + `imu-ros.service` + `jetson-performance.service`，四个都已 enable；Jetson 重启/崩溃后自动拉起。`jetson-performance` 在 `nvpmodel.service` 之后、IMU/臂栈之前把 governor 切 `performance`（nvpmodel 会把 governor 拉回 schedutil）。`arm-telemetry` 等 `/dev/pcanusb32`，执行 `ros2 launch arm_bringup arm_bringup.launch.py telemetry:=true read_only:=true allow_joint_cmd:=false backend:=chardev schedule:=serial poll_ms:=20 gap_ms:=1.5`（不再写 `poll_order`）；`imu-daemon` 常驻采集；`imu-ros` 发两路 `data_raw` 1000 Hz 与 `status` 5 Hz。源码在 `Jetson_Orin_NX\deploy\`，`install.sh` 安装只读四单元 + `gamepad`/`input-map-sync` 两单元，并 disable 旧 arm-stack。运维：`systemctl status arm-telemetry imu-daemon imu-ros`、`journalctl -u arm-telemetry -n 50`。
- **手动运动栈 `arm-motion.service`（2026-11-14 查实）**：`/etc/systemd/system/arm-motion.service`，`Restart=always` / `RestartSec=5` / `KillSignal=SIGINT` / `TimeoutStopSec=15`，ExecStart 就是 `ros2 launch arm_bringup arm_bringup.launch.py telemetry:=true read_only:=false allow_joint_cmd:=true backend:=chardev schedule:=serial poll_ms:=20 gap_ms:=1.5`。与 `arm-telemetry` 互斥（同一时刻只能有一个总线主）。**直接 `kill` 它会在 5 s 后被 systemd 自动拉回来，变成双主抢总线**（2026-11-14 单机探针因此作废一轮）；要停必须 `echo 1 | sudo -S systemctl stop arm-motion`，要起用 `sudo systemctl start arm-motion`。任何单主探针、改参或换调度测试都按这条走。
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
- **Jetson 手柄实测与调参（2026-11-11）**：Flydigi Dune Fox 插 Jetson、`/dev/input/js0` 打开；左摇杆左右切换 #2→#3→#4，界面选中与 `/arm/gamepad_event` 日志同步；选中 #4 短推 +2.93°、err=0。调参当前值：`jog.rateHz`=10 Hz（30 Hz 更卡，已回退）、双击窗口 0.90 s、`baseDps=10`、`fast` 另加 A（button 0）兜底、D-pad 补 Linux axis 6/7、急停锁存中 `stopDisable` 仍可执行、回默认队列需摇杆持续过死区 0.18 s 才取消、订阅 `/arm/cmd_result` 记拒绝；**松手阈值 `max(0.20, deadzone*0.8)`**（阈值越低越难松手，曾误降到 `max(0.12,dz*0.35)`，是 #3 一直动的直接嫌疑）。CAN 侧 `/proc/pcan` errors=0、30 Hz 速度+停止 10 轮漂移 0、未丢停止帧；#3 在 -171.14° 附近有到限拒绝（该轴上电位置贴近下限，不作故障判据）。诊断工具：`Jetson_Orin_NX/tools/diag/hand_motor_log.py` 只读记录 js0 原始事件与 `/arm/gamepad_event`、`/arm/remote_cmd`、`/arm/cmd_result`、`/arm/motor_states`，`hand_motor_report.py` 出摘要。Windows 手柄路径待测。
- **2026-11-11 输入绑定事故（已停手柄）**：界面捕获把 `jog:+`/`jog:-` 同时绑成 LT−（扳机静止值 -1），点动常开；`gamepad_node` 的 `_stop_disable` 又只发 0x80、没清 jog 状态，下一 tick 会继续发 kind=6。已修：捕获先取基线、取变化最大轴、拒绝扳机/同轴同向；`_stop_disable` 清 jog/stop 队列并 `jog_locked` 到摇杆回中；映射加载校验不安全直接禁点动；`core.js` 急停/失能先 `jogStop`。事故后 **`gamepad.service` stop**，controller 曾 `mode=6 LOCKED`（全失联 ≥2s）；2026-11-11 08:1x 部署启用新代码时 controller 重启，LOCKED 被重启清掉，当前 `mode=1 normal`、四台仍 0x80 失能，未调 SafetyReset。失能无抱闸，但更关键的是 0x80 后仍可能有排队的 0x81 停止保持；0x81 会重新施加主动保持力矩，所以手感不是单纯重力。用户已确认电机有明显主动力，结论按 0x81 保持修正；残余位移还叠加了负载/反驱。
- **当前状态（2026-11-11 23:5x 起，用户断电重启后）**：用户已断电重启机械臂，并把 #3 放回上电位置。`arm-telemetry` **active**，只读遥测（controller `read_only:=true`、gateway `allow_joint_cmd:=false`/`allow_can_send:=false`）；tmux `ops:motion` 手动栈已停，未发运动命令。四台在线，约 **#1 0.275°、#2 93.72°、#3 -171.29°（显示已修正；上电位置档案 -171.46°）、#4 -3.26°**，速度/电流 0、error 0、`tx_frames=0`、`last_alarm` 空。**#3 当前是否可失能/掉力必须现场确认，不能仅凭角度判断；不要自行给 #3 发失能。** `gamepad.service` **active**，`/dev/input/js0` 已打开；controller 只读时手柄动作会被拒，起手动 motion 栈后才可用。此前 23:2x 已删除界面「使能」按钮，失能后首次运动由 UI/手柄先发 kind=3(stop-hold) 恢复上力；23:3x–23:4x 已在 #4 真机验证 controller、界面键盘、Jetson 手柄三层。**23:5x 用户提醒历来按键不灵敏、失能失效和回默认失效曾致严重安全事件；已审出并修改界面：急停按钮改锁存（第二次点不再解除，只由「解除急停」释放）、失能逐台等待确认（2.5 s 未确认红色常驻报警，安全指令清排队点动并保留停止→失能顺序）、顶栏回默认改末端→基座逐台 0.5 s 并加路径确认。界面改动尚未真机运动复测，当前仍只读。** **00:1x 显示偏移修正**：用户指出 #3 实际在上电位置而显示 -130；核查 restDeg=-171.46、E4 原为 0，差 4 整圈，判断为圈数丢失导致显示偏移；已将 E4 修为 -40.75（备份 ~/backups/2026-11-12/registry.json.before-restfix-20261112），重启只读栈后 #3 显示 -171.29°、四台电流 0。界面/文档中 -130 的旧记录作废。 起运动栈前必须清理残留测试脚本；停栈前必须确认高势能轴已回落或有人扶住。

- **2026-11-12 01:1x 交互界面标定/控制实装（代码完成，未真机运动）**：新增 controller `/set_calib` 服务与 `calib.py`，只改 registry 的 E0/E4 显示坐标，并把限位、restDeg、defaultPosDeg 按同一物理行程平移；**不发 0x64/0x76、不写 ROM、不动物机**。链路为界面确认 → `real_bridge /calib` → 网关 0x0B → `/set_calib`。界面标定按钮改为真机等控制器返回后才落本地；`applyCalibResult` 对 JSON null 做保护。点动速度上限 20→30°/s、rateHz 从输入映射读取；输入设备 enabled 开关真正生效。急停锁存/失能逐台确认/回默认逐台逻辑未改。验证：`node --check` 三 JS 通过；arm_controller pytest 113 passed（标定 4 项单跑）；无头 Edge 虚拟模式验证键盘点动、急停锁存/解除、标定确认框、真机分支用桩 `setCalib` 调通、无 console/page 错误。Jetson 已 scp 并 colcon build（arm_interfaces/arm_controller/tcp_gateway；CMake 曾误删 `ament_package()`，已补回并重建）；Windows bridge 已重启加载 /calib。**2026-11-12 01:2x 已停 `arm-telemetry` 并起手动运动栈（`read_only:=false`、`allow_joint_cmd:=true`）；新 controller/gateway 已加载，`/arm/status` mode=1、online=[1,2,3,4]、`/set_calib` 已在服务列表，bridge link_up=true；未发任何运动/设零/标定命令，四台保持原位，#3 约 -171.29°，不得失能。** 现场四台约 #1 0.27°、#2 93.71°、#3 -171.29°、#4 -4.74°，电流 0；#3 内部零位仍是上轮误设后的状态，不得再用设零去修。下一步由用户起 motion 栈，先用 #4 验证键盘/锁定，再显式用界面标定；#3 是否可失能必须现场确认。2026-11-12 01:3x 已用不存在的 32 号端到端探测 `/calib → 0x0B → /set_calib`，返回 `#32 不在注册表中`，registry md5 与备份一致，未写有效电机。

- **2026-11-12 02:0x 三号界面标定首次有效写入；网关日志崩溃已修**：用户选三号、设 0 后，controller 档案 E4 -171.21→-169.93、限位 -171.5~77→-170.22~78.28、默认位置 -166→-164.72；按档案回算标定前该运行栈读回三号 **-1.28°**（内部零位误设后的显示残留），所以是 -1.28→0 的 1.28° 平移。只读回读三号 0.0°、cur≈0.56、error 0、angle_src 0x92；四台 #1 0.425°、#2 **-6.29°**、#3 0.0°、#4 0.98°。**#2 从 93.7° 变到 -6.29°，标定只改选中电机，不能解释；需用户确认是否手动动过，确认前不要对 #2 发运动/失能。** 标定 ACK 后 `tcp_gateway` 因 `_done` 在 info/warn 间切换日志级别触发 `ValueError: Logger severity cannot be changed between calls` 退出，界面掉线；已改为固定 info（失败在文本标“失败”），`colcon build tcp_gateway` 后手动重启在 `ops:gw`，bridge `link_up=true`；32 号探测 409 后网关仍存活。界面 `applyCalibResult` 数值按两位小数取整，限位/默认位置/标定结果统一显示并默认保存两位小数。当前手动 motion 栈 controller/gateway 在运行，未发运动命令。

- **2026-11-12 02:1x 界面接口框架补齐（已部署）**：`RegistryEntry` 增补 `note/rest_deg/rest_deg_date/turn_deg`，`_on_set_registry` 对空值字段保留旧值（避免整表 upsert 清空标定）；网关新增 `0x0C SET_REGISTRY`（`op=set/remove`）与 `0x0D SCAN`（→ `/scan`，只发只读 `0x9A`），均回 `0x08`；bridge 加 `POST /registry`、`POST /scan`。单测 tcp_gateway 30、arm_controller 117 passed，已 scp + colcon build。

- **2026-11-12 06:0x 网关新增 `0x0F REST_FIX`：上电参考位核对 / 丢圈显示校正（已部署、真机只读核对通过，未写入）**：`frames.py` 加 `FRAME_REST_FIX = 0x0F` 与 `decode_rest_fix`（`{seq, motor_id 1..32, apply bool}`，非法载荷返回 None）；网关加 `cli_get_registry` 与 `_handle_rest_fix`：读 `/get_registry` 找该台 → V3 直接拒（无多圈计圈）→ NaN 转 None → `restcheck.rest_check(display, e4, rest, turn)`（与 `arm_controller/rest.py` 同公式：`short = rest − display`、`N = round(short/turn)`、残差 ≤ 2°、容差硬界 `tol < turn/2`）→ `apply` 且 `status=fix` 时 `entry.e4_deg = E4 + short` 经 `/set_registry` 写回；`0x0F` 只读写档案，不发运动、不碰 ROM，日志固定 info。ACK `{"kind":"rest", ok, error, status, display, rest, turn, e4, default, turns, residual, short, new_e4}`（`default` 给界面防呆：显示角落在默认位置 ±3° 内不判丢圈）。`tcp_gateway` 单测 40 passed。**坑**：`tmux send-keys` 经 ssh 会丢空格（`source/opt/...`），必须 `-l` + 整串单引号包住、再单独发 `Enter`；`$pid` 是 PowerShell 只读变量，别拿来存远端 pid。实况数字见 `AI间交流/情报/01_当前状态.md` 06:0x 条。

- **2026-11-12 05:2x 网关新增 `0x0E SAFETY_RESET`，整臂锁定可从界面复位（真机验证）**：`frames.py` 加 `FRAME_SAFETY_RESET = 0x0E` 与 `decode_safety_reset`（空载荷→`{"seq":0}`、`0≤seq≤0xFFFFFFFF`）；网关加 `_handle_safety_reset`/`_safety_ack`（ACK `{"kind":"safety", ok, error, seq, msg}`）与 `/safety_reset` 客户端。**命名坑**：controller 用相对名注册、命名空间是 `/`，真实服务是 **`/safety_reset`**；`/arm/safety_reset` 只是 gamepad_node 的客户端名、没有服务器，按它建客户端 `service_is_ready()` 永远 false。单测 32 passed；只重启网关（`ops:gw`）即可，controller/can_bridge 未重启、LOCKED 状态因此保留。

- **8899 `/api/gamepad-ctl` 字段白名单（2026-11-12 19:4x，待办 #27 完成）**：`input_map_sync/server.py` 由「只认 `estop`/`stopDisable` 并覆盖写」改为白名单合并写——bool：`estop`/`stopDisable`/`restGate`，文本：`restConfirm`/`restConfirmBy`/`restGateReason`；`merge_ctl()` 在锁内「读→合并→写前重核 inode+mtime 指纹→原子替换」，统一重 stamp `requestId`/`savedAt`，文件存在但读不出时拒绝覆盖；未知字段与空 patch 回 400 并在日志点名；`stopDisable` 只允许置真（界面写 false 会吞掉同一 0.5 s 巡检窗口里的失能请求）。**这是界面点确认能到达 Jetson 的唯一通道**——旧代码静默丢弃 `restConfirm`，表现为「界面点了确认、屏幕还要求确认、两页面锁定态不同步」。三个状态互不等价：整臂锁定=mode 6（界面 `#lockBanner`）、本地急停=`estop`、掉电确认门=`restGate`。

- **掉电确认门（gamepad_node，2026-11-12 20:3x–21:3x 全部已部署+重启）**：`_rest_gate` 只是本地内存门，ctl 里的 `restGate/restGateReason` 是跨进程真相源；三路确认（Windows 界面 / Jetson 屏幕按钮 / 手柄 Back+Start 2 s）都等价，统一走 ctl 的 `restConfirm`。要点：①**延迟确认**——`_pending_confirm/_pending_ids/_pending_ready_at` + `_poll_pending_confirm(now)`（放在 `_tick` 顶部、手柄探测之前，拔柄也能跑）：确认到达时参与电机（`proto!=V3`）没全在线就只记下，保持门与锁定；等全部在线且 `self.deg` 都有值、再稳定 1 s，才执行一次 `_confirm_rest_gate()`。用户实际流程是「断电 → 点确认 → 上电」，没有这段就会在电机离线时判失败。②启动首读 `_ctl_first_read` 只把 `_last_confirm_id` 对齐到当前值，**不消费旧的 restConfirm**（否则重启会拿过期确认去核对）。③registry 服务未就绪不再直接失败：记 `_pending_registry`，最多重试 5 s。④`_finish_rest_confirm(summary, passed=False)`：只有 `passed` 才发 `rest_ok`，否则 `rest_fail`；**核对通过也不再 `_set_estop(False)`**——关完门 + `/safety_reset` 后整臂仍锁定，要人再点一次解锁（用户要求，防自动放行）。⑤假锁定修复：门开着时故意不施加保持力矩（要人掰臂）；`_on_state` 发现电机上线且 `self.estop and not self._rest_gate` → 补发 stop-hold；门关闭后（含 ctl 被外部关闭）补 `_stop_all()`。⑥ctl 里 `restGate=true` 而内存门为 false → 恢复门，且 `if not self.estop: _set_estop(True, source="确认门恢复（补锁）")`（fail-closed，服务重启不会静默丢门）。⑦外部关门广播 `action=rest_gate_closed`，让浏览器收框。⑧`_apply_next_fix` 修掉 `rc["e4"]` 的 KeyError 假失败（restcheck 只回 status/short/n/residual/new_e4，写前自存 `old_e4` 再回显）。
- **CH340 楔死导致 IMU 双路断流（2026-11-12 实测，恢复手法）**：现象＝`imu_ctl status` 两路 frames 冻结、reconnects 持续增长（每 4 s 一次），`journalctl -u imu-daemon` 报 `打不开 /dev/ttyUSBx：[Errno 5] Input/output error`，daemon 自己恢复不了（它在 18:41 开机后约 34 s 就断了，早于任何代码改动）。恢复：`Jetson_Orin_NX/tools/imu/baseline/ch340_recover.py` 和同目录 `hi12_link.py` 一起放到 `/tmp/claude/`，`cd /tmp/claude; echo 1 | sudo -S python3 ch340_recover.py`（应打印 `1-3.2: reset ok`、`RESULT: OK，可用口 2 个`），再 `echo 1 | sudo -S systemctl restart imu-daemon`（重启约 10 s，期间 Ctrl-C 只杀客户端不影响服务）。验收：`/home/nvidia/ROS2/arm_ws/install/imu_hi12s2/lib/imu_hi12s2/imu_ctl status` 两路 streaming、reconnects=0、frames 持续增长（约 1000/s）。**先判 CH340 再怀疑软件**；反复楔死要查线与供电（已记 01 待办）。
  - **2026-11-14 21:0x 再次复现**（开机约 34 s 后断流）：`imu_ctl status` 两路 frames 冻结在 34347/33737、reconnects 已到 2049 且每 ~4 s +1、idle_s≈3–4；journal 这次刷的是「3.4 s 无新帧：开始自动重连（按 UUID 找回）」+「设备已重连（第 N 次）」，**没有 Errno 5**，所以别拿日志里有没有 I/O error 当判据。直接跑 `~/imu_probe/baseline/ch340_recover.py`（脚本已在该目录，不必再拷）：打印 `1-3.2: reset ok`、`RESULT: OK，可用口 2 个 ['/dev/ttyUSB2','/dev/ttyUSB3']`；重启 imu-daemon 后两路 →1000.0 fps、reconnects=0、crc=0，界面随即恢复。**service active ≠ 有数，判死活只看 frames 是否在涨**（`imu_ctl status`）。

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
- **CAN 驱动专项（2026-11-10，已定论）**：背景＝netdev pcan 在高流量下两次 `pcan_netdev_rx` Oops 重启（3000 帧/s 与 746 帧/s 都触发）。①已把 chardev 模块装为默认（`/lib/modules/5.15.185-tegra/misc/pcan.ko`，md5 `7d104db3a3da2d219d9a65f44bd61e60`；netdev 备份 `~/backups/2026-11-10/pcan.ko.netdev.before-chardev`），实测 `backend:=chardev poll_ms=20 gap_ms=1.5` 约 45.5 样本/s/台、零 Oops。②**换驱动模式不要热切换**：实测 chardev 卸载过程中 PCAN USB 掉线（`device descriptor read/64, error -110/-71`）、`pcan` 卡在 Unloading，只能重启；一律「改默认模块再重启」。③同台命令间隔实测（`tools/motor_gap_probe.py`）：0/0.2 ms 丢 66.7%、0.5 ms 丢 46~47%、0.75 ms 丢 33.3%、1.0 ms 起基本为 0%、**1.5 ms 是双台全零丢的保守下限**（2 ms 留余量）。④**探针假象教训（2026-11-10 23:2x 定案）**：`motor_interleave_probe2.py` 的 `spin_until()` 用纯 Python 忙等一直持 GIL、饿死接收线程 → PCAN 缓冲溢出，表现为 70~99% 随机丢包；改成分段 `time.sleep()` 加最后 200 µs 自旋、并设 `sys.setswitchinterval(0.0005)` 后结果可重复。**因此 23:0x 那几轮换 CAN 线、换分电板、换端子的实验里 70~99% 的丢包全是探针假象，硬件既没有恢复可重复性，也不能据此判 #3 或线材——不要再按那些数据换硬件。** ⑤修好探针后的定论：50 Hz 四台把 #3 排最前（ids 3,1,2,4）跑 30 s 零丢；100 Hz 四台仍有 #3 并发丢包（#3 单台 191 Hz 为 0%，#1/#2/#4 可到约 200 Hz）→ **瓶颈是 #3 的并发/相位，不是带宽也不是电机**。⑥速率扫描（#3 优先）：70 Hz id3 0.65%、80 Hz 2.58%、90 Hz 5.62%、100 Hz 4.96~41.8%（随相位剧烈变化）、120 Hz 38%、150 Hz 60%；**100 Hz 四台统一不可部署**，通信优化已暂停，回 demo 实装。⑦自动搜索框架 `tools/motor_schedule_auto.py`（首版，按「最大丢包 加 0.25×平均丢包」评分，不特判任何 ID）：50 Hz 加每台 1 个控制占位帧、best=[3,2,1,4] 四台全 0%；100 Hz 加控制帧仍不行。恢复优化时先做到「每候选 5~10 s、重复 3 次取中位数」并接真实控制槽位，不再用哑帧结论定案。⑧`schedule=interleaved` 已实现（`same_motor_gap_ms` 默认 2.0）但当前不部署：瓶颈是每帧 ROS/Python 约 2 ms，不是帧间等待。**主线不变**：论文第 2 章模态/IMU 数据链与机械臂反馈-算法-遥控三通道仍是优先级，本专项只是支撑。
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

- 当前生产：**chardev + serial + poll_ms=20 + gap_ms=1.5，poll_order 不写死（默认档案顺序）**；/arm/status 实测 553 帧/s ≈ **45.5 样本/s/台**，按“50Hz 档”使用，不追精确 50（该值是空载口径；2026-11-14 复测界面在线 + IMU 双路 1 kHz 时为 465–471 帧/s ≈ 39 Hz，见本节省略号后两条——**速率随整机负载浮动，报数必须带负载条件**）。
- `arm_controller` 有参数 **poll_order**（逗号分隔电机 ID，空=档案顺序；未列出的 ID 自动追加，不丢电机），`arm_bringup.launch.py` 透传；**当前部署不传该参数**。历史 `poll_order:=3,2,1,4` 是把 #3 提到最前、用轮询顺序掩盖 #3 并发丢包的样机特例，用户 2026-11-11 明确指为地雷，已从 service/文档撤下。以后若做顺序优化，必须由通用自动搜索生成并只作实验参数，不得按电机 ID 把特例写进部署。
- **100Hz + 每台 1 控制帧未通过**（最差单台约 31.6% 丢包）；暂停通信优化，回 demo 实装。恢复时先做“每候选 5~10s、重复 3 次取中位数”，并接真实控制槽位，不再用哑帧结论定案。
- 50Hz + 哑控制帧 30s 实测：四台 1467 轮，单台最差 4399/4401（0.05%），可作当前保底。
- **2026-11-14 21:1x 逐台实测（工具 `tools/diag/motor_rate_probe.py`，只读旁听 /arm/can/tx 与 /arm/can/rx；界面在线、IMU 双路 1 kHz 同时跑；120 s×2 轮）**：总线 tx≈465–471 帧/s、rx≈433 帧/s（每轮 12 帧 ÷ 25.5 ms）；**每台完整采样周期 = 25.5 ms → 39.1–39.2 Hz，不是 50 Hz 档**；#3 周期 27.3 ms → 36.7–38.0 Hz。逐命令（9A=电压/温度/错误字、9C=电流/速度、92=多圈角）：#1/#4 三项均 39.2 Hz、丢 0%；#2 9A 37.2（丢 3.9%）、9C 36.4（丢 6.0%）、92 39.1（丢 0%）；**#3 9A 仅 14.1–14.8 Hz（丢 62–64%）、9C 31.5–33.9 Hz（丢 13–20%）、92 36.7–38.0 Hz（丢 3–5%）**；#3 帧间 dt 均 27.25 ms、σ 6.91、p95 48.8、**max 99 ms**（其余三台 σ 1.3–1.6、max 34–55 ms）。交叉校验：控制器 /arm/status rx_frames 与旁听计数一致（差 2.6% 由 1 Hz 状态快照窗口造成，旁听没有漏收）；/arm/motor_states 全程 online=True、angle_src=1、error 无；/proc/pcan errors=0x76e(1902) 在 45 s 内不变（历史累计，无新增）；原始帧直方图（10 s）复核 #3 9A 仅 103 帧/10.3 Hz，不是统计假象。**IMU 停摆时同一配置曾测到 41.7 Hz（23.97 ms/轮）→ 该速率随整机负载浮动（IMU 1 kHz + 界面在线约 −6%）。结论：现行「50 Hz 档」实际 ~39 Hz；需要 #3 的电压/温度/电流时不能按 39 Hz 可信计。**
- IMU 同窗口实测（2026-11-14 21:12–21:15，工具 `tools/diag/imu_rate_trace.py`）：base/muzzle 各 **1000.0 fps**（900 s 稳定窗口 992.0/1000.0/1008.9，重连 0、crc 0），ROS 侧 /imu/*/data_raw 1006.5 / 1000.7 Hz、status 4.99 Hz。
- **2026-11-14 21:3x 单台上限实测（工具 `tools/diag/motor_single_probe.py`，chardev 单主只读）**：三命令一轮时 **#1 216.6 Hz、#2 162.9、#3 162.4、#4 216.6 Hz 全零丢**（单命令 0x92 四台均可到 488 次/s 零丢，往返 ≈1.3 ms）；自身帧间隔压到 1.5 ms 时 **#2/#3 立刻 50% 丢包、#1/#4 仍 0%** → X6-40 需要 ≥2 ms 自身帧间隔。**结论：现行 39 Hz 是程序选的（12 帧 ×（1.5 ms 刻意间隔 + ~0.62 ms ROS/Python 开销）= 25.5 ms），不是硬件上限；serial 调度按台成组、同台三帧只隔 1.5 ms，正好踩在 X6-40 的 2 ms 门槛下，这是 #3 的 9A 丢 62% 的直接解释。** 明细与复现命令见 `tools/diag/README.md` §采样频率测量；`schedule:=interleaved`（`controller_node.py:247-264`，同台间隔≈全局×电机数）尚未真机验证。
- **2026-11-14 23:1x–23:3x 并发下 #3 的应答窗口实测（`arm_communication` 只读内核 + 背景负载扫描）**：四台同跑、交错调度、执行侧硬兜底间隔后，**#1/#2/#4 每命令 148.3 Hz 零丢，#3 仍丢 70–99%**；**#3 单台用同一内核 338 帧/s 零丢**；#3 与任意一台同跑即丢 50–75%（把它降到 68 帧/s 也一样）。隔离实验（背景帧全发给 #1，只探测 #2/#3 的 0x92）：背景 **0/100/300 帧/s → 两台都 119/119；600 → #3 65/119；1000 → #3 3/119、#2 仍 119/119**；反向顺序（先问 #3 再问 #2，1000 帧/s 背景）→ **#3 0/99、#2 99/99**；**全程 `/proc/pcan` 错误帧 +0**。→ ①#3 的应答丢失随「它收到的总线流量」上升，同型号 #2 不受影响，且无物理层误码 → **更像 #3 驱动器在接收负载高时处理不过来（固件/硬件版本差异），不是线材误码**；②发完查询后保持总线静默的实测：**等 2 ms → 0%、4 ms → 95.4%、6 ms → 100%**，应答往返中位 **3.27 ms** → 这类台需要「保留回复槽」，不是简单加大帧间隔。待办：换线对调（#2↔#3，断电）是唯一能一锤定音区分「驱动器 vs 线材」的物理实验；若确认驱动器，软件侧用每台 `reply_timeout_ms` 保留槽兜住（速率约 40–60 Hz/命令）。
- **2026-11-14 23:47–23:54 晃动/虚焊排查（`/tmp/claude/wiggle_monitor.py`，chardev 只读，不随仓库）**：两档。①背景 600 帧/s + 50 Hz 询 #3，153 s：未触碰段与「逐个晃动焊点/线段」段统计无差异（11.4 / 11.8 / 10.5%，中位均 8%，范围 0–52%）；并发现应答率有约 14 s 周期的峰（第 33/47/61/75/89/103/117/131/147 秒），与触碰无关，是驱动器自身节拍。②干净基线（无背景、20 Hz 单询 #3）114 s：**113 秒 100%，唯一丢的一帧在 t=1 启动瞬间**（累计 2260/2261）。→ 3 号那处焊点与线段在「静态 + 轻扰动」下没有接触敏感迹象；**但轻扰动不等于冲击/振动**，靶场前仍建议补焊 + 应力释放。电源线压降（空载 vs 1000 帧/s 背景）尚未测量，若该焊点含供电线需补测。

- **2026-11-15 15:1x 驱动 dwTime 与 CLOCK_MONOTONIC 标定（`tools/diag/dwtime_probe.py`，只读，停旧栈跑 60 s + 30 s）**：逐台发 0x92、只认对应回复（9,691/9,692 帧匹配）。结论：①驱动时间戳**确实是 µs 分辨率**（`wUsec` 在 0–999 有 1000 个取值，不是恒 0）；②用户态拿到帧的时刻相对驱动打戳时刻的滞后几乎恒定，**抖动 σ = 65–108 µs、p05–p95 ≈ 0.33 ms**（两次运行），即用 `time.monotonic_ns()` 记的电机帧时间戳误差约 ±0.1–0.2 ms；③两套时基相对漂移在 30–60 s 窗口内为 −1.0…+1.7 ppm，落在噪声内（该窗口噪声约 ±2–7 ppm），**没有可分辨漂移**；④常数偏置约 −3.721×10¹⁵ ns（驱动时间基比 monotonic 大约 43 天，来源是驱动/设备内部计数基，**每次驱动加载或重插都会变**）。已落盘 `~/ROS2/arm_ws/config/dwtime.json`（offset/jitter/drift/uptime），换机或重启驱动后用 `--write-config` 重测，**不要跨开机沿用**。含义：现有记录的时间戳精度够后坐分析用（10 ms 采样周期下约 1–2% 周期），电机帧与 IMU 直接共用 `monotonic_ns()` 即可，不必再引入驱动时钟。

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
| 并进电机 session（2026-11-15） | `imu_ctl record start --tag imu --parent ~/arm_sessions/<会话目录>` → 写 `<parent>/imu/<UTC时间戳>_imu/`，与电机原始帧同目录、同 CLOCK_MONOTONIC；不传 `--parent` 仍是旧的 `~/imu_data` |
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
