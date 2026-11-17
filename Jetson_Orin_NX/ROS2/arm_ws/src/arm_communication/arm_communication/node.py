# -*- coding: utf-8 -*-
"""ROS 节点壳（B 段）：把只读内核的状态发布成界面已经在用的话题。

话题契约（与旧 arm_controller 完全一致，tcp_gateway 不用改）：
  - `/arm/motor_states` (arm_interfaces/MotorState)  30 Hz，每台一条
  - `/arm/status`       (arm_interfaces/ArmStatus)    1 Hz，一条

本阶段（B）是**只读**：只发 0x9A/0x9C/0x92，不发任何控制帧；指令口要等 C 段安全链
演练通过后再接。设备被旧栈占用时节点直接报错退出（绝不抢设备）。

角度/速度/电流的显示语义换算复用 `arm_controller.state.update_from_parse`——全项目
只有这一处换算（V3 走相位/多圈双轨、V4 加 E4），不在本包复制第二份。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import rclpy
from rclpy.executors import ExternalShutdownException
from rclpy.node import Node
from std_msgs.msg import Header

from arm_controller.state import MotorView, update_from_parse
from arm_controller.track import V3Tracks
from arm_interfaces.msg import ArmStatus, MotorState

from arm_protocol.capability import from_registry, load_profile
from .runner import ReadOnlyRunner, _load_registry

ONLINE_WINDOW_S = 0.6          # 超过这么久没收到该台任何回复，判离线
MODE_MANUAL = 1                # 与旧栈一致的档位：手动待机（只读）
MODE_LOCKED = 6                # 只读节点没有写通道，必须报 LOCKED，不能伪装成可运动的 MANUAL
LOCK_REASON_OTHER = 3          # 只读/未接管写路径


class CommNode(Node):
    def __init__(self):
        super().__init__("arm_communication")
        self.declare_parameter("registry", "~/ROS2/arm_ws/config/registry.json")
        self.declare_parameter("profile", "~/ROS2/arm_ws/config/profile.json")
        self.declare_parameter("device", "auto")
        self.declare_parameter("dynamic_hz", 150.0)
        self.declare_parameter("state_hz", 30.0)
        self.declare_parameter("status_hz", 1.0)
        self.declare_parameter("blackbox", False)
        # 录制：靶场时界面也要看、数据也要录，两者必须在同一个进程里（设备只能被一个进程占）
        self.declare_parameter("record", False)
        self.declare_parameter("session_root", "~/arm_sessions")
        self.declare_parameter("tag", "ros")
        self.declare_parameter("keep", False)
        self.declare_parameter("imu", False)
        self.declare_parameter("allow_write", False)

        self.allow_write = bool(self.get_parameter("allow_write").value)
        self.registry = _load_registry(Path(_expand(self.get_parameter("registry").value)))
        self._motor_cfg = {int(e["id"]): e for e in self.registry}
        book = from_registry(self.registry, load_profile(self.get_parameter("profile").value),
                             dynamic_hz=float(self.get_parameter("dynamic_hz").value))

        self.views = {m.motor_id: MotorView(m.motor_id) for m in book.motors}
        self.tracks = V3Tracks()
        self.stop_event = threading.Event()
        _dev = str(self.get_parameter("device").value)
        _auto = _dev.strip().lower() in ("auto", "")
        if _auto:
            from .multi import MultiBusRunner
            self.runner = MultiBusRunner(
                book, None, None,
                record=bool(self.get_parameter("record").value),
                session_root=_expand(self.get_parameter("session_root").value),
                tag=str(self.get_parameter("tag").value),
                keep=bool(self.get_parameter("keep").value),
                imu=bool(self.get_parameter("imu").value),
                blackbox=bool(self.get_parameter("blackbox").value),
                on_reply=self._on_reply, stop_event=self.stop_event, quiet=True,
                allow_write=self.allow_write)
        else:
            self.runner = ReadOnlyRunner(
                book, _dev, None,
                record=bool(self.get_parameter("record").value),
                session_root=_expand(self.get_parameter("session_root").value),
                tag=str(self.get_parameter("tag").value),
                keep=bool(self.get_parameter("keep").value),
                imu=bool(self.get_parameter("imu").value),
                blackbox=bool(self.get_parameter("blackbox").value),
                on_reply=self._on_reply, stop_event=self.stop_event, quiet=True)
        self.runner._motor_cfg = self._motor_cfg

        self.pub_state = self.create_publisher(MotorState, "/arm/motor_states", 20)
        self.pub_status = self.create_publisher(ArmStatus, "/arm/status", 10)
        self.state_timer = self.create_timer(
            1.0 / float(self.get_parameter("state_hz").value), self._publish_states)
        self.status_timer = self.create_timer(
            1.0 / float(self.get_parameter("status_hz").value), self._publish_status)

        self.thread = threading.Thread(target=self._run, name="bus", daemon=True)
        self.thread.start()
        self.get_logger().info(
            f"只读通信节点启动：{len(book.motors)} 台，{book.total_requested_hz():.0f} 帧/s 计划")

    # ---- 总线线程 -------------------------------------------------------
    def _run(self) -> None:
        try:
            self.runner.run(minutes=1e9, window_s=1.0)
        except Exception as exc:  # 设备占用/驱动错误：报出来，别静默
            self.get_logger().error(f"只读内核退出：{type(exc).__name__}: {exc}")
            self.stop_event.set()
            # 2026-11-15 实测教训：USB-CAN 被拔掉后这里如果只是"记录 + 继续 spin"，
            # systemd 会认为进程还活着，**永远不重启**；插回去也没人重新打开设备，
            # 表现就是「服务 active、话题一条不出」。正确做法是立刻以非零码退出，
            # 让 Restart=on-failure 去重开设备（runner 的 finally 已把录制收尾、report 写完）。
            os._exit(1)

    def _on_reply(self, mid: int, parsed: dict, t_ns: int) -> None:
        m = self._motor_cfg.get(mid)
        view = self.views.get(mid)
        if not m or view is None:
            return
        update_from_parse(m, view, parsed, self.tracks, time.time())

    # ---- 发布 -----------------------------------------------------------
    def _publish_states(self) -> None:
        if self.stop_event.is_set() or not rclpy.ok():
            return
        now = time.time()
        stamp = self.get_clock().now().to_msg()
        for mid, view in self.views.items():
            if view.last_angle is None:
                continue
            st = MotorState()
            st.header = Header(stamp=stamp, frame_id="")
            st.motor_id = mid
            st.online = view.last_recv_ts is not None and (now - view.last_recv_ts) < ONLINE_WINDOW_S
            st.deg = float(view.last_angle)
            st.vel_dps = float(view.last_spd) if view.last_spd is not None else 0.0
            st.current_a = float(view.last_iq) if view.last_iq is not None else 0.0
            st.angle_src = view.angle_src
            st.error = 0
            self.pub_state.publish(st)

    def _publish_status(self) -> None:
        if self.stop_event.is_set() or not rclpy.ok():
            return
        now = time.time()
        msg = ArmStatus()
        msg.header = Header(stamp=self.get_clock().now().to_msg(), frame_id="")
        msg.mode = MODE_MANUAL if self.allow_write else MODE_LOCKED
        msg.lock_reason = 0 if self.allow_write else LOCK_REASON_OTHER
        msg.online_ids = [mid for mid, v in self.views.items()
                          if v.last_recv_ts is not None and (now - v.last_recv_ts) < ONLINE_WINDOW_S]
        msg.tx_frames = sum(self.runner._sent.values())
        msg.rx_frames = sum(self.runner._recv.values())
        msg.last_alarm = ""
        self.pub_status.publish(msg)

    # ---- 退出 -----------------------------------------------------------
    def shutdown(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=3.0)
        for t in (self.state_timer, self.status_timer):
            try:
                self.destroy_timer(t)
            except Exception:
                pass


def _expand(p: str) -> str:
    import os
    return os.path.expanduser(p)


def main(argv=None) -> int:
    rclpy.init(args=argv)
    node = CommNode()
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.shutdown()
        node.destroy_node()
        rclpy.try_shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
