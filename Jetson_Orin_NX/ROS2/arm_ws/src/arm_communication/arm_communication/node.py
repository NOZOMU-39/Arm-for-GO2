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
from rclpy.executors import ExternalShutdownException, MultiThreadedExecutor
from rclpy.node import Node
from std_msgs.msg import Header, String

from arm_controller.calib import apply_calibration
from arm_controller.commands import plan_command, plan_hold_frame
from arm_controller.enable_guard import DisableTracker, command_allowed
from arm_controller.move_confirm import MoveConfirm
from arm_controller.registry import RegistryStore, load_list
from arm_controller.remote_gate import MOTION_KINDS, SAFETY_KINDS, RemoteMotionQueue
from arm_controller.state import SRC_92, MotorView, update_from_parse
from arm_controller.stop_guard import StopRepeater
from arm_controller.supervisor import MODE_LOCKED, MODE_MANUAL, ArmSupervisor
from arm_controller.algorithm import (
    KIND_HOLD, KIND_POSITION, KIND_SPEED, KIND_STOP, KIND_TORQUE, Command, Passthrough,
)
from arm_controller.track import V3Tracks
from arm_interfaces.msg import ArmStatus, JointCmd, MotorState, RegistryEntry
from arm_interfaces.srv import (
    GetRegistry, RecordControl, RemoveRegistryEntry, SafetyReset, Scan, SetCalib,
    SetLimits, SetRegistry, SetZero,
)
from arm_protocol import angles as arm_angles
from arm_protocol import build as arm_build
from arm_protocol.bytes_ops import pad8
from arm_protocol.capability import from_registry, load_profile
from arm_protocol.errors import err_text

from .angle_snapshot import AngleSnapshot
from .command import PRIORITY_ALGORITHM, PRIORITY_SAFETY, STOP_KIND
from .recovery import (
    HOLD_NONE, HOLD_STOPPED, HOLD_TIMEOUT, MODE_POSITION, QUERY_70, STATE_FAILED,
    STATE_OK, ModeProbe, StopHoldTracker,
)
from .runner import ReadOnlyRunner, _load_registry
from .write_stats import StatePubStats, TxStats, drive_err_block, error_flag

# 在线超时窗（秒）：与旧栈 controller_node.py:57 OFFLINE_AFTER=2.0 对齐（P3-C）。
# 0.6 s 会把一次总线重探测分片（≈60 ms）之后的迟到回包判成离线；旧栈的全局
# 全失联确认另由 supervisor.OFFLINE_CONFIRM_SEC=2.0 承担，两段相加 ≈4 s 与旧栈同口径。
# **不放松安全判据**：停止确认只认新的角度帧（StopHoldTracker），runner 安全层的
# stale/lock 阈值（safety.py）与本窗无关。
ONLINE_WINDOW_S = 2.0
LOCK_REASON_OTHER = 3          # 只读栈（写路径未开启），非故障
# 写路径下安全层闩锁：与只读栈分开，界面必须给“复位整臂锁定”且不得跳过 restGate。
# ArmStatus.lock_reason 是 uint8，沿用既有字段，不扩 .msg、不改网关帧格式。
LOCK_REASON_SAFETY = 4


