# AGENTS.md — arm_communication（AI 使用说明书）

> 最后更新：2026-11-18；体量：≤12 KB/180 行；人类说明见 README.md；细节见 日志/索引.md
> 通信层；旧栈保留回退；新栈 P0 离线修复、P1 10min 通过、P2 #4 停止/小步/回位/失能恢复通过；自动 0x88 已禁用。

## 0. 定位与边界

- 目标：不写死台数/型号/速率，换电机只改配置与标定；算法层可空；安全不因提速退化。
- 分层：`arm_communication` 只做通信优化（总线池、调度、AIMD、录制、状态缓存）；所有设备协议、能力档案、探针/组帧/解析在 `arm_protocol`（新增设备族加适配器，不改通信层）；`arm_controller` 只做算法 `step(快照,dt)→指令`；`can_bridge` 纯 CAN I/O。
- 接缝：`adapter.py` 定义 `DeviceAdapter` Protocol（scan_ids/probe/default_capability/build_command/reply_ids/parse_reply）；`arm_protocol.motor.MotorDeviceAdapter` 是电机实现；通信层不得出现命令字。
- 对外三个窄口：状态快照给算法、指令口收算法/遥控/界面、降频遥测给 tcp_gateway。界面、ToDesk、手柄、IMU、摄像头不进本包线程与锁。
- 第 2 段写路径已接线；P2 #4 验过停止/小步/回位/失能恢复；自动 0x88 已删；V3 停止保持/停止独立通道/先停后 0x80/0x9A 联锁，138 tests；生产 allow_write=false

## 1. 结论表

