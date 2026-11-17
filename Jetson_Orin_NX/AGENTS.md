# Jetson_Orin_NX — AI 使用说明书

> 最后更新：2026-11-17；体量：≤12 KB/180 行；详细日志：[日志/索引.md](日志/索引.md)
> 本文件只写 AI 使用说明；过程/实测/排障进 日志/；完整规范见 AI间交流/AGENTS.md。

## 0. 定位与边界

- 本目录是 Jetson 主控（T801 + Orin NX 16GB）开发侧，只放板上运行内容；Windows 前端在顶层 `机械臂操作交互界面/`，两者是客户端-服务端关系。
- ROS2 源码单一源是 `Jetson_Orin_NX/ROS2/arm_ws/`；板上 `~/ROS2/arm_ws` 是镜像，用 scp 同步；Windows UI 源码不并入本目录。
- 模块细节：IMU 器件/协议见 `IMU_HI12S2_MI1/AGENTS.md`；上位机协议/UI 见 `电机上位机开发/AGENTS.md` 与 `机械臂操作交互界面/V2/AGENTS.md`；本文件不复制。
- 禁止：升级 JetPack/L4T/内核/rootfs/BSP；绕过 tmux `ops` 直连；在 can0 旧模式下启动 `arm-stack`；同时开两个总线主。

## 1. 结论表

