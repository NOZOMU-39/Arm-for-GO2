# 机械臂操作交互界面 V2 — 新版界面（AI 使用说明书）

> 最后更新：2026-11-18；体量：≤12 KB/180 行；详细日志：[demo/日志/索引.md](demo/日志/索引.md)
> 本目录是 V2 版本根：Windows 前端在 demo/；bridge/launcher 在本级；Jetson/IMU 细节见各自 AGENTS。

## 0. 定位与边界

- 本目录是 V2 版本根；`demo/` 是静态前端：`demo/index.html` 可直接开，无构建链；用户入口是顶层 `打开当前界面.bat`。
- 运行时依赖 `real_bridge.py`（Windows 127.0.0.1:8899）与 `demo_launcher.py`；Jetson 栈不在本目录，禁止复制协议/服务状态。
- 能做：显示电机/IMU、发关节指令、限位/标定/上电核对/录制控制；不能做：替代 controller 安全判断、替代物理急停、保证命令已执行。
- 安全边界以 `AI间交流/情报/01_当前状态.md` 与 `Jetson_Orin_NX/AGENTS.md` 为准；无抱闸，#3 高势能，任何运动前用户现场确认。

## 1. 结论表

| 状态 | 结论 | 批准状态 | 证据（类型+句柄） | 有效条件 |
|---|---|---|---|---|
| 有效 | 用户入口 `打开当前界面.bat` → `启动Demo.bat` → `demo_launcher.py`；Edge 应用窗口打开 `demo/index.html?real=1`，固定真机。 | 未批 | 代码；打开当前界面.bat、demo_launcher.py | 启动器/路径变更后 |
| 有效 | `demo` 是 file:// 静态页，无构建；直接开 `index.html` 可看界面，开发模式有虚拟开关；file:// 与 http:// 的 localStorage 是两份。 | 未批 | 代码；index.html、demo_launcher.py | 换启动方式时 |
| 有效 | `real_bridge.py` 默认只读；`--allow-commands` 才放行 `/cmd`；启动器自起时带，复用已有 bridge 时不改。 | 未批 | 代码；real_bridge.py、demo_launcher.py | 换 bridge 启动方式后 |
| 有效 | `--allow-commands` 不是运动许可：Jetson gateway `allow_joint_cmd`、controller `read_only` 仍是最终闸门。 | 未批 | 代码；real_bridge.py、Jetson AGENTS | 每次切栈 |
| 有效 | 真实遥测：电机 0x06 → gateway 8888 → bridge `/events` SSE；命令 `/cmd` → 0x07；`ok:true` 只表示已写给网关，执行看 `/arm/cmd_result`。 | 未批 | 代码；core.js、real_bridge.py | 改协议/桥后 |
| 有效 | IMU：daemon/ROS 1000 Hz → gateway 50 Hz → 界面 20 Hz 显示；身份认 UUID，不认 ttyUSB 编号。 | 未批 | 代码；core.js；IMU AGENTS | 换 IMU/daemon 后 |
| 有效 | 顶栏「锁定/解除锁定」是浏览器本地急停锁存，只拦本界面发送；`#lockBanner` 是 controller `mode=6`，两者不是一回事。 | 未批 | 代码；core.js、ui.js | 刷新/重启后 |
| 有效 | 整臂锁定复位：`POST /reset` → 0x0E → controller `/safety_reset`；只清软件锁，不上力、不运动；服务名不是 `/arm/safety_reset`。 | 未批 | 代码；real_bridge.py、Jetson AGENTS | 每次复位 |
| 有效 | 掉电确认门：在线少一台或首次 `mode=6` 时打开；门开只放行 3/4；界面/屏幕/手柄三路确认等价，写 8899 `restConfirm`，等 `rest_ok` 才关门。 | 未批 | 代码；core.js、ui.js；01 2026-11-15 | 每次掉电/换电池 |
| 有效 | 确认/纠圈通过后整臂仍锁定，必须再解锁；核对不通过不解门、解不了锁；门开着时整臂应真锁（fail-closed）。 | 未批 | 代码；ui.js、core.js；01 2026-11-15 | 每次掉电/上电 |
| 有效 | 标定 `/calib` → 0x0B → `/set_calib` 只改 registry 的显示坐标/限位/参考位/默认位置，不写电机内部零位、不发运动；成功后才落本地。 | 未批 | 代码；core.js、ui.js、Jetson AGENTS | 改标定链后 |
| 有效 | registry/scan：`/registry` → 0x0C，`/scan` → 0x0D；设置页只同步名称/协议/减速比/方向，限位走安全页、坐标走标定页。 | 未批 | 代码；real_bridge.py、ui.js | 改 registry 字段后 |
| 有效 | 录制：`/record` → 0x09 → imu_daemon；界面勾选只作标记，daemon 始终录两路 1000 Hz；会话来自 `~/imu_data`，下载/导出走 bridge，删除遇录制中拒绝。 | 未批 | 代码；real_bridge.py；IMU AGENTS | 改录制链后 |
| 有效 | 运动前 UI 先发 kind=3（preArm）；`_armed=true` 是软件闩锁，不等于已上力；四台保持上一帧，0x80 后位置帧仍执行，失能不能当执行闸。 | 未批 | 实测；core.js、04 | 改控制器/固件后 |
| 有效 | 驱动器偶发静默忽略位置帧：controller 每 0.45 s 无进展发 0x81 后补发同帧，最多 4 轮；界面 900 ms 校验最多 2 次；手柄 1.2 s 校验。 | 未批 | 实测；Jetson AGENTS、core.js、gamepad | 换驱动/固件后 |
| 有效 | 反馈速度报警线取 `lim + max(10, 0.6·lim)`，命令侧仍严格按 `lim` 拦；`core.js` 与 controller 必须同时改。 | 未批 | 实测；Jetson AGENTS、core.js | 改限速后 |
| 有效 | 点动速度三处对齐：界面 `maxDps=50`、registry `limMaxSpd`、controller 默认上限 50；测试限幅必须当场恢复。 | 未批 | 代码；core.js、Jetson AGENTS | 改任一处后 |
| 有效 | 输入映射已去掉「键鼠/手柄」启用开关；捕获手柄时只推 estop/disable 安全动作；扳机轴 4/5 必须 `dir=1`，松手阈值 `max(0.20, dz*0.8)`，双击 0.90 s，点动 10 Hz/基速 10°/s。 | 未批 | 代码；input.js、inputui.js、Jetson AGENTS | 改映射后 |
| 有效 | 失能=掉力不是抱闸；0x80 后仍可能有排队 0x81 重新施力；界面无「使能」按钮，首次运动由 kind=3 恢复上力；失能结果等 cmd_result/回显。 | 未批 | 代码；core.js；01 安全边界 | 每次失能/急停 |
| 有效 | 曲线按样本时间戳分桶（IMU 20 Hz、电机 30 Hz），每图一条 `item.t`；真机无新鲜数据给 NaN/「—」，不拿 0 或虚拟正弦冒充。 | 未批 | 代码；ui.js、core.js | 改图表后 |
| 待定 | SLDPRT 导入、IMU 设备清单下发仍未完成；手柄已实测（2026-11-18）。 | 未批 | 旧文 §4.1；README；01 | 完成并真机验证后改有效 |
| 作废 | 旧文「0x06 遥测没有 IMU」「demo 全部虚拟」「arm-telemetry 自启、arm-motion 手动」不再作为本模块事实。 | 未批 | 旧文 97d9c36；01 2026-11-15 | 仅历史 |

