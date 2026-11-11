# AGENTS.md — 机械臂操作交互界面 DEMO（AI 接手文档）

> 最后更新：2026-11-12
> 本文件只管 `机械臂操作交互界面\当前版本_新版界面\demo\`。旧正式界面的文档已移至 `机械臂操作交互界面\历史版本_旧正式界面\AGENTS_旧界面.md`；不要按旧文档操作本 demo。
> 人类向说明见同目录 `README.md`（已同步：电机与 IMU 接真机；桌面启动器与 exe 打包完成；真机 IMU 录制已短录验证，会话可下载到本机/主动删除）；完成度以本文件 §4 为准。

## 1. 当前状态（2026-11-11）

- **2026-11-12 06:0x 上电参考位核对/显示校正（待办 #25 代码完成）**：桥 POST /rest/fix → 网关 0x0F（读 /get_registry、用控制器算好的显示角判定、只写 e4_deg），判定在 tcp_gateway/restcheck.py，与 arm_controller/rest.py 同公式（short = rest − display、N = round(short/turn)、残差 ≤ 2°），**不需要 raw**；界面安全页「核对上电位置」真机逐台用控制器档案，status=fix 才出「修正本台」，只改显示偏移、不动限位、不写电机、不发运动；顶栏「记录上电位置」现在把 restDeg/turnDeg 同步到控制器档案。防呆：显示角落在默认位置 ±3° 内不判丢圈、不给按钮。 **真机写入（06:1x，用户故意断电摆回参考位）**：#2 判整圈丢 1 圈，E4 170.01→179.99（显示 83.78→93.76）；#3 补档案 restDeg −170.6 / turnDeg 10.0；#4 残差 0.56° 判 ok；复检三台全 ok；整臂当时 mode=6，写完后经界面复位回 MANUAL。实况与数字见 AI间交流/情报/01_当前状态.md 06:0x 条。
- **2026-11-12 05:2x 整臂锁定接进界面（真机端到端验证通过，待办 #23 完成）**：换电池后整臂掉进 controller 的 `mode=6 LOCKED`，界面完全看不出来（bridge 没有状态接口；顶栏「锁定/解除锁定」只是浏览器本地急停锁存），用户看到的现象是「某台电机不动」。三段补齐：①网关 `0x0E SAFETY_RESET` → controller `/safety_reset`（只清软件锁，不发运动、不让电机上力；**服务名是 `/safety_reset`，不是 `/arm/safety_reset`**——controller 用相对名注册、命名空间是 `/`，后者只是 gamepad_node 的客户端名，`service_is_ready()` 永远 false，第一版就踩在这里）；②bridge 新增 `GET /state`（link/status/motors 快照）与 `POST /reset`（同步等 ACK，20 s）；③界面 `#lockBanner` 常驻红色横幅（`mode=6` 才显示、不可关闭，mode 回 1 自动消失）+「复位整臂锁定」按钮（先 `UI.confirm`）。**两条「锁定」不是一回事**：顶栏那个是浏览器本地锁存（`mock.estop`，只拦界面自己的发送），`#lockBanner` 是 controller 档位 6（曾在线电机全部掉线 ≥2 s 触发、锁中不自动恢复），后者期间任何来源的运动指令都会被拒。**验证**（无头 Edge 连真桥）：锁定态文案与在线列表正确 → 点复位 → 确认 → `POST /reset` → 网关日志 `整臂复位: 已复位回 MANUAL` → `/state` 由 `mode=6 lock_reason=1` 变 `mode=1 lock_reason=0`，四台 0.345 / 93.47 / -169.93 / -5.69° **不变**（没动、没上力），横幅自动消失，无 console/page 错误。本次只换网关进程（`ops:gw`），controller/can_bridge 未重启，LOCKED 状态因此保留下来用于测试。

- **2026-11-12 04:0x–04:1x 回默认偶发失效真因（速度反馈报警线贴上限）+ 默认姿态下发 + 确认框排版（真机验证，controller 已重建并重启，04:11:24 起）**：用户报「回默认位置依旧偶发失效，#2/#3 有、#1 也出现了、#4 从未」，同时要求「确认框排版参照旧版、对 N 台通用」「手柄插在 Jetson 上必须能脱离界面运行」。①根因：03:1x 为让界面 50°/s 生效，用 `POST /limits` 给四台写了 `limMaxSpd=50`，而这个值同时是**命令速度上限**与**反馈速度报警线**，`arm_controller/limit.py` 的 `monitor_limit` 直接 `abs(spd) > lim_spd` 一比就触发，controller 随即 `_send_stop_and_repeat`（`反馈速度越限, 已发 0x81 停止保持并重发`），本次运动被中止；回默认/定位都按 50°/s 走，采样噪声与加减速超调必然偶尔越线，#4 手腕行程小几乎到不了 50，所以「从未失效」。界面 `core.js` 的 `APP.limit.monitor` 同样是比较 limSpd，也会误停。②实测数据（新 controller，`/arm/motor_states` 30 Hz 采样）：命令 50°/s 时 #1 基座反馈峰值 **62.2–65.8°/s**，#2 大臂 5° 短行程峰值 **42°/s**；旧报警线 60 因此必然误触发（04:09 的 5 轮测试里 3 次被 0x81 打断）。③修法：`limit.py` 新增 `speed_trip_level(lim) = lim + max(10.0, 0.6·lim)`（50 → 报警线 80），`monitor_limit` 用它，命令侧 `limit_block` 仍严格按 50 拦截；界面 `core.js` 新增 `LIMIT.spdTrip(lim)` 同余量。单测 `test_limit.py` 新增 `test_speed_margin_does_not_trip_at_command_cap` 并同步旧速度用例（95 才算越限），22 passed。④第二条缺陷：**手柄脱离界面时用控制器档案 `defaultPosDeg`（kind=5），界面用本地快照（kind=1）**，而界面从不把默认姿态下发，所以 04:01 用户记录的 0.29 / 83.01 / -166.00 / 0.00 与档案里的 0.0 / 83.0 / -164.72 / -6.99 不一致。现在 `core.js` 新增 `pushDefaultPose()`，`setDefaultAll()` 末尾逐台 `pushRegistry(registryEntry(m, true) + default_pos_deg)`（metaOnly 让 E4/限位发空值，控制器按空值保留），日志「默认位置已同步到控制器：N 台」；本轮已把四台档案默认位置写为 0.29 / 83.01 / -166.00 / 0.00，E4 与限位未动。⑤确认框：`.dlgtext` 加 `white-space:pre-line`（旧界面 `.modal .msg` 同款），文案改成「N 台 + 每台一行 `#id 名称：x.xx°` + 提示两行」，N 与列表都由 `mock.motors` 生成。⑥验证：controller 重建后按原参数在 tmux `ops:motion` 重启（04:11:24），重启后 **0 次**速度报警；5 轮 6°↔0.29°、3 轮 83.01°↔88° 全部到位（#1 末值 0.29、#2 83.02）；无头 Edge 走真桥点顶栏「回默认位置」→ 四台到位 0.29 / 83.03 / -166.01 / -0.01，日志含「默认位置已同步到控制器：4 台」，无 console/page 错误；直发 `/arm/remote_cmd` 的 kind=5 也被接受并回 0.29°（手柄离线路径）。
- **2026-11-12 02:2x–02:4x 接口换新 + 运行栈重启（真机端到端验证，未发运动命令）**： Windows 桥原为 01:09 旧进程（没有 `/registry`、`/scan`，实测 `/scan` 返回 404），已按最新源码重启（02:31），`/scan` 现在能应答。Jetson 侧停掉旧 launch（01:17 起）与独立网关（01:57 起），按原参数在 tmux `ops:motion` 重启 `arm_bringup`（`telemetry:=true read_only:=false allow_joint_cmd:=true backend:=chardev schedule:=serial poll_ms:=20 gap_ms:=1.5`），新进程（02:39 起）自带 can_bridge / controller / gateway。控制器服务已含 `/set_registry`、`/remove_registry_entry`、`/scan`、`/set_calib`、`/set_limits`。 **端到端验证**：`POST /scan {1..8}` 返回 #1–#4 在线、#5–#8 无应答；`POST /registry`（`op=set` #1，只带名称/协议/减速比/方向）返回 ok，且 registry.json 与备份逐字节一致（空值字段保留逻辑生效）；`POST /limits`（#1 原值 -91/91/null/null）返回 ok、registry 未变；`/arm/status` mode=1、lock_reason=0、online=[1,2,3,4]、tx_frames=0。备份 `~/backups/2026-11-12/registry.json.before-registry-api-20261112-023739`，md5 `cb4f8000fcdf0cbbb5de5248b8a5cbde`。 **重启后现象**：#3 显示 **-170.52°**（角度来源 0x92 绝对多圈值），与 02:0x 界面标定后的 0.0° 不符，判为多圈计数变化、不是物理位移；#1 0.655°、#2 93.83°、#4 -1.50°，电流 -0.25 / -0.69 / -0.30 / 0 A（仍保持）。此现象待界面侧确认后再处理；本轮未发任何运动、停止、失能、标定命令。 
- **2026-11-12 03:5x 回默认位置真机跑通 + 首次运动不再被拒（界面 + 手柄节点均已改，手柄服务 03:49 重启）**：用户验收 03:3x 的修法时仍报「#2/#3 回默认没反应、第一次推杆仍有拒绝日志、点了失能弹红横幅（#3 失能没有成功：被新的失能命令取代）、设为默认位置没有确认」。本轮定位与结论：①**定位/回默认动作真的没执行**——同一条 kind=1 目标 83.01°，03:39 时 controller 已接受并打出「V4 绝对定位」，但电机纹丝不动；03:5x 在它前面补一帧 kind=3（停止保持）后，同一目标把 #2 从 93.83° 送到 **83.01°**、#3 从 -169.99° 到 **-166.00°**、#1 到 0.0°、#4 到 -6.98°（快照目标），说明**电机只有在「已上力」状态下才执行位置帧**，controller 的 `_armed` 闩锁为 true 不等于电机真的带力。②根因收敛为同一件事：界面/手柄在发运动帧前没有可靠地把电机恢复到上力。③三步修法：**每条运动帧前先发一帧 kind=3**（`core.js` 新增 `preArm(m)`，`moveTo` 与 `jogStart` 都调；手柄节点 `_jog` 开始点动前、`home_queue` 每台回默认前各补一帧 kind=3）；**失能「被新的失能命令取代」降级为普通提示**（这是界面逐台失能 + 手柄节点整组失能的重复下发，旧命令被新命令取代，电机确实已失能，不再是红横幅；只有真的没回显才报「失能没有成功」）；**「设为默认位置」恢复旧界面的确认框**（列出四台当前角，确认后才写快照）。
- **2026-11-12 03:0x 点动速度模型与「加速反了」 + 「第一次点动/回默认被拒」自动救回（界面已改，手柄节点已部署重启）**：用户报①回默认间隔改 1 s；②#2/#3 回默认极大概率无响应；③切换电机后第一次推摇杆必被拒（界面日志「已失能：需先停止保持或使能」），第二次才正常，所有电机都有。根因是同一个：**controller 侧这两台 `_armed=false`（已失能），而界面本地 `disabled` 归零**（F5 刷新后状态丢失，或失能是在别处发的），`moveTo`/`jogStart` 只在本地 `m.disabled` 为真时才补 kind=3，所以第一次必被拒；被拒后松手时补发的 kind=3 反而恢复上力，于是第二次才动。改法：`core.js` 的 `sendRealCmd` 记录每台最近一条运动类指令（kind 1/2/5/6 → `REAL.lastMotion[id]`，注意不能叫 `lastCmd`——那是已存在的「最近一条 cmd_result」字段，撞名会让救回永远拿不到目标）；`cmd_result` 拒绝且原因含「失能」时调 `autoRearm(id)`：置 `m.disabled=true` → `rearmStopHold`（发 kind=3）→ 重发记录的指令（点动立即补一帧 kind=6，定位/回默认 60 ms 后重发）；每台 1.5 s 防抖（`REAL.rearmAt`）；`stop()`/`disable()`/`jogStop()` 都清掉 `lastMotion`，避免用户已叫停后又被自动重发。回默认间隔 0.5→1 s：`ui.js:2074`、`core.js:1815`（限幅恢复）、`input.js:527` 全部改 `goDefaultAllSeq(1000)`，确认框文案改「间隔 1 秒」。无头 Edge（fetch 桩 + `?real=1`）实测：定位被拒后队列发出 `kind=3 → kind=1(83°)`；点动被拒后立即 `kind=3 → kind=6(10°/s)`；1.5 s 内第二次拒绝不再重复补发；无 console/page 错误。
- **2026-11-12 03:0x 点动速度模型与「加速反了」（界面已改，运行栈未重启）**：用户报「正常操作是加速的速度，按住加速键反而是正常速度」，根因是 Jetson `~/.config/armgo2/input-map.json` 的 `fast` 仍绑在扳机且 `dir=-1`（扳机静止 -1、按下 +1，于是静止就被判成「按住」）。界面改成基础 10°/s、倍率 1–5 倍（`cfg.inputs.jog` 新增 `baseDps=10`、`maxDps=50`，`fastMul` 默认 1），`applyJog` 用 `speedDps=min(maxDps, fast?base*fMul:base)` 下发；`ensureMap()` 把任何 `axis` 且 index 4/5 且 `dir!==1` 的绑定强制改 1 并 `schedulePush()` 推回板上；面板把「加速倍率」「摇杆死区」统一成滑动条 + 可编辑数字框。**上限 50 需要 controller 放行**：四台已用 `POST /limits` 写入 `limMaxSpd=50`（角度限位原值不变、`limMaxIq` 仍空），运行时立即生效；`controller_node.py` 未设限速时的默认上限也已由 30 改 50，但当前运行栈未重启，要下次起栈才生效（详见 `Jetson_Orin_NX/AGENTS.md`）。**注意**：界面安全页若本地 `limMaxSpd` 为空并点「保存限位」，会把 50 覆盖回空。本轮未发运动命令。