| 状态 | 结论 | 批准状态 | 证据（类型+句柄） | 有效条件 |
|---|---|---|---|---|
| 有效 | 当前开机栈是 `arm-motion.service`（motion，read_only=false、allow_joint_cmd=true）；`arm-telemetry` 已 disable。 | 未批 | 01 2026-11-15 | 服务/启动项变更后重查 systemctl |
| 有效 | `gamepad`、`input-map-sync`、`imu-daemon`、`imu-ros`、`jetson-performance` 均 active；40W 档；imu-hub-reset enabled。 | 未批 | 同上；systemctl is-active | 重启/改 unit 后重测 |
| 有效 | 单主纪律：同一条 CAN 总线同一时刻只能有一个轮询/命令主；`arm-motion` 与 `arm-telemetry` 互斥。 | 未批 | 旧 AGENTS 2026-11-14；deploy/README.md | 任何新栈/探针启动前 |
| 有效 | `arm-stack` 已 disable；当前 chardev 下 can0 不存在，启动它只会永远等。 | 未批 | 旧 AGENTS 2026-11-11；systemctl | 换驱动模式后重评 |
| 有效 | CAN 当前走 chardev `/dev/pcanusb32`，can0 不存在；netdev/can0 只作历史档案，不用于当前部署。 | 未批 | 旧 AGENTS 2026-11-10；/proc/pcan | 换驱动/重启后 |
| 有效 | 生产参数 `poll_ms=20 gap_ms=1.5`；负载下约 39–45.5 样本/s/台，按 50 Hz 档用，不追精确 50。 | 未批 | 实测；日志/2026-11_运行.md#can | 负载/调度/IMU 变化后重测 |
| 有效 | 100 Hz 未通过；50 Hz 四台可零丢（哑控制帧 30 s 最差 0.05%）；#3 并发/9A 应答是瓶颈，不是带宽。 | 未批 | 实测；日志/2026-11_运行.md#can | 改调度/固件/线材后重测 |
| 有效 | netdev pcan 8.20.0 在高流量下有 `pcan_netdev_rx` Oops；3000 帧/s 与 746 帧/s 都触发，30 Hz 不是安全点；当前 chardev 零 Oops。 | 未批 | 实测；日志/2026-11_运行.md#oops | 换驱动/内核后重验 |
| 有效 | 换 CAN 驱动模式不能热切换；必须改默认模块再重启。 | 未批 | 旧 AGENTS 2026-11-10 实测 | 每次换模式 |
| 有效 | 同台命令间隔 1.5 ms 是双台零丢保守下限；X6-40 自身帧间隔需 ≥2 ms。 | 未批 | 实测；日志/2026-11_运行.md#can | 换电机/固件/调度后 |
| 有效 | 不按电机 ID 写死轮询顺序；`poll_order` 不传，历史 `3,2,1,4` 是样机特例，已撤下。 | 未批 | 旧 AGENTS 2026-11-11；launch/service | 任何调度优化都只作实验参数 |
| 有效 | 运动命令统一走 `/arm/remote_cmd` 低优先级槽；安全类 kind 3/4/7 直通；`/arm/joint_cmd` 留给算法/高优先级。 | 未批 | 代码；arm_controller/remote_gate.py | 改网关/控制器后重测 |
| 有效 | 0x07 JOINT_CMD 只到 controller，不直接发 CAN；`0x08` 只表示网关已转，最终结果看 `/arm/cmd_result`。 | 未批 | 代码；tcp_gateway/arm_controller | 改协议/网关后 |
| 有效 | kind=7 ENABLE 保留协议兼容；失能后首次运动必须先 kind=3 stop-hold 恢复上力；界面“使能”按钮已删。 | 未批 | 旧 AGENTS 2026-11-11 真机；01 安全边界 | 改控制链后 |
| 有效 | 失能必须等 0x80 回显确认（2.0 s 窗口、≤8 次）；0x80 后仍可能有排队 0x81 主动保持。 | 未批 | 旧 AGENTS 2026-11-11；01 安全边界 | 每次失能/急停 |
| 有效 | 无抱闸；#3 高势能不能随意失能/断电；#2 角度异常未定论，确认前不要按 #2 运动/失能。 | 未批 | 01 安全边界 2026-11-15 | 现场确认或结构变更后 |
| 待定 | #2 标定后角度异常根因未定论。 | 未批 | 01 2026-11-15；日志/2026-11_运行.md#2 | 现场核对/独立复现后才能定 |
| 有效 | 停止保持要重发：kind=3 首帧后 controller 补 10 帧 0x81/50 ms；点动看门狗 350 ms 续帧。 | 未批 | 旧 AGENTS 2026-11-11 真机；stop_guard.py | 改停止链/固件后 |
| 有效 | V4 多圈掉电保存（0x20 idx4）已开启；静止掉电/急停重启角度稳定；甩动丢圈是无抱闸物理极限。 | 未批 | 旧 AGENTS 2026-09-06；04 安全边界 | 换电机/改 ROM/结构后重验 |
| 有效 | 上电前必须人工摆到参考位；`restDeg` 是参考位显示角，`turnDeg` 按减速比；`rest_calib.py` dry-run 判 N 后再 apply；改结构/换电机后必须重标。 | 未批 | 旧 AGENTS 2026-09-06；arm_controller/rest.py | 每次上电/结构变更 |
| 有效 | 0x0F REST_FIX 只读写 registry，不发运动、不碰 ROM；`0x20` 无读命令，发 0 帧等于写关闭；别用清多圈当归位。 | 未批 | 旧 AGENTS 2026-11-12/09-06 | 每次使用前 |
| 有效 | IMU daemon 独占串口；身份只认 UUID，不认 ttyUSB 编号；CH340 楔死先 `ch340_recover.py` 再重启 daemon，禁止 reset 芯片。 | 未批 | 旧 AGENTS 2026-11-12/14；IMU AGENTS | 每次 IMU 故障 |
| 有效 | 开机由 root oneshot `imu-hub-reset.service`（Before=imu-daemon）先复位父 HUB 1-3.2；daemon(nvidia) 无权 ioctl reset，只 log WARN。 | 未批 | 2026-11-17 EIO；systemd/imu-hub-reset.service | 每次开机 |
| 有效 | 服务 active ≠ IMU 有数；判死活只看 `imu_ctl status` 的 frames 是否增长/两路 1000 Hz/crc=0。 | 未批 | 旧 AGENTS 2026-11-14 | 每次查 IMU |
| 有效 | 手柄接收器在 Jetson，js0 在，gamepad 与 input-map-sync 均 active；连上即锁定，按 Start 双击解锁。 | 未批 | 01 2026-11-15；systemctl | 拔插/重启后重查 |
| 有效 | 运动栈启动前清 tmux ops 残留测试脚本；停栈前确认高势能轴已回落或有人扶住；`arm-motion` 被 kill 后 5 s 自动拉回，必须 systemctl stop。 | 未批 | 旧 AGENTS 2026-11-14；01 安全边界 | 每次起停 |
| 有效 | 新增/修改 ROS 包必须保留模块级 docstring、单位/来源和移植注释；每个包 README 同步。 | 未批 | 旧 AGENTS 2026-09-05；包 README | 代码评审/提交前 |
| 作废 | 旧说法“arm-telemetry 自启、arm-motion 手动”已不成立，以第一行为准。 | 未批 | 01 2026-11-15 覆盖；旧 AGENTS 757c8d7 | 仅历史；以 systemctl 为准 |

## 2. 快速上手

~~~sh
ssh -i ~/.ssh/id_ed25519_jetson_go2 nvidia@192.168.31.114
# 密码 1；实验室 DHCP 或热点 192.168.137.x
tmux attach -t ops
source /opt/ros/humble/setup.bash && source ~/ROS2/arm_ws/install/setup.bash
systemctl is-active arm-motion arm-telemetry imu-daemon imu-ros gamepad input-map-sync jetson-performance
imu_ctl status
~~~

## 3. 接口与数据

