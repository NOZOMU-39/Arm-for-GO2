# 新栈台架检查单（单人可照做）

> 最后更新：2026-11-18（v2）
> 适用：Jetson Orin NX，arm_communication 新栈台架；生产仍是旧栈 arm-motion。
> 配套文件（同目录，上板前用 upload_stack_bench.ps1 一起上传）：stack_preflight.sh、stack_start.sh、stack_stop.sh、acceptance_10min.sh、single_master_preflight.sh、本文件。
> 口径：命令与参数都取自上述脚本的当前版本（2026-11-18 核对）；脚本没有的参数不写。19 条界面路径的「期望现象」来自 2026-11-18 P3E 静态审计（未连 Jetson），本轮是第一次按表实测——与表不符就照实记录，不要改口径去凑。

## 0. 一句话流程

上板前核对（unit / 网关 / registry / 单主）→ Phase A 只读（19 条路径 + 回执三层 + 10 min 验收）→ 回滚旧栈 → Phase B 写路径四阶段（#4 → #1 → #2 → #3；上一阶段不过不进下一阶段；每阶段结束回滚旧栈）→ 收尾。
任何一项 FAIL：停在原地，按第 5 节处置，不绕过、不「先跑完再说」。

**证据口径**：通过 = 记录到期望现象，且有日志/原始帧/截图之一；没有证据 = 未验证，不算通过。

## 1. 上板前（只读核对与准备，不改变任何服务状态）

### 1.1 上传脚本（Windows，仓库根）

~~~powershell
powershell -ExecutionPolicy Bypass -File ./Jetson_Orin_NX/tools/diag/upload_stack_bench.ps1 -Target nvidia@192.168.31.114
~~~

- [ ] 预期：6 个文件 SHA256 一致，远端 `bash -n` 全过。
- [ ] 远端目录 `/tmp/claude/armgo2` 当前为空（2026-11-18 核对）；没上传就起栈 = 可能用的是旧脚本。

Jetson 侧再手查一遍：

~~~bash
cd /tmp/claude/armgo2
ls -1
bash -n stack_preflight.sh && bash -n stack_start.sh && bash -n stack_stop.sh \
  && bash -n acceptance_10min.sh && bash -n single_master_preflight.sh && echo SYNTAX_OK
~~~

### 1.2 部署 unit（只读，不改）

~~~bash
systemctl cat arm-communication | grep -E 'allow_write|blackbox|Conflicts'
systemctl cat arm-gateway | grep -E 'allow_can_send|allow_joint_cmd|Conflicts'
~~~

- [ ] 预期 node：`allow_write:=false`、`blackbox:=true`，**没有** `Conflicts=` 行。
- [ ] 预期 gateway：`allow_can_send:=false`、`allow_joint_cmd:=false`，**没有** `Conflicts=` 行。
- [ ] 出现 `allow_write:=true` 或 `allow_joint_cmd:=true` → 停，别上板。
- 说明：部署 unit 无 `Conflicts` 是 P1 期故意的；仓库版两 unit 都有 `Conflicts=arm-motion.service`，P4 切生产才用仓库版。**不要拿仓库 unit 覆盖部署版**，也不要因为「没有 Conflicts」就判定异常。
- 把两条命令的实际输出贴进当天记录。

### 1.3 部署 registry 是唯一真源

~~~bash
sha256sum ~/ROS2/arm_ws/config/registry.json
python3 - <<'PY'
import json, pathlib
p = pathlib.Path.home() / "ROS2/arm_ws/config/registry.json"
for m in json.loads(p.read_text()):
    print(m["id"], m["name"], m["proto"], "E0=", m.get("E0"), "E4=", m.get("E4"),
          "restDeg=", m.get("restDeg"), "lim=", m.get("limMinDeg"), m.get("limMaxDeg"))
PY
~~~

- [ ] 记下 sha256：____________________
- [ ] 对照（2026-11-18 仓库种子；部署副本是唯一真源，不拿仓库覆盖）：
  - #1 基座云台Yaw V3 gear6 dir-1 E0=-92.94 E4=0 lim -91..91
  - #2 大臂Pitch V43 gear1 E4=310.28 restDeg=93.74 lim -40..95
  - #3 小臂Pitch V43 gear1 E4=-169.93 restDeg=-170.85 lim -171..90
  - #4 手腕Pitch V44 gear1 E4=-0.01 restDeg=21.67 lim -124..85
- [ ] 与上表不一致 → 记录差异并确认是不是近两天的标定改动；**未确认前不动写路径**。
- 原则：部署副本优先；仓库 `src/arm_controller/config/registry.json` 只是种子。换机/重装前先 diff，绝不反向覆盖。

### 1.4 现场与人员（逐条打勾）

- [ ] 机械臂已支撑：大臂不高举；#3 小臂在低势能位；#4 手腕下方有软垫。
- [ ] 一只手随时能按急停/断电，另一只手不碰臂；工作区无人，门关好。
- [ ] 电池满电并记录电压：__________ V（2026-11-18 21:03 台架后曾因低电四台掉线）。
- [ ] 本次只做当天阶段允许的轴：
  - Phase A：任何轴都不发写帧；
  - B1：只 #4；
  - B2：只 #1；
  - B3：只 #2；
  - B4：只 #3，且用户本人在场。
  未到对应阶段，不碰该轴；#2 在 B3 前禁止任何写帧。
- [ ] 手机/对讲机可用；第二个人知道急停位置（即使单人操作，也要有人能到场）。
- [ ] 已知：本流程会停 `arm-motion`（生产栈）；它仍 enabled，重启会回到旧栈。从 2.1 停旧栈开始，到 2.8/3.x 收尾之前，生产是停的。

