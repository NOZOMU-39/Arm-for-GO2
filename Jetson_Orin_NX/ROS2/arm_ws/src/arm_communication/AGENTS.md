# AGENTS.md — arm_communication（给 AI 的说明书）

> 本包是 2026-11-14 用户与 AI 六问定案后的落地。**改本包之前先读这一页**，
> 尤其「红线」与「接口契约」，越界会破坏用户研究主线的前提。

## 一、这个包为什么存在

用户要一条自适应的「读取—计算—控制」实时框架：不写死台数、型号、速率；换电机或增删电机
只改配置与标定结果；Jetson 本地数据连续、时间戳准确；计算环节暂时为空（用户的研究内容，
长期不会填）；安全不得因提速而退化。

2026-11-14 实测基线（真机，四台，界面在线）：

- 旧栈 39 Hz/台 = 12 帧 ×（1.5 ms 刻意间隔 + 约 0.62 ms ROS/Python 开销）；
- 单台零丢上限：X8-PRO / X2-7 约 216 Hz（1.5 ms 自身帧间隔），**X6-40 必须 ≥2 ms 自身帧间隔**，否则立刻约 50% 丢；
- 旧 `serial` 调度把同台三帧挤在 1.5 ms 内，是 #3 的 0x9A 丢 62–64% 的直接原因。

## 二、三层分工（用户 2026-11-14 定，不得改）

1. `can_bridge` = 纯底层 CAN 接口，**库 + 薄节点**，同一时刻只有一个进程能打开设备。
2. `arm_communication` = 通信与循环层（本包），总线主；对外只有三个窄口：
   状态快照给算法、指令口收算法/遥控/界面、降频遥测给 `tcp_gateway`。
3. `arm_controller` = 纯算法框架，只有 `step(状态快照, dt) → 指令`，同进程被本包调用。
4. `arm_protocol` / `tcp_gateway` / `arm_bringup` 不动，`arm_bringup` 只改 launch 组合。

**Jetson 内部的这条循环，与 Jetson 对外的通信严格隔离**：界面、ToDesk、手柄、IMU、摄像头
一律不进本包的线程与锁。IMU 只做同一 CLOCK_MONOTONIC 时基对齐，不参与本循环的调度。

## 三、红线（违反即回退）

- **只读内核只发 0x9A/0x9C/0x92 查询帧**；代码路径中不得出现 0x80/0x81/0xA1 等写命令字。
  控制接管是第 2 段，需单独实现并演练四项安全动作后才允许。
- **不许写死任何台的 ID、型号、速率、帧间隔**。所有参数来自能力档案或自标定结果。
- **不许给任何电机开特例**（用户明确：假装不知道 3 号的特殊性，做通用框架）。
- **算法层为空是常态**，不得为了“看起来完整”往算法接口里塞东西；接口只冻结、不膨胀。
- **录制口径**：一次实验一个 session 目录；原始帧落盘、解析值事后重算；总配额 5 GB，
  满了覆盖最旧，`.keep` 标记的永不自动删除。
- **安全动作不得静默**：任何停止/降级都要落记录 + 界面红字。

## 四、模块与接口

