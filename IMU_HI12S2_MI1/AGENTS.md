# AGENTS.md — IMU 双端测量（HIPNUC HI12S2-MI1，AI 使用说明书）

> 最后更新：2026-11-16；体量：≤12 KB/180 行；人类说明见 README.md；细节见 日志/索引.md
> 本目录只负责器件、协议、坐标系、身份与标定；Jetson 上的起停/录制/导出/故障速查见 Jetson_Orin_NX/AGENTS.md 第 4 节第 7 条「IMU」与 §5 坑表。

## 0. 定位与边界

- 本模块管理两颗 HIPNUC HI12S2-MI1-000（muzzle 枪口端、base 基座端）的硬件事实、UART 0x91 协议、坐标系、身份和标定结论。
- 不定义 Jetson 服务编排、录制文件路径、ROS launch 细节；不定义后坐抑制控制策略或论文指标计算。
- S2 是 6DoF IMU/VRU，无磁力计；只用 6 轴，yaw 上电归零，输出相对航向。9 轴不是本型号能力。
- 实时高保真只走 UART 921600 + 0x91；CAN 路线已停用，只留资料。
- 结论表之外的不算既定事实；过程与实测数字在 日志/，不抄回正文。

## 1. 结论表

| 状态 | 结论 | 批准状态 | 证据（类型+句柄） | 有效条件 |
|---|---|---|---|---|
| 有效 | 两颗 HI12S2-MI1-000；muzzle 在臂末端，base 在 X8 基座侧。 | 用户批准 | Database/IMU/HI12系列规格书.pdf；2026-08-16 用户选型；旧文 §1 | 器件与装法不变 |
| 有效 | S2 为 6DoF，无磁力计；yaw 上电=0，只作相对航向。 | 用户批准 | 规格书型号表；2026-08-16 用户确认；旧文 §1/§2.3 | 6 轴模式 |
| 有效 | UART 0x91、921600 波特，实测 1000 fps 全量。 | 未批 | 30 min 与 2 h 数据；日志/2026-11_运行.md | CH340 与 termios 正确 |
| 有效 | CAN 路线 2026-11-06 停用，CANopen/J1939 只存档。 | 用户批准 | 旧文 §2.4；2026-11-06 用户定 | 不变更路线 |
| 有效 | 0x91 帧 82 B：5A A5 + len=76 + CRC16/XMODEM + 76 B payload。 | 未批 | 手册；SDK hipnuc_dec；旧文 §2.1 | 协议版本不变 |
| 有效 | 帧内 system_time 仅 ms、24 h 回绕；不能做帧级定序。 | 未批 | 手册；旧文 §2.1 | 无 UTC 对时 |
| 有效 | 0x91 角速度 deg/s；0x81/0x83 为 rad/s；6DoF 的 mag 字段无效。 | 未批 | 手册；旧文 §2.1 | 解析对应帧型 |
| 有效 | 传感器系 b 由外壳丝印定义；用户系用 URFR 三位码；ENU/NWU 切换会改欧拉序。 | 未批 | 手册；旧文 §2.2 | 按实际装法填码 |
| 有效 | pitch ±90° 附近欧拉奇异，姿态主量用四元数。 | 未批 | 手册；旧文 §2.2 | 大仰角场景 |
| 有效 | CH340 直插或经 HUB 均可用；旧「HUB 不兼容/必须直插」作废。 | 未批 | 30 min 双路 1000 fps；旧文 §2.7 | 线材与拓扑正常 |
| 有效 | 采集必须 lflag 全清（at[3]=0）；写 1 字节激活不是必需。 | 未批 | 2026-09-08 二分实验；日志/2026-11_运行.md | Linux tty 采集 |
| 有效 | 30 min 双路各 1,800,040 帧、1000 fps、sys_time 步长 1 ms。 | 未批 | ~/imu_probe/baseline/soak30m.json；旧文 §2.7 | 同拓扑同配置 |
| 有效 | 当前工作点 921600 + at[3]=0、30 min 双路各 1,800,040 帧：CRC 错 0。 | 用户批准 | 2026-11-16 用户答「后者」；soak30m.json | 当前采集配置 |
| 有效 | 2 h 静止：base 7,200,253 帧、muzzle 7,200,245 帧、1000.02 Hz、CRC 0。 | 未批 | ~/imu_data/20261108T063325Z_static2h_1108；日志/2026-11_标定.md | 同批次器件 |
| 有效 | CH340 满速收流后 close 可能死锁；恢复 hub-first、零 open、禁芯片级 reset。 | 未批 | ch340_recover.py；旧文 §2.7 | 概率性触发 |
| 有效 | 身份按 UUID；/dev/serial/by-id 不可用；角色在配置花名册，不在代码。 | 未批 | LOG VERSION；imu_roles.json；旧文 §2.7 | UUID 可读 |
| 有效 | base 已固定到 X8 定子侧；mount2 验证慢转 10 s 时 base 0.7~0.9 dps、muzzle 18~22 dps（3%~5%），确认不在转子侧。 | 用户批准 | 2026-11-07 mount2；2026-11-16 用户确认；旧文 §2.7/§5 | 装夹不变 |
| 有效 | imu_daemon 单线程 select、只 open 一次、64 B 记录快路径；2 h 1000.02 fps。 | 未批 | M2 验收；日志/2026-11_运行.md | 不用每路一线程 |
| 有效 | ROS：/imu/muzzle/data_raw、/imu/base/data_raw；200 Hz；另有 status 5 Hz。 | 未批 | M4 验收；旧文 §4 | imu_ros_node 运行 |
| 有效 | M3：两路电学/传输偏差 ≤0.5 ms；18–22 Hz 下软件同步足够，不装 SYNC_IN。 | 未批 | 130.37 s 敲击数据；旧文 §4 | 刚性同装、NCC≥0.8 |
| 有效 | P3：陀螺零偏约 1e-5 dps；2 h 原始积分漂移 0.042/0.012 °/h；角度增量噪声 1 s 1.4e-3~1.7e-3°。 | 未批 | 2 h 静止数据；日志/2026-11_标定.md | 同批次、ΔT≤2 ℃ |
| 有效 | P3 的 ADEV 低值不是器件 BI；不能把 0.01 °/h 当规格书写进论文。 | 未批 | 2 h 数据；旧文 §4 | 80 Hz 输出滤波下 |
| 有效 | 这两颗按「变化量」使用；绝对姿态/URFR 定案降级为非阻塞。 | 用户批准 | 2026-11-08 用户原话；旧文 §4 | 后坐抑制用途 |
| 有效 | 数据不实时回传 Windows；需要时人工从板上拷。 | 用户批准 | 旧文 §5；2026-11-07 用户定 | 实验流程不变 |
| 待定 | 枪口端 URFR 码与机械装法未定；等枪座结构。 | 未批 | 旧文 §5 | 结构定稿后 |

