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

## 离线自检

不需要真设备、不需要 ROS，Windows 上也能跑：

```
python src/arm_communication/test/test_scheduler.py
python src/arm_communication/test/test_runner_smoke.py
```

第一条验证调度表（同台间隔、均匀性、预算降频、权重比例、通用性），
第二条用假设备把「发—收—解析—计数—落盘」整条链路跑通。
