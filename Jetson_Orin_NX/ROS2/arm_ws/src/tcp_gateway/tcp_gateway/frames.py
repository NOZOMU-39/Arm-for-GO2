"""ESP32 v2.1.3 TCP 帧协议编解码(纯函数, 零 ROS 依赖) —— 兼容 wifi_can_client.py(界面原样复制)

协议(wifi_can_client.py 实证 2026-09-05):
  帧封装: [2B 总长 BE = 1+len(payload)] [1B 类型] [载荷]; 长度上限 4096
  类型:   0x01 CMD_REQ(PC→设备) / 0x02 CMD_RESP / 0x03 CAN_PUSH 单帧(未协商)
          0x04 CAN_SEND(PC→设备) / 0x05 CAN_BATCH 批帧推送(协商后)
          0x06 TELEMETRY(设备→PC JSON) / 0x07 JOINT_CMD(PC→设备 JSON, 语义关节指令)
          0x08 CMD_ACK(设备→PC JSON, 仅网关级收/拒应答)
          0x0A SET_LIMITS / 0x0B SET_CALIB / 0x0C SET_REGISTRY / 0x0D SCAN / 0x0E SAFETY_RESET
          / 0x0F REST_FIX(均 JSON)
  CAN 帧载荷(0x03/0x05 内帧块): [4B can_id BE][1B extd][4B timestamp_ms BE][1B dlc][data]
  0x04 发送载荷: [4B can_id BE][1B extd][data](dlc 隐式=len(data))
  批帧 0x05 载荷: [2B 帧数 BE][N × 帧块]
  命令 0x01 载荷: 2B 命令码 BE: 0x0A13 协商批帧(响应 0x02 + b'BATCH')
                    0x0A0D 查 IP / 0x0A0F 查缓冲 / 0x0A10 设波特率 / 0x0A11 查 RTC
"""
from __future__ import annotations

import json
import math
import struct

# 帧类型
FRAME_CMD_REQ = 0x01
FRAME_CMD_RESP = 0x02
FRAME_CAN_PUSH = 0x03
FRAME_CAN_SEND = 0x04
FRAME_CAN_BATCH = 0x05
FRAME_TELEMETRY = 0x06   # 遥测推送(JSON, 订阅后才有; 旧客户端不会收到)
FRAME_JOINT_CMD = 0x07   # 语义关节指令(JSON) → /arm/remote_cmd, 由 controller 做限幅/安全链
FRAME_CMD_ACK = 0x08     # 0x07 的网关级应答(JSON: ok/error/motor_id)
FRAME_RECORD_CMD = 0x09  # IMU 录制控制(JSON) → imu_daemon ctl.sock；不经过运动链
FRAME_SET_LIMITS = 0x0A  # 软限幅设置(JSON) → /set_limits 服务；写 registry，不动电机
FRAME_SET_CALIB = 0x0B   # 零点/偏移标定(JSON) → /set_calib 服务；只写 registry，不动电机
FRAME_SET_REGISTRY = 0x0C  # 电机档案增改/删除(JSON) → /set_registry 或 /remove_registry_entry
FRAME_SCAN = 0x0D        # 总线扫描(JSON) → /scan 服务；只发 0x9A 探测，不动电机
FRAME_SAFETY_RESET = 0x0E  # 整臂锁定复位(JSON) → /arm/safety_reset 服务；清软件锁，不发运动、不碰电机
FRAME_REST_FIX = 0x0F    # 上电参考位核对/显示偏移修正(JSON) → /get_registry + /set_registry；不发运动

# 命令码
CMD_ENABLE_BATCH = 0x0A13
CMD_QUERY_IP = 0x0A0D
CMD_QUERY_CAN = 0x0A0F
CMD_SET_CAN_RATE = 0x0A10
CMD_QUERY_RTC = 0x0A11
CMD_TELEMETRY = 0x0A20    # 订阅遥测(READ-ONLY): 之后该连接只收 0x06, 不参与 CAN 发送

