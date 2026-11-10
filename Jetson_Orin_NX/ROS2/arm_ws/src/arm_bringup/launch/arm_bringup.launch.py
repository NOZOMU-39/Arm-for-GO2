"""arm_bringup — Jetson 控制栈一键启动(六包收官)

用法(Jetson, 先 source):
  ros2 launch arm_bringup arm_bringup.launch.py                    # 界面主模式(v1): 桥+网关
  ros2 launch arm_bringup arm_bringup.launch.py controller:=true   # 自主任模式: 桥+controller(界面勿连)

模式语义(总线单主纪律):
  - 界面主模式(默认): 总线主 = Windows 界面(经 tcp_gateway); 起 can_bridge + tcp_gateway。
  - 自主任模式(controller:=true): 总线主 = arm_controller(Jetson); 防界面误连双主, 网关不起。
  - controller 轮询周期由 launch 参数 poll_ms 指定(默认 100ms); 遥测/自主任模式共用。
    gap_ms 是帧间隔下限(默认 5ms)。2026-11-10 实测 31Hz/台(746帧/s)虽零丢但约 2 分钟
    触发 pcan_netdev_rx 内核 Oops 重启, 故默认退回保守 100ms; 30Hz 需先解决驱动。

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
    schedule = LaunchConfiguration("schedule").perform(context)
    same_gap = LaunchConfiguration("same_motor_gap_ms").perform(context)
    poll_order = LaunchConfiguration("poll_order").perform(context)
    read_only = LaunchConfiguration("read_only").perform(context)
    allow_joint = LaunchConfiguration("allow_joint_cmd").perform(context)
    backend = LaunchConfiguration("backend").perform(context)
    chardev = LaunchConfiguration("chardev_dev").perform(context)
    actions = [ExecuteProcess(cmd=["can_bridge", "--ros-args",
                                   "-p", f"backend:={backend}",
                                   "-p", f"chardev_dev:={chardev}"],
                              name="can_bridge", output="screen")]
    if tele:
        actions += [
            LogInfo(msg="遥测模式: can_bridge + arm_controller + tcp_gateway"
                     + ("(只读, 丢弃一切 CAN 发送)" if read_only == "true"
                        else "(语义控制已开, controller 负责限幅/安全链)")),
            ExecuteProcess(cmd=["controller_node", "--ros-args", "-p", f"read_only:={read_only}",
                               "-p", f"poll_interval_ms:={poll_ms}",
                               "-p", f"frame_gap_min_ms:={gap_ms}",
                               "-p", f"schedule:={schedule}",
                               "-p", f"same_motor_gap_ms:={same_gap}",
                               "-p", f"poll_order:={poll_order}"],
                           name="arm_controller", output="screen"),
            ExecuteProcess(cmd=["tcp_gateway", "--ros-args", "-p", "allow_can_send:=false",
                               "-p", f"allow_joint_cmd:={allow_joint}"],
                           name="tcp_gateway", output="screen"),
        ]
    elif ctrl:
        actions += [
            LogInfo(msg="自主任模式: can_bridge + arm_controller —— Windows 界面请勿连接(单主)"),
            ExecuteProcess(cmd=["controller_node", "--ros-args", "-p", f"poll_interval_ms:={poll_ms}",
                                           "-p", f"frame_gap_min_ms:={gap_ms}",
                                           "-p", f"schedule:={schedule}",
                                           "-p", f"same_motor_gap_ms:={same_gap}",
                               "-p", f"poll_order:={poll_order}"],
                           name="arm_controller", output="screen"),
        ]
    else:
        actions += [
            LogInfo(msg="界面主模式: can_bridge + tcp_gateway —— Windows 界面连 Jetson IP 即可"),
            ExecuteProcess(cmd=["tcp_gateway"], name="tcp_gateway", output="screen"),
        ]
    return actions


def generate_launch_description():
    return LaunchDescription([
        DeclareLaunchArgument("controller", default_value="false",
                              description="true=自主任模式(起 arm_controller, 网关停, 界面勿连); "
                                          "false=界面主模式(v1, 起网关供界面接入)"),
        DeclareLaunchArgument("telemetry", default_value="false",
                              description="true=遥测模式: 控制器轮询 + 网关只读转发, 界面只能看不能动"),
        DeclareLaunchArgument("poll_ms", default_value="100",
                              description="controller 轮询周期(ms); 30=31Hz/台但会触发pcan Oops, 100=保守安全档"),
        DeclareLaunchArgument("gap_ms", default_value="5.0",
                              description="帧间隔下限(ms); 只读实测 1.5ms 起零丢, 默认 5.0 保守"),
        DeclareLaunchArgument("schedule", default_value="serial",
                              description="serial=逐台连发3条(旧); interleaved=跨电机交错, 同台间隔由 same_motor_gap_ms 控制"),
        DeclareLaunchArgument("same_motor_gap_ms", default_value="2.0",
                              description="interleaved 下同一台电机的命令间隔(ms); 实测 1.5 零丢、1.0 偶发丢, 2.0 保守"),
        DeclareLaunchArgument("poll_order", default_value="",
                              description="轮询顺序, 逗号分隔电机 ID; 空=按档案顺序, 未列出的电机追加到末尾"),
        DeclareLaunchArgument("read_only", default_value="true",
                              description="true=只发查询, 不发 0x81, 拒绝 JointCmd; false=允许语义控制"),
        DeclareLaunchArgument("allow_joint_cmd", default_value="false",
                              description="true=tcp_gateway 接受 0x07 语义关节指令并转 /arm/joint_cmd"),
        DeclareLaunchArgument("backend", default_value="chardev",
                              description="can_bridge 后端: chardev(PCAN字符设备, 当前默认) 或 socketcan(netdev)"),
        DeclareLaunchArgument("chardev_dev", default_value="/dev/pcanusb32",
                              description="chardev 后端设备节点"),
        OpaqueFunction(function=_stack),
    ])