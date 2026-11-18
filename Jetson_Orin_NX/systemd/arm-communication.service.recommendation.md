# arm-communication.service 部署建议（未应用，仅提案）

> 最后更新：2026-11-18
> 现状：仓库副本已加 `Conflicts=arm-motion.service`、`blackbox=true`、`allow_write=false`；
> Jetson 部署副本仍是旧版（未部署）；生产仍是旧栈 arm-motion。
> 本文保留为部署/回滚建议；实际 unit 以仓库副本为准，不 enable。

## 1. 结论（按优先级）

| 优先级 | 建议 | 理由 | 风险/前提 |
|---|---|---|---|
| P0 | 保持 `allow_write=false` | 写路径未过台架；部署 unit 绝不能带写权限 | 台架用 `stack_start.sh --mode write` 手动起，不靠 unit |
| P0 | 把 `blackbox:=false` 改为 `blackbox:=true` | 2026-11-18 事故窗口没有原始帧，无法判定位置帧是否上总线 | 磁盘/配额：滚动环 5 min/段、40 MB；确认 `$HOME` 可写 |
| P0 | 继续 `disable`，不 enable | 重启会回旧栈；新栈写路径未验收 | 任何人不得用 `enable --now` 绕过台架 |
| P1 | `arm-gateway` 的 `allow_joint_cmd:=false` | 界面关节通道可写；台架/验收期必须单主 | 界面会失去关节写能力；旧栈生产不受影响 |
| P1 | 保持 `allow_can_send:=false` | 防止界面直写 CAN | 无 |
| P2 | `Conflicts=arm-motion.service` 已加（P3-D） | chardev 只有进程内 flock，跨进程不互斥；Conflicts 可防双主 | 误 start 新 unit 会停掉生产旧栈；启动前必须跑 single_master_preflight.sh |
| P2 | `TimeoutStopSec=20`、`StartLimitIntervalSec=60`、`StartLimitBurst=3` | 给 blackbox 收尾时间；防崩溃后快速重启反复抢总线 | 需确认 systemd 版本支持 |
| P3 | `Environment=PYTHONUNBUFFERED=1` | 日志不缓冲，事故时 journal 有内容 | 无 |

## 2. 推荐的 ExecStart 形态（示意，不是可直接替换的完整行）

保留现有解释器/模块/参数，只改三个开关：

``text
... -m arm_communication.node --ros-args \
    -p device:=auto \
    -p blackbox:=true \
    -p allow_write:=false \
    -p remote_motion_enabled:=false \
    ...
``

注意：

- 不要照抄省略号；以部署副本的完整 ExecStart 为准。
- 不要用 shell 包一层（`ExecStart=/bin/bash -c ...`）；保持直接 exec，信号才能到 node。
- `remote_motion_enabled:=false` 建议常开：手柄/映射服务能往 `/arm/remote_cmd` 发安全类
  kind，绕过 `remote_motion_enabled` 的只对运动类的限制；不要把“单主”寄托在这个参数上，
  必须停 gamepad/input-map-sync。
- 部署 unit 与手动台架是两条路：台架不要 `systemctl start arm-communication`；unit 只用于
  验收通过后的生产切换。

## 3. 怎么落地（review 后，二选一）

### 方案 A：改仓库部署副本，重装（推荐，可审计）

1. 在 `Jetson_Orin_NX/systemd/arm-communication.service` 中把 `blackbox:=false` 改为
   `blackbox:=true`；其余不动。
2. 提交前 diff 只应出现这一处；不要顺手改 `allow_write`。
3. Jetson 上先备份 `/etc/systemd/system/arm-communication.service`，再安装新副本：
   ``bash
   sudo cp /etc/systemd/system/arm-communication.service /etc/systemd/system/arm-communication.service.bak-$(date +%Y%m%d-%H%M)
   sudo install -m 0644 arm-communication.service /etc/systemd/system/arm-communication.service
   sudo systemctl daemon-reload
   systemctl cat arm-communication | grep -E 'allow_write|blackbox'
   ``
4. `daemon-reload` 不会启动服务；保持 disabled/inactive。

### 方案 B：drop-in（不改原 unit 文件）

``bash
sudo systemctl edit arm-communication.service
``

在打开的编辑器里写：

``ini
[Service]
Environment=PYTHONUNBUFFERED=1
TimeoutStopSec=20
``

drop-in 适合加环境/超时；**不适合只改 ExecStart 的一个参数**，因为必须整行重写
`ExecStart=`，容易漏参数。改 `blackbox` 建议走方案 A。

## 4. 验收/回滚检查

- `systemctl is-enabled arm-communication arm-gateway` 必须是 `disabled`。
- `systemctl is-active arm-communication arm-gateway` 必须是 `inactive`。
- `systemctl cat arm-communication | grep -E 'allow_write|blackbox'`：false / true。
- 切换生产前先跑 `stack_preflight.sh --phase prestart`；fuser 两路必须为空。
- 回滚：`sudo systemctl stop arm-communication arm-gateway`；`sudo systemctl start arm-motion`。
- 不要把 `arm-motion` disable 掉：它是当前唯一可用的回滚路径；#3 在 33 上离线是已知不完整。

## 5. 不建议做的事

- 不建议给 unit 加 `Restart=always`：崩溃后自动反复起，可能在写路径故障时反复抢总线。
- 不建议在台架期 `systemctl start` 新 unit：Conflicts 会停生产；手动 arm_bringup 不受 Conflicts 保护，必须先跑 `single_master_preflight.sh`。
- 不建议用 `systemctl enable --now` 做“快速验证”：绕过预检、绕过台架、绕过单主。
- 不建议把 `allow_write=true` 写进任何部署 unit；写权限只存在于手动台架进程。