MAX_FRAME = 4096
JOINT_KINDS = (1, 2, 3, 4, 5, 6, 7)   # 与 arm_interfaces/JointCmd.msg 一致（6=JOG_SPEED, 7=ENABLE）
_LIMIT_FIELDS = ("lim_min_deg", "lim_max_deg", "lim_max_spd", "lim_max_iq")


def decode_joint_cmd(payload: bytes) -> dict | None:
    """0x07 载荷 → {seq, motor_id, kind, deg, spd_dps}；字段非法返回 None。

    只做协议层校验，不在这里判断限位/在线/急停——那是 controller 的安全链。
    """
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    try:
        seq = int(obj.get("seq", 0))
        motor_id = int(obj.get("motor_id", 0))
        kind = int(obj.get("kind", 0))
        deg = float(obj.get("deg", 0.0))
        spd = float(obj.get("spd_dps", 0.0))
    except (TypeError, ValueError):
        return None
    if not (0 <= seq <= 0xFFFFFFFF):
        return None
    if not (1 <= motor_id <= 32) or kind not in JOINT_KINDS:
        return None
    if not math.isfinite(deg) or not math.isfinite(spd):
        return None
    return {"seq": seq, "motor_id": motor_id, "kind": kind, "deg": deg, "spd_dps": spd}


def decode_set_calib(payload: bytes) -> dict | None:
    """0x0B 载荷 → {seq, motor_id, calib_deg}；只写 registry，服务端仍校验角度有限。"""
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    try:
        seq = int(obj.get("seq", 0))
        motor_id = int(obj.get("motor_id", 0))
        calib_deg = float(obj.get("calib_deg", 0.0))
    except (TypeError, ValueError):
        return None
    if not (0 <= seq <= 0xFFFFFFFF) or not (1 <= motor_id <= 32):
        return None
    if not math.isfinite(calib_deg):
        return None
    return {"seq": seq, "motor_id": motor_id, "calib_deg": calib_deg}


def decode_set_registry(payload: bytes) -> dict | None:
    """0x0C 载荷 → {seq, op, motor_id, entry}。op=set 写整台档案，op=remove 只删档案。

    entry 的字段由 controller 的 RegistryEntry 服务校验；这里只做 JSON/形状校验。
    """
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    try:
        seq = int(obj.get("seq", 0))
    except (TypeError, ValueError):
        return None
    if not (0 <= seq <= 0xFFFFFFFF):
        return None
    op = str(obj.get("op") or "set")
    if op not in ("set", "remove"):
        return None
    if op == "remove":
        try:
            motor_id = int(obj.get("motor_id", 0))
        except (TypeError, ValueError):
            return None
        if not (1 <= motor_id <= 32):
            return None
        return {"seq": seq, "op": op, "motor_id": motor_id, "entry": None}
    entry = obj.get("entry")
    if not isinstance(entry, dict):
        return None
    try:
        motor_id = int(entry.get("id", 0))
    except (TypeError, ValueError):
        return None
    if not (1 <= motor_id <= 32):
        return None
    return {"seq": seq, "op": op, "motor_id": motor_id, "entry": entry}


def decode_scan(payload: bytes) -> dict | None:
    """0x0D 载荷 → {seq, start_id, end_id}；只读探测 1~32。"""
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    try:
        seq = int(obj.get("seq", 0))
        start_id = int(obj.get("start_id", 1))
        end_id = int(obj.get("end_id", 32))
    except (TypeError, ValueError):
        return None
    if not (0 <= seq <= 0xFFFFFFFF):
        return None
    if not (1 <= start_id <= end_id <= 32):
        return None
    return {"seq": seq, "start_id": start_id, "end_id": end_id}


def decode_safety_reset(payload: bytes) -> dict | None:
    """0x0E 载荷 → {seq}；空载荷也算合法（只带序号即可）。

    只清 controller 的软件锁（曾在线电机必须全部恢复在线才允许），
    不写 registry、不发运动、不碰电机；真正的安全判断在 controller 的 supervisor。
    """
    if not payload:
        return {"seq": 0}
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    try:
        seq = int(obj.get("seq", 0))
    except (TypeError, ValueError):
        return None
    if not (0 <= seq <= 0xFFFFFFFF):
        return None
    return {"seq": seq}