### 1.5 单主预检（判据；实际执行在 2.1 的空窗）

**为什么不在 1.5 直接跑**：旧栈 `arm-motion` 正在跑，必然占着 `/dev/pcanusb32`，`Conflicts` 检查也过不了；只有「旧栈已停、新栈未起」的空窗才能拿到干净答案。所以命令放在 2.1。

- [ ] 判据（`single_master_preflight.sh` 的 FAIL 项，除已知的 unit 差异外都必须 OK）：
  - 无第二份 node/multi/runner/tcp_gateway/can_bridge；
  - 两路 `/dev/pcanusb32`、`/dev/pcanusb33` 无占用；
  - 8888 无监听；
  - gateway 参数 `allow_can_send:=false`、`allow_joint_cmd:=false`；
  - `/proc/pcan` 两路无 0x80 状态位、可读。
- [ ] 预期已知差异：部署两 unit 无 `Conflicts`，脚本会在两项 `Conflicts` 上 FAIL 并以 1 退出。这不是现场双主，是「部署副本 ≠ 仓库版」；把输出原样记下，并写一句说明。
- [ ] 若脚本意外 PASS（rc=0）：说明 unit 已换成仓库版；同样记录，不要改回去。

## 2. Phase A 只读回归（19 条路径 + 回执 + 10 min）

### 2.1 停旧栈 + 单主预检 + 起只读 node

**停旧栈前先确认 1.4 的支撑已经做好**（无抱闸，停栈后臂会失去保持）。

~~~bash
sudo systemctl stop arm-motion
sudo -v
sudo bash single_master_preflight.sh --baseline-out /tmp/claude/armgo2/pcan-before.txt; echo "rc=$?"
systemctl is-active arm-motion arm-communication arm-gateway
~~~

- [ ] 记录 rc 与关键行（预期 rc=1，仅 `Conflicts` 两项 FAIL）。
- [ ] 三服务：`arm-motion` inactive；`arm-communication`、`arm-gateway` inactive。

然后起只读 node（脚本会再停一遍三服务，并做 prestart 预检）：

~~~bash
cd /tmp/claude/armgo2
bash stack_start.sh --yes
~~~

### 2.2 只读判据（全部满足才算过）

- [ ] `prestart`/`poststart` 预检都 PASS；三服务全 inactive。
- [ ] 恰好一个 `arm_communication.node`；两路 fuser 都只有这个 pid。
- [ ] `/arm/status`：`mode=6`，`online_ids=[1,2,3,4]`；10 s 后仍 4/4。
- [ ] 日志有 `通信节点启动`、`allow_write=False`；没有 `[ERROR]`、Traceback、`通信内核退出`。
- [ ] `~/arm_sessions/_blackbox` 最近 2 分钟有段落目录且含 `session.json`。
- [ ] `/proc/pcan` 两路 errors 与基线一致；dmesg/journal 没有新增 pcan 错误。
- [ ] 8888 没有监听（此时网关还没起）；没有第二个 node/runner。
- [ ] 连续看 `/arm/motor_states` 30 s：四台都有回包，角度不持续漂移。

### 2.3 起只读网关（部署 unit）

~~~bash
sudo systemctl start arm-gateway
systemctl is-active arm-gateway
ss -ltnp | grep -E '[:.]8888' || echo NO_8888
~~~

- [ ] 预期：`arm-gateway` active；8888 只有 `tcp_gateway` 在听；参数来自部署 unit（false/false）。
- 注意：从这里开始 `stack_stop.sh` 的 poststop 预检会因 8888 占用而 FAIL。**停栈前先停网关**（2.7）。

### 2.4 界面连接与 19 条路径

Windows 侧启动桥（带 `--allow-commands`，否则按写按钮只会得到本地 403，测不到网关/控制器）：

~~~powershell
cd "E:/Work and Study Project/Program for Work and Study/Arm for GO2/机械臂操作交互界面/V2"
python real_bridge.py --allow-commands
~~~

浏览器打开界面时带 `?real=1`（按现有启动器的方式连 real bridge）。

连接后先记基线（不许跳）：

- [ ] 四台在线、mode=6；锁定横幅出现；角度开始刷新。
- [ ] 另开一个 pane 连续读四台（每台一条，30 Hz 轮转；**不要 `--once` 只读一条就下结论**）：

~~~bash
source /opt/ros/humble/setup.bash
source ~/ROS2/arm_ws/install/setup.bash
ros2 topic echo /arm/motor_states --qos-reliability reliable
~~~

- [ ] 记录基线角（2026-11-18 P3F 参考：-0.155 / 93.690 / -170.830 / 21.320，现场以读数为准）：1=____ 2=____ 3=____ 4=____

#### 19 条路径逐条记录

写路径 9 条的「期望现象」按**回执收口后**写（本轮 task-1 合并前可能仍是旧行为；旧行为也要照实记录，见 2.6）。计数：通 8 / 退化 2 / 需写路径 9。

