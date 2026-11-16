# IMU 双端测量（HIPNUC HI12S2-MI1）

这里是这台 IMU 的资料库：它是什么、协议怎么说话、踩过哪些坑，以及脱离 Jetson 也能用的离线工具。

两枚模块分别装在机械臂末端（muzzle，枪口端）和 X8 底座定子侧（base，基座端）。

## 现在在哪儿跑

驱动、采集、录制和 ROS 发布都在 Jetson 上，所以使用说明也放在 Jetson 那份文档里：

- 起停、录制、导出、故障速查：`Jetson_Orin_NX\AGENTS.md` 第 4 节第 7 条「IMU」与 §5 坑表
- 代码与包说明：`Jetson_Orin_NX\ROS2\arm_ws\src` 下的 imu_core、imu_hi12s2、imu_bringup

本目录只保留「脱离 Jetson 也能用」的东西——将来换板卡、换平台，或者换厂家做对照，从这里重新起步。

## 这个目录里有什么

| 内容 | 干什么 |
|---|---|
| HI12_SDK/ | 官方 SDK（GitHub hipnuc/products）：解码库、串口与 CAN 命令行、DBC 文件、CP210x 驱动。第三方内容，不要改 |
| tools/imu_dt.py | 帧到达间隔分析，看收流是否完整、丢帧长什么样 |
| tools/imu_verify.py | 严格校验 payload：坏帧分型、sys_time 跳变、静止基线统计。可先 `--selftest` |
| tools/uart_recorder/ | Windows 侧采集器与分析器（2026-09-03 静态基线用的就是它） |
| AGENTS.md | 给 AI 的使用说明书：结论表、协议/坐标系、SOP、坑；过程在 `日志/` |

跑在 Jetson 上的串口级工具（ch340_recover.py、baseline_run.py、hi12_link.py、ttydiag.py）源码在 `Jetson_Orin_NX\tools\imu\`，板上部署在 `~/imu_probe/baseline/`。

## 这台 IMU 的关键参数

| 项 | 值 |
|---|---|
| 型号 | HI12S2-MI1-000，6 轴 VRU，无磁力计，yaw 上电归零 |
| 输出 | UART 0x91 二进制帧，82 字节一帧；CAN 路线已停用，只留资料 |
| 速率与波特率 | 1000 Hz 必须配 921600（实测：115200 只有约 142 Hz） |
| 单位 | 0x91 帧里角速度是 deg/s，加速度是 g；0x81/0x83 帧是 rad/s，别混 |
| 坐标系 | 传感器丝印是唯一物理基准，用 CONFIG IMU URFR 声明安装方向（当前 24，即水平安装） |
| 时间戳 | 帧内 system_time 只有毫秒，24 小时回绕；帧级定序要用接收端时钟 |

更深的内容（坐标系 24 种安装码、yaw 跨协议语义、欧拉角万向锁、CH340 死锁与恢复链）都在 AGENTS.md 和 `AI间交流\情报\03_通信与IMU.md`。

## 手册与上位机

- 指令与编程手册、规格书：`Database\IMU\`（PDF 中文是内嵌字体子集，pdftotext 提取会乱码，要用 pypdf）
- 配置上位机 CHCenter 与它的运行日志：`Database\IMU\CHCenter_上位机\`