def decode_rest_fix(payload: bytes) -> dict | None:
    """0x0F 载荷 → {seq, motor_id, apply}；apply=false 只核对不写档案。

    只读写 controller 档案（E4 = 显示偏移），不发运动、不碰电机；判定在网关里用
    控制器档案与显示角完成（见 restcheck.rest_check）。
    """
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    try:
        seq = int(obj.get("seq", 0))
        motor_id = int(obj.get("motor_id", 0))
    except (TypeError, ValueError):
        return None
    if not (0 <= seq <= 0xFFFFFFFF):
        return None
    if not (1 <= motor_id <= 32):
        return None
    return {"seq": seq, "motor_id": motor_id, "apply": bool(obj.get("apply", False))}


def decode_set_limits(payload: bytes) -> dict | None:
    """0x0A 载荷 → {seq, motor_id, lim_min_deg, lim_max_deg, lim_max_spd, lim_max_iq}。

    null 表示清除该项；其余必须是有限数。服务端仍会校验 lim_min < lim_max。
    """
    try:
        obj = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    try:
        seq = int(obj.get("seq", 0))
        motor_id = int(obj.get("motor_id", 0))
    except (TypeError, ValueError):
        return None
    if not (0 <= seq <= 0xFFFFFFFF) or not (1 <= motor_id <= 32):
        return None
    out = {"seq": seq, "motor_id": motor_id}
    for k in _LIMIT_FIELDS:
        v = obj.get(k)
        if v is None:
            out[k] = None
            continue
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(x):
            return None
        out[k] = x
    return out


# ---------- 解码(收) ----------

def recv_exact(sock, n: int, timeout: float = 1.0) -> bytes | None:
    """读满 n 字节。

    语义(2026-09-06 修复, 曾致设零断连):
      - 对端关闭(recv 返回空) / 其他 OSError / 半帧超时(已读部分数据后静默=流损坏) → None(断开)
      - 纯静默超时(一个字节都没收到) → 抛 TimeoutError(上层继续等待, 不踢客户端)
    背景: 旧实现把"超时"与"断开"都返回 None → 界面设零节奏(0x64 后停 1s、
    0x76 后停 10s, 期间暂停轮询不发帧)停发 >1s 即被 gateway 踢下线, 0x76 永远发不出。
    """
    sock.settimeout(timeout)
    buf = b""
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except TimeoutError:
            if buf:
                return None  # 半帧超时: 协议流已损坏, 断开等客户端重连
            raise            # 纯静默: 客户端只是停顿(设零节奏), 上层 continue
        except OSError:
            return None
        if not chunk:
            return None
        buf += chunk
    return buf


def decode_frame(sock) -> tuple[int, bytes] | None:
    """读一个完整帧 → (类型, 载荷)。封装/长度校验与 wifi_can_client._recv_frame 一致。"""
    header = recv_exact(sock, 2)
    if header is None:
        return None
    total = struct.unpack(">H", header)[0]
    if total == 0 or total > MAX_FRAME:
        return None
    body = recv_exact(sock, total)
    if body is None or len(body) < 1:
        return None
    return body[0], body[1:]


def decode_can_send(payload: bytes) -> tuple[int, bool, bytes] | None:
    """0x04 发送载荷 → (can_id, extd, data)。dlc 隐式 = 剩余长度(≤8)。"""
    if len(payload) < 5 or len(payload) > 13:
        return None
    can_id = struct.unpack(">I", payload[0:4])[0] & 0x1FFFFFFF
    extd = payload[4] != 0
    data = payload[5:]
    return can_id, extd, data


def decode_batch(payload: bytes) -> list[tuple[int, bool, int, bytes]]:
    """0x05 批帧载荷 → [(can_id, extd, ts_ms, data), ...]"""
    if len(payload) < 2:
        return []
    n = struct.unpack(">H", payload[0:2])[0]
    frames, pos = [], 2
    for _ in range(n):
        if pos + 10 > len(payload):
            break
        can_id = struct.unpack(">I", payload[pos:pos + 4])[0]
        extd = payload[pos + 4] != 0
        ts = struct.unpack(">I", payload[pos + 5:pos + 9])[0]
        dlc = payload[pos + 9]
        if pos + 10 + dlc > len(payload):
            break
        data = payload[pos + 10:pos + 10 + dlc]
        frames.append((can_id, extd, ts, data))
        pos += 10 + dlc
    return frames


