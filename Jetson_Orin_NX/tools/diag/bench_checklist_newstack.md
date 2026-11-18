# 新栈台架检查单（单人可照做）

> 最后更新：2026-11-18
> 适用：Jetson Orin NX，arm_communication 新栈，仅台架；生产仍是旧栈 arm-motion。
> 配套脚本：`stack_preflight.sh`、`stack_start.sh`、`stack_stop.sh`（同目录）。
> 本检查单不替代代码验收；写路径未通过 task-2/4/5 修复与离线测试前，不要做写台架。

## 0. 一句话流程

只读台架（4/4、mode=6、黑匣子有段落）→ 停栈复核 → 写台架（仅 #4，单帧 0.5°，每步 0x81）
→ 停栈复核 → 起回旧栈。任何一项 FAIL 都停在原地，不绕过。

## 1. 现场与人员（逐条打勾）

- [ ] 机械臂已支撑：大臂不高举，#3 小臂在低势能位；#4 手腕下方有软垫。
- [ ] 一只手随时能按急停/断电，另一只手不碰臂；工作区无人，门关好。
- [ ] 电池满电并记录电压：__________ V（事故当晚低电可能是 32 总线 bus-off 诱因）。
- [ ] 今天只动 #4；#2 角度异常未定论，禁止对 #2 发任何写帧。
- [ ] 手机/对讲机可用；第二个人知道急停位置（即使单人操作，也要有人能到场）。
- [ ] 已知：本流程会停 arm-motion；它仍 enabled，重启会回到旧栈。

## 2. 终端与文件（上机前在 Windows 侧做）

1. 上传（Windows PowerShell，仓库根目录）：
   ``powershell
   powershell -ExecutionPolicy Bypass -File .\Jetson_Orin_NX\tools\diag\upload_stack_bench.ps1
   ``
2. 记下脚本输出的远端目录与 SHA256；Jetson 上先做语法检查：
   ``bash
   cd /tmp/claude/armgo2
   bash -n stack_preflight.sh && bash -n stack_start.sh && bash -n stack_stop.sh && echo SYNTAX_OK
   ``
3. SSH 进 tmux ops（不要旁路）：
   ``bash
   ssh -i ~/.ssh/id_ed25519_jetson_go2 nvidia@<jetson>
   tmux attach -t ops        # 没有就 tmux new-session -s ops
   ``
4. 在 ops 里再开一个 pane/window，预先放好停止脚本；主 pane 跑 start，副 pane 应急：
   ``bash
   cd /tmp/claude/armgo2
   bash stack_stop.sh --help
   ``

## 3. 只读台架（Phase A，必须先过）

### 3.1 起栈

主 pane：

``bash
cd /tmp/claude/armgo2
bash stack_start.sh --yes
``

脚本会依次：停 arm-gateway/arm-communication/arm-motion → prestart 预检 → 手动起
node（blackbox:=true，allow_write=false）→ 等 4/4 → 采 10 s → 交还终端。

### 3.2 通过判据（全部满足才算过）

- [ ] prestart/poststart 预检都是 PASS；`arm-motion`、`arm-communication`、`arm-gateway` 全 inactive。
- [ ] 恰好一个 `arm_communication.node`；两路 `/dev/pcanusb32`、`/dev/pcanusb33` 的 fuser 都只有这个 pid。
- [ ] `/arm/status`：`mode=6`，`online_ids=[1,2,3,4]`；10 s 后仍 4/4。
- [ ] 日志有 `通信节点启动`、`allow_write=False`；没有 `[ERROR]`、Traceback、`通信内核退出`。
- [ ] `~/arm_sessions/_blackbox` 最近 2 分钟有段落目录且含 `session.json`。
- [ ] `/proc/pcan` 两路 errors 与 prestart 基线一致；dmesg/journal 没有新增 pcan 错误。
- [ ] 8888 没有监听；没有第二个 node/runner。
- [ ] 观察 `/arm/motor_states` 30 s：角度不持续漂移，四台都有回包。

### 3.3 停止与回滚演练

主 pane 按 Ctrl-C（不是 kill -9）：

``text
脚本先停 node（只读不发写帧）→ 跑 poststop 预检 → 打印恢复命令
``

- [ ] poststop 预检 PASS；node 不在、fuser 空、8888 空、pcan 无新增。
- [ ] 起回旧栈验证回滚：`sudo systemctl start arm-motion`；确认 active、1/2/4 在线、#3 在 33 离线。
- [ ] 再停旧栈，准备写台架：`sudo systemctl stop arm-motion`，确认 inactive、fuser 空。

## 4. 写台架（Phase B，只动 #4）

> 前置：Phase A 全过；task-2/4/5 的写路径修复已合并且离线测试全绿；部署 unit 仍是
> allow_write=false（手动脚本才 true）。不满足就停，不要“先试试”。

### 4.1 单主与安全姿态

- [ ] 旧栈已停；`gamepad`、`input-map-sync` 已停（它们能往 /arm/remote_cmd 发安全类 kind，绕过 remote_motion_enabled=false）。
- [ ] 8888 没有监听（不启 arm-gateway；界面不连）。
- [ ] 两路 fuser 为空；`/proc/pcan` 无 0x80 状态位、errors 与基线一致。
- [ ] #4 手腕在低势能位、下方软垫；#3 小臂低；#2 保持不动；手在急停上。
- [ ] 本次台架的 0x81/0x80 都只对 #4；start 脚本 Ctrl-C 也只对 #4 发停止帧。
      只有 @B@stack_stop.sh --all-axes@B@ 才会向 1..4 广播 0x81；默认不用，除非已接受碰 #2/#3 的风险。

### 4.2 起写栈