## 2. 快速上手

```sh
# 用户入口（推荐；内部会复用或启动 8899 bridge）
机械臂操作交互界面/打开当前界面.bat

# 只看前端
start "" "机械臂操作交互界面/V2/demo/index.html"

# 手动起 bridge：默认只读；运动调试才加 --allow-commands
cd 机械臂操作交互界面/V2
python real_bridge.py
curl http://127.0.0.1:8899/health
curl http://127.0.0.1:8899/state
```

- 启动器会检查 8899；已有 bridge 就复用，自己起的才带 `--allow-commands`，关窗后收回。
- 界面无数据时先看 `/health` 与 `/state`，不要先点运动；真机角度无新鲜遥测时显示「—」。
- 前端改完用 `node --check demo/js/*.js`，再用 Edge 跑一遍；`demo/` 无构建。

## 3. 接口与数据

| 项 | 值 | 说明 |
|---|---|---|
| 前端入口 | `demo/index.html?real=1` | file://；无构建；启动器固定真机 |
| Windows bridge | `127.0.0.1:8899` | `real_bridge.py`；默认只读 |
| SSE | `GET /events` | 电机/IMU/cmd_result/status/link/record |
| 快照 | `GET /health`、`GET /state` | 桥、链路、控制器、电机 |
| 命令 | `POST /cmd` | kind 1 定位、2 相对、3 停止保持、4 失能、5 默认、6 点动；7 保留无 UI |
| 安全/档案 | `POST /limits`、`/calib`、`/registry`、`/scan`、`/reset`、`/rest/fix` | 0x0A/0x0B/0x0C/0x0D/0x0E/0x0F |
| 录制 | `POST /record`、`/record/*` | 0x09；下载/导出/删除由 bridge 处理 |
| Jetson 8899 | `POST /api/gamepad-ctl` | 与 Windows bridge 不同 host；掉电确认/急停同步 |
| 数据率 | 电机状态 30 Hz；IMU 1000→50→20 Hz | 界面按样本时间戳分桶 |
| 源文件 | `demo/js/core.js` `demo/js/ui.js` `demo/js/input.js` `demo/js/view3d.js` `demo/js/scene.js` `demo/js/mesh.js` `demo/js/inputui.js` `demo/js/app.js` | 静态、无构建 |

## 4. 操作 SOP

