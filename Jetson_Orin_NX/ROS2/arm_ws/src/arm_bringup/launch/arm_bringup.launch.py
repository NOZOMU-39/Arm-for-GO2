"""arm_bringup — Jetson 控制栈一键启动(六包收官)

用法(Jetson, 先 source):
  ros2 launch arm_bringup arm_bringup.launch.py                    # 界面主模式(v1): 桥+网关
  ros2 launch arm_bringup arm_bringup.launch.py controller:=true   # 自主任模式: 桥+controller(界面勿连)

模式语义(总线单主纪律):
  - 界面主模式(默认): 总线主 = Windows 界面(经 tcp_gateway); 起 can_bridge + tcp_gateway。
  - 自主任模式(controller:=true): 总线主 = arm_controller(Jetson); 防界面误连双主, 网关不起。
  - controller 轮询周期由 launch 参数 poll_ms 指定(默认 30ms, 2026-11-10 实测 31Hz/台零丢);
    gap_ms 是帧间隔下限(默认 2.0ms); 反馈优先默认即 30ms/2.0ms。
    早期 40ms 设置受 can_bridge 逐帧 INFO 日志拖累只有 18Hz; 日志降为 debug 后
    30ms 周期实测 31Hz/台、约 746 帧/s、3 分钟零丢(2026-11-10)。

⚠️ 用 ExecuteProcess 而非 launch Node: 本栈 console_scripts 由新版 setuptools 装到
   install/*/bin/(launch Node 默认找 libexec 目录会报不存在); 命令名在 source 后的 PATH 可直跑。
"""
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, ExecuteProcess, LogInfo, OpaqueFunction
from launch.conditions import IfCondition, UnlessCondition
from launch.substitutions import LaunchConfiguration


def _stack(context):
    ctrl = LaunchConfiguration("controller").perform(context) == "true"
    tele = LaunchConfiguration("telemetry").perform(context) == "true"
    poll_ms = LaunchConfiguration("poll_ms").perform(context)
    gap_ms = LaunchConfiguration("gap_ms").perform(context)
    actions = [ExecuteProcess(cmd=["can_bridge"], name="can_bridge", output="screen")]
    if tele: