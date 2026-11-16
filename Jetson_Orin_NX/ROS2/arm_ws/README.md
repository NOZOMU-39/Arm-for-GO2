# arm_ws — Jetson 机械臂控制软件

> 给机械臂主控（Jetson Orin NX）用的 ROS2 控制软件：把电脑上的操作指令变成电机动作、把电机状态读回来看得懂。
> 源码在 Windows 仓库（本目录），Jetson 上的 `~/ROS2/arm_ws` 是同步过去的构建副本。
> AI 开发对接见 `Jetson_Orin_NX\AGENTS.md`；架构决策见 `AI间交流\情报\03_通信与IMU.md`。
> 最后更新：2026-11-16。

---

# 📖 第一部分：这是什么

## 它能干什么

一条从"人想转 30°"到"电机转 30°"的链路，软件按块搭建，每块只管一件事：

```
操作指令 → [arm_controller 控制核心] → [arm_protocol 电机翻译官] → [can_bridge/arm_communication 通道] → CAN 总线 → 电机
              （检查限幅/安全）          （编帧/译回复）            （收发）
电机回复 → 同一链路反向读回 → 显示成温度/角度/速度
```

| 软件包 | 大白话 | 状态 |
|---|---|---|
| arm_interfaces | “通信格式”字典（各块之间说话的标准） | ✅ 完成 |
| arm_protocol | 电机翻译官（指令编成电机帧、回复译成人话，V3/V4.3/V4.4 都会） | ✅ 完成（5228 项测试 + 真机覆盖） |
| can_bridge | 旧 SocketCAN can0 帧桥（源码级调试用；当前部署改 chardev，见 Jetson AGENTS） | 历史可用 |
| arm_communication | 只读 CAN 验收/长稳包（chardev 直连，不替换生产栈） | 完成，正式验收未通过 |
| arm_controller | 控制核心（档案、轮询、安全限幅、设零、上电位置校正） | ✅ 完成（97 单测 + 真机全路径） |
| tcp_gateway | 接 Windows 操作界面（公用前端入口，仿 ESP32 协议） | ✅ 完成（真机键盘点动实测） |
| arm_bringup | 臂域一键启动（界面主模式 / controller:=true 自主任） | ✅ 完成 |
| imu_core | IMU 核心层（厂家无关：身份/花名册/录制/配额/导出/双路同步） | ✅ 完成（47 单测） |
| imu_hi12s2 | HIPNUC HI12S2 驱动 + 常驻 daemon + 控制端 + ROS 节点 | ✅ 完成（双路 1000 fps 验收） |
| imu_bringup | IMU 一键启动（launch + 参数 yaml） | ✅ 完成（两话题 200 Hz） |

> 两个 bringup 不要混：arm_bringup 管臂（电机与 CAN），imu_bringup 只管 IMU；IMU 的串口由 imu_daemon 独占，必须先起 daemon 再 launch。

## 它管什么、不管什么（地界，2026-09-05 定）

这套软件 = 臂本体（脉塔电机）控制栈，只管狗背上的机械臂。看懂三条边界就不会迷路：

1. 命名规律：`arm_` 开头的包 = 臂电机专用；IMU/摄像头/手柄等外设各有各的包（如 `imu_hi12s2`；类型在前、型号在后），不混进来——各设备协议随设备走，`arm_protocol` 只翻译脉塔电机协议；
2. Windows 操作界面是"公用前端"：它以后要看电机、IMU 曲线、摄像头画面……入口统一走 `tcp_gateway`（三期才接外设；视频走独立流，实验高频数据不出 Jetson，前端只看降频监控）；
3. 一个时刻只有一主：Windows 界面和 Jetson 软件谁连总线，谁就是唯一主人——别两个控制端同时开（见下方安全须知）。

## IMU 部分怎么跑（2026-11-07 加，两句话）

IMU 不归臂域管，但代码就放在同一个 `src/` 下；它自己有一套「daemon 独占串口 + ROS 节点只订阅」的结构：