- **主线**：IMU 真数据已接进 demo；速率栏已按真机/虚拟拆开；键鼠点动链路已修到实测通过（#4 与 #1/#2/#3 小点动）；Jetson 手柄已实测（切换、界面日志、#4 点动）；旧界面的限位/报警停止安全链与弹窗已移植进 demo；急停/失能在界面与 Jetson 手柄本地状态之间双向联动。2026-11-11 19:25 起为恢复真实遥测，`arm-telemetry.service` 以只读模式重新启动（controller read_only=true、gateway allow_joint_cmd=false/allow_can_send=false）；未发运动命令，#3 当前保持使能见下。电机当天一直上电。
- **机械臂（2026-11-11 23:5x 只读遥测，用户断电重启后）**：四台在线；真实角度约 #1 **0.275°**、#2 **93.72°**、#3 **-171.29°**（显示已修正；上电位置档案 -171.46°）、#4 **-3.26°**；速度/电流 0、error 0。用户已断电重启并把 #3 放回上电位置；**#3 当前是否可失能/掉力必须现场确认，不能仅凭角度判断**；#4 在低处。23:4x 已用键盘与 Jetson 手柄验证首次运动自动恢复上力，均正常。`gamepad.service` **active**。**任何运动前先由用户现场确认、再切 motion 栈；界面已无「使能」按钮，首次运动自动发停止保持恢复上力。**#1 实际姿态仍需现场核实/重标。
- **Jetson 当前栈（2026-11-11 19:25 起）**：`arm-telemetry.service` **active**（只读遥测：can_bridge + controller read_only=true + gateway allow_joint_cmd=false/allow_can_send=false）；tmux `ops:motion` 手动栈**已停**，无运动栈。`imu-daemon.service`（两路 1000 Hz 采集）、`imu-ros.service`（`/imu/<role>/data_raw` **1000 Hz** + status 5 Hz）常驻；`input-map-sync.service`（8899）常驻；`gamepad.service` **active**（23:12:34 恢复，`/dev/input/js0` 已打开）。`can0` 不存在；旧 `arm-stack.service` 已 disable。恢复运动前先停只读 `arm-telemetry`、确认 8888/pcan 无旧进程，再按 §6 起手动 motion 栈。
- **Windows 桥**：`real_bridge.py` 当前以 `--allow-commands` 运行，127.0.0.1:8899；`/health` link_up=true、4 电机。但 Jetson 侧 gateway `allow_joint_cmd=false`，最终闸门仍禁发；不要只看 bridge 的 `allow_commands=true` 就认为可以运动。
- **四台电机**：1 基座云台Yaw（约 0.355°）、2 大臂Pitch（约 93.82°；界面限位 95°，静态姿态不再自动 0x81）、3 小臂Pitch（约 -171.29°；该轴上电位置本来就贴近下限，软下限不作为异常判据）、4 手腕Pitch（约 -4.72°）。部分「无响应」还要看方向；#2 上限 95°。
- **IMU**：base=24B4EB573C480701、muzzle=243173AE3CCD8701；`jetson-performance.service` 在 `nvpmodel` 之后把 governor 切 performance（否则会被拉回 schedutil）；daemon 干净窗口约 1002 fps；`~/imu_data` 用量约 1.04 GB / 2 GB，`quota_removed=0`（会话减少是用户自己删测试）。
- **2026-11-12 01:1x 控制/急停/界面标定实装（未真机运动）**：界面标定改为「只写控制器档案」：新增 controller `/set_calib`（`arm_controller/calib.py`，只改 E0/E4 并把限位/restDeg/defaultPosDeg 同步平移，不重写电机内部零位、不发 0x64/0x76）；bridge 新增 `POST /calib`，网关新增 0x0B → `/set_calib`。标定按钮先弹确认框，真机等控制器返回后才落本地；失败不写本地。输入设备 enabled 开关当时实装（2026-11-12 02:5x 已按用户要求整体去掉，见 §7）；点动速度上限 20→30°/s、rateHz 从输入映射读取。急停锁存、失能逐台确认、回默认逐台逻辑未改。
- **2026-11-12 02:0x 按钮文案**：顶栏「紧急停止（保持）/解除急停」改为「锁定/解除锁定」，输入映射动作名同步为「锁定/解除锁定」；语义不变（锁存、停止保持，不失能）。
- **验证**：`node --check` core/ui/input 通过；arm_controller pytest 113 passed（标定 4 项单跑通过）；无头 Edge 虚拟模式验证键盘点动、急停锁存/解除、标定确认框、真机分支用桩 `setCalib` 调通、无 console/page 错误。Jetson 已 colcon build（arm_interfaces/arm_controller/tcp_gateway），Windows bridge 已重启；**2026-11-12 01:2x 已停 `arm-telemetry` 并起手动运动栈（`read_only:=false`、`allow_joint_cmd:=true`）；新 controller/gateway 已加载，`/set_calib` 已在服务列表，bridge link_up=true；未发运动/设零/标定命令，四台保持原位，#3 约 -171.29°，不得失能**。现场四台约 #1 0.27°、#2 93.71°、#3 -171.29°、#4 -4.74°，电流 0；#3 内部零位仍是上一轮误设后的状态，不得再用设零去修。
> **2026-11-12 02:1x 界面↔底层接口框架补齐（代码/构建完成，当前运行栈未重启）**：新增网关 `0x0C SET_REGISTRY`（`op=set/remove` → controller `/set_registry` 或 `/remove_registry_entry`）和 `0x0D SCAN`（→ `/scan`，只发 `0x9A` 只读探测）。`RegistryEntry` 增补 `note/rest_deg/rest_deg_date/turn_deg`，controller 的 `set_registry` 对空值字段保留旧值（E0/E4/限位/默认位置/参考位等），避免整表 upsert 清空标定；设置页只同步名称/协议/减速比/方向，不覆盖已标定字段。bridge 新增 `POST /registry` 与 `POST /scan`；界面「设置→应用设置」「＋电机/删除选中」「扫描」在真机在线时调用对应接口，失败会在日志显示“控制器档案同步失败”，不再只改本机。上电位置/默认位置仍只作界面本地记录；限位走安全页「保存限位」，坐标走标定页，设置页「应用设置」只同步名称/协议/减速比/方向，不覆盖已标定字段。**当前运行中的 controller/gateway 仍是旧进程；已 scp + `colcon build` 成功，新接口要下次起 motion 栈/重启网关后生效。本轮未发运动命令。** 底层无接口、仍属界面本地的部分：3D/场景树、STL 导入、曲线、日志、配置导入导出、布局；IMU 的增删/型号/端口/波特率/坐标系也只在本机配置，不改 Jetson 侧的 daemon 设备清单。

