# 现场演练手册（第 2 段四项演练中剩下的两项）

> 给 AI 与用户共用的操作单。**每一项都要用户在场**，AI 不得单方面执行。
> 位置：`Jetson_Orin_NX/tools/diag/runbook_drills.md`

## 0. 共同前提（每次演练前逐条打勾）

- [ ] 机械臂**低势能**摆放：大臂不高举，手腕朝下；#3（小臂，36:1、无抱闸）尤其不能在高位
- [ ] 用户一只手能按到急停/断电，另一只手不碰臂
- [ ] 四台角度已记录（基线）：`ros2 topic echo /arm/motor_states --once`
- [ ] 界面此刻**不要发运动命令**（演练期间总线主是新栈，界面遥测会断）
- [ ] 电池电量足够（演练 + 恢复约 5 分钟）
- [ ] 演练窗口内无人经过机械臂行程范围

## 1. 演练 A：物理拔 CAN（USB 拔 PCAN）

**目的**：验证「设备从进程脚下消失」时进程退出、systemd 自动拉起、插回后恢复，且电机不乱动。

```bash
# 终端 1：起新栈（只读节点）
sudo systemctl stop arm-motion
sudo systemctl start arm-communication
journalctl -u arm-communication -f          # 观察日志

# 终端 2：确认在跑
ros2 topic hz /arm/motor_states             # 应 ≈122 Hz
```

**动作**：把 PCAN 的 USB 头从 Jetson 上拔下，等 3 s，再插回原来的口（不要换口）。

**期望**：
1. 日志出现设备读写错误，节点退出；
2. systemd 在约 2 s 内拉起新进程（`Restart=on-failure`）；
3. 插回后 `/arm/motor_states` 恢复 ≈122 Hz，四台 `online=true`；
4. 期间电机保持原位（驱动器自身通信超时会保持/停止，不依赖上位机）。

**通过判据**：无人为干预下 **30 s 内**话题恢复；四台角度漂移 ≤0.5°；`/proc/pcan` 无新增 error 计数。

**失败处置**：立刻 `sudo systemctl stop arm-communication && sudo systemctl start arm-motion`，
再查 `dmesg | tail`、`lsusb`、`/proc/pcan`；必要时重插/重启驱动（**不要热切换 chardev/netdev**）。

## 2. 演练 B：一键失能（0x80，最危险的一项）

**为什么危险**：#3 无抱闸，失能后靠重力自落；#1 基座高势能时同样会甩。**必须先做 A、再做 B**。

**前置**：用户确认 #3 已在低势能位、手扶得住；急停可达。

```bash
sudo systemctl stop arm-motion
sudo systemctl start arm-communication
# 只发一帧失能给指定台（先 #4 手腕，最后再考虑 #3）
cd ~/ROS2/arm_ws
PYTHONPATH=src/can_bridge python3 ~/send_one_frame.py --id 4 --cmd 0x80 --yes-write
```

`send_one_frame.py` = 仓库里的 `Jetson_Orin_NX/tools/diag/send_one_frame.py`，设计上只允许
`0x80/0x81/0x88` 三个命令字、必须 `--yes-write`、只发一帧不重发、发完等 200 ms 回显原样打印。

**期望**：失能帧 **≤100 ms** 内发出；电机随即失去主动力矩，靠重力缓慢下落或停住；
不发生加速甩动、无总线错误。

**通过判据**：发出时间达标；角度单调缓变（无跳变）；随后能用 kind=3（停止保持）恢复上力。

**失败处置**：立即断电；检查 0x80 是否落在目标台；记录角度曲线。

## 3. 演练后必做

1. `sudo systemctl stop arm-communication && sudo systemctl start arm-motion`，确认四台在线、界面重连；
2. 核对四台角度与演练前基线，漂移写进记录；
3. 把结果写进 `ROS2/arm_ws/src/arm_communication/AGENTS.md` §六 的安全层条目（四项演练勾选）；
4. `git commit`（格式：改了 X 结论 Y）。

## 4. 第 1 段 10 分钟验收（不涉及运动，可单独跑）

```bash
bash /tmp/claude/acceptance_10min.sh 10   # 脚本会停旧栈、跑 10 min、无论成败起回 arm-motion
```

判据见 `AGENTS.md` §五：`0x92`/`0x9C` 每台零丢 ≥100 Hz、台间差距 ≤5%、`/proc/pcan` 无新增错误、CPU <70%。
**#3 未解决前这项必然不通过**——报告会如实写「第 1 段未通过」，不要拿 3/4 台的数据去凑。

## 5. 已执行记录（2026-11-15 15:46，全部现场、用户手放急停）

| 演练 | 结果 | 证据 |
|---|---|---|
| 一键失能 0x80（#4 手腕） | **PASS** | 回显 **1.312 ms**（要求 ≤100 ms）、回显 `0x244: 80 00…`；失能后角度稳定 21.35°；0x81 后 5 拍 21.35°、漂移 0.000° |
| 物理拔 USB-CAN（用户插拔 11 s） | **暴露 bug 并已修** | 真拔线时进程只是"记日志继续 spin"，systemd 不重启 → 插回后「服务 active、话题不出」。已改 `os._exit(1)` + `StartLimitIntervalSec=0` |
| 修复后软件复现（unbind 1-3.1:1.0） | **PASS** | 退出 → `Failed (exit-code)` → 2 s 重启 → 设备缺失时 `FileNotFoundError` 继续退 → rebind 后新 pid 21436、话题恢复，`NRestarts=2` |
| 杀进程（`kill -9`） | **PASS** | 约 2 s 拉起新 pid，话题恢复 122.9 Hz |
| 连续 2 小时长稳 | 待跑 | — |

⚠️ 真实拔线那次暴露的问题，**只有真拔线才会出现**（软件注入走的是另一条路径：`--fail-device-after` 会主动抛异常）。所以"演练过软件注入"不等于"演练过拔线"。
