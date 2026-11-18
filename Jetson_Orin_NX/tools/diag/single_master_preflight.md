# 单主预检 single_master_preflight.sh（P3-D）

- 最后更新：2026-11-18
- 定位：Jetson 上、手动 `systemctl start` 新栈之前的只读预检；不改服务、不写 CAN、
  不杀进程、不改 unit、不 enable、不碰真机外设。
- 相关：`Jetson_Orin_NX/systemd/arm-communication.service`、`arm-gateway.service`；
  台架前后预检见 [stack_preflight.sh](stack_preflight.sh)。

## 1. 为什么需要它

新栈 `arm-communication` 假设自己是唯一总线主，但它的独占闸只是进程内 flock 加
`/proc/*/fd` 扫描，只能挡住“本框架的第二份”，挡不住旧栈、手动 launch 和临时探针。

2026-11-18 之后两个 unit 都加了 `Conflicts=arm-motion.service`，但那只对 systemd
管的旧栈有效。从 tmux / `ros2 launch arm_bringup` 手动起的旧栈（默认会起 can_bridge +
gateway，网关 `allow_can_send` 的代码默认值是 True）systemd 完全看不见。

所以起栈前要人工证明四件事：设备没人占、8888 没人占、没有残留进程、部署 unit 仍是
只读安全默认。这个脚本就是把它们做成一次非零即拒的检查，不做任何“自动切栈/自动起
旧栈/自动杀进程”。

## 2. 用法

在 Jetson 的 tmux `ops` 里执行。脚本在仓库 `Jetson_Orin_NX/tools/diag/`，按现有习惯
同步到板上（例如 `/tmp/claude/armgo2/`）后运行：

```bash
sudo -v   # 缓存 sudo 凭证：fuser 需要 root 才看得到 root 进程打开的设备
bash single_master_preflight.sh
```

常用变体：

```bash
# 起栈前落一份 pcan 基线，跑完再比一次（字段名与 stack_preflight.sh 一致）
bash single_master_preflight.sh --baseline-out /tmp/claude/armgo2/pcan-before.txt
bash single_master_preflight.sh --compare /tmp/claude/armgo2/pcan-before.txt

bash single_master_preflight.sh -h
```

参数只有三个：`--baseline-out FILE`（本脚本唯一允许的写操作）、`--compare FILE`、
`-h/--help`。退出码：0 全部通过（WARN 不阻断）、1 有 FAIL、2 参数或环境错误。

## 3. 检查项

| 段 | 检查 | 失败意味着什么 |
|---|---|---|
| 0 | 架构是 aarch64、systemctl/pgrep/fuser/awk/grep/sed 存在 | 不是 Jetson 或工具缺失，检查结论没有意义 |
| 0 | /proc/pcan 可读 | PCAN chardev 驱动没加载或权限不足 |
| 0 | 以 root 运行，或 sudo 凭证可用 | 看不到 root 进程是否占着设备，fail-closed 判 FAIL |
| 1 | arm-communication 声明 `Conflicts=arm-motion.service` | 旧栈在跑时不会互斥停掉，可能双主 |
| 1 | arm-communication `After=` 含 arm-motion.service | 有 Conflicts 仍会停旧栈，但切换瞬间没有排序（只 WARN） |
| 1 | ExecStart 显式 `device:=auto`、`blackbox:=true`、`allow_write:=false` | 部署副本不是只读安全默认，禁止起栈 |
| 1 | arm-gateway 声明 `Conflicts=arm-motion.service` | 旧栈网关与新栈网关会互抢 8888 |
| 1 | arm-gateway `After=` 含 arm-communication.service | 不满足“网关在通信节点之后启动” |
| 1 | ExecStart 显式 `allow_can_send:=false`、`allow_joint_cmd:=false` | 界面可直写 CAN / 进入关节写路径；代码默认 allow_can_send=True，不能靠默认值 |
| 1 | 两个 unit 都是 `inactive`；`failed` 也算 FAIL | 有残留运行或脏状态，先停/reset-failed |
| 1 | 两个 unit 都不是 enabled | 只 WARN：已 enable 时重启会自动起新栈，确认这是有意的 |
| 2 | arm-motion `inactive` | 旧栈在跑/切换中，会抢总线 |
| 2 | arm-telemetry、arm-stack 不在跑 | 它们不在 Conflicts 里，可能是另一个总线主 |
| 2 | gamepad、input-map-sync 状态 | 只 WARN：只读栈会拒绝写帧，但写路径/单主前必须停 |
| 2 | 其他 `arm-*` 服务 | 只 WARN：可能是未登记的总线主 |
| 3 | `pgrep` 无残留（node/multi/runner、controller_node、arm_bringup、tcp_gateway、can_bridge、探针/演练脚本） | 有进程可能已占设备或 8888 |
| 4 | `fuser /dev/pcanusb32 /dev/pcanusb33` 为空 | 设备被占用，不能绕过设备独占 |
| 5 | 8888 无 TCP 监听 | 网关/其他进程已占端口，界面会连到不确定的一方 |
| 6 | 两路 /proc/pcan 行可读，打印基线与 f10/last/hex | 驱动看不到总线；含 bus-off 标记直接 FAIL |
| 6 | `--compare` 时 6 个字段与基线一致 | 跑栈期间总线出现新错误/状态变化 |

说明：