``bash
cd /tmp/claude/armgo2
bash stack_start.sh --mode write
# 看到 WRITE-BENCH-4 提示后，原样输入：WRITE-BENCH-4
``

判据（比只读多三条）：

- [ ] 日志 `allow_write=True`；`remote_motion_enabled=False`；`blackbox=True`。
- [ ] `/arm/status`：`mode=1`（MANUAL），`online_ids=[1,2,3,4]`。
- [ ] 写模式预检 PASS：gamepad/input-map-sync inactive；8888 空；恰好一个 node；两路 fuser 只属于它。

### 4.3 单帧步进（每次只做一步，做完立即 0x81）

先在另一个 pane 读当前角（只读）：

``bash
source /opt/ros/humble/setup.bash
source ~/ROS2/arm_ws/install/setup.bash
ros2 topic echo /arm/motor_states --once --qos-reliability reliable
``

记录 #4 当前角：__________ °；确认 #1/#2/#3 不在本次动作范围。

第 1 帧：0x81 停止保持（kind=3）只对 #4

``bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 1001, motor_id: 4, kind: 3, deg: 0.0, spd_dps: 0.0}"
``

- [ ] 200 ms 内没有异常；#4 角不变或只做保持；#1/#2/#3 不动。
- [ ] 黑匣子里能看到 0x81 的 TX 与 0xA4 一类回包；记录 seq。

第 2 帧：0.5° 小步（kind=1，只对 #4）

``bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 1002, motor_id: 4, kind: 1, deg: <当前角+0.5>, spd_dps: 5.0}"
``

- [ ] 只动 #4，幅度约 0.5°；方向与符号符合预期；没有其他轴联动。
- [ ] 立即回一帧 0x81（seq 1003，kind=3，#4）。
- [ ] 读 `/arm/motor_states`：角度变化与命令一致；error 字段当前恒 0，不能当安全证据。

第 3 帧：可选 0x80 失能（kind=4，只对 #4）

只有在“确认 #4 已 0x81、手腕在低势能位、下方有软垫”后才做：

``bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 1004, motor_id: 4, kind: 4, deg: 0.0, spd_dps: 0.0}"
``

- [ ] 只对 #4；绝不把 motor_id 改成 1/2/3。
- [ ] 记录失能后的现象（是否还有保持力、是否被重新上力）。
- [ ] 恢复序列仍未定论：0x80→0x81→0x70=3（且 0x9A err=0）→0xA4；读不到 runmode=3 就停，不要猜。

### 4.4 原始帧怎么看（没有 candump）

chardev 方案没有 can0/candump；不要试图装 socketcan 或抓 can0。原始帧看：

- `~/arm_sessions/_blackbox/<最近段落>/motors.bin`（ARMREC01，22 B/条：u64 t_ns、u32 can_id、u8 dlc、u8 flags、8 B data；flags bit0=发送）。
- 同目录 `session.json`、`report.json`；需要长录时用 `--record` 另开会话，重要会话 `arm_session keep`。
- 用离线脚本按上面格式复算 0x92/0x9A/0xA4；不要用“界面显示正常”代替原始帧。
- 0x9A 错误字、0x70 runmode 必须从原始帧读并记录；`/arm/motor_states.error` 当前恒 0，不可信。

## 5. 失败处置（fail-closed，不猜）

| 现象 | 立即动作 | 之后 |
|---|---|---|
| 角度持续漂移/异响/冒烟 | 物理急停或断电 | 不要用软件“再发一帧试试” |
| 停止帧发布失败/超时 | 物理急停/断电 | 确认无运动后 `bash stack_stop.sh --force-kill` |
| node 自己退出/崩溃 | 手离开，急停待命 | 读日志尾部；不要立刻重启 |
| `/proc/pcan` errors 增加或出现 0x80 状态位 | 停栈 | 查上一次事故/驱动；未清干净不做台架 |
| 发现两个 node / fuser 多 pid / 8888 有监听 | 停新栈 | 先查单主；不要“先跑完再说” |
| 4/4 不齐、mode 不对 | 停栈 | 查 registry/总线/驱动；不要手改代码绕过 |
| 黑匣子没有段落 | 停栈 | 没有原始帧就不做写动作 |

停止命令优先级：

1. 主 pane Ctrl-C（先 0x81，再可选 0x80 #4，再停 node）。
2. 主 pane 无响应：副 pane `bash stack_stop.sh --now`（急停假定已做）。
3. 已物理断电/确认无运动：`bash stack_stop.sh --force-kill`。

## 6. 收尾与恢复生产

- [ ] `stack_stop.sh` 的 poststop 预检 PASS（或 `--now` 后人工复核）。
- [ ] `/proc/pcan` 两路无新增错误；8888 空；fuser 空。
- [ ] 起回旧栈：`sudo systemctl start arm-motion`；确认 active、1/2/4 在线、#3 在 33 离线。
- [ ] 不 enable 新栈；不改 unit；不 commit。
- [ ] 记录：日期/操作者/电池电压/基线文件/黑匣子段落/日志路径/每步结果/异常。

## 7. 本检查单不覆盖

- 新栈写路径的代码正确性（0x80 后位置帧不执行、0x88 无效、_send 返回值/静默 False）——待 task-2/4/5。
- `/arm/motor_states.error` 恒 0 的修复——待 task-4；在此之前 0x9A 错误字只能靠黑匣子。
- 旧栈与新栈的跨进程总线互斥（chardev 只有进程内 flock）——预检是尽力而为，不能替代物理单主。
- 生产切换、开机自启、回滚 unit 的 enable/disable 决策——不在本单范围；unit 建议见
  `systemd/arm-communication.service.recommendation.md`。