| 模块 | 职责 | 关键约束 |
|---|---|---|
| `capability.py` | 能力档案：`(命令字, 目标频率, 最小间隔, 往返时延)` | 调度器只认这份档案，不认具体命令字 |
| `scheduler.py` | 交错时间表；预算超了同比例降频；`AdaptiveScale` 做 AIMD；`Slot.round` 给覆盖轮 | 同台间隔 ≥ 该台 `min_self_gap_ms`；帧必须均匀铺开；一轮 = 每台的每条命令各发过一次 |
| `state_cache.py` | 值 + 接收时刻 + 来源命令；`snapshot()` 返回冻结快照 | 时钟一律 `time.monotonic_ns()` |
| `command.py` | 指令口：优先级（安全<算法<遥控）+ 时限 + 一台一条 + 执行侧闩锁 + 同台最小间隔 | 不含任何命令字（`frame` 由调用方拼好）；闩锁期拒绝一切非停止帧 |
| `device.py` | chardev 收发 + 时间戳 | 只做 I/O；Linux-only 导入延迟到 `open()` |
| `recorder.py` | 原始帧定长落盘（22 B/条）+ `session.json` + 配额 | 写盘线程与总线解耦，队列满丢帧并计数，绝不反压 |
| `imu_link.py` | 把 IMU 两路录制挂进同一 session（`<session>/imu/<ts>_imu/`） | 走 imu-daemon 的 ctl.sock；失败只告警，绝不阻断电机录制 |
| `session_tool.py` | `arm_session list/keep/quota/prune`：事后标记保留、看配额、手动清理 | 与 `recorder.py` 共用 `.keep`+90% 阈值实现；`_` 开头目录不列不删 |
| `runner.py` | 第 1 段只读测量内核 | 只发查询；逐窗统计；可落盘 |

记录格式：`ARMREC01` + u32 版本；每条 `u64 t_ns | u32 can_id | u8 dlc | u8 flags | 8s data`，
`flags` bit0=1 表示发送。

## 五、验收门槛（用户 2026-11-14 定）

- 第 0 段 离线：同一份数据重放出同样的调度表与解析值（`test/` 两个脚本）。
- 第 1 段 只读接管 **10 分钟**（用户判断够，尚未到温升/长稳压力）：`0x92`/`0x9C`
  每台零丢 ≥100 Hz（目标 150）、台间差距 ≤5%、`/proc/pcan` 无新增错误、CPU <70%。
  不达标不进下一段。
- 第 2 段 透传接管：断流 / 杀进程 / 拔 CAN 线 / 一键失能 四项演练；停止保持 ≤350 ms、
  失能帧 ≤100 ms 发出；连续 2 小时无异常（可现场缩短）。
- 回滚：旧 `arm-motion.service` 原命令**一个字节都不动**；出问题
  `sudo systemctl start arm-motion` 即回退。
  ⚠️ **`chardev` 并不互斥（2026-11-15 实测纠正）**：旧栈与本框架可以同时打开 `/dev/pcanusb32`，
  两边互相抢总线，现象是「每一台都大量丢帧、AIMD 全部退到 0.2 地板」。systemd 的
  `Conflicts=` 只在两边都由 systemd 托管时生效，**手工起的进程不受约束**。起新栈前必须
  `fuser /dev/pcanusb32` 确认为空；`device.py` 打开时也会加 `flock` 并扫 `/proc/*/fd`，
  发现别人占着就直接报错（错误信息带 pid），不带着别人跑。

## 六、当前状态与待办（2026-11-15 00:1x 更新）

**已跑通（真机）**：只读内核 + 保留回复槽。3 分钟、总线 914 帧/s 实测：
#1/#2/#4 各 **295 / 295 / 256 Hz、全部零丢**；#3 71 Hz、仍丢 18–39%（等待中位 4.27 ms、p95 8.15 ms）。
据此判定：#3 的病根是「别人回话时它答不过来」，逐帧静默太贵 → 需整轮突发或第二路 CAN
（用户 2026-11-15 决定：先记录，补一块 USB-CAN 后再上第二路；此前不再为 #3 牺牲其余三台）。