- **2026-11-12 02:0x 三号界面标定首次写入**：用户选三号、设 0，控制器档案 E4 -171.21→-169.93、限位 -170.22~78.28、默认位置 -164.72；按档案回算标定前读回三号 -1.28°，所以限位只平移 1.28°。只读回读三号 0.0°、cur≈0.56、error 0；四台 #1 0.425°、#2 **-6.29°**、#3 0.0°、#4 0.98°。**#2 异常变化需用户确认是否手动动过。** 标定后 `tcp_gateway` 因日志级别切换崩溃，界面显示“未连接”；已修复并手动重启在 `ops:gw`，bridge 恢复 link_up。`applyCalibResult` 已按两位小数取整；界面限位/默认位置/标定结果统一显示并默认保存两位小数，已有本地长小数在显示时格式化、点保存后按两位写回。
- **最近提交**：`eb5f8c9`（修正 #2 5/2 测试残留记录）、`68920c3`（真机无遥测时角度显示“—”）、`af0c299`（界面通用文案去协议码/型号）、`b6d2a1d`（0x0A 限幅同步）、`6d298af`/`70b3885`（IMU 1000 Hz/30 min 验收）。

## 2. 文件地图

> 2026-11-11 目录已按版本重组：本 demo 现在位于 `当前版本_新版界面\demo\`；下面的根目录树仅示意 demo 内部结构，`index.html`/`main.py` 已移至 `历史版本_旧正式界面\`。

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
├── demo_launcher.py        桌面启动器（支持 frozen/--bridge）
├── demo_app.spec           PyInstaller onedir 打包描述
├── 启动Demo.bat            双击入口
├── index.html              旧正式界面（不要改）
├── main.py                 旧 pywebview 宿主（不要改）
└── AGENTS.md               旧正式界面的 AI 文档（§1–10 已过时）
```

## 3. 真实数据链路

```text
电机：四台电机 —CAN—> Jetson arm_controller —0x06 motor—> tcp_gateway :8888
      —TCP—> Windows real_bridge.py :8899 —SSE—> demo（电机状态/曲线）
IMU： imu_daemon（Jetson，独占串口，1 kHz）
      —socket—> imu_ros_node —1000 Hz /imu/<role>/data_raw—> tcp_gateway
      —50 Hz type="imu"—> real_bridge —SSE—> demo（默认 20 Hz 入图）
状态：imu_ros_node —5 Hz /imu/<role>/status JSON—> tcp_gateway 合并进同一条 imu 事件
```

- 真机遥测 `type`：`motor`、`cmd_result`、`gamepad`、`gamepad_raw`、`status`、`link`、`hello`、`imu`。
- **整臂状态与锁定复位（2026-11-12 05:2x 新增）**：`status` 每秒一条，带 `mode`（0=断开 1=手动 6=LOCKED）、`lock_reason`、`online_ids`、`tx/rx`、`alarm`；界面据此常驻显示 `#lockBanner`（`mode=6` 才出现、不可关闭）。复位链路 `界面「复位整臂锁定」→ POST /reset → bridge 发 0x0E → 网关 `_handle_safety_reset` → controller `/safety_reset`（相对名，注意不是 `/arm/safety_reset`）→ supervisor.reset()`；只清软件锁，不发运动、不让电机上力。调试可直接看 `GET /state`（link_up / allow_commands / status / motors）与 `GET /health`。
- `imu` 字段：`role`、`t`、`quat`、`gyro`（deg/s）、`acc`（g）、`euler`（deg）、`temp`、`status`、`acc_sat`、`gyr_sat`、`static`、`uuid`、`rate_hz`、`t_rx_ns`。
- 指令下行：`core.js sendCommand（串行队列）→ real_bridge /cmd（常驻命令连接，写完即返回）→ tcp_gateway 0x07（整帧发送锁）→ /arm/joint_cmd（controller 回调组串行）→ arm_controller`；
- 当前是只读遥测：bridge 进程虽带 `--allow-commands`，但网关 `allow_joint_cmd=false`、controller `read_only=true`；三层缺一层都不会动。需要运动时先停 `arm-telemetry`，再按 §1/§6 起 motion 栈。

## 4. 模块完成度

| 模块 | 状态 |
|---|---|
| 布局、面板折叠/拖拽、配置保存/导入导出、日志 | 完成 |
| 电机列表、状态、设置、安全限位、标定、原始页 | 界面完成；真机已过 stop/失能/#4 小运动，#1/#2/#3 各 1° 小点动也通过；2026-11-12 02:1x 起「设置/＋电机/删除/扫描」有 controller registry 接口（新进程生效，见上条） |
| 连接、电机遥测 | 完成：0x06→SSE→界面 |
| 速率与预算 | 完成：真机/虚拟分组，显示与界面间隔用 ms（最少 50），数据年龄；真机顶栏不再显示 24 帧/秒 |
| 曲线 | 电机位置/速度/电流真机，电机状态回传 30 Hz（`STATE_HZ=30`）；IMU 姿态/角速度真机（20 Hz 显示，设备仍 1000 Hz）；每个图表一条时间戳 `item.t`，所有已选通道按下标对齐；中途勾选的通道用 NaN 补齐左侧，只在右端开始、随时间左移 |
| 三维、场景树、关节/连杆/传感器编辑器 | 完成代理几何与 FK；SLDPRT 未导入，STL 只在内存 |
| 输入映射 | 界面完成，键鼠可用；输入映射同步服务已常驻；Jetson 手柄已实测（切换/日志/#4 点动），接收器插 Jetson 时界面也能改键（2026-11-12），Windows 手柄待测；已去掉「键鼠/手柄」启用勾选 |
| IMU 面板 | 完成：真机姿态/角速度/加计/温度/质量位/UUID；掉线或 >2 s 无新样本显示「—」 |
| 真机无遥测显示 | 完成（2026-11-11）：真机模式超过 2 s 无新电机帧时，角度/原始值/电流/温度/告警/标定当前值显示「—」，在线状态显示「未连接」；不再把 Motor 默认 0 当成真实角度 |
| 录制 | 真机已接并短录验证：0x09 → gateway → imu_daemon ctl.sock；开始/停止/会话/保留/导出/删除；会话来自 ~/imu_data。界面勾选只作标记，daemon 始终录两路 1000 Hz 原始流；「下载」弹 Windows 原生「另存为」，一次选文件夹/文件名/保存类型（CSV/JSON/JSONL/TXT/BIN zip）；导出由 bridge 从 Jetson input-map-sync(8899) 流式读取并转换，不占 8888；「删除」录制中拒绝 |
| 桌面启动器 | 完成：`demo_launcher.py` + `启动Demo.bat` + `demo_app.spec`；固定真机、隐藏虚拟开关、复用/启动 real_bridge；onedir exe 已生成并实测（开窗/`--bridge` 子进程/关窗回收桥） |
| 停止保持 / 失能（无使能按钮） | 2026-11-11 23:2x 起顶部「使能」按钮已删除；失能后首次运动由 UI/手柄先发 kind=3（stop-hold，0x81），controller 允许并恢复上力；kind=7 协议仍保留但无界面入口。停止保持不是失能，仍有主动保持力矩；真机停止重发 50ms×10 已验证；2026-11-11 23:4x 键盘与 Jetson 手柄路径均已真机验证通过 |
| 整臂锁定显示与复位 | 完成（2026-11-12 05:2x，真机验证）：`mode=6` 常驻红色横幅 `#lockBanner` +「复位整臂锁定」；链路 `POST /reset → 0x0E → /safety_reset`；复位只清软件锁，四台角度与上力状态不变 |

