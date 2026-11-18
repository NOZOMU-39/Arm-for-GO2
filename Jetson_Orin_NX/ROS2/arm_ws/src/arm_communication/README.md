# arm_communication

机械臂的通信与循环层：一条能自适应跑满的「读取 → 计算 → 写回」通道。它自己拥有 CAN 总线，
负责什么时候问哪台电机、问多快、数据怎么缓存、异常怎么停、实验怎么录。

这个包是 2026-11-14 定下的三层分工里的中间层：

| 层 | 包 | 管什么 |
|---|---|---|
| 底层 | `can_bridge` | 帧怎么进出（chardev / socketcan 的唯一实现） |
| 通信与循环 | `arm_communication`（本包） | 什么时候问、问多快、缓存、安全、录制 |
| 算法 | `arm_controller` | 输入状态 → 计算 → 输出指令 |

## 现在有什么

- `capability.py`：每台电机的能力档案（命令字、目标频率、自身帧间隔下限），换型号或增减电机只换档案。
- `scheduler.py`：交错调度器，按目标频率把帧均匀铺开；预算超了统一降频；带 AIMD 自适应系数。
- `state_cache.py`：带接收时刻的状态缓存，给算法的永远是冻结快照。
- `device.py`：chardev 收发适配，接收时刻用 CLOCK_MONOTONIC 纳秒。
- `recorder.py`：一次实验一个 session 目录，原始帧定长落盘；5 GB 配额，满了覆盖最旧，带 `.keep` 的不删。
- `runner.py`：只读测量内核（第 1 段验收用），只发查询帧，绝不发控制帧。
- `self_calibration.py`：自标定。逐台二分逼近「能稳住的最小自身帧间隔」，量每条命令的往返时延和回复窗口，结果写 `profile.json`，下次启动直接复用——换型号、增减电机都不用改代码。

## 怎么跑只读测量（第 1 段）

先停掉旧栈（它会独占设备），再跑本内核，跑完自动把旧栈交还：

```
sudo systemctl stop arm-motion
cd ~/ROS2/arm_ws
PYTHONPATH=src python3 -m arm_communication.runner \
    --registry ~/ROS2/arm_ws/config/registry.json \
    --minutes 10 --record --tag readonly10
sudo systemctl start arm-motion
```

每秒打印一行报表（每台每命令的发送/回收数），结束时打印 JSON 摘要，同时写
`~/arm_sessions/<时间>_readonly10/{motors.bin, session.json, report.json}`。

加 `--imu` 会把 IMU 两路也录进**同一个 session 目录**的 `imu/<时间戳>_imu/` 下
（base.bin / muzzle.bin / meta.json，64 B/条，与电机同 CLOCK_MONOTONIC）；imu-daemon
没起也不影响电机录制，只在日志里告警：

```
PYTHONPATH=src python3 -m arm_communication.runner \
    --registry ~/ROS2/arm_ws/config/registry.json \
    --minutes 5 --record --imu --tag 靶场试验1
```

一次实验导出的就是一个 session 目录，电机与 IMU 都在里面。

## 导出到电脑（论文 / 画图 / 程序后处理）

Jetson 上一条命令把原始帧解成 CSV 与 NPZ：

```
cd ~/ROS2/arm_ws
PYTHONPATH=src/arm_communication:src/arm_protocol:src/arm_controller:src/imu_core \
  python3 -m arm_communication.export_session ~/arm_sessions/<会话名> \
  --registry config/registry.json
```

Windows 上直接拉（脚本会先在 Jetson 导出，再下载到 `D:\CodexCache\arm_sessions\<会话名>\export`）：

```
powershell -ExecutionPolicy Bypass -File Jetson_Orin_NX\tools\pull_session.ps1 -Session <会话名>
# 不给 -Session 就拉 Jetson 上最新的一条
```

产物都在 `<会话名>/export/`：

| 文件 | 内容 | 给谁用 |
|---|---|---|
| `motors_states.csv` | 长表：`t_rel_s,t_ns,motor_id,deg,vel_dps,current_a,angle_src,cmd` | pandas / Excel / 论文曲线 |
| `motors_frames.csv` | 总线原始帧：`t_rel_s,can_id,motor_id,cmd,dir,data_hex` | 审计、回放、复算 |
| `imu_base.csv` / `imu_muzzle.csv` | 1000 Hz 原始量：acc(g)、gyr(deg/s)、quat(WXYZ)、status、temp | 与电机同一时基做对齐 |
| `manifest.json` | 计数、时长、逐台逐命令帧间隔（median/p95/max） | 写论文的方法节 |
| `motors_states.npz` | `t_s/motor_id/deg/vel_dps/current_a` 数组 | `np.load` 一行画图 |

两条口径：**不重采样、不插值**，每行就是一次真实到达；`deg` 是显示语义角（输出轴、含零点/方向）。
V3 每台**第一帧**的 `angle_src=2` 是 0x9C 相位兜底（lastEnc 未开张），可能偏差较大；
画曲线时按 `angle_src==1`（0x92 多圈）过滤即可。

## 部署为新栈（与旧栈互斥）

旧栈 `arm-motion.service` 一个字节都不改。新栈按 `device:=auto` 自动发现
`/dev/pcanusb*`，不固定 32/33。P1 台架期 unit 不写 `Conflicts`：手动停旧栈后再起
新栈，避免误 start 把生产旧栈停掉；P2 切生产时再加 `Conflicts=arm-motion.service`。
总线独占仍由 `device.py` 的 flock + `/proc` 扫描兜底。

