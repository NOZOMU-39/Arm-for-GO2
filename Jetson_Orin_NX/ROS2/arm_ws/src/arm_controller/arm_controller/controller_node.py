"""arm_controller 主节点（第 2 步: 档案加载 + 只读轮询 + 状态发布, 监督型不运动）

职责(一期逐步扩展, 此步为骨架):
  - 电机档案: ~/ROS2/arm_ws/config/registry.json(部署权威副本, 服务变更落盘于此;
    源码 src/arm_controller/config/registry.json 仅种子, 部署时 scp 到部署路径)
  - 轮询: 独立线程, 逐台 9A/9C/92, 帧间隔由周期推导(见 _frame_interval, 不用无线时代固定 60ms)
  - 状态: rx 回复帧 → parse → state.update_from_parse(越限首触发此步只记日志, 发 0x81 归安全链步骤)
  - 发布: /arm/motor_states(10Hz 全表单条流) + /arm/status(1Hz 总线级)
  - 在线: 2s 无回复 = offline(单台失联仅状态置 error=1; 全失联→LOCKED 锁与 SafetyReset 归下一步)

QoS(Humble 兼容): 无 QoSPresetProfile, 显式 QoSProfile(depth, KEEP_LAST, RELIABLE)。
话题命名与 arm_interfaces 契约一致(/arm/can/tx /arm/can/rx 对接 can_bridge)。
"""
import json
import math
import threading
import time
from pathlib import Path

import rclpy
from rclpy.callback_groups import MutuallyExclusiveCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy

from std_msgs.msg import String

from arm_interfaces.msg import ArmStatus, CanFrame, JointCmd, MotorState, RegistryEntry
from arm_interfaces.srv import (GetRegistry, RemoveRegistryEntry, SafetyReset,
                                Scan, SetCalib, SetLimits, SetRegistry, SetZero)
from arm_protocol import angles as arm_angles
from arm_protocol import build as arm_build
from arm_protocol import parse as arm_parse
from arm_protocol.bytes_ops import pad8

from .calib import apply_calibration
from .commands import plan_command, plan_hold_frame
from .enable_guard import DisableTracker, command_allowed
from .move_confirm import MoveConfirm
from .stop_guard import StopRepeater
from .registry import RegistryStore, load_list
from .remote_gate import MOTION_KINDS, SAFETY_KINDS, RemoteMotionQueue
from .state import MotorView, SRC_92, SRC_9C, SRC_NONE, update_from_parse
from .supervisor import MODE_LOCKED
from .supervisor import ArmSupervisor
from .track import V3Tracks

# NaN = 未设(RegistryEntry 契约: float32 用 NaN 表示未标定/未设, 对应 JSON null)
NAN = float("nan")

Q = lambda: QoSProfile(depth=100, history=HistoryPolicy.KEEP_LAST,
                       reliability=ReliabilityPolicy.RELIABLE)

# 轮询命令(JS pollAll 同款三帧)
POLL_CMDS = (0x9A, 0x9C, 0x92)
# 在线超时窗(秒): 与情报"CAN 反馈超时 2s 自动软急停"看门狗一致
OFFLINE_AFTER = 2.0
# 状态发布周期(Hz)
STATE_HZ = 30.0   # /arm/motor_states 发布率；10 Hz 时三维/角度显示明显一卡一卡（2026-11-11 用户反馈）
STATUS_HZ = 1.0


def _num_key(x) -> float | None:
    """发布去重键: NaN != NaN 会让离线电机每秒重复发布, 统一转 None。"""
    x = float(x)
    return None if x != x else x


def _sleep_gap(sec: float):
    """短间隔精确等待: >=2ms 用 sleep, 更短用自旋(1ms 以下 sleep 精度不够)。"""
    if sec <= 0:
        return
    if sec >= 0.002:
        time.sleep(sec)
        return
    end = time.perf_counter() + sec
    while time.perf_counter() < end:
        pass


def _interleaved_global_gap_ms(same_motor_gap_ms: float, n_motors: int) -> float:
    """交错调度的全局帧间隔 = 同台间隔 / 电机数; 保证同台 >= same_motor_gap_ms。"""
    if n_motors <= 0:
        return 0.0
    return max(same_motor_gap_ms, 0.0) / n_motors


def _frame_interval(period_ms: float, n_motors: int, n_cmds: int = len(POLL_CMDS),
                    min_gap_ms: float = 5.0) -> float:
    """帧间隔(ms) = 周期 × 0.8 ÷ 每轮帧数, 下限 min_gap_ms(默认 5ms)。
    推导(2026-09-05): 无线时代固定 60ms 是防 ESP32 TCP 突发, 本地 CAN 实测单机 5ms 全通、
    总线总命令率 ≤200/s 全通(通信档案); 0.8 系数给"命令插队"预留 20% 周期空档;
    5ms 下限 = V4 实测全通边界留双倍余量。默认 500ms/5 电机 → 15 帧 → 间隔 ~26ms(总额 30/s)。"""
    frames = n_motors * n_cmds
    if frames <= 0:
        return 0.0
    return max(period_ms * 0.8 / frames, min_gap_ms)


