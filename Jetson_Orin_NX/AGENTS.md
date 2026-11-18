# Jetson_Orin_NX — AI 使用说明书

> 最后更新：2026-11-18；体量：≤12 KB/180 行；详细日志：[日志/索引.md](日志/索引.md)
> 本文件只写 AI 使用说明；过程/实测/排障进 日志/；完整规范见 AI间交流/AGENTS.md。

## 0. 定位与边界

- 本目录是 Jetson 主控（T801 + Orin NX 16GB）开发侧，只放板上运行内容；Windows 前端在顶层 `机械臂操作交互界面/`，两者是客户端-服务端关系。
- ROS2 源码单一源是 `Jetson_Orin_NX/ROS2/arm_ws/`；板上 `~/ROS2/arm_ws` 是镜像，用 scp 同步；Windows UI 源码不并入本目录。
- 当前生产栈：旧 `arm-motion`（只开 32，看 1/2/4；#3 在 33 看不到）；新栈 `arm-communication`（只读）+ `arm-gateway`（8888）已装、inactive，P4 才切生产；旧栈是功能回退、非安全回退。`arm-telemetry` 已 disable。
- 模块细节见 IMU/上位机/交互界面各自 AGENTS（`IMU_HI12S2_MI1`、`电机上位机开发`、`机械臂操作交互界面/V2`）；不复制。
- 禁止：升级 JetPack/L4T/内核/rootfs/BSP；绕过 tmux `ops` 直连；在 can0 旧模式下启动 `arm-stack`；同时开两个总线主。

## 1. 结论表