```bash
# 装 unit（只装不启用）
sudo cp Jetson_Orin_NX/systemd/arm-communication.service /etc/systemd/system/
sudo systemctl daemon-reload

# 切到新栈
sudo systemctl stop arm-motion
sudo systemctl start arm-communication
systemctl is-active arm-communication

# 回滚（一条命令）
sudo systemctl stop arm-communication
sudo systemctl start arm-motion
```

默认**不开机自启**（不 `enable`）：先在桌上手动起、确认话题与安全动作都正常，再决定
要不要让它接管开机流程。

另有一条常开的「黑匣子」滚动环，不写进实验 session，专门用来事后复盘总线：

```
PYTHONPATH=src python3 -m arm_communication.runner \
    --registry ~/ROS2/arm_ws/config/registry.json \
    --minutes 30 --blackbox
```

它写到 `~/arm_sessions/_blackbox/`，每段 5 分钟、总共 40 MB 封顶（约 16 分钟），
满了自动丢最旧的段；段文件名带时间戳，原始帧格式与实验录制完全相同。

## 怎么做自标定（换电机、换线、换位置后跑一次）

同样先停旧栈（它会独占设备），标定全程只发查询帧，不改变电机状态：

```
sudo systemctl stop arm-motion
cd ~/ROS2/arm_ws
PYTHONPATH=src python3 -m arm_communication.self_calibration \
    --registry ~/ROS2/arm_ws/config/registry.json \
    --profile  ~/ROS2/arm_ws/config/profile.json
sudo systemctl start arm-motion
```

每台会打印若干档「间隔 → 收到几帧」，最后给出该台的自身帧间隔、往返时延、回复窗口。
加 `--dry-run` 只打印不写盘；加 `--motors 2,3` 只标定指定台。

## 离线自检

不需要真设备、不需要 ROS，Windows 上也能跑（Linux/Jetson 上是权威环境）：

```
bash src/arm_communication/test/run_all.sh
```

它会跑完 8 个文件：

- `test_scheduler.py`、`test_command.py`（pytest）：调度表、预算降频、AIMD、指令口的优先级/时限/同台间隔/闩锁；
- `test_blackbox.py`：黑匣子换段不丢数据 + 配额淘汰；
- `test_export.py`：导出 CSV/NPZ 的角度换算与 IMU 对齐；
- `test_safety.py`、`test_safety_run.py`：静默分级、闩锁、0x81 停止保持的注入测试；
- `test_self_calibration.py`：假设备设定 2.0/1.5 ms，标定结果须落在允许区间；
- `test_session_tool.py`：会话列出、保留标记往返、配额清理尊重 `.keep`、`_` 开头的内部目录不列不删；
- `test_determinism.py`：同一配置两次排表逐条相同、同一份 bin 两次回放相同、同一批帧两次快照相同（第 0 段判据）。

2026-11-15 在 Jetson 上实测：pytest 23 项通过（含会话管理 3 项、确定性 3 项），四个脚本式自测全 PASS。

## 10 分钟验收（第 1 段）

判据在 `AGENTS.md` §五。把仓库里的 `Jetson_Orin_NX/tools/diag/acceptance_10min.sh`
传到 Jetson 后跑（脚本会自动停旧栈、跑完起回）：

```
bash acceptance_10min.sh 10
```

脚本落盘 `~/arm_sessions/last_report.json` 与一个带 `accept_10min` 标签的 session。
被 #3 卡住时它照样跑完并出报告，但结论只能是「第 1 段未通过」——别拿它去凑第 2 段。

## 界面看得见、数据同时录（靶场用法）

设备只能被一个进程占用，所以「界面刷新 + 原始数据落盘」要放在**同一个 node 进程**里：

```
PYTHONPATH=src/arm_communication:src/arm_controller:src/arm_protocol:src/can_bridge \
  python3 -m arm_communication.node --ros-args \
    -p record:=true -p imu:=true -p tag:=range_01 -p keep:=true
```

参数：`record`（默认 false，不擅自占盘）、`imu`、`session_root`（默认 `~/arm_sessions`）、
`tag`、`keep`。录出来就是普通 session（`motors.bin` + `report.json` + `imu/`），
用 `arm_export` / `pull_session.ps1` 导出。2026-11-15 真机 60 s 验证：
`/arm/motor_states` 108.97 Hz、session 9.9 MB、SIGTERM 后 `report.json` 正常写出。

完整现场步骤见 [`Jetson_Orin_NX/tools/diag/runbook_field.md`](../../../../tools/diag/runbook_field.md)。

## 管理已录的会话（`arm_session`）

录制时带 `--keep` 当然可以，但**录完才决定哪一段要留**更常见。会话目录都在
`~/arm_sessions/<时间戳>_<tag>/`，这条命令管它们：

```
arm_session list       # 按时间列出：大小、是否保留、tag、时长
arm_session keep 2026-11-15T15-18-11_accept_10min        # 标记保留（可只写唯一前缀）
arm_session keep 2026-11-15T15-18-11 --off               # 取消保留
arm_session quota      # 已用多少、上限多少、超阈值时会先删哪几个
arm_session prune --dry-run   # 预览清理；去掉 --dry-run 才真删
```

规则与 `recorder.py` 是同一份实现：**带 `.keep` 的永不自动删**；配额 5 GiB，
超过 **90%** 才动手，且只删最旧的未保留会话。下划线开头的目录（如 `_blackbox`）是内部目录，
自管配额，不会被列进清单、也不会被清理。