| # | 路径 / 操作 | 只读下期望现象 | 判定 |
|---|---|---|---|
| 1 | 连接 | 4/4 在线、mode=6、角度刷新；出现整臂锁定横幅 | 通/失败 |
| 2 | 显示 | 四台角度/电流/速度持续刷新；与 `/arm/motor_states` 一致；无 NaN/常值 | 通/失败 |
| 3 | 锁定横幅 | 常驻；文案应说明「只读栈，运动禁用，不是故障」。当前 R1 文案不足 → 记录原文 | 通（记 R1） |
| 4 | 绝对定位 | 输入目标角执行 → **网关拒收**（没到控制器）；不出现 TX 重发、不出现「电机侧没执行」 | 见 2.6 |
| 5 | 相对移动 | 同上；一次意图只拒收一次 | 见 2.6 |
| 6 | 点动 | 按住/松开产生的每次意图都被拒收；不得累积重发 | 见 2.6 |
| 7 | 单台停止 | 拒收；界面不得显示「已停止」；不得显示「电机没执行」 | 见 2.6 |
| 8 | 移动到默认位置 | 拒收 | 见 2.6 |
| 9 | 顶栏回默认全部 | 一次拒收（不是逐台 4 次重试）；不得显示「已全部回默认」 | 见 2.6 |
| 10 | 单台失能 | 拒收；不得出现 2.5 s 后永久红条「失能没有成功」（旧行为 M2） | 见 2.6 |
| 11 | 顶栏停止失能全部 | 拒收；不得广播写帧 | 见 2.6 |
| 12 | 顶栏锁定解除 | 拒收或明确本地解锁，但必须如实说明；不得谎称已解除 | 见 2.6 |
| 13 | 记录上电位置 | 成功；记录角 = 当前显示角；不碰总线 | 通 |
| 14 | 设为默认位置 | 成功并持久化（刷新后仍在）；不碰总线 | 通 |
| 15 | 保存限位 | 能保存/重载；但「已生效、会拦住越限」是过度断言（M5）——本轮不当安全证据 | 通（记 M5） |
| 16 | 标定 | 对话框打开并显示当前偏移；任何写入动作应被拒收，不得偷偷发帧 | 通 |
| 17 | 核对上电位置 + 掉电确认门 | 上电后首次连接门应出现；当前刷新后门不拉回（R3）。用 8899 的 restGate 判实际值 | 退化（R3） |
| 18 | 侧栏扫描 | 首行不得写「只读探测」；结果须含「未探测（显式降级）/不会发现新电机」。当前 M6 未修 → 记录原文 | 退化（M6） |
| 19 | 复位整臂锁定 | 只读下按钮应隐藏（node 报 lock reason=3）；若可见，点击应拒收 | 通 |

写路径 9 条的**旧行为基线**（用于判断 task-1 是否生效）：界面先写 TX 日志 → 移动看护重发 2 次 → 报「电机侧没执行」；失能 2.5 s 后永久红条「失能没有成功」。出现旧行为 = M2/M3 未生效，照实记，别改口径。

### 2.5 退化项专查（R3 / M6 / M5 / R1）

- [ ] R3（掉电确认门）：上电后首次连接门应出现；**刷新页面**后记录门是否还在。当前实现门只剩 gamepad 一路、刷新不拉回（P3E）；界面看不到 ≠ 门没开。以 Jetson 侧实际值为准：

~~~bash
curl -s http://127.0.0.1:8899/api/gamepad-ctl
~~~

  记录 `state.restGate`、`state.restGateReason`（8899 服务没起时直接读 `cat ~/.config/armgo2/gamepad-ctl.json`）；Phase B 前必须确认这两项。
- [ ] M6（侧栏扫描）：点扫描，记录首行与结果原文；结果里必须明确「不探测/不会发现新电机」，否则记 M6 未修。
- [ ] M5（保存限位）：记录保存后的界面文案；只验保存/重载，不把「已生效」当证据。
- [ ] R1（锁定横幅）：记录原文；只读横幅必须能让人看出「是只读栈，不是故障」。

### 2.6 回执可见性（Phase B 的进门条件）

目标：同一类「按了没动」，界面能区分**没到控制器**（桥 403 / 网关拒收）与**到了控制器但没执行**（控制器拒绝）。分三层做，每层都要有独立证据。

#### C1 网关拒收（命令没到控制器）

现状：只读栈 + 部署网关（`allow_joint_cmd:=false`），桥带 `--allow-commands`。

- 操作：按 #4 的「单台停止」，或 #4 绝对定位。
- [ ] 界面：显示「网关拒收 / 命令没有到控制器」（以 task-1 实际文案为准），**不**出现「电机侧没执行」、不重发。
- [ ] 网关日志有丢弃行：

~~~bash
sudo journalctl -u arm-gateway -n 80 --no-pager | grep -E 'allow_joint_cmd|0x07'
# 预期：未开启语义关节指令: 已丢弃一条 0x07(allow_joint_cmd=false)
~~~

- [ ] node 日志无 `拒绝 JointCmd` 行；黑匣子无该 seq 的 TX 写帧（网关根本没转给 node）。
- 判定：三层里只出现了网关层证据 → C1 PASS。

#### C2 控制器拒绝（命令到了控制器，但没执行）

前置：node 仍是只读（**严禁在写模式 node 上做 C2**，那会真的发帧）。

~~~bash
sudo systemctl stop arm-gateway
# 另一个 pane：手起网关，只放语义指令，不放 CAN 发送
source /opt/ros/humble/setup.bash
source ~/ROS2/arm_ws/install/setup.bash
tcp_gateway --ros-args -p allow_can_send:=false -p allow_joint_cmd:=true
~~~

- 先在第三个 pane 开着结果订阅，再点界面按钮：

~~~bash
ros2 topic echo /arm/cmd_result --qos-reliability reliable
~~~

- 操作：按 #4 的「单台停止」。
- [ ] 网关不再丢弃（没有 `丢弃一条 0x07` 行）。
- [ ] node 日志：`只读模式: 拒绝 JointCmd #4 kind=3`。
- [ ] `/arm/cmd_result`：`ok=false`，文案「只读栈：写路径未开启，指令未下发」。
- [ ] 界面：显示「控制器拒绝 / 命令到了控制器，没有执行」（以 task-1 实际文案为准）。
- [ ] 黑匣子无该 seq 的 TX 写帧（没到总线）。
- 判定：node + cmd_result 两层证据齐全、且界面文案与 C1 明显不同 → C2 PASS。