## 4.1 界面↔底层接口实装核对（2026-11-12 02:1x）

- **已接底层**：遥测/连接、点动/定位/停止/失能/回默认运动命令、软限幅、软件坐标标定、IMU 录制（开始/停止/会话/保留/下载/删除）、电机档案设置/增/删/扫描（0x0C/0x0D，需新进程）、Jetson 手柄本地锁定/失能状态同步。
- **只在本机、不需要底层**：3D/场景树/FK、STL 内存导入、曲线、日志、配置导入导出、布局；这些不影响实机。
- **本机配置、底层没有对应接口**：IMU 的增删/型号/端口/波特率/坐标系只改 demo 配置，不改 Jetson daemon 设备清单；Windows 手柄映射由浏览器本地执行。
- **刻意不做**：上电位置/默认位置不自动整表回写 controller；设置页「应用设置」只同步名称/协议/减速比/方向，限位走安全页、坐标走标定页，避免用界面缓存覆盖已标定字段。
- **仍待补**：SLDPRT 导入、IMU 设备清单下发、Windows 手柄实机测试。以上 0x0C/0x0D 只完成代码、单元测试、构建与文档，尚未在新 controller/gateway 进程上做真机端到端写入。

## 5. IMU 实装（2026-11-11 完成）

- **链路**：`imu_daemon`（1 kHz）→ `imu_ros_node`（1000 Hz 两话题 + 5 Hz status）→ `tcp_gateway`（50 Hz 抽帧）→ `real_bridge`（SSE）→ demo（20 Hz 分桶显示）。
- **gateway**：`gateway_node.py` 参数 `imu_enable=True`、`imu_rate_hz=50.0`、`imu_stale_s=1.0`、`imu_topics`、`imu_status_topics`；订阅 `sensor_msgs/Imu` 与 status JSON，0x06 发 `type="imu"`；`frames.py` 的 `quat_to_euler_deg(q)` 用 ZYX（pitch ±90 为奇异点）；`package.xml` 加 `sensor_msgs`。
- **imu_ros_node**：`ros_node.py` 的 `status_hz=5.0`，发 `/imu/<role>/status`（std_msgs/String JSON：role/uuid/t_rx_ns/temp/status/acc_sat/gyr_sat/static/utc_unsync/sout_pulse/seq/rate_hz）；`query_uuids()` 从 daemon status 取 role→UUID；`package.xml` 加 `std_msgs`。不改 data_raw 话题与 64 B 记录格式。
- **demo**：`core.js` 的 `U.quatEuler`（与 Jetson 同口径）；`APP.real.start()` 清 `realSeen/lastRealMs/realUuid/_lastBucket`；`_apply` 的 `imu` 分支按样本时间戳分桶（默认 `rates.imuDisplayHz=20`）调 `UI.pushRealImu`；UUID 不一致只告警一次。`ui.js` 的 `chartChannels` 中 `igyr` 改取 gx/gy/gz、`iatt` 取 roll/pitch/yaw；`UI.pushRealImu` 按图表选中通道入图；`updateLive` 真机无数据/超 2 s 显示「—」，`imu_rate` 用 `realRateHz/rateHz`。
- **bridge**：`real_bridge.py` 缓存 `self.imus`，SSE 新订阅者先补一帧最近 IMU。
- **验证**：`tcp_gateway/test/test_frames.py` 24 passed（含四元数→欧拉；pitch=90 万向锁用例改用 30°）；`colcon build tcp_gateway imu_hi12s2` 成功；Windows SSE 3 秒 302 条 imu（50 Hz×2 路）；无头 Edge 真机模式 IMU 面板显示真实 roll 20.20/pitch 0.47/yaw 1.52、temp 26.0、rate 1000、UUID 正确、STATIC 是；igyr 曲线 60 点/3 s=20 Hz；无 console/page 错误。
- **30 min 只读验收通过（2026-11-11 10:09–10:39，ROS 1000 Hz）**：只订阅、不录制、不发运动命令。base/muzzle 各 **1,800,027 / 1,800,021** 条，**999.98 / 999.97 Hz**，最大间隔 **4.3 / 5.4 ms**；UUID 正确；温度 28/25 ℃；状态 0x1A00（6656），STATIC=true、ACC_SAT/GYR_SAT=false、设备 `rate_hz=1000`。daemon CRC **683/710 全程未增**、reconnects 0、last_error 空、`~/imu_data` 用量 1.04 GB / 2 GB、`quota_removed=0`。注意：`imu_ros_node` 在 1000 Hz×2 下约占单核 **90%**，daemon 约 34%；CAN/其他节点在其余核上，但这是 200 Hz 时的数倍负载，后续若影响实时性再回退。

## 5.1 键鼠/手柄命令链路（2026-11-11）

- **UI 命令串行队列**：`core.js` 的 `REAL.cmdQueue/cmdBusy`；`sendCommand` 一次只发一条，`kind=6`（点动）覆盖同电机旧点动，`kind=3/4`（停止/失能）先清同电机排队点动；fetch 带 2 s AbortController。目的：浏览器并发 fetch 的到达顺序不保证，保证「按下→松开」顺序，且停止不会被旧点动盖掉。
- **Windows 桥常驻命令连接**：`real_bridge.py` 的 `_cmd_sock/_cmd_reader/_cmd_connect`；`send_joint_cmd` 写入即返回，不等网关 ACK（ACK 只用于错误日志，执行结果看 `/arm/cmd_result`）；`_run_once` 遥测连上后预热命令连接。短连接每条 20–100 ms，常驻后典型 6–13 ms；第一条约 66 ms（预热/首包）。
- **网关整帧发送锁**：`tcp_gateway/gateway_node.py` 的 `_send_lock` + `_send(conn,data)`；遥测线程和命令线程不能交叉写同一客户端 socket，否则帧交错会表现为 ACK 慢/命令丢。
- **controller 回调组**：`controller_node.py` 的 `/arm/joint_cmd` 订阅挂 `MutuallyExclusiveCallbackGroup`，stop/jog 串行，避免 MultiThreadedExecutor 乱序。
- **实测**（2026-11-11，用户批准、手放急停）：#4 手腕 2°/s×0.8 s，-7.81°→-6.33°（+1.48°，期望 1.6°）；键盘 E 按住 300 ms（5°/s），-4.38°→-2.86°（+1.52°，无多余停止行程）；#1 +1°（0.42→0.97）、#2 反向 -1°（94.12→93.52，error 仍 2）、#3 +1°（-170.49→-169.47），均 queue 0、err=0（#2 为锁存）；Jetson 手柄选中 #4 后左摇杆向上短推，-2.98°→-0.05°（+2.93°），err=0。
- **手柄（2026-11-11 实测）**：`gamepad.service` 常驻，接收器插 Jetson 后 `/dev/input/js0` 打开（Flydigi Dune Fox）；左摇杆左右切换选中电机，界面 `APP.ui.sel` 跟着变、日志出现「手柄：切换电机 #N」，实测 #2→#3→#4 正常。选中 #4 后左摇杆向上短推，实测 #4 从 -2.98° 到 -0.05°（+2.93°，用户推得略长于 0.3 s），err=0；当时测完曾回只读；2026-11-11 19:25 起为只读遥测，`gamepad.service` 停，未再运动。`input-map-sync.service` 常驻 8899，界面改键位自动落盘 `~/.config/armgo2/input-map.json`，节点按 mtime 重载。接收器插 Jetson 时界面只显示/绑定/记日志，执行权归节点；插 Windows 时走浏览器 Gamepad API + 同一 `/cmd` 链路，Windows 路径待测。

## 5.2 限位/报警安全链（2026-11-11 移植旧界面）