> 表里没有的不算既定事实；批准只认单项原话+日期；结果完成不等于用户验收。

## 2. 快速上手

~~~bash
# Jetson 上，先看设备与身份
ls /dev/ttyUSB*
imu_identify                      # 读 UUID/SN，核对 ~/.config/imu/imu_roles.json
# 起常驻采集与 ROS（具体 systemd/参数以 Jetson AGENTS 为准）
imu_daemon
ros2 launch imu_bringup imu.launch.py
ros2 topic hz /imu/muzzle/data_raw
~~~

- 先确认 USB 拓扑与线材，再怀疑 IMU；换口后刷新 ch340_recover.py --cache-topology。
- 采集进程常驻，不要反复 open/close；需要停时按 Jetson AGENTS 的顺序。
- 认不出的 UUID 只报 WARN、照常出数；不要因花名册缺项拒绝采集。
- 采集后先看 sys_time 步长与 CRC，再看帧率；只看帧数会漏掉静默丢帧。

## 3. 接口与数据

| 项 | 值 | 说明 |
|---|---|---|
| 器件 | HIPNUC HI12S2-MI1-000 ×2 | 6DoF，无磁力计 |
| 实时链路 | UART 921600，0x91 全量 | 82 B/帧，约 82 KB/s |
| 身份 | LOG VERSION 读 UUID/SN | UUID 随模块走，与 USB 口无关 |
| 角色 | muzzle / base / unassigned | 花名册 ~/.config/imu/imu_roles.json |
| Jetson 代码 | ROS2/arm_ws/src/imu_core、imu_hi12s2、imu_bringup | 单 workspace，不建第二个 ws |
| 记录 | 64 B 二进制记录 | daemon 快路径，一次 unpack |
| 配额 | IMU 侧 2 GB | 超限删最老非保护文件 |
| ROS | /imu/<role>/data_raw、/imu/<role>/status | Imu 消息 200 Hz；status 5 Hz |
| 时间戳 | t_rx_ns（CLOCK_MONOTONIC） | 不用帧内 system_time |

0x91 帧（小端）：

~~~text
5A A5 | len u16=76 | CRC16/XMODEM | payload 76 B
payload: tag 0x91 | main_status u16 | temp i8 | pressure f32 | system_time u32 ms
         acc f32*3 (G) | gyr f32*3 (deg/s) | mag f32*3 (6DoF 无效)
         roll/pitch/yaw f32*3 (deg) | quat f32*4 (WXYZ)
CRC 范围：帧头 2 + len 2 + payload；不含 CRC 自身
~~~

- 0x81/0x83 是 rad/s，和 0x91 差 57.3 倍；SDK 两套解析不要混用。
- system_time 只用于丢帧检测；帧级顺序用接收端单调时钟。
- URFR：三位码 ABC 表示用户 X/Y/Z 对准传感器哪个方向（0=+X…5=−Z），须满足右手系；装法定了按 24 表选码。
- ENU 默认、NWU 可切；切系后欧拉序变化，必须重认航向基准。