收尾：

~~~bash
# Ctrl-C 手起的 tcp_gateway；确认 8888 空了
ss -ltnp | grep -E '[:.]8888' || echo NO_8888
~~~

#### C3 桥本地拒收（可选，但建议做一次）

- 重启 `real_bridge.py` **不带** `--allow-commands`，再按一次按钮。
- [ ] 预期：HTTP 403，提示「real_bridge 未开启 --allow-commands」（`real_bridge.py` 的本地门）。
- [ ] 界面应显示本地拒绝，而不是「电机没执行」。
- 做完把桥恢复成 `--allow-commands` 再继续。

#### 进门判据

- [ ] 三层文案可区分：桥 403 / 网关拒收 / 控制器拒绝。
- [ ] 任何一层缺失、或界面把「没到控制器」说成「电机没执行」→ **不进 Phase B**。
- [ ] 记录界面原文（截图或逐字抄写）+ 三层日志证据。

### 2.7 10 分钟验收

前置：19 条与 C1/C2 已做完；手起网关已 Ctrl-C；8888 空；写栈没起。

~~~bash
# 停手动 node（只读，不发写帧）；先确认网关已停，否则 poststop 会因 8888 FAIL
bash stack_stop.sh --now
# 若 stack_stop 提示 8888 仍在：先 sudo systemctl stop arm-gateway 再重跑
bash acceptance_10min.sh 10
~~~

- [ ] 脚本会停 `arm-communication`/`arm-gateway`/`arm-motion`，跑 10 分钟 `arm_communication.multi`，退出时起回 `arm-communication` + `arm-gateway`（**不起 arm-motion**）。
- [ ] 退出码只是 multi 的返回码，**不是判定**；必须读输出里的「第 1 段双总线结论：通过/未通过」。
- 判据（全部满足）：

| 项 | 判据 |
|---|---|
| 每台 0x92/0x9C 收回 | ≥100 Hz，丢帧 ≤0.1% |
| 0x9A 收回 | ≤1% 丢 |
| 相邻发送间隔 | max <100 ms |
| assignment.unmapped | 空 |
| `/proc/pcan` errors | 无新增（与基线一致） |
| 内核进程 CPU | <70%（整机 CPU 只提示） |

- [ ] 报告：`~/arm_sessions/*accept_10min/report.json` 或 `last_report.json`；记下 session 名。
- [ ] `<120 s` 只算冒烟，不能当 10 min 验收。
- [ ] 若 FAIL：记录失败项，直接进 2.8 回滚；不进 Phase B。

验收后复核（脚本已把新栈两服务起回）：

~~~bash
systemctl is-active arm-communication arm-gateway
ros2 topic echo /arm/status --once --qos-reliability reliable
ss -ltnp | grep -E '[:.]8888' || echo NO_8888
~~~

### 2.8 回滚旧栈（Phase A 收尾）

~~~bash
sudo systemctl stop arm-communication arm-gateway
sudo systemctl start arm-motion
systemctl is-active arm-motion
pgrep -af 'arm_communication[.](node|multi|runner)' || echo NO_NEW_STACK
~~~

- [ ] 旧栈 active；1/2/4 在线；#3 在 33 离线（旧栈只开 32，已知且属回滚路径不完整）。
- [ ] 新栈 node 不在；两路 fuser 只剩旧栈一个主人。
- [ ] 8888：按旧栈生产路径验证 UI 能连（不要拿新栈 8888 当旧栈入口）。
- [ ] 不 enable/disable 任何 unit；不 commit。

## 3. Phase B 写路径（四阶段，硬门禁）

### 3.0 通用规则（每阶段都适用）

- **门禁**：Phase A 全过（19 条记录 + C1/C2 + 10 min 通过）才进 Phase B；B1→B2→B3→B4 逐级放行，**上一阶段不过不进下一阶段**。
- **一次只动一台**：起栈后先读四台角，确认只有目标轴在本次范围；其余轴只读监控；任何其他轴被碰到 = FAIL。
- **每步之后立即 0x81**；停住判据看角度/速度（4.1），电流只作旁证。
- **起栈命令**：
  - B1（#4）：`bash stack_start.sh --mode write`（写模式默认 `--disable-id 4`）。
  - B2/B3/B4（#1/#2/#3）：`bash stack_start.sh --mode write --disable-id none`。
  - 说明：写模式口令固定是 `WRITE-BENCH-4`，脚本的提示文案也只写了 #4——这是脚本当前版本的固定文案，不代表 B2–B4 只能动 #4。**脚本自己只会对 #4 发停止/失能帧**；B2–B4 的目标轴停止/失能必须由你按本单手动发，且只发目标轴。
- **应急停止**：
  - B1：#4：Ctrl-C（脚本对 #4 发 0x81/0x80），或副 pane `bash stack_stop.sh --now`。
  - B2–B4：`bash stack_stop.sh --now --all-axes --disable-id none`（向 1..4 发 0x81 停止保持；不得带 0x80）；异常运动先物理急停/断电，再软件。
- **黑匣子**：没有原始帧就不做写动作；每阶段结束按 4.2 查一次 TX。
- **记录**：用附录 A 模板；日志在 `/tmp/claude/armgo2/bench_<时间戳>.log`（`latest.log` 是软链）。

### 3.1 阶段 B1：#4（回归，已有基线）

前置：

- [ ] Phase A + 2.6 全过；写路径代码修复已合并且离线测试全绿。
- [ ] #4 手腕在低势能位、下方软垫；#3 小臂低；#2 支撑、不动；手在急停上。
- [ ] 只对 #4；`gamepad`、`input-map-sync` 已停（它们能往 `/arm/remote_cmd` 发安全类 kind，绕过 `remote_motion_enabled=false`）。
- [ ] 8888 空；两路 fuser 空；`/proc/pcan` 无 0x80 状态位。