- **数据**：每台电机 `limMinDeg`/`limMaxDeg`/`limMaxSpd`/`limMaxIq`；注册表原本只有角度，速度和电流留空 = 不检查；安全页现在四项都可填。
- **发送前拦截**：`core.js` 的 `APP.limit.block()`；所有 `moveTo`/相对移动/回默认位置先过它，角度、速度、电流任一超限则 `log.error` + 横幅，不发送。报警锁存期间按方向放行：反向回限幅内可以动，继续向外拦。
- **运行中监控**：`APP.limit.monitor()` 在 `mock.tick()` 和真机 `_apply` 的 motor 分支各调一次；只有本台 1.5 s 内刚发过运动命令时才先发 `kind=3`（`0x81`）停止，静态遥测越限只报警；角度回到限幅内 2° 才解锁，速度/电流回到限内即清。
- **UI**：`index.html` 顶部 `#limitBanner` + `#limitModalMask`；弹窗三按钮「失能本台 / 回默认位置 / 关闭」；顶栏 `#alarmBadge` 显示「限位告警 N」；日志区同步错误。**报警横幅可点击收起（只消音，不解除锁存）；`limit-clear` 归零时同时关闭弹窗。**`回默认位置` 按 ID 从高到低、间隔 0.5 s，恢复动作绕过 limitBlock（`LIMIT.bypass`），未设默认位置的台发停止保持。
- **限位静态越限不再自动 0x81（2026-11-11）**：`monitor` 只有在本台 1.5 s 内刚发过运动命令时才 `_stop`（0x81）；静态遥测越限只报警并提示反向，避免把 0x80 失能电机重新施力。#2 当前约 93.82°，界面上限 95°，不会触发。
- **点动**：`jogStart` 先过 `blockJog`，`jogTick` 每 50–100 ms 检查 `jogStopReason`，到限位/锁存直接停并重发 stop-hold；点动速度受 `limMaxSpd` 限制。
- **界面限幅同步 controller（2026-11-11 实现）**：安全页「保存限位」落盘后，真机模式下 `APP.real.pushLimits()` → `POST /limits` → bridge 发 0x0A → `tcp_gateway` 调 `/set_limits` 服务 → controller `RegistryStore.set_limits` 并 `_persist()` 写 `registry.json`。只写限幅，不发运动；controller 自己校验 `min<max`。服务结果由网关 0x08 ACK 回给 bridge 日志。2026-11-11 已在 Jetson 上联测：`/set_limits` 直连成功（#1/#2 写入）；独立 gateway 收 0x0A 后回 `{"kind":"limits","ok":true,...}`，registry 落盘成功；UI→bridge `/limits` 与整机联测待补。
- **界面标定同步 controller（2026-11-12 实现；已端到端探测，未写有效电机）**：标定按钮先 `UI.confirm`，真机分支 `APP.real.setCalib(id, target)` → `POST /calib` → bridge 发 0x0B → `tcp_gateway` 调 `/set_calib` → `arm_controller/calib.py` 只改 registry 的 E0/E4 并把 `limMinDeg/limMaxDeg/restDeg/defaultPosDeg` 同步平移；**不重写电机内部零位、不发 0x64/0x76**。控制器成功返回后才 `mock.applyCalibResult`；失败不写本地。bridge `/calib` 用独立短连接等 ACK（15s），网关 ACK 带新 E0/E4/限位/参考位/默认位置。2026-11-12 01:3x 用不存在的 32 号探测：`POST /calib` → 网关 0x0B → `/set_calib` 返回 `#32 不在注册表中`（HTTP 409），registry md5 与探测前一致，说明链路通、未写有效电机；真实电机标定仍由用户执行。若标定后角度/限位与现场不符，先查 registry 备份与控制器返回值，不要再用物理设零。
- **整臂锁定（controller 档位 6）与顶栏「锁定」是两套（2026-11-12 05:2x）**：顶栏那个是浏览器本地急停锁存（`mock.estop`），只拦界面自己的发送，刷新即失、也管不到手柄；`mode=6` 在 controller 里（`supervisor.py`，曾在线电机全部掉线 ≥2 s 触发，锁中不自动恢复），此时任何来源（界面、手柄、算法话题）的运动指令都会被拒。界面用 `#lockBanner` 常驻显示（不可关闭，`mode` 回 1 才消失）并给「复位整臂锁定」，链路 `POST /reset → 0x0E → /safety_reset`；复位前要求曾在线电机全部重新在线，否则 controller 回「电机尚未全部恢复在线, 缺: #…」。**复位只清软件锁，不让电机上力**——之后第一次运动仍由 `preArm` 补 kind=3。

## 5.3 手柄通信与安全状态联动（2026-11-11）

- **刷新率**：`gamepad_node.py` 读映射里的 `jog.rateHz`，当前/默认 **10 Hz**（100 ms，与旧界面键盘一致）；2026-11-11 曾试 30 Hz，实测反而更卡，已回退。松手 stop-hold 仍重发 5 次。
- **回差**：松开阈值改为 `max(0.20, deadzone*0.8)`（0.55 死区→0.44，0.35→0.28）。2026-11-11 曾错误地降到 `max(0.12, dz*0.35)`：阈值越低越难松手，摇杆停在 0.2 仍锁存，反而造成一直动；现已纠正。浏览器手柄路径 `input.js` 同步。
- **双击**：`gamepad_node` 与 demo `input.js` 双击窗口统一 **0.90 s**（0.42/0.60 都出现过按三四次才触发）；`goDefault` 默认也是双击（`input.js` 的 `defaultTriggers` 已从 click 改成 double）。双击后，只有摇杆持续过死区 0.18 s 才取消回默认队列，防漂移误清。
- **点动基速/加速**：`gamepad_node` 默认 `baseDps=10`（映射可覆盖）；`fast` 绑定按映射，另加 A（浏览器 button 0）兜底，避免映射文件里 `fast` 是 axis4 而界面默认是 A 时倍率完全没反应。`fastMul` 仍受 registry/界面 `limMaxSpd` 上限约束，设了很低的最大速度时倍率看起来无效。
- **方向键（D-pad）**：Linux js 的 D-pad 是 **axis 6/7**；`BROWSER_AXIS_TO_LINUX` 已补 6/7，否则 `gamepad_raw`/界面捕获会把方向键直接丢掉。
- **急停锁存中的失能**：`_fire` 现在允许 `stopDisable` 在本地急停锁存中执行（失能比急停低一层，必须可用）。
- **回默认可观测**：`gamepad_node` 订阅 `/arm/cmd_result`；kind=5 被 controller 拒绝时写日志并发 `home_fail` 事件，不再静默。
- **急停/失能双向联动**：`input_map_sync/server.py` 新增 `GET/POST /api/gamepad-ctl`（落盘 `~/.config/armgo2/gamepad-ctl.json`）；界面急停按钮 POST `{estop:bool}`，`gamepad_node` 0.5 s 轮询本地锁存；手柄本地急停/失能发 `action=estop/disable_all` 事件，界面更新按钮/徽章。界面停止(失能)也 POST `{stopDisable:true}`。
- **#3 待复测**：用户报告 #3 点动偶发一直动、双击回默认偶发不执行。本轮已加日志：点动开始/停止打印 axis1，controller 拒绝打印 seq/kind/原因；请复测后按 `journalctl -u gamepad -n 100` 的 axis1 判断是回中漂移还是停止帧丢失。

## 5.6 2026-11-11 输入事故复盘（安全相关，先读）

- **事故链**：界面“按键绑定”捕获手柄时，旧逻辑直接取“当前第一个非零轴”；Flydigi 的扳机静止值是 -1，于是 **点动+ 和点动- 被同时绑成 LT−**。`gamepad_node` 的 `_pressed("jog:+")`/`_pressed("jog:-")` 因此常为真，选中的 #3 会持续收到 kind=6 速度帧。用户按失能后，0x80 本应关闭输出，但 `_stop_disable` 未清 `stop_queue`/`jog_dir`，之前排队的 `_stop_hold`（0x81）仍会在 0x80 后发出。**0x81 是“停下并保持、有主动保持力矩”**，电机被重新施力，所以用户感到很大主动力；日志中没有失能后的 kind=6，主动力不是新速度命令，也不是单纯重力。
- **必须区分**：失能 = 掉力，不是抱闸；#3 小臂和 #1 基座在负载下会掉/被反驱。急停/失能后应有人扶住或先到低势能位；不要把“失能”当“停止保持”。
- **失能后的 UI 行为（2026-11-11 23:2x 起）**：`core.js` 的 `Motor.disabled` 在 0x80 后置 true；不再有「使能」按钮。`moveTo/jogStart` 遇到 disabled 会先发一次 kind=3（stop-hold）再发运动帧；`stop`/`setEstop(true)` 也清 disabled；`limit.block` 不再按 disabled 拦截运动（改由 controller 的 armed/限位门负责）。手柄本地失能仍通过 `disable_all` 事件把 UI 各台标为 disabled，下一次手柄停止保持/点动同样走恢复上力。
- **controller 侧失能闩锁与回显确认（2026-11-11 20:35 部署/真机验证）**：kind=4 后 controller 记 `_armed=false`，0x80 单发并等回显（0x244，约 2 ms；120 ms 超时重发 ≤3 次）；成功才回 `cmd_result ok=true “失能回显确认”`，失败回 `ok=false “失能未回显（已重发 3 次）”`。失能后 kind=6/1/2/5 被 controller 直接拒绝；kind=3 允许并恢复上力（reason “停止保持”），kind=7 也可恢复；不再依赖界面/手柄自觉。越限锁定态下 kind=6 同向拦截余量由 1° 放大到 2°，反向退出仍放行。旧版真机验证过：0x80 后 kind=3/6 无 0x81/0xA2 上总线；2026-11-11 23:2x 改成 kind=3 可恢复后，**23:3x–23:4x 已重新做真机运动验证（controller、界面键盘、Jetson 手柄均通过）**。重复失能仍回显，不会误报。界面已把 kind=4 失败改红字「失能没有成功…请立即急停并检查总线」；2026-11-11 20:50 加常驻失败横幅并无头 Edge 验证（失败弹出、6.5 s 不自动消失、点击收起、成功不弹，限幅解除不误藏）；真机界面待现场看一次。
- **已修**：`input.js` 捕获改为“先取基线，只接受从基线发生的按键/轴变化，取变化最大的轴”，并拒绝把 jog 绑到 LT/RT（轴 4/5）；`ensureMap` 检测到扳机或同轴同向映射会恢复手柄默认；`bind` 拒绝同轴同向。`inputui.js` 的加速倍率改完立即 `syncSchedule()`，不再等刷新。`core.js` 的 `setEstop`/`disable` 先 `jogStop`，`jogTick` 在急停中直接停，避免 0x81/0x80 后定时器继续发 kind=6；`disable` 还在 `jogStop` 后立即 `JOG.stopToken++`，取消它排的 1 s 内 5 次 0x81 重发，确保 0x80 是最后一条。`gamepad_node.py` 失能时清 jog/stop 队列并 `jog_locked=True`，必须等摇杆回中才允许再点动；映射加载时校验扳机/同轴同向，不安全直接禁点动。
- **安全按钮加固（2026-11-11 23:5x，代码完成，虚拟冒烟；真机运动栈尚未复测）**：①急停按钮改为锁存，`mock.estop` 为真时再次点击只提示「急停已保持」，解除只走「解除急停」；②顶部「停止（失能）」逐台下发后，界面等待 controller 的 kind=4 `cmd_result` 才认为确认，2.5 s 未收到则红色常驻报警「失能没有收到执行确认」；③命令队列中 kind=3/4 会清掉排队点动和本台待执行位置命令，并插到已有安全指令之后、普通运动之前，保证“先停止、后失能”不被后插入的停止保持反超；④顶栏「回默认位置」改为末端→基座逐台 0.5 s，并先弹路径确认；⑤文案区分「失能已下发」与「已失能」。无头 Edge 虚拟模式已验证急停锁存/解除、回默认确认，无 console/page 错误；真机验证只用 #4、且 #3 未确认可失能前不点全局失能。
- **历史状态（2026-11-11 08:1x 部署重启后）**：`gamepad.service` 当时 **stop**；controller 重启后 `mode=1 normal`、`lock_reason=0`（LOCKED 被这次重启清掉，不是 SafetyReset）。当时四台仍 0x80 失能，CAN 回显确认过；**0x80 后没有 0x81**。当时 #1≈0.32°、#2≈93.55°、#3≈-170.79°、#4≈-5.68°，速度 0、电流 0。已实测 kind=7 使能四台 `0x88`、再 kind=4 `0x80`、全程无 `0x81`。**当前状态见 §1；#1 现场确认前不要运动。**
- **恢复顺序**：现场确认/扶住臂 → 检查 #1 是否真的偏 60°（桥/界面可能显示旧帧，以 `/arm/motor_states` 为准）→ 需要复位时界面点「复位整臂锁定」（或 Jetson 上 `ros2 service call /safety_reset arm_interfaces/srv/SafetyReset "{}"`，**服务名是 `/safety_reset`**；2026-11-12 05:2x 曾误写 `/arm/safety_reset`，那是手柄节点的客户端名、没有服务器）→ 确认点动映射为左摇杆、扳机未绑 jog → 再 `systemctl start gamepad`。不要在未确认姿态时直接复位/恢复上力。