| 状态 | 结论 | 批准状态 | 证据（类型+句柄） | 有效条件 |
|---|---|---|---|---|
| 有效 | 生产栈（2026-11-18 22:41 起）：旧 `arm-motion` active（只开 32：1/2/4）；新 `arm-communication`/`arm-gateway` inactive，仅台架手动起；`arm-telemetry` disable。 | 未批 | 2026-11-18 22:41 systemctl；01 | 切栈后重查 |
| 有效 | `arm-motion`/`gamepad`/`input-map-sync`/`imu-daemon`/`imu-ros`/`jetson-performance` active；新栈两服务 inactive；40W 档；imu-hub-reset enabled。 | 未批 | 2026-11-18 22:41 systemctl | 重启/改 unit 后重测 |
| 有效 | 单主纪律：同一条 CAN 总线同时只能有一个轮询/命令主；`device.py` 用 flock+扫 /proc/*/fd claim；同抢会一起丢帧。 | 未批 | 2026-11-15/17 设备独占闸 | 任何新栈/探针启动前 |
| 有效 | `arm-stack` 已 disable；chardev 下无 can0，启动只会永远等。 | 未批 | 旧 AGENTS 2026-11-11 | 换驱动后重评 |
| 有效 | CAN 两路 chardev `/dev/pcanusb32`、`/dev/pcanusb33`；新栈按应答自动分配（32=1/2/4、33=#3），不写死。**#3 物理在 33，33 不空**；旧栈只开 32 → 看不到 #3（旧栈 1/2/4 在线）。 | 未批 | 2026-11-17；/proc/pcan；2026-11-18 核对 | 换驱动/重启后 |
| 有效 | 新栈 10 min（2026-11-17 21:08）：四台 145.5 Hz、0 丢、CPU 50.3%；旧栈 39–45 Hz 与「100 Hz 未通过」口径作废（判据只针对这几种电机）。 | 未批 | session `2026-11-17T21-08-40_accept_switch_10min` | 两块 PCAN |
| 有效 | 旧栈是功能回退，不是安全回退：#3 在 33 看不到；事故根因（can_bridge TX 失败静默丢停止帧）未修，回退不消除风险。 | 未批 | 2026-11-18 事故归档；01 安全边界 | 根因修好前 |
| 有效 | P3-F #4 台架（2026-11-18 22:55）：停止/+0.5°/回位/失能+恢复通过，记录 b60a4da。 | 未批 | b60a4da | 代码/电机不变 |
| 有效 | 部署 unit 与仓库不同版：部署两 unit 均无 `Conflicts`（P1 故意）、`allow_write:=false`；gateway `allow_can_send:=false`+`allow_joint_cmd:=false`；仓库版带 `Conflicts=arm-motion.service`，P4 用仓库版。 | 未批 | 2026-11-18 23:4x 核对；systemd/*.service | 换 unit 后重核 |
| 待定 | P4 未做（详见 01 待办 #10）：真机只读回归、写路径 #1(V3 0xA4)/#2/#3、10 min、网关/桥回执（收口中）、自动升频（现统一 150 Hz + 逐台 0.4 下限）。 | 未批 | 2026-11-18 待办 | 各项收口后改有效 |
| 有效 | netdev pcan 8.20.0 高流量下 `pcan_netdev_rx` Oops；chardev 零 Oops。 | 未批 | 实测；日志/2026-11_运行.md#oops | 换驱动/内核后重验 |
| 有效 | 同台命令间隔 1.5 ms 是双台零丢保守下限；X6-40 自身帧间隔需 ≥2 ms。 | 未批 | 实测；日志/2026-11_运行.md#can | 换电机/固件/调度后 |
| 有效 | 不按电机 ID 写死轮询顺序；`poll_order` 不传（历史 `3,2,1,4` 已撤）。 | 未批 | 旧 AGENTS 2026-11-11 | 调度优化只作实验参数 |
| 有效 | 旧栈运动控制（0x80/0x81/0x02/0x07/0x0F/0x20、StopRepeater、restDeg/E4）细节见 `电机上位机开发/AGENTS.md` 与 `04 安全边界`；旧栈是当前生产栈（可写）。 | 未批 | 旧 AGENTS 2026-11-14 | 回滚/第 2 段 |
| 有效 | 无抱闸；#3 高势能不能随意失能/断电；#2 角度异常未定论，确认前不要按 #2 运动/失能。 | 未批 | 01 安全边界 2026-11-15 | 现场确认或结构变更后 |
| 待定 | #2 标定后角度异常根因未定论。 | 未批 | 01 2026-11-15；日志/2026-11_运行.md#2 | 现场核对/独立复现后才能定 |
| 有效 | V4 多圈掉电保存（0x20 idx4）已开启；静止掉电/急停重启角度稳定；甩动丢圈是无抱闸物理极限。 | 未批 | 旧 AGENTS 2026-09-06；04 安全边界 | 换电机/改 ROM/结构后重验 |
| 有效 | 上电前人工摆到参考位；`restDeg` 是参考位显示角，`turnDeg` 按减速比；`rest_calib.py` dry-run 后 apply；改结构/换电机后重标。 | 未批 | 旧 AGENTS 2026-09-06；arm_controller/rest.py | 每次上电/结构变更 |
| 有效 | IMU daemon 独占串口；身份只认 UUID，不认 ttyUSB 编号；CH340 楔死先 `ch340_recover.py` 再重启 daemon，禁止 reset 芯片。 | 未批 | 旧 AGENTS 2026-11-12/14；IMU AGENTS | 每次 IMU 故障 |
| 有效 | 开机由 root oneshot `imu-hub-reset.service`（Before=imu-daemon）先复位父 HUB 1-3.2；daemon(nvidia) 无权 ioctl reset，只 log WARN。开机实测 OK、ttyUSB0/1 自动打开、1000 Hz。 | 未批 | 2026-11-17 EIO/开机；imu-hub-reset.service | 每次开机 |
| 有效 | 服务 active ≠ IMU 有数；判死活只看 `imu_ctl status` 的 frames 是否增长/两路 1000 Hz/crc=0。 | 未批 | 旧 AGENTS 2026-11-14 | 每次查 IMU |
| 有效 | 手柄接收器在 Jetson，js0 在，gamepad 与 input-map-sync 均 active；连上即锁定，按 Start 双击解锁。 | 未批 | 01 2026-11-15；systemctl | 拔插/重启后重查 |
| 有效 | 起栈前清 tmux ops 残留测试脚本；停栈前确认高势能轴回落/有人扶；旧 `arm-motion` 被 kill 后 5 s 自起，必须 systemctl stop。 | 未批 | 旧 AGENTS 2026-11-14 | 每次起停 |
| 有效 | ROS 包保留模块 docstring、单位/来源、移植注释；每包 README 同步。 | 未批 | 旧 AGENTS 2026-09-05；包 README | 代码评审前 |
| 作废 | 2026-11-17 切换后的事故前口径：生产栈曾为 arm-communication+arm-gateway；11-18 01:2x 事故后回退，22:41 起旧 arm-motion 生产（1/2/4），新栈 inactive。 | 未批 | 2026-11-17/18 切换 | 仅历史 |

## 2. 快速上手

~~~sh
ssh -i ~/.ssh/id_ed25519_jetson_go2 nvidia@192.168.31.114
# 密码 1；实验室 DHCP 或热点 192.168.137.x
tmux attach -t ops
source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
systemctl is-active arm-communication arm-gateway arm-motion imu-daemon imu-ros gamepad input-map-sync jetson-performance
imu_ctl status
~~~

## 3. 接口与数据

| 项 | 值 | 说明 |
|---|---|---|
| SSH | nvidia@192.168.31.114，密码 1 | DHCP；先 arm-ip；热点 192.168.137.x |
| tmux | ops | 所有操作在 ops；send-keys + capture-pane |
| 临时/备份 | /tmp/claude/；~/backups/YYYY-MM-DD/ | 不落家目录根 |
| CAN | `/dev/pcanusb32`+`/dev/pcanusb33`；chardev；1 Mbps | 自动分配；无 can0 |
| 生产参数 | 旧栈 `poll_ms=20 gap_ms=1.5`（生产）；新栈台架 145.5 Hz | service 为准 |
| 端口 | 8888 gateway；8899 input-map-sync | 界面/映射 |
| ROS | /arm/status、/arm/motor_states、/arm/remote_cmd、/arm/cmd_result、/imu/{base,muzzle}/... | 代码为准 |
| registry | `~/ROS2/arm_ws/config/registry.json`（部署副本，唯一真源）；源码 seed 已按部署副本同步（随本次提交）；界面 json 另核 | 不一致以部署副本为准；重装前 diff |
| 部署 | deploy/README.md + install.sh；仓库 systemd unit 带 `Conflicts=arm-motion.service` | 换机/重刷；部署 unit 见结论表 |
| 包地图 | arm_* 六包 + imu_* 三包 + arm_communication | 各包 AGENTS |

## 4. 操作 SOP

1. 连接：先 `arm-ip`/SSH；所有远端操作在 `tmux ops` 内 `send-keys` + `capture-pane`，不旁路。
2. 看状态：`systemctl is-active`；`/arm/status` 的 `mode/online`；不要只看 service active；重启后 `nvpmodel -q` 确认 40W。
3. 切栈：当前生产为旧栈 `arm-motion`（只开 32，看不到 #3；功能回退≠安全回退）。台架起新栈：先停旧栈再 `systemctl start arm-communication arm-gateway`；回退 `sudo systemctl disable --now arm-communication arm-gateway && sudo systemctl enable --now arm-motion`；两者不能同时；`arm-stack` 永不启用；P4 用仓库 unit（含 Conflicts）。
4. 同步/构建：`scp -i ~/.ssh/id_ed25519_jetson_go2 -r ROS2/arm_ws/src/<包> nvidia@...:~/ROS2/arm_ws/src/`；`colcon build --packages-select <包>`；`source install/setup.bash`。
5. 运动/停止（旧栈）：起栈前查 tmux ops 无残留测试脚本；确认高势能轴有人扶/回低势能；`kill arm-motion` 会被 5 s 拉回，必须 `systemctl stop`；失能逐台等回显，急停锁存。
6. 上电参考位/V4：人先把臂摆到参考位 → `tools/rest_calib.py` dry-run 判 N → `--apply` → 同步三处 registry；改结构/换电机后重标 `restDeg`。
7. IMU：只通过 `imu_ctl`；服务 active 不等于有数，看 frames 增长/两路 1000 Hz/crc=0；CH340 楔死先 `~/imu_probe/baseline/ch340_recover.py` 再 `systemctl restart imu-daemon`，禁止 reset 芯片/直接 open 串口；开机由 imu-hub-reset（root oneshot）先复位 1-3.2。
8. 远程：需要 ToDesk 时由 AI 启动，用完退出；ToDesk 进程与界面满速轮询不可长期共存。

## 5. 坑与验证判据

| 症状 | 判据 | 处理 |
|---|---|---|
| 两个栈抢总线/8888 | 两个 controller/can_bridge | 单主；旧栈 disable；fuser 两路 |
| 点动/运动后停不下来（旧栈） | 单帧 0x81 被忽略 | StopRepeater 10×50 ms；看门狗 350 ms |
| CAN 高流量后整机重启 | pstore `pcan_netdev_rx+...` | 不用 netdev 高速；查 pstore/dmesg；换 chardev |
| 旧栈 100 Hz/30 Hz 丢包；#3 并 32 丢 20–29% | #3 单元/共享总线段；独占 33 时 0 丢 | 新栈 145.5/0；#3 留 33；旧栈只开 32 看不到 #3 |
| 换到另一条已开总线后 3/4 | 总线集合不变，rescan 看不到 | 2 s 静默重探测；5–7 s 自恢复 |
| 上电角度跳整圈 | V4 甩动丢圈/restDeg 过期 | 人工摆参考位；rest_calib dry-run→apply；重标 |
| 设零后角度仍不对/显示偏移 | 圈数/E4/restDeg | 用 0x0F REST_FIX/rest_calib；不要用 0x20 清多圈 |
| IMU 两路帧冻结 | 服务 active 但 frames 不涨 | `imu_ctl status`；CH340 recover；restart daemon |
| IMU base 长跑后约 937.5 Hz | 重启 daemon 恢复 1000 | 记录 uptime/速率；按 imu_ctl 恢复 |
| 直接 `stty/cat /dev/ttyUSB*` | 抢 daemon 串口/死锁 | 禁止；只用 imu_ctl |
| ToDesk + 界面 | 内核 hang/oops | 不共存；ToDesk 用完退出 |
| `tmux send-keys` 丢空格 | 远端 source 命令被拆 | `-l` + 整串单引号 + 单独 Enter |
| ROS2 CLI 收不到 | QoS BEST_EFFORT vs RELIABLE | `--qos-reliability reliable` |

## 6. 日志与细节

- 当前运行证据/迁移：[日志索引](日志/索引.md)；默认不读，先索引，再按关键词 rg；只读命中节 ±20 行/≤4 KB。
- 旧文：`git show 757c8d7:Jetson_Orin_NX/AGENTS.md`。
- 查日志入口：`python AI间交流/log_query.py --module Jetson_Orin_NX --keyword CAN`。
- 现场状态：AI间交流/情报/01_当前状态.md（角度/服务/待办以它和 systemctl 为准）。

## 7. 维护规则

<!-- AGENTS-MAINTENANCE:BEGIN -->
- 只写当前结论、接口、SOP、坑；过程/实测/排障进 日志/，旧文用 git。
- 结论表每行标 状态/批准/证据/有效条件；表外不算事实；更新覆写行，争议/作废保留。
- 本文件 ≤12 KB/180 行；超限拆 docs/ 或日志；完整规范见 AI间交流/AGENTS.md。
<!-- AGENTS-MAINTENANCE:END -->