起栈：

~~~bash
cd /tmp/claude/armgo2
bash stack_start.sh --mode write
# 看到提示后原样输入：WRITE-BENCH-4
~~~

- [ ] 日志 `allow_write=True`；`remote_motion_enabled=False`；`blackbox=True`。
- [ ] `/arm/status`：`mode=1`（MANUAL），`online_ids=[1,2,3,4]`。
- [ ] 写模式预检 PASS：gamepad/input-map-sync inactive；8888 空；恰好一个 node；fuser 只属于它。

读当前角（连续 echo，记四台）：

~~~bash
ros2 topic echo /arm/motor_states --qos-reliability reliable
~~~

第 1 帧：0x81 停止保持（kind=3，#4）

~~~bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 1001, motor_id: 4, kind: 3, deg: 0.0, spd_dps: 0.0}"
~~~

- [ ] 200 ms 内无异常；#4 角基本不变；#1/#2/#3 不动。
- [ ] 日志出现停止保持/等待确认；黑匣子有 #4 的 0x81 TX（V44 不需要 0xA4）。
- [ ] 记下：seq、角度、电流（旁证）、停住用了几秒（判据见 4.1）。

第 2 帧：+0.5° 小步（kind=1，#4）

~~~bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 1002, motor_id: 4, kind: 1, deg: <当前角+0.5>, spd_dps: 5.0}"
~~~

- [ ] 只动 #4，幅度约 0.5°；方向/符号符合预期；无联动。
- [ ] 立即回 0x81（seq 1003，kind=3，#4），确认停住。
- [ ] 参考（P3F）：21.32 → 21.82（0.00 A）→ 停止 21.81（0.00 A）。

第 3 帧：回位（kind=1，回基线）

~~~bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 1004, motor_id: 4, kind: 1, deg: <基线角>, spd_dps: 5.0}"
~~~

- [ ] 回位后立即 0x81（seq 1005）；参考：21.31（0.16 A）→ 停止 21.32（0.13 A）。

第 4 帧：可选 0x80 失能（kind=4，#4）

只有在「#4 已 0x81 且停住、手腕低势能、软垫就位」才做：

~~~bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 1006, motor_id: 4, kind: 4, deg: 0.0, spd_dps: 0.0}"
~~~

- [ ] 只对 #4；绝不把 motor_id 改成 1/2/3。
- [ ] 预期日志：「先停止保持并等确认」→「停止已确认，0x80 已发」→ 回显确认；参考：21.25°、0.00 A，只掉 0.07°。
- [ ] 记录：是否还有保持力、角度是否继续掉、0x80 回显内容。

恢复（失能后必须做，不能只发 0x81）：

~~~bash
# 1) 先停止保持（设计上会重新上力）
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 1007, motor_id: 4, kind: 3, deg: 0.0, spd_dps: 0.0}"
# 2) 2 s 后若仍无电流/无保持力，再补位置帧
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 1008, motor_id: 4, kind: 1, deg: <当前角>, spd_dps: 5.0}"
# 3) 恢复后再停止
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 1009, motor_id: 4, kind: 3, deg: 0.0, spd_dps: 0.0}"
~~~

- [ ] 参考（P3F 22:55）：失能后「停止保持 + 位置帧」→ current -0.18 A，停止后 -0.11 A。
- [ ] 必须用 `-w 1` 等订阅建立；P3F 前一次失败是测试端 subs=0，不是栈丢帧。
- [ ] 只发 0x81 是否恢复，按实测记录（P3F 未见恢复；代码注释声称会重新上力，本轮以实测为准）。

通过判据：

- [ ] 停止/0.5°/回位/失能/恢复全部有现象与原始帧；只动 #4。
- [ ] 黑匣子有 0x81、0x80 TX；0x9A 错误字与 0x70 runmode 从原始帧读并记录（界面 error 不可信）。
- [ ] 任何一项失败 → B1 FAIL，不进 B2。

回滚：

- [ ] Ctrl-C（默认会再对 #4 发 0x80；软垫在、低势能）；poststop PASS。
- [ ] `sudo systemctl start arm-motion`；确认 1/2/4 在线。

### 3.2 阶段 B2：#1（V3：0xA4 保持 + 0x80 语义）

前置：

- [ ] B1 PASS。
- [ ] #1 是 V3 基座 yaw：E0=-92.94、lim ±91；先读角确认在范围内、不贴限位。
- [ ] 臂收拢/低势能；yaw 转动范围内无人、无线缆拉扯；两人（操作 + 急停）。
- [ ] 只对 #1；#2/#3/#4 只读监控。

起栈：

~~~bash
bash stack_start.sh --mode write --disable-id none
# 口令仍是 WRITE-BENCH-4（脚本固定文案）；--disable-id none 保证退出时不 0x80 任何轴
~~~

- [ ] 判据同 B1（allow_write=True、mode=1、4/4、8888 空、fuser 单 pid）。

第 1 帧：0x81（kind=3，#1）

~~~bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 2001, motor_id: 1, kind: 3, deg: 0.0, spd_dps: 0.0}"
~~~

- [ ] 预期：日志出现 V3 的 0xA4 保持帧；黑匣子有 #1 的 0x81 与 0xA4 **TX**。
- [ ] 手推测试（轻推、手在急停上）：推不动或明显阻力 → 保持帧生效；能轻松推动 → FAIL（0x81 单帧对 V3 只停不保持，2026-11-18 真机已见）。
- [ ] 若日志/黑匣子没有 0xA4，或手能推动：B2 FAIL，记录后回滚。