1. 启动：先开 `打开当前界面.bat`；看 `/health`、四台在线、角度是否有新鲜值；无数据先查 bridge/Jetson，不要先点运动。
2. 切运动：只在 Jetson 侧按 `Jetson_Orin_NX/AGENTS.md` 操作；确认 bridge 带 `--allow-commands`、gateway/controller 已开放，且只有单主；本界面不负责起控制栈。
3. 掉电/换电池：门开时先把臂人工摆到上电参考位；从界面、Jetson 屏幕或手柄确认同一套核对；等 `rest_ok`；通过后仍锁定，再点「复位整臂锁定」解锁；核对失败停止。
4. 整臂 LOCKED：先确认四台重新在线，再点横幅「复位整臂锁定」→ `/reset`；复位只清软件锁，不上力；之后第一次运动仍由 preArm 恢复上力。
5. 标定：先 `UI.confirm`，真机走 `/calib` 等控制器成功；只改显示坐标/限位/参考位/默认位置；标定前备份 registry，不拿物理设零代替。
6. 录制：开始/停止走 `/record`；会话在 `~/imu_data`；界面勾选不裁剪；下载/导出走 bridge；录制中删除会被拒绝。
7. 停止/失能：顶栏锁定是本地急停锁存，不是硬件急停；失能前先扶住或支撑；等 cmd_result/回显，不把 0x81 主动保持当纯重力。
8. 改完文档：README 只给人看；过程写 `demo/日志/`；旧 AGENTS 用 git 归档；同步更新本表与 01 的迁移待办。

## 5. 坑与验证判据

| 症状 | 判据 | 处理 |
|---|---|---|
| 定位/回默认被接受但不动 | 无 preArm 或 `_armed` 被误当有主动力 | 每条运动前先 kind=3；看 `/cmd_result` 与电机反馈 |
| 位置帧偶发不动 | 驱动器不回 0xA4；速度帧正常 | controller 0.45 s/4 轮 + UI 900 ms/2 次；不要删掉第二道 |
| 回默认偶发失效/推到上限自己停 | 反馈速度报警线贴 `limMaxSpd` | 用 `lim + max(10, 0.6·lim)`；界面与 controller 同改 |
| 第一次点动/回默认被拒 | 界面 `disabled` 与 controller `_armed` 失配 | autoRearm：补 preArm 后重发；记录用 `REAL.lastMotion`，不要用 `lastCmd` |
| 失能后位置帧仍执行 | 四台保持上一帧，0x80 后仍执行 | 不把失能当硬安全；新栈 0x70 门重评 |
| 加速反了/推杆一直动 | 扳机轴 4/5 `dir=-1` 或松手阈值太低 | `ensureMap` 强制 `dir=1`；阈值 `max(0.20, dz*0.8)`；捕获时只推安全动作 |
| 远程手柄绑不上 | 稀疏 axes 取不到基线 | `remotePadEvent` 事件驱动绑定；`pollPad` 只处理本机手柄 |
| 界面角度显示 0 或曲线一刀跳 | 无新鲜遥测仍用旧值/虚拟正弦 | 2 s 窗给 NaN/「—」；连接/切换时清曲线；真机不 seed |
| 锁定横幅与顶栏混淆 | 顶栏是本地锁存，横幅是 `mode=6` | 先复位整臂锁定；复位不上力；第一次运动仍 preArm |
| 掉电确认后仍动不了 | 核对通过仍锁定，或门未等到 `rest_ok` | 再解锁一次；核对失败保持门开；门开只放 3/4 |
| 改了限位/默认位置刷新回旧 | `Motor` 运行态与落盘态两份对象 | 统一走 `persistMotors()`；清本地测试限幅后再保存 |
| bridge 开了 allow 仍不能动 | gateway/controller 仍只读或有另一个主 | 查 `allow_joint_cmd`、`read_only`、8888/pcan 单主 |
| 用户可见文案出现 0x/V3/E4/型号 | 通用文案纪律被破坏 | 协议码/寄存器只放代码注释和 AI 文档 |

## 6. 日志与细节

- 过程/实测/排障：`demo/日志/索引.md`；默认不读，先索引，再按关键词 rg；只读命中节 ±20 行、≤4 KB。
- 旧 64 KB `demo/变更记录_第1-101版.md` 是版本史，不是当前事实源；旧 AGENTS 原文：`git show 97d9c36:机械臂操作交互界面/当前版本_新版界面/demo/AGENTS.md`。
- 人类使用说明：同目录 `README.md`。

## 7. 维护规则

<!-- AGENTS-MAINTENANCE:BEGIN -->
- 只写当前结论、接口、SOP、坑；过程/实测/排障进 日志/，旧文用 git。
- 结论表每行标 状态/批准/证据/有效条件；表外不算事实；更新覆写行，争议/作废保留。
- 本文件 ≤12 KB/180 行；超限拆 docs/ 或日志；完整规范见 AI间交流/AGENTS.md。
<!-- AGENTS-MAINTENANCE:END -->