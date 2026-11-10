# AGENTS.md — 机械臂操作交互界面 DEMO（AI 接手文档）

> 最后更新：2026-11-11
> 本文件只管 `机械臂操作交互界面\demo\`。上级 `机械臂操作交互界面\AGENTS.md` 的 §1–10 描述的是旧正式界面（`index.html` + `main.py` + pywebview），不是本 demo 现状；两边不要混读。
> 人类向说明见同目录 `README.md`（已同步：电机接真机，IMU/录制/部署未完成）；完成度以本文件 §4 为准。

## 1. 当前状态（2026-11-11 04:00 冻结）

- **主线**：把 demo 做成可实际部署的界面；手柄已退出关键路径，不再继续打补丁。
- **机械臂**：`arm_controller read_only=true`，`gamepad_node` 已停止，机械臂不会接受运动指令。
- **Jetson 当前栈**：`controller_node` + `tcp_gateway --allow_joint_cmd false` + `can_bridge --backend chardev`；`can0` 不存在。
- **Windows 桥**：`real_bridge.py --allow-commands` 仍在 127.0.0.1:8899 监听，但网关 `allow_joint_cmd=false`、controller 只读，**实际不可运动**；不要把它当成已开放控制。
- **四台电机**：1 基座云台Yaw、2 大臂Pitch、3 小臂Pitch、4 手腕Pitch；#3 约 -170.35°，软下限 -171.5°，向下只剩约 1.15°。
- **最近提交**：`f35b46d`（手柄队列修复）。之后没有新的 UI 代码提交。

## 2. 文件地图

```text
机械臂操作交互界面\
├── demo\
│   ├── index.html          入口；file:// 可直接开，无构建链
│   ├── css\app.css
│   ├── js\
│   │   ├── core.js         配置/虚拟总线/真机 SSE/指令发送/点动
│   │   ├── ui.js           侧栏/右侧设备页/曲线/录制/日志
│   │   ├── view3d.js       three.js 三维视图与拾取
│   │   ├── scene.js        场景树（joint/link/sensor）
│   │   ├── mesh.js         STL/OBJ 导入与几何
│   │   ├── input.js        键鼠/手柄输入与映射执行
│   │   └── inputui.js      输入映射面板
│   └── vendor\three.min.js three r152 UMD，离线内置
├── real_bridge.py          Jetson 0x06 遥测 → SSE；/cmd → 0x07
├── index.html              旧正式界面（不要改）
├── main.py                 旧 pywebview 宿主（不要改）
└── AGENTS.md               旧正式界面的 AI 文档（§1–10 已过时）
```

## 3. 真实数据链路（当前唯一接通的）

```text
四台电机 —CAN—> Jetson arm_controller —0x06 遥测—> tcp_gateway :8888
        —TCP—> Windows real_bridge.py :8899 —SSE—> demo core.js APP.real
        —> 电机状态 / 曲线