第 2 帧：+0.5°（kind=1，#1，spd 5.0）

~~~bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 2002, motor_id: 1, kind: 1, deg: <当前角+0.5>, spd_dps: 5.0}"
~~~

- [ ] 只动 #1，约 0.5°；立即 0x81（seq 2003）并确认停住。

第 3 帧：0x80 语义与回显（kind=4，#1）

只在 #1 已停住、臂有人扶/低势能时做：

~~~bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 2004, motor_id: 1, kind: 4, deg: 0.0, spd_dps: 0.0}"
~~~

逐项记录（手册只写 0x80=关闭输出/退出闭环，**没写怎么重新使能**，所以只能实测）：

- [ ] node 日志：是否出现「停止已确认，0x80 已发」/「回显确认」；拒绝失能的原因（若超时）。
- [ ] 是否有 0x80 回显帧；回显 CAN 地址/数据（黑匣子原始帧为准）。
- [ ] 失能后：角度是否掉、手推是否还有保持力、电流读数。
- [ ] 记录 0x80 之后 #1 的实际状态（自由/仍有阻力/报错）。

第 4 帧：恢复（先 0x81，再按需 kind=1）

~~~bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 2005, motor_id: 1, kind: 3, deg: 0.0, spd_dps: 0.0}"
# 等 2 s，读角度/电流；若未恢复上力，再发位置帧：
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 2006, motor_id: 1, kind: 1, deg: <当前角>, spd_dps: 5.0}"
# 恢复后停止：
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 2007, motor_id: 1, kind: 3, deg: 0.0, spd_dps: 0.0}"
~~~

- [ ] 记录「只发 0x81 是否恢复」与「补位置帧后是否恢复」两条结果；这是本阶段最重要的产出。
- [ ] 不能恢复 → B2 FAIL；不得进 B3。

通过判据：

- [ ] 0xA4 保持有效（手推判据）；0x80 回显/语义记录完整；恢复路径可用；只动 #1。
- [ ] 黑匣子有 0x81/0xA4/0x80 的 #1 TX 与回显记录。

回滚：

- [ ] Ctrl-C 前先对 #1 发 0x81 并确认停住（脚本 Ctrl-C 不会停 #1）。
- [ ] Ctrl-C（`--disable-id none`，不会对任何轴发 0x80）；poststop PASS；起回旧栈。
- [ ] 旧栈 active、1/2/4 在线；#3 离线（33）。

### 3.3 阶段 B3：#2（V43：E4=310.28，显示角 vs 物理）

前置：

- [ ] B2 PASS。
- [ ] registry 的 #2 与本单 1.3 表一致（E4=310.28、restDeg=93.74、lim -40..95）。
- [ ] #2 在低势能位、有人扶/支撑；**本阶段不做 0x80**；#3 支撑；#1/#4 只读。
- [ ] 工具：数字角度尺/手机水平仪（贴同一测量面，记录贴的位置）。

显示角 vs 物理（先核对，再动）：

- [ ] 绝对项（若臂在上电参考位）：界面 #2 显示应 ≈ `restDeg` 93.74°，差值绝对值 ≤2.0°（与 `rest_calib.py --tol` 默认 2.0 同口径）。
- [ ] 增量项：下面 -0.5° 步进前后，`|Δ显示 − Δ物理|` 的值 ≤0.3°，且方向一致（角度尺读数）。
- [ ] 若当前不在参考位：记录「绝对项未核」，只做增量核对；不宣称绝对零位正确。
- [ ] 绝对项超 2.0° 或增量超 0.3° → B3 FAIL，停；这通常意味着 E4/restDeg 与物理对不上。

起栈与单步：

~~~bash
bash stack_start.sh --mode write --disable-id none
# 读四台角；确认 #2 在 93.7 附近且 + 方向只剩约 1.3° 余量
~~~

~~~bash
# 0x81 停止保持
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 3001, motor_id: 2, kind: 3, deg: 0.0, spd_dps: 0.0}"
# 向远离 +95 上限的方向走 0.5°（先确认这个方向物理上也安全）
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 3002, motor_id: 2, kind: 1, deg: <当前角-0.5>, spd_dps: 5.0}"
# 立即停止
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 3003, motor_id: 2, kind: 3, deg: 0.0, spd_dps: 0.0}"
# 回位
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 3004, motor_id: 2, kind: 1, deg: <基线角>, spd_dps: 5.0}"
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 3005, motor_id: 2, kind: 3, deg: 0.0, spd_dps: 0.0}"
~~~

- [ ] 只动 #2；显示变化 ≈ 物理变化；方向一致；无跳变/异响/抖动。
- [ ] 停住判据看角度/速度（4.1），V43 的 0x81 本身即保持（无 0xA4）。
- [ ] 任何跳变、方向相反、物理差 >0.3° → B3 FAIL，立即 0x81，回滚。

通过判据：

- [ ] 显示/物理一致（绝对项或增量项至少一项有证据，且没有相反证据）；
- [ ] 只动 #2；停住稳定；黑匣子有 #2 的 0x81 TX。
- [ ] 不做 0x80；不探索行程（#2 历史角度异常未定论，本轮只做一步并回位）。

回滚：0x81 停住 → Ctrl-C（none）→ poststop → 起回旧栈 → 1/2/4 在线。

进入 B4 的条件：

- [ ] B3 PASS，且 #2 回位到基线、显示与物理无相反证据。
- [ ] 用户确认可以做 #3（B4 必须用户在场）。

### 3.4 阶段 B4：#3（V43，高势能，最后，用户在场）

前置（缺一不做）：