```bash
source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
imu_daemon                                   # ① 先起采集（串口唯一主人）
imu_ctl status                               # ② 两路应在 streaming、crc_bad=0
ros2 launch imu_bringup imu.launch.py        # ③ 要话题时再起
ros2 topic hz /imu/muzzle/data_raw --window 100
```

录制、导出、故障速查和边界禁止见 `Jetson_Orin_NX\AGENTS.md` 第 4 节第 7 条「IMU」与 §5 坑表；器件与协议事实见 `IMU_HI12S2_MI1\AGENTS.md`。

## 安全须知（先读）

- 上电顺序：控制侧先上电 → 电机 24V 再上电 → 再连软件；
- 电机无抱闸：失能/断电瞬间关节可能坠落——动电机前先做好机械防护；
- V4 电机上电即"电子锁定"（闭环保持，转动有阻尼，0x9A 显示"抱闸已锁定"是正常现象）——要自由转动必须先发失能；
- 只读优先：真机调试一律先只读命令（0x9A/0x92 状态/角度），确认读数正常再谈运动指令；
- 别同时开两个控制端（Windows 上位机/界面 + Jetson 软件同时连总线 = 双主会打架）。

---

# 🚀 第二部分：新用户操作

## 第 1 步：确认 Jetson 与源码（3 分钟）

1. Jetson 开机（短按两下电源键），能 `ssh nvidia@192.168.31.114`（密码 1，或免密 key）；
2. 确认 Jetson 上已有 `~/ROS2/arm_ws/src/`（没有就先在 Windows 仓库推送一次，见第 2 步）；
3. 打开 Jetson 终端，每次新开终端先执行（环境没写进 bashrc，必须手动）：
   ```bash
   source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
   ```

## 第 2 步：把最新源码送到 Jetson（2 分钟，在 Windows 电脑执行）

```bash
scp -i ~/.ssh/id_ed25519_jetson_go2 -r "Jetson_Orin_NX/ROS2/arm_ws/src/<包名>" \
    nvidia@192.168.31.114:~/ROS2/arm_ws/src/
```
（<包名> 改你要同步的包；改了哪个包推哪个，不用全推。）

## 第 3 步：构建（2 分钟，在 Jetson 执行）

```bash
cd ~/ROS2/arm_ws
colcon build --packages-select <包名>
```
验证点：看到 `Summary: 1 package finished` 且无红字报错即成功。

## 第 4 步：跑起来看数据（5 分钟）

当前 Jetson 生产部署走 chardev（`/dev/pcanusb32`），不是 can0；日常运动由 `arm-motion.service` 管理。下面只是源码级旧 SocketCAN 链路的调试示例，按当前部署操作时以 `Jetson_Orin_NX\AGENTS.md` 为准。

1. 终端 A 跑帧桥节点（仅旧 can0 环境；Ctrl+C 可停）：
   ```bash
   source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
   can_bridge
   ```
2. 终端 B 发一条只读查询（让 2 号电机报一下状态），再听回复：
   ```bash
   source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
   ros2 topic pub --times 2 -r 1 --qos-reliability reliable /arm/can/tx \
       arm_interfaces/msg/CanFrame "{can_id: 322, dlc: 8, data: [154, 0, 0, 0, 0, 0, 0, 0]}"
   ros2 topic echo /arm/can/rx --qos-reliability reliable
   ```
   验证点：终端 A 出现 `TX id=0x142` 与 `RX id=0x242`（电机报的温度/电压回复）= 全链路打通。
   > 记住 `--qos-reliability reliable`：不带它软件收不到（QoS 不匹配，是踩坑教训）。

## 常见问题

| 现象 | 原因与处理 |
|---|---|
| 终端里 `ros2: 未找到命令` | 忘了 source（见第 1 步第 3 条） |
| 节点日志只有 TX 没有 RX | 早期版本漏启动接收线程——先 `colcon build` 更新到最新代码 |
| `ros2 topic echo` 收不到消息 | 加 `--qos-reliability reliable` |
| `ros2 run 包名 节点名` 说 No executable found | 直接用命令名跑（`can_bridge`），这是 setuptools 新版装的路径差异 |
| 当前没有 `can0` | 当前部署走 chardev `/dev/pcanusb32`；`cat /proc/pcan` 看状态，先确认 `arm-motion` 是否独占总线 |
| IMU 没数据 / 角色不对 | 走 `Jetson_Orin_NX\AGENTS.md` 第 4 节第 7 条「IMU」与 §5 坑表的故障速查（先看 daemon 帧数涨不涨，再看是否 wedged） |

