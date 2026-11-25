"""tcp_gateway 主节点(v1 帧透传) —— Windows 界面(现 exe 零改动) ↔ Jetson 总线

仿 ESP32 v2.1.3 TCP 协议(帧协议细节见 frames.py, 客户端 = 界面 wifi_can_client.py 原样可用):
  - 监听 8888(TCP), 兼容帧封装/批帧协商(0x0A13→回 BATCH)/命令响应
  - 0x04 CAN_SEND → 发布 /arm/can/tx(can_bridge 发上总线)
  - 0x07 JOINT_CMD → 发布 /arm/remote_cmd(外部映射低频通道; controller 做限幅/在线/急停安全链; 默认关闭)
  - 订阅 /arm/can/rx → 按客户端协商状态推 0x03 单帧 / 0x05 批帧
  - timestamp_ms = 进程单调时钟(ESP32 开机计时语义的替代)
  - 单主纪律(v1): 界面是总线主(它自己轮询/安全链), controller 不启动或 poll_enable:=false
  - 界面"无线"通道填 Jetson IP 即连(协议同 ESP32, 端口同 8888)

QoS 与 can_bridge/arm_controller 一致(KEEP_LAST reliable)。
"""
import json
import math
import os
import socket
import threading
import time

import rclpy
from rclpy.node import Node
from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy

from sensor_msgs.msg import Imu
from std_msgs.msg import String

from arm_interfaces.msg import ArmStatus, CanFrame, JointCmd, MotorState, RegistryEntry
from arm_interfaces.srv import (GetRegistry, RecordControl, RemoveRegistryEntry, SafetyReset,
                                Scan, SetCalib, SetLimits, SetRegistry)

from .frames import (CMD_ENABLE_BATCH, CMD_QUERY_CAN, CMD_QUERY_IP, CMD_QUERY_RTC,
                     CMD_SET_CAN_RATE, CMD_TELEMETRY, FRAME_CAN_PUSH, FRAME_CAN_SEND,
                     FRAME_CMD_ACK, FRAME_CMD_RESP, FRAME_CMD_REQ, FRAME_JOINT_CMD, FRAME_RECORD_CMD,
                     FRAME_REST_FIX,
                     FRAME_SAFETY_RESET,
                     FRAME_SCAN, FRAME_SET_CALIB, FRAME_SET_LIMITS, FRAME_SET_REGISTRY,
                     FRAME_TELEMETRY, decode_can_send, decode_frame, decode_joint_cmd,
                     decode_rest_fix,
                     decode_safety_reset,
                     decode_scan, decode_set_calib, decode_set_limits, decode_set_registry,
                     encode_batch_push, encode_frame,
                     encode_single_push, encode_telemetry,
                     quat_to_euler_deg)

from .restcheck import rest_check

Q = lambda: QoSProfile(depth=100, history=HistoryPolicy.KEEP_LAST,
                       reliability=ReliabilityPolicy.RELIABLE)

LISTEN_PORT = 8888
_T0 = time.monotonic()


def _ts_ms() -> int:
    return int((time.monotonic() - _T0) * 1000) & 0xFFFFFFFF


def _num(x: float):
    """NaN/inf → None: JSON 标准不允许 NaN, 前端 JSON.parse 会整帧失败。"""
    x = float(x)
    return x if x == x and abs(x) != float("inf") else None


def _round(x: float, nd: int = 3):
    """遥测用浮点：定点小数；NaN/inf → None（同 _num 的理由）。"""
    x = float(x)
    return round(x, nd) if x == x and abs(x) != float("inf") else None


def _parse_pairs(text) -> dict[str, str]:
    """把 'role=topic,role=topic' 解析成 dict；IMU 话题映射写在 ROS 参数里，不写死。"""
    out: dict[str, str] = {}
    for item in str(text or "").split(","):
        if "=" not in item:
            continue
        role, topic = item.split("=", 1)
        role, topic = role.strip(), topic.strip()
        if role and topic:
            out[role] = topic
    return out