- [x] 第 0 段 离线自测（`test/test_scheduler.py` 8 项通过）。
- [x] 能力档案 / 调度 / 状态缓存 / 设备 / 录制 / 只读内核 / 保留回复槽（`reply_timeout_ms`）。
- [ ] **第 1 段正式验收（2026-11-15 15:18–15:28 已跑 10 分钟，结论：未通过）**：`--record` 全程 tx **919.4** 帧/s、rx 910.7 帧/s、录制 dropped 0（session 24 MB，600.16 s），`/proc/pcan` errors 计数 0、无 Oops、机器未重启。逐台（`0x92` / `0x9C`）：#1 **125.2 / 134.1 Hz、0.00%**；#2 127.0 / 133.1 Hz、**0.12 / 0.19%**（非零，严格按「零丢」也不达标）；#4 110.1 / 118.0 Hz、**0.00%**；**#3 仅 30.1 Hz、`0x9C` 丢 21.8%**（`0x9A` 丢 18.0%）。台间差距远超 5% → **第 1 段整体未通过，卡点仍是 #3**，与 2026-11-14 的结论一致。CPU 未在 10 min 段采样（12 s 冒烟整机 25.1%），下次用新脚本自动采。
- [x] **10 分钟会话的导出交叉校验（2026-11-15 15:32，独立于进程内统计）**：`export_session` 读原始 `motors.bin` 得到 records **1,098,093** = tx 551,649 + rx 546,444（逐条对得上，无缺记录）；`state_rows` 546,440，`motors_states.csv` **546,441 行**（含表头）＝1+546,440，`motors_frames.csv` **1,098,094 行**＝1+1,098,093。逐命令帧间隔中位：#1/#2/#4 `0x92`/`0x9C` **6.65–6.67 ms（150 Hz）**、`0x9A` 27.0–33.4 ms；#3 `0x92` **33.08 ms（30 Hz）**、`0x9A` **133 ms**、`0x9C` p95 77.9/max 138 ms——与进程内 report 一致。Windows `pull_session.ps1` 一键拉取 90 MB 成功（manifest 1,840 B / states 30.1 MB / frames 60.2 MB / npz 3.2 MB）。**首帧 `angle_src=2` 的偏大值再次复现**（t=0.005 s、#1 deg −59.65），画曲线按 `angle_src==1` 过滤。
- [x] `arm_controller` 改成纯算法框架（2026-11-15，D 段）：`arm_controller/arm_controller/algorithm.py` 冻结契约 `step(快照, dt) → [Command]`（`stop/speed/position/torque/hold`），`Passthrough` 只把指令口最近一次指令原样交回、无输入时返回空列表——**不猜、不补、不维持**（维持是执行侧的事）。`arm_controller/arm_controller/replay.py` 是回放节点：喂 session 的 `motors.bin`，按固定 `dt` 调 `step()`，离线可跑（合成 50 帧/0.5 s → 10 步、0 指令）。
- [x] `can_bridge` 库化：`pcan_chardev.py` 是纯库（打开/收发/时间戳/错误统计），`device.py` 直接 import 它、同进程调用；`bridge_node.py` 保留为薄节点（工具/抓包），两者互斥占用设备。
- [x] **2026-11-15 15:0x 真机验收（D 段）**：unit 装进 `/etc/systemd/system/` 并 `start` 成功——`/arm/motor_states` 121.9 Hz、`/arm/status` 1 Hz、四台在线、`tx_frames` 增长；`stop` + `start arm-motion` 回滚成功。
- [x] **杀进程演练（2026-11-15 15:01）**：`kill -9` 节点 → systemd `Restart=on-failure` 在约 2 s 内拉起新 pid，话题恢复 122.9 Hz、四台在线；日志可见 `Stopped → Started`。
- [x] **设备掉线演练（2026-11-15 15:07，软件注入）**：`runner --fail-device-after 6`（6 s 后 `dev.close()` 再抛 `RuntimeError`，等价于 USB-CAN 从进程脚下消失）→ 日志 `RuntimeError: 注入设备失效：运行 6.0s 后关闭 /dev/pcanusb32`、`Failed with result 'exit-code'`、2 s 后自动 `Started`，`NRestarts=1`、进程重新拉起。**这不等价于物理拔线**（物理层误码/bus-off 不会出现），真正的拔线演练仍需现场做。
- [x] **5 GB 配额真机验证（2026-11-15 15:01）**：用 150 KB 小配额跑 4 个会话（每个约 66 KB）——第 4 个会话启动时最旧的 `s0` 被删除，剩 `s1/s2/s3`，与「满 90% 覆盖最旧」实现一致；`.keep` 逻辑离线测试已覆盖。
- [x] **界面链路端到端（2026-11-15 15:0x）**：新栈 unit + `tcp_gateway`（`allow_can_send=false`）在 8888 上按旧协议推遥测——4 s 内客户端收到 `hello` 1 条、`motor` 485 条（≈121/s，四台轮流）、`status` 4 条、`record` 5 条；`motor` 字段 `id/online/deg/vel/cur/src/err` 与旧栈一致。**真实 Windows 界面未在本次由本人点开验证**，但协议与数据流已按同一帧格式跑通。
- [x] ROS 节点壳（`node.py`，2026-11-15）：只读，发布 `/arm/motor_states`（每台 30 Hz）与 `/arm/status`（实测 1.000 Hz），字段/类型与旧 `arm_controller` 完全一致，角度换算复用 `arm_controller.state.update_from_parse`（不在本包复制第二份）。真机验证：#1 deg 0.3467、#4 21.32、online_ids [1,2,3,4]；退出显式销毁定时器、无 RCLError。**尚未与网关/Windows 界面做端到端联调**（留到 C 段接管前）。
- [x] 安全层 `safety.py`（2026-11-15，**已接入发送路径并完成真机演练**）：单台静默 100 ms 降级、250 ms 闩锁并产出 0x81（`--stale-ms/--lock-ms` 可调），`runner --safety --allow-write` 才真发帧，`--drop-motor N` 是注入口（照常问、把回复当没到）。**真机演练 2026-11-15 15:0x：从启动到四台 0x81 发出 0.293 s**（日志 `stop_frames:4, reason "# 4 静默 253 ms 超过 250 ms"`），满足 ≤350 ms；演练后 `arm-motion` 恢复、四台在线、角度未变。复位语义：人工复位无条件清闩锁，若仍无回复 250 ms 内再闩锁。**未做**：拔 CAN 线、一键失能（0x80 会让 #3 掉电，需现场安全姿势再演练）；杀进程与软件注入掉线已做（见上两条）。
- [x] 指令口 `command.py`（2026-11-15，**仅离线**）：优先级（安全 `0x81` < 算法 < 遥控）、时限过期即丢、一台一条（同级后来者替换、低优先级不许顶掉高优先级）、执行侧闩锁期一律拒绝、`due()` 守同台最小间隔；`test/test_command.py` 7 项通过。**未接进 runner**——写帧要等第 2 段四项演练齐了才允许。
- [x] 覆盖轮语义（`scheduler.py`，2026-11-15）：`Slot.round` 从 0 起，每台的每条命令各发过一次才算一轮，`Plan.rounds`/`round_period_ms` 进 `to_dict()` 供遥测与记录；`test_round_coverage` 覆盖「每轮命令齐全 + 轮数 ≈ 最慢命令帧数/电机数」。第 1 段只读内核不看它，行为不变；第 2 段读→算→写用它当屏障。
- [x] **节点壳支持录制（2026-11-15，补靶场刚需）**：`node.py` 新增参数 `record/session_root/tag/keep/imu`（默认 `record=false`，不擅自占盘）。设备只能被一个进程独占，所以"界面看得见 + 原始数据同时落盘"必须在**同一个 node 进程**里做。真机 60 s 验证：`/arm/motor_states` 实测 **108.97 Hz**（四台 ×30 Hz，含调度抖动）、`/arm/status` mode=1；session 9.9 MB（`motors.bin` 2,478,928 B、`report.json` 8,822 B）、IMU `base.bin` 3,759,360 B + `muzzle.bin` 4,009,472 B 同目录；SIGTERM 后 `report.json` 正常写出（说明 finally 里的收尾没丢）。靶场操作单见 `Jetson_Orin_NX/tools/diag/runbook_field.md`。
- [x] **第二路 CAN 的收益已量化（2026-11-15 离线 what-if）**：用同一份能力档案（min gap 1.66/2.64/2.64/1.42 ms）做规划对比——#3 保留 3.5 ms 回复窗口时每台规划 **239 帧/s**（总线 877），把该窗口去掉后每台 **323–338 帧/s**（总线 1322，+35–41%）。也就是说第二块 USB-CAN 不只是救 #3，还能把另外三台的天花板抬高约 1.4 倍。
- [x] **一键失能 0x80 演练（2026-11-15 15:46，对象 #4 手腕）**：用新工具 `Jetson_Orin_NX/tools/diag/drill_disable.py`（默认只允许 #4、必须 `--yes-write`、没 `--allow-any` 不动高势能轴）。实测回显 **1.312 ms**（要求 ≤100 ms）、回显帧 `0x244: 80 00…`；失能后角度仍可读且稳定 **21.35°**；发 0x81 后连续 5 拍 **21.35°、漂移 0.000°**。**教训**：0x92 的角度键是 `pos` 不是 `deg`，第一版脚本因此误判"无应答"（保护逻辑挡住了，没发帧）。
- [x] **物理拔 USB-CAN 演练（2026-11-15 15:46:30–15:46:41，用户现场插拔 11 s）**：驱动立刻报 `OSError: [Errno 19] No such device`，但**暴露了一个真 bug**——`node.py` 原来在总线线程异常后只记日志并继续 spin，systemd 认为进程还活着，**永不重启**；插回去也没人重开设备，现象就是「服务 active、`/arm/motor_states` 一条不出」。已修：异常路径改为 `os._exit(1)`，交给 `Restart=on-failure` 重开设备；同时 unit 补 `StartLimitIntervalSec=0`（否则拔线 >10 s 会因 5 次/10 s 限流锁死在 failed）。**修复后软件复现验证**（2026-11-15 15:48，`unbind` pcan 接口模拟拔线）：进程退出 → `Failed with result 'exit-code'` → 2 s 后重启 → 设备不在时 `FileNotFoundError` 继续退 → `bind` 回来后新 pid 21436 正常启动、`/arm/motor_states` 恢复出数，`NRestarts=2`。**接口 unbind 不等于物理层拔插**（不会出现 bus-off/误码），但进程侧行为与真拔线一致。
- [x] **设备独占闸（2026-11-15 17:44，第一次长稳作废后补）**：第一次 2 小时长稳（15:49:31 起）跑到 15:50:55 时，一个**遗留脚本的收尾命令**把 `arm-motion` 拉了起来——两个主同时抢总线，四台一起丢 30–70%、AIMD 全部退到 0.2 地板，而 systemd 仍报 `active`。停掉旧栈后当前窗口立刻恢复到 30/30，根因确认。`device.py` 已加两道闸：`flock` 挡本框架第二份、扫 `/proc/*/fd` 挡别的进程（报错带 pid）。真机验证：旧栈在跑时 runner 立刻报 `已被 pid [25910] 打开…` 并退出；停栈后正常跑通。作废的两次会话（878 MB + 1.1 MB）已删，干净的长稳 17:44:10 起跑（`soak_2h_c`，电机 + IMU 同 session）。
- [x] **连续 2 小时长稳（2026-11-15 17:44:10–19:44:12，`soak_2h_c`，电机 + IMU 同 session）**：7097 个窗口、tx **6,614,018** / rx 6,551,143（931.9 / 923.1 帧/s）、session **1.2 GB**、`DONE rc=0`。逐台 `0x9C`：**#1 965,067/965,077（0.00%）**、**#2 956,746/957,977（0.13%）**、**#4 851,391/851,391（0.00%）**、**#3 162,311/213,229（23.88%）**——#3 全程 scale 0.2、7091 个窗口触底，与已知硬件特性一致。**随时间无劣化**：#1/#2/#4 全程 136/136、135/135、120/120，缩放恒 1.0。看门狗 2 小时零次双主告警。**IMU 侧发现一个新问题**：muzzle 7,200,575 帧（1000.02 Hz）满额，但 **base 只有 6,750,830 帧（937.6 Hz，缺 6.2%）**，同时 base 的 `resync_bytes` **38,564,145**（muzzle 仅 3,889）、crc_bad 10 → 疑 base 那条 USB 链路在长时传输中成片丢字节，**待查**（换口/换线、看是否随温升或 USB 队列增长）。收尾细节：19:44:12 脚本 trap 已把 `arm-motion` 起回，但看门狗仍在自己的 7200 s 窗口内，19:44:15 又把它停掉——**这是看门狗的设计行为，不是故障**；已手动 `systemctl start arm-motion` 恢复。
- [x] 会话管理 `arm_session`（`session_tool.py`，2026-11-15）：`list/keep/quota/prune`，与 `recorder.py` 共用同一套 `.keep`+90% 阈值实现（不复制规则）；真机验证 10 个会话 0.17 GiB / 5.0 GiB、`keep`→`--off` 往返成功、`_blackbox` 不列不删；`test/test_session_tool.py` 3 项（含"内部目录不参与配额"）；pytest 合计 **20 项**全绿。
- [x] 确定性自检（`test/test_determinism.py`，2026-11-15）：钉住第 0 段判据——①同一 registry/profile 两次 `plan()` 的槽位序列（时间/电机/命令/轮次）逐条相同，且 `scale=0.5` 必须真的改变结果；②同一份录制 bin 两次 `replay()` 的步数与指令数相同；③同一批解析结果两次 `snapshot()` 逐字段相同。Jetson 上 3 项通过（这组测试需要 `../arm_controller` 在 PYTHONPATH，`run_all.sh` 已加）。顺带发现 `algorithm.py`/`replay.py` 之前只进了仓库、没部署到 Jetson，已补 scp + `colcon build --packages-select arm_controller`。
- [x] 离线测试一键跑（2026-11-15）：`test/run_all.sh`（pytest **23 项** + `test_blackbox`/`test_export`/`test_safety`/`test_safety_run` 四个脚本），Jetson 上全 PASS；顺带修了 `test_self_calibration.py` 在 py3.10 下不接受的嵌套引号 f-string。
- [x] 10 分钟验收脚本（`Jetson_Orin_NX/tools/diag/acceptance_10min.sh`，2026-11-15）：停旧栈 → 只读内核 `--record` → 自动出判定表（逐命令 Hz/丢包、台间差距、整机 CPU、`/proc/pcan` 新增错误）→ `trap` 起回 `arm-motion`；报告落 `~/arm_sessions/last_report.json`。已用它跑完 10 分钟（结果见上）；**<2 分钟的窗口含启动爬升，只作冒烟**。
- [x] 录制接真机（2026-11-15 14:36–14:38，`--record`）：120.2 s、tx 109,797 / rx 106,730 / dropped 0，`motors.bin` 4,763,606 B = 12 + 22×216,527，格式与 `ARMREC01/1` 吻合；5 GB 配额与 `.keep` 逻辑已随 `recorder.py` 就位（未真机触发淘汰）。
- [x] IMU 录制并入同一 session（2026-11-15 14:42）：`runner --imu` 调 `imu_link`，在 `<session>/imu/<ts>_imu/` 写 base/muzzle；30 s 实录两路各 30,596 条（≈1000 Hz）、同 CLOCK_MONOTONIC；`imu_ctl record start --parent <dir>` 已向后兼容。
- [x] 自标定模块（`self_calibration.py`，2026-11-15）：逐台二分逼近自身帧间隔、量往返时延与回复窗口，写 `profile.json`；离线假设备验证通过（`test/test_self_calibration.py`），**尚未真机跑**（需先 `systemctl stop arm-motion`）。CLI：`arm_calibrate --registry ... --profile ...`，`--dry-run` 只看不写。
- [x] 自标定**真机跑通**（2026-11-15 14:35，`--dry-run` 未写盘）：同一命令重复间隔 #1 **1.66**、#2 **2.64**、#3 **2.64**、#4 **1.42** ms；往返中位 1.44 / 2.86 / 2.87 / 1.29 ms。口径注意：这是**同一条命令反复问**的间隔，比 2026-11-14「三条命令交替、同台 2.05 ms」更严（交替时同一条命令 6 ms 才重复一次）；调度器按更严值排表，安全但牺牲吞吐。落盘前建议再用带过滤的版本复测一次（已修「上一拍应答被误当本次应答」的漏洞）。
- [x] 驱动 `dwTime` 与 CLOCK_MONOTONIC 偏移标定（2026-11-15，`tools/diag/dwtime_probe.py`）：µs 分辨率确认（`wUsec` 0–999 全用到）；用户态时间戳抖动 σ=65–108 µs、p05–p95≈0.33 ms；30–60 s 内漂移落在噪声内（±2–7 ppm）；偏置每次驱动加载/重插都变，已落 `~/ROS2/arm_ws/config/dwtime.json`（带 `uptime_s`），换机/重启驱动必须重测。结论：录制时间戳误差 ±0.1–0.2 ms，电机与 IMU 直接用 `monotonic_ns()` 对齐即可，不引入驱动时钟。
- [x] 常开 5 分钟「黑匣子」滚动环（`blackbox.py`，2026-11-15）：`runner --blackbox` 写入 `~/arm_sessions/_blackbox/`，每段 300 s、总配额 40 MB（约 16 分钟）；真机 18 s 实测 `motors.bin` 684,080 B = 12 + 22×31,094。换段先开新段再关旧段，开新段失败时旧段继续写（不会静默死掉）；`SessionRecorder` 同一秒撞名自动加 `-2/-3`。离线自测 `test/test_blackbox.py` 覆盖换段不丢数据与配额淘汰。