---

# 🔧 第三部分：深度开发参考

## 目录结构

```
arm_ws/
├── src/
│   ├── arm_interfaces/   # 消息/服务定义（CanFrame/MotorState/RegistryEntry…）
│   ├── arm_protocol/     # 电机协议库（纯 Python，零 ROS 依赖）
│   │   ├── arm_protocol/  bytes_ops / build / errors / angles / parse
│   │   ├── tools/         黄金向量生成器 + 真机只读探测
│   │   └── test/          pytest + golden/rand 向量 JSON
│   ├── can_bridge/       # 旧 SocketCAN can0 帧桥（can_socket.py + bridge_node.py）
│   ├── arm_controller/   # 控制核心（档案/轮询/安全限幅/设零/上电位置校正）
│   ├── tcp_gateway/      # Windows 界面 TCP 入口（仿 ESP32 协议）
│   ├── arm_bringup/      # 臂域一键启动（不管 IMU）
│   ├── arm_communication/ # 只读 CAN 验收/长稳（chardev 直连）
│   ├── imu_core/         # IMU 核心层（厂家无关：identity/roster/record/quota/exporter/sync…）
│   ├── imu_hi12s2/       # HI12S2 驱动：protocol/link/driver/daemon/ctl/ros_node/identify_cli
│   └── imu_bringup/      # IMU 一键启动（launch + config/imu.yaml）
├── build/ install/ log/  # 构建产物（Jetson 生成，不入库）
└── README.md
```

## 验证体系（防协议 bug 的三道闸）

1. 黄金向量：从交互界面 JS 版"标准答案"逐字节比对 Python 版（45 组帧 + 47 解析）；
2. 随机对拍：750 组帧 + 4350 解析随机题，JS/Python 两实现同输入必须同输出；
3. 真机只读：tools/real_probe.py（0x9A/0x92 探测）、full_read_probe.py（全只读命令 static/dynamic 两段）。
协议改动必须三同步：JS 源（交互界面）→ 重跑两个生成器 → 双端测试全绿（详见 `机械臂操作交互界面\AGENTS.md`）。

## 真机调试问题归档（2026-09-05，勿重蹈）

| 问题 | 根因 | 对策 |
|---|---|---|
| 节点只能发不能收 | 接收线程忘了 `start()` | 已修（线程对象创建≠启动） |
| CLI 发布节点收不到 | QoS History=SYSTEM_DEFAULT 与 Humble CLI 默认不匹配 | 显式 `KEEP_LAST` + CLI 加 `--qos-reliability reliable` |
| `ros2 run` No executable | 新版 setuptools 把脚本装到 bin/ | 直接跑命令名 |
| 回复地址认知 | V3 回命令域 0x140+id、V4 回 0x240+id | parse 双域接受（见情报） |
| 新终端没有 ros2 | bashrc 未配 ROS 环境 | 手动两个 source |

## 文档导航

| 想看什么 | 去哪 |
|---|---|
| AI 开发对接（同步/构建/踩坑） | `Jetson_Orin_NX\AGENTS.md`（八节；过程在 `日志/`） |
| 设备操作（开关机/CAN 硬件） | `Jetson_Orin_NX\README.md` |
| 架构决策/协议结论（长期记忆） | `AI间交流\情报\03_通信与IMU.md` |
| 协议 JS 源与回归 | `机械臂操作交互界面\index.html`（PROTO_CORE 段）+ `测试\proto_core_test.js` |
| IMU 起停/录制/故障（人看/AI 看） | `IMU_HI12S2_MI1\README.md` / `IMU_HI12S2_MI1\AGENTS.md` |