## 5.5 手柄↔电机变化诊断日志（2026-11-11）

- `Jetson_Orin_NX/tools/diag/hand_motor_log.py` 只读：独立读 `/dev/input/js0`（evdev 多读者），并订阅 `/arm/gamepad_event`、`/arm/gamepad_raw`、`/arm/joint_cmd`、`/arm/cmd_result`、`/arm/motor_states`、`/arm/status`，写 `/tmp/claude/armgo2/hand_motor.jsonl`（每行带 `t_mono`）。
- 用途：双击回默认/失能是否真的触发、D-pad/加速键在 Linux 是 button 还是 axis、点动命令间隔、stop 后 0.6 s 内是否还有位移，全部按同一时间轴可对。
- 摘要：`python3 /home/nvidia/gamepad/hand_motor_report.py /tmp/claude/armgo2/hand_motor.jsonl`。
- 2026-11-11 首份日志（219 s）事实：`jog.rateHz` 当时仍是 30（命令间隔中位数 40 ms，不是 10 Hz）；`fast` 绑成 axis4，界面默认 A；`stopDisable` 15 次 `cmd_result ok`，但 `#3/#4` stop 后 0.6 s 内仍分别位移 +0.77°/−1.20°；Y/方向键当时没有原始事件（用户未按或未映射）。这些是后来改 10 Hz、A 兜底、D-pad axis 6/7 的依据。

## 5.4 上电位置档案（2026-11-11 复查）

- **旧版为什么记**：无抱闸，急停/掉电后关节可能无电甩动，V4 多圈计数丢整圈；旧界面在**人把臂摆到上电参考位**后比较显示差 ≈ N×turnDeg（容差 2°），N≠0 就把本地 registry 的 E4 直设为 `restDeg − raw`，只改显示层，不写 ROM。
- **当前差异**：demo 的角度是 **Jetson controller 已换算后的显示角**，不是 demo 自己从 raw 算的；在 demo 本地改 E4 只会让显示与实机脱节，所以 demo 的 `setZero` 只改本地配置，不直接写档案。真正写档案现在有两条路：①界面标定走 `POST /calib` → controller `/set_calib`，按用户指定角度软件平移 E0/E4 + 限位/参考位/默认位置（2026-11-12，不重写内部零位）；②丢圈/上电参考位校正仍走 `arm_controller/rest.py` + `tools/rest_calib.py --apply`。**两条都不是物理设零；不要用 SetZero 去替代标定。**
- **当前 demo 实装**：安全页新增「核对上电位置」按钮；点之前确认整臂已在上电参考位（不是工作姿态）。核对逐台计算 `short=restDeg-angle`、`N=round(short/turnDeg)`、残差 ≤2° 判整数圈；只写日志/面板/横幅，**不写 E4、不发运动命令**。`turnDeg` 默认 V43=10°、V44=12.78°，`记录上电位置` 时自动补。设零后 `restStale=true`，核对会提示重标。
- **结论**：需要保留上电位置偏差判断，但分成两层——demo 只做**人工触发的核对/告警**；丢圈校正走 Jetson `rest_calib.py --apply`，用户指定角度的软件坐标标定走界面 `/calib` → `/set_calib`。原因是没有“臂已在参考位”的可靠传感器，自动改正会在工作姿态下误校；两条路径都不得自动触发。

## 5.7 真机 IMU 录制（2026-11-11 接入）

- **控制链**：界面 `POST /record` → `real_bridge` 的 `send_record_cmd` 走常驻命令连接 0x09 → `tcp_gateway` 的 `_handle_record` 直接连 `~/.local/share/imu/ctl.sock` → `imu_daemon` 的 `record.start/stop`、`sessions`、`keep`。不经过 controller 或运动链。
- **状态链**：gateway 每秒读 `status`、每 5 秒读 `sessions`，广播 `type="record"`（recording/tag/dir/usage_bytes/quota_gb/sessions）；bridge 缓存并在新 SSE 订阅时补一帧；界面 `mock.applyRealRecord` 更新会话列表。
- **语义**：daemon 始终写两路 IMU 的 1000 Hz 原始流，界面「录制通道」勾选只作标记，不裁剪数据；会话字段来自 `quota_mod.list_sessions`：name/path/size/created/keep/state/frames。
- **界面**：真机模式「开始录制/停止录制」调真实 daemon；会话行显示名称、大小、closed/recording、锁定状态；「保留/取消」走 `keep`；「下载」直接弹 Windows 原生 `SaveFileDialog`（`/record/save-dialog`），一次选文件夹、文件名、保存类型：CSV/JSON/JSONL/TXT/BIN（zip，内含 base.bin/muzzle.bin/meta.json）。保存路径从对话框原样返回，`real_bridge` 直接写这个文件；文本格式旁写 `<文件名>.meta.json`。`showDirectoryPicker`/自绘导出框已弃用。「删除」调 `POST /api/imu-delete`，只删 `~/imu_data` 单层目录、录制中拒绝，界面先确认。
- **实测**：用户在界面实际开始/停止录制约 5 秒，Jetson 生成 `20261111T011238Z_rec_091238`（340282 B、5272 帧、closed），证明 0x09→daemon 链路可用。`~/imu_data` 会话数量从 14 降到 7 是**用户自己删测试会话**，不是配额自动清理；不要再把这件事写成 quota 自动删。要保留的数据仍建议先「保留」或先下载。
- **导出/删除**：3.8 MB 会话 `20261107T050504Z_portfix30` 已导出 CSV（`imu.csv`，11.3 MB）和 JSON（`imu.json`，23.5 MB，首尾 `[`/`]` 正确）到 `D:\CodexCache\ArmGO2_imu_test\...`，转换按 64 B `imu-record-v1` 逐条解包；临时会话 `__delete_test__` 经 `POST /record/delete` → Jetson `/api/imu-delete` 删除成功。删除只接受 `~/imu_data` 单层目录，`meta.json.state=="recording"` 时返回 409，界面另有不可恢复确认。

## 6. 安全与操作纪律

