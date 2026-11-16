# Jetson Orin NX — 使用说明

> 机械臂主控设备（图为 TWOWIN T801 定制载板 + NVIDIA 原装 Orin NX 16GB 模组）
> AI 协作细节见项目 `AI间交流\情报\03_通信与IMU.md`；AI 说明书见同目录 `AGENTS.md`。
> 最后更新：2026-11-16。
> 目录边界（2026-09-05 用户定案）：本目录只放 Jetson 板上运行的内容（`ROS2\arm_ws\` 控制软件源码等）；Windows 操作前端 `机械臂操作交互界面\` 保持顶层独立、经 TCP 接入（客户端-服务端）

---

# 📖 这是什么

| 项 | 内容 |
|---|---|
| 设备 | Jetson Orin NX 16GB（图为 T801 载板，100 TOPS） |
| 系统 | Ubuntu 22.04 + JetPack 6.2.3（已刷机交付，禁自动更新已配） |
| 角色 | 机械臂主控：本地 CAN 控制电机 + IMU 采样 |
| 访问 | 局域网 `192.168.31.114`，SSH 用户名 `nvidia` |

---

# 🔧 日常操作

## 登录
- 用户名/密码：`nvidia` / `1`（登录界面有提示）
- 远程桌面：ToDesk（Jetson 上已装）
- SSH：`ssh nvidia@192.168.31.114`（密码 1）

## 开关机（重要）
| 操作 | 方法 |
|---|---|
| 开机 | 短按两下外置电源键（硬件设计） |
| 关机（推荐） | 长按电源键 10 秒——优雅关机（已验证安全，等同系统 poweroff） |
| 关机（桌面态） | 短按弹框 → 点确认或等 60 秒自动关 |
| 远程关机 | `sudo poweroff` |

注意：关机前别直接拔电源——突然断电有数据丢失/文件系统风险；Jetson 供电为独立 9-19V 电源。

## CAN（USB-CAN，机械臂电机总线）

- 设备：PCAN-USB，插 Jetson 任意 USB 口。
- 当前部署走 chardev，设备 `/dev/pcanusb32`，1 Mbps；`can0`/`candump` 是旧 netdev 路线，当前不存在，不要照旧命令操作。
- 查看驱动/总线：`cat /proc/pcan`；确认没有第二个进程或服务同时占总线。
- 2026-11-11 起旧 `arm-stack.service`（can0/netdev）已 disable；当前生产运动栈是 `arm-motion.service`。
- 切换驱动模式必须停栈、改默认模块并重启，不能热切；高流量 netdev 有 Oops 历史。
- 板载 CAN 端子仍禁用，统一走 USB-CAN。

## 串口（IMU 用 CH340，2026-11-07 起统一走 imu_daemon）

- 两个 CH340 经 USB HUB 接入：`/dev/ttyUSB*` 的编号随插拔会变，不要记编号，身份按模块出厂 UUID 认。
- 串口由 `imu_daemon` 独占：不要让别的程序直接打开 `/dev/ttyUSB*`（会抢端口，还可能把 CH340 弄进死锁）。
- 起法 / 录制 / 导出 / 故障速查：见 `IMU_HI12S2_MI1\README.md`（人看）与同目录 `AGENTS.md`（AI 看）。
- 死锁恢复：`echo 1 | sudo -S python3 ~/imu_probe/baseline/ch340_recover.py`（hub-first，别 reset 芯片本身；脚本源码在 `Jetson_Orin_NX\tools\imu\`）
- 快速看健康：`cd ~/imu_probe/baseline && python3 baseline_run.py --duration 30`（双路应 ≈1000 fps、CRC 0）。

## 开机自启与联网

- 生产运动栈 `arm-motion.service` 开机自启；`arm-telemetry.service` 已 disable；旧 `arm-stack.service` 已 disable。三者不要同时开。
- `gamepad.service`、`input-map-sync`、`imu-daemon`、`imu-ros`、`jetson-performance` 当前 active；IMU 起停细节见同目录 `AGENTS.md`。
- 联网三档策略：插网线（路由器）优先 → 没网线自动连电脑热点 → 都没网时桌面弹提醒。
- 查 IP：`hostname -I` 或桌面网络设置；部署详情见 `deploy\README.md`。

## 机械臂控制软件（ROS2）

- 当前生产入口是 `arm-motion.service`；手动调试先 `systemctl stop arm-motion`，避免双主。
- 只读遥测用 `arm-telemetry`（当前 disabled），不能当运动栈；`arm_communication` 是独立只读验收包，尚未替换生产栈。
- 源码、包表、构建和上机步骤见 `ROS2\arm_ws\README.md`；总线与栈状态以 `AGENTS.md` 为准。

## 掉电丢圈与上电位置校正（2026-09-06 起，日常必读）

机械臂无抱闸，急停/掉电后若臂转动过（垂落/手动摆臂），转子整圈发生在无电期间 → 重新上电后角度可能差整圈（X6 每圈 10°、X2 每圈约 12.8°）。V4 四台的多圈掉电保存（索引 4）已持久开启——静止掉电零丢失；丢圈只发生在"掉电后转动过"的场景。

- 正常流程（用 Windows 界面的用户）：急停后把臂摆回固定姿态再上电，连界面自动检测修正（弹提示"检测到掉电丢圈，已自动修正"）——什么都不用做；首次使用先在界面点一次「📍 记录机械臂上电位置」；
- 不用界面（纯 Jetson 侧）：摆好臂上电后跑一次校正工具（在 tmux 会话里）：
  ```bash
  cd ~/ROS2/arm_ws/src/arm_controller && source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
  python3 tools/rest_calib.py         # 先 dry-run 看判定（丢圈 N / 一致）
  python3 tools/rest_calib.py --apply # 确认后落盘（自动备份 registry.json）
  ```
  注意：校正前断开 Windows 界面连接（总线独占）；换结构/换电机/重新设零后需重新记录上电位置（界面按钮或 `--mark-rest`）。

## 常用命令速查
```bash
# 系统状态
cat /etc/nv_tegra_release     # L4T 版本
tegrastats                    # 实时负载/温度/功耗（Ctrl+C 退出）