- `/proc/pcan` 的 `f10` 沿用 `stack_preflight.sh` 的既有口径（该脚本把它当 errors 计数），
  本脚本只做打印与前后对比，不解释绝对值。
- 两路都读不到时拒绝写基线文件，避免留下没有内容的“基线”。
- `--compare` 的基线文件与 `stack_preflight.sh --phase prestart --baseline FILE` 生成的
  文件兼容：字段名相同（`pcan.32.f10` 等），多出来的 phase/ts/host/dmesg 字段会被忽略。

## 4. 判读

- PASS：才能执行 `sudo systemctl start arm-communication arm-gateway`。
- WARN：不构成双主，但要逐条确认（最典型的是 arm-motion 仍 enabled，重启会回旧栈）。
- FAIL：禁止起栈。按汇总里的条目处理，不要绕过；尤其不要用 `kill` 代替
  `systemctl stop`（旧栈 `Restart=always`，5 秒就被拉回来，反而制造双主）。

## 5. 与 stack_preflight.sh 的分工

| 脚本 | 管什么 | 什么时候跑 |
|---|---|---|
| `single_master_preflight.sh` | systemd 层单主：unit 互斥/只读参数、三服务状态、pgrep、fuser、8888、pcan 基线 | 手动 `systemctl start` 新栈之前 |
| `stack_preflight.sh` | 台架起停：pcan 增量、tmux ops 残留、poststart node 参数/blackbox | `stack_start.sh` / `stack_stop.sh` 内部调用 |

两者都只读、都 fail-closed，可以先后跑，不互相替代。

## 6. 部署与切换（只是说明，不在本文件里执行）

1. 备份板上原 unit，再把仓库的两个 unit 装到 `/etc/systemd/system/`：
   ```bash
   sudo install -m 0644 arm-communication.service arm-gateway.service /etc/systemd/system/
   sudo systemctl daemon-reload
   ```
2. 复核部署副本：`systemctl cat arm-communication arm-gateway` 里应能看到
   `Conflicts=arm-motion.service`、两条 `After=` 和四个只读参数；`is-enabled` 必须是
   `disabled`，`is-active` 必须是 `inactive`。
3. 起栈（两个一起；顺序由 `After=` 保证）：
   ```bash
   bash single_master_preflight.sh          # PASS 才继续
   sudo systemctl start arm-communication arm-gateway
   ```
   注意：两个 unit 都带 `Conflicts=arm-motion.service`，`start` 新栈等于切栈，
   会直接停掉生产旧栈，不是“并存观察”。
4. 停栈/回滚：`sudo systemctl stop arm-communication arm-gateway`，然后
   `sudo systemctl start arm-motion`。不要 enable 新栈；不要把旧栈 disable 掉
   （它仍是唯一完整的回滚路径）。

## 7. 双主演练（只文档，需用户批准，P3-D 不执行）

前置：臂已支撑或有人扶住、急停在手；两栈都只读；界面不连、不发任何运动指令；
在 tmux `ops` 里操作并记录每一步的 `systemctl is-active`、`fuser`、`ss -ltn`。

- 演练 A（正向切换）：新栈 inactive、旧栈 active → `sudo systemctl start arm-communication`
  → 期望 `arm-motion` 被 Conflicts 停掉且不再自动拉回（是 stop job，不是 kill）；
  `fuser` 两路只剩 node 的 pid。再起 gateway，`ss -ltnp` 的 8888 应属于它。
- 演练 B（反向，验证互斥对称）：新栈跑着时 `sudo systemctl start arm-motion` →
  期望 `arm-communication`/`arm-gateway` 被停。**但这不是可用的切换方式**：反向启动
  没有我们这边的 `After=` 排序（旧 unit 不在可改范围），停止与启动可能瞬时重叠。
  只在两栈都只读、臂静止、无人发指令时做，并记录 fuser 的瞬时结果。
- 演练 C（systemd 管不到的手动旧栈）：在 tmux 里起 `ros2 launch arm_bringup ...` →
  预检应报 FAIL（pgrep/fuser/8888），新栈 `device.py` 也会因 flock 拒绝打开设备。
  判据是 fail-closed；不许写“自动杀进程/自动停别人”的脚本。

## 8. 已知边界与风险

- `Conflicts=` 只覆盖 systemd 管理的旧栈。手动进程只能靠本预检发现，不会被自动清理。
- 反向启动（`start arm-motion`）的排序不在我们能控制的范围；切换一律用“先停旧栈、
  再起新栈”，或直接用新栈的 `Conflicts` 正向停旧栈。
- 没有 root/sudo 可见性时，fuser 的“空”不能证明设备空着，脚本按 FAIL 处理。
- 8888 只能判“有监听”，不能证明端口属于谁；`ss -ltnp` 看 pid 也需要 root。
- 预检读的是部署副本（`systemctl cat`），不是仓库文件；两者不一致时以部署副本为准，
  仓库侧核对用 `git diff` / `diff`。
- 写路径下 `remote_motion_enabled` 默认 True，手柄/映射仍能发运动类指令；unit 保持
  `allow_write=false` 才安全，写路径只走手动台架，不要指望 unit 参数替代停服务。

## 9. 变更记录

- 2026-11-18：新增（P3-D 启动/单主封装）。unit 加 `Conflicts=arm-motion.service` 与
  网关 `After=arm-communication.service`；本脚本提供起栈前的只读证明。
