# -*- coding: utf-8 -*-
"""arm_communication — 机械臂通信与循环层（总线主）。

三层分工（2026-11-14 定案）：
  - can_bridge          纯底层 CAN 接口（库 + 薄节点，互斥占用设备）
  - arm_communication   通信与循环层（本包）：能力档案、自标定、调度、状态缓存、
                        安全、录制、对外三窄口
  - arm_controller      纯算法框架：step(状态快照, dt) -> 指令

本包的模块都是「先能离线测」的纯逻辑：capability / scheduler / state_cache
不依赖 ROS、不碰设备，可以在任何机器上用 pytest 跑。
"""

__version__ = "0.1.0"
