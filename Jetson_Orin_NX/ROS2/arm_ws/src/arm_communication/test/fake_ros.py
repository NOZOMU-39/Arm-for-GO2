# -*- coding: utf-8 -*-
"""伪 rclpy / std_msgs / arm_interfaces：只为 node.py 的发布与定时器接线做离线回归。

为什么需要它（2026-11-18 P2 复盘）：
  P2 现场只有一条现象 "/arm/motor_states 在 timeout 2s 内没有消息"，而节点本身
  还活着（/arm/status 正常）。要离线回答"状态回调到底跑没跑"，就得把 node.py
  真正 import 进来、真正调用 _publish_states/_tick_hold/_tick_stops，而不能靠
  源码字符串断言——那只能证明代码里写了什么，证明不了运行时会走哪条分支。

本模块**不是** ROS 替代品：不实现 DDS、QoS、executor 并发，也不模拟定时器调度。
它只做三件事：
  - 让 node.py 的 import 成功（rclpy / std_msgs / arm_interfaces 的最小桩）；
  - 记录 create_publisher/create_timer/create_subscription 的注册关系（含回调组）；
  - 让测试手动、按确定顺序调用定时器回调（复现"kind=3 之后每一拍"）。

用法::

    import fake_ros
    fake_ros.install(params={"allow_write": True, "state_hz": 30.0})
    from arm_communication.node import CommNode

一次 install 之后同进程内可重复使用；换参数用 fake_ros.set_params({...})。
"""
from __future__ import annotations

import sys
import time
import types

#: install() 时可被测试改写的全局状态
STATE = {
    "params": {},     # 参数名 -> 值（覆盖 comm node 的 declare_parameter 默认值）
    "ok": True,       # rclpy.ok() 的返回值
}


def install(params=None):
    """把伪模块塞进 sys.modules；返回伪 rclpy 模块。可重复调用。"""
    existing = sys.modules.get("rclpy")
    if existing is not None and getattr(existing, "_FAKE_ROS", False):
        if params:
            STATE["params"].update(params)
        return existing
    STATE["params"].update(params or {})
    mods = _build_modules()
    sys.modules.update(mods)
    return mods["rclpy"]


def set_params(params):
    STATE["params"].update(params or {})


def clear_params():
    STATE["params"].clear()


def set_ok(ok):
    STATE["ok"] = bool(ok)


# ---------------------------------------------------------------- 消息/服务桩
class Message:
    """最小消息基类：只保留字段值；publish 由 Publisher 记录。"""

    _defaults = {}

    def __init__(self, **kw):
        for k, v in self._defaults.items():
            setattr(self, k, list(v) if isinstance(v, list) else v)
        for k, v in kw.items():
            setattr(self, k, v)

    def __repr__(self):
        fields = {k: v for k, v in self.__dict__.items() if not k.startswith("_")}
        return type(self).__name__ + "(" + repr(fields) + ")"


class Header(Message):
    _defaults = {"stamp": None, "frame_id": ""}


class String(Message):
    _defaults = {"data": ""}


class MotorState(Message):
    _defaults = {"header": None, "motor_id": 0, "online": False, "deg": 0.0,
                 "vel_dps": 0.0, "current_a": 0.0, "angle_src": 0, "error": 0}


class ArmStatus(Message):
    _defaults = {"header": None, "mode": 0, "lock_reason": 0, "online_ids": [],
                 "tx_frames": 0, "rx_frames": 0, "last_alarm": ""}


class JointCmd(Message):
    _defaults = {"seq": 0, "motor_id": 0, "kind": 0, "deg": 0.0, "spd_dps": 0.0}


class RegistryEntry(Message):
    _defaults = {}


class CallbackGroup:
    def __init__(self, name="mutually-exclusive"):
        self.name = name

    def __repr__(self):
        return "<CallbackGroup " + self.name + ">"


class MutuallyExclusiveCallbackGroup(CallbackGroup):
    pass


class ReentrantCallbackGroup(CallbackGroup):
    pass


class Parameter:
    def __init__(self, name, value):
        self.name = name
        self.value = value


class Time:
    def __init__(self):
        t = time.time()
        self.seconds = int(t)
        self.nanoseconds = int((t - int(t)) * 1e9)

    def to_msg(self):
        return self


class Clock:
    def now(self):
        return Time()


class Logger:
    def __init__(self, node):
        self.node = node

    def _log(self, level, msg, args):
        self.node.logs.append((level, msg % args if args else msg))

    def debug(self, msg, *a):
        self._log("debug", msg, a)

    def info(self, msg, *a):
        self._log("info", msg, a)

    def warn(self, msg, *a):
        self._log("warn", msg, a)

    def warning(self, msg, *a):
        self._log("warn", msg, a)

    def error(self, msg, *a):
        self._log("error", msg, a)


class Publisher:
    def __init__(self, msg_type, topic, qos_profile):
        self.msg_type = msg_type
        self.topic = topic
        self.qos_profile = qos_profile
        self.messages = []

    def publish(self, msg):
        self.messages.append(msg)


class Subscription:
    def __init__(self, msg_type, topic, callback, qos_profile, group):
        self.msg_type = msg_type
        self.topic = topic
        self.callback = callback
        self.qos_profile = qos_profile
        self.callback_group = group


class Service:
    def __init__(self, srv_type, name, callback):
        self.srv_type = srv_type
        self.name = name
        self.callback = callback