- [ ] B3 PASS；**用户本人在场**（硬要求）。
- [ ] #3 小臂有机械支撑/吊带；低势能位；急停在手；电池满。
- [ ] registry #3：E4=-169.93、restDeg=-170.85、lim -171..90；注意休息位离 -171 下限只有约 0.15°。
- [ ] 显示角 vs 物理核对同 B3（绝对项 / 增量项）。
- [ ] 旧栈看不到 #3（33）；回滚后 #3 无监控——支撑必须保留到确认安全。

起栈与单步：

~~~bash
bash stack_start.sh --mode write --disable-id none
# 读 #3 角；确认在 -170.8 附近、不贴 -171 下限
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 4001, motor_id: 3, kind: 3, deg: 0.0, spd_dps: 0.0}"
~~~

- **方向**：只允许朝「降低重心/降低势能」的方向走 0.5°；如果现场说不清哪边是低势能 → **不做**，记录「B4 未执行」，不要试。
- `spd_dps` 用 3.0（比前几阶段更慢；高势能轴不用 5.0）：

~~~bash
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 4002, motor_id: 3, kind: 1, deg: <当前角 ± 0.5>, spd_dps: 3.0}"
ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
  "{seq: 4003, motor_id: 3, kind: 3, deg: 0.0, spd_dps: 0.0}"
~~~

- [ ] 1.0 s 内停住（4.1）；超时 → node 会报「停止保持未确认…已升级整臂停止」→ 立即物理急停，不再发帧。
- [ ] 只动 #3；无联动；无异响/抖动。
- [ ] **禁止 0x80、禁止断电**（无抱闸 = 自由落体）；本阶段不做失能。
- [ ] 记录角度/速度/停住时间/黑匣子 TX。

通过判据：

- [ ] 0.5° 单步 + 停止 + 停住证据齐全；#3 支撑未撤。
- [ ] 任何一项失败 → B4 FAIL；停在原地，按第 5 节处置。

回滚：

- [ ] 先 0x81 确认停住；Ctrl-C（none）；poststop PASS。
- [ ] 起回旧栈；确认 1/2/4 在线；#3 在旧栈不显示（33）—— **支撑保留**，直到人工确认 #3 安全。
- [ ] 记录「#3 回滚后无监控」这一事实。

## 4. 停止帧送达与黑匣子（专项）

### 4.1 0x81 后怎么判「真的停」

| 想回答 | 看什么 | 判据 |
|---|---|---|
| 停没停 | 角度 + 速度 | 0.12 s 窗口内 Δ角绝对值 ≤0.30° 且 速度绝对值 ≤2.0°/s；1.0 s 内达成 |
| 停止帧发没发 | node 日志 / 黑匣子 | 日志有停止保持/重发；黑匣子有 0x81（V3 还有 0xA4）TX |
| 失能允不允许 | node 日志 | 先「停止已确认，0x80 已发」才允许；超时拒绝并报「拒绝失能」 |
| 电流 | 只作旁证 | **不作判据**：保持力矩下可非 0 |
| 0x9A / 0x70 | 只做诊断 | 不参与放行；界面 error 恒 0，不可信 |
| 0x70 探针 | 10 Hz 只读查询 | 只记录 runmode/err，不是恢复门（P0 后恢复门已删） |

- 停止超时（在线台）：日志「停止保持未确认…已升级整臂停止（请物理断电/急停）」→ 物理急停。
- 失能超时：日志「停止未确认…拒绝失能：无抱闸的臂失能会自由下落」→ 不要强行再发 0x80。

### 4.2 黑匣子里找停止帧

不要往滚动环里写 export/：先复制到 /tmp/claude/armgo2。