# IMU 状态（不要直接 stty/cat，daemon 独占串口）
imu_ctl status

# 临时文件
# 统一放 /tmp/claude/（重启自动清）
```

## 常见问题

| 现象 | 原因与处理 |
|---|---|
| SSH 连不上 `192.168.31.114` | 先 Ping——不通多半是没开机或 IP 被 DHCP 换了（桌面看 IP） |
| 按电源键没反应 | 开机要短按两下；关机用长按 10 秒（别直接拔电） |
| 当前没有 `can0` | 当前走 chardev `/dev/pcanusb32`；`cat /proc/pcan` 看驱动状态，先确认 `arm-motion` 是否独占总线 |
| 找不到 /dev/ttyUSB0/1 | CH340 没插或编号变了；不要手动打开串口，先 `imu_ctl status`，按 UUID 花名册认设备 |
| 想确认有没有被别人远程占着 | 桌面终端 `who` / `tmux ls`——所有远程操作都在 tmux `ops` 会话里可见 |
| 控制软件命令找不到/跑不起来 | 见 `ROS2\arm_ws\README.md`「常见问题」 |

---

# 🔍 深度参考（需要时再看）

## 目录结构（Windows 侧这一份，2026-11-07）

```
Jetson_Orin_NX\
├── README.md          # 人看：日常操作/开关机/CAN/串口/ROS
├── AGENTS.md          # AI 看：事实与操作主文档（部署件/CAN 档案/约束/IMU 运行）
├── deploy\            # 系统部署件（arm-motion/arm-telemetry/arm-stack service、联网脚本）
├── tools\imu\         # IMU 串口级工具源码（ch340_recover / baseline_run / hi12_link / ttydiag），板上部署在 ~/imu_probe/baseline/
└── ROS2\arm_ws\       # ROS2 工作区（与板子上 ~/ROS2/arm_ws 同名镜像）
    ├── README.md      # 工作区总说明（包表/上手/目录树/常见问题）
    └── src\           # 10 包：arm_* 5、can_bridge、imu_* 3、tcp_gateway
```

> 板子上额外有：`~/imu_data/`（IMU 录制数据）、`~/imu_probe/`（daemon 日志、拓扑缓存、恢复与基线脚本）、`~/.config/imu/imu_roles.json`（花名册运行态）。这些是运行时产物，不入库。

## ROS2 控制栈（10 包）

| 软件包 | 干什么 | 状态 |
|---|---|---|
| arm_interfaces | 消息/服务定义（控制软件间的"通信格式"） | ✅ 完成 |
| arm_protocol | 电机协议库（把指令编成电机帧、把回复译成人话） | ✅ 完成（5228 项自动测试 + 真机覆盖过） |
| can_bridge | 旧 SocketCAN can0 帧桥；当前生产改用 chardev，详见 `AGENTS.md` | 历史可用 |
| arm_communication | 只读 CAN 验收/长稳包；不替换生产栈 | 完成，正式验收未通过 |
| arm_controller | 控制核心（档案/轮询/安全限幅/设零服务/上电位置校正） | ✅ 完成（97 项单测 + 真机全路径） |
| tcp_gateway | 界面 TCP 接入（仿 ESP32 协议，界面零改动） | ✅ 完成（真机键盘点动实测过） |
| arm_bringup | 一键启动（界面主模式默认 / controller:=true 自主任） | ✅ 完成 |
| imu_core | IMU 核心层（厂家无关：身份/花名册/录制/配额/导出/双路同步） | ✅ 完成（47 单测） |
| imu_hi12s2 | HIPNUC HI12S2 驱动 + 常驻 daemon + `imu_ctl` + ROS 节点 | ✅ 完成（双路 1000 fps、零丢帧） |
| imu_bringup | IMU 一键启动（launch + 参数 yaml） | ✅ 完成（两话题各 200 Hz） |

- 源码在 Windows 仓库 `Jetson_Orin_NX\ROS2\arm_ws\`（开发在 Windows 侧），本机 `~/ROS2/arm_ws` 是同步构建副本；包表也见 `ROS2\arm_ws\README.md`
- 上电位置校正工具：`~/ROS2/arm_ws/src/arm_controller/tools/rest_calib.py`（用法见上文「掉电丢圈」节）
- 架构决策与开发细节：见 `AI间交流\情报\03_通信与IMU.md` 与 `Jetson_Orin_NX\AGENTS.md`
- IMU 与臂是两套入口：臂用 `arm_bringup`；IMU 先起 `imu_daemon`（独占串口）再 `ros2 launch imu_bringup imu.launch.py`——两个 bringup 不通用
- IMU 起停/录制/故障速查：`IMU_HI12S2_MI1\README.md`（人看）与同目录 `AGENTS.md`（AI 看）

## 资料索引

| 想看什么 | 去哪 |
|---|---|
| 硬件接口图解（40pin/CAN/电源） | `Database\Jetson\TW-T801-User-Guide.pdf`（p13-18 接口图） |
| CAN/USB-CAN 驱动与踩坑（AI 向） | `AI间交流\情报\03_通信与IMU.md`（Jetson 条目） |
| 刷机资料 | `Database\Jetson\JP6.2.2\`（rootfs + BSP） |
| PCAN 驱动源码 | `Database\USBCAN卡资料_PCAN\` |