def decode_can_block(payload: bytes) -> tuple[int, bool, int, bytes] | None:
    """0x03 单帧载荷 → (can_id, extd, ts_ms, data)"""
    if len(payload) < 10:
        return None
    can_id = struct.unpack(">I", payload[0:4])[0] & 0x1FFFFFFF
    extd = payload[4] != 0
    ts = struct.unpack(">I", payload[5:9])[0]
    dlc = payload[9]
    if len(payload) < 10 + dlc:
        return None
    return can_id, extd, ts, payload[10:10 + dlc]


# ---------- 编码(发) ----------

def encode_frame(frame_type: int, payload: bytes = b"") -> bytes:
    """帧封装: [2B 总长 BE][1B 类型][载荷]"""
    total = 1 + len(payload)
    return struct.pack(">H", total) + bytes([frame_type]) + payload


def encode_can_block(can_id: int, extd: bool, ts_ms: int, data: bytes) -> bytes:
    """单帧块(0x03 载荷 / 0x05 内帧块共用格式)"""
    return (struct.pack(">I", can_id & 0x1FFFFFFF) + bytes([1 if extd else 0])
            + struct.pack(">I", ts_ms & 0xFFFFFFFF) + bytes([len(data)]) + data)


def encode_single_push(can_id: int, extd: bool, ts_ms: int, data: bytes) -> bytes:
    """0x03 单帧推送整帧"""
    return encode_frame(FRAME_CAN_PUSH, encode_can_block(can_id, extd, ts_ms, data))


TELEMETRY_VER = 1


def encode_telemetry(obj: dict) -> bytes:
    """0x06 遥测整帧: [1B ver][UTF-8 JSON]。字段与单位见 gateway_node._on_motor_state。"""
    body = bytes([TELEMETRY_VER]) + json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) + 3 > MAX_FRAME:
        raise ValueError("telemetry payload too large")
    return encode_frame(FRAME_TELEMETRY, body)


def quat_to_euler_deg(q) -> tuple[float, float, float]:
    """四元数 (w,x,y,z) → 显示用欧拉角 (roll,pitch,yaw)，单位度，ZYX 内旋。

    为什么不在设备侧取：64 B 记录只存四元数（0x91 帧里的设备欧拉没有落盘），
    UI 的 Roll/Pitch/Yaw 只能由四元数换算。姿态主量仍以四元数/角速度为准，
    欧拉角只作显示；万向锁附近（pitch ±90°）本换算会退化，这是欧拉表示的固有问题。
    """
    w, x, y, z = (float(v) for v in q)
    n = math.sqrt(w * w + x * x + y * y + z * z)
    if not (n > 1e-9):
        return (0.0, 0.0, 0.0)
    w, x, y, z = w / n, x / n, y / n, z / n
    roll = math.degrees(math.atan2(2.0 * (w * x + y * z), 1.0 - 2.0 * (x * x + y * y)))
    sin_p = max(-1.0, min(1.0, 2.0 * (w * y - z * x)))
    pitch = math.degrees(math.asin(sin_p))
    yaw = math.degrees(math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z)))
    return (roll, pitch, yaw)


def decode_telemetry(payload: bytes) -> dict | None:
    """0x06 载荷 → dict; 版本不符/非 JSON 返回 None(客户端应忽略未知遥测)。"""
    if len(payload) < 2 or payload[0] != TELEMETRY_VER:
        return None
    try:
        obj = json.loads(payload[1:].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def encode_batch_push(frames: list[tuple[int, bool, int, bytes]]) -> bytes:
    """0x05 批帧推送整帧([2B n][帧块...])"""
    payload = struct.pack(">H", len(frames)) + b"".join(
        encode_can_block(cid, extd, ts, d) for cid, extd, ts, d in frames)
    return encode_frame(FRAME_CAN_BATCH, payload)