## 七、口径纪律：采样率 ≠ 闭环频率，单台 ≠ 多台共总线（用户 2026-11-15 定）

三组数含义不同，写报告、写论文、给用户汇报时必须带场景：

| 场景 | 状态 | 数字 |
|---|---|---|
| 单台独占总线（只读） | 实测 2026-11-14 | 单问 0x92 到 488 次/s；三命令一轮 162–217 Hz 零丢 |
| 四台同总线（只读） | 实测 2026-11-15，3 min | #1/#2/#4 各 295/295/256 帧/s 零丢；总线 917.6 帧/s |
| 闭环（读→算→写） | **未实测** | 仅推算：单台 162–217 Hz（3 帧/轮）；四台 76–108 Hz |

必须记住的四条：

1. "295 Hz" 是每台**三种查询合计**（0x92 124.6 + 0x9C 133.6 + 0x9A 37.3），不是每条命令 295。
2. 四台同总线那组里 #3 被限流到 71 帧/s 且丢 18–39%；其余三台的零丢是在此前提下取得的。
3. 闭环频率是**推算**（按 2026-11-14 单台零丢实测的帧间隔：X6-40 2.05 ms/帧、X8-PRO/X2-7 1.54 ms/帧；3 帧/轮）。早前写的 143–177 Hz 把往返与间隔**重复计入**，已更正；写帧（0xA1/0xA2/0xA9/0xA6）一条都没上过总线，算法为空，**闭环（读→算→写）仍未实测**。调度器 2026-11-15 已有覆盖轮语义（`Slot.round`：每台的每条命令各发一次算一轮）；实测 1352 帧/s 的规划下 **38 轮/s**，即轮周期约 26 ms——这是写帧与 `step()` 可用的时间粒度。
4. 2026-11-15 已跑过一次 **10 分钟**只读验收（结果见 §六：919 帧/s、录制零丢、#3 仍不达标、第 1 段未通过）；**物理拔 USB-CAN（现场插拔 11 s）、一键失能 0x80（#4，回显 1.312 ms）与连续 2 小时长稳（17:44–19:44，`soak_2h_c`，7097 窗口、tx 6.61 M / rx 6.55 M）均已完成**。四项演练至此全部做完；唯一未过的仍是第 1 段的 #3（要第二块 USB-CAN）。

上述判定与复算方法见 `Jetson_Orin_NX/tools/diag/README.md` 的「口径纪律」节。
