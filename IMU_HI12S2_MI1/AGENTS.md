# AGENTS.md — IMU 双端测量（HIPNUC HI12S2，AI 对接文档）

> 🤖 AI 对接文档（后续 AI 开发自动读取）；人类使用说明见同目录 `README.md`。一手资料：`Database\IMU\HI12系列指令与编程手册.pdf`（65 页）＋`HI12系列规格书.pdf`（30 页）＋`CHCenter_上位机\`（log 也在）；跨模块结论见 `AI间交流\情报\03_通信与IMU.md`。⚠️ 两本 PDF 中文为内嵌字体子集，**pdftotext 中文乱码，须 pypdf 提取到 UTF-8**（临时脚本曾放 /tmp/claude，已删）。

## 1. 工程定位与目录

- 任务：双端 IMU 测量链 = HIPNUC 精浦 HI12S2-MI1-000 ×2（枪口端＋基座端），服务论文「后坐扰动抑制」——枪口角/角速度测量 + Jetson 统一时间戳测量链（论文侧叫「测量链 P3」，通过门＝同一事件多通道可靠关联、可复现）。
- 硬件事实：**S2 型号 = IMU/VRU，无磁力计**（规格书型号表实锤；S3 才有磁力计/AHRS）。只能用 6 轴模式：yaw 上电归零、相对航向。这不可惜——手册明示室内/机器人/电机磁场环境慎用 9 轴，本场景全是电机，6DoF 选型正确（2026-08-16 用户确认）。
- 接口：UART（0x91 二进制，**921600 波特实测 1kHz 全量达成**）＋ CAN（CANopen/J1939；**路线停用，2026-11-06 用户定，只留资料**）＋ 外部 SYNC 触发（800µs）。
- 外设状态（2026-11-07）：**M0–M5 全部完成**——双路 1000 fps 常态化采集、身份按 UUID、录制/配额/导出、ROS 2 两话题 200 Hz、交接文档齐备；IMU 只走 UART（CAN 路线停用）。**未做**：P3 标定与坐标系定案、数据回传 Windows。
- 部署形态：双 CH340（第三方 USB-TTL，非官方 CP2104）直插或经 HUB 均可；按 UUID 派角色（见 2.7）。
- 工具（2026-11-06 起）：`imu_identify`（认设备/派岗位/写花名册）、`motion_probe`（分秒运动统计，现场核验用）——都在 `imu_hi12s2` 包里，见包 README。
- 驱动代码（2026-11-06 起）：`Jetson_Orin_NX\ROS2\arm_ws\src\imu_core`（厂商无关：身份/花名册/时间戳契约/质量位/驱动抽象）＋ `imu_hi12s2`（本型号：串口/0x91/配置/UUID 识别 CLI `imu_identify`）。**单 workspace，不建第二个 ws**；用法见两包 README。

```
IMU_HI12S2_MI1\
├── README.md          # 人类说明书(本文档同目录)
├── AGENTS.md          # 本文件（AI 对接）
├── config\            # 花名册模板 imu_roles.json（UUID→岗位），部署到 ~/.config/imu/
├── HI12_SDK\          # 官方 SDK（开源，GitHub hipnuc/products）
│   ├── drivers\       #   解码库：hipnuc_dec(0x91/0x81/0x83)、canopen_parser、hipnuc_j1939_parser
│   ├── examples\C\          #   串口 Linux CLI：hihost
│   ├── examples\CAN\linux\  #   CAN Linux CLI：canhost（主线 J1939，硬件时间戳+JSONL 落盘）
│   ├── examples\CAN\dbc\    #   CANopen.dbc / J1939.dbc + ini（分析仪可直接导入）
│   └── usb_uart_drivers\    #   CP210x 驱动（win/linux）——官方评估用 CP2104，非 CH340
└── tools\
    ├── baseline\      #   ch340_recover.py（hub-first 恢复）/ baseline_run.py（30 s 健康长测）/ hi12_link.py
    ├── ttydiag.py     #   串口底层诊断（应急，它会独占串口）
    ├── imu_dt.py      #   帧到达间隔分析器（stdlib，验证 921600 收流完整性/丢帧形态）
    └── uart_recorder\ #   Windows 采集器 + 分析器（09-03 基线用）