```

- 真机遥测只处理 `type="motor"`、`cmd_result`、`gamepad`、`gamepad_raw`、`status`、`link`、`hello`；
- **没有 `type="imu"`**；
- 指令下行：`core.js sendRealCmd → real_bridge /cmd → tcp_gateway 0x07 → /arm/joint_cmd → arm_controller`；
- 当前 `real_bridge --allow-commands` 只表示桥不拦，网关/控制器仍拦。

## 4. 模块完成度

| 模块 | 状态 |
|---|---|
| 布局、面板折叠/拖拽、配置保存/导入导出、日志 | 完成 |
| 电机列表、状态、设置、安全限位、标定、原始页 | 界面完成；真机部分已过 stop/失能/#4 小运动验证 |
| 连接、电机遥测 | 完成：0x06→SSE→界面 |
| 曲线 | 电机位置/速度/电流真机；**IMU 姿态/角速度仍是模拟** |
| 三维、场景树、关节/连杆/传感器编辑器 | 完成代理几何与 FK；SLDPRT 未导入，STL 只在内存 |
| 输入映射 | 界面完成，键鼠可用；手柄执行不可靠，已停 |
| IMU 面板 | **只有壳、设置页、模拟值；真实数据/曲线/状态没接** |
| 录制 | 只有界面和模拟会话；真机 IMU 录制没接进界面 |
| 桌面启动器、正式打包、并入旧界面 | 未做 |
| 使能（enable） | 未做 |

## 5. 最高优先缺口：IMU 实装

### 5.1 现状证据

- `demo/js/core.js` 的 `mock.tick()` 用正弦生成 IMU 的 roll/pitch/yaw/gyr/acc；这些值看起来像数据，实际全是模拟。
- `demo/js/core.js` 的 `APP.real._apply()` 没有 `type==="imu"` 分支。
- `demo/js/ui.js` 的 `UI.pushRealSample()` 只写 `mpos/mvel/mcur`，没有 `iatt/igyr`。
- `real_bridge.py` / `tcp_gateway` 的 0x06 遥测没有 IMU 字段。
- `imu_daemon` / ROS IMU 链在 Jetson 上是好的（1 kHz、录制/导出/两话题），**只是没有进 UI**。

### 5.2 推荐接法（避免 UI 直连串口）

```text
imu_daemon / imu_core（Jetson，独占串口）
  → 新增一个 ROS 节点或网关内订阅（/imu/muzzle/data_raw、/imu/base/data_raw）
  → 转成 0x06 遥测 JSON：type="imu"（role/uuid/t_rx_ns/gyro/acc/quat/status/temp）
  → real_bridge 原样转发 SSE
  → demo core.js 增加 imu 分支；ui.js 增加 pushRealImu + 图表/状态
```

- **1 kHz 只在 Jetson 内部用**；UI 默认 20 Hz 显示，可配置；不要为了 UI 降设备速率。
- 字段单位要定死：建议 IMU 原始 g / deg/s 进 UI，显示层再换；或统一 SI，但必须在文档写清。
- 录制：UI 只发控制命令给 daemon/ROS，不要另起一个串口录制器；避免两个 recorder 抢同一份数据。
- 验收：不动机械臂，只读 30 min；两路 UUID/role 正确；UI 曲线与 Jetson 录制文件抽查一致；无模拟值混入。

### 5.3 之后再做

1. 桌面启动器/打包：独立 `demo_launcher.py`（本地 HTTP + pywebview/Edge），不改旧 `main.py`；成品固定真机数据，隐藏虚拟开关。
2. 键鼠控制/使能：controller 开只读之外的档位要逐项小步；补 `kind=7 ENABLE`，让失能→使能→点动闭环。
3. 手柄：最后做；用标准 `evdev`/ROS `joy`，一个执行者，不在 UI 和 node 各跑一遍；默认位置顺序 #4→#3→#2→#1，每台 0.5 s；先脱机测试。

## 6. 安全与操作纪律

- 机械臂当前只读；任何开运动前先向用户确认，手放急停旁；#3 向下接近限位。
- 不碰旧 `index.html` / `main.py`；demo 是独立试验版。
- Jetson 操作走 tmux `ops`，base64+paste；命令里不能出现 `#`；不要用 heredoc 配 `sudo -S`。
- 出问题先记数据：命令 seq、发送/到达时间、controller result、电机反馈；不要只凭现象改代码。
- 改 README 前先通读；README 只给人看，不要粗体/⚠️。

## 7. 已知坑

- `demo/README.md:3` 已同步为“电机接真机、IMU/录制/部署未完成”；不要再按旧版本“全部虚拟”理解 demo。
- `file://` 与 `http://` 的 localStorage 是两份配置；换启动方式会“丢配置”，先导出 JSON。
- 旧 `机械臂操作交互界面/AGENTS.md` 的 `SIDEBAR_MODULES`/`DEVICE_TABS`/`PROTO_CORE` 是旧界面，不要在 demo 里找。
- `real_bridge` 的 `--allow-commands` 不等于 controller 开放；看 `tcp_gateway allow_joint_cmd` 与 `read_only`。
- 手柄问题已经证明不是“轴反了/死区”，是双执行、队列覆盖、停止单帧、回默认顺序；不要再从轴反开始猜。