- 当前是只读遥测栈：controller `read_only=true`、gateway `allow_joint_cmd=false`；bridge 进程虽带 `--allow-commands`，但最终闸门禁发。任何运动前必须由用户现场确认姿态、停只读栈、起 motion 栈；界面已无「使能」按钮，首次运动自动发停止保持恢复上力。先按 §5.6 现场确认，再决定 #1 重标/复位。
- 重启 Jetson 后 systemd 只读 `arm-telemetry` 会先起来；需要运动时先 `systemctl stop arm-telemetry`，再在 tmux `ops` 起手动 motion 栈，并给 bridge 加 `--allow-commands`。不要把手动 motion 栈和 `arm-telemetry` 同时留着（会抢 8888 和 `/dev/pcanusb32`）。
- 不碰旧 `index.html` / `main.py`；demo 是独立试验版。
- Jetson 操作走 tmux `ops`，base64+paste；命令里不能出现 `#`；不要用 heredoc 配 `sudo -S`。
- 出问题先记数据：命令 seq、发送/到达时间、controller result、电机反馈；不要只凭现象改代码。
- 改 README 前先通读；README 只给人看，不要粗体/⚠️。
- `imu_daemon` 独占串口；识别工具（`identify_cli`）会抢口，先 `imu_ctl shutdown` 再跑。

## 7. 已知坑
- **位置帧偶发被驱动静默忽略（2026-11-12 真机 #3，待办 #24）**：判据是电机**不回 0xA4 应答帧**、CAN 适配器 `errors=0`、轮询应答照常；同一目标过一会儿重发就到位，速度帧从不失手。controller 现在每 0.45 s 无进展就发一帧 0x81 唤醒、隔 80 ms 再补发同一条位置帧，最多 4 轮（`arm_controller/move_confirm.py`，只覆盖绝对定位与回默认），单帧失败率 28% → 约 2%（43 次里 1 次仍需下一条命令）；界面 900 ms、手柄 1.2 s 的校验保留作第二道，不要因为有了 controller 侧就删掉。