~~~bash
BB=$(ls -dt ~/arm_sessions/_blackbox/*/ | head -1)
echo "$BB"
rm -rf /tmp/claude/armgo2/bbcheck
cp -a "$BB" /tmp/claude/armgo2/bbcheck
cd ~/ROS2/arm_ws
PYTHONPATH=src/arm_communication:src/arm_protocol:src/arm_controller:src/imu_core \
  python3 -m arm_communication.export_session /tmp/claude/armgo2/bbcheck \
  --registry config/registry.json --no-npz
~~~

`motors_frames.csv` 列：`t_rel_s,t_ns,can_id,motor_id,cmd,dir,data_hex`；`cmd` 是十进制。

~~~bash
# #4 的 0x81 TX（0x81=129）
awk -F, 'NR>1 && $4==4 && $5==129 && $6=="tx"' \
  /tmp/claude/armgo2/bbcheck/export/motors_frames.csv | tail -5
# #1 的 0xA4 保持帧（164）与 0x80（128）TX
awk -F, 'NR>1 && $4==1 && ($5==164 || $5==128) && $6=="tx"' \
  /tmp/claude/armgo2/bbcheck/export/motors_frames.csv | tail -10
~~~

- [ ] 输出非空，时间戳与操作时刻对得上；`data_hex` 以 81/a4/80 开头。
- [ ] 回显：`$6=="rx"` 且 `$5==129` 的行是否存在、CAN 地址是否为 0x140/0x240+id；0x80 回显语义手册未定义，只记录不推断。
- [ ] 没有原始帧 = 该步未验证，不能写「通过」。

### 4.3 bus-off（只写检查项，不演练）

**本单不主动制造 bus-off**（会动真机总线）。只做检查：

- [ ] 起栈前 `single_master_preflight.sh --baseline-out ...` 的 pcan 段无 0x80 状态位、无错误。
- [ ] 每阶段结束 `stack_preflight.sh --phase poststop --baseline <该阶段基线>` PASS；`/proc/pcan` 两路 errors 无新增。
- [ ] `dmesg -T | grep -i pcan | tail` 与 `journalctl -k -n 50 --no-pager | grep -i pcan` 无新增错误。
- 若真的出现 bus-off：
  1. 立即停栈 + 物理急停/断电；
  2. 记录时间、通道（32/33）、`/proc/pcan` 行、dmesg；
  3. 不自动「复位总线/重启服务」当作恢复；由现场决定；
  4. 下一次台架前重新做 1.2–1.5 与全部基线。

## 5. 失败处置（fail-closed，不猜）

| 现象 | 立即动作 | 之后 |
|---|---|---|
| 角度持续漂移/异响/冒烟 | 物理急停或断电 | 不要用软件「再发一帧试试」 |
| 停止帧发布失败/1.0 s 未确认 | 物理急停/断电 | 确认无运动后 `bash stack_stop.sh --force-kill` |
| node 自己退出/崩溃 | 手离开，急停待命 | 读日志尾部；不要立刻重启 |
| `/proc/pcan` errors 增加或出现 0x80 状态位 | 停栈 | 查驱动/上次事故；未清干净不做台架 |
| 两个 node / fuser 多 pid / 8888 有监听 | 停新栈 | 先查单主；不要「先跑完再说」 |
| 4/4 不齐、mode 不对 | 停栈 | 查 registry/总线/驱动；不要改代码绕过 |
| 黑匣子没有段落/没有 TX | 停栈 | 没有原始帧就不做写动作 |
| 0x80 后恢复不了（0x81 + 位置帧都无效） | 物理支撑/急停；不再重复失能 | 记录；B2 FAIL；旧栈/人工恢复 |
| 回执文案分不清「没到控制器」与「没执行」 | 不进 Phase B | 记录三层证据，交回执收口 |
| #2 显示与物理差 >2.0°（绝对）或 >0.3°（增量） | 停 B3 | 核对部署 registry/E4/restDeg；不要现场改 |
| #3 停止 1.0 s 未确认 | 物理急停 | 不再发帧；记录后按事故流程 |
| 停止后电流非 0 | **不算失败** | 看角度/速度；电流只作旁证 |

停止命令优先级：

1. 主 pane Ctrl-C（#4 停；B2–B4 需先手动停目标轴）。
2. 主 pane 无响应：副 pane `bash stack_stop.sh --now --all-axes --disable-id none`（B2–B4），或 `--now`（B1）；急停假定已做。
3. 已物理断电/确认无运动：`bash stack_stop.sh --force-kill`。

## 6. 收尾与生产恢复

- [ ] `stack_stop.sh` 的 poststop PASS（或 `--now` 后人工复核）。
- [ ] `/proc/pcan` 两路无新增错误；8888 空；fuser 空。
- [ ] 起回旧栈：`sudo systemctl start arm-motion`；确认 active、1/2/4 在线、#3 在 33 离线。
- [ ] 不 enable/disable 任何 unit；不改 unit；不 commit。
- [ ] 记录：日期/操作者/阶段/电池电压/基线文件/黑匣子段落/日志路径/session 名/每步结果/异常。
- [ ] 重要 session 用 `arm_session keep <session>` 保留，避免配额滚动删掉。

## 7. 本单不覆盖 / 待确认

不覆盖：

- 新栈写路径代码正确性（0x80 后位置帧执行、0x88 无效、`_send` 返回值/静默 False 等）——离线测试与代码评审负责。
- `/arm/motor_states.error` 恒 0 的修复；在此之前 0x9A 错误字只能靠黑匣子。
- 旧栈与新栈的跨进程总线互斥（chardev 只有进程内 flock）——预检是尽力而为，不能替代物理单主。
- 生产切换、开机自启、unit 的 enable/disable 决策（P4）；unit 建议见 `systemd/arm-communication.service.recommendation.md`。
- bus-off 演练、0x88 使能、任何未写入本单的电机指令。

待确认（缺信息，别当成已知）：

- 0x80 的回显格式与「如何重新使能」：X 系列 V3.9/V4.3/V4.4 手册只写「关闭输出、退出闭环」；#2 实测 0x70 回 runmode=0。B2 只记录实测，不推断。
- 只发 0x81 是否能恢复上力：P3F 22:55 未成立（需位置帧）；代码注释声称会重新上力——B1/B2 都要按实测记录。
- #1 的 0xA4 保持力是否足够：目前只有「手推有明显阻力」这一主观判据，B2 先按它判，记录现象。
- #2 显示角与物理的绝对一致性：E4=310.28 是 2026-11-18 改的；本单用 restDeg 参考位 + 增量两项核对，参考位不在时只做增量。
- #3 在 0x81 下的高势能保持能力：从未验证；B4 只做一步，任何异常即停。
- 部署 unit 无 `Conflicts` 与仓库版不同版：`single_master_preflight.sh` 必然报两项 FAIL；这是已知差异，不是现场故障。
- 界面回执文案：以 task-1 合并后的实际文案为准；本单只判「能否区分」，不绑定字面。

## 附录 A：单阶段记录模板

~~~text
阶段：B_（#_）    日期/操作者：____    电池：____ V
起栈命令：____    日志：/tmp/claude/armgo2/bench_<...>.log（latest.log）
基线角：1=____ 2=____ 3=____ 4=____    registry sha256：____
0x81(seq ____)：角度____ 电流____ 停住用时____ s  日志/黑匣子 TX：有/无
步进(seq ____)：____ → ____  期望____  实际____  物理测量____
回位(seq ____)：____ → ____  停住：是/否
失能(seq ____)：回显____ 角度____ 电流____ 手推保持力：有/无
恢复(seq ____/____)：0x81 后____；位置帧后____；停止后____
黑匣子段落：____  TX 0x81/0xA4/0x80 条数：____/____/____
结论：PASS / FAIL      异常与处置：____
~~~