## 4. 操作 SOP

1. 装夹：base 装 X8 定子侧，绝不装转子；muzzle 按枪座结构。先机械定位，再按实际朝向填 URFR；小角度偏装没有任意角补偿，记固定偏置。
2. 上电/归零：6 轴 yaw 上电归零；跨场次比较时在静止状态用 CONFIG ATT RST，不要拿臂的位置控制当姿态基准。
3. 采集：确认 termios at[3]=0；只 open 一次，常驻收流；单线程 select + 64 B 记录快路径；不要每帧建对象。
4. 身份：imu_identify 读 UUID → 核对花名册 → 动臂判别只在换件/换口时做；未登记设备照常出数并 WARN。
5. ROS：imu_ros_node 只订阅 daemon 的控制 socket，不直接开串口；ros2 topic hz 应约 200 Hz。
6. 录制/导出：录制默认关闭、按需开；2 GB 配额只删最老非保护文件；导出与运行细节走 Jetson AGENTS。
7. 同步：软件时间戳；敲击相关分析必须同时报 NCC；NCC<0.8 的时差不可信，不据此上硬件同步线。
8. 标定：10 min/2 h 静止用 python3 -m imu_core.calib <会话目录> --json <out>；先垫平/给已知姿态才能分离加计零偏；BI 平台未拿到就不报。
9. 排障顺序：线材/插头 → termios → governor → 拓扑/恢复；不要一上来 reset 芯片。

## 5. 坑与验证判据

| 症状 | 判据 | 处理 |
|---|---|---|
| 配 1000 Hz 只有约 142 Hz | 波特率仍是 115200 | 改 921600；频率不是唯一开关 |
| 约 937 fps、sys_time 每 ~15 帧缺 1、CRC 0 | termios ECHO 残留或线材接触不良 | 先 at[3]=0，再查线与插头，最后看 governor |
| 满速收流后 open 永久挂起 | ch341 close 死锁 | hub-first reset 父 HUB；恢复工具零 open；禁芯片 reset |
| 节点在、open 成功、就是不回帧（内核无错误） | CH340 端点假死；重开 tty 无效 | daemon 连续 2 次「无新帧」后自动复位该 USB 端口（2026-11-17 补丁，`auto_usb_reset`）；无网络现场见 `Jetson_Orin_NX/tools/diag/runbook_imu_offline.md` |
| ttyUSB 编号/口全变 | 身份不能靠端口 | 按 UUID 花名册派角色；by-id 不可用 |
| 换 HUB 口后恢复链 reset 错对象 | 拓扑缓存过期 | ch340_recover.py --cache-topology |
| CRC 偶发错 | 当前工作点 921600/30 min 为 0；旧 460800/90 s 约 0.0081% 仅历史条件 | 当前按 0 记；旧条件不改；坏帧仍丢弃 |
| 6% 静默丢帧 | sys_time 每 16 帧缺 1、CRC 近 0 | 先查线材接触，再查主频；不能只看帧数 |
| pitch 接近 ±90° 姿态跳变 | 欧拉万向锁 | 用四元数；欧拉只做显示/慢变量 |
| 角速度大 57 倍 | 0x91 deg/s vs 0x81/0x83 rad/s | 按帧型换单位 |
| 绝对姿态/URFR 未定 | 用户用途是变化量 | 不阻塞采集；不要用臂摆位当参照 |
| ADEV 低得离谱 | 输出 80 Hz 滤波+融合，无 BI 平台 | 只报实测下界，不冒充器件 BI |
| 温度漂移想补 | 2 h 内 ΔT≤2 ℃，abs(r)≈0.03–0.15 | 不温补；更大温跨再测 |

## 6. 日志与细节

- 日志索引：日志/索引.md；默认不读详情，先查索引再按节取。
- 迁移与旧文去向：日志/2026-11_迁移.md；旧 AGENTS 原文：git show 681ec02:IMU_HI12S2_MI1/AGENTS.md。
- 运行/吞吐/身份/CH340：日志/2026-11_运行.md。
- P3 标定/同步/ROS：日志/2026-11_标定.md。
- Jetson 侧起停/录制/导出：Jetson_Orin_NX/AGENTS.md 的第 4 节第 7 条「IMU」与 §5 坑表。
- 人类说明：README.md；一手资料：Database/IMU/ 两本 PDF 与 CHCenter 日志。

## 7. 维护规则

<!-- AGENTS-MAINTENANCE:BEGIN -->
- 只写当前事实、接口、边界、SOP、坑；过程、实测数字、排障流水放 日志/。
- 结论表每行独立标 状态/批准/证据/有效条件；表外不算事实；更新覆写行，争议/作废保留。
- 同一事实只定义一处；别处只写一句摘要+链接；不复制旧文。
- 本文件 ≤12 KB/180 行；完整规范见 AI间交流/AGENTS.md。
<!-- AGENTS-MAINTENANCE:END -->