- `demo/README.md` 顶部已同步为“电机与 IMU 接真机、桌面启动器与 exe 打包完成、真机 IMU 录制已短录验证、会话可下载/删除”；不要再按旧版本“全部虚拟”理解 demo。
- `imu_ctl` 不在 PATH；用 `ros2 run imu_hi12s2 imu_ctl ...` 或 install 全路径。
- 旧结论「0x06 遥测没有 IMU」已作废：2026-11-11 起 gateway 会发 `type="imu"`（50 Hz 抽帧）。
- 界面显示降频按**样本时间戳分桶**，不按网络到达时刻；SSE 会突发（实测 3 s 内 151 条/路、间隔 0–91 ms），按到达时刻抽帧会把 20 Hz 打成 13 Hz。曲线不要按电机/IMU 事件各自往通道塞点：各通道数组长度不齐，新勾选的通道会从自己的起点插进来，横轴对不上；现在真机/虚拟统一由 `ui-tick` 调 `chartPush`，每个图表只维护一条 `item.t`，所有已选通道按下标对齐，中途勾选的通道先用 NaN 补齐左侧、只在右端开始。
- `~/imu_data` 约 1.04 GB / 2 GB；长时间录制前先删非保留会话或扩盘；只读验收不要 `record start`。
- `imu-daemon.service` 的 ExecStartPre 会在启动前把两 policy 切 `performance`；如果手工绕过服务起 daemon，仍要自己检查 governor（schedutil 下 1 kHz 可能掉到 937 fps）。systemd 的 PATH 不含 workspace install 的 lib 目录，服务里必须用绝对路径 `/home/nvidia/ROS2/arm_ws/install/imu_hi12s2/lib/imu_hi12s2/imu_daemon`。
- IMU ROS 节点开机竞态：subscribe 应答（第一行 JSON）和二进制流可能同包到达；旧 `endswith(b"\n")` 写法会卡死，现在按第一个换行切并保留 rest，`imu-ros.service` 启动前也等 daemon socket。若开机后 `/imu/*` 话题无发布者，先看 `journalctl -u imu-ros` 是否停在「连不上 daemon」或 `while not head...`。
- IMU 角色开机竞态：CH340 刚枚举时第一条 LOG VERSION 可能丢，设备会先按 `usb_path:...` 记成 `unassigned`（实测 base 被记成 `usb_path:1-3.2.3`，muzzle 数据被 `unassigned` 流叠加到 387 Hz）。`daemon.py` 的 `open_and_identify()` 现在对弱身份多问两次 UUID，`imu-daemon.service` 也会等两个 `/dev/ttyUSB*` 出现后再 settle 2 s。看到 `unassigned` 先 `ls -l /dev/ttyUSB*` 与 `journalctl -u imu-daemon` 的「已打开 ... -> usb_path」；必要时 `systemctl restart imu-daemon` 再识别。
- `file://` 与 `http://` 的 localStorage 是两份配置；换启动方式会“丢配置”，先导出 JSON。
- `real_bridge` 的 `--allow-commands` 不等于 controller 开放；看 `tcp_gateway allow_joint_cmd` 与 `read_only`。
- 手柄问题已经证明不只是“轴反了”：双执行、队列覆盖、停止单帧、回默认顺序都修过；2026-11-11 发现双击窗口 0.42/0.60 s 都太短（已改 0.90 s），并纠正了**松手阈值方向错误**：先前把阈值从 dz*0.6 降到 dz*0.35，反而使 0.2 的漂移仍锁存为按下；现在用 `max(0.20, dz*0.8)`。若仍偶发一直动，先看 `journalctl -u gamepad` 停止行的 `axis1` 是否回中。
- `gamepad.service` 不能写 `Wants=arm-telemetry.service`：手动 motion 栈运行时启动手柄会把只读栈一起拉起，两个 controller/can_bridge 抢 `/dev/pcanusb32`，gateway 抢 8888（`OSError: Address already in use`）。现在只保留 `After=arm-telemetry.service`，不加 `Wants`。
- **控制器「已失能」与界面本地状态会失配**（2026-11-12 实测）：F5 刷新后界面 `m.disabled` 归零，但 controller 的 `_armed` 还是 false；此时任何运动（定位 kind=1、点动 kind=6、回默认）都被拒，日志是「已失能：需先停止保持或使能」，松手补发的 kind=3 反而恢复上力，表现为「第一次不动、第二次才动」。现在 UI 与 Jetson 手柄节点都会在收到含「失能」的拒绝时自动补一帧停止保持再重发一次（每台 1.5 s 防抖）；新增运动记录字段务必用 `REAL.lastMotion`，不要用 `REAL.lastCmd`（那是 cmd_result 专用，撞名会让救回失效）。
- 启动只读栈前先确认手动 motion 栈的 launch/子节点全退；`kill -INT` 对 nohup 后台进程不可靠，用 `ps` 找到 PID 后 `kill -TERM`，并检查 8888 没有旧 listener。
- bridge 现在写入即返回：`/cmd` 的 `ok:true` 只表示「已写给网关」，不代表 controller 执行；执行结果看 `/arm/cmd_result` 日志。需要确认网关 ACK 时看 bridge stdout 的「网关拒绝命令」。
- #2 的 `error=2` 是上限锁存，反向点动后角度已回 93.52° 但锁存位不一定自动清；不要把这当成「电机没响应」。
- 真机点动的停止尾巴现在很小：键盘 E 按住 300 ms（5°/s）实测走 1.52°，与 1.5° 理论值基本一致；如果又出现明显超走，先查 UI 命令队列是否卡住和 bridge 命令连接是否在重连。
- 限位/设零/默认位置改了但刷新回旧值：根因是 `Motor` 运行态与 `store.cfg.motors` 落盘态是两份对象；`setLimits/setZero/setDefault/markRest/applyMotorCfg` 现在统一走 `persistMotors()`。若仍有，先看保存日志和 `localStorage["armgo2.demo.cfg.v1"]`。
- 界面限幅现在会通过 0x0A → `/set_limits` 写 controller registry；gateway/controller 已联测，UI→bridge 待整机联测。联测前手柄直发 controller 的最终闸门仍是 registry 旧值；整机联测通过后才算三层一致。
- **通用文案纪律（2026-11-11 用户再次强调）**：按钮 title、提示、日志等用户可见文案不得出现具体型号、协议码、寄存器/参数名（0x88/0x80/0x81、V3/V4、E0/E4、品牌名）；这些只放代码注释和 AI 文档。界面框架不得为单一电机型号做特判。
- **测试限幅必须当场恢复**：2026-11-11 联测时把 #2 `limMaxSpd=5°/s`、`limMaxIq=2A` 写进 registry，只恢复 #1、漏了 #2，并误写成用户设置；19:25 已恢复 null，只保留用户设的 95° 上限。备份 `registry.json.bak-restore-testlimits-20261111-192448`。**5/2 与“点动慢/加速倍率无用”是否有因果关系未验证，用户明确否认该因果判断，必须分开查。**
- **界面 localStorage 可能残留测试限幅**：5/2 是从界面“保存限位”推下去的，本地缓存可能仍存 #2 的 5/2；未核实。若安全页仍显示 5/2，清空后保存一次，否则下次保存会把测试值再推回 registry。
- **反馈速度报警线不能贴着 limMaxSpd（2026-11-12 真机）**：这个字段是「命令速度上限」，若同时当「反馈速度报警线」并直接比较，按上限运动就会自己触发 0x81 停止（表现为「回默认位置偶发失效」「推到上限附近自己停」，且行程小的电机会显得从不失效）。实测 50°/s 命令对应反馈峰值 62~66°/s（超调约 1.3 倍），所以反馈报警线取 `lim + max(10, 0.6·lim)`（50 → 80），命令侧仍严格按 lim 拦截；改动同时落在 `arm_controller/limit.py` 与 `demo/js/core.js` 的 `LIMIT.spdTrip`，两边必须一起改，否则两侧互相打架。
- **手柄的「回默认位置」目标是控制器档案，不是界面快照（2026-11-12）**：手柄接在 Jetson 上、脱离界面运行，双击 Y 发的是 kind=5，目标角来自 controller registry 的 `defaultPosDeg`。界面「设为默认位置」如果只写 localStorage，就会出现「手柄回的姿态和界面不一样」。现在确认后逐台 `POST /registry` 下发 `default_pos_deg`，其余字段留空由控制器保留。
- **确认框换行依赖 CSS（2026-11-12）**：`UI.confirm` 只写 `textContent`，多行文案靠 `.dlgtext{white-space:pre-line}`（旧界面 `.modal .msg` 同款）。新加对话框若发现多行挤成一段，先查这个属性，不要改成 DOM 拼接。
- **输入映射页已去掉「键鼠 / 手柄」两个勾选（2026-11-12 修）**：用户报这两个开关没用。`inputui.js` 的 `panel()` 不再生成 `.inp-tabs` / `.inp-chip`；`input.js` 的 `sourceActive`、`edgeFromInput` 里 `enabled` 早退全部删除；`snapshotMap()` 恒推 `enabled:true`（防止旧配置残留 `enabled=false` 让 Jetson `gamepad_node` 一直忽略手柄）；`importMap` 不再回写 `enabled`。无头 Edge：面板内 `.inp-chip`=0、checkbox=0，无 console/page 错误。
- **接收器插 Jetson 时，界面里按手柄没反应（2026-11-12 修）**：`pollPad()` 的捕获分支要求 `axes.length>=4 && buttons.length>=8` 才取基线，而 `remotePadEvent()` 填出来的数组是稀疏的（只按收到的索引增长），基线永远取不到，所以点了键帽按手柄一直不绑定。现在远程手柄的绑定改在 `remotePadEvent()` 里事件驱动：`capturing.device==='gamepad'` 且已过 `captureReadyAt` 后，按下（button 值非零）或轴推过 `max(0.6, deadzone+0.3)` 即 `bind()` 并结束捕获；`pollPad()` 的捕获分支只处理本机手柄（`!pad.remote`）。链路已核对：`gamepad_node._raw` → `/arm/gamepad_raw` → gateway 加 `type=gamepad_raw` → bridge 原样广播 → `core.js:1467` 转给 `APP.input.remotePadEvent`。无头验证：注入 button index 2 → `{type:"button",index:2,dir:1}`；注入 axis 0 = 0.9 → `{type:"axis",index:0,dir:1}`；两次都自动结束捕获。
- **绑定期间 Jetson 仍会执行手柄动作（2026-11-12 加保护）**：界面捕获只影响绑定，`gamepad_node` 仍按自己的映射动作，用户为绑「点动+」去推摇杆会让机械臂真的点动。现在 `snapshotMap()` 在捕获手柄时改推 `captureSafeMap()`——只保留 `estopToggle` / `stopDisable`，其余动作暂时摘掉；`startCapture` 与 `cancelCapture` 各调一次 `schedulePush()`，绑完或取消立即还原。无头验证：捕获中推送的 `map.gamepad` 只有这两个动作，取消后恢复全部 8 项。
- **点动「加速倍率」反向的真身是扳机绑定（2026-11-12 修）**：`fast` 绑成 `axis 4, dir:-1` 时，扳机静止值 -1 经 `val*dir=+1` 远超死区 → 永远判「按住」；按下扳机变 +1 → `val*dir=-1` → 判「没按」。所以现象是「不按更快、按了更慢」，与倍率数值无关。修正：`ensureMap()` 对所有 `type:'axis'` 且 index 4/5 且 `dir!==1` 的绑定强制 `dir=1`，写盘并 `schedulePush()` 推回 Jetson；`padLabel` 对扳机不再显示 +/−。**不要再给扳机绑负方向。**
- **点动速度上限三处必须对齐（2026-11-12）**：界面 `cfg.inputs.jog.maxDps`（默认 50）→ `applyJog` 计算 `speedDps` → controller 侧受 registry `limMaxSpd`（未设时默认 50，2026-11-12 由 30 改）约束；Jetson 手柄走 `gamepad_node._jog` 的 `baseDps × fastMul`，同样被 controller 截。三处任一缺失，界面显示的倍率就变成假数据（改前 5 倍与 3 倍都是 30°/s）。
- **运动帧前不先恢复上力，定位/回默认会被“接受但不动”（2026-11-12 真机定位）**：controller 的 `_armed` 只是它自己的闩锁，为 true 不代表电机真的带力；实测同一条 kind=1（目标 83.01°）在 03:39 被 controller 接受、日志打出「V4 绝对定位」，但电机纹丝不动，直接在它前面补一帧 kind=3（停止保持）后同一目标立刻到位（#2 93.83→83.01、#3 -169.99→-166.00、#1→0.0、#4→-6.98）。现在 `core.js` 的 `moveTo` 与 `jogStart` 都先调 `preArm(m)` 发一帧 kind=3，手柄节点 `_jog` 开始点动前、`home_queue` 每台回默认前各补一帧 kind=3。**不要再只凭 `m.disabled` 判断要不要恢复上力。** 验证：无头 Edge 抓到的队列是 `3@0 → 1@80` 与 `3@0 → 6@10`；真机回默认四台全部到快照目标。
- **失能红横幅「被新的失能命令取代」是误报（2026-11-12 修）**：界面顶部「停止（失能）」会逐台发 kind=4，同时又 POST `{stopDisable:true}` 让手柄节点对四台再发一遍 0x80；同一台两条失能命令相距极近，controller 只保留最新那条，旧的那条按「被新的失能命令取代」回报，界面把它当失败弹红横幅。实际这台已被新命令失能（0x80 回显确认）。现在 `core.js` 的 cmd_result 分支遇到这个原因只记普通提示，不再发 `disable-failed`；真没回显才报「失能没有成功」。
- **「设为默认位置」恢复确认框（2026-11-12）**：顶栏 `#btnSetDefaultAll` 现在先弹居中确认框，列出四台当前角度，确认后才写 `poses.def`。旧界面就是两步（设置 + 移动到默认位置都带确认），不要图省事直接记录。
- **位置帧可能「被接受但电机不执行」，界面对策是 900 ms 校验重发（2026-11-12 真机实测）**：用户反复报「回默认位置 #3 失败、手柄双击偶发失败」。真机探针（/arm/remote_cmd + /arm/can/tx + /arm/motor_states）拿到硬证据：controller 侧每次都接受并打出「V4 绝对定位 -166.0°(协议角 3.92°)」，CAN 上确实发出 `A4 00 0A 00 17 03 00 00`（speed=10、协议角 7.91°），但 #3 小臂从 -159.00 到 -160.00 一动不动；同一台同一目标过一会儿重发就到位（-165.01→-166.02 一次成功），速度帧 0xA2 任何时候都能动（-159→-168.94）。对照：#2 六次、#4 八次（间隔 0/150/200 ms）全部一次到位；驱动器 0x9A 的 err=0x0000、brake=unlocked、20.9 V、27–29 ℃，没有任何故障位。结论：不是界面/控制器/网关的问题，是驱动器偶发忽略位置帧。现在的对策：界面 `core.js` 新增 `watchMove/checkMoveWatch`（下发后 900 ms 检查，|目标−实际|>0.5° 且 |实际−起始|<0.3° 视为没执行 → 原样重发，最多 2 次，仍不动报 error），停止/点动/失能/新定位都会清掉监视；手柄节点 `gamepad_node.py` 在回默认下发后 1.2 s 做同样校验并补发一次，且从 cmd_result 文案解析目标角，电机本来就在默认位置时不会误报。无头 Edge 实测：不动时命令数 1→3 并打出「已重发第 1/2 次」，正常移动时只有 1 条、无重发。
- **曲线曾把虚拟正弦当真数据画（2026-11-12 修）**：用户报「连接前曲线是虚拟正弦，连上后一刀跳」。原因两条：① `seedChart()` 启动时给位置图垫 300 个点，只塞数值不塞 `item.t`，缓冲区比时间轴多 300 点，画出来其实是 15 秒前的老值；②真机模式连上之前 `chartPush` 照常采样模拟值。 现在：`seedChart` 在真机模式直接跳过、虚拟模式连时间戳一起垫；通道取值按「真机到底有没有新鲜数据」给 NaN（电机看 `APP.real.lastTelemetryMs`、IMU 看 `im.realSeen/lastRealMs`，2 s 窗）；新增 `UI.chart.clear()`，在连接、断开、切真机、切虚拟、启动器固定真机时清空曲线历史。 无头 Edge 验证：虚拟模式时间轴与通道长度一致（380/380）且末值等于电机当前值；启动器真机模式开图即真机值（0.655 / 93.83 / -170.52 / -1.5）、无正弦、无控制台错误；虚拟→真机切换后只剩真机值。
- **诊断纪律（2026-11-12）**：先有现象、再有推断；**后发生的事件不能当先前现象的根因**（前任把换电池后的 LOCKED 当成「回默认偶发失效」的根因，被用户当场纠错）；推断必须能解释时间先后，时间线对不上就先问。用户只报现象、只做审批，技术决策自己担。