class GatewayNode(Node):
    def __init__(self):
        super().__init__("tcp_gateway")
        self.declare_parameter("listen_port", LISTEN_PORT)
        # 只读遥测模式: false 时丢弃一切 0x04 CAN 发送(连"误发"也不上总线)
        self.declare_parameter("allow_can_send", True)
        self._allow_can_send = bool(self.get_parameter("allow_can_send").value)
        # 语义关节指令: 默认关闭; 打开后 0x07 JSON 转外部遥控通道, 由 controller 统一做安全链。
        # 外部映射(键鼠/手柄/Windows 界面)只走 /arm/remote_cmd; /arm/joint_cmd 保留给算法/高优先级。
        self.declare_parameter("allow_joint_cmd", False)
        self._allow_joint_cmd = bool(self.get_parameter("allow_joint_cmd").value)
        self.declare_parameter("remote_topic", "/arm/remote_cmd")
        self._remote_topic = str(self.get_parameter("remote_topic").value)
        self.pub_tx = self.create_publisher(CanFrame, "/arm/can/tx", Q())
        self.pub_joint = self.create_publisher(JointCmd, self._remote_topic, Q())
        # 软限幅写入走 controller 的 /set_limits 服务（写 registry，不碰电机）
        self.cli_set_limits = self.create_client(SetLimits, "/set_limits")
        # 零点/偏移标定走 controller 的 /set_calib（只写 registry，不写 ROM）
        self.cli_set_calib = self.create_client(SetCalib, "/set_calib")
        # 电机档案增改/删除与只读扫描走 controller 服务；只写配置，不发运动
        self.cli_set_registry = self.create_client(SetRegistry, "/set_registry")
        self.cli_remove_registry = self.create_client(RemoveRegistryEntry,
                                                       "/remove_registry_entry")
        self.cli_scan = self.create_client(Scan, "/scan")
        # 整臂锁定复位走 controller 的 /safety_reset（SOP 软件最后一步）：
        # 只清软件锁，要求曾在线电机全部重新在线；不发运动、不碰电机。
        # ⚠ 服务名是 /safety_reset，不是 /arm/safety_reset：controller 用相对名
        #   create_service("safety_reset")，节点命名空间是 /，实际落在根命名空间。
        #   /arm/safety_reset 只是 gamepad_node 那边的客户端名字，没有服务器。
        self.cli_safety_reset = self.create_client(SafetyReset, "/safety_reset")
        # 上电参考位（丢圈）核对/修正：读全表档案 + 写回 E4。只读写档案，不发运动。
        self.cli_get_registry = self.create_client(GetRegistry, "/get_registry")
        self.sub_rx = self.create_subscription(CanFrame, "/arm/can/rx", self._on_rx, Q())
        # 遥测: 处理好的电机状态/臂状态(订阅后才推, 只读, 不参与 CAN 发送)
        self.sub_state = self.create_subscription(MotorState, "/arm/motor_states", self._on_motor_state, Q())
        self.sub_arm = self.create_subscription(ArmStatus, "/arm/status", self._on_arm_status, Q())
        self.sub_cmd_result = self.create_subscription(String, "/arm/cmd_result", self._on_cmd_result, Q())
        # 手柄事件(操作日志): Jetson 侧 gamepad_node 发布, 界面日志页直接显示
        self.sub_gamepad = self.create_subscription(String, "/arm/gamepad_event", self._on_gamepad_event, Q())
        self.sub_gamepad_raw = self.create_subscription(String, "/arm/gamepad_raw", self._on_gamepad_raw, Q())
        # 写路径流水账（tx_ok/tx_fail/停发失败原因）：只给人看，原样转成 write_stats 遥测，
        # 方便部署后从浏览器/桥日志判"这一帧到底发没发"（新栈最容易误判的地方）。
        self.sub_write_stats = self.create_subscription(String, "/arm/write_stats",
                                                       self._on_write_stats, Q())
        # ---- IMU 外设监控(三期, 只读) ----
        # IMU 域已在 /imu/<role>/data_raw 以 200 Hz 发布 sensor_msgs/Imu(板上 1 kHz 采集/记录)，
        # 这里只抽帧转发成 0x06 遥测；显示频率与设备速率解耦，绝不反向压设备速率。
        self.declare_parameter("imu_enable", True)
        self.declare_parameter("imu_rate_hz", 50.0)
        self.declare_parameter("imu_stale_s", 1.0)
        self.declare_parameter("imu_topics", "base=/imu/base/data_raw,muzzle=/imu/muzzle/data_raw")
        self.declare_parameter("imu_status_topics", "base=/imu/base/status,muzzle=/imu/muzzle/status")
        self._imu_enable = bool(self.get_parameter("imu_enable").value)
        self._imu_rate = max(1.0, min(200.0, float(self.get_parameter("imu_rate_hz").value)))
        self._imu_stale = max(0.1, float(self.get_parameter("imu_stale_s").value))
        self._imu_latest: dict[str, dict] = {}
        self._imu_status: dict[str, dict] = {}
        self._imu_lock = threading.Lock()
        if self._imu_enable:
            for role, topic in _parse_pairs(self.get_parameter("imu_topics").value).items():
                self.create_subscription(Imu, topic, lambda msg, r=role: self._on_imu(r, msg), Q())
            for role, topic in _parse_pairs(self.get_parameter("imu_status_topics").value).items():
                self.create_subscription(String, topic, lambda msg, r=role: self._on_imu_status(r, msg), Q())
            self.create_timer(1.0 / self._imu_rate, self._flush_imu)
            self.get_logger().info(f"IMU 遥测: {self._imu_rate:.0f} Hz 抽帧（设备仍 1 kHz 采集）")
        # ---- IMU 录制控制(0x09, 只写文件, 不碰运动链) ----
        # 直接和 imu_daemon 的 Unix socket 说话；imu_ctl 不在 PATH，也不希望启子进程。
        self.declare_parameter("imu_ctl_socket", "~/.local/share/imu/ctl.sock")
        self._imu_ctl_socket = os.path.expanduser(str(self.get_parameter("imu_ctl_socket").value))
        # 2026-11-24 录制框架：开关交给 arm_communication 的 record_control 服务（电机+IMU 同会话），
        # 会话目录也从这里扫（~ 展开由 arm_communication 负责，这里只读）。
        self.declare_parameter("session_root", "~/arm_sessions")
        self._session_root = os.path.expanduser(str(self.get_parameter("session_root").value))
        self.cli_record = self.create_client(RecordControl, "record_control")
        self._record_lock = threading.Lock()
        self._record_sessions: list[dict] = []
        self._record_last: dict = {}
        self._record_last_error = ""
        self._record_last_sessions = 0.0
        self._record_thread = threading.Thread(target=self._record_loop, daemon=True)
        self._rx_frames: list[tuple[int, bool, int, bytes]] = []
        self._rx_lock = threading.Lock()
        self._tcp_clients: set[socket.socket] = set()
        # 同一客户端连接会被遥测线程和命令线程同时 sendall；不加锁时帧会交错，
        # 桥端会看到半帧/错帧，表现为 ACK 变慢、命令偶发丢失（2026-11-11 实测）。
        self._send_lock = threading.Lock()
        # ⚠️ socket 是 C 扩展类型不可动态加属性(conn._batch 曾 AttributeError)——批帧标志按 fileno 存表
        self._batch_flags: dict[int, bool] = {}
        self._telemetry_flags: dict[int, bool] = {}
        self._last_motor: dict[int, MotorState] = {}
        self._last_arm: ArmStatus | None = None
        self._stop = threading.Event()
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        port = int(self.get_parameter("listen_port").value)
        # hello 里要告诉浏览器"我在哪个地址"，否则界面拿不到 REAL.jetsonHost，
        # 直连 Jetson 8899（掉电确认门/急停同步/输入映射/IMU 会话）整条断掉。
        self._listen_port = port
        self._server.bind(("0.0.0.0", port))
        self._server.listen(4)
        self._server.settimeout(1.0)
        threading.Thread(target=self._accept_loop, daemon=True).start()
        self._record_thread.start()
        self.get_logger().info(f"TCP 监听 0.0.0.0:{port} (ESP32 v2.1.3 协议兼容, 界面连 Jetson IP 即可)")
        self.create_timer(0.05, self._flush_rx)     # 20Hz 批帧推送窗

    # ---------------- 遥测(只读) ----------------
    def _on_motor_state(self, msg: MotorState):
        """单台状态到达即推(不攒批), 让界面拿到的是 Jetson 的实时样本。"""
        self._last_motor[int(msg.motor_id)] = msg
        stamp = msg.header.stamp
        obj = {"type": "motor", "t": stamp.sec * 1_000_000_000 + stamp.nanosec,
               "id": int(msg.motor_id), "online": bool(msg.online),
               "deg": _num(msg.deg), "vel": _num(msg.vel_dps), "cur": _num(msg.current_a),
               "src": int(msg.angle_src), "err": int(msg.error)}
        self._broadcast_telemetry(obj)

    def _on_arm_status(self, msg: ArmStatus):
        self._last_arm = msg
        stamp = msg.header.stamp
        self._broadcast_telemetry({
            "type": "status", "t": stamp.sec * 1_000_000_000 + stamp.nanosec,
            "mode": int(msg.mode), "lock_reason": int(msg.lock_reason),
            "online_ids": [int(x) for x in msg.online_ids],
            "tx": int(msg.tx_frames), "rx": int(msg.rx_frames),
            "alarm": str(msg.last_alarm)})

    def _on_cmd_result(self, msg: String):
        """controller 级最终结果：是否真正放行并落总线，与 0x08 网关 ACK 区分。"""
        try:
            obj = json.loads(msg.data)
        except (TypeError, ValueError):
            return
        if not isinstance(obj, dict):
            return
        obj = dict(obj)
        obj["type"] = "cmd_result"
        self._broadcast_telemetry(obj)

    def _on_write_stats(self, msg: String):
        """写路径流水账是**人读文本**（不是 JSON）：原样转发，不在网关里二次解析。"""
        text = str(msg.data or "")
        # /arm/write_stats 是整份 JSON（含 per_motor/recent_fail），4 台时约 2–4 KB；
        # 0x06 遥测整帧上限 MAX_FRAME=4096，截到 3000 字节给帧头与 UTF-8 留余量。
        if len(text) > 3000:
            text = text[:3000] + " …(截断)"
        self._broadcast_telemetry({"type": "write_stats",
                                   "t": time.time_ns(), "text": text})

    def _on_gamepad_event(self, msg: String):
        """手柄操作事件: 只读日志, 不参与 CAN 发送。"""
        try:
            obj = json.loads(msg.data)
        except (TypeError, ValueError):
            return
        if not isinstance(obj, dict):
            return
        obj = dict(obj)
        obj["type"] = "gamepad"
        self.get_logger().info(f"手柄事件: {obj.get('text', '')}")
        self._broadcast_telemetry(obj)

    def _on_gamepad_raw(self, msg: String):
        """手柄原始按键/轴：给界面做“按键绑定”捕获，不写日志。"""
        try:
            obj = json.loads(msg.data)
        except (TypeError, ValueError):
            return
        if not isinstance(obj, dict):
            return
        obj = dict(obj)
        obj["type"] = "gamepad_raw"
        self._broadcast_telemetry(obj)

    # ---------------- IMU 遥测(只读) ----------------
    def _on_imu(self, role: str, msg: Imu):
        """缓存最新一帧；由 _flush_imu 按显示频率抽帧。只读，不改设备/记录速率。"""
        stamp = msg.header.stamp
        d = {
            "t_ns": int(stamp.sec) * 1_000_000_000 + int(stamp.nanosec),
            "q": (float(msg.orientation.w), float(msg.orientation.x),
                  float(msg.orientation.y), float(msg.orientation.z)),
            "g": (float(msg.angular_velocity.x), float(msg.angular_velocity.y),
                  float(msg.angular_velocity.z)),
            "a": (float(msg.linear_acceleration.x), float(msg.linear_acceleration.y),
                  float(msg.linear_acceleration.z)),
            "rx": time.monotonic(),
        }
        with self._imu_lock:
            self._imu_latest[role] = d

    def _on_imu_status(self, role: str, msg: String):
        """IMU 低频状态 JSON(温度/质量位/uuid)；解析失败只丢这一条。"""
        try:
            obj = json.loads(msg.data)
        except (TypeError, ValueError):
            return
        if not isinstance(obj, dict):
            return
        obj = dict(obj)
        obj["rx"] = time.monotonic()
        with self._imu_lock:
            self._imu_status[role] = obj

    def _imu_objects(self) -> list[dict]:
        """最近一帧 → 0x06 遥测对象；超过 imu_stale_s 未更新的角色跳过。"""
        now = time.monotonic()
        with self._imu_lock:
            items = list(self._imu_latest.items())
            status = dict(self._imu_status)
        out = []
        for role, d in items:
            if now - d["rx"] > self._imu_stale:
                continue
            q = d["q"]
            e = quat_to_euler_deg(q)
            g, a = d["g"], d["a"]
            obj = {
                "type": "imu", "role": role, "t": d["t_ns"],
                "quat": [_round(q[0], 6), _round(q[1], 6), _round(q[2], 6), _round(q[3], 6)],
                "gyro": [_round(math.degrees(g[0]), 3), _round(math.degrees(g[1]), 3),
                         _round(math.degrees(g[2]), 3)],
                "acc": [_round(a[0] / 9.80665, 4), _round(a[1] / 9.80665, 4),
                        _round(a[2] / 9.80665, 4)],
                "euler": [_round(e[0], 3), _round(e[1], 3), _round(e[2], 3)],
            }
            st = status.get(role)
            if st:
                for k in ("temp", "status", "acc_sat", "gyr_sat", "static",
                          "utc_unsync", "sout_pulse", "uuid", "rate_hz", "t_rx_ns"):
                    if st.get(k) is not None:
                        obj[k] = st[k]
            out.append(obj)
        return out

    def _flush_imu(self):
        if not any(self._telemetry_flags.values()):
            return
        for obj in self._imu_objects():
            self._broadcast_telemetry(obj)

    # ---------------- 录制控制(0x09)：统一走 arm_communication ----------------
    def _node_record(self, op: str, tag: str = "", channels: str = "",
                     timeout: float = 3.0) -> dict:
        """调 record_control 服务；失败返回 {ok:false,error}，绝不抛到客户端线程。"""
        if not self.cli_record.service_is_ready():
            return {"ok": False, "error": "arm_communication 的 record_control 服务未就绪"}
        req = RecordControl.Request()
        req.op = op
        req.tag = tag
        req.channels = channels
        fut = self.cli_record.call_async(req)
        deadline = time.monotonic() + timeout
        while not fut.done() and time.monotonic() < deadline:
            time.sleep(0.01)
        if not fut.done():
            return {"ok": False, "error": "record_control 超时（%s）" % op}
        try:
            res = fut.result()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        try:
            data = json.loads(res.data or "{}")
        except (TypeError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {"value": data}
        data["ok"] = bool(res.ok)
        if res.message:
            data["error"] = res.message
        return data

    def _scan_sessions(self, limit: int = 8) -> list[dict]:
        """扫 ~/arm_sessions：只认真正落过盘的会话（有 channels.json 或 session.json）。

        只取最近 8 个、且不带绝对路径/参数明细：遥测帧硬上限 MAX_FRAME=4096，
        会话一多会把 record 帧撑爆（2026-11-24 实测 "telemetry payload too large"；
        2026-11-25 把它提到 12 后立即复现：网关日志刷 "遥测帧超长已丢弃: type=record"，
        桥一个会话都收不到）。要更多只能走 HTTP 或分页，不要调大这个数。
        """
        root = self._session_root
        out: list[dict] = []
        try:
            names = os.listdir(root)
        except OSError:
            return out
        for name in names:
            if name.startswith("_") or name.startswith("."):
                continue
            path = os.path.join(root, name)
            if not os.path.isdir(path):
                continue
            has_ch = os.path.isfile(os.path.join(path, "channels.json"))
            has_sess = os.path.isfile(os.path.join(path, "session.json"))
            if not (has_ch or has_sess):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            size = 0
            for dp, _dn, fn in os.walk(path):
                for fname in fn:
                    try:
                        size += os.path.getsize(os.path.join(dp, fname))
                    except OSError:
                        pass
            # 2026-11-25 用户定：排序键用**数据文件**的 mtime，不用目录 mtime、更不用目录名。
            # 目录名里的时间是 Jetson 墙钟，AP 无外网时整段停在 1970；目录 mtime 会被
            # 「导出」改掉（导出会新建 export/ 子目录，父目录 mtime 变成导出时刻）。
            # motors.bin 只在录制时写，导出/下载都不碰，是唯一稳定的「这次录完的时刻」。
            try:
                stamp = os.path.getmtime(os.path.join(path, "motors.bin"))
            except OSError:
                stamp = st.st_mtime
            rec = {"name": name, "size": size, "created": stamp,
                   "keep": os.path.isfile(os.path.join(path, ".keep")),
                   "state": "recording", "frames": 0, "streams": []}
            if has_ch:
                rec["state"] = "closed"
            try:
                with open(os.path.join(path, "session.json"), encoding="utf-8") as fh:
                    sess = json.load(fh)
                # 旧会话没有 channels.json：session.json 的 ended_ns 才是「已收尾」的证据
                if not has_ch and sess.get("ended_ns"):
                    rec["state"] = "closed"
                counts = sess.get("counts") or {}
                rec["frames"] = int(counts.get("rx", 0)) + int(counts.get("tx", 0))
                if sess.get("started_ns"):
                    rec["started_ns"] = int(sess["started_ns"])
                if sess.get("duration_s") is not None:
                    rec["duration_s"] = float(sess["duration_s"])
                if sess.get("tag"):
                    rec["tag"] = str(sess["tag"])
            except (OSError, ValueError):
                pass
            if has_ch:
                try:
                    with open(os.path.join(path, "channels.json"), encoding="utf-8") as fh:
                        ch = json.load(fh)
                    rec["streams"] = [{"kind": s.get("kind"), "id": s.get("id")}
                                      for s in ch.get("streams") or []]
                except (OSError, ValueError):
                    pass
            if rec["state"] != "closed":
                # 重启/拔电/进程被杀留下的残骸：既没 channels.json 也没 ended_ns，
                # 但目录里最新文件已经 5 分钟没写过 —— 当作已停，界面别再显示「录制中」。
                # 真在录时 motors.bin 每秒都在写，不可能满足这一条。
                newest = 0.0
                for dp, _dns, fns in os.walk(path):
                    for fn in fns:
                        if fn.startswith("."):
                            continue
                        try:
                            newest = max(newest, os.path.getmtime(os.path.join(dp, fn)))
                        except OSError:
                            pass
                if newest and (time.time() - newest) > 300:
                    rec["state"] = "closed"
            out.append(rec)
        # 2026-11-25 用户定：按数据文件 mtime 倒序（最新在前），**不按目录名**。
        # 按名字排在 AP 场景下必然失效：Jetson 无外网、时钟停在 1970，新录的会话
        # 名字字典序最小，全被 limit 截掉（当天实测 10 个下午会话在界面上一个都看不到）。
        out.sort(key=lambda r: r.get("created") or 0.0, reverse=True)
        return out[:limit]

    # ---------------- IMU 录制控制(0x09) ----------------
    def _imu_ctl(self, cmd: str, timeout: float = 1.0, **kwargs) -> dict:
        """直接和 imu_daemon 的 ctl.sock 说话。失败返回 {ok:false,error}，绝不抛到客户端线程。"""
        req = {"cmd": cmd}
        req.update(kwargs)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(self._imu_ctl_socket)
            s.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > 2 * 1024 * 1024:
                    raise ValueError("ctl 应答过大")
            if not buf.endswith(b"\n"):
                raise ValueError("ctl 应答未以换行结束")
            resp = json.loads(buf.decode("utf-8"))
            return resp if isinstance(resp, dict) else {"ok": False, "error": "ctl 应答不是对象"}
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": f"imu_daemon 控制口不可用: {exc}"}
        finally:
            try:
                s.close()
            except OSError:
                pass

    def _refresh_record(self, force_sessions: bool = False) -> None:
        if not self._record_lock.acquire(blocking=False):
            return
        try:
            st = self._node_record("status", timeout=1.5)
            now = time.monotonic()
            if not st.get("ok"):
                err = str(st.get("error") or "未连接")
                if err != self._record_last_error:
                    self._record_last_error = err
                    self.get_logger().warn("录制状态不可用: " + err)
                obj = {"type": "record", "ok": False, "error": err,
                       "recording": False, "tag": "", "dir": "",
                       "usage_bytes": 0, "quota_gb": 5,
                       "sessions": list(self._record_sessions)}
            else:
                self._record_last_error = ""
                if force_sessions or not self._record_sessions or (now - self._record_last_sessions) > 5.0:
                    try:
                        self._record_sessions = self._scan_sessions()
                    except Exception as exc:  # noqa: BLE001 会话扫描失败不影响遥测
                        self.get_logger().warn("会话列表扫描失败: %s" % exc)
                    self._record_last_sessions = now
                usage = sum(int(s.get("size") or 0) for s in self._record_sessions)
                d = str(st.get("dir") or "")
                obj = {
                    "type": "record", "ok": True,
                    "recording": bool(st.get("recording")),
                    "tag": os.path.basename(d) if d else "",
                    "dir": d,
                    "started_utc": "",
                    "usage_bytes": int(usage),
                    "quota_gb": 5,
                    "counts": st.get("counts") or {},
                    "motors": st.get("motors"),
                    "sessions": list(self._record_sessions),
                }
            self._record_last = obj
            self._broadcast_telemetry(obj)
        finally:
            self._record_lock.release();

    def _record_loop(self) -> None:
        # 先给缓存一个值，再每秒刷新；daemon 没起时也只是 record.ok=false，不影响电机遥测。
        while not self._stop.is_set():
            try:
                self._refresh_record()
            except Exception as exc:  # noqa: BLE001 控制面异常不能拖垮网关
                self.get_logger().warn(f"录制状态刷新异常: {exc}")
            self._stop.wait(1.0)

    def _record_ack(self, conn: socket.socket, resp: dict) -> None:
        body = json.dumps(resp, ensure_ascii=False, separators=(",", ":")).encode()
        try:
            self._send(conn, encode_frame(FRAME_CMD_ACK, body))
        except OSError:
            pass

    def _handle_record(self, conn: socket.socket, payload: bytes) -> None:
        try:
            req = json.loads(payload.decode("utf-8"))
            if not isinstance(req, dict):
                raise ValueError("载荷必须是 JSON 对象")
            op = str(req.get("op") or "").strip()
            if op == "start":
                # 通道清单：{"channels": {...}} 或 {"items": [...]}（界面旧字段名兼容）
                ch = req.get("channels")
                if ch is None:
                    ch = req.get("items")
                # 2026-11-24：界面发的是裸数组（items），controller 侧的契约是
                # {"items": [...]}；不包这一层，controller 会把整份清单当空
                # ——IMU 不录、channels.json 写不出来（13:43 实测）。
                if isinstance(ch, list):
                    ch = {"items": ch}
                channels = json.dumps(ch, ensure_ascii=False) if ch else ""
                resp = self._node_record("start", tag=str(req.get("tag") or ""),
                                         channels=channels, timeout=5.0)
            elif op == "stop":
                resp = self._node_record("stop", timeout=5.0)
            elif op == "sessions":
                resp = {"ok": True, "sessions": self._scan_sessions()}
            elif op == "keep":
                target = str(req.get("dir") or "")
                path = target if os.path.isabs(target) else os.path.join(self._session_root, target)
                if not os.path.isdir(path):
                    resp = {"ok": False, "error": "目录不存在：%s" % path}
                else:
                    kp = os.path.join(path, ".keep")
                    if bool(req.get("keep", True)):
                        open(kp, "a").close()
                    elif os.path.exists(kp):
                        os.remove(kp)
                    resp = {"ok": True, "dir": path, "keep": os.path.exists(kp)}
            elif op == "status":
                resp = self._node_record("status", timeout=1.5)
            else:
                resp = {"ok": False, "error": "未知录制操作: " + op}
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            resp = {"ok": False, "error": "0x09 载荷非法: " + str(exc)}
        self._record_ack(conn, resp)
        self._refresh_record(force_sessions=True)

    def _handle_set_limits(self, conn: socket.socket, payload: bytes) -> None:
        """0x0A：写软限幅。转 controller /set_limits 服务；服务结果回 0x08 ACK。"""
        req_data = decode_set_limits(payload)
        if req_data is None:
            self._limits_ack(conn, False, "bad_payload", 0, 0)
            return
        if not self.cli_set_limits.service_is_ready():
            self._limits_ack(conn, False, "controller /set_limits 不在线",
                             req_data["motor_id"], req_data["seq"])
            return
        req = SetLimits.Request()
        req.motor_id = int(req_data["motor_id"])
        req.lim_min_deg = float("nan") if req_data["lim_min_deg"] is None else float(req_data["lim_min_deg"])
        req.lim_max_deg = float("nan") if req_data["lim_max_deg"] is None else float(req_data["lim_max_deg"])
        req.lim_max_spd = float("nan") if req_data["lim_max_spd"] is None else float(req_data["lim_max_spd"])
        req.lim_max_iq = float("nan") if req_data["lim_max_iq"] is None else float(req_data["lim_max_iq"])
        fut = self.cli_set_limits.call_async(req)

        def _done(f) -> None:
            try:
                res = f.result()
                ok, msg = bool(res.ok), str(res.msg)
            except Exception as exc:  # noqa: BLE001 服务异常只回 ACK, 不拖垮连接线程
                ok, msg = False, f"set_limits 异常: {exc}"
            self._limits_ack(conn, ok, msg, req_data["motor_id"], req_data["seq"])
            (self.get_logger().info if ok else self.get_logger().warn)(
                f"set_limits #{req_data['motor_id']}: {msg}")

        fut.add_done_callback(_done)

    def _handle_set_calib(self, conn: socket.socket, payload: bytes) -> None:
        """0x0B：零点/偏移标定。转 controller /set_calib；只写 registry，不动电机。"""
        req_data = decode_set_calib(payload)
        if req_data is None:
            self._calib_ack(conn, False, "bad_payload", 0, 0, {})
            return
        if not self.cli_set_calib.service_is_ready():
            self._calib_ack(conn, False, "controller /set_calib 不在线",
                            req_data["motor_id"], req_data["seq"], {})
            return
        req = SetCalib.Request()
        req.motor_id = int(req_data["motor_id"])
        req.calib_deg = float(req_data["calib_deg"])
        fut = self.cli_set_calib.call_async(req)

        def _done(f) -> None:
            try:
                res = f.result()
                ok, msg = bool(res.ok), str(res.msg)
                extra = {
                    "new_e0": _num(res.new_e0), "new_e4": _num(res.new_e4),
                    "lim_min_deg": _num(res.lim_min_deg), "lim_max_deg": _num(res.lim_max_deg),
                    "rest_deg": _num(res.rest_deg), "default_pos_deg": _num(res.default_pos_deg),
                }
            except Exception as exc:  # noqa: BLE001 服务异常只回 ACK
                ok, msg, extra = False, f"set_calib 异常: {exc}", {}
            self._calib_ack(conn, ok, msg, req_data["motor_id"], req_data["seq"], extra)
            # rclpy 同一 logger 在 info/warn 间切换会抛
            # ValueError("Logger severity cannot be changed between calls")，
            # 曾导致网关在标定 ACK 后整体退出。这里固定用 info，失败在文本里标明。
            self.get_logger().info(
                f"set_calib #{req_data['motor_id']}: {msg}" if ok
                else f"set_calib 失败 #{req_data['motor_id']}: {msg}")

        fut.add_done_callback(_done)

    def _handle_set_registry(self, conn: socket.socket, payload: bytes) -> None:
        """0x0C：电机档案增改/删除。只写 controller registry，不动电机。"""
        req_data = decode_set_registry(payload)
        if req_data is None:
            self._registry_ack(conn, False, "bad_payload", 0, 0)
            return
        if req_data["op"] == "remove":
            cli = self.cli_remove_registry
            if not cli.service_is_ready():
                self._registry_ack(conn, False, "controller /remove_registry_entry 不在线",
                                   req_data["motor_id"], req_data["seq"])
                return
            req = RemoveRegistryEntry.Request()
            req.motor_id = int(req_data["motor_id"])
        else:
            cli = self.cli_set_registry
            if not cli.service_is_ready():
                self._registry_ack(conn, False, "controller /set_registry 不在线",
                                   req_data["motor_id"], req_data["seq"])
                return
            e = req_data["entry"]
            def _f(k):
                v = e.get(k)
                return float("nan") if v is None else float(v)
            def _s(k):
                v = e.get(k)
                return "" if v is None else str(v)
            req = SetRegistry.Request()
            entry = RegistryEntry()
            entry.id = int(e.get("id", 0))
            entry.name = _s("name")
            entry.proto = _s("proto")
            entry.gear = float(e.get("gear") or 1.0)
            entry.dir = -1 if int(e.get("dir") or 1) == -1 else 1
            entry.e0_deg = _f("e0_deg")
            entry.e0_date = _s("e0_date")
            entry.e4_deg = _f("e4_deg")
            entry.lim_min_deg = _f("lim_min_deg")
            entry.lim_max_deg = _f("lim_max_deg")
            entry.lim_max_spd = _f("lim_max_spd")
            entry.lim_max_iq = _f("lim_max_iq")
            entry.default_pos_deg = _f("default_pos_deg")
            entry.note = _s("note")
            entry.rest_deg = _f("rest_deg")
            entry.rest_deg_date = _s("rest_deg_date")
            entry.turn_deg = _f("turn_deg")
            req.entry = entry
        fut = cli.call_async(req)

        def _done(f) -> None:
            try:
                res = f.result()
                ok, msg = bool(res.ok), str(res.msg)
            except Exception as exc:  # noqa: BLE001 服务异常只回 ACK
                ok, msg = False, f"registry 异常: {exc}"
            self._registry_ack(conn, ok, msg, req_data["motor_id"], req_data["seq"])
            self.get_logger().info(
                f"set_registry {'remove' if req_data['op'] == 'remove' else 'set'} "
                f"#{req_data['motor_id']}: {msg}" if ok
                else f"set_registry 失败 #{req_data['motor_id']}: {msg}")

        fut.add_done_callback(_done)

    def _handle_scan(self, conn: socket.socket, payload: bytes) -> None:
        """0x0D：总线扫描（只读 0x9A 探测）。结果回 0x08 ACK。"""
        req_data = decode_scan(payload)
        if req_data is None:
            self._scan_ack(conn, False, "bad_payload", 0, [], "")
            return
        if not self.cli_scan.service_is_ready():
            self._scan_ack(conn, False, "controller /scan 不在线", req_data["seq"], [], "")
            return
        req = Scan.Request()
        req.start_id = int(req_data["start_id"])
        req.end_id = int(req_data["end_id"])
        fut = self.cli_scan.call_async(req)

        def _done(f) -> None:
            try:
                res = f.result()
                ok, msg = bool(res.ok), str(res.diag)
                online = [int(x) for x in res.online_ids]
            except Exception as exc:  # noqa: BLE001 服务异常只回 ACK
                ok, msg, online = False, f"scan 异常: {exc}", []
            self._scan_ack(conn, ok, msg, req_data["seq"], online, msg)
            self.get_logger().info(
                f"scan {req_data['start_id']}~{req_data['end_id']}: "
                f"在线 {online}")

        fut.add_done_callback(_done)

    def _handle_safety_reset(self, conn: socket.socket, payload: bytes) -> None:
        """0x0E：整臂锁定复位。转 controller /arm/safety_reset；只清软件锁，不发运动。

        该不该复位由 controller 的 supervisor 判断（当前不在 LOCKED、或曾在线电机没有
        全部恢复在线都会拒），拒绝原因原文回 ACK，界面直接显示，避免用户以为点击无效。
        """
        req_data = decode_safety_reset(payload)
        if req_data is None:
            self._safety_ack(conn, False, "bad_payload", 0, "")
            return
        if not self.cli_safety_reset.service_is_ready():
            self._safety_ack(conn, False, "controller /safety_reset 不在线",
                             req_data["seq"], "")
            return
        fut = self.cli_safety_reset.call_async(SafetyReset.Request())

        def _done(f) -> None:
            try:
                res = f.result()
                ok, msg = bool(res.ok), str(res.msg)
            except Exception as exc:  # noqa: BLE001 服务异常只回 ACK, 不拖垮连接线程
                ok, msg = False, f"safety_reset 异常: {exc}"
            self._safety_ack(conn, ok, "" if ok else msg, req_data["seq"], msg)
            # 固定 info：rclpy 同一 logger 在 info/warn 间切换会抛 ValueError 并让网关退出
            self.get_logger().info(
                f"整臂复位: {msg}" if ok else f"整臂复位被拒绝: {msg}")

        fut.add_done_callback(_done)

    def _safety_ack(self, conn: socket.socket, ok: bool, error: str, seq: int,
                    msg: str = "") -> None:
        body = json.dumps({"kind": "safety", "ok": bool(ok), "error": error,
                           "seq": int(seq), "msg": msg or ""},
                          ensure_ascii=False, separators=(",", ":")).encode()
        try:
            self._send(conn, encode_frame(FRAME_CMD_ACK, body))
        except OSError:
            pass

    def _handle_rest_fix(self, conn: socket.socket, payload: bytes) -> None:
        """0x0F：上电参考位核对 / 显示偏移修正。读 controller 档案 + 按需写回 E4。

        apply=false 只算不写（核对）；apply=true 且判定为整数圈时才写
        E4_new = E4 + (restDeg − 显示角)。只读写档案，不发运动、不碰电机 ROM。
        判定必须用 controller 档案与 controller 算出的显示角：界面缓存可能过期
        （2026-11-12 实况：界面 #3 还留着 11-07 的 restDeg，controller 档案是空的）。
        """
        req = decode_rest_fix(payload)
        if req is None:
            self._rest_ack(conn, False, "bad_payload", 0, 0, {})
            return
        mid = req["motor_id"]
        st = self._last_motor.get(mid)
        if st is None or not st.online:
            self._rest_ack(conn, False, f"#{mid} 不在线或刚掉线", req["seq"], mid, {})
            return
        if not (self.cli_get_registry.service_is_ready()
                and self.cli_set_registry.service_is_ready()):
            self._rest_ack(conn, False, "controller 档案服务不在线", req["seq"], mid, {})
            return
        fut = self.cli_get_registry.call_async(GetRegistry.Request())

        def _after_read(f) -> None:
            try:
                res = f.result()
                entries = list(res.entries)
            except Exception as exc:  # noqa: BLE001 服务异常只回 ACK, 不拖垮连接线程
                self._rest_ack(conn, False, f"读取档案失败: {exc}", req["seq"], mid, {})
                return
            entry = next((e for e in entries if int(e.id) == mid), None)
            if entry is None:
                self._rest_ack(conn, False, f"#{mid} 不在注册表中", req["seq"], mid, {})
                return
            if str(entry.proto) == "V3":
                self._rest_ack(conn, False, "该台机型没有多圈计圈，不需要上电位置校正",
                               req["seq"], mid, {})
                return
            # NaN(未设) 统一转成 None：json 里是 null，界面好判
            rest = None if entry.rest_deg != entry.rest_deg else float(entry.rest_deg)
            turn = None if entry.turn_deg != entry.turn_deg else float(entry.turn_deg)
            e4 = 0.0 if entry.e4_deg != entry.e4_deg else float(entry.e4_deg)
            default_pos = (None if entry.default_pos_deg != entry.default_pos_deg
                           else float(entry.default_pos_deg))
            disp = float(st.deg)
            chk = rest_check(disp, e4, rest, turn)
            extra = {"status": chk["status"], "display": round(disp, 4),
                     "rest": rest, "turn": turn, "e4": round(e4, 4),
                     "default": default_pos,
                     "turns": chk["n"], "residual": chk["residual"],
                     "short": chk["short"]}
            if not req["apply"] or chk["status"] != "fix":
                self._rest_ack(conn, True, "", req["seq"], mid, extra)
                return
            entry.e4_deg = float(chk["new_e4"])
            fut2 = self.cli_set_registry.call_async(SetRegistry.Request(entry=entry))

            def _after_write(f2) -> None:
                try:
                    r2 = f2.result()
                    ok, msg = bool(r2.ok), str(r2.msg)
                except Exception as exc:  # noqa: BLE001
                    ok, msg = False, f"写入档案失败: {exc}"
                extra["new_e4"] = round(float(entry.e4_deg), 4)
                self._rest_ack(conn, ok, "" if ok else msg, req["seq"], mid, extra)
                # 固定 info：同一 logger 在 info/warn 间切换会抛 ValueError 并让网关退出
                self.get_logger().info(
                    f"上电位置校正: #{mid} 圈数 {chk['n']:+d} 显示 {disp:.2f}° -> "
                    f"{disp + chk['short']:.2f}°，E4 {e4:+.2f} -> {entry.e4_deg:+.2f}；{msg}")

            fut2.add_done_callback(_after_write)

        fut.add_done_callback(_after_read)

    def _rest_ack(self, conn: socket.socket, ok: bool, error: str, seq: int,
                  motor_id: int, extra: dict) -> None:
        body = {"kind": "rest", "ok": bool(ok), "error": error,
                "seq": int(seq), "motor_id": int(motor_id)}
        body.update(extra or {})
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        try:
            self._send(conn, encode_frame(FRAME_CMD_ACK, raw))
        except OSError:
            pass

    def _registry_ack(self, conn: socket.socket, ok: bool, error: str,
                      motor_id: int, seq: int) -> None:
        body = json.dumps({"kind": "registry", "ok": bool(ok), "error": error,
                           "motor_id": int(motor_id), "seq": int(seq)},
                          ensure_ascii=False, separators=(",", ":")).encode()
        try:
            self._send(conn, encode_frame(FRAME_CMD_ACK, body))
        except OSError:
            pass

    def _scan_ack(self, conn: socket.socket, ok: bool, error: str, seq: int,
                  online_ids: list[int], diag: str) -> None:
        body = json.dumps({"kind": "scan", "ok": bool(ok), "error": error,
                           "seq": int(seq), "online_ids": [int(x) for x in online_ids],
                           "diag": diag or ""},
                          ensure_ascii=False, separators=(",", ":")).encode()
        try:
            self._send(conn, encode_frame(FRAME_CMD_ACK, body))
        except OSError:
            pass

    def _calib_ack(self, conn: socket.socket, ok: bool, error: str,
                   motor_id: int, seq: int, extra: dict) -> None:
        body = {"kind": "calib", "ok": bool(ok), "error": error,
                "motor_id": int(motor_id), "seq": int(seq)}
        body.update(extra or {})
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        try:
            self._send(conn, encode_frame(FRAME_CMD_ACK, raw))
        except OSError:
            pass

    def _limits_ack(self, conn: socket.socket, ok: bool, error: str = "",
                    motor_id: int = 0, seq: int = 0) -> None:
        body = json.dumps({"kind": "limits", "ok": bool(ok), "error": error,
                           "motor_id": int(motor_id), "seq": int(seq)},
                          ensure_ascii=False, separators=(",", ":")).encode()
        try:
            self._send(conn, encode_frame(FRAME_CMD_ACK, body))
        except OSError:
            pass

    def _send(self, conn: socket.socket, data: bytes):
        """整帧原子发送；遥测线程与命令线程不能交叉写同一 socket。"""
        with self._send_lock:
            conn.sendall(data)

    def _broadcast_telemetry(self, obj: dict):
        if not any(self._telemetry_flags.values()):
            return
        # 2026-11-20 实测事故：write_stats 这类长文本帧一旦超过 MAX_FRAME=4096，
        # encode_telemetry 抛 ValueError；它原来从 rclpy 回调里直接冒出去，把整个网关
        # 进程打死（systemd NRestarts=18），桥端反复断连 → 界面"图像断断续续"。
        # 诊断数据绝不能拖垮数据面：这一帧丢掉、记一条 warn 就行。
        try:
            data = encode_telemetry(obj)
        except ValueError:
            self.get_logger().warn(f"遥测帧超长已丢弃: type={obj.get('type')}")
            return
        for c in list(self._tcp_clients):
            if not self._telemetry_flags.get(c.fileno()):
                continue
            try:
                self._send(c, data)
            except OSError:
                self._drop_client(c)

    def _drop_client(self, c: socket.socket):
        self._tcp_clients.discard(c)
        self._batch_flags.pop(c.fileno(), None)
        self._telemetry_flags.pop(c.fileno(), None)
        try:
            c.close()
        except OSError:
            pass

    # ---------------- rx → 客户端推送 ----------------
    def _on_rx(self, msg: CanFrame):
        with self._rx_lock:
            self._rx_frames.append((int(msg.can_id), False, _ts_ms(),
                                    bytes(msg.data[: msg.dlc])))

    def _flush_rx(self):
        with self._rx_lock:
            frames, self._rx_frames = self._rx_frames, []
        if not frames:
            return
        for c in list(self._tcp_clients):
            try:
                if self._batch_flags.get(c.fileno()):
                    self._send(c, encode_batch_push(frames))
                else:
                    for cid, extd, ts, data in frames:
                        self._send(c, encode_single_push(cid, extd, ts, data))
            except OSError:
                self._tcp_clients.discard(c)
                self._batch_flags.pop(c.fileno(), None)
                try:
                    c.close()
                except OSError:
                    pass

    # ---------------- TCP 服务 ----------------
    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, addr = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(1.0)
            self._tcp_clients.add(conn)
            self._batch_flags[conn.fileno()] = False
            self.get_logger().info(f"客户端接入: {addr[0]}:{addr[1]}")
            threading.Thread(target=self._client_loop, args=(conn, addr), daemon=True).start()

    def _client_loop(self, conn: socket.socket, addr):
        try:
            while not self._stop.is_set():
                try:
                    got = decode_frame(conn)
                except TimeoutError:
                    continue                  # 客户端静默(设零节奏等) → 继续等, 不踢
                if got is None:
                    break                     # 断开/帧损坏
                ftype, payload = got
                if ftype == FRAME_CAN_SEND:    # CAN 发送帧 → 总线
                    if not self._allow_can_send:
                        self.get_logger().warn("只读模式: 已丢弃一条 CAN 发送请求(allow_can_send=false)")
                        continue
                    r = decode_can_send(payload)
                    if r is None:
                        continue
                    cid, _extd, data = r
                    msg = CanFrame()
                    msg.can_id = cid
                    msg.dlc = len(data)
                    for i, b in enumerate(data):
                        msg.data[i] = b
                    self.pub_tx.publish(msg)
                elif ftype == FRAME_JOINT_CMD:
                    if not self._allow_joint_cmd:
                        self.get_logger().warn("未开启语义关节指令: 已丢弃一条 0x07(allow_joint_cmd=false)")
                        self._joint_ack(conn, False, "allow_joint_cmd=false", 0, 0)
                        continue
                    cmd = decode_joint_cmd(payload)
                    if cmd is None:
                        self.get_logger().warn("0x07 载荷非法: 已丢弃")
                        self._joint_ack(conn, False, "bad_payload", 0, 0)
                        continue
                    msg = JointCmd()
                    msg.header.stamp = self.get_clock().now().to_msg()
                    msg.seq = int(cmd["seq"])
                    msg.motor_id = int(cmd["motor_id"])
                    msg.kind = int(cmd["kind"])
                    msg.deg = float(cmd["deg"])
                    msg.spd_dps = float(cmd["spd_dps"])
                    self.pub_joint.publish(msg)
                    self._joint_ack(conn, True, "", msg.motor_id, msg.seq)
                    self.get_logger().info(
                        f"遥控 #{msg.motor_id} kind={msg.kind} deg={msg.deg:.2f} "
                        f"spd={msg.spd_dps:.1f} -> {self._remote_topic}")
                elif ftype == FRAME_RECORD_CMD:
                    self._handle_record(conn, payload)
                elif ftype == FRAME_SET_LIMITS:
                    self._handle_set_limits(conn, payload)
                elif ftype == FRAME_SET_CALIB:
                    self._handle_set_calib(conn, payload)
                elif ftype == FRAME_SET_REGISTRY:
                    self._handle_set_registry(conn, payload)
                elif ftype == FRAME_SCAN:
                    self._handle_scan(conn, payload)
                elif ftype == FRAME_SAFETY_RESET:
                    self._handle_safety_reset(conn, payload)
                elif ftype == FRAME_REST_FIX:
                    self._handle_rest_fix(conn, payload)
                elif ftype == FRAME_CMD_REQ:
                    self._handle_cmd(conn, payload)
                else:
                    self.get_logger().warn(f"未知帧类型 0x{ftype:02X}")
        except OSError:
            pass
        finally:
            self._drop_client(conn)
            try:
                conn.close()
            except OSError:
                pass
            self.get_logger().info(f"客户端断开: {addr[0]}")

    def _joint_ack(self, conn: socket.socket, ok: bool, error: str = "", motor_id: int = 0,
                   seq: int = 0) -> None:
        """0x07 的网关级 ACK：只表示“已收/已转 /arm/remote_cmd”，不代表 controller 已执行。"""
        body = json.dumps({"ok": bool(ok), "error": error, "motor_id": int(motor_id),
                           "seq": int(seq)},
                          ensure_ascii=False, separators=(",", ":")).encode()
        try:
            self._send(conn, encode_frame(FRAME_CMD_ACK, body))
        except OSError:
            pass

    def _handle_cmd(self, conn: socket.socket, payload: bytes):
        """命令码 2B BE; 响应 0x02。兼容 wifi_can_client 会用到的命令。"""
        if len(payload) < 2:
            return
        cmd = (payload[0] << 8) | payload[1]
        if cmd == CMD_ENABLE_BATCH:            # 批帧协商 → 回 BATCH
            self._batch_flags[conn.fileno()] = True
            self._send(conn, encode_frame(FRAME_CMD_RESP, b"BATCH"))
            self.get_logger().info("批帧模式已协商")
        elif cmd == CMD_QUERY_IP:              # 查 IP → 回本机地址
            ip = self._local_ip()
            self._send(conn, encode_frame(FRAME_CMD_RESP, ip.encode()))
        elif cmd == CMD_QUERY_RTC:
            self._send(conn, encode_frame(FRAME_CMD_RESP, time.strftime("%Y%m%d%H%M%S").encode()))
        elif cmd == CMD_SET_CAN_RATE:          # 设波特率: 总线由 can0.service 固定, 回 OK 不真改
            self._send(conn, encode_frame(FRAME_CMD_RESP, b"OK"))
        elif cmd == CMD_QUERY_CAN:             # 查缓冲: 实时推送模式下无缓冲, 回空批
            self._send(conn, encode_frame(FRAME_CMD_RESP, b""))
        elif cmd == CMD_TELEMETRY:             # 订阅遥测: 只读通道, 不发 CAN
            self._telemetry_flags[conn.fileno()] = True
            self._send(conn, encode_frame(FRAME_CMD_RESP, b"TELEMETRY"))
            # state_hz 改成真实值：/arm/status 是 1 Hz（旧的 10.0 是遗留常量，界面据此
            # 判断"状态流断了没有"时会偏乐观）。
            self._send(conn, encode_telemetry({"type": "hello", "ver": 1,
                                               "state_hz": 1.0, "source": "jetson",
                                               "jetson": f"{self._local_ip()}:{self._listen_port}"}))
            for mid in sorted(self._last_motor):
                m = self._last_motor[mid]
                st = m.header.stamp
                self._send(conn, encode_telemetry({
                    "type": "motor", "t": st.sec * 1_000_000_000 + st.nanosec,
                    "id": int(m.motor_id), "online": bool(m.online),
                    "deg": _num(m.deg), "vel": _num(m.vel_dps),
                    "cur": _num(m.current_a), "src": int(m.angle_src),
                    "err": int(m.error)}))
            for obj in self._imu_objects():
                self._send(conn, encode_telemetry(obj))
            if self._record_last:
                try:
                    self._send(conn, encode_telemetry(self._record_last))
                except ValueError:
                    self.get_logger().warn("record 状态帧超长，订阅时跳过（界面等下一拍）")
            self.get_logger().info(f"遥测订阅已建立: {conn.getpeername()[0]}")
        else:
            self.get_logger().warn(f"未知命令 0x{cmd:04X}")

    @staticmethod
    def _local_ip() -> str:
        """本机对外 IPv4；离线/靶场无默认路由时枚举接口，取不到返回空串。

        2026-11-23：原实现在 connect(8.8.8.8) 失败时写死 192.168.31.114。靶场没有外网，
        必然走这条分支——界面拿到的 Jetson 地址永远是旧网段，8899 的 gamepad-ctl /
        输入映射请求全打到不存在的地址（实测日志：遥测源 real_bridge 192.168.31.114:8888）。
        IP 不能写死：换网、开 AP、无网都必须拿当前真实地址。
        """
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # UDP connect 不发包，只让内核按默认路由选出口；有默认路由时最准。
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        except OSError:
            pass
        finally:
            s.close()
        # 离线/靶场：没有默认路由。枚举本机接口，取第一个非回环 IPv4。
        try:
            import fcntl
            import struct

            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                for _idx, name in socket.if_nameindex():
                    if name == "lo":
                        continue
                    try:
                        packed = struct.pack("256s", name[:15].encode())
                        addr = fcntl.ioctl(probe.fileno(), 0x8915, packed)[20:24]
                        ip = socket.inet_ntoa(addr)
                    except OSError:
                        continue
                    if ip and not ip.startswith("127."):
                        return ip
            finally:
                probe.close()
        except Exception:  # noqa: BLE001
            pass
        return ""

    def destroy_node(self):
        self._stop.set()
        try:
            self._server.close()
        except OSError:
            pass
        super().destroy_node()


def main(args=None):
    rclpy.init(args=args)
    node = GatewayNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