class Timer:
    """只记录 period/callback/group；不自己调度，由测试决定何时 fire()。"""

    def __init__(self, period, callback, group):
        self.period = float(period)
        self.callback = callback
        self.callback_group = group
        self.destroyed = False

    def destroy(self):
        self.destroyed = True

    def fire(self):
        return self.callback()


class Node:
    # 注意：不要用 self._name —— node.py 自己有一个 _name(mid) 方法，真 rclpy 的
    # Node 也不占用这个名字；桩里用 node_name，避免把方法遮成字符串。
    def __init__(self, name="fake_node", **_kw):
        self.node_name = name
        self.logs = []
        self._params = {}
        self.publishers = {}
        self.subscriptions = []
        self.services = []
        self.timers = []
        self.default_callback_group = MutuallyExclusiveCallbackGroup()
        self.destroyed = False
        self._logger = Logger(self)

    # ---- 参数 ---------------------------------------------------------
    def declare_parameter(self, name, default=None, **_kw):
        if name not in self._params:
            self._params[name] = STATE["params"].get(name, default)
        return Parameter(name, self._params[name])

    def get_parameter(self, name):
        if name not in self._params:
            raise KeyError("参数未声明: " + str(name))
        return Parameter(name, self._params[name])

    # ---- 端点 ---------------------------------------------------------
    def create_publisher(self, msg_type, topic, qos_profile=10, **_kw):
        pub = Publisher(msg_type, topic, qos_profile)
        self.publishers[topic] = pub
        return pub

    def create_subscription(self, msg_type, topic, callback, qos_profile=10,
                            callback_group=None, **_kw):
        sub = Subscription(msg_type, topic, callback, qos_profile,
                           callback_group or self.default_callback_group)
        self.subscriptions.append(sub)
        return sub

    def create_service(self, srv_type, srv_name, callback, **_kw):
        srv = Service(srv_type, srv_name, callback)
        self.services.append(srv)
        return srv

    def create_timer(self, timer_period_sec, callback, callback_group=None, **_kw):
        # 真 rclpy: callback_group 省略 -> 节点默认回调组（MutuallyExclusive）
        group = callback_group if callback_group is not None else self.default_callback_group
        timer = Timer(timer_period_sec, callback, group)
        self.timers.append(timer)
        return timer

    def destroy_timer(self, timer):
        if timer is not None:
            timer.destroy()

    def get_clock(self):
        return Clock()

    def get_logger(self):
        return self._logger

    def get_name(self):
        return self.node_name

    def destroy_node(self):
        self.destroyed = True


class ExternalShutdownException(Exception):
    pass


class MultiThreadedExecutor:
    def __init__(self, num_threads=None, **_kw):
        self.num_threads = num_threads
        self.nodes = []
        self.shutdown_called = False

    def add_node(self, node):
        self.nodes.append(node)

    def spin(self):
        return

    def shutdown(self, timeout_sec=None):
        self.shutdown_called = True


def _service_cls(name):
    class _Request(Message):
        _defaults = {}

    class _Response(Message):
        _defaults = {}

    return type(name, (), {"Request": _Request, "Response": _Response})


def _build_modules():
    rclpy = types.ModuleType("rclpy")
    rclpy._FAKE_ROS = True
    rclpy.ok = lambda: bool(STATE["ok"])
    rclpy.init = lambda args=None, **_kw: None
    rclpy.shutdown = lambda: None
    rclpy.try_shutdown = lambda: None

    node_mod = types.ModuleType("rclpy.node")
    node_mod.Node = Node
    cb_mod = types.ModuleType("rclpy.callback_groups")
    cb_mod.MutuallyExclusiveCallbackGroup = MutuallyExclusiveCallbackGroup
    cb_mod.ReentrantCallbackGroup = ReentrantCallbackGroup
    ex_mod = types.ModuleType("rclpy.executors")
    ex_mod.ExternalShutdownException = ExternalShutdownException
    ex_mod.MultiThreadedExecutor = MultiThreadedExecutor
    rclpy.node = node_mod
    rclpy.callback_groups = cb_mod
    rclpy.executors = ex_mod

    std = types.ModuleType("std_msgs")
    stdmsg = types.ModuleType("std_msgs.msg")
    stdmsg.Header = Header
    stdmsg.String = String
    std.msg = stdmsg

    ai = types.ModuleType("arm_interfaces")
    aimsg = types.ModuleType("arm_interfaces.msg")
    aimsg.ArmStatus = ArmStatus
    aimsg.JointCmd = JointCmd
    aimsg.MotorState = MotorState
    aimsg.RegistryEntry = RegistryEntry
    aisrv = types.ModuleType("arm_interfaces.srv")
    # 与 arm_interfaces/srv/*.srv 一一对应：新增服务必须同步这里，否则 5 个 node 级
    # 离线测试会在收集阶段就 ImportError（2026-11-24 录制改造加 RecordControl 后的坑）。
    for _name in ("GetRegistry", "RecordControl", "RemoveRegistryEntry", "SafetyReset",
                  "Scan", "SetCalib", "SetLimits", "SetRegistry", "SetZero"):
        setattr(aisrv, _name, _service_cls(_name))
    ai.msg = aimsg
    ai.srv = aisrv

    return {
        "rclpy": rclpy,
        "rclpy.node": node_mod,
        "rclpy.callback_groups": cb_mod,
        "rclpy.executors": ex_mod,
        "std_msgs": std,
        "std_msgs.msg": stdmsg,
        "arm_interfaces": ai,
        "arm_interfaces.msg": aimsg,
        "arm_interfaces.srv": aisrv,
    }