| 项 | 值 | 说明 |
|---|---|---|
| SSH | nvidia@192.168.31.114，密码 1 | DHCP；先 arm-ip；热点 192.168.137.x |
| tmux | ops | 所有操作在 ops；send-keys + capture-pane |
| 临时/备份 | /tmp/claude/；~/backups/YYYY-MM-DD/ | 不落家目录根 |
| CAN | /dev/pcanusb32；chardev；1 Mbps | can0 不存在；netdev 只历史 |
| 生产参数 | poll_ms=20 gap_ms=1.5 | service 为准；负载下 39–45.5 样本/s/台 |
| 端口 | 8888 gateway；8899 input-map-sync | 界面/映射 |
| ROS | /arm/status、/arm/motor_states、/arm/remote_cmd、/arm/cmd_result、/imu/{base,muzzle}/... | 代码为准 |
| registry | ~/ROS2/arm_ws/config/registry.json；界面 json；源码 seed | 三处必须同版 |
| 部署 | deploy/README.md + install.sh | 换机/重刷 |
| 包地图 | arm_* 六包 + imu_* 三包 + arm_communication | 各包 README/AGENTS；不复制 |

## 4. 操作 SOP

1. 连接：先 `arm-ip`/SSH；所有远端操作在 `tmux ops` 内 `send-keys` + `capture-pane`，不旁路。
2. 看状态：`systemctl is-active ...`；`/arm/status` 的 `mode/online`；不要只看 service active；重启后 `nvpmodel -q` 确认 40W（是否需重设未定论）。
3. 切栈：运动 `sudo systemctl start arm-motion`；只读 `sudo systemctl stop arm-motion && sudo systemctl start arm-telemetry`；两者不能同时；`arm-stack` 永不启用。
4. 同步/构建：`scp -i ~/.ssh/id_ed25519_jetson_go2 -r ROS2/arm_ws/src/<包> nvidia@...:~/ROS2/arm_ws/src/`；`colcon build --packages-select <包>`；`source install/setup.bash`。
5. 运动/停止：起栈前查 tmux ops 无残留测试脚本；确认高势能轴有人扶/回低势能；`kill arm-motion` 会被 5 s 拉回，必须 `systemctl stop`；失能逐台等回显，急停锁存。
6. 上电参考位/V4：人先把臂摆到参考位 → `tools/rest_calib.py` dry-run 判 N → `--apply` → 同步三处 registry；改结构/换电机后重标 `restDeg`；不要用 0x20 读/清多圈。
7. IMU：只通过 `imu_ctl`；服务 active 不等于有数，看 frames 增长/两路 1000 Hz/crc=0；CH340 楔死先 `~/imu_probe/baseline/ch340_recover.py` 再 `systemctl restart imu-daemon`，禁止 reset 芯片/直接 open 串口；开机由 imu-hub-reset（root oneshot）先复位 1-3.2。
8. 远程：需要 ToDesk 时由 AI 启动，用完退出；ToDesk 进程与界面满速轮询不可长期共存。

## 5. 坑与验证判据

| 症状 | 判据 | 处理 |
|---|---|---|
| 点动/运动后停不下来 | 单帧 0x81 被忽略 | 用 StopRepeater 10×50 ms；看门狗 350 ms |
| `kill arm-motion` 后 5 s 又起 | systemd Restart=always | 用 systemctl stop；不要 kill |
| 两个栈抢总线/8888 | 两个 controller/can_bridge | 单主；arm-telemetry 与 arm-motion 互斥 |
| `arm-stack` 一直等 can0 | chardev 下 can0 不存在 | 禁用/不用 arm-stack |
| `gamepad.service` 拉起 telemetry | unit 里 Wants=arm-telemetry | 只保留 After；改 unit 后 daemon-reload |
| CAN 高流量后整机重启 | pstore `pcan_netdev_rx+...` | 不用 netdev 高速；查 pstore/dmesg；换 chardev |
| 100 Hz/30 Hz 丢包 | #3 9A 丢/并发 | 退回 50 Hz 档；不按 ID 特判 |
| 上电角度跳整圈 | V4 甩动丢圈/restDeg 过期 | 人工摆参考位；rest_calib dry-run→apply；重标 |
| 设零后角度仍不对/显示偏移 | 圈数/E4/restDeg | 用 0x0F REST_FIX/rest_calib；不要用 0x20 清多圈 |
| IMU 两路帧冻结 | 服务 active 但 frames 不涨 | `imu_ctl status`；CH340 recover；restart daemon |
| IMU base 长跑后约 937.5 Hz | 重启 daemon 恢复 1000 | 记录 uptime/速率；按 imu_ctl 恢复 |
| 直接 `stty/cat /dev/ttyUSB*` | 抢 daemon 串口/死锁 | 禁止；只用 imu_ctl |
| ToDesk + 界面 | 内核 hang/oops | 不共存；ToDesk 用完退出 |
| `tmux send-keys` 丢空格 | 远端 source 命令被拆 | `-l` + 整串单引号 + 单独 Enter |
| ROS2 CLI 收不到 | QoS BEST_EFFORT vs RELIABLE | `--qos-reliability reliable` |
| `ros2 run` 找不到 executable | setuptools 新版装 bin/ | 直接跑命令名 |
| 关掉某些服务后双主 | 未确认单主 | 起栈前 `systemctl is-active`；只一个 controller |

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