class CommNode(Node):
    def __init__(self):
        super().__init__("arm_communication")
        self.declare_parameter("registry", "~/ROS2/arm_ws/config/registry.json")
        self.declare_parameter("profile", "~/ROS2/arm_ws/config/profile.json")
        self.declare_parameter("device", "auto")
        # 2026-11-19 验证用：全局降频开关（1.0=原速；0.31≈旧栈 45 Hz）。
        self.declare_parameter("rate_scale", 1.0)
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
        # 角度快照/丢圈检测（2026-11-24 #1 基座自转 60° 事故）：跨掉电记住每台电轴角，
        # 重启后若多圈角跳了整圈 → 该台绝对位置基准不可信，只放行点动/停止/失能。
        self.declare_parameter("angle_snapshot",
                               "~/ROS2/arm_ws/config/angle_snapshot.json")
        self.declare_parameter("angle_snapshot_check", True)

        self.allow_write = bool(self.get_parameter("allow_write").value)
        self._read_only = not self.allow_write
        # unit 的 -p imu:=true = 「空清单时默认把 IMU 也录上」（旧 --record 全录语义）。
        # 运行时开关 record_control 过去没沿用这个值，于是界面上不勾设备直接点开始，
        # IMU 两路就白丢（2026-11-24 实测 start 返回 imu.enabled=false）。
        self._auto_imu = bool(self.get_parameter("imu").value)
        self._reg_path = Path(_expand(self.get_parameter("registry").value))
        self.registry = _load_registry(self._reg_path)
        self.store = RegistryStore(load_list(self.registry))
        self._motor_cfg = {int(e["id"]): e for e in self.store.motors}
        self._profile = load_profile(self.get_parameter("profile").value)
        self._dynamic_hz = float(self.get_parameter("dynamic_hz").value)
        book = from_registry(self.store.motors, self._profile, dynamic_hz=self._dynamic_hz)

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
                allow_write=self.allow_write,
                rate_scale=float(self.get_parameter("rate_scale").value))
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
        # 停止重发的来源标签：用户 kind=3（source=joint）的重复帧仍算"用户停止"，
        # 才能被同一台的用户新运动排到后面；看门狗/失能/越限的重发是空串，照旧拦运动。
        self._stop_source: dict[int, str] = {}
        self._disables = DisableTracker()
        self._disable_lock = threading.Lock()
        self._moves = MoveConfirm(max_resends=4)
        self._move_wake: dict[int, tuple[float, bytes, int]] = {}
        self._armed: dict[int, bool] = {}
        self._last_motion: dict[int, float] = {}
        self._jog_until: dict[int, tuple[float, int]] = {}
        self._last_alarm = ""
        # 写路径回执（2026-11-18 复盘）：逐台逐命令 tx_ok/tx_fail + 失败原因。
        # 以前 _send 的返回值被所有调用点忽略，事故窗口无法证明帧是否上过总线。
        self.tx = TxStats()
        # 状态发布存活计数（2026-11-18 P2 复盘）：/arm/motor_states 到底发没发，
        # 由节点自己数，不靠一条 2 s 超时的 ros2 topic echo 来判（Humble 的 echo
        # 启动时看不到 publisher 会退化成 BEST_EFFORT，与 RELIABLE 发布不兼容）。
        self.state_stats = StatePubStats()
        self._fail_log_at: dict[tuple, float] = {}
        # 0x9A 的 err 位与 0x70 的运行模式：MotorState.error 与 /arm/write_stats 都要用。
        self._drive_err: dict[int, int] = {}
        self._drive_mode: dict[int, int] = {}
        # 0x70/0x9A **只做诊断**（2026-11-18 P0，日志/2026-11-18_新栈转产方案.md §1）：
        # 不再用 runmode=3 阻断 preArm/位置帧。诊断结论只写日志与 /arm/write_stats，
        # 不改变 armed、不延迟 cmd_result、不拦运动帧。
        self._probe = ModeProbe()
        # 停止保持确认（0x81 / V3 的 0xA4 到底停没停住）+ 失能顺序门槛：
        # 无抱闸的臂上 0x80 = 自由落体，必须先确认停住再失能。
        self._hold = StopHoldTracker()
        self._disable_wait: dict[int, tuple[int, float, str]] = {}  # mid -> (seq, 起始, 描述)
        self._hold_escalated: dict[int, float] = {}   # mid -> 已升级整臂停止的时刻
        # 角度帧到达时刻（0x9C/0x92）：停止确认只认新的角度帧，0x9A/0x70 心跳不算证据
        self._angle_recv: dict[int, float] = {}
        # 跨掉电角度快照 + 丢圈判决：命中的台拒绝绝对位置帧（点动/停止/失能不受影响），
        # 由设零/标定人工确认后解除。判据见 angle_snapshot.py。
        self._warp: dict[int, dict] = {}
        self._snap = None
        if bool(self.get_parameter("angle_snapshot_check").value):
            self._snap = AngleSnapshot(
                _expand(self.get_parameter("angle_snapshot").value),
                logger=self.get_logger())
        # 第 3 段「算」：默认 Passthrough（无输入就返回空，不猜不补）；接口契约见 arm_controller/algorithm.py
        self.algorithm = Passthrough()
        self._algorithm_hz = max(1.0, min(50.0, float(self.get_parameter("algorithm_hz").value)))
        self._last_algo_t = time.monotonic()
        self._remote_queue = RemoteMotionQueue(max_age_s=self._remote_max_age)
        self._remote_lock = threading.Lock()

        self.pub_state = self.create_publisher(MotorState, "/arm/motor_states", 20)
        self.pub_status = self.create_publisher(ArmStatus, "/arm/status", 10)
        self.pub_cmd_result = self.create_publisher(String, "/arm/cmd_result", 10)
        # 写路径可观测性：ArmStatus 是 arm_interfaces 的固定契约（本包不改它），
        # 队列/回执/暂停/驱动错误位单独走一条 JSON 话题，不破坏界面兼容。
        self.pub_write_stats = self.create_publisher(String, "/arm/write_stats", 10)
        self._cmd_group = MutuallyExclusiveCallbackGroup()
        self.create_subscription(JointCmd, "/arm/joint_cmd", self._on_joint_cmd, 20,
                                 callback_group=self._cmd_group)
        self.create_subscription(JointCmd, self._remote_topic, self._on_remote_cmd, 20,
                                 callback_group=self._cmd_group)
        self.create_service(SafetyReset, "safety_reset", self._on_safety_reset)
        # 录制开关（2026-11-24 录制框架）：界面经网关调这里，node 再统一管电机+IMU 录制。
        self.create_service(RecordControl, "record_control", self._on_record_control)
        for name, cb in (("get_registry", self._on_get_registry),
                         ("set_registry", self._on_set_registry),
                         ("remove_registry_entry", self._on_remove_entry),
                         ("set_limits", self._on_set_limits),
                         ("scan", self._on_scan),
                         ("set_calib", self._on_set_calib),
                         ("set_zero", self._on_set_zero)):
            self.create_service(
                {"get_registry": GetRegistry, "set_registry": SetRegistry,
                 "remove_registry_entry": RemoveRegistryEntry,
                 "set_limits": SetLimits, "scan": Scan,
                 "set_calib": SetCalib, "set_zero": SetZero}[name], name, cb)
        self.create_timer(0.05, self._jog_watchdog, callback_group=self._cmd_group)
        self.create_timer(0.02, self._tick_disables, callback_group=self._cmd_group)
        self.create_timer(0.02, self._tick_stops, callback_group=self._cmd_group)
        # 停止保持验收 + 失能顺序（50 Hz，纯内存比较，不占总线）
        self.create_timer(0.02, self._tick_hold, callback_group=self._cmd_group)
        self.create_timer(0.1, self._tick_moves, callback_group=self._cmd_group)
        self.create_timer(1.0 / self._remote_hz, self._tick_remote, callback_group=self._cmd_group)
        self.create_timer(1.0 / self._algorithm_hz, self._tick_algorithm, callback_group=self._cmd_group)
        # 诊断探针 10 Hz：发 0x70 只读查询并记录驱动的运行模式（不阻塞、不 gate）
        self.probe_timer = self.create_timer(0.1, self._tick_probe,
                                             callback_group=self._cmd_group)

        self.state_timer = self.create_timer(
            1.0 / float(self.get_parameter("state_hz").value), self._publish_states)
        self.status_timer = self.create_timer(
            1.0 / float(self.get_parameter("status_hz").value), self._publish_status)
        self.write_stats_timer = self.create_timer(1.0, self._publish_write_stats)
        if self._snap is not None:
            self.create_timer(2.0, self._tick_snapshot)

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
        # 0x9A 带驱动错误位、0x70 带运行模式：MotorState.error 与 /arm/write_stats
        # 要用它们（原来 error 恒 0，界面上永远看不到驱动报错）。
        _cmd = parsed.get("cmd")
        _vals = parsed.get("values") or {}
        if _cmd == 0x9A:
            _err = int(_vals.get("err") or 0)
            _prev = self._drive_err.get(mid)
            self._drive_err[mid] = _err
            # 喂给 0x70 诊断探针（只记录；不改变 armed/不拦运动帧）
            self._probe.observe_err(mid, _err, time.monotonic())
            if _err and _err != _prev:
                self._last_alarm = (f"#{m['name']} 驱动报错: "
                                    + err_text(_err, m.get("proto", "V44")))
                self.get_logger().warn(self._last_alarm)
        elif _cmd == 0x70:
            _mode = _vals.get("mode")
            if _mode is not None:
                self._drive_mode[mid] = int(_mode)
                # 诊断探针只记"驱动自己报的运行模式"，不作为放行条件
                self._probe.observe_mode(mid, int(_mode), time.monotonic())
        if _cmd == 0x80:
            # 失能回显: 与发出去的 0x80 对应(全零回显帧), 用于确认失能真的落地。
            with self._disable_lock:
                ack_seq = self._disables.on_echo(mid)
            if ack_seq is not None:
                self.get_logger().info(f"DISABLE #{m['name']} 回显确认")
                self._cmd_result(ack_seq, mid, 4, True, "失能回显确认")
        if _cmd in (0x9C, 0x92):
            # 停止保持验收只认"新的角度帧"：0x9A/0x70 只刷新心跳，不能证明角度新鲜
            self._angle_recv[mid] = time.monotonic()
        first = update_from_parse(m, view, parsed, self.tracks, time.time())
        if _cmd in (0x9C, 0x92):
            self._observe_angle_snapshot(mid, m, view)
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
        # 0x9A 驱动保护位接入运动联锁（2026-11-18 转产方案 §1）：过流/过压/堵转等
        # 关键位没清之前，算法位置/速度帧一律不发（停止保持不受影响，必须还能停）。
        _blocked, _err_why = drive_err_block(int(self._drive_err.get(mid, 0)),
                                             m.get("proto", "V44"))
        if _blocked:
            self._last_alarm = (f"算法 {_err_why} #{m['name']}："
                                + err_text(int(self._drive_err.get(mid, 0)),
                                           m.get("proto", "V44")))
            self.get_logger().warn(self._last_alarm)
            return
        if kind == KIND_POSITION:
            v = self.views.get(mid)
            cur_angle = float(v.last_angle) if (v is not None and v.last_angle is not None) else None
            cur_spd = float(v.last_spd) if (v is not None and v.last_spd is not None) else None
            v3_ready = self.tracks.of(mid).lastEnc is not None if m["proto"] == "V3" else True
            ok, why, frame = plan_command(
                m, v.alarm if v else None, 1, float(cmd.value), 0.0,
                cur_angle, cur_spd, v3_ready,
                abs_gate=((v.angle_src, self._angle_age(mid)) if v is not None else None))
            if not ok:
                self._last_alarm = f"算法拦截 #{m['name']}: {why}"
                self.get_logger().warn(self._last_alarm)
                return
            if not self._send(mid, frame, priority=PRIORITY_ALGORITHM,
                              source="algorithm", kind="position"):
                return      # 没进队列就别登记运动确认（否则会重发一条从未发出的帧）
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
            # 算法侧点动（不是界面 kind=6）：不吃限位余量，必须严格在限位内。
            # 界面 kind=6 为与旧栈对齐保留 1.0° 提前拦截（见 _handle_joint_cmd 的 margin）。
            if spd > 0 and isinstance(hi, (int, float)) and math.isfinite(float(hi)) and cur_angle >= float(hi):
                return
            if spd < 0 and isinstance(lo, (int, float)) and math.isfinite(float(lo)) and cur_angle <= float(lo):
                return
            rot = arm_angles.out2rot(spd, m)
            frame = (arm_build.BUILD_V3["SPEED"](rot) if m["proto"] == "V3"
                     else arm_build.BUILD_V44["SPEED"](50, rot))
            self._cancel_stop_repeat(mid)
            if not self._send(mid, frame, priority=PRIORITY_ALGORITHM,
                              source="algorithm", kind="jog"):
                return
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
        published = 0
        placeholders = 0
        for mid, view in self.views.items():
            st = MotorState()
            st.header = Header(stamp=stamp, frame_id="")
            st.motor_id = mid
            st.online = view.last_recv_ts is not None and (now - view.last_recv_ts) < ONLINE_WINDOW_S
            # 从未收到过角度帧（0x9C/0x92）的台也要每拍发一条 **NaN 占位**：
            # 旧栈 controller_node.py:670-694 对注册表里每台都发，deg/vel/current 用 NaN
            # 表示"未知"。新栈原来直接 continue，界面按 motor_id 渲染整臂时这台会凭空
            # 消失，分不清"从未有反馈"与"状态发布停了"。NaN 是契约里的"未知"，
            # 不是 0（0 会被当成真实角度画曲线/判限位）。
            if view.last_angle is None:
                unknown = float("nan")
                st.deg = unknown
                st.vel_dps = unknown
                st.current_a = unknown
                placeholders += 1
            else:
                st.deg = float(view.last_angle)
                st.vel_dps = float(view.last_spd) if view.last_spd is not None else 0.0
                st.current_a = float(view.last_iq) if view.last_iq is not None else 0.0
            st.angle_src = view.angle_src
            # 真 error（0 正常 / 1 通信超时 / 2 越限或驱动错误位），不再硬编码 0。
            # 驱动错误位来自 0x9A 的 err 字段（online 由 0x9A/0x9C/0x92 心跳决定）：
            # 从没回过的台 → online=False → error=1；只回 0x9A 心跳的台 → error=0 但 deg=NaN。
            st.error = error_flag(st.online, view.alarm, self._drive_err.get(mid, 0))
            self.pub_state.publish(st)
            published += 1
        if placeholders:
            # 键名仍是 write_stats 的 skipped_no_angle（那一层不在本次改动范围），
            # 语义已变为"这一拍有几条 NaN 占位 = 该台从未有过角度帧"，不再是"跳过没发"。
            self.state_stats.skipped(placeholders)
        if published:
            self.state_stats.published(published)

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
        # 写路径下的安全层闩锁用 4 报出去；只读栈（3）是配置，不是故障。
        # 若 supervisor 已给出更具体的锁定原因（如 1=总线全失联），保留它。
        if safety is not None and safety.latched and mode != MODE_LOCKED:
            mode = MODE_LOCKED
            lock_reason = LOCK_REASON_SAFETY
        # 只读优先于闩锁：read_only 恒报 3，界面据此隐藏复位按钮、跳过 restGate。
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

    def _publish_write_stats(self) -> None:
        """写路径可观测性快照（JSON；不改 arm_interfaces 的 ArmStatus 契约）。

        含：逐台逐命令 tx_ok/tx_fail 与失败原因、指令队列的替换/过期/推迟明细、
        安全层闩锁、暂停剩余时间、总线 None/异常计数，以及每台驱动错误位与模式。
        事故窗口里最缺的就是这层事实——"这帧到底发没发"必须能当场回答。
        """
        if self.stop_event.is_set() or not rclpy.ok():
            return
        now = time.time()
        runner_stats = getattr(self.runner, "write_stats", None)
        # 真正在线的电机（"按真正上线电机计数"：离线台的停止等待不算没停住）
        online_ids = [mid for mid, v in self.views.items()
                      if v.last_recv_ts is not None and (now - v.last_recv_ts) < ONLINE_WINDOW_S]
        body = {
            "allow_write": bool(self.allow_write),
            "read_only": bool(self._read_only),
            "arm": self.tx.snapshot(),
            "runner": runner_stats() if callable(runner_stats) else None,
            # 0x70/0x9A 只做诊断，不参与放行（2026-11-18 P0）
            "probe": self._probe.snapshot(time.monotonic()),
            # 停止保持验收（停止帧发了几次、角度/速度是否已停住、超时升级）
            "stop_hold": self._hold.snapshot(time.monotonic(), online=online_ids),
            # 状态发布存活（2026-11-18 P2 复盘）：published 只增不减、last_age_ms 是
            # 距上一次成功发布的毫秒数——"这条话题还活着吗"不再靠 CLI 猜。
            "states": self.state_stats.snapshot(time.monotonic()),
            "motors": {},
        }
        for mid, view in self.views.items():
            m = self._motor(mid)
            if m is None:
                continue
            online = (view.last_recv_ts is not None
                      and (now - view.last_recv_ts) < ONLINE_WINDOW_S)
            drive_err = int(self._drive_err.get(mid, 0))
            body["motors"][str(mid)] = {
                "online": bool(online),
                "error": error_flag(online, view.alarm, drive_err),
                "drive_err": drive_err,
                "drive_err_text": err_text(drive_err, m.get("proto", "V44")),
                "mode": self._drive_mode.get(mid),
                "angle_src": int(view.angle_src),
            }
        out = String()
        out.data = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        self.pub_write_stats.publish(out)

    # ---- 写路径：只有 allow_write 才可能真的发帧 -------------------------
    #: 入队被拒的原因 → 人话（cmd_result/日志给界面看，不能只说 False）
    _SEND_REASON_TEXT = {
        "allow_write_off": "只读栈(allow_write=false)不接受写帧",
        "read_only": "只读栈：写路径未开启，指令未下发",
        "motor_disabled": "该台已失能，0x81 会重新上力，已被闸门拦下",
        "blind_discovered": "盲发现的电机不进写白名单",
        "latched": "安全层已闩锁，需 SafetyReset 复位",
        "unknown_motor": "该台不在指令口档案里",
        "empty_frame": "空帧",
        "replaced": "同台旧指令被新指令替换",
        "paused": "总线暂停中(设零/复位)，普通写帧暂不发",
        "arm_disabled_0x81": "已失能：0x81 会重新上力，已拦下",
        "unmapped_bus": "该台没有落位总线(离线/未发现)",
    }

    @classmethod
    def _reason_text(cls, reason: str) -> str:
        if reason in cls._SEND_REASON_TEXT:
            return cls._SEND_REASON_TEXT[reason]
        if reason.startswith("outranked_by_priority_"):
            return ("队列里有一条更急的指令(优先级 "
                    + reason[len("outranked_by_priority_"):] + ")，本帧被丢弃")
        if reason.startswith("submit:"):
            return cls._reason_text(reason.split(":", 1)[1])
        if reason.startswith("bus_error"):
            return "总线发送异常(" + reason.split(":", 1)[-1] + ")"
        return reason or "未知原因"

    def _send(self, mid: int, data: bytes, *, priority: int = PRIORITY_ALGORITHM,
              source: str = "", kind: str = "", seq: int = -1,
              kind_num: int = -1, allow_stop_when_disabled: bool = False,
              reading: bool = False) -> bool:
        """发一条写帧，返回**明确结果**；失败一律记账并（用户命令）回 cmd_result。

        2026-11-18 复盘：原来只 return bool(submit_command)，而所有调用点都忽略
        返回值——0x88 顶掉位置帧、只读栈拒发、安全层闩锁、bus 为空全都没有痕迹，
        事后无法回答"这帧到底发没发"。现在逐台逐命令记 tx_ok/tx_fail。
        """
        cmd = int(data[0]) if data else 0
        # 失能后 0x81 停止保持会重新上力；除显式失能/使能外一律不发。
        # allow_stop_when_disabled：kind=3 的停止保持本身就是"用 0x81 重新上力"，
        # 属于操作者显式动作，放行这一帧（但不等于"已使能"）。
        if data and cmd == 0x81 and self._armed.get(mid) is False \
                and not allow_stop_when_disabled:
            self.tx.fail(mid, cmd, "arm_disabled_0x81", kind)
            self._report_send_fail(seq, mid, kind_num, cmd, kind, "arm_disabled_0x81")
            return False
        if not self.allow_write or self._read_only:
            self.tx.fail(mid, cmd, "read_only", kind)
            self._report_send_fail(seq, mid, kind_num, cmd, kind, "read_only")
            return False
        res = self.runner.submit_command(
            int(mid), bytes(data), priority=priority, source=source, kind=kind,
            reading=reading, allow_stop_when_disabled=allow_stop_when_disabled)
        if not bool(res):
            reason = getattr(res, "reason", "") or "submit_rejected"
            self.tx.fail(mid, cmd, reason, kind)
            self._report_send_fail(seq, mid, kind_num, cmd, kind, reason)
            return False
        self.tx.ok(mid, cmd)
        return True

    def _report_send_fail(self, seq: int, mid: int, kind_num: int, cmd: int,
                          kind: str, reason: str) -> None:
        """写帧没进队列：用户命令必须回 ok=false；内部帧按 2 s 节流落日志。"""
        text = self._reason_text(reason)
        if seq >= 0:
            self._cmd_result(seq, mid, int(kind_num if kind_num >= 0 else 0), False,
                             f"未发出：{text}")
        key = (int(mid), int(cmd), reason)
        now = time.monotonic()
        last = self._fail_log_at.get(key)
        if last is not None and now - last < 2.0:
            return
        if len(self._fail_log_at) > 256:
            self._fail_log_at.clear()
        self._fail_log_at[key] = now
        self.get_logger().warn(
            f"SEND-FAIL #{self._name(mid)} kind={kind or '-'} 0x{cmd:02X}: {text}")

    def _angle_age(self, mid: int) -> float | None:
        """最近一条角度帧(0x9C/0x92)的年龄, 秒；从未收到 → None（=不可信）。

        `views.last_angle` 只有新角度帧才会刷新，机器人的 0x9A/0x70 心跳**不算**：
        绝对位置帧不许拿"几分钟前的角度"当目标（2026-11-24 事故链之一）。
        """
        t = self._angle_recv.get(int(mid))
        return None if t is None else time.monotonic() - float(t)

    # ---- 角度快照 / 丢圈（多圈跳变）------------------------------------
    def _tick_snapshot(self) -> None:
        """快照定期落盘：掉电时最多丢一个周期的角度变化。"""
        if self._snap is not None and not self.stop_event.is_set():
            self._snap.save()

    def _observe_angle_snapshot(self, mid: int, m: dict, view) -> None:
        """把新角度喂给跨掉电快照；判定丢圈时锁死该台的绝对位置帧。

        电轴角口径：V3 用 0x92 校准出的固件多圈角（与 E0/标定无关）；
        其他协议用显示角换算的 out2rot。同一台始终同一口径，才可比。
        """
        if self._snap is None or view is None:
            return
        if not isinstance(view.last_angle, (int, float)):
            return
        if m.get("proto") == "V3" and not self.tracks.of(mid).has92:
            # 0x92 还没校准就别污染快照：此时显示角来自单圈相位，不是同一个量
            return
        # 「一圈」= 注册表 turnDeg（V4 系多圈计数掉一档的输出角，如 10°/12.78°）；
        # 没有 turnDeg 的协议（V3 单圈编码器）用 360/gear = 电轴整圈折到输出轴。
        step = m.get("turnDeg")
        if not isinstance(step, (int, float)) or not math.isfinite(float(step)) \
                or float(step) <= 0:
            gear = m.get("gear")
            gear = float(gear) if isinstance(gear, (int, float)) and float(gear) > 0 else 1.0
            step = 360.0 / gear
        bad = self._snap.observe(mid, view.last_angle, step,
                                 proto=m.get("proto", ""))
        if bad is not None and int(mid) not in self._warp:
            self._warp[int(mid)] = bad
            self._last_alarm = (f"#{m['name']} {bad['reason']}；"
                                "绝对定位与保持帧已锁定，核对后设零或标定可解除")
            self.get_logger().error(self._last_alarm)
        self._snap.save()

    def _warp_block(self, mid: int, what: str, seq: int = -1,
                    kind_num: int = -1) -> bool:
        """丢圈判决未解除时拦绝对位置帧；返回 True 表示已拦并回报。"""
        bad = self._warp.get(int(mid))
        if bad is None:
            return False
        # 只有单圈编码器族（V3）丢圈会整差一整圈（6:1 下 60° 输出），必须锁绝对运动；
        # V4 族多圈在固件里、掉一档是 10° 量级且显示与判断同源，锁了反而让用户无法
        # 用运动把臂摆回参考位（2026-11-24 死锁教训），只记日志。
        if str((self._motor(mid) or {}).get("proto", "")).upper() != "V3":
            return False
        why = (f"{bad['reason']}；{what}被拒（点动/停止/失能仍可用）。"
               "请核对臂的实际位置后设零或标定该台以解除")
        self._last_alarm = f"#{self._name(mid)} {why}"
        self.get_logger().error(self._last_alarm)
        if seq >= 0:
            self._cmd_result(seq, int(mid), int(kind_num), False, why)
        return True

    def _clear_warp(self, mid: int, why: str) -> None:
        """人工确认（设零/标定）后解除该台丢圈判决并重写快照。"""
        if self._snap is None:
            return
        had = self._warp.pop(int(mid), None)
        self._snap.clear(int(mid))
        self._snap.save(force=True)
        if had is not None:
            self.get_logger().info(
                f"#{self._name(mid)} 丢圈判决已由{why}解除（绝对位置帧恢复）")

    def _hold_frame_for(self, mid: int) -> bytes | None:
        """V3 停止保持要补的 0xA4 保持帧；非 V3/角度未知/相位未开张 → None（只发 0x81）。

        2026-11-18 真机 #1：0x81 只"停"不保持，手能推得动；补一帧 0xA4 到当前显示角
        才顶得住。判据按**协议能力**（V3 的位置环拿不到保持，必须显式给目标），
        不按 motor_id —— 换台、换型号只改注册表，不改这里。
        """
        m = self._motor(mid)
        if m is None:
            return None
        if self._warp.get(int(mid)) is not None:
            # 丢圈未确认：只发 0x81（停但无位置环），绝不发绝对保持帧
            return None
        v = self.views.get(mid)
        cur = v.last_angle if v is not None else None
        st = self.tracks.of(mid)
        hold, why = plan_hold_frame(
            m, cur, st.lastEnc is not None,
            rot_deg=st.rotDeg,
            angle_src=(v.angle_src if v is not None else None),
            age_s=self._angle_age(mid),
        )
        if m.get("proto") != "V3":
            return hold
        # 生成与不生成都要留痕：这是"停止后还会不会动"的唯一判据（2026-11-24 事故）。
        if hold is None:
            self.get_logger().warn(f"V3 保持帧未生成 #{self._name(mid)}: {why}（只发 0x81）")
        else:
            self.get_logger().info(f"V3 保持帧 #{self._name(mid)}: {why}")
        return hold

    def _send_stop_and_repeat(self, mid: int) -> bool:
        """立即发一帧 0x81（V3 另带 0xA4 保持帧），登记重发，并开始"停住没有"的确认。

        返回首帧是否进了停止通道。首帧没进也照样开始确认：否则失能顺序会永远等不到
        结论，问题只会更晚暴露；确认超时由 _tick_hold 升级报警。
        """
        hold = self._hold_frame_for(mid)
        v = self.views.get(mid)
        now = time.monotonic()
        self._hold_escalated.pop(mid, None)
        self._hold.begin(mid, now, v.last_angle if v is not None else None)
        sent = self._send(mid, pad8(bytes([0x81])), priority=PRIORITY_SAFETY,
                          kind=STOP_KIND, allow_stop_when_disabled=True)
        self._hold.note_frame(mid, sent)
        with self._stop_lock:
            self._stops.start(mid, now, hold_frame=hold)
            self._stop_source[mid] = ""      # 内部停止（看门狗/失能/越限/算法）
        if not sent:
            self.get_logger().error(
                f"STOP 首帧 #{self._name(mid)} 未发出（见 tx_fail/入队原因）")
        return sent

    def _begin_stop_repeat(self, mid: int, hold_frame: bytes | None = None,
                           source: str = "") -> None:
        """首帧 0x81 已由调用方发出，只登记重发（V3 传保持帧 → 重发改发 0xA4）。

        source 跟着重发走：用户 kind=3（"joint"）的重发仍是用户停止，可被同一台的
        用户新运动让路；内部停止传空串，重发照旧拦一切插队。
        """
        with self._stop_lock:
            self._stops.start(mid, time.monotonic(), hold_frame=hold_frame)
            self._stop_source[mid] = str(source or "")

    def _cancel_stop_repeat(self, mid: int) -> None:
        with self._stop_lock:
            self._stops.cancel(mid)
            self._stop_source.pop(int(mid), None)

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
        """补发停止帧: 单帧可能被电机忽略，客户端重发不可依赖。

        V3 登记了保持帧时重发的是同一条 0xA4 保持帧而不是 0x81——再发 0x81 会把
        位置环打掉，锁住后又变成"停在哪算哪"。**每次重发的回执都要检查**：没进停止
        通道的次数记进 StopHoldTracker，超时由 _tick_hold 升级报警。
        """
        if self.stop_event.is_set() or not rclpy.ok():
            return
        # 2026-11-20：整臂已闩锁时队列发送路径整条被 port.latched 拒掉，这里再重发
        # 只会刷出一串"STOP 重发未发出"的假 SEND-FAIL（#1 点动自锁现场 11 条全是它）。
        # 真正的停止帧由安全层（multi._service_write_path 的 stop_frames）负责，
        # 它不受 port.latched 限制；解锁后重发记录仍在，会继续补。
        _port = getattr(self.runner, "port", None)
        if _port is not None and getattr(_port, "latched", False):
            return
        now = time.monotonic()
        with self._stop_lock:
            due = self._stops.tick(now)
            plans = [(mid, self._stops.hold_of(mid), self._stop_source.get(mid, ""))
                     for mid in due]
        for mid, hold, source in plans:
            frame = hold if hold is not None else pad8(bytes([0x81]))
            sent = self._send(mid, frame, priority=PRIORITY_SAFETY, kind=STOP_KIND,
                              source=source, allow_stop_when_disabled=True)
            self._hold.note_frame(mid, sent)
            if not sent:
                self.get_logger().error(
                    f"STOP 重发 #{self._name(mid)} 未发出（见 tx_fail/入队原因）")
            else:
                self.get_logger().warn(
                    f"STOP 重发 #{self._name(mid)}: "
                    + ("0xA4 位置保持帧" if hold is not None else "0x81"))

    def _tick_hold(self) -> None:
        """停止保持验收 + 失能顺序推进 + 超时升级（50 Hz，纯内存）。

        1) 把最新反馈（角度/速度）喂给 StopHoldTracker，按真正在线电机结算；
        2) 等确认的失能：确认停住 → 才发 0x80；超时 → 报警并**拒绝失能**
           （无抱闸的臂上 0x80 = 自由落体，宁可不失能）；
        3) 停止超时且该台在线 → 报警 + 升级整臂停止（SafetySupervisor.request_stop，
           闩锁后由安全层持续补发 0x81），并提示物理断电/急停。
        """
        if self.stop_event.is_set() or not rclpy.ok():
            return
        now = time.monotonic()
        # 2026-11-20：入队成功 ≠ 已上总线。安全层/停止帧真被拦或总线异常时，
        # multi._service_write_path 会把次数记进 runner.stop_tx_fail；这里必须
        # 回喂给 StopHoldTracker，否则它拿"已入队"当"已发"，1 s 后把一台根本没
        # 收到停止帧的电机判成"停不住"，升级成整臂闩锁（#1 点动自锁）。
        _stf = getattr(self.runner, "stop_tx_fail", None)
        if _stf:
            for _mid in list(_stf.keys()):
                if _stf.pop(_mid, 0):
                    self._hold.note_frame(int(_mid), False)
        for mid in self._hold.pending_ids():
            v = self.views.get(mid)
            if v is not None:
                self._hold.observe(mid, now, v.last_angle, v.last_spd,
                                   recv_ts=self._angle_recv.get(mid))
        for mid, (seq, _t0, _desc) in list(self._disable_wait.items()):
            st = self._hold.poll(mid, now)
            if st == HOLD_STOPPED:
                self._disable_wait.pop(mid, None)
                self._finish_disable(mid, seq)
            elif st == HOLD_TIMEOUT:
                self._disable_wait.pop(mid, None)
                why = (f"停止未确认（{self._hold.reason(mid)}），拒绝失能："
                       "无抱闸的臂失能会自由下落")
                self._last_alarm = f"#{self._name(mid)} {why}"
                self.get_logger().error(self._last_alarm)
                self._cmd_result(seq, mid, 4, False, why)
            elif st == HOLD_NONE:
                # 跟踪记录被别的路径撤掉（新的 kind=3/使能抢先）：按未确认处理。
                self._disable_wait.pop(mid, None)
                self._cmd_result(seq, mid, 4, False, "停止确认被撤，未失能（请重试）")
        for mid in list(self._hold.pending_ids()):
            if self._hold.poll(mid, now) != HOLD_TIMEOUT:
                continue
            if mid in self._hold_escalated:
                continue
            v = self.views.get(mid)
            online = bool(v is not None and v.last_recv_ts is not None
                          and (time.time() - v.last_recv_ts) < ONLINE_WINDOW_S)
            if not online:
                # 离线台的等待不算"还没停住"：没有反馈就没有证据，取消等待、不升级。
                self._hold.cancel(mid)
                continue
            self._hold_escalated[mid] = now
            why = f"#{self._name(mid)} 停止保持未确认: {self._hold.reason(mid)}"
            self._last_alarm = why + "；已升级整臂停止（请物理断电/急停）"
            self.get_logger().error(self._last_alarm)
            safety = getattr(self.runner, "safety", None)
            if safety is not None and hasattr(safety, "request_stop"):
                safety.request_stop(time.perf_counter_ns(), why)
            self._hold.cancel(mid)

    def _finish_disable(self, mid: int, seq: int) -> None:
        """停止已确认 → 发 0x80 并等回显（失败不许静默，由 DisableTracker 重发/报错）。"""
        self._cancel_stop_repeat(mid)   # 0x80 之后不能再补 0x81（会把电机重新上力）
        # 2026-11-19 修：失能后电机自由落体是无抱闸臂的预期行为，
        # 不能再拿"停住没有"去判超时升级（否则失能必然升成整臂闩锁）。
        self._hold.cancel(mid)
        self._jog_until.pop(mid, None)
        self._last_motion.pop(mid, None)
        self._move_wake.pop(mid, None)
        self._moves.cancel(mid)
        self._probe.cancel(mid)
        self._armed[mid] = False
        if hasattr(self.runner, "set_disabled"):
            self.runner.set_disabled(mid, True)
        with self._disable_lock:
            old = self._disables.start(mid, seq, time.monotonic())
        if old is not None and old != seq:
            self._cmd_result(old, mid, 4, False, "被新的失能命令取代")
        sent = self._send(mid, bytes([0x80, 0, 0, 0, 0, 0, 0, 0]),
                          priority=PRIORITY_SAFETY, kind="disable",
                          seq=seq, kind_num=4)
        if sent:
            self.get_logger().info(
                f"DISABLE #{self._name(mid)} 停止已确认，0x80 已发，等待回显")
        else:
            self.get_logger().error(
                f"DISABLE #{self._name(mid)} 0x80 未发出，等重发窗口")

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
                # 唤醒帧也是 0x81：走停止帧独立通道（不受 TTL、不被顶掉），并且
                # **检查回执**——没进队列就不要再补发位置帧，否则等于盲发。
                try:
                    woke = self._send(mid, pad8(bytes([0x81])), priority=PRIORITY_SAFETY,
                                      kind=STOP_KIND)
                except Exception as exc:  # noqa: BLE001
                    self.get_logger().error(f"MOVE 唤醒 #{name} 失败: {exc}")
                    continue
                if not woke:
                    self._moves.cancel(mid)
                    self.get_logger().error(
                        f"MOVE 唤醒 #{name} 0x81 未发出，取消本轮位置帧补发")
                    continue
                self._move_wake[mid] = (now + 0.08, frame, tries)
            else:
                # 不写 _last_alarm：它会被状态发布带到界面并一直挂着，而这一台
                # 往往在下一条命令就恢复（实测 2 s 后又听使唤），挂着只会制造误报。
                self.get_logger().error(f"#{name} 位置帧唤醒 {tries} 轮仍无动作（等下一条命令重试）")

    def _tick_probe(self) -> None:
        """0x70/0x9A 诊断探针：只记录驱动自报的运行模式，**不作为放行条件**。

        2026-11-18 P0：此前这里读到 runmode=3 才 armed=True、读不到就置失能并回
        ok=false，等于让 0x70 判决把整台电机锁死（kind=3 的结果还延迟 2 s）。
        现在只发只读查询（reading=True）、只写日志与 /arm/write_stats；armed、
        cmd_result、运动放行都不由它决定。
        """
        if self.stop_event.is_set() or not rclpy.ok():
            return
        now = time.monotonic()
        for mid in self._probe.pending_ids():
            if self._probe.due(mid, now):
                self._probe.note_query(mid, now)
                # 查询帧进不了队列也不静默：_send 会记账（失败会出现在 tx_fail 里）。
                self._send(mid, QUERY_70, kind="probe_query", reading=True)
            st = self._probe.poll(mid, now)
            if st == STATE_OK:
                self.get_logger().info(
                    f"PROBE #{self._name(mid)} 驱动自报位置环"
                    f"(runmode={MODE_POSITION}, err=0)（仅诊断，不参与放行）")
                self._probe.cancel(mid)
            elif st == STATE_FAILED:
                self.get_logger().warn(
                    f"PROBE #{self._name(mid)} 未读到位置环: {self._probe.reason(mid)}"
                    "（仅诊断；正常 preArm/位置帧不受影响）")
                self._probe.cancel(mid)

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
            # 界面/日志只给人话，不出现 read_only=true 这类字段名（P3-E M4）。
            self._cmd_result(seq, mid, kind, False, self._reason_text("read_only"))
            return
        m = self._motor(mid)
        if m is None:
            self._cmd_result(seq, mid, kind, False, "不在注册表")
            return
        v = self.views.get(mid)
        cur_angle = v.last_angle if v and isinstance(v.last_angle, (int, float)) else None
        cur_spd = v.last_spd if v and isinstance(v.last_spd, (int, float)) else None
        # 绝对位置类指令(kind=1/2/5)的当前角可信闸：来源必须是多圈绝对值、必须新鲜。
        # 2026-11-24 #1 自转事故：丢圈后的单圈相位 / 过期角度都能让目标整差一圈。
        abs_gate = ((v.angle_src, self._angle_age(mid)) if v is not None else None)
        safety = getattr(self.runner, "safety", None)
        latched = bool(safety is not None and safety.latched)
        if kind in (1, 2, 5) and self._warp_block(mid, "绝对位置指令", seq, kind):
            return
        if kind in (1, 2, 5, 6) and (self.supervisor.mode == MODE_LOCKED or latched):
            why = "整臂 LOCKED，运动指令不放行" if self.supervisor.mode == MODE_LOCKED \
                else "安全层已闩锁，需 SafetyReset 复位"
            self.get_logger().error(f"JointCmd 拒绝: {why}, #{m['name']}")
            self._cmd_result(seq, mid, kind, False, why)
            return
        # 0x70 恢复门已删（2026-11-18 P0）：0x81/0x70 的 runmode 不再阻断 preArm/
        # 位置帧。0x70/0x9A 只做诊断（_tick_probe 写日志与 /arm/write_stats）。
        # 真正会拦运动的是驱动保护位联锁（下面这段）与失能/限位/闩锁。
        if kind in (1, 2, 5, 6):
            _err = int(self._drive_err.get(mid, 0))
            _blocked, _why = drive_err_block(_err, m.get("proto", "V44"))
            if _blocked:
                why = (f"{_why}：{err_text(_err, m.get('proto', 'V44'))}，"
                       "拒绝运动（先排除驱动故障）")
                self._last_alarm = f"#{m['name']} {why}"
                self.get_logger().error(self._last_alarm)
                self._cmd_result(seq, mid, kind, False, why)
                return
        if kind in (1, 2, 5, 6) and mid in self._disable_wait:
            # 失能流程还没走完（正在先停止并确认）：这时放行位置帧会抢在 0x80 前面
            # 执行一次运动，然后马上又被失能，等于把臂甩一下再放开。
            why = "失能流程进行中（先停止并确认），运动指令暂不放行"
            self.get_logger().warn(f"JointCmd 拒绝 #{m['name']}: {why}")
            self._cmd_result(seq, mid, kind, False, why)
            return
        # 2026-11-18 复盘：这里曾在运动命令前"自动补一帧 0x88 使能"。已删除。
        # 理由（三条都成立才删）：
        #   1) 0x88 只在 MC 系列 V2.4 手册有定义，X 系列 V3.9/V4.3/V4.4 全文 0 命中，
        #      2026-11-18 01:16:33 实测发 0x88 无任何回显——对端是否理解无从证实；
        #   2) 0x88 以 PRIORITY_SAFETY 先入队，紧随的位置帧(算法级)会被"一台一条/
        #      更急者留"直接顶掉，submit 返回 False，结果既没使能也没运动；
        #   3) 真正的失能态恢复路径是 kind=3 停止保持（0x81 恢复上力），旧客户端
        #      本来就先发 kind=3 再运动，不需要偷偷加帧。
        # 需要某设备族使能时，由该台注册表档案声明 enable0x88=true（见 kind==7），绝不自动发。
        if not command_allowed(kind, self._armed.get(mid)):
            # 失能后只放行 kind=3(停止保持, 会恢复上力)/4(幂等失能)/7(显式使能)。
            why = "已失能，需先停止保持或使能"
            self.get_logger().warn(f"JointCmd 拒绝 #{m['name']}: {why}")
            self._cmd_result(seq, mid, kind, False, why)
            return
        if kind == 4:
            # 失能顺序（2026-11-18 P0）：**先停止并确认，再发 0x80**。
            # 无抱闸的臂上 0x80 = 自由落体，所以不再像旧实现那样"取消停止重发、
            # 立刻发 0x80"：先发停止保持（V3 另补 0xA4），由 _tick_hold 用角度/速度
            # 确认停住后才真正失能。0x80 也顶不掉已排队的停止帧（CommandPort 的
            # 停止帧独立通道：停止帧先发、同台本拍只放一条）。
            self._jog_until.pop(mid, None)
            self._last_motion.pop(mid, None)
            self._move_wake.pop(mid, None)
            self._moves.cancel(mid)
            self._probe.cancel(mid)
            # 旧的失能等待/回显先撤（新序列接管，避免两条路各发一帧 0x80）。
            _prev_wait = self._disable_wait.pop(mid, None)
            if _prev_wait is not None and _prev_wait[0] != seq:
                self._cmd_result(_prev_wait[0], mid, 4, False, "被新的失能命令取代")
            with self._disable_lock:
                old = self._disables.cancel(mid)
            if old is not None and old != seq:
                self._cmd_result(old, mid, 4, False, "被新的失能命令取代")
            if self._armed.get(mid) is False:
                # 已经失能：0x81 停止保持会被 runner 失能闸拦下（它会重新上力），
                # 直接按**幂等失能**发 0x80（可重发、等回显），不假装"先停再失能"。
                self._finish_disable(mid, seq)
                return
            online = bool(v is not None and v.last_recv_ts is not None
                          and (time.time() - v.last_recv_ts) < ONLINE_WINDOW_S)
            if not online:
                # 没有反馈就确认不了"停住"：回失败并大声报警（fail-closed）。
                # 先把停止保持发出去（有可能还能停下），但不假装失能已生效。
                self._send_stop_and_repeat(mid)
                why = "停止未确认（离线/无反馈），拒绝失能：无抱闸的臂失能会自由下落"
                self._last_alarm = f"#{m['name']} {why}"
                self.get_logger().error(self._last_alarm)
                self._cmd_result(seq, mid, 4, False, why)
                return
            self._send_stop_and_repeat(mid)          # 先停：首帧 0x81，V3 之后补 0xA4
            self._disable_wait[mid] = (seq, time.monotonic(), "stop-then-disable")
            self.get_logger().info(
                f"DISABLE #{m['name']} 先停止保持并等确认"
                f"（≤{self._hold.timeout_s:.1f}s），确认后才发 0x80")
            return
        if kind == 7:
            # 使能帧由控制器 plan_command(kind=7) 给出（本层不写死命令字）。
            # 但 0x88 只在 MC 系列 V2.4 手册有定义，X 系列手册全文 0 命中、实测无
            # 回显；没有能力档案证据就不能发，否则等于发一条对端不认识的帧再报
            # "使能成功"。某设备族确实需要时，在 registry.json 该台写 enable0x88=true
            # （registry.normalize 保留该键，默认 false）；X 系列默认仍是明确拒绝。
            if not bool(m.get("enable0x88")):
                self._last_alarm = f"#{m['name']} kind=7 被拒: 注册表未声明 enable0x88"
                self.get_logger().warn(self._last_alarm)
                self._cmd_result(seq, mid, kind, False,
                                 "本机型未声明 0x88 使能(手册无定义)；请用 kind=3 停止保持恢复上力"
                                 "（确需时在 registry.json 该台写 enable0x88=true）")
                return
            _ok, _why, enable_frame = plan_command(m, None, 7, 0.0, 0.0)
            sent = self._send(mid, enable_frame, priority=PRIORITY_SAFETY,
                              source=source, kind="enable", seq=seq, kind_num=7)
            if not sent:
                return
            # 帧已进队列才改状态：否则 node 以为已使能、驱动其实仍失能，位置帧被静默忽略。
            self._cancel_stop_repeat(mid)
            self._armed[mid] = True
            if hasattr(self.runner, "set_disabled"):
                self.runner.set_disabled(mid, False)
            with self._disable_lock:
                old = self._disables.cancel(mid)
            if old is not None:
                self._cmd_result(old, mid, 4, False, "使能命令取消了未完成的失能")
            _prev_wait = self._disable_wait.pop(mid, None)
            if _prev_wait is not None:
                self._cmd_result(_prev_wait[0], mid, 4, False,
                                 "使能命令取代了未完成的失能")
            self._probe.cancel(mid)
            self.get_logger().info(f"ENABLE #{m['name']} 使能帧已发(档案已声明)")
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
            # 越限锁定态把同向拦截余量从 1.0° 放大到 2.0°(与 monitor_limit 的回差一致),
            # 让控制器在报警未解除前更硬地拦住继续往限位里推；反向退出仍放行。
            # 正常态余量 1.0° 与旧栈 controller_node.py:598 对齐（P3-C）：距限位 1° 内
            # 就拒发同向点动，而不是贴住限位才拒。余量方向是"提前拦"，值越大越保守，
            # 所以 0 → 1.0 只会更早拦截，不会放宽（反向退出不受影响）。
            lo, hi = m.get("limMinDeg"), m.get("limMaxDeg")
            margin = 2.0 if (v is not None and v.alarm.get("ang")) else 1.0
            if spd > 0 and isinstance(hi, (int, float)) and math.isfinite(float(hi)) and float(cur_angle) >= float(hi) - margin:
                self._cmd_result(seq, mid, kind, False, f"已到上限 {hi}°，正向点动拦截")
                return
            if spd < 0 and isinstance(lo, (int, float)) and math.isfinite(float(lo)) and float(cur_angle) <= float(lo) + margin:
                self._cmd_result(seq, mid, kind, False, f"已到下限 {lo}°，反向点动拦截")
                return
            rot = arm_angles.out2rot(spd, m)
            frame = arm_build.BUILD_V3["SPEED"](rot) if m["proto"] == "V3" else arm_build.BUILD_V44["SPEED"](50, rot)
            self._cancel_stop_repeat(mid)   # 新点动覆盖旧停止重发, 避免互相打架
            # 2026-11-20 现场（"#1 点动几十秒后切换电机就报停止未确认"）：kind=3 开始 1 s
            # 停止确认后，用户 200 ms 后又点动，旧确认仍在计时，角度照样以 9°/s 走 →
            # 1 s 后判"未确认停住"→ 整臂闩锁(mode=6/lock_reason=4)。新的运动意图必须
            # 作废旧的停止确认：停止只对"最后一次停止之后没有新运动"的窗口有效。
            self._hold.cancel(mid)
            self._hold_escalated.pop(mid, None)
            if not self._send(mid, frame, source=source, kind="jog",
                              seq=seq, kind_num=kind):
                # 没进队列就不能报成功；看门狗仍会在 350 ms 后兜底发 0x81。
                return
            self._last_motion[mid] = time.monotonic()
            self._jog_until[mid] = (time.monotonic() + 0.35, seq)
            self.get_logger().info(f"JOG #{m['name']} {spd:+.2f}°/s")
            self._cmd_result(seq, mid, kind, True, f"jog {spd:+.2f}°/s")
            return
        self._jog_until.pop(mid, None)   # 位置/停止/失能/回位命令都撤销速度看门狗
        if kind in (1, 2, 5):
            self._cancel_stop_repeat(mid)
            # 同 kind=6：定位/相对/回默认都是"继续动"，旧的停止确认作废（2026-11-20）
            self._hold.cancel(mid)
            self._hold_escalated.pop(mid, None)
        if kind in (3, 4, 7):
            self._last_motion.pop(mid, None)   # 停止/失能/使能后，限幅反馈不得再补 0x81

        v3_ready = self.tracks.of(mid).lastEnc is not None if m["proto"] == "V3" else True
        ok, why, frame = plan_command(m, v.alarm if v else None, int(msg.kind),
                                      float(msg.deg), float(msg.spd_dps),
                                      cur_angle, cur_spd, v3_ready,
                                      abs_gate=abs_gate)
        if not ok:
            self._last_alarm = f"JointCmd 拦截 #{m['name']}: {why}"
            self.get_logger().warn(self._last_alarm)
            self._cmd_result(seq, mid, kind, False, why)
            return
        if kind == 3:
            # 停止保持即恢复上力: 取消未完成的失能回显重发、清掉失能闩锁。
            # 2026-11-18 事故复盘: 这里原来还会先补一帧 0x88 再发 0x81。0x88 在
            # X 系列手册无定义、实测无回显，而且会以安全优先级把紧随的 0x81 顶掉
            # （队列一台一条，同级后来者替换）——反而让停止帧发不出去。已删除。
            with self._disable_lock:
                old = self._disables.cancel(mid)
            if old is not None:
                self._cmd_result(old, mid, 4, False, "停止保持取消了未完成的失能")
            _prev_wait = self._disable_wait.pop(mid, None)   # 新的停止保持取代未完成的失能序列
            if _prev_wait is not None:
                self._cmd_result(_prev_wait[0], mid, 4, False,
                                 "停止保持取代了未完成的失能")
            # 2026-11-18 P0：0x70 恢复门已删。kind=3 是"停止保持 + 重新上力"，
            # 结果**立即**回给调用方，不再等 runmode=3，也不再拦后续 preArm/位置帧。
            # 0x70 只在 _tick_probe 里做诊断（runmode/err 写日志与快照）。
            self._armed[mid] = True
            if hasattr(self.runner, "set_disabled"):
                self.runner.set_disabled(mid, False)
        sent = self._send(mid, frame,
                          priority=PRIORITY_SAFETY if kind in (3, 4, 7) else PRIORITY_ALGORITHM,
                          source=source,
                          # kind=3 的 0x81 走**停止帧独立通道**（不受 50 ms TTL、
                          # 不被 0x80/普通帧替换/顶掉）；其它帧仍按普通优先级队列。
                          kind=(STOP_KIND if kind == 3 else str(kind)),
                          seq=seq, kind_num=kind,
                          allow_stop_when_disabled=(kind == 3))
        self._move_wake.pop(mid, None)   # 新命令撤销旧的唤醒补发
        if not sent:
            # 帧没进队列：不能登记运动确认，也不能把"等待回显/成功"报给界面。
            # kind=3 的 0x81 没发出去就不存在"恢复尝试"：把 runner 失能闸重新闭合，
            # 让后续运动命令继续被 command_allowed 拦（armed 本来就没置真）。
            if kind == 3:
                # 2026-11-19 修：停止帧发送失败不能标"已失能"——那会让这台之后
                # 所有停止帧被失能闸拦住，永远发不出停止（自锁）。只回退 armed。
                self._armed[mid] = False
            self._moves.cancel(mid)
            return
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
            # 首帧 0x81 已进停止通道：登记重发（V3 重发改发 0xA4 保持帧），并开始
            # "到底停没停住"的确认（角度/速度）。结果立即回 ok=true（#已发/已进队，
            # 不等于已停住）；超时由 _tick_hold 报警并升级整臂停止。
            hold_frame = self._hold_frame_for(mid)
            self._hold_escalated.pop(mid, None)
            self._hold.begin(mid, time.monotonic(),
                             v.last_angle if v is not None else None)
            self._hold.note_frame(mid, True)
            self._begin_stop_repeat(mid, hold_frame, source=source)
            self._probe.begin(mid, time.monotonic())    # 仅诊断窗口（0x70/0x9A 只记录）
            self.get_logger().info(
                f"STOP-HOLD #{m['name']} 0x81 已发"
                + ("+ 0xA4 位置保持帧" if hold_frame is not None else "")
                + f"；等待反馈确认停住（≤{self._hold.timeout_s:.1f}s）")
            self._cmd_result(seq, mid, kind, True, why)
            return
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

    # ---- 录制开关（2026-11-24 录制框架）----------------------------------
    def _on_record_control(self, request, response):
        """op=start/stop/status；通道清单用 JSON 字符串传（见 arm_interfaces/RecordControl.srv）。

        内核不支持运行时录制（device 非 auto 的单总线只读路径）时明确拒绝，不静默当成功。
        """
        op = str(request.op or "").strip().lower()
        runner = self.runner
        data = {}
        message = ""
        try:
            if not hasattr(runner, "start_record"):
                message = "当前内核不支持运行时录制（device 非 auto 的单总线路径）"
            elif op == "start":
                channels = None
                raw = str(request.channels or "").strip()
                if raw:
                    channels = json.loads(raw)
                # 清单优先：有清单就完全按清单（勾了才录）；只有**空清单**才用 unit 的
                # imu 开关兜底，避免"没勾设备 → 连 IMU 一起丢"。
                data = runner.start_record(
                    tag=str(request.tag or ""), channels=channels,
                    imu=(True if (channels is None and self._auto_imu) else None))
            elif op == "stop":
                data = runner.stop_record()
            elif op == "status":
                data = runner.record_status()
            else:
                message = "未知 op：%s" % op
        except ValueError as exc:
            message = "channels 不是合法 JSON：%s" % exc
        except Exception as exc:
            message = "%s: %s" % (type(exc).__name__, exc)
        if data:
            message = message or str(data.get("error") or "")
            response.ok = bool(data.get("ok"))
        else:
            response.ok = False
        response.message = message
        response.data = json.dumps(data, ensure_ascii=False) if data else "{}"
        return response

    # ---- 人工复位 -------------------------------------------------------
    def _on_safety_reset(self, request, response):
        online_ids = [mid for mid, v in self.views.items()
                      if v.last_recv_ts is not None and
                      (time.time() - v.last_recv_ts) < ONLINE_WINDOW_S]
        if self._read_only:
            response.ok = False
            response.msg = "只读栈不能复位；写路径未开启"
            return response
        safety = getattr(self.runner, "safety", None)
        safety_latched = bool(safety is not None and safety.latched)
        if self.supervisor.mode == MODE_LOCKED:
            # 整臂 LOCKED：沿用 supervisor 的校验（曾在线电机必须全部重新在线）。
            # 校验失败时**不清**安全层闩锁：两条闩锁不能只清一条，否则通信还没恢复
            # 就假装"已复位"。
            ok, msg = self.supervisor.reset(online_ids)
            if not ok:
                response.ok = False
                response.msg = msg
                return response
            # 2026-11-18 P3-B2：supervisor 解锁成功 ≠ runner 安全层闩锁已清。旧实现忽略
            # _reset_runner_safety() 的返回值，安全层复位失败也回 ok=true，界面以为复位
            # 成功、实际运动仍被 runner 拦着。这里 fail-closed：只有两层都清掉才算成功；
            # 失败时**保留** _last_alarm（事故原因不能被一次没成功的复位擦掉）。
            if not self._reset_runner_safety():
                msg = ("整臂已解锁但安全层闩锁清除失败：runner 安全层不可用或复位未生效，"
                       "运动仍可能被拦截；请再次复位或检查 runner 安全层")
                self.get_logger().error(msg)
                response.ok = False
                response.msg = msg
                return response
            self._last_alarm = ""
            response.ok = True
            response.msg = msg
            return response
        if not safety_latched:
            # 与旧行为一致：没有可复位的闩锁，仍由 supervisor 给出明确拒绝。
            ok, msg = self.supervisor.reset(online_ids)
            response.ok = bool(ok)
            response.msg = msg
            return response
        # 2026-11-18 P3-B：supervisor 只在**全失联 ≥2s**时 LOCKED，而 runner 安全层
        # 单台静默/连续缺轮就会闩锁（safety.py）。这种"安全层闩锁但 supervisor 未锁"
        # 的状态原来永远是失败的：界面有复位按钮却清不掉。复位是操作者的决定
        # （SafetySupervisor.reset 同语义：只清闩锁，不假装电机已恢复）；但通信证据
        # 不能退化——一台都不在线时拒绝，那已经是全失联，应等 supervisor 进 LOCKED
        # 并先把通信/供电恢复。
        if not online_ids:
            response.ok = False
            response.msg = ("全部电机离线：安全层闩锁不能复位"
                            "（先恢复通信/供电，等整臂 LOCKED 后按原流程复位）")
            self.get_logger().warn(response.msg)
            return response
        reason = str(getattr(safety, "lock_reason", "") or "安全层闩锁")
        ok = self._reset_runner_safety()
        if ok:
            self._last_alarm = ""
            msg = (f"已复位安全层闩锁（{reason}）；只清闩锁，"
                   f"不代替电机恢复心跳（当前在线 {len(online_ids)} 台）")
            self.get_logger().info(msg)
        else:
            msg = "复位失败：安全层不可用"
            self.get_logger().error(msg)
        response.ok = bool(ok)
        response.msg = msg
        return response

    def _reset_runner_safety(self) -> bool:
        """清 runner 安全层闩锁（没装安全层的 runner 视为失败）。"""
        reset = getattr(self.runner, "reset_safety", None)
        if not callable(reset):
            return False
        try:
            return bool(reset())
        except Exception as exc:  # noqa: BLE001  复位失败不能让服务回调崩掉
            self.get_logger().error(f"安全层复位异常：{type(exc).__name__}: {exc}")
            return False

    # ---- 档案/配置服务（页面整页兼容：旧 controller 的服务契约） ----------
    def _persist(self) -> None:
        try:
            self._reg_path.write_text(
                json.dumps(self.store.motors, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError as exc:
            self.get_logger().error(f"档案落盘失败: {exc}")

    def _ensure_view(self, mid: int) -> None:
        m = self.store.get(mid)
        if m is None:
            return
        self._motor_cfg[mid] = m
        if mid not in self.views:
            self.views[mid] = MotorView(mid)
        book = getattr(self.runner, "book", None)
        if book is not None and not any(c.motor_id == mid for c in book.motors):
            cap = from_registry([m], self._profile, dynamic_hz=self._dynamic_hz).motors[0]
            book.motors.append(cap)

    @staticmethod
    def _dict_to_entry(m: dict) -> RegistryEntry:
        e = RegistryEntry()
        n = float("nan")
        e.id = int(m["id"])
        e.name = m.get("name", "")
        e.proto = m["proto"]
        e.gear = float(m.get("gear", 1))
        e.dir = int(m.get("dir", 1))
        e.e0_deg = n if m.get("E0") is None else float(m["E0"])
        e.e0_date = m.get("E0Date") or ""
        e.e4_deg = float(m.get("E4") or 0.0)
        e.lim_min_deg = n if m.get("limMinDeg") is None else float(m["limMinDeg"])
        e.lim_max_deg = n if m.get("limMaxDeg") is None else float(m["limMaxDeg"])
        e.lim_max_spd = n if m.get("limMaxSpd") is None else float(m["limMaxSpd"])
        e.lim_max_iq = n if m.get("limMaxIq") is None else float(m["limMaxIq"])
        e.default_pos_deg = n if m.get("defaultPosDeg") is None else float(m["defaultPosDeg"])
        e.note = m.get("note") or ""
        e.rest_deg = n if m.get("restDeg") is None else float(m["restDeg"])
        e.rest_deg_date = m.get("restDegDate") or ""
        e.turn_deg = n if m.get("turnDeg") is None else float(m["turnDeg"])
        return e

    @staticmethod
    def _entry_to_dict(e: RegistryEntry) -> dict:
        nan = float("nan")

        def f(x):
            return None if x != x else float(x)

        return {
            "id": int(e.id), "name": e.name, "proto": e.proto,
            "gear": e.gear, "dir": int(e.dir),
            "E0": f(e.e0_deg), "E0Date": e.e0_date or None, "E4": f(e.e4_deg),
            "limMinDeg": f(e.lim_min_deg), "limMaxDeg": f(e.lim_max_deg),
            "limMaxSpd": f(e.lim_max_spd), "limMaxIq": f(e.lim_max_iq),
            "defaultPosDeg": f(e.default_pos_deg), "note": e.note or "",
            "restDeg": f(e.rest_deg), "restDegDate": e.rest_deg_date or None,
            "turnDeg": f(e.turn_deg),
        }

    def _on_get_registry(self, request, response):
        response.ok = True
        response.rev = self.store.rev
        response.entries = [self._dict_to_entry(m) for m in self.store.motors]
        return response

    def _on_set_registry(self, request, response):
        try:
            entry = self._entry_to_dict(request.entry)
            old = self.store.get(entry["id"])
            if old is not None:
                # 空值 = 本次不改这一项：界面设置页只改名称/协议/减速比/方向时，
                # 不得用界面缓存里的旧值覆盖控制器已标定的 E0/E4/限位/参考位。
                for k in ("E0", "E4", "limMinDeg", "limMaxDeg", "limMaxSpd",
                          "limMaxIq", "defaultPosDeg", "restDeg", "turnDeg"):
                    if entry.get(k) is None and old.get(k) is not None:
                        entry[k] = old[k]
                for k in ("E0Date", "restDegDate", "note"):
                    if not entry.get(k) and old.get(k):
                        entry[k] = old[k]
                # enable0x88 不在 RegistryEntry.msg 契约里（本包不改 .msg）：界面整页保存
                # 带不出这个键，必须从旧档案沿用；否则一次改名就会把使能声明抹成 false，
                # kind=7 重新变成恒拒。
                entry["enable0x88"] = bool(old.get("enable0x88"))
            m = self.store.upsert(entry)
            self._ensure_view(m["id"])
            self._persist()
            response.ok = True
            response.msg = f"#{m['id']} 已写入(rev {self.store.rev})"
        except ValueError as exc:
            response.ok = False
            response.msg = str(exc)
        return response

    def _on_remove_entry(self, request, response):
        mid = int(request.motor_id)
        if self.store.remove(mid):
            self._motor_cfg.pop(mid, None)
            self.views.pop(mid, None)
            book = getattr(self.runner, "book", None)
            if book is not None:
                book.motors = [c for c in book.motors if c.motor_id != mid]
            self._persist()
            response.ok = True
            response.msg = f"#{mid} 配置已删除(电机本身不受影响)"
        else:
            response.ok = False
            response.msg = f"#{mid} 不在注册表中"
        return response

    def _on_set_limits(self, request, response):
        try:
            self.store.set_limits(
                int(request.motor_id),
                None if request.lim_min_deg != request.lim_min_deg else request.lim_min_deg,
                None if request.lim_max_deg != request.lim_max_deg else request.lim_max_deg,
                None if request.lim_max_spd != request.lim_max_spd else request.lim_max_spd,
                None if request.lim_max_iq != request.lim_max_iq else request.lim_max_iq)
            self._persist()
            response.ok = True
            response.msg = f"#{request.motor_id} 限幅已更新(rev {self.store.rev})"
        except ValueError as exc:
            response.ok = False
            response.msg = str(exc)
        return response

    def _on_scan(self, request, response):
        """扫描服务：**显式降级** —— 只报本节点已有的视图，不发任何探测帧。

        为什么不接真探测（2026-11-18 P3-C 决策）：
          旧栈在服务回调里逐 ID 发 0x9A 再睡 70 ms（controller_node.py:827-846），
          那是"单线程轮询 + 服务里随便 sleep"的模型；新栈的读取全部在总线线程，
          runner 的重探测（multi._service_probe）只在窗口末尾分片执行，没有可从 ROS
          回调线程安全调用的同步探针，而且 BusPool.collect() 没有锁——两个线程同时
          抽包会把对方的真实回包抽走（丢帧、误判离线）。multi.py 不在 P3-C 的改动
          范围，所以本次只做降级：**明确回答"没探测"**，绝不拿旧视图冒充"扫过了"。
          界面要发现新电机，应把它写进注册表（GetRegistry/SetRegistry），由 runner
          启动盲扫与 5 s 重探测接管。

        另外不能用适配器 probe 的 reach 判在线：PCAN 会把本机发出的查询帧回显成 RX，
        查询本身也满足「0x92 + 长度」，会把 1~32 全判成在线（2026-11-18 实测）。
        只认总线线程真正解析过的遥测时间戳；未登记 ID 没有 view，就是无视图。
        """
        start = max(1, int(request.start_id))
        end = min(32, int(request.end_id))
        ids = list(range(start, end + 1))
        now = time.time()
        online = [mid for mid in ids
                  if (self.views.get(mid) is not None
                      and self.views[mid].last_recv_ts is not None
                      and now - self.views[mid].last_recv_ts < ONLINE_WINDOW_S)]
        registered = [mid for mid in ids if mid in self._motor_cfg]
        stats = getattr(self.runner, "probe_stats", None)
        probe = stats() if callable(stats) else {}
        cycles = int(probe.get("cycles", 0) or 0)
        response.ok = True
        response.online_ids = online
        # 日志只给结论：在线列出来，其余用计数概括。1~32 逐条写“无应答”是噪音，
        # 用户 2026-11-18 明确点过；详细名单本来也没人看。
        reg_txt = (" ".join(f"#{i}" for i in registered) if registered else "无")
        diag = (f"未探测(显式降级)：本次没有向总线发 0x9A/0x92 探测帧，"
                f"只报已注册/已有视图，因此本调用不会发现新电机；"
                f"注册 {len(registered)} 台[{reg_txt}]，"
                f"其中在线 {len(online)} 台")
        if online:
            diag += "[" + " ".join(f"#{i}" for i in online) + "]"
        diag += (f"；其余 {len(ids) - len(online)} 个 ID 未注册或无视图")
        if probe:
            diag += f"；后台重探测已执行 {cycles} 轮"
        response.diag = diag
        return response

    def _on_set_calib(self, request, response):
        """界面的零点/偏移标定：只改 registry 显示坐标，不重写电机内部零位。

        与旧 controller 同语义（不发 0x64/0x76）：V4 调 E4、V3 调 E0，并把限位、
        上电参考位、默认位置一起平移，保持同一物理行程；结果可回滚、可复核。
        """
        mid = int(request.motor_id)
        m = self.store.get(mid)
        if m is None:
            response.ok = False
            response.msg = f"#{mid} 不在注册表中"
            return response
        v = self.views.get(mid)
        if v is None or not isinstance(v.last_angle, (int, float)):
            response.ok = False
            response.msg = "尚未收到该电机角度反馈, 请稍候再操作"
            return response
        try:
            result = apply_calibration(m, float(v.last_angle), float(request.calib_deg))
        except ValueError as exc:
            response.ok = False
            response.msg = str(exc)
            return response
        self._persist()
        # 标定 = 人工确认了当前位置，丢圈判决随之解除（绝对位置帧恢复）
        self._clear_warp(mid, "标定")
        # 立即把显示角改成目标值；下一次轮询会用新 E0/E4 重算，不会回到旧值。
        v.last_angle = float(request.calib_deg)
        response.ok = True
        response.msg = f"#{m['name']} 已标定: 当前位置 = {float(request.calib_deg):.2f}° (只写档案)"
        response.new_e0 = float(result["new_e0"])
        response.new_e4 = float(result["new_e4"])
        response.lim_min_deg = float(result["lim_min_deg"])
        response.lim_max_deg = float(result["lim_max_deg"])
        response.rest_deg = float(result["rest_deg"])
        response.default_pos_deg = float(result["default_pos_deg"])
        return response

    def _on_set_zero(self, request, response):
        """设零：V3 记 E0 档案（0x92 到位才记）；V4 三步 0x80→0x64→0x76。
        与旧 controller 同语义；期间暂停总线调度，防止轮询把复位中的电机当静默。
        2026-11-18 写路径复盘：三步都要检查 _send 的明确回执，帧没进队列就中止，
        不能 sleep 12 秒后报"成功"——那正是事故里"发了但不知道发没发"的同型问题。"""
        mid = int(request.motor_id)
        m = self.store.get(mid)
        if m is None:
            response.ok = False
            response.msg = f"#{mid} 不在注册表中"
            return response
        v = self.views.get(mid)
        if v is None or not isinstance(v.last_angle, (int, float)):
            response.ok = False
            response.msg = "尚未收到该电机角度反馈, 请稍候再操作"
            return response
        pause = getattr(self.runner, "pause", None)
        try:
            if m["proto"] == "V3":
                if v.angle_src != SRC_92:
                    response.ok = False
                    response.msg = "0x92 绝对角尚未到位, 设零可能记错圈数, 请稍候再试"
                    return response
                st = self.tracks.of(mid, m.get("E0"))
                e0 = round(st.rotDeg * 100) / 100
                m["E0"] = e0
                m["E0Date"] = time.strftime("%Y-%m-%d")
                st.E0 = e0
                self._persist()
                self._clear_warp(mid, "设零")
                v.last_angle = 0.0
                response.ok = True
                response.msg = f"V3 零点已标定: 当前位置=0°, E0={e0}°(档案)"
                response.new_e0 = e0
                response.new_e4 = float("nan")
                return response
            if pause is not None:
                pause(12.0)
            self.get_logger().info(f"设零 #{m['name']} 1/3 失能(0x80)")
            if not self._send(mid, bytes([0x80, 0, 0, 0, 0, 0, 0, 0]),
                              priority=PRIORITY_SAFETY, kind="zero"):
                response.ok = False
                response.msg = "设零中止: 失能帧(0x80)未进队列，详见 /arm/write_stats"
                return response
            self._armed[mid] = False
            time.sleep(0.5)
            self.get_logger().info("设零 2/3 写零点(0x64)")
            if not self._send(mid, bytes([0x64, 0, 0, 0, 0, 0, 0, 0]),
                              priority=PRIORITY_SAFETY, kind="zero"):
                response.ok = False
                response.msg = "设零中止: 写零帧(0x64)未进队列，详见 /arm/write_stats"
                return response
            time.sleep(1.0)
            self.get_logger().info("设零 3/3 复位(0x76), 电机约 10 秒不响应属正常")
            if not self._send(mid, bytes([0x76, 0, 0, 0, 0, 0, 0, 0]),
                              priority=PRIORITY_SAFETY, kind="zero"):
                response.ok = False
                response.msg = "设零中止: 复位帧(0x76)未进队列，详见 /arm/write_stats"
                return response
            time.sleep(10.0)
            m["E4"] = 0.0
            m["E0"] = None
            self._persist()
            self._clear_warp(mid, "设零")
            v.last_angle = 0.0
            v.angle_src = SRC_92
            response.ok = True
            response.msg = "V4 零点已写入固件: 归零并保持=成功; 回到原值=失败请重试"
            response.new_e0 = float("nan")
            response.new_e4 = 0.0
            return response
        finally:
            if pause is not None:
                pause(0.0)

    # ---- 退出 -----------------------------------------------------------
    def shutdown(self) -> None:
        self.stop_event.set()
        if self._snap is not None:
            self._snap.save(force=True)   # 停栈/掉电前最后一份角度快照
        self.thread.join(timeout=3.0)
        for t in (self.state_timer, self.status_timer, self.write_stats_timer):
            try:
                self.destroy_timer(t)
            except Exception:
                pass


def _expand(p: str) -> str:
    return os.path.expanduser(p)


def main(argv=None) -> int:
    rclpy.init(args=argv)
    node = CommNode()
    # 服务回调里有扫描/设零这类 sleep 流程；单线程 executor 会把遥测一起卡住，
    # 与旧 controller 一样用多线程 executor（总线在独立线程，不在此列）。
    executor = MultiThreadedExecutor()
    executor.add_node(node)
    try:
        executor.spin()
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.shutdown()
        executor.shutdown()
        node.destroy_node()
        rclpy.try_shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
