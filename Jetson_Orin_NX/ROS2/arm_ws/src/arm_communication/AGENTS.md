# AGENTS.md — arm_communication（AI 使用说明书）

> 最后更新：2026-11-17；体量：≤12 KB/180 行；人类说明见 README.md；细节见 日志/索引.md
> 本包是 Jetson 内部「读取—计算—控制」循环的通信层；当前只读阶段，未接管电机写入。

## 0. 定位与边界

- 目标：不写死台数、型号、速率，换电机或增删电机只改配置与标定；Jetson 本地数据连续、时间戳准确；算法层可空；安全不因提速退化。
- 三层：can_bridge 纯 CAN 库/薄节点；arm_communication 总线主与循环；arm_controller 纯算法「step(快照,dt)→指令」。arm_protocol/tcp_gateway/arm_bringup 不动。
- 对外三个窄口：状态快照给算法、指令口收算法/遥控/界面、降频遥测给 tcp_gateway。界面、ToDesk、手柄、IMU、摄像头不进本包线程与锁。
- 当前只做第 1 段只读内核；第 2 段写帧/安全接管尚未实现。结论表外不算事实，过程进 日志/。

## 1. 结论表

| 状态 | 结论 | 批准状态 | 证据（类型+句柄） | 有效条件 |
|---|---|---|---|---|
| 有效 | 三层分工与「本包只做总线主、算法层为空」按 2026-11-14 用户定案执行。 | 用户批准 | 2026-11-14 用户六问；旧文 §二 | 架构不变 |
| 有效 | 只读内核只发 0x9A/0x9C/0x92；代码路径不得出现 0x80/0x81/0xA1 等写命令。 | 用户批准 | 2026-11-14 用户红线；旧文 §三 | 第 1 段 |
| 有效 | 不许写死 ID、型号、速率、帧间隔；参数只来自能力档案或自标定。 | 用户批准 | 2026-11-14 用户红线；旧文 §三 | 全部阶段 |
| 有效 | 不许给 #3 开特例；按通用框架处理。 | 用户批准 | 2026-11-14 用户红线；旧文 §三 | 全部阶段 |
| 有效 | 一次实验一个 session；原始帧落盘、解析值事后重算；总配额 5 GB，满 90% 覆盖最旧；.keep 永不自动删。 | 用户批准 | 2026-11-14 用户定；旧文 §三 | recorder 运行 |
| 作废 | 2026-11-15 单总线：10 min 未过（#3 约 30 Hz、0x9C 丢 21.8%）；2 h #3 丢 23.88%，其余三台无劣化。双总线已取代，详见 日志/2026-11_验收.md。 | 未批 | 旧文 §六 | 四台同总线 |
| 有效 | 安全演练：杀进程/注入掉线/拔 USB-CAN 11 s/#4 一键失能 0x80；0x81 四台 0.293 s、0x80 回显 1.312 ms。 | 未批 | 2026-11-15 演练 | 对应对象 |
| 待定 | 第 2 段「读→算→写」闭环未实现、写帧未上总线；command.py 仅离线测试，未接 runner。 | 未批 | 旧文 §六；旧文 §七 | 第 2 段开工后 |
| 有效 | 第二块 USB-CAN（`pcanusb33`）到位：60 s 四台 148–150 Hz、丢 ≤1.9%。 | 未批 | [双总线](日志/2026-11_双总线.md#证据) | 两块 PCAN |
| 有效 | 配置不存电机↔总线绑定（用户红线）：落位由 probe_ex 当场探测、assign() 均衡；总线增减自动重扫。 | 用户批准 | 2026-11-17 用户原话；router.py | 架构不变 |
| 有效 | 10 min 双总线验收通过（2026-11-17 19:21–19:31）：四台 0x92/0x9C 145.4 Hz、0x9A 36.8、每命令 0 丢；pcan 0 错、内核 CPU 49.7%。判据：0x9C/0x92 ≥100 Hz 且丢 ≤0.1%、0x9A ≤1%、无 100 ms 静默；「台间 ≤5%」作废。 | 未批 | 会话 `2026-11-17T19-21-22_accept_10min`；accept10.txt | 两块 PCAN |
| 有效 | 残丢根因＝1 Hz 边界 5 连发（w0 在 plan 前，前 5 槽过期补发；gap<0.5 ms 丢 36/49%）；设备底噪 0.025–0.07%，#3 无固有缺陷；2.0 ms 不是 bug（2.64 是同命令周期）。 | 未批 | P1 复算；15:01 session | 旧代码 |
| 有效 | 修复：w0 后置；按实际 last_tx 硬卡同台间隔、过期槽丢弃；`_wait_until` 忙等最后 0.5 ms；逐台 AIMD/EWMA；未回包计数；report close 前取快照。 | 未批 | multi/scheduler；26 pytest；10 min | 双总线 |
| 有效 | 物理拔插（19:36，只读）：拔 33 → Errno 19、#3 未落位、其余继续；插回 → #3 回 33；拔 32 → 1/2/4 未落位，插回 → 恢复。33 干净；32 丢包被误启 arm-motion 污染，不作性能结论。 | 未批 | /tmp/claude/hotplug.txt | 低势能 |
| 有效 | 开机 CH340 EIO/挂起：root oneshot `imu-hub-reset.service`（Before=imu-daemon）复位父 HUB 1-3.2；daemon 以 nvidia 无权 ioctl reset，只做超时 open+批量重试。19:35 手动复位后 1000.1/999.3 Hz。 | 未批 | journal；systemd/imu-hub-reset.service | 每次开机 |
| 有效 | `arm-communication.service` 用 `device:=auto`、与 arm-motion 互斥、未 enable；node 的 record/imu 可同时录制。新增 test_multi_router：盲发现+写白名单+跨窗无连发；26 项全过。 | 未批 | unit；pytest | 停旧栈后 |
| 有效 | can_bridge 已库化；device.py 用 flock + 扫 /proc/*/fd 挡第二主；旧栈在跑时直接报 pid。 | 未批 | 2026-11-15 设备独占闸；旧文 §六 | chardev |
| 有效 | node.py 发布 /arm/motor_states（四台×30 Hz）与 /arm/status（1 Hz）；复用 arm_controller。 | 未批 | 2026-11-15 60 s | node 运行 |
| 有效 | 录制格式 ARMREC01 + 版本；每条 22 B：u64 t_ns、u32 can_id、u8 dlc、u8 flags、8 B data；flags bit0=发送。 | 未批 | recorder.py；旧文 §四 | 格式版本不变 |
| 有效 | 自标定同命令间隔 #1 1.66/#2 2.64/#3 2.64/#4 1.42 ms；往返 1.44/2.86/2.87/1.29 ms。 | 未批 | 2026-11-15 真机 | 该次接线 |
| 有效 | 时间戳统一 monotonic_ns；驱动 dwTime 偏置每次驱动加载/重插都变，录制不引入驱动时钟。 | 未批 | dwtime_probe.py；旧文 §六 | 驱动版本不变 |
| 有效 | 黑匣子默认 300 s/段、40 MB 滚动；arm_session 支持 list/keep/quota/prune，_ 开头目录不列不删。 | 未批 | 2026-11-15 真机；旧文 §六 | 默认参数 |
| 有效 | 回滚 = systemctl start arm-motion；chardev 不互斥，起新栈前 fuser 必须为空。 | 未批 | 2026-11-15 双主事故 | 回滚路径 |
| 有效 | 口径纪律：采样率≠闭环频率；295 Hz 是三种查询合计；闭环未实测，禁止把推算写成实测。 | 未批 | 旧文 §七；2026-11-15 报告 | 写报告/论文时 |

> 表里没有的不算既定事实；批准只认单项原话+日期；结果完成不等于用户验收。

## 2. 快速上手

~~~bash
# Jetson 上，先确认没有旧栈/第二主
systemctl is-active arm-motion   # 应 inactive
fuser /dev/pcanusb32 /dev/pcanusb33  # 应为空
# 离线自测
cd ~/ROS2/arm_ws/src/arm_communication && ./test/run_all.sh
# 只读内核（不写总线）
python3 -m arm_communication.multi --help
# 10 分钟验收（会停旧栈、trap 起回）
Jetson_Orin_NX/tools/diag/acceptance_10min.sh
~~~

- 先跑离线测试，再碰真机；真机前确认机械臂处于安全姿态、有人扶/急停可用。
- 不要手工起第二份 node/runner；device.py 的独占闸会报错，不要绕过。
- 当前不要发 0x80/0x81/0xA1 等写帧；只读内核只发查询。

## 3. 接口与数据

| 模块 | 职责 | 关键约束 |
|---|---|---|
| capability.py | 能力档案（命令字、目标频率、最小间隔、往返时延） | 调度只认档案 |
| scheduler.py | 交错时间表、逐台 AIMD/EWMA、Slot.round | 同台间隔 ≥ min_self_gap_ms；一轮=每台每条命令各一次 |
| state_cache.py | 值+接收时刻+来源命令；snapshot 冻结 | 时钟 monotonic_ns |
| command.py | 优先级（安全<算法<遥控）+时限+一台一条+闩锁 | 不含命令字；闩锁拒绝非停止帧；当前仅离线 |
| device.py | chardev 收发 + 时间戳 + 独占闸 | 只做 I/O；Linux import 延迟到 open |
| bus.py | 总线池：扫描 /dev/pcan*、热插拔重扫、多路 select 收发 | 路径不写死；发送失败即摘除该总线 |
| router.py | probe_ex() 盲扫 1–32 + 帧形校验；assign() 均衡 | 配置不存绑定；写帧只认 registry |
| multi.py | 多总线只读内核；逐台 AIMD/EWMA；盲发现只读 | 只发查询；总帧率上限；单电机独占免窗口 |
| recorder.py | 22 B/条原始帧 + session.json + 配额 | 写盘线程与总线解耦；队列满丢帧计数，不反压 |
| imu_link.py | IMU 两路挂进同一 session | 走 imu-daemon ctl.sock；失败只告警，不阻断电机 |
| session_tool.py | arm_session list/keep/quota/prune | 与 recorder 共用 .keep+90% 规则 |
| runner.py | 第 1 段只读测量内核 | 只发查询；逐窗统计；可落盘 |
| node.py | ROS 只读节点 | /arm/motor_states 四台×30 Hz；/arm/status 1 Hz |

- 记录：ARMREC01 + u32 版本；每条 u64 t_ns | u32 can_id | u8 dlc | u8 flags | 8s data；flags bit0=发送。
- 传输：can_bridge/pcan_chardev.py 是纯库；bridge_node.py 是薄节点；同进程只允许一个设备持有者。
- 自标定：arm_calibrate --registry ... --profile ...；--dry-run 只读；profile 写入前复测过滤后的版本。
- session 目录：<session>/motors.bin、session.json、report.json、imu/<ts>_imu/；_blackbox 为滚动环。

## 4. 操作 SOP

1. 准备：确认安全姿态/支撑；systemctl stop arm-motion；fuser /dev/pcanusb32 /dev/pcanusb33 为空；记录配置。
2. 离线：./test/run_all.sh 全绿；确认没有改协议解析和调度语义。
3. 只读：起 node.py 或 runner.py，只发 0x92/0x9C/0x9A；看 /arm/motor_states、/arm/status、/proc/pcan 错误。
4. 录制：需要原始数据时加 --record 和 --imu；一次实验一个 session；5 GB 配额；重要会话 arm_session keep。
5. 验收：acceptance_10min.sh 跑 10 分钟；0x9C/0x92 ≥100 Hz 且丢 ≤0.1%、0x9A ≤1%、无 100 ms 静默、CPU<70%、pcan 无新错；<2 min 只作冒烟。
6. 安全演练：0x81 停止保持、0x80 失能只按已批准对象和姿势做；拔线/杀进程后确认 systemd 自动重启。
7. 回滚：systemctl start arm-motion；确认新栈已退出、设备独占已释放；出现双主要立即停一方。
8. 收工：报告写 日志/，不写进本文件；更新 01 待办与 99 摘要。

## 5. 坑与验证判据

| 症状 | 判据 | 处理 |
|---|---|---|
| 四台一起大丢、AIMD 退到 0.2 | 两个主同时开 /dev/pcanusb32 | fuser /dev/pcanusb32；停一方；不要绕过 flock |
| #3 只有约 30 Hz、丢 20%+ | 旧单总线/1 Hz 边界 5 连发；不是 #3 固有缺陷 | 双总线 + w0 后置/实际间隔硬卡；不特判 |
| 0x80 后仍收到 0x81 主动保持 | 0x81 是停下并保持，不是掉力 | 失能要等回显；高势能轴先扶住 |
| 拔 USB-CAN 后服务 active 但无数据 | 旧 node 异常后继续 spin | 已改 os._exit(1) + Restart=on-failure + StartLimitIntervalSec=0 |
| 10 分钟窗口前 2 分钟数据差 | 启动爬升 | <2 min 只作冒烟；正式验收看 10 min |
| 曲线首帧角度很大 | 首帧 angle_src=2 偏大值 | 画曲线按 angle_src==1 过滤 |
| 2h 后 IMU base 变 937.5 Hz | daemon 长时间运行后出现；重启 daemon 恢复 1000 | 属 IMU/Jetson 边界；按 Jetson AGENTS 处理，不在本包改 |
| 2h 长稳中途旧栈被拉起 | 遗留脚本的收尾命令 | 起新栈前清 tmux/脚本；看门狗与 systemd 只认一个主 |
| 10min 报告 CPU 缺失 | 脚本版本/采样未开 | 用新 acceptance 脚本；CPU<70% 才算达标 |

## 6. 日志与细节

- 日志索引：日志/索引.md；默认不读详情，先查索引再按节取。
- 旧文：git show ec53fc9:Jetson_Orin_NX/ROS2/arm_ws/src/arm_communication/AGENTS.md；迁移见 日志/2026-11_迁移.md。
- 10 分钟/2 小时/演练数据：日志/2026-11_验收.md、2026-11_双总线.md。
- 诊断与靶场：Jetson_Orin_NX/tools/diag/README.md、runbook_field.md。
- IMU base 937.5 Hz：见 Jetson_Orin_NX/AGENTS.md §4.7 与 §5；本包只引用。
- 人类说明：README.md；一手协议：Database/电机/。

## 7. 维护规则

<!-- AGENTS-MAINTENANCE:BEGIN -->
- 只写当前事实、接口、边界、SOP、坑；过程、实测数字、排障流水放 日志/。
- 结论表每行独立标 状态/批准/证据/有效条件；表外不算事实；更新覆写行，争议/作废保留。
- 同一事实只定义一处；别处只写一句摘要+链接；不复制旧文。
- 本文件 ≤12 KB/180 行；完整规范见 AI间交流/AGENTS.md。
<!-- AGENTS-MAINTENANCE:END -->