class ArmControllerNode(Node):
    def __init__(self):
        super().__init__("arm_controller")
        self.declare_parameter("registry_file",
                               "~/ROS2/arm_ws/config/registry.json")
        self.declare_parameter("poll_interval_ms", 500)
        self.declare_parameter("poll_enable", True)
        # 帧间隔下限(ms); 2026-11-10 只读实测 4 台×3 帧在 2.2ms 间隔下零丢包, 默认仍保守留 5ms
        self.declare_parameter("frame_gap_min_ms", 5.0)
        # 调度: serial=逐台连发3条(旧行为); interleaved=跨电机交错, 同台命令间隔由 same_motor_gap_ms 控制
        self.declare_parameter("schedule", "serial")
        self.declare_parameter("same_motor_gap_ms", 2.0)
        # 通用轮询顺序：逗号分隔 ID；空=按档案顺序。用于按实测替换自动搜索得到的顺序，
        # 代码不假设任何 ID 特殊；增删电机时未列出的 ID 自动排到末尾。
        self.declare_parameter("poll_order", "")
        # 只读模式: true 时只发查询帧(9A/9C/92), 不发 0x81 停止、不放行任何 JointCmd
        self.declare_parameter("read_only", False)
        self._read_only = bool(self.get_parameter("read_only").value)
        # 外部映射遥控隔离: /arm/joint_cmd 留给算法/高优先级; 手柄键鼠走 /arm/remote_cmd,
        # 运动类低频排队(默认 20Hz 槽, 每台最新一条), 安全类直通。
        self.declare_parameter("remote_topic", "/arm/remote_cmd")
        self.declare_parameter("remote_rate_hz", 20.0)
        self.declare_parameter("remote_max_age_ms", 250.0)
        self.declare_parameter("remote_motion_enabled", True)
        self._remote_topic = str(self.get_parameter("remote_topic").value)
        self._remote_hz = max(5.0, min(50.0, float(self.get_parameter("remote_rate_hz").value)))
        self._remote_max_age = max(0.0, float(self.get_parameter("remote_max_age_ms").value) / 1000.0)

        reg_path = Path(self.get_parameter("registry_file").value).expanduser()
        self._reg_path = reg_path
        self.store = RegistryStore(load_list(json.loads(reg_path.read_text(encoding="utf-8"))))
        self.motors = self.store.motors          # 与 store 同一列表对象(服务变更即时可见)
        self.get_logger().info(f"档案加载 {len(self.motors)} 台: "
                               + ", ".join(f"#{m['id']}{m['proto']}" for m in self.motors))

        self.views = {m["id"]: MotorView(m["id"]) for m in self.motors}
        self.tracks = V3Tracks()
        for m in self.motors:
            if m.get("limMinDeg") is None and m.get("limMaxDeg") is None:
                self.get_logger().warn(
                    f"档案警告: #{m['name']} 无角度软限(limMinDeg/limMaxDeg)——运动指令将被拒绝, 请先设限")
        self._tx_count = 0
        self._rx_count = 0
        self._last_alarm = ""
        self._stop = threading.Event()
        self._poll_paused = False                # 设零等独占流程暂停轮询(173e22b 教训)
        self.supervisor = ArmSupervisor(has_motors=bool(self.motors))
        for name, cb in (("safety_reset", self._on_safety_reset),
                         ("get_registry", self._on_get_registry),
                         ("set_registry", self._on_set_registry),
                         ("remove_registry_entry", self._on_remove_entry),
                         ("set_limits", self._on_set_limits),
                         ("scan", self._on_scan),
                         ("set_calib", self._on_set_calib),
                         ("set_zero", self._on_set_zero)):
            self.create_service({"safety_reset": SafetyReset, "get_registry": GetRegistry,
                                 "set_registry": SetRegistry,
                                 "remove_registry_entry": RemoveRegistryEntry,
                                 "set_limits": SetLimits, "scan": Scan,
                                 "set_calib": SetCalib,
                                 "set_zero": SetZero}[name], name, cb)

        self.pub_state = self.create_publisher(MotorState, "/arm/motor_states", Q())
        self.pub_status = self.create_publisher(ArmStatus, "/arm/status", Q())
        # 状态变化才发布: 只在轮询拿到新样本时推遥测, 同一值不按 10 Hz 重复刷(保真); 1 s 兜底心跳判在线
        self._last_pub = {}
        self._last_pub_ts = {}
        self._jog_until = {}          # mid -> (deadline, seq)：速度点动看门狗
        self._last_motion = {}        # mid -> monotonic：最近一次运动命令时刻；限幅只在 2s 内才补 0x81
        # 使能闩锁: mid -> True/False; 缺省=未知(冷启动放行)。kind=4 后 False, kind=7 后 True。
        # 失能后拒绝 0x81/0xA2 等运动帧, 直到显式使能(2026-11-11 主动力事故补丁)。
        self._armed = {}
        self._disables = DisableTracker()
        self._disable_lock = threading.Lock()
        # 0x81 停止重发: 单帧可能被电机忽略(2026-11-11 #3 真机), controller 自己补发。
        self._stops = StopRepeater()
        self._stop_lock = threading.Lock()
        # 位置帧执行确认(2026-11-12 待办 #24): 驱动器偶发收下 0xA4 却不执行,
        # 控制器按 30 Hz 遥测确认, 超时且毫无进展就原样重发同一条位置帧。
        self._moves = MoveConfirm(max_resends=4)
        self._move_wake = {}          # mid -> (due, frame, tries)：0x81 唤醒后待补发的位置帧
        self._remote_queue = RemoteMotionQueue(max_age_s=self._remote_max_age)
        self._remote_lock = threading.Lock()
        self.sub_rx = self.create_subscription(CanFrame, "/arm/can/rx", self._on_rx, Q())
        # JointCmd 用互斥回调组串行处理：MultiThreadedExecutor 下若并发进入
        # _on_joint_cmd，stop 与 jog 可能乱序（表现为某台不响应/停不下来）。
        self._cmd_group = MutuallyExclusiveCallbackGroup()
        self.sub_cmd = self.create_subscription(
            JointCmd, "/arm/joint_cmd", self._on_joint_cmd, Q(), callback_group=self._cmd_group)
        # 外部映射控制设备(手柄/键鼠/Windows 界面)只走这条低频通道；
        # 运动类在 _tick_remote 的固定槽下发，安全类在 _on_remote_cmd 直通。
        self.sub_remote = self.create_subscription(
            JointCmd, self._remote_topic, self._on_remote_cmd, Q(), callback_group=self._cmd_group)
        self.pub_cmd_result = self.create_publisher(String, "/arm/cmd_result", Q())
        self.pub_tx = self.create_publisher(CanFrame, "/arm/can/tx", Q())

        if self.get_parameter("poll_enable").value:
            self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True)
            self._poll_thread.start()
        self.create_timer(1.0 / STATE_HZ, self._publish_states)
        self.create_timer(1.0 / STATUS_HZ, self._publish_status)
        self.create_timer(0.05, self._jog_watchdog, callback_group=self._cmd_group)
        self.create_timer(0.02, self._tick_disables, callback_group=self._cmd_group)
        self.create_timer(0.02, self._tick_stops, callback_group=self._cmd_group)
        self.create_timer(0.1, self._tick_moves, callback_group=self._cmd_group)
        self.create_timer(1.0 / self._remote_hz, self._tick_remote, callback_group=self._cmd_group)
        self.get_logger().info(
            f"遥控隔离: {self._remote_topic} 运动槽 {self._remote_hz:.0f}Hz, "
            f"过期 {self._remote_max_age * 1000:.0f}ms; /arm/joint_cmd 直通优先")
        _sched = str(self.get_parameter("schedule").value)
        if _sched == "interleaved":
            _n = max(len(self.motors), 1)
            _same = float(self.get_parameter("same_motor_gap_ms").value)
            self.get_logger().info(
                f"轮询周期 {self.get_parameter('poll_interval_ms').value}ms, 调度 interleaved, "
                f"同台下限 {_same:.2f}ms -> 全局 {max(float(self.get_parameter('poll_interval_ms').value) / 1000.0 / (_n * len(POLL_CMDS)), _same / 1000.0 / _n) * 1000:.2f}ms")
        else:
            self.get_logger().info(
                f"轮询周期 {self.get_parameter('poll_interval_ms').value}ms, "
                f"帧间隔 {_frame_interval(self.get_parameter('poll_interval_ms').value, len(self.motors), min_gap_ms=float(self.get_parameter('frame_gap_min_ms').value)):.1f}ms")

    def _poll_motors(self):
        """按 poll_order 配置排序；未列出的电机按档案顺序追加，不丢任何电机。"""
        raw = str(self.get_parameter("poll_order").value).strip()
        if not raw:
            return list(self.motors)
        order = []
        for part in raw.split(","):
            part = part.strip()
            if part.isdigit():
                order.append(int(part))
        if not order:
            return list(self.motors)
        rank = {mid: i for i, mid in enumerate(order)}
        base = len(order)
        return sorted(self.motors, key=lambda m: (rank.get(m["id"], base + m["id"]),))

    # ---------------- 轮询线程 ----------------
    def _poll_loop(self):
        period_ms = float(self.get_parameter("poll_interval_ms").value)
        schedule = str(self.get_parameter("schedule").value)
        same_gap_ms = float(self.get_parameter("same_motor_gap_ms").value)
        while not self._stop.is_set():
            if self._poll_paused:
                self._stop.wait(0.2)
                continue
            t0 = time.monotonic()
            if schedule == "interleaved":
                # 跨电机交错: 每条命令后隔 全局间隔, 同台间隔 = 全局 × 电机数
                n = max(len(self.motors), 1)
                # 均匀铺满整个周期: 全局间隔 = 周期/总帧数; 同台下限 same_motor_gap_ms 仍生效
                gap = max(period_ms / 1000.0 / (n * len(POLL_CMDS)),
                          same_gap_ms / 1000.0 / n)
                paused = False
                for cmd in POLL_CMDS:
                    if self._stop.is_set():
                        return
                    for m in self._poll_motors():
                        if self._poll_paused:
                            paused = True
                            break
                        self._send(m["id"], bytes([cmd, 0, 0, 0, 0, 0, 0, 0]), silent=True)
                        _sleep_gap(gap)
                    if paused:
                        break
            else:
                interval = _frame_interval(period_ms, len(self.motors),
                                           min_gap_ms=float(self.get_parameter("frame_gap_min_ms").value))
                for m in self._poll_motors():
                    if self._stop.is_set():
                        return
                    for cmd in POLL_CMDS:
                        if self._poll_paused:
                            break
                        self._send(m["id"], bytes([cmd, 0, 0, 0, 0, 0, 0, 0]), silent=True)
                        time.sleep(interval / 1000.0)
            el = time.monotonic() - t0
            if el < period_ms / 1000.0:
                self._stop.wait((period_ms / 1000.0) - el)

    def _jog_watchdog(self):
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

    def _hold_frame_for(self, mid: int) -> bytes | None:
        """V3 停止保持要补的 0xA4 保持帧；非 V3/角度未知/相位未开张 → None(只发 0x81)。

        2026-11-18 真机 #1: 0x81 只"停"不保持，手能推动；补 0xA4 到当前显示角才顶得住。
        目标角只用控制器已有反馈(views[mid].last_angle)，取不到就退回纯 0x81。
        """
        m = self._motor(mid)
        if m is None or m.get("proto") != "V3":
            return None
        v = self.views.get(int(mid))
        cur = v.last_angle if v is not None else None
        ready = self.tracks.of(int(mid)).lastEnc is not None
        hold, why = plan_hold_frame(m, cur, ready)
        if hold is None:
            self.get_logger().error(f"V3 保持帧未生成 #{m['name']}: {why}")
        return hold

    def _send_stop_and_repeat(self, mid: int):
        """立即发一帧 0x81，并登记 controller 侧重发(V3 重发改发位置保持帧)。"""
        hold = self._hold_frame_for(mid)
        with self._stop_lock:
            self._send(mid, pad8(bytes([0x81])))
            self._stops.start(mid, time.monotonic(), hold_frame=hold)

    def _begin_stop_repeat(self, mid: int, hold_frame: bytes | None = None):
        """stop 帧已经发出，只登记后续重发(V3 传保持帧 → 重发保持帧, 不再发 0x81)。"""
        with self._stop_lock:
            self._stops.start(mid, time.monotonic(), hold_frame=hold_frame)

    def _cancel_stop_repeat(self, mid: int):
        with self._stop_lock:
            self._stops.cancel(mid)

    def _tick_stops(self):
        """补发停止帧: 单帧可能被电机忽略，客户端重发不可依赖。

        V3 登记了位置保持帧时重发的是同一条 0xA4 保持帧而不是 0x81——再发 0x81 会把
        位置环打掉，锁定后又变成"停在哪算哪"，顶不住手扳。
        """
        with self._stop_lock:
            due = self._stops.tick(time.monotonic())
            plans = [(mid, self._stops.hold_of(mid)) for mid in due]
        for mid, hold in plans:
            try:
                self._send(mid, hold if hold is not None else pad8(bytes([0x81])))
            except Exception as exc:  # noqa: BLE001
                self.get_logger().error(f"STOP 重发 #{mid} 失败: {exc}")
            else:
                self.get_logger().warn(
                    f"STOP 重发 #{mid}: " + ("0xA4 位置保持帧" if hold is not None else "0x81"))

    def _tick_moves(self):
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
            m = self._motor(mid)
            name = m["name"] if m else f"#{mid}"
            try:
                self._send(mid, frame)
            except Exception as exc:  # noqa: BLE001
                self.get_logger().error(f"MOVE 唤醒后重发 #{name} 失败: {exc}")
            else:
                self.get_logger().warn(
                    f"MOVE 唤醒后重发 #{name}: 第 {tries} 次(0x81 之后补发位置帧)")

        for act, mid, tries, _seq, frame in self._moves.tick(now, angle_of):
            m = self._motor(mid)
            name = m["name"] if m else f"#{mid}"
            if act == "resend":
                try:
                    self._send(mid, pad8(bytes([0x81])))     # 唤醒: 停止保持让驱动复位到受控态
                except Exception as exc:  # noqa: BLE001
                    self.get_logger().error(f"MOVE 唤醒 #{name} 失败: {exc}")
                    continue
                self._move_wake[mid] = (now + 0.08, frame, tries)
            else:
                # 不写 _last_alarm：它会被状态发布带到界面并一直挂着，而这一台
                # 往往在下一条命令就恢复（实测 2 s 后又听使唤），挂着只会制造误报。
                self.get_logger().error(f"#{name} 位置帧唤醒 {tries} 轮仍无动作（等下一条命令重试）")

    def _tick_disables(self):
        """0x80 回显确认: 超时重发(≤3 次); 仍无回显则向界面报失败并置 last_alarm。"""
        with self._disable_lock:
            actions = self._disables.tick(time.monotonic())
        for act, mid, tries, seq in actions:
            m = self._motor(mid)
            name = m["name"] if m else f"#{mid}"
            if act == "retry":
                self._send(mid, bytes([0x80, 0, 0, 0, 0, 0, 0, 0]))
                self.get_logger().warn(
                    f"DISABLE #{name} 未回显，重发 {tries}/{self._disables.max_tries}")
            else:
                self._last_alarm = f"#{name} 失能未回显（已重发 {tries} 次）"
                self.get_logger().error(self._last_alarm)
                self._cmd_result(seq, mid, 4, False, f"失能未回显（已重发 {tries} 次）")

    def _send(self, mid: int, data: bytes, silent: bool = False):
        if not silent:
            self._tx_count += 1
        msg = CanFrame()
        msg.can_id = 0x140 + mid
        msg.dlc = len(data)
        for i, b in enumerate(data):
            msg.data[i] = b
        self.pub_tx.publish(msg)

    # ---------------- rx 回复 ----------------
    def _on_rx(self, msg):
        self._rx_count += 1
        cid = msg.can_id
        n = None
        if 0x140 <= cid <= 0x15F:
            n = cid - 0x140
        elif 0x240 <= cid <= 0x25F:
            n = cid - 0x240
        if not n:
            return
        m = self._motor(n)
        if m is None:
            return
        pr = arm_parse.parse_reply(m["proto"], cid, bytes(msg.data[:msg.dlc]), m)
        if pr is None:
            return
        if pr.get("cmd") == 0x80:
            # 失能回显: 与发出去的 0x80 对应(全零回显帧), 用于确认失能真的落地。
            with self._disable_lock:
                ack_seq = self._disables.on_echo(n)
            if ack_seq is not None:
                self.get_logger().info(f"DISABLE #{m['name']} 回显确认")
                self._cmd_result(ack_seq, n, 4, True, "失能回显确认")
        now = time.time()
        first = update_from_parse(m, self.views[n], pr, self.tracks, now)
        if first:
            # 越限新触发: 只读模式只报警不发 0x81(用户要求绝不写电机)
            if self._read_only:
                self._last_alarm = f"#{m['name']} 反馈{first}越限(只读模式, 未发停止帧)"
                self.get_logger().warn(self._last_alarm)
                return
            # 越限新触发: 只有 2s 内刚发过运动命令才补 0x81；失能/上电初始化时
            # 不能因反馈越限把 0x80 的电机重新施力（2026-11-11 主动力事故教训）。
            if self._armed.get(n) is False:
                self._last_alarm = f"#{m['name']} 反馈{first}越限(已失能, 未发 0x81)"
                self.get_logger().warn(self._last_alarm)
                return
            last = self._last_motion.get(n)
            if last is not None and time.monotonic() - last <= 2.0:
                self._send_stop_and_repeat(m["id"])
                self._last_alarm = f"#{m['name']} 反馈{first}越限, 已发 0x81 停止保持并重发"
            else:
                self._last_alarm = f"#{m['name']} 反馈{first}越限(无近期运动命令, 未发 0x81)"
            self.get_logger().warn(self._last_alarm)

    def _motor(self, mid: int):
        return next((x for x in self.motors if x["id"] == mid), None)

    # ---------------- JointCmd 命令通道(第 5 步: 意图→限幅校验→帧) ----------------
    def _cmd_result(self, seq: int, motor_id: int, kind: int, ok: bool, why: str):
        """controller 级最终结果：0x08 网关 ACK 之外，真正说明是否放行/落总线。"""
        body = {"seq": int(seq), "motor_id": int(motor_id), "kind": int(kind),
                "ok": bool(ok), "reason": str(why)}
        out = String()
        out.data = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        self.pub_cmd_result.publish(out)

    def _remote_enabled(self) -> bool:
        """算法控制独占时可关掉遥控运动；安全类(3/4/7)不受此开关影响。"""
        return bool(self.get_parameter("remote_motion_enabled").value)

    def _on_remote_cmd(self, msg: JointCmd):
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
        if not self._remote_enabled():
            self._cmd_result(seq, mid, kind, False, "算法控制中，遥控已禁用")
            return
        with self._remote_lock:
            old = self._remote_queue.put(msg)
        if old is not None and int(old.seq) != seq:
            self._cmd_result(int(old.seq), int(old.motor_id), int(old.kind), False,
                             "被更新的遥控指令取代")

    def _tick_remote(self):
        """固定低频槽: 每台只发最新一条；过期的丢弃并回报，避免延迟运动。"""
        with self._remote_lock:
            fresh, stale = self._remote_queue.pop_ready()
        for msg in stale:
            self._cmd_result(int(msg.seq), int(msg.motor_id), int(msg.kind), False,
                             "遥控指令过期（控制周期拥塞）")
        if not fresh:
            return
        if not self._remote_enabled():
            for msg in fresh:
                self._cmd_result(int(msg.seq), int(msg.motor_id), int(msg.kind), False,
                                 "算法控制中，遥控已禁用")
            return
        for msg in fresh:
            self._handle_joint_cmd(msg, source="remote")

    def _on_joint_cmd(self, msg: JointCmd):
        """高优先级通道(算法/原生): 直接处理，并取消尚未下发的遥控运动帧。"""
        with self._remote_lock:
            self._remote_queue.clear()
        self._handle_joint_cmd(msg, source="joint")

    def _handle_joint_cmd(self, msg: JointCmd, source: str = "joint"):
        mid, kind, seq = int(msg.motor_id), int(msg.kind), int(msg.seq)
        if self._read_only:
            why = "read_only=true"
            self.get_logger().warn(f"只读模式: 拒绝 JointCmd #{mid} kind={kind}")
            self._cmd_result(seq, mid, kind, False, why)
            return
        m = self._motor(mid)
        if m is None:
            why = "不在注册表"
            self.get_logger().warn(f"JointCmd 拒绝: #{mid} 不在注册表")
            self._cmd_result(seq, mid, kind, False, why)
            return
        v = self.views.get(int(msg.motor_id))
        cur_angle = v.last_angle if v and isinstance(v.last_angle, (int, float)) else None
        cur_spd = v.last_spd if v and isinstance(v.last_spd, (int, float)) else None
        if self.supervisor.mode == MODE_LOCKED and kind in (1, 2, 5, 6):
            why = "整臂 LOCKED，运动指令不放行"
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
            self._armed[mid] = False
            with self._disable_lock:
                old = self._disables.start(mid, seq, time.monotonic())
            if old is not None and old != seq:
                self._cmd_result(old, mid, 4, False, "被新的失能命令取代")
            self._send(mid, bytes([0x80, 0, 0, 0, 0, 0, 0, 0]))
            self.get_logger().info(f"DISABLE #{m['name']} 0x80 已发，等待回显")
            return
        if kind == 7:
            # 使能: 0x88 无回显; 若还有未完成的失能确认则取消, 防重发把电机重新失能。
            self._cancel_stop_repeat(mid)
            self._armed[mid] = True
            with self._disable_lock:
                old = self._disables.cancel(mid)
            if old is not None:
                self._cmd_result(old, mid, 4, False, "使能命令取消了未完成的失能")
            self._send(mid, bytes([0x88, 0, 0, 0, 0, 0, 0, 0]))
            self.get_logger().info(f"ENABLE #{m['name']} 0x88 已发(无回显)")
            self._cmd_result(seq, mid, kind, True, "使能")
            return
        if kind == 6:
            # 连续速度点动：与旧界面 0xA2 同语义；刷新只维持速度，松手由 kind=3 发 0x81。
            # 看门狗：350ms 没收到刷新就自动 0x81，防浏览器卡死/松手事件丢失后一直转。
            if cur_angle is None or not math.isfinite(float(cur_angle)):
                why = "角度未知，不能进入速度模式"
                self.get_logger().warn(f"JointCmd 拒绝 #{m['name']}: {why}")
                self._cmd_result(seq, mid, kind, False, why)
                return
            lim = m.get("limMaxSpd")
            # 未设注册表限速时的默认上限：2026-11-12 由 30 提到 50，
            # 与界面「基础 10°/s × 倍率 1–5 = 最高 50°/s」对齐，不再静默截断倍率。
            lim = float(lim) if isinstance(lim, (int, float)) and math.isfinite(float(lim)) and lim > 0 else 50.0
            spd = max(-lim, min(lim, float(msg.spd_dps)))
            if abs(spd) < 1e-6:
                why = "速度 0，应使用 STOP_HOLD(kind=3)"
                self.get_logger().warn(f"JointCmd 拒绝 #{m['name']}: {why}")
                self._cmd_result(seq, mid, kind, False, why)
                return
            # 越限锁定态把同向拦截余量从 1° 放大到 2°(与 monitor_limit 的回差一致),
            # 让控制器在报警未解除前更硬地拦住继续往限位里推；反向退出仍放行。
            lo, hi = m.get("limMinDeg"), m.get("limMaxDeg")
            margin = 2.0 if (v is not None and v.alarm.get("ang")) else 1.0
            if spd > 0 and isinstance(hi, (int, float)) and math.isfinite(float(hi)) and float(cur_angle) >= float(hi) - margin:
                why = f"已到上限 {hi}°，正向点动拦截"
                self.get_logger().warn(f"JointCmd 拒绝 #{m['name']}: {why}")
                self._cmd_result(seq, mid, kind, False, why)
                return
            if spd < 0 and isinstance(lo, (int, float)) and math.isfinite(float(lo)) and float(cur_angle) <= float(lo) + margin:
                why = f"已到下限 {lo}°，反向点动拦截"
                self.get_logger().warn(f"JointCmd 拒绝 #{m['name']}: {why}")
                self._cmd_result(seq, mid, kind, False, why)
                return
            rot = arm_angles.out2rot(spd, m)
            frame = arm_build.BUILD_V3["SPEED"](rot) if m["proto"] == "V3" else arm_build.BUILD_V44["SPEED"](50, rot)
            self._cancel_stop_repeat(mid)   # 新点动覆盖旧停止重发, 避免互相打架
            self._send(mid, frame)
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

        v3_ready = self.tracks.of(int(msg.motor_id)).lastEnc is not None if m["proto"] == "V3" else True
        ok, why, frame = plan_command(m, v.alarm if v else None, int(msg.kind),
                                      float(msg.deg), float(msg.spd_dps),
                                      cur_angle, cur_spd, v3_ready)
        if not ok:
            self._last_alarm = f"JointCmd 拦截 #{m['name']}: {why}"
            self.get_logger().warn(self._last_alarm)
            self._cmd_result(seq, mid, kind, False, why)
            return
        hold_frame = None
        if kind == 3:
            # 停止保持即恢复上力: 取消未完成的失能回显重发, 并清掉失能闩锁;
            # 界面不再提供「使能」按钮, 下一次运动由客户端先发 kind=3 或直接按停止保持。
            with self._disable_lock:
                old = self._disables.cancel(mid)
            if old is not None:
                self._cmd_result(old, mid, 4, False, "停止保持取消了未完成的失能")
            self._armed[mid] = True
            # V3 的 0x81 只停不保持(2026-11-18 真机 #1): 首帧 0x81 之后补一帧 0xA4
            # 到当前显示角顶住。角度未知时 hold_frame=None, 退回纯 0x81 并记错误。
            hold_frame, hold_why = plan_hold_frame(m, cur_angle, v3_ready)
            if hold_frame is None and m["proto"] == "V3":
                self.get_logger().error(f"V3 保持帧未生成 #{m['name']}: {hold_why}")
        self._send(mid, frame)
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
            # V3 有保持帧时: 80ms 后补第一帧 0xA4, 之后重发同一条保持帧(不再发 0x81)。
            self._begin_stop_repeat(mid, hold_frame)
        if kind in (1, 2, 5):
            self._last_motion[mid] = time.monotonic()
        self.get_logger().info(f"JointCmd #{m['name']} kind={kind}: {why}")
        self._cmd_result(seq, mid, kind, True, why)

    # ---------------- 发布 ----------------
    def _publish_states(self):
        now = time.time()
        for m in self.motors:
            v = self.views[m["id"]]
            st = MotorState()
            st.motor_id = m["id"]
            st.header.stamp = self.get_clock().now().to_msg()
            st.online = v.last_recv_ts is not None and (now - v.last_recv_ts) < OFFLINE_AFTER
            st.deg = v.last_angle if v.last_angle is not None else float("nan")
            st.vel_dps = v.last_spd if v.last_spd is not None else float("nan")
            st.current_a = v.last_iq if v.last_iq is not None else float("nan")
            st.angle_src = v.angle_src
            if not st.online:
                st.error = 1                      # 本台通信超时
            elif v.alarm["ang"] or v.alarm["spd"] or v.alarm["iq"]:
                st.error = 2                      # 越限报警
            key = (bool(st.online), _num_key(st.deg), _num_key(st.vel_dps), _num_key(st.current_a),
                   int(st.angle_src), int(st.error))
            prev = self._last_pub.get(m["id"])
            last_ts = self._last_pub_ts.get(m["id"], 0.0)
            if prev == key and (now - last_ts) < 1.0:
                continue                          # 值没变且未到兜底心跳
            self._last_pub[m["id"]] = key
            self._last_pub_ts[m["id"]] = now
            self.pub_state.publish(st)

    def _publish_status(self):
        now = time.time()
        online_ids = [m["id"] for m in self.motors
                      if self.views[m["id"]].last_recv_ts is not None
                      and (now - self.views[m["id"]].last_recv_ts) < OFFLINE_AFTER]
        ev = self.supervisor.on_poll(now, online_ids)
        if ev == "LOCKED":
            self._last_alarm = "全失联 ≥2s → 整臂 LOCKED, 需 SafetyReset 复位"
            self.get_logger().error(self._last_alarm)
        s = ArmStatus()
        s.header.stamp = self.get_clock().now().to_msg()
        s.mode = self.supervisor.mode
        s.lock_reason = self.supervisor.lock_reason
        s.online_ids = online_ids
        s.tx_frames = self._tx_count
        s.rx_frames = self._rx_count
        s.last_alarm = self._last_alarm
        self.pub_status.publish(s)

    # ---------------- 服务(注册表 CRUD / 扫描 / 设零) ----------------

    def _persist(self):
        """内存档案变更落盘(controller 为 Jetson 侧权威; 界面侧经二期 gateway 同步)"""
        try:
            self._reg_path.write_text(
                json.dumps(self.motors, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError as e:
            self.get_logger().error(f"档案落盘失败: {e}")

    def _ensure_view(self, mid: int):
        if mid not in self.views:
            self.views[mid] = MotorView(mid)

    @staticmethod
    def _entry_to_dict(e: RegistryEntry) -> dict:
        return {
            "id": int(e.id), "name": e.name, "proto": e.proto,
            "gear": e.gear, "dir": int(e.dir),
            "E0": None if e.e0_deg != e.e0_deg else float(e.e0_deg),
            "E0Date": e.e0_date or None,
            "E4": None if e.e4_deg != e.e4_deg else float(e.e4_deg),
            "limMinDeg": None if e.lim_min_deg != e.lim_min_deg else float(e.lim_min_deg),
            "limMaxDeg": None if e.lim_max_deg != e.lim_max_deg else float(e.lim_max_deg),
            "limMaxSpd": None if e.lim_max_spd != e.lim_max_spd else float(e.lim_max_spd),
            "limMaxIq": None if e.lim_max_iq != e.lim_max_iq else float(e.lim_max_iq),
            "defaultPosDeg": None if e.default_pos_deg != e.default_pos_deg else float(e.default_pos_deg),
            "note": e.note or "",
            "restDeg": None if e.rest_deg != e.rest_deg else float(e.rest_deg),
            "restDegDate": e.rest_deg_date or None,
            "turnDeg": None if e.turn_deg != e.turn_deg else float(e.turn_deg),
        }

    @staticmethod
    def _dict_to_entry(m: dict) -> RegistryEntry:
        e = RegistryEntry()
        e.id = int(m["id"])
        e.name = m.get("name", "")
        e.proto = m["proto"]
        e.gear = float(m.get("gear", 1))
        e.dir = int(m.get("dir", 1))
        e.e0_deg = NAN if m.get("E0") is None else float(m["E0"])
        e.e0_date = m.get("E0Date") or ""
        e.e4_deg = float(m.get("E4") or 0.0)
        e.lim_min_deg = NAN if m.get("limMinDeg") is None else float(m["limMinDeg"])
        e.lim_max_deg = NAN if m.get("limMaxDeg") is None else float(m["limMaxDeg"])
        e.lim_max_spd = NAN if m.get("limMaxSpd") is None else float(m["limMaxSpd"])
        e.lim_max_iq = NAN if m.get("limMaxIq") is None else float(m["limMaxIq"])
        e.default_pos_deg = NAN if m.get("defaultPosDeg") is None else float(m["defaultPosDeg"])
        e.note = m.get("note") or ""
        e.rest_deg = NAN if m.get("restDeg") is None else float(m["restDeg"])
        e.rest_deg_date = m.get("restDegDate") or ""
        e.turn_deg = NAN if m.get("turnDeg") is None else float(m["turnDeg"])
        return e

    def _on_get_registry(self, request, response):
        response.ok = True
        response.rev = self.store.rev
        response.entries = [self._dict_to_entry(m) for m in self.motors]
        return response

    def _on_set_registry(self, request, response):
        try:
            entry = self._entry_to_dict(request.entry)
            old = self.store.get(entry["id"])
            if old is not None:
                # 空值表示“本次不改这一项”：设置页只更新名称/协议/减速比/方向时，
                # 不得用界面缓存里的旧 E0/E4/限位/默认位置覆盖控制器已标定的值。
                for k in ("E0", "E4", "limMinDeg", "limMaxDeg", "limMaxSpd",
                          "limMaxIq", "defaultPosDeg", "restDeg", "turnDeg"):
                    if entry.get(k) is None and old.get(k) is not None:
                        entry[k] = old[k]
                for k in ("E0Date", "restDegDate", "note"):
                    if not entry.get(k) and old.get(k):
                        entry[k] = old[k]
            m = self.store.upsert(entry)
            self._ensure_view(m["id"])
            self._persist()
            response.ok = True
            response.msg = f"#{m['id']} 已写入(rev {self.store.rev})"
        except ValueError as e:
            response.ok = False
            response.msg = str(e)
        return response

    def _on_remove_entry(self, request, response):
        mid = int(request.motor_id)
        if self.store.remove(mid):
            self.views.pop(mid, None)
            self._persist()
            response.ok = True
            response.msg = f"#{mid} 配置已删除(电机本身不受影响)"
        else:
            response.ok = False
            response.msg = f"#{mid} 不在注册表中"
        return response

    def _on_set_limits(self, request, response):
        try:
            self.store.set_limits(int(request.motor_id),
                                  None if request.lim_min_deg != request.lim_min_deg else request.lim_min_deg,
                                  None if request.lim_max_deg != request.lim_max_deg else request.lim_max_deg,
                                  None if request.lim_max_spd != request.lim_max_spd else request.lim_max_spd,
                                  None if request.lim_max_iq != request.lim_max_iq else request.lim_max_iq)
            self._persist()
            response.ok = True
            response.msg = f"#{request.motor_id} 限幅已更新(rev {self.store.rev})"
        except ValueError as e:
            response.ok = False
            response.msg = str(e)
        return response

    def _on_scan(self, request, response):
        """逐个 id 发 0x9A 探测(只读)。间隔 40ms(契约踩坑结论: 总线突发防损坏节奏)。"""
        online, diag = [], []
        start = max(1, int(request.start_id))
        end = min(32, int(request.end_id))
        for mid in range(start, end + 1):
            self._send(mid, bytes([0x9A, 0, 0, 0, 0, 0, 0, 0]), silent=True)
            time.sleep(0.04)
            time.sleep(0.03)   # 回复窗口
            now = time.time()
            v = self.views.get(mid)
            if v is not None and v.last_recv_ts is not None and (now - v.last_recv_ts) < OFFLINE_AFTER:
                online.append(mid)
                diag.append(f"#{mid} 在线")
            else:
                diag.append(f"#{mid} 无应答")
        response.ok = True
        response.online_ids = online
        response.diag = " | ".join(diag)
        return response

    def _on_set_calib(self, request, response):
        """界面的零点/偏移标定：只改 registry 显示坐标，不重写电机内部零位。

        用户 2026-11-12 明确：上电姿态不是零点，零点只能由用户在界面上显式定义。
        因此这里不做 0x64/0x76，也不动电机；V4 调 E4、V3 调 E0，并把限位、
        上电参考位、默认位置一起平移，保持同一物理行程。结果可回滚、可复核。
        """
        mid = int(request.motor_id)
        m = self._motor(mid)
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
        """设零(契约注释踩坑全集): V3 记 E0 档案(0x92 到位才记, 防记错圈);
        V4 三步 0x80→500ms→0x64→1000ms→0x76→10s 等复位; 期间暂停轮询独占总线。
        服务在 MultiThreadedExecutor 线程内, sleep 不阻塞状态发布。"""
        mid = int(request.motor_id)
        m = self._motor(mid)
        if m is None:
            response.ok = False
            response.msg = f"#{mid} 不在注册表中"
            return response
        v = self.views.get(mid)
        if v is None or not isinstance(v.last_angle, (int, float)):
            response.ok = False
            response.msg = "尚未收到该电机角度反馈, 请稍候再操作"
            return response
        was_paused = self._poll_paused
        self._poll_paused = True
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
                v.last_angle = 0.0
                response.ok = True
                response.msg = f"V3 零点已标定: 当前位置=0°, E0={e0}°(档案)"
                response.new_e0 = e0
                response.new_e4 = NAN
                return response
            # V4 三步(节奏 500/1000/10000ms 为 2026-08-26 实测二次修复值)
            self.get_logger().info(f"设零 #{m['name']} 1/3 失能(0x80)")
            self._send(mid, bytes([0x80, 0, 0, 0, 0, 0, 0, 0]))
            self._armed[mid] = False
            with self._disable_lock:
                self._disables.cancel(mid)
            time.sleep(0.5)
            self.get_logger().info("设零 2/3 写零点(0x64)")
            self._send(mid, bytes([0x64, 0, 0, 0, 0, 0, 0, 0]))
            time.sleep(1.0)
            self.get_logger().info("设零 3/3 复位(0x76), 电机约 10 秒不响应属正常")
            self._send(mid, bytes([0x76, 0, 0, 0, 0, 0, 0, 0]))
            time.sleep(10.0)
            m["E4"] = 0.0
            m["E0"] = None
            self._persist()
            v.last_angle = 0.0
            v.angle_src = SRC_92
            response.ok = True
            response.msg = "V4 零点已写入固件: 归零并保持=成功; 回到原值=失败请重试"
            response.new_e0 = NAN
            response.new_e4 = 0.0
            return response
        finally:
            if not was_paused:
                self._poll_paused = False

    # ---- SafetyReset 服务(人工复位全局锁) ----
    def _on_safety_reset(self, request, response):
        ok, msg = self.supervisor.reset(self._online_ids_now())
        response.ok = ok
        response.msg = msg
        if ok:
            self.get_logger().info(f"SafetyReset: {msg}")
        else:
            self.get_logger().warn(f"SafetyReset 拒绝: {msg}")
        return response

    def _online_ids_now(self):
        now = time.time()
        return [m["id"] for m in self.motors
                if self.views[m["id"]].last_recv_ts is not None
                and (now - self.views[m["id"]].last_recv_ts) < OFFLINE_AFTER]

    def destroy_node(self):
        self._stop.set()
        super().destroy_node()


def main(args=None):
    rclpy.init(args=args)
    node = ArmControllerNode()
    executor = MultiThreadedExecutor()   # 服务回调(设零等长流程 sleep)与 timer 互不阻塞
    executor.add_node(node)
    try:
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        executor.shutdown()
        node.destroy_node()
        if rclpy.ok():          # 防重复 shutdown 报错(KeyboardInterrupt 路径怪癖)
            rclpy.shutdown()


if __name__ == "__main__":
    main()
