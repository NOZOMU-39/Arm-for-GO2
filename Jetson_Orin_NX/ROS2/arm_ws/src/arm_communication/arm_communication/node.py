# -*- coding: utf-8 -*-
"""ROS 节点壳：只读内核 + 第 2 段写路径（默认只读零写帧）。

话题契约（与旧 arm_controller 完全一致，tcp_gateway 不用改）：
  - `/arm/motor_states` (arm_interfaces/MotorState)  30 Hz，每台一条
  - `/arm/status`       (arm_interfaces/ArmStatus)    1 Hz，一条
  - `/arm/joint_cmd` / `/arm/remote_cmd` (JointCmd)  算法/遥控/界面的意图
  - `/arm/cmd_result`   (String)                      控制器级最终结果
  - `/safety_reset`     (SafetyReset)                 人工复位全局锁

`allow_write=false`（生产默认）时不构造写路径，也不可能发 0x80/0x81/0x88 等写帧；
`allow_write=true` 时才把意图交给 `MultiBusRunner.submit_command`，由总线线程按
优先级/时限/同台间隔发送。设备被旧栈占用时节点直接报错退出（绝不抢设备）。

角度/速度/电流的显示语义换算复用 `arm_controller.state.update_from_parse`——全项目
只有这一处换算（V3 走相位/多圈双轨、V4 加 E4），不在本包复制第二份。
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from pathlib import Path

import rclpy
from rclpy.callback_groups import MutuallyExclusiveCallbackGroup
from rclpy.executors import ExternalShutdownException
from rclpy.node import Node
from std_msgs.msg import Header, String

from arm_controller.commands import plan_command
from arm_controller.enable_guard import DisableTracker, command_allowed
from arm_controller.move_confirm import MoveConfirm
from arm_controller.remote_gate import MOTION_KINDS, SAFETY_KINDS, RemoteMotionQueue
from arm_controller.state import MotorView, update_from_parse
from arm_controller.stop_guard import StopRepeater
from arm_controller.supervisor import MODE_LOCKED, MODE_MANUAL, ArmSupervisor
from arm_controller.algorithm import (
    KIND_HOLD, KIND_POSITION, KIND_SPEED, KIND_STOP, KIND_TORQUE, Command, Passthrough,
)
from arm_controller.track import V3Tracks
from arm_interfaces.msg import ArmStatus, JointCmd, MotorState
from arm_interfaces.srv import SafetyReset
from arm_protocol import angles as arm_angles
from arm_protocol import build as arm_build
from arm_protocol.bytes_ops import pad8
from arm_protocol.capability import from_registry, load_profile

from .command import PRIORITY_ALGORITHM, PRIORITY_SAFETY
from .runner import ReadOnlyRunner, _load_registry

ONLINE_WINDOW_S = 0.6          # 超过这么久没收到该台任何回复，判离线
LOCK_REASON_OTHER = 3          # 只读/安全层闩锁，未接管写路径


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
        self.declare_parameter("algorithm", "passthrough")
        self.declare_parameter("algorithm_hz", 10.0)
        self.declare_parameter("remote_topic", "/arm/remote_cmd")
        self.declare_parameter("remote_rate_hz", 20.0)
        self.declare_parameter("remote_max_age_ms", 250.0)
        self.declare_parameter("remote_motion_enabled", True)

        self.allow_write = bool(self.get_parameter("allow_write").value)
        self._read_only = not self.allow_write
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

        # ---- 第 2 段：指令口 + 安全状态（allow_write=false 时 handler 一律拒绝） ----
        self._remote_topic = str(self.get_parameter("remote_topic").value)
        self._remote_hz = max(5.0, min(50.0, float(self.get_parameter("remote_rate_hz").value)))
        self._remote_max_age = max(0.0, float(self.get_parameter("remote_max_age_ms").value) / 1000.0)
        self.supervisor = ArmSupervisor(has_motors=bool(self._motor_cfg))
        self._stops = StopRepeater()
        self._stop_lock = threading.Lock()
        self._disables = DisableTracker()
        self._disable_lock = threading.Lock()
        self._moves = MoveConfirm(max_resends=4)
        self._move_wake: dict[int, tuple[float, bytes, int]] = {}
        self._armed: dict[int, bool] = {}
        self._last_motion: dict[int, float] = {}
        self._jog_until: dict[int, tuple[float, int]] = {}
        self._last_alarm = ""
        # 第 3 段「算」：默认 Passthrough（无输入就返回空，不猜不补）；接口契约见 arm_controller/algorithm.py
        self.algorithm = Passthrough()
        self._algorithm_hz = max(1.0, min(50.0, float(self.get_parameter("algorithm_hz").value)))
        self._last_algo_t = time.monotonic()
        self._remote_queue = RemoteMotionQueue(max_age_s=self._remote_max_age)
        self._remote_lock = threading.Lock()

        self.pub_state = self.create_publisher(MotorState, "/arm/motor_states", 20)
        self.pub_status = self.create_publisher(ArmStatus, "/arm/status", 10)
        self.pub_cmd_result = self.create_publisher(String, "/arm/cmd_result", 10)
        self._cmd_group = MutuallyExclusiveCallbackGroup()
        self.create_subscription(JointCmd, "/arm/joint_cmd", self._on_joint_cmd, 20,
                                 callback_group=self._cmd_group)
        self.create_subscription(JointCmd, self._remote_topic, self._on_remote_cmd, 20,
                                 callback_group=self._cmd_group)
        self.create_service(SafetyReset, "safety_reset", self._on_safety_reset)
        self.create_timer(0.05, self._jog_watchdog, callback_group=self._cmd_group)
        self.create_timer(0.02, self._tick_disables, callback_group=self._cmd_group)
        self.create_timer(0.02, self._tick_stops, callback_group=self._cmd_group)
        self.create_timer(0.1, self._tick_moves, callback_group=self._cmd_group)
        self.create_timer(1.0 / self._remote_hz, self._tick_remote, callback_group=self._cmd_group)
        self.create_timer(1.0 / self._algorithm_hz, self._tick_algorithm, callback_group=self._cmd_group)

        self.state_timer = self.create_timer(
            1.0 / float(self.get_parameter("state_hz").value), self._publish_states)
        self.status_timer = self.create_timer(
            1.0 / float(self.get_parameter("status_hz").value), self._publish_status)

        self.thread = threading.Thread(target=self._run, name="bus", daemon=True)
        self.thread.start()
        self.get_logger().info(
            f"通信节点启动：{len(book.motors)} 台，{book.total_requested_hz():.0f} 帧/s 计划，"
            f"allow_write={self.allow_write}")

    # ---- 总线线程 -------------------------------------------------------
    def _run(self) -> None:
        try:
            self.runner.run(minutes=1e9, window_s=1.0)
        except Exception as exc:  # 设备占用/驱动错误：报出来，别静默
            self.get_logger().error(f"通信内核退出：{type(exc).__name__}: {exc}")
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
        if parsed.get("cmd") == 0x80:
            # 失能回显: 与发出去的 0x80 对应(全零回显帧), 用于确认失能真的落地。
            with self._disable_lock:
                ack_seq = self._disables.on_echo(mid)
            if ack_seq is not None:
                self.get_logger().info(f"DISABLE #{m['name']} 回显确认")
                self._cmd_result(ack_seq, mid, 4, True, "失能回显确认")
        first = update_from_parse(m, view, parsed, self.tracks, time.time())
        if first:
            # 越限新触发: 只读模式只报警不发 0x81(用户要求绝不写电机)
            if self._read_only:
                self._last_alarm = f"#{m['name']} 反馈{first}越限(只读模式, 未发停止帧)"
                self.get_logger().warn(self._last_alarm)
                return
            # 越限新触发: 只有 2s 内刚发过运动命令才补 0x81；失能/上电初始化时
            # 不能因反馈越限把 0x80 的电机重新施力（2026-11-11 主动力事故教训）。
            if self._armed.get(mid) is False:
                self._last_alarm = f"#{m['name']} 反馈{first}越限(已失能, 未发 0x81)"
                self.get_logger().warn(self._last_alarm)
                return
            last = self._last_motion.get(mid)
            if last is not None and time.monotonic() - last <= 2.0:
                self._send_stop_and_repeat(mid)
                self._last_alarm = f"#{m['name']} 反馈{first}越限, 已发 0x81 停止保持并重发"
            else:
                self._last_alarm = f"#{m['name']} 反馈{first}越限(无近期运动命令, 未发 0x81)"
            self.get_logger().warn(self._last_alarm)

    # ---- 第 3 段「算」：step(snapshot, dt) → 意图，执行侧仍由限幅/使能/0x81 把关 ----
    def _tick_algorithm(self) -> None:
        if self.stop_event.is_set() or not rclpy.ok():
            return
        now = time.monotonic()
        dt_s = now - self._last_algo_t
        self._last_algo_t = now
        snap = {}
        for mid, view in self.views.items():
            if view.last_angle is None:
                continue
            snap[int(mid)] = {
                "deg": float(view.last_angle),
                "vel_dps": float(view.last_spd) if view.last_spd is not None else 0.0,
                "current_a": float(view.last_iq) if view.last_iq is not None else 0.0,
                "t_ns": int(view.last_recv_ts * 1e9) if view.last_recv_ts else 0,
                "angle_src": int(view.angle_src),
            }
        try:
            cmds = self.algorithm.step(snap, dt_s)
        except Exception as exc:  # noqa: BLE001  算法异常不能拖垮总线
            self.get_logger().error(f"算法 step 异常：{type(exc).__name__}: {exc}")
            return
        if not self.allow_write or self._read_only:
            return   # 「算」照跑，但只读栈绝不把意图变成写帧
        for cmd in cmds or []:
            self._exec_algorithm_command(cmd)

    def _exec_algorithm_command(self, cmd: Command) -> None:
        mid = int(cmd.motor_id)
        m = self._motor(mid)
        if m is None:
            return
        kind = cmd.kind
        if kind == KIND_HOLD:
            return
        if kind == KIND_STOP:
            self._send_stop_and_repeat(mid)
            return
        if kind == KIND_POSITION:
            v = self.views.get(mid)
            cur_angle = float(v.last_angle) if (v is not None and v.last_angle is not None) else None
            cur_spd = float(v.last_spd) if (v is not None and v.last_spd is not None) else None
            v3_ready = self.tracks.of(mid).lastEnc is not None if m["proto"] == "V3" else True
            ok, why, frame = plan_command(
                m, v.alarm if v else None, 1, float(cmd.value), 0.0,
                cur_angle, cur_spd, v3_ready)
            if not ok:
                self._last_alarm = f"算法拦截 #{m['name']}: {why}"
                self.get_logger().warn(self._last_alarm)
                return
            self._send(mid, frame, priority=PRIORITY_ALGORITHM, source="algorithm", kind="position")
            tgt = float(cmd.value)
            if cur_angle is not None and math.isfinite(tgt) and math.isfinite(cur_angle):
                self._moves.arm(mid, tgt, cur_angle, time.monotonic(), frame, -1)
            self._last_motion[mid] = time.monotonic()
            return
        if kind == KIND_SPEED:
            v = self.views.get(mid)
            cur_angle = float(v.last_angle) if (v is not None and v.last_angle is not None) else None
            if cur_angle is None or not math.isfinite(cur_angle):
                return
            lim = m.get("limMaxSpd")
            lim = float(lim) if isinstance(lim, (int, float)) and math.isfinite(float(lim)) and lim > 0 else 50.0
            spd = max(-lim, min(lim, float(cmd.value)))
            if abs(spd) < 1e-6:
                return
            lo, hi = m.get("limMinDeg"), m.get("limMaxDeg")
            # 2026-11-17 教训：旧 kind=6 用 1.0° 余量，会放行 94.71 这种“越 94 上限 0.7°”的点动；
            # 算法侧点动不允许再吃余量，必须严格在限位内。
            if spd > 0 and isinstance(hi, (int, float)) and math.isfinite(float(hi)) and cur_angle >= float(hi):
                return
            if spd < 0 and isinstance(lo, (int, float)) and math.isfinite(float(lo)) and cur_angle <= float(lo):
                return
            rot = arm_angles.out2rot(spd, m)
            frame = (arm_build.BUILD_V3["SPEED"](rot) if m["proto"] == "V3"
                     else arm_build.BUILD_V44["SPEED"](50, rot))
            self._cancel_stop_repeat(mid)
            self._send(mid, frame, priority=PRIORITY_ALGORITHM, source="algorithm", kind="jog")
            self._last_motion[mid] = time.monotonic()
            self._jog_until[mid] = (time.monotonic() + 0.35, -1)
            return
        if kind == KIND_TORQUE:
            self.get_logger().warn(f"算法 torque #{m['name']} 未接执行侧，已忽略")
            return
        self.get_logger().warn(f"算法未知指令 {kind!r}，已忽略")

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
        online_ids = [mid for mid, v in self.views.items()
                      if v.last_recv_ts is not None and (now - v.last_recv_ts) < ONLINE_WINDOW_S]
        ev = self.supervisor.on_poll(now, online_ids)
        if ev == "LOCKED":
            self._last_alarm = "全失联 ≥2s → 整臂 LOCKED, 需 SafetyReset 复位"
            self.get_logger().error(self._last_alarm)
        safety = getattr(self.runner, "safety", None)
        mode = self.supervisor.mode
        lock_reason = self.supervisor.lock_reason
        if safety is not None and safety.latched and mode != MODE_LOCKED:
            mode = MODE_LOCKED
            lock_reason = LOCK_REASON_OTHER
        if self._read_only:
            mode = MODE_LOCKED
            lock_reason = LOCK_REASON_OTHER
        msg = ArmStatus()
        msg.header = Header(stamp=self.get_clock().now().to_msg(), frame_id="")
        msg.mode = mode
        msg.lock_reason = lock_reason
        msg.online_ids = online_ids
        msg.tx_frames = sum(getattr(self.runner, "_sent", {}).values())
        msg.rx_frames = sum(getattr(self.runner, "_recv", {}).values())
        msg.last_alarm = self._last_alarm
        self.pub_status.publish(msg)

    # ---- 写路径：只有 allow_write 才可能真的发帧 -------------------------
    def _send(self, mid: int, data: bytes, *, priority: int = PRIORITY_ALGORITHM,
              source: str = "", kind: str = "") -> bool:
        # 失能后 0x81 停止保持会重新上力；除显式失能/使能外一律不发。
        if data and data[0] == 0x81 and self._armed.get(mid) is False:
            return False
        if not self.allow_write or self._read_only:
            return False
        return bool(self.runner.submit_command(
            int(mid), bytes(data), priority=priority, source=source, kind=kind))

    def _send_stop_and_repeat(self, mid: int) -> None:
        """立即发一帧 0x81，并登记 controller 侧重发。"""
        with self._stop_lock:
            self._send(mid, pad8(bytes([0x81])), priority=PRIORITY_SAFETY, kind="stop")
            self._stops.start(mid, time.monotonic())

    def _begin_stop_repeat(self, mid: int) -> None:
        """stop 帧已经发出，只登记后续重发。"""
        with self._stop_lock:
            self._stops.start(mid, time.monotonic())

    def _cancel_stop_repeat(self, mid: int) -> None:
        with self._stop_lock:
            self._stops.cancel(mid)

    def _jog_watchdog(self) -> None:
        """速度点动看门狗：超过 350ms 没刷新就发 0x81。"""
        now = time.monotonic()
        for mid, (deadline, _seq) in list(self._jog_until.items()):
            if self._armed.get(mid) is False:
                self._jog_until.pop(mid, None)
                continue
            if now < deadline:
                continue
            self._jog_until.pop(mid, None)
            try:
                self._send_stop_and_repeat(mid)
                self.get_logger().error(f"JOG 看门狗 #{mid}: 350ms 无刷新，已发 0x81 并重发")
            except Exception as exc:  # noqa: BLE001
                self.get_logger().error(f"JOG 看门狗 #{mid} 停车失败: {exc}")

    def _tick_stops(self) -> None:
        """补发 0x81: 单帧可能被电机忽略，客户端重发不可依赖。"""
        with self._stop_lock:
            due = self._stops.tick(time.monotonic())
        for mid in due:
            try:
                self._send(mid, pad8(bytes([0x81])), priority=PRIORITY_SAFETY, kind="stop")
            except Exception as exc:  # noqa: BLE001
                self.get_logger().error(f"STOP 重发 #{mid} 失败: {exc}")
            else:
                self.get_logger().warn(f"STOP 重发 #{mid}: 0x81")

    def _tick_moves(self) -> None:
        """位置帧确认: 电机偶发收下 0xA4 却不执行（2026-11-12 真机 #3）。

        判据在 arm_controller/move_confirm.py：到位（0.5° 内）就撤计划；还在动就
        刷新截止时间；0.45 s 毫无进展才算丢帧。真机实测单纯重发不够（有时连续
        三条都无视），但先发一帧停止保持(0x81)把它叫醒、隔 80 ms 再补同一条位置帧，
        多数情况立刻执行，所以每一轮都是「0x81 唤醒 → 补发」。最多 4 轮，仍不动
        才报警（那已经是驱动器/机械层面的问题）。
        只覆盖绝对定位（kind=1）与回默认（kind=5）——相对移动没有绝对目标可比。
        """
        now = time.monotonic()

        def angle_of(mid):
            v = self.views.get(int(mid))
            a = v.last_angle if v is not None else None
            return float(a) if isinstance(a, (int, float)) and math.isfinite(float(a)) else None

        # 先补发上一轮唤醒后挂起的帧
        for mid, (due, frame, tries) in list(self._move_wake.items()):
            if now < due:
                continue
            self._move_wake.pop(mid, None)
            name = self._name(mid)
            try:
                self._send(mid, frame)
            except Exception as exc:  # noqa: BLE001
                self.get_logger().error(f"MOVE 唤醒后重发 #{name} 失败: {exc}")
            else:
                self.get_logger().warn(
                    f"MOVE 唤醒后重发 #{name}: 第 {tries} 次(0x81 之后补发位置帧)")

        for act, mid, tries, _seq, frame in self._moves.tick(now, angle_of):
            name = self._name(mid)
            if act == "resend":
                try:
                    self._send(mid, pad8(bytes([0x81])), priority=PRIORITY_SAFETY, kind="stop")
                except Exception as exc:  # noqa: BLE001
                    self.get_logger().error(f"MOVE 唤醒 #{name} 失败: {exc}")
                    continue
                self._move_wake[mid] = (now + 0.08, frame, tries)
            else:
                # 不写 _last_alarm：它会被状态发布带到界面并一直挂着，而这一台
                # 往往在下一条命令就恢复（实测 2 s 后又听使唤），挂着只会制造误报。
                self.get_logger().error(f"#{name} 位置帧唤醒 {tries} 轮仍无动作（等下一条命令重试）")

    def _tick_disables(self) -> None:
        """0x80 回显确认: 超时重发(≤3 次); 仍无回显则向界面报失败并置 last_alarm。"""
        with self._disable_lock:
            actions = self._disables.tick(time.monotonic())
        for act, mid, tries, seq in actions:
            name = self._name(mid)
            if act == "retry":
                self._send(mid, bytes([0x80, 0, 0, 0, 0, 0, 0, 0]), priority=PRIORITY_SAFETY,
                           kind="disable_retry")
                self.get_logger().warn(
                    f"DISABLE #{name} 未回显，重发 {tries}/{self._disables.max_tries}")
            else:
                self._last_alarm = f"#{name} 失能未回显（已重发 {tries} 次）"
                self.get_logger().error(self._last_alarm)
                self._cmd_result(seq, mid, 4, False, f"失能未回显（已重发 {tries} 次）")

    # ---- 命令通道 -------------------------------------------------------
    def _on_remote_cmd(self, msg: JointCmd) -> None:
        """外部映射通道: 安全类直通, 运动类只入最新一条队列。"""
        mid, kind, seq = int(msg.motor_id), int(msg.kind), int(msg.seq)
        if kind in SAFETY_KINDS:
            with self._remote_lock:
                self._remote_queue.clear(mid)
            self._handle_joint_cmd(msg, source="remote")
            return
        if kind not in MOTION_KINDS:
            self._cmd_result(seq, mid, kind, False, "未知遥控指令")
            return
        if not bool(self.get_parameter("remote_motion_enabled").value):
            self._cmd_result(seq, mid, kind, False, "算法控制中，遥控已禁用")
            return
        with self._remote_lock:
            old = self._remote_queue.put(msg)
        if old is not None and int(old.seq) != seq:
            self._cmd_result(int(old.seq), int(old.motor_id), int(old.kind), False,
                             "被更新的遥控指令取代")

    def _tick_remote(self) -> None:
        """固定低频槽: 每台只发最新一条；过期的丢弃并回报，避免延迟运动。"""
        with self._remote_lock:
            fresh, stale = self._remote_queue.pop_ready()
        for msg in stale:
            self._cmd_result(int(msg.seq), int(msg.motor_id), int(msg.kind), False,
                             "遥控指令过期（控制周期拥塞）")
        if not fresh:
            return
        if not bool(self.get_parameter("remote_motion_enabled").value):
            for msg in fresh:
                self._cmd_result(int(msg.seq), int(msg.motor_id), int(msg.kind), False,
                                 "算法控制中，遥控已禁用")
            return
        for msg in fresh:
            self._handle_joint_cmd(msg, source="remote")

    def _on_joint_cmd(self, msg: JointCmd) -> None:
        """高优先级通道(算法/原生): 直接处理，并取消尚未下发的遥控运动帧。"""
        with self._remote_lock:
            self._remote_queue.clear()
        self._handle_joint_cmd(msg, source="joint")

    def _handle_joint_cmd(self, msg: JointCmd, source: str = "joint") -> None:
        mid, kind, seq = int(msg.motor_id), int(msg.kind), int(msg.seq)
        if self._read_only:
            self.get_logger().warn(f"只读模式: 拒绝 JointCmd #{mid} kind={kind}")
            self._cmd_result(seq, mid, kind, False, "read_only=true")
            return
        m = self._motor(mid)
        if m is None:
            self._cmd_result(seq, mid, kind, False, "不在注册表")
            return
        v = self.views.get(mid)
        cur_angle = v.last_angle if v and isinstance(v.last_angle, (int, float)) else None
        cur_spd = v.last_spd if v and isinstance(v.last_spd, (int, float)) else None
        safety = getattr(self.runner, "safety", None)
        latched = bool(safety is not None and safety.latched)
        if kind in (1, 2, 5, 6) and (self.supervisor.mode == MODE_LOCKED or latched):
            why = "整臂 LOCKED，运动指令不放行" if self.supervisor.mode == MODE_LOCKED \
                else "安全层已闩锁，需 SafetyReset 复位"
            self.get_logger().error(f"JointCmd 拒绝: {why}, #{m['name']}")
            self._cmd_result(seq, mid, kind, False, why)
            return
        if not command_allowed(kind, self._armed.get(mid)):
            # 失能后只放行 kind=3(停止保持, 会恢复上力)/4(幂等失能)/7(显式使能)。
            why = "已失能，需先停止保持或使能"
            self.get_logger().warn(f"JointCmd 拒绝 #{m['name']}: {why}")
            self._cmd_result(seq, mid, kind, False, why)
            return
        if kind == 4:
            # 失能: 单发 0x80 后等回显, 由 _tick_disables 重发/报失败; 结果不立即报成功。
            self._cancel_stop_repeat(mid)
            self._jog_until.pop(mid, None)
            self._last_motion.pop(mid, None)
            self._move_wake.pop(mid, None)
            self._moves.cancel(mid)
            self._armed[mid] = False
            if hasattr(self.runner, "set_disabled"):
                self.runner.set_disabled(mid, True)
            with self._disable_lock:
                old = self._disables.start(mid, seq, time.monotonic())
            if old is not None and old != seq:
                self._cmd_result(old, mid, 4, False, "被新的失能命令取代")
            self._send(mid, bytes([0x80, 0, 0, 0, 0, 0, 0, 0]),
                       priority=PRIORITY_SAFETY, kind="disable")
            self.get_logger().info(f"DISABLE #{m['name']} 0x80 已发，等待回显")
            return
        if kind == 7:
            # 使能: 0x88 无回显; 若还有未完成的失能确认则取消, 防重发把电机重新失能。
            self._cancel_stop_repeat(mid)
            self._armed[mid] = True
            if hasattr(self.runner, "set_disabled"):
                self.runner.set_disabled(mid, False)
            with self._disable_lock:
                old = self._disables.cancel(mid)
            if old is not None:
                self._cmd_result(old, mid, 4, False, "使能命令取消了未完成的失能")
            self._send(mid, bytes([0x88, 0, 0, 0, 0, 0, 0, 0]),
                       priority=PRIORITY_SAFETY, kind="enable")
            self.get_logger().info(f"ENABLE #{m['name']} 0x88 已发(无回显)")
            self._cmd_result(seq, mid, kind, True, "使能")
            return
        if kind == 6:
            # 连续速度点动：与旧界面 0xA2 同语义；刷新只维持速度，松手由 kind=3 发 0x81。
            # 看门狗：350ms 没收到刷新就自动 0x81，防浏览器卡死/松手事件丢失后一直转。
            if cur_angle is None or not math.isfinite(float(cur_angle)):
                self._cmd_result(seq, mid, kind, False, "角度未知，不能进入速度模式")
                return
            lim = m.get("limMaxSpd")
            # 未设注册表限速时的默认上限：2026-11-12 由 30 提到 50，
            # 与界面「基础 10°/s × 倍率 1–5 = 最高 50°/s」对齐，不再静默截断倍率。
            lim = float(lim) if isinstance(lim, (int, float)) and math.isfinite(float(lim)) and lim > 0 else 50.0
            spd = max(-lim, min(lim, float(msg.spd_dps)))
            if abs(spd) < 1e-6:
                self._cmd_result(seq, mid, kind, False, "速度 0，应使用 STOP_HOLD(kind=3)")
                return
            # 越限锁定态把同向拦截余量从 1° 放大到 2°(与 monitor_limit 的回差一致),
            # 让控制器在报警未解除前更硬地拦住继续往限位里推；反向退出仍放行。
            lo, hi = m.get("limMinDeg"), m.get("limMaxDeg")
            # 2026-11-17 教训：旧 1.0° 余量会放行 94.71 这种“越 94 上限 0.7°”的点动；
            # 正常态不再吃余量，只有越限锁定态保留 2° 更早拦截。
            margin = 2.0 if (v is not None and v.alarm.get("ang")) else 0.0
            if spd > 0 and isinstance(hi, (int, float)) and math.isfinite(float(hi)) and float(cur_angle) >= float(hi) - margin:
                self._cmd_result(seq, mid, kind, False, f"已到上限 {hi}°，正向点动拦截")
                return
            if spd < 0 and isinstance(lo, (int, float)) and math.isfinite(float(lo)) and float(cur_angle) <= float(lo) + margin:
                self._cmd_result(seq, mid, kind, False, f"已到下限 {lo}°，反向点动拦截")
                return
            rot = arm_angles.out2rot(spd, m)
            frame = arm_build.BUILD_V3["SPEED"](rot) if m["proto"] == "V3" else arm_build.BUILD_V44["SPEED"](50, rot)
            self._cancel_stop_repeat(mid)   # 新点动覆盖旧停止重发, 避免互相打架
            self._send(mid, frame, source=source, kind="jog")
            self._last_motion[mid] = time.monotonic()
            self._jog_until[mid] = (time.monotonic() + 0.35, seq)
            self.get_logger().info(f"JOG #{m['name']} {spd:+.2f}°/s")
            self._cmd_result(seq, mid, kind, True, f"jog {spd:+.2f}°/s")
            return
        self._jog_until.pop(mid, None)   # 位置/停止/失能/回位命令都撤销速度看门狗
        if kind in (1, 2, 5):
            self._cancel_stop_repeat(mid)
        if kind in (3, 4, 7):
            self._last_motion.pop(mid, None)   # 停止/失能/使能后，限幅反馈不得再补 0x81

        v3_ready = self.tracks.of(mid).lastEnc is not None if m["proto"] == "V3" else True
        ok, why, frame = plan_command(m, v.alarm if v else None, int(msg.kind),
                                      float(msg.deg), float(msg.spd_dps),
                                      cur_angle, cur_spd, v3_ready)
        if not ok:
            self._last_alarm = f"JointCmd 拦截 #{m['name']}: {why}"
            self.get_logger().warn(self._last_alarm)
            self._cmd_result(seq, mid, kind, False, why)
            return
        if kind == 3:
            # 停止保持即恢复上力: 取消未完成的失能回显重发, 并清掉失能闩锁;
            # 界面不再提供「使能」按钮, 下一次运动由客户端先发 kind=3 或直接按停止保持。
            with self._disable_lock:
                old = self._disables.cancel(mid)
            if old is not None:
                self._cmd_result(old, mid, 4, False, "停止保持取消了未完成的失能")
            self._armed[mid] = True
            if hasattr(self.runner, "set_disabled"):
                self.runner.set_disabled(mid, False)
        self._send(mid, frame, priority=PRIORITY_SAFETY if kind in (3, 4, 7) else PRIORITY_ALGORITHM,
                   source=source, kind=str(kind))
        self._move_wake.pop(mid, None)   # 新命令撤销旧的唤醒补发
        if kind in (1, 5):
            # 绝对定位/回默认：登记确认计划，丢帧由 _tick_moves 唤醒后补发。
            # kind=5 的目标是控制器档案里的默认位置；相对移动(kind=2)没有绝对目标可比。
            tgt = float(msg.deg) if kind == 1 else m.get("defaultPosDeg")
            if (cur_angle is not None and isinstance(tgt, (int, float))
                    and math.isfinite(float(tgt)) and math.isfinite(float(cur_angle))):
                self._moves.arm(mid, float(tgt), float(cur_angle), time.monotonic(), frame, seq)
            else:
                self._moves.cancel(mid)
        else:
            self._moves.cancel(mid)   # 相对移动/停止/失能/点动/使能都撤掉旧计划
        if kind == 3:
            # 停止保持: 首帧已发, controller 自己再补 10 帧(50ms, 约0.5s); 不依赖客户端重发。
            self._begin_stop_repeat(mid)
        if kind in (1, 2, 5):
            self._last_motion[mid] = time.monotonic()
        self.get_logger().info(f"JointCmd #{m['name']} kind={kind}: {why}")
        self._cmd_result(seq, mid, kind, True, why)

    def _cmd_result(self, seq: int, motor_id: int, kind: int, ok: bool, why: str) -> None:
        """controller 级最终结果：0x08 网关 ACK 之外，真正说明是否放行/落总线。"""
        body = {"seq": int(seq), "motor_id": int(motor_id), "kind": int(kind),
                "ok": bool(ok), "reason": str(why)}
        out = String()
        out.data = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        self.pub_cmd_result.publish(out)

    def _motor(self, mid: int):
        return self._motor_cfg.get(int(mid))

    def _name(self, mid: int) -> str:
        m = self._motor(mid)
        return m["name"] if m else f"#{mid}"

    # ---- 人工复位 -------------------------------------------------------
    def _on_safety_reset(self, request, response):
        online_ids = [mid for mid, v in self.views.items()
                      if v.last_recv_ts is not None and
                      (time.time() - v.last_recv_ts) < ONLINE_WINDOW_S]
        if self._read_only:
            response.ok = False
            response.msg = "只读栈不能复位；写路径未开启"
            return response
        ok, msg = self.supervisor.reset(online_ids)
        if ok:
            self.runner.reset_safety()
            self._last_alarm = ""
        response.ok = bool(ok)
        response.msg = msg
        return response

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