```

## 2. 协议与关键结论（已查证，勿再推翻）

### 2.1 0x91 帧（UART 主力，float 无损）
- 总 82B：`5A A5` ＋ len u16 小端(=76) ＋ CRC16 ＋ payload 76B；**CRC-16/XMODEM**（0x1021、初值 0、无反转），范围＝帧头2＋长度2＋数据域（不含 CRC 自身）。
- payload（全小端，float IEEE-754，**勿把 payload 强转 C 结构体**）：tag 0x91 / main_status u16 / temperature i8 ℃ / air_pressure f32 Pa / **system_time u32 ms** / acc_b f32×3 **G** / gyr_b f32×3 **deg/s** / mag_b f32×3 μT（**6DoF 版无效数据**）/ roll·pitch·yaw f32 deg / quat f32×4 WXYZ。
- ⚠️ 单位：0x91 角速度 deg/s；0x81/0x83（INS）帧是 rad/s——差 57.3 倍，SDK 两套勿混。
- **system_time 只有 ms 级**：未 UTC 对时＝上电单调计数、24h 回绕（0~86,399,999）。1kHz 下粒度＝帧周期，**只够丢帧检测，帧级定序必须靠接收端时钟**（测量链统一时间戳不能依赖帧内时标）。

### 2.2 坐标系与轴（可配置体系，不是死的）
- 传感器系 b：X/Y/Z 印在外壳/PCB 丝印＝**唯一物理基准**；acc/gyr/mag 原始量在此系。
- 用户坐标系：`CONFIG IMU URFR <CODE>` 声明安装方向——三位码 ABC＝用户 X/Y/Z 轴分别对准传感器的哪个方向（0=+X 1=−X 2=+Y 3=−Y 4=+Z 5=−Z，须满足右手系 X×Y=Z）；24 种常用安装位（024 默认水平＝与传感器系一致 / 205 前向 / 304 前向 Y 左 / 240 立装 X 上…），支持自定义。**装法定死后按表选码，输出即归一化到「右-前-上」，不用迁就传感器轴**。
- 世界系：ENU（默认）/NWU，`CONFIG IMU COORD` 切；**欧拉旋转序随坐标系变**：ENU=312、NWU=321（roll/pitch 绕的轴会互换）。切系后必须重认航向基准。
- 姿态校准：`CONFIG ATT RST`（航向复位/相对零点/自动校平，须静止）；各轴输出方向可独立反向。
- 欧拉量程：roll ±180°、pitch ±90°、yaw ±180°。**pitch ±90° 万向锁奇异 → 枪口朝天/大仰角场景姿态核心量用四元数**。

### 2.3 yaw 语义（跨协议坑，混用必须归一）
- HI91/CANopen：±180°，逆时针为正（ENU）。
- J1939 YAW 报文：前 4B **0~360° 顺时针为正**；后 4B ±180° 逆时针为正。
- 6 轴 VRU：yaw 上电＝0（无磁力计无绝对航向）；对瞬态扰动测量（毫秒级相对角）无影响，甚至省了绝对基准问题。

### 2.4 CAN 模式（路线已停用，仅存档）

> **2026-11-06 用户定：IMU 不走 CAN；以下 CANopen/J1939 资料只作存档，勿再按它做实时预算。**
- CANopen（node ID 默认 8，帧 ID＝0x180+n…0x780+n）：TPDO1 加计（0.001g）/ TPDO2 陀螺（**0.1°/s，int16 上限 ±3276.7°/s < 本体 ±4000°/s，大角速度会溢出**）/ TPDO3 欧拉（0.01°）/ TPDO4 四元数（0.0001）/ TPDO6 气压 / TPDO7 倾角。**每周期 4~6 帧**。
- J1939（canhost 主线）：主机 SA 0x55 周期发请求（0xff34 加计/0xff37 角速度/0xff3d 横滚俯仰/0xff41 航向/0xff46 四元数），设备应答——请求+应答，总线开销翻倍。
- **帧预算定论（存档）：双 IMU 1kHz 全量走 CAN 物理不可行**——CANopen ≈8k 帧/s、J1939 更甚，均超 CAN 1M 上限 ~7400/s；**1kHz 高保真唯一通道 = UART 921600 的 0x91 全量帧（已实测达成）**。CAN 路线已停用，不再做对照实验。
- canhost 已内置可复用：SocketCAN 硬件时间戳（SO_TIMESTAMPING_RAW_HARDWARE）、`stream record -o xx.jsonl` 落盘、`config reg` 读写、`firmware update`、`trigger sync`——**Jetson 侧先复用，不造轮子**。

### 2.5 UART 波特率实测（2026-09-03，CHCenter 1.7.8.14）
- 115200→~142Hz；**460800→~500Hz；921600→~1000Hz**（0x91 全量 82B/帧 ≈ 82KB/s，921600 有效 92KB/s，占用 ≈89%）。
- 心智模型：波特率＝水管粗细，输出频率＝水龙头开度，实际流量＝min——配 1000Hz 必须 921600，只配频率不拉波特率永远 ~142Hz。
- ⚠️ 89% 占用下 USB 桥丢字节风险↑（实数 CRC 错率约 0.008%，管线校验丢弃即可，见 §3）。

### 2.6 配置手段
- 首次配置：Windows CHCenter（USB/UART，支持固件更新、波特率/频率/URFR/协议烧写，配置存 IMU flash 掉电保存）；CLI 侧：canhost `config reg`（J1939 寄存器）+ ASCII CONFIG 命令。改波特率后 CHCenter 连接侧要同步选新值；连不上就断电重启＋自动识别波特率，出厂默认 115200 总能回。
- CHCenter 2026-09-03 已升 1.7.8.14；运行 log 在 `Database\IMU\CHCenter_上位机\log\`（排查利器，纯文本）。

### 2.7 Jetson 侧 USB 收流定论（2026-11-06 现行，写码必读）

- **部署形态（2026-11-06 覆写）**：CH340 直插或经 HUB **均可用**（新旧 HUB 均通过；30 min 长测 1000 fps×2）；实测拓扑 usb1 → 1-3(Realtek) → 1-3.3(Genesys) → 1-3.3.1/1-3.3.2(CH340)。板载 port4 有间歇枚举失败/modem -110 半死史，避用。**旧「华升 HUB 不兼容」「CH340 必须直插」作废。**
- **⚠️⚠️ 丢帧真根因 = termios lflag ECHO 残留（2026-09-08 实锤，推翻 09-06「写激活」定论）**：Linux tty 默认 c_lflag 含 ECHO，`os.open` 后若只做部分清除（原 imu_dt.py 写法 `&= ~(ECHONL|ICANON|ISIG|IEXTEN)`，**漏清 ECHO/ECHOE/ECHOK**），n_tty 会把每个输入字节回显到 TX 方向——921600 收流已占 USB 全速 ~89% 带宽，加回显必然周期溢出：**933fps、每 ~15ms 缺整帧、dt 空洞 2ms、CRC 0**（与 09-06 观测形态完全一致）。配置二分实证：V1 部分清除=935fps 丢帧；V2 补清 ECHO 组=999.5fps；lflag 全清=1000.0fps。**采集侧标准配置：`at[3] = 0`（lflag 全清）——open 即满速，无需任何写激活**。09-06「写 1 字节激活、拔插/重启复发、三次可复现」为治标偏方，今证非必需，勿再依赖。
- **ch341 满速收流后 close 死锁（概率性，非必现）**：921600 满速收流 ≥30s 后 close，ch341 可能进死锁，后续 open 永久挂起（60s+ 不返回、无 dmesg、USB 层疑似存活但 UART 控制通道不响应）。**恢复链（hub-first、零 open）**：L1 现有 tty 的 sysfs 祖先 HUB 由深到浅 reset → L2 拓扑缓存里的 HUB → L3 现场兜底（子设备全 CH340 且非空的 HUB）→ L4 authorized 软重置（默认关）→ L5 人工。**禁止 reset CH340 芯片本身**；**恢复工具必须零 open**（open 验证会把刚救回的口再次打死）。采集栈应常驻收流、避免频繁 close；健康期写 ~/imu_probe/topology.json。工具 tools/baseline/ch340_recover.py。
- **常驻采集栈（M2，2026-11-06 验收）**：`imu_daemon` 单进程、**select 单线程**读两路（不要每路一个线程）、数据面走 `driver.read_records()` 快路径（一次 `struct.unpack` 直接出 64 B 记录）、**只 open 一次不 close**；控制走 Unix socket（`imu_ctl`）。实测 2 h：双路各 7,209,6xx 帧、**1000.02 fps**、`sys_time` 零跳变、CRC 0、reconnects 0、880 MiB。旧版「每路一线程 + 每帧建对象」掉到 937 fps，见 §3 坑表。
- **统一基线（2026-11-06，30 min）**：双路各 1,800,040 帧、**1000 fps**、CRC 0、sys_time 步长恒 1 ms；JSON 在 ~/imu_probe/baseline/soak30m.json。原 30 s 的 999.9/1000.0 不再区分，统一按 1000 fps 记。
- **身份（2026-11-06）**：查询 LOG VERSION 回 PNAME/BUILD/UUID/SN/APP_VER/BL_VER；UUID 随模块走、与 USB 口无关；/dev/serial/by-id 不可用（两颗 CH340 的 ID_SERIAL 相同），by-path 随插口变 → 采集按 UUID 派角色，花名册放配置；认不出的设备照样出数据、只报 WARN，绝不拒跑。
  - **本项目绑定（2026-11-06，⚠️ 装机前「临时判定」，未定案）**：`243173AE3CCD8701`＝muzzle（现在装在臂上，SN 12162630500043）、`24B4EB573C480701`＝base（现在悬空，**尚未装到 X8 定子侧**）。依据是用户拔掉悬空那颗后线上只剩 `243173AE` 这一物理事实，不是算法。**base 装到 X8 后必须复验再定案**（见下条判别方法），因为现在的判定条件（一颗悬空、线短）届时不再成立。花名册入库副本 `config\imu_roles.json`，部署路径 `~/.config/imu/imu_roles.json`。
  - **插拔验证（2026-11-06）**：用户把 HUB 从 `1-3.3` 换到 `1-3.2` 并把两颗 IMU 对调——`ttyUSB` 编号与 USB 口全变，UUID→岗位仍正确解析（按更正后映射：`1-3.2.1`＝`243173AE…`＝muzzle、`1-3.2.2`＝`24B4EB…`＝base）。**编号与端口都不参与身份**，这条闭环。
  - ⚠️ **HUB 换口后必须刷新拓扑缓存**（`ch340_recover.py --cache-topology`），否则恢复链 L2 会去 reset 已经不存在的旧 HUB（本次已刷新为 `1-3.2`/`1-3`）。
- 检查工具（均 stdlib，**2026-09-08 v2 同步修复**：len==0x4C 校验+逐字节滑动滤伪同步+坏帧分型；v1 曾把 payload 伪 `5A A5` 误当帧头致坏帧误报/跳帧吃真帧）：①`tools/imu_dt.py` 帧间隔分析（内置 lflag 全清修复，无需手动激活）；②`tools/imu_verify.py` 严格 payload 验证（坏帧分型 len错/crc错、sys_time 跳变 Δ>1ms 全记、静止基线统计——**真丢帧判据以 IMU 侧 system_time 为准，dt 空洞只作参考**）；Jetson 临时脚本跑完即删（/tmp/claude 重启清空）。

## 3. 已知坑 / 未解问题

| 坑/问题 | 记忆点 |
|---|---|
| ch341 丢帧真根因 = termios ECHO 残留（2026-09-08 实锤修正） | 漏清 lflag ECHO 组→n_tty 回显占 USB 带宽→921600 每 ~15ms 丢整帧（933fps）；**配置 `at[3]=0` 即 open 满速**。09-06「写激活」定论已废 |
| ch341 满速收流后 close 死锁（概率性） | ≥30s 满速收流 close → open 永久挂起；恢复=hub-first reset 父 HUB（L1–L5）、禁 reset 芯片、工具零 open；采集栈须常驻 |
| 设备身份（2026-11-06） | 按 UUID 派角色（LOG VERSION 读 UUID）；/dev/serial/by-id 不可用；认不出只 WARN 不拒跑 |
| **6% 静默丢帧＝线材接触不良（2026-11-06 23:45 定案，推翻 23:35 的主频说法）** | 现象：`sys_time` 每 16 帧缺 1、CRC 接近 0、采集侧看不出来，帧率 937 fps。23:35 一度归因于 schedutil 低主频；23:45 用户发现 USB-TTL 线被拉扯、接触不良，插紧后同样 governor=performance 下 62 s 双路各 62,077 帧、1000.05/1000.09 fps、sys_time 零 gap → **直接原因是线材接触不良**，主频只是未复现的次要嫌疑。排查顺序：先查线与插头，再看主频 |
| **调频策略会改变吞吐**（2026-11-06，M3 期间实测，已降级为嫌疑） | `schedutil` 把 CPU 压到 1.19 GHz 时，双路采集**静默掉到 937 fps**（`sys_time` 每 16 帧缺 1、CRC 全 0）；`performance`（1.5 GHz）下恢复 **1001 fps**。裸读探针（不做解析）在两种主频下都是 999.8 fps → 瓶颈是每帧 Python 开销吃满可用主频。**跑实验前先确认 governor=performance**，daemon 启动会 WARN |
| **每帧建对象会丢帧**（2026-11-06，M2 第一版） | 每路一线程 + 每帧建 dict/dataclass 时实测掉到 **937 fps**、`sys_time` 每 ~15 帧缺一帧（CRC 全 0，采集侧看不出来）。**判据**：拿设备自己的 `system_time` 步长对账，不能只看帧数。**修法**：单线程 select 循环 + `read_records()` 快路径（一次 unpack 直接出 64 B 记录），恢复 1000.02 fps |
| **身份判据：幅度不能用**（2026-11-06 判反过一次） | 「谁动得大谁是末端」是错的：base 若悬空、线又短，被抓着甩起来的自由体摆幅远大于受臂约束的那颗。实测曾以 35.95 vs 11.33 dps（单秒 403×）把 base 判成末端。**正确做法**：分两阶段激励（只动末端 6 s ／ 停 3 s ／ 只动基座 6 s）互相对照，或直接看物理位置。**装机前的判别只能算临时法子**——base 一旦固定到 X8 定子侧，原来的“悬空自由体”条件消失，必须重新验一次 |
| CH340 / HUB（2026-11-06 覆写） | 直插或经 HUB 均可（新旧 HUB 均通过 30 min 双路 1000 fps）；旧「HUB 不兼容/必须直插」作废；板载 port4 间歇坏避用 |
| 配 1000Hz 实测 ~142Hz | 波特率没拉高——921600 才行，不是 IMU 坏（2026-09-03 已解决） |
| ch checksum error（**已定案，勿再追**） | 实测为 **IMU 串口流真实 CRC 错**（独立脚本绕过 CHCenter 证实）：460800 下 90s 共 4 帧错、错率 0.0081%、约每 20s 一次，与波特率无关（921600 同量级）。**2026-09-03 用户拍板：错率太低不追根因，管线加 CRC 校验坏帧丢弃兜底**（recorder.py 已实现）；换线可试但非必须。**2026-11-06 复测：921600、termios 修正后 30 min／每路 180 万帧，CRC 坏帧 0**——两次测量条件不同（460800/90 s vs 921600/30 min），**并列待裁决**，裁决办法＝现用脚本在 460800 跑 90 s |
| PDF 中文提取 | pdftotext 乱码（字体子集无 ToUnicode 映射）→ pypdf 提取写 UTF-8 |
| 万向锁 | pitch ±90° 奇异；武器臂大仰角场景姿态量用四元数 |
| gyr 单位 | 0x91 deg/s vs 0x81/0x83 rad/s（57.3 倍） |
| CANopen 陀螺溢出 | int16×0.1°/s 上限 3276.7°/s；大角速度需求走 UART float |
| yaw 跨协议 | CANopen ±180° 逆时针正 vs J1939 0~360° 顺时针正——混用必归一（枪口 UART＋基座 CAN 方案必踩） |
| ms 时间戳粒度 | 帧内 system_time 只够丢帧检测；帧级定序靠接收端时钟 |

## 4. 开发路线与测试

四层（对论文侧「测量链 P3」）：P1 驱动解析（读出正确数据）→ P2 同步与时间戳（核心难点）→ P3 标定与基线（静噪/Allan/零偏/坐标系标定文件）→ P4 落盘与呈现（原始只读保存＋元数据＋可回放；交互界面 V1.0 设备面板 SIDEBAR_MODULES/DEVICE_TABS 已预留 IMU 占位）。

- 当前阶段：四层路线的 **P1（驱动解析）完成**；工程实施 **M0–M5 全部完成（2026-11-07）**——M1 四类插拔场景、M2 常驻采集 2 h、M3 双路同步定案（电学偏差 ≤0.5 ms，不上硬件同步线）、M4 ROS 200 Hz、M5 交接文档（见本节末尾）。四层里 **P2 时间戳同步已随 M3 完成**；**P3 标定与坐标系定案仍未做**（等静态基线＋装夹姿态数据）。CAN 路线停用。
- 开发模式（2026-09-03 共识方向）：**代码源 Windows（git 唯一根）→ 同步到 Jetson 跑**（Remote-SSH 既定工作流；can0 已 1Mbps 开机自启）；UART/CHCenter 是 Windows 评估通道。Jetson 上临时文件放 /tmp/claude/ 用完即删。**传文件细节（2026-09-08 补）：/tmp/claude root 属主+重启即清空（含目录）——scp 到 ~/ 中转再 `echo "1" | sudo -S mv`，勿直传；重启后先 `sudo mkdir -p /tmp/claude`；sudo 一律 -S 喂密码勿裸 sudo**。
- 协作姿势：用户当实验员、AI 远程读数据；CHCenter 界面操作让用户截图 → vision.js 识图再指导。
- 数据面方向性理解（**待用户确认，未定案**）：枪口端＝欧拉/四元数＋陀螺 1kHz 高保真（论文指标：枪口角误差/角速度峰值/恢复时间）；基座端＝陀螺为主（yaw 扰动前馈）；加计配角（后坐力激励校核/动量法）；欧拉与四元数冗余，可省一路换帧预算。

### 实施计划 M0–M5（2026-11-06 用户批准）

> **编号说明**：本节是**工程实施**排期，用 **M（里程碑）** 编号，避免与上面「P1–P4 四层路线」和 §5 待办里的 P2/P3 撞名。四层路线继续用于对齐论文「测量链 P3」的说法，两者是「为什么做」与「按什么顺序做」的关系。

| 里程碑 | 内容 | 验收 |
|---|---|---|
| **M0** 基线固化 | 把一次性验证变成可重跑脚本（`tools\baseline\`） | 双路 30 min：≥999.5 fps、`sys_time` 步长全 1 ms、CRC 0 —— **已完成（2026-11-06）** |
| **M1** 抽象层与身份 | `imu_core`（厂商无关：身份/花名册/时间戳/缓冲/落盘/发布）＋ `imu_hi12s2`（串口、0x91、配置、恢复）＋ 动臂判别 | 换插口／换插拔顺序／单插／全拔重插，角色全对；未登记设备照样出数、只报 WARN  —— **已完成（2026-11-06）** |
| **M2** 采集与持久化 | 常驻采集、内存环形缓冲 60 s、按需录制、2 GB 配额、导出 | 2 h 录制不掉帧；配额只删最老非保护文件；导出可独立回放校验 —— **已完成（2026-11-06）** |
| **M3** 双路同步与质量门 | 两路相对漂移实测；质量标志（饱和位/静止位） | 给出相对漂移数字，判是否需硬件同步线  —— **已完成（2026-11-07）** |
| **M4** ROS 接口 | 驱动包 `imu_hi12s2` 落 `~/ROS2/arm_ws`（**单 workspace，不新建 imu_ws**） | `ros2 topic hz` 稳定；录制全速、发布可降频（默认 200 Hz）—— **已完成（2026-11-07）** |
| **M5** 交接文档 | 本文件＋README 补全到「别人照文档能独立跑」 | 新对话照着能起、能查故障  —— **已完成（2026-11-07）** |

**四项架构决策（2026-11-06 用户定）**

1. **换厂家要能换**：厂商无关逻辑全部放 `imu_core`，换 IMU 只新增一个 `imu_<型号>` 驱动包，核心不改。没有硬件唯一 ID 的厂家降级为「按 USB 物理端口记名＝弱身份」＋ 现场动臂判别，日志明写弱身份。
2. **一个 workspace**：所有 Jetson ROS 代码都在 `~/ROS2/arm_ws`，**不建第二个 ws**。
3. **身份四层**：名字（UUID）→ 岗位（role: muzzle / base / unassigned）→ 花名册（imu_roles.yaml）→ 现场核验（动臂判别）。**绑定关系在配置文件里，不在代码里**；UUID 是模块出厂只读编号，换件只需改配置。
4. **存储分两种场景**：实时采集（做控制解算）用完即弃、不落盘；实验录制按需采、**默认关闭**，IMU 侧 2 GB 配额、超限删最老非保护文件，跨子系统总配额只留接口不实现。

**明确不做**：标定与坐标系定案、实验方案与判据、前端 UI 与实时曲线、控制环实时性保证、GO2 lowstate、CAN 通路、跨子系统配额管理器。

### M4 ROS 接口（2026-11-07 验收通过）
- **架构**：串口由 `imu_daemon` 独占；`imu_ros_node` 只是 daemon 控制 socket 的**订阅者**（`{"cmd":"subscribe"}` 之后该连接变成二进制流：每帧 1 字节角色号 0=muzzle/1=base + 64 B 记录）。**节点不开串口**，录制与发布看同一份数据。
- **话题**：`/imu/muzzle/data_raw`、`/imu/base/data_raw`，`sensor_msgs/msg/Imu`；frame_id `imu_muzzle_link` / `imu_base_link`。
- **实测**：`ros2 topic hz` 稳定 **200.03~200.15 Hz**（min 0.004 / max 0.006 / σ 0.0003 s）；自写订阅器 6 s 计数 muzzle 199.9 Hz、base 200.1 Hz、平均间隔 4.999 ms。
- **单位**：文件存 g 与 deg/s，话题里转成 **m/s² 与 rad/s**；静止实测 `|a| = 9.784 m/s²`（应≈9.81，差 0.3% 属安装倾角与加计零偏）。
- **时间戳**：`t_rx_ns`（CLOCK_MONOTONIC）+ 启动时测定的 wall/mono 偏移 → `header.stamp`；**不用帧内 system_time**。
- **参数**全在 `imu_bringup\config\imu.yaml`（`publish_rate_hz`、`socket_path`、`frame_prefix`、协方差占位）。launch：`ros2 launch imu_bringup imu.launch.py`。
- **构建**：`colcon build --packages-select imu_core imu_hi12s2 imu_bringup`；`setup.py` 已注册 `imu_daemon` / `imu_ctl` / `imu_ros_node` 三个入口。
- **daemon 看门狗**：某路 10 s 无新帧即 log WARN 并在 `status` 里标 `stalled`（针对 USB 重枚举后「假活」）。

### M5 交接：从零把整套跑起来（2026-11-07，验收＝下面的命令能直接抄）

**前置**：Jetson Orin NX（`nvidia@192.168.31.114`，sudo 密码 `1`）。代码在 `~/ROS2/arm_ws/src` 的 `imu_core` / `imu_hi12s2` / `imu_bringup` 三包；**真源是同路径的 Windows 仓库**，改了先改 Windows 再 scp。

**① 起采集（串口唯一主人，必须第一个起）**
```bash
source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
imu_daemon          # 等价 python3 -m imu_hi12s2.daemon；单进程常驻、只 open 一次不 close
```
判据：日志出现 `岗位 base <- /dev/ttyUSBx` 与 `采集循环启动（select 单线程）`；`imu_ctl status` 两路 `streaming`、`crc_bad=0`。

**② 常用操作（`--json` 这类全局参数要写在子命令前面）**

| 目的 | 命令 |
|---|---|
| 看状态/帧数/质量位 | `imu_ctl status` |
| 开始录制 | `imu_ctl record start --tag 实验名` |
| 停止录制 | `imu_ctl record stop` |
| 倒带最近 30 s 落盘 | `imu_ctl dump --last 30 --tag 补录` |
| 列出录制 | `imu_ctl sessions` |
| 保护某次录制不被配额删 | `imu_ctl keep <目录名>` |
| 立刻执行配额 | `imu_ctl quota` |
| 拔插后重新扫口 | `imu_ctl rescan` |
| 退出 daemon | `imu_ctl shutdown` |

**③ 起 ROS（可选；daemon 没起时节点会每 2 s 重试）**
```bash
ros2 launch imu_bringup imu.launch.py
ros2 topic hz /imu/muzzle/data_raw --window 100   # 不加 --window 默认窗口 10000，要等很久才打印
```

**④ 导出与自检**
```bash
python3 -c "from imu_core.exporter import export_csv, verify; d='/home/nvidia/imu_data/<目录>'; print(verify(d,'muzzle')); export_csv(d,'muzzle','/tmp/muzzle.csv')"
python3 -m imu_core.sync <目录> --scan          # 双路时差：先扫窗再精算，必须同时看 NCC
```

**⑤ 文件地图**

| 东西 | 路径 |
|---|---|
| 代码（部署副本） | `~/ROS2/arm_ws/src/imu_{core,hi12s2,bringup}` |
| 花名册（运行态） | `~/.config/imu/imu_roles.json`；模板 `IMU_HI12S2_MI1\config\imu_roles.json` |
| 录制数据 | `~/imu_data/<UTC>_<tag>/`，默认 2 GB 配额 |
| daemon 日志 | `~/imu_probe/daemon.log` |
| 拓扑缓存 | `~/imu_probe/topology.json`（HUB 换口后 `--cache-topology` 刷新） |
| 恢复工具 | `~/imu_probe/baseline/ch340_recover.py`；真源 `IMU_HI12S2_MI1\tools\baseline\` |
| 基线长测脚本 | `~/imu_probe/baseline/baseline_run.py`（跑 30 s 即可验健康） |

**⑥ 故障速查（症状 → 根因 → 处置）**

| 症状 | 根因 | 处置 |
|---|---|---|
| `status` 说 streaming 但帧数不涨 | USB 重枚举，daemon 还握着死口（曾空转 12 h） | 重启 daemon；**凡拔插过一律重启** |
| 角色 `unassigned` + WARN | 花名册里没有这个 UUID（换件/新设备） | `imu_identify --bind uuid:<UUID>=muzzle`（base 同理） |
| open 报 `[Errno 5] Input/output error` 或 open 超时 | CH340 wedged | `echo 1 | sudo -S python3 ~/imu_probe/baseline/ch340_recover.py` |
| 某一路 937~940 fps、`sys_time` 每 16 帧缺 1，CRC 仍 0 | 线材接触不良或 HUB 口坏 | 换线/换口；**别先怀疑主频** |
| 两路都 0 帧但 open 正常 | 0x91 输出被静音（查询/探测后没恢复） | 重发 `LOG HI91 ONTIME 0.001`，或重启 daemon |
| ROS 话题没数据 | daemon 没起 / socket 路径不符 | 先 `imu_ctl status`，再查 `imu.yaml` 的 `socket_path` |
| `ros2 topic hz` 长时间不打印 | 默认窗口 10000 | 加 `--window 100` |

**⑦ 交接时必说的三句**
1. 串口只能由 daemon 独占——**任何工具都不要自己 open `/dev/ttyUSB*`**（会触发死锁、还会抢端口）。
2. 帧级时间基准是 `t_rx_ns`（`CLOCK_MONOTONIC` 接收时刻），**不要用帧内 `system_time`**（u32 ms、24 h 回绕）。
3. 报时差/相位必须同时报 **NCC 与激励位置**；NCC<0.8 时互相关峰不可信，会给出 ±2~4 ms 假值。

### M3 双路同步结论（2026-11-07 定案）
- **链路干净**：换掉坏 HUB 口后，两路 130.37 s 各 **130,390 帧、1000.15/1000.13 fps、`sys_time` 零缺帧、CRC 0**。
- **关键实测（两颗刚性同装一臂，敲击传导）**：
  | 事件 | 激励点 | NCC | base 相对 muzzle |
  |---|---|---|---|
  | 105~109 s | 敲 **X8 底座壳体**（base 旁） | **0.95** | **+0.21 ms** |
  | 88~92 s | 敲 **腕部/枪座**（muzzle 旁） | **0.78** | **+2.03 ms** |
  | 76~80 s | 双手同按两端一起晃 | 0.58（不合格） | 弃用 |
- **解释（不要当成仪器误差）**：敲哪一端、哪一端先到，**差值随激励点变化 0~2 ms**，量级符合结构波沿臂传播（1 m / 2 ms ≈ 500 m/s）。**这是被测量的物理量，不是需要扣掉的仪器偏置**。
- **电学/传输层的自身偏差 ≤ 0.5 ms**（耦合最好、NCC 0.95 那次只有 0.21 ms，子窗重复性 0.24~0.44 ms）→ **18~22 Hz 频带（周期 51 ms）对应 ≤4° 相位，软件同步足够，不需要 SYNC_IN 硬件同步线**。
- **重要教训**：低 NCC（<0.8）时互相关峰不可信，会给出 ±2~4 ms 的假值；报告时差必须同时报 NCC。**按峰值 RMS 选窗也会选错**（同一批数据 0.26 vs 0.95）。
- **工具**：`python3 -m imu_core.sync <目录> --scan` 先扫最佳窗口再精细算。
### 静态基线 v1（2026-09-03，921600/1000Hz，60.07s，990.9fps 达成，文件 capture1k.bin 留本地不入库）
- 角度抖动 σ：roll 0.0128° / pitch 0.0016° / yaw 0.0015°；静态漂移 60s：roll +0.040° / pitch +0.0004° / yaw −0.0006°（基本零漂）
- 陀螺噪声 σ 0.03~0.07 deg/s；加速度 σ 0.0003~0.0004 G；温度 34℃ 恒定
- 丢帧 5/59518（0.008%，含 1 次 523ms 主机侧大停顿）；CRC 错 5/60s
- **结论：分辨率/漂移/噪声对测量链富余 1~2 个数量级；roll 抖动为 pitch/yaw 8 倍（加计噪声经倾斜耦合）→ 枪口瞬态分析以陀螺+四元数为主量，欧拉角做显示/慢变量**
- 采集器用法见 tools/uart_recorder/README.md；analyzer 丢帧阈值按 meta 波特率自适应

### 双端装法约定（2026-11-06 用户定）
- **基座端**：装 X8 **定子侧，绝不装转子**（转子随 yaw 转，会把 yaw 角速度污染进全部测量）；用户系按默认 y 轴对齐基座 x 轴、z 轴竖直向上。
- **枪口端**（枪/模拟器，随动）：用户系 X 沿枪管朝前（射击方向）；**Y 优先朝左**（与基座端同约定→欧拉语义一致＋双端差分零转系），Y 朝上为兜底（结构限制时可用，但欧拉语义反直觉、差分需转系，瞬态主量仍用四元数+角速度分量不受影响）——待枪座结构 CAD 定
- URFR 码=装机后按传感器丝印实际朝向查 24 表填（软件只消 90° 级）；小角度装偏无任意角补偿（手册已查证）→ 机械定位面保证 + 固定偏置记标定文件；上电对准 SOP：基准姿态上电→校平→记初始 yaw 偏置

## 5. 待办与等硬件验证清单

现在（不依赖 CAN 硬件，基线已完成）：
1. ~~静态基线第一份数据~~（2026-09-03 完成，见上）
2. 动态语义验证：手持晃动/翻转确认各轴输出与 URFR 024 默认对应关系（快检，~2 分钟）
3. 安装坐标系定案：基座端已定（X8 定子侧）；枪口端机械装法 → 选 URFR 码（等枪座/结构定位）
4. ~~CHCenter 配置项截图归档~~（归入后续第 9 条）

后续（不依赖 CAN）：
5. ~~P2 时间戳同步~~（M3 完成，见上）
6. **P3 标定**：静态零偏/噪声/Allan 方差、温漂、跨天重复性——**工具未写、数据未采**（需用户配合静止采 10 min）
7. ~~UUID→角色花名册落到配置~~（M1 完成）
8. **坐标系定案**：base 已固定到 X8 定子侧，但花名册仍是「临时判定」→ 需摆已知姿态复验并定 URFR 码；枪口端等枪座结构
9. **数据回传**：`~/imu_data` 只有「超限删最老」，没有回 Windows 的通道（单点风险，待用户决定是否做）

## 6. 文档分工

- 人类：`README.md`；AI：本文件＋`AI间交流\情报\03_通信与IMU.md`；接手顺序见项目根 AGENTS.md。
- 一手来源：`Database\IMU\` 两本 PDF＋CHCenter；官方 SDK 线上仓库 `github.com/hipnuc/products`。