| 状态 | 结论 | 批准状态 | 证据（类型+句柄） | 有效条件 |
|---|---|---|---|---|
| 有效 | 分层：communication 只管通信优化；设备协议/能力档案/探针/组帧/解析在 arm_protocol；通信层经 DeviceAdapter 收发，不出现命令字。 | 未批 | 2026-11-17 重构；adapter.py/motor.py | 架构不变 |
| 有效 | 只读内核只发 0x9A/0x9C/0x92；代码路径不得出现 0x80/0x81/0xA1 等写命令。 | 用户批准 | 2026-11-14 用户红线；旧文 §三 | 第 1 段 |
| 有效 | 不许写死 ID、型号、速率、帧间隔；不许给 #3 开特例；配置不存电机↔总线绑定。 | 用户批准 | 2026-11-14/17 用户原话；router.py | 全部阶段 |
| 有效 | 一次实验一个 session；原始帧落盘、解析值事后重算；总配额 5 GB，满 90% 覆盖最旧；.keep 永不自动删。 | 用户批准 | 2026-11-14 用户定；recorder.py | recorder 运行 |
| 作废 | 2026-11-15 单总线：10 min 未过（#3 30 Hz、0x9C 丢 21.8%）；2h #3 丢 23.88%；双总线取代。 | 未批 | 旧文；日志 | 四台同总线 |
| 作废 | 2026-11-17 “写路径已接线、台架过”作废：11-18 真机 0x80 后不执行、0x88 无效、静默丢帧；已离线修复待台架。 | 未批 | 事故/修复；138 tests | 台架通过前 |
| 有效 | 0x88 仅 MC V2.4；X 系列无定义/无回显；已删自动 0x88，kind=7 仅 enable0x88=true 才发。0x70/0x9A 只做诊断、不再放行；kind=3 立即回“已入队”，停住由 StopHoldTracker 按角度/速度确认；V3 停止保持补 0xA4；停止帧走独立通道；旧角度/无 recv_ts 不得当停住证据；`states` 自计数进 write_stats。 | 未批 | P0 A/B/C/D + P2 离线复核 + #4 写路径；138 tests | P2 全按钮/1-3前 |
| 有效 | 2026-11-17 10 min 双总线通过：1/2/4→32、3→33；频率/丢帧/CPU 数字见日志。 | 未批 | 会话 `2026-11-17T21-08-40_accept_switch_10min` | 两块 PCAN |
| 有效 | 残丢根因＝1 Hz 边界 5 连发（w0 在 plan 前；gap<0.5 ms 丢 36/49%）；设备底噪 0.025–0.07%。修复：w0 后置、last_tx 硬卡、过期槽丢弃、`_wait_until` 忙等、逐台 AIMD/EWMA、未回包计数、report 快照。 | 未批 | P1 复算；27 pytest | 双总线 |
| 有效 | #1 显示 -125.1° 的根因：`MultiBusRunner._pump` 调 `parse_reply(..., None)` 漏传 registry cfg，V3 原始角未除 gear/dir，`v3_apply_92` 又乘回；已改为传 cfg。未改任何位置/角度数据。 | 未批 | 2026-11-17 复现/修复；multi.py | V3 电机 |
| 有效 | 2026-11-17 1234 同总线未通过：#3 0x9C/0x92 丢 20–29% 且拖低 1/2 频率；#3 独占 33 时 0 丢，故留 33，无特判。 | 未批 | session `2026-11-17T21-..._accept_124_10min` | 该 #3 单元 |
| 有效 | 电机跨已打开总线热插拔：总线集合不变时旧 rescan 看不到；已改为已落位电机 2 s 无回包即重探测（5 s 重平衡点），探测确认可达的电机先记基准时刻。27 pytest；用户物理拔插与软件 unbind 32 验证通过。 | 未批 | multi.py `_stale_motors`；test_multi_router | 每次改线 |
| 有效 | 开机 CH340 EIO/挂起：root oneshot `imu-hub-reset.service`（Before=imu-daemon）复位父 HUB 1-3.2；daemon(nvidia) 无权 ioctl reset，只做超时 open+批量重试。 | 未批 | journal；systemd/imu-hub-reset.service | 每次开机 |
| 作废 | 2026-11-18 01:41 回滚旧栈：arm-motion active；新栈 disabled；部署 unit allow_write=false。 | 未批 | 2026-11-18；systemctl | P1 前 |
| 有效 | can_bridge 已库化；device.py 用 flock + 扫 /proc/*/fd 挡第二主；旧栈不遵守；P3-D 已加 `Conflicts=arm-motion.service`，台架启动前先跑 `single_master_preflight.sh`。 | 未批 | 2026-11-15 设备独占闸；2026-11-18 P0/P3-D | chardev |
| 有效 | 录制格式 ARMREC01 + 版本；每条 22 B：u64 t_ns、u32 can_id、u8 dlc、u8 flags、8 B data；flags bit0=发送。 | 未批 | recorder.py | 格式版本不变 |
| 有效 | 时间戳统一 monotonic_ns；驱动 dwTime 偏置每次驱动加载/重插都变，录制不引入驱动时钟。 | 未批 | dwtime_probe.py；旧文 §六 | 驱动版本不变 |
| 有效 | 回滚 = `systemctl enable --now arm-motion` 并 `systemctl disable --now arm-communication arm-gateway`；chardev 不互斥，起另一栈前 fuser 必须为空。 | 未批 | 2026-11-17 切换 | 回滚路径 |
| 有效 | 口径纪律：采样率≠闭环频率；闭环未实测，禁止把推算写成实测。 | 未批 | 旧文 §七；2026-11-15 报告 | 写报告/论文时 |

> 表里没有的不算既定事实；批准只认单项原话+日期；结果完成不等于用户验收。

## 2. 快速上手

~~~bash
# P2 重试后旧栈 active；起新栈前先停旧栈（新栈 inactive；#3 在 33）
systemctl is-active arm-motion   # 新栈前应为 inactive；回退时另行 start
fuser /dev/pcanusb32 /dev/pcanusb33  # 应只有本栈 pid
# 离线自测
cd ~/ROS2/arm_ws/src/arm_communication && ./test/run_all.sh
# 只读内核（不写总线）
python3 -m arm_communication.multi --help
# 当前栈
systemctl status arm-communication arm-gateway
# 10 分钟验收（停新栈、跑完起回新栈）
Jetson_Orin_NX/tools/diag/acceptance_10min.sh
~~~

- 先跑离线测试再碰真机；真机前确认安全姿态、急停可用。
- 不要手工起第二份 node/runner；device.py 的独占闸会报错，不要绕过。
- 只读栈只发 0x9A/0x9C/0x92 查询；写路径仅 allow_write 台架用。gateway `allow_can_send=false` 且 `allow_joint_cmd=false`，界面只读。

## 3. 接口与数据

| 模块 | 职责 | 关键约束 |
|---|---|---|
| adapter.py | 设备适配器 Protocol | 通信层不出现命令字 |
| arm_protocol/capability.py | 能力档案、registry/profile 换算 | 调度只认档案 |
| arm_protocol/motor.py | 电机协议：探针、0x140/0x240、组帧、解析、MotorDeviceAdapter | V3/V44；盲发现只读 |
| scheduler.py | 交错时间表、逐台 AIMD/EWMA、Slot.round | 同台间隔 ≥ min_self_gap_ms |
| state_cache.py | 值+接收时刻+来源命令；snapshot 冻结 | 时钟 monotonic_ns |
| command.py | 优先级+时限+一台一条+闩锁 | 不含命令字；allow_write 下由 multi 驱动 |
| device.py | chardev 收发 + 时间戳 + 独占闸 | 只做 I/O |
| bus.py | 总线池：扫描、热插拔重扫、多路 select | 路径不写死；EAGAIN 只丢单帧，bus-off 才闩锁 |
| router.py | assign() 均衡（probe 已移 arm_protocol） | 不存绑定 |
| multi.py | 多总线内核；逐台 AIMD；盲发现只读；静默重探测；写路径 | 只读默认；自收 canary 用未登记 ID 的 0x9C 读查询；allow_write 才发写帧 |
| recorder.py | 22 B/条原始帧 + session.json + 配额 | 队列满丢帧计数 |
| imu_link.py | IMU 两路挂进同一 session | 失败只告警 |
| session_tool.py | arm_session list/keep/quota/prune | 共用 .keep+90% |
| runner.py | 单总线只读测量内核 | 只发查询 |
| node.py | ROS 节点：只读/写；algorithm | /arm/motor_states 30 Hz；/arm/status 1 Hz；allow_write 才发 |
| tcp_gateway | 8888 只读网关 | allow_can_send=false |

- 记录：ARMREC01 + u32；每条 u64 t_ns|u32 can_id|u8 dlc|u8 flags|8 B data；bit0=发送。
- 传输：can_bridge/pcan_chardev.py 是纯库；bridge_node.py 是薄节点；同进程只允许一个设备持有者。
- 自标定：arm_calibrate --registry ... --profile ...；--dry-run 只读。
- session 目录：<session>/motors.bin、session.json、report.json、imu/<ts>_imu/；_blackbox 为滚动环。

## 4. 操作 SOP

1. 准备：确认安全姿态/支撑；`systemctl is-active arm-motion` 应为 inactive；fuser 两路为空；记录配置。
2. 离线：./test/run_all.sh 全绿；确认没有改协议解析和调度语义。
3. 起栈：`sudo systemctl start arm-communication arm-gateway`；看 `/arm/status` 四台在线、`/arm/motor_states` 角度/频率、`/proc/pcan` 错误。
4. 录制：需要原始数据时给 node 加 --record/--imu；一次实验一个 session；5 GB 配额；重要会话 arm_session keep。
5. 验收：acceptance_10min.sh 跑 10 分钟；0x9C/0x92 ≥100 Hz 且丢 ≤0.1%、0x9A ≤1%、无 100 ms 静默、CPU<70%、pcan 无新错；<2 min 只作冒烟。
6. 安全演练：0x81 停止保持、0x80 失能只按已批准对象和姿势做；只读栈不写帧，演练走旧栈或离线。
7. 回滚：`sudo systemctl disable --now arm-communication arm-gateway`；`sudo systemctl enable --now arm-motion`；确认设备独占释放；出现双主要立即停一方。
8. 收工：报告写 日志/，不写进本文件；更新 01 待办与 99 摘要。

## 5. 坑与验证判据

| 症状 | 判据 | 处理 |
|---|---|---|
| 四台一起大丢、AIMD 退到 0.2 | 双主同开 /dev/pcanusb32 | fuser；停一方；不绕过 flock |
| #3 只有约 30 Hz、丢 20%+ | 旧单总线/1 Hz 边界 5 连发；不是 #3 固有缺陷 | 双总线 + w0 后置/实际间隔硬卡；不特判 |
| #3 并到 32 丢 20–29% | 该 #3 单元/共享总线段；独占 33 时 0 丢 | #3 留 33；不要改框架特判 |
| #1 显示 -125.1°、越 ±91° 限位 | 多总线 parse 漏传 registry cfg；V3 原始角未除 gear | 已修为传 cfg；不改位置数据 |
| 电机换到另一条已打开总线后界面 3/4 | 总线集合不变，rescan 看不到 | 已加 2 s 静默重探测；5–7 s 自恢复 |
| 拔 USB-CAN 后 active 无数据 | 旧 node 异常后 spin | os._exit(1) |
| 界面红条「整臂锁定」 | 只读 node 的 mode=6 | 预期；不要点「复位整臂锁定」 |
| 0x80 回显但仍有保持力 / 失能后又被上力 | 回显只代表应答；0x81 未必回位置环；0x70 只做诊断 | 0x88 已删；先停止保持并确认停住再 0x80；V3 补 0xA4 保持帧；0x9A 关键驱动错误拦运动 |
| Jetson registry 与仓库/源码不一致 | 节点读部署副本 `~/ROS2/arm_ws/config/registry.json`；源码/仓库只是种子 | #2 E4 已批 299.99→**310.28**（93.76°）；不动零点 |

## 6. 日志与细节

- 日志索引：日志/索引.md；默认不读详情，先查索引再按节取。
- 10 分钟/2 小时/双总线/拔插：日志/2026-11_验收.md、2026-11_双总线.md。
- 诊断与靶场：Jetson_Orin_NX/tools/diag/README.md、runbook_field.md。
- IMU base 937.5 Hz：见 Jetson_Orin_NX/AGENTS.md §4.7/§5。

## 7. 维护规则

<!-- AGENTS-MAINTENANCE:BEGIN -->
- 只写当前事实、接口、边界、SOP、坑；过程、实测数字、排障流水放 日志/。
- 结论表每行独立标 状态/批准/证据/有效条件；表外不算事实；更新覆写行，争议/作废保留。
- 同一事实只定义一处；别处只写一句摘要+链接；不复制旧文。
- 本文件 ≤12 KB/180 行；完整规范见 AI间交流/AGENTS.md。
<!-- AGENTS-MAINTENANCE:END -->
