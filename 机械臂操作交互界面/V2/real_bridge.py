"""real_bridge.py —— 遥测桥 + 可选语义指令桥（P6.2）：Jetson TCP 8888 ↔ 浏览器 SSE/HTTP

为什么需要它：
  demo 是纯 HTML/JS，浏览器不能开原始 TCP；这个桥把 Jetson 的 0x06 遥测转成 SSE，
  并在显式开启后，把浏览器的 POST /cmd 转成 0x07 语义关节指令（JSON）。

安全边界：
  - 默认**只读**：不加 --allow-commands 时，/cmd 一律 403；
  - 开启后也只发语义指令，不发原始 CAN 帧；Jetson 侧 tcp_gateway 的 allow_can_send 仍为 false；
  - 指令最终由 arm_controller 的限幅/在线/急停安全链裁决，控制器拒绝时不落总线；
  - 桥只绑 127.0.0.1；本机任何页面都能访问，调试完请关掉 --allow-commands。

用法：
  python real_bridge.py                      # 只读：连 192.168.31.114:8888，听 127.0.0.1:8899
  python real_bridge.py --allow-commands     # 允许 POST /cmd（调试/实装时显式开）
  python real_bridge.py --jetson 192.168.31.114:8888 --listen 127.0.0.1:8899

浏览器端：
  EventSource("http://127.0.0.1:8899/events")  # 遥测
  POST http://127.0.0.1:8899/cmd              # {"motor_id":1,"kind":1,"deg":10,"spd_dps":20}
  POST http://127.0.0.1:8899/limits           # 软限幅 → controller registry（同步等 0x08 ACK，失败回 ok=false）
  POST http://127.0.0.1:8899/calib            # 软件坐标标定 → controller registry
  POST http://127.0.0.1:8899/registry         # {"op":"set","entry":{...}} 或 {"op":"remove","motor_id":4}
  POST http://127.0.0.1:8899/scan             # {"start_id":1,"end_id":32} 只读 0x9A 探测
  -> 网关 0x08 ACK: {"ok":true,"error":"","motor_id":1}（只表示网关已转，不代表已执行）
  命令短连接可能先收到网关的 CAN 推送帧；send_joint_cmd 会跳过非 0x08，直到 ACK。
  网关对 /cmd 的拒收（ok=false）以 SSE type=cmd_ack 推给界面；ok=true 不推，点动 10 Hz 不刷屏。
  /limits 走独立短连接同步等 ACK（2 s），失败回 ok=false + 原因，界面据此报“限位没写进去”。

依赖：仅标准库（http.server / socket / queue / threading）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import queue
import socket
import os
import struct
import subprocess
import sys
import concurrent.futures
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# 2026-11-25：桥在断线重发现时每轮都调 ipconfig 取本机网段；不带 CREATE_NO_WINDOW 时
# Windows 会给每个控制台子进程配一个 conhost 黑框，闪一下就消失（用户看到的"弹窗闪现"）。
# 本文件只有两处 PowerShell 目录选择框故意用 CREATE_NEW_CONSOLE，其余子进程一律无窗口。
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

FRAME_TELEMETRY = 0x06
FRAME_JOINT_CMD = 0x07
FRAME_SET_LIMITS = 0x0A
FRAME_SET_CALIB = 0x0B      # 零点/偏移标定 → controller /set_calib；只写 registry
FRAME_SET_REGISTRY = 0x0C   # 电机档案增改/删除 → controller /set_registry
FRAME_SCAN = 0x0D           # 总线扫描 → controller /scan；只读探测
# 换网时优先探测的已知地址：Jetson 自建 AP（sudo /home/nvidia/arm-ap.sh）的固定地址。
JETSON_AP_CANDIDATES = ("192.168.50.1",)

# 2026-11-25 用户定：断线后先只试「上一次连上的地址」约 10 s（便宜），成了才谈重发现；
# 扫网段是单次 254 地址 × 本机网段的重活，另给它冷却，避免"越扫越卡"的正反馈（STA 卡的一半）。
FAST_RETRY_S = 10.0            # 快速窗口：只探上一次成功地址 + AP 固定候选
FAST_PROBE_INTERVAL_S = 0.4    # 窗口内两轮探测之间的间隔（0.35 s 探测 + 0.05 s 间隔）
SCAN_COOLDOWN_S = 120.0        # 两次全网段扫描的最小间隔（靶场无网络时它只是兜底，不是常规手段）
# 2026-11-25：靶场可能完全没有可用网络（AP 直连、无外网、热点屏蔽广播）。
# 把「扫网段」当兜底而不是常规路径：AP 固定地址直连时根本不扫（见 _rediscover）；
# 需要彻底禁用再设 ARMG02_SCAN=0。
SCAN_ENABLED = os.environ.get("ARMG02_SCAN", "1") != "0"
# 建连超时：局域网内 1.5 s 够用；原来 5 s 会让"断开→发现恢复"最坏多等 5 s × 轮数。
CONNECT_TIMEOUT_S = float(os.environ.get("ARMG02_CONNECT_TIMEOUT", "1.5"))
FRAME_SAFETY_RESET = 0x0E   # 整臂锁定复位 → controller /safety_reset；只清软件锁
FRAME_REST_FIX = 0x0F      # 上电参考位核对/显示偏移修正 → controller 档案；只读写 E4
FRAME_CMD_ACK = 0x08
FRAME_RECORD_CMD = 0x09
FRAME_CMD_REQ = 0x01
CMD_TELEMETRY = 0x0A20
MAX_FRAME = 4096

# /limits 同步等 0x08 ACK 的上限：写寄存器是毫秒级，2 s 足够；超时即报失败，不假装成功。
LIMITS_ACK_TIMEOUT = 2.0
LIMITS_ACK_TIMEOUT_ERR = "限位写入未收到回执（网关/控制器超时）"

# IMU 会话下载到本机：大文件走 Jetson input-map-sync(8899) 的 HTTP 文件接口，
# 不经过网关、不占用控制连接；默认按用户习惯放 D 盘。
DOWNLOAD_ROOT = Path(os.environ.get("ARMG02_DOWNLOAD_DIR") or r"D:\CodexCache\ArmGO2_imu")

# 桥的小设置（只存「上次选过的保存目录」这类界面偏好）：不存任何运动/安全参数。
SETTINGS = Path(os.environ.get("LOCALAPPDATA") or ".") / "ArmGO2" / "bridge-settings.json"


def _log(*args, **kwargs) -> None:
    """带时间戳打印：桥的日志要能和 Jetson journal / Windows 事件对齐。

    注意：不在这里改 stdout 编码。启动器按 GBK 读日志，改成 UTF-8 反而会让
    中文变成乱码（18:44 那次试验证明过）。
    """
    stamp = time.strftime("%H:%M:%S", time.localtime()) + ".%03d" % int(time.time() * 1000 % 1000)
    kwargs.pop("flush", None)
    sys.stdout.write("[%s] %s\n" % (stamp, " ".join(str(a) for a in args)))
    sys.stdout.flush()


def load_settings() -> dict:
    try:
        with open(SETTINGS, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(patch: dict) -> None:
    obj = load_settings()
    obj.update(patch or {})
    try:
        SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, SETTINGS)
    except OSError:
        pass

# imu_core/record.py 的 imu-record-v1：64 B/条，全小端。
IMU_RECORD = struct.Struct("<QII3f3f4fHb5x")
IMU_CSV_HEADER = ("role,t_rel_s,t_rx_ns,seq,t_sys_ms,ax,ay,az,gx,gy,gz,qw,qx,qy,qz,status,temp\n")


def encode_frame(ftype: int, payload: bytes = b"") -> bytes:
    body = bytes([ftype]) + payload
    return struct.pack(">H", len(body)) + body


def recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def decode_telemetry(payload: bytes) -> dict | None:
    if len(payload) < 2 or payload[0] != 1:
        return None
    try:
        obj = json.loads(payload[1:].decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


class Hub:
    """持有上游连接的最新快照，并向所有 SSE 订阅者分发给定长队列。"""

    def __init__(self, jetson: str, port: int, allow_commands: bool = False):
        self.jetson = jetson
        self.port = port
        self.allow_commands = bool(allow_commands)
        self._lock = threading.Lock()
        self._cmd_lock = threading.Lock()   # /cmd 串行化：浏览器并发 POST 不能乱序
        self._cmd_state_lock = threading.Lock()
        self._cmd_sock: socket.socket | None = None
        self._cmd_pending: dict[int, dict] = {}
        # 0x07 的 0x08 ACK body 只有 ok/error/motor_id/seq，没有 kind（gateway_node.py:875-884）；
        # 发帧时自己记 seq→kind，拒收回执才能把 kind 带回界面。10 s 过期，点动 10 Hz 也不会涨。
        self._cmd_kinds: dict[int, tuple[float, int]] = {}
        self._last_cmd_kind: int | None = None
        self._clients: set[queue.Queue] = set()
        self.link_up = False
        self._fails = 0          # 连续失败次数：达到阈值就重新发现地址（换网后旧地址永远连不上）
        # 上一次成功连上的地址：断线后的快速窗口只试它（0.35 s 一次），不碰全网段扫描。
        self._last_good: tuple[str, int] = (jetson, port)
        self._down_since = 0.0   # 本轮断线起始时刻；0 = 当前是连着的
        self._last_scan_at = 0.0  # 上次全网段扫描时刻（冷却用）
        self.motors: dict[int, dict] = {}
        self.imus: dict[str, dict] = {}
        self.record: dict = {}
        self.status: dict | None = None
        self.last_rx_t: float = 0.0
        self.rx_count = 0
        self.cmd_seq = 0
        self.downloads: dict[str, dict] = {}
        self.exports: dict[str, dict] = {}
        self._download_lock = threading.Lock()
        # 上次选过的保存目录：下次弹目录框直接定位到这里（用户要求「每次自己选」，但不要每次翻文件夹）
        self._last_dir = str(load_settings().get("download_dir") or "")

    # ---------- 订阅 ----------
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=4000)
        with self._lock:
            self._clients.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._clients.discard(q)

    def _broadcast(self, obj: dict) -> None:
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait(line)
            except queue.Full:
                # 慢客户端不能拖住上游：丢最老的一条再放
                try:
                    q.get_nowait()
                    q.put_nowait(line)
                except (queue.Empty, queue.Full):
                    pass

    # ---------- 上游 ----------
    def run_forever(self) -> None:
        backoff = 1.0
        while True:
            ok = False
            try:
                self._run_once()
                ok = True          # 连上过（随后被对端断开）
            except (OSError, TimeoutError) as exc:
                self._log_down(str(exc))
            except Exception as exc:  # noqa: BLE001
                # 2026-11-24：Jetson 重启/换网时对端会给出各种半截数据（JSON 截断、连接被重置、
                # 解码失败…），只捕 OSError 会让上游线程直接死掉——桥进程假活、界面永远"未连接"。
                # 这里一律吞掉并回到重连循环，宁可重连一次也不能让整个桥失能。
                _log(f"[bridge] 上游异常（已忽略并重连）: {type(exc).__name__}: {exc}", flush=True)
            self.link_up = False
            self._broadcast({"type": "link", "up": False})
            # 2026-11-23 深夜实测：只重连同**一个**地址，换网/切 Jetson AP 之后
            # 旧地址永远连不上，界面就一直"未接通"（F5 只重连 SSE，不起作用）。
            # 连续 3 次**连接失败**就重读配置；配置地址也不通就扫本机网段，找到写回配置。
            if ok:
                self._fails = 0
                self._down_since = 0.0
                backoff = 1.0      # 连上过就把退避退回 1 s（旧代码只涨不落，长跑后一次断线要等 5 s）
                self._down_logs = 0
                self._mark_link_ok()
            else:
                if not self._down_since:
                    self._down_since = time.time()
                down_for = time.time() - self._down_since
                # 窗口 1（0–10 s）：只快速试「上一次成功地址」和 AP 固定候选，各 0.35 s。
                # 绝大多数断线是同一地址的短暂抖动；这个窗口内绝不扫网段、也不重读配置
                # （重读配置可能把刚切好的 AP 地址又改回 STA 的旧地址）。
                if down_for < FAST_RETRY_S:
                    self._fails = 0
                    if self._probe_last_good() or self._try_ap_candidates():
                        backoff = 1.0
                        time.sleep(0.2)
                        continue
                    time.sleep(FAST_PROBE_INTERVAL_S)
                    continue
                # 窗口 2（>10 s）：走完整重发现（上次成功地址 → 配置 → AP 候选 → 扫网段，带冷却）
                self._fails += 1
                if self._fails >= 3:
                    self._fails = 0
                    self._rediscover()
            time.sleep(backoff)
            backoff = min(5.0, backoff * 1.5)

    def _log_down(self, why: str) -> None:
        """断线日志降噪：前 3 次每条都记，之后每 30 s 一条。

        靶场可能长时间连着断（10 分钟以上），逐轮打日志会把界面/日志文件刷满，
        真正有用的那几行反而被淹掉。
        """
        self._down_logs = getattr(self, "_down_logs", 0) + 1
        now = time.time()
        if self._down_logs <= 3 or (now - getattr(self, "_down_log_t", 0.0)) >= 30.0:
            self._down_log_t = now
            _log(f"[bridge] 上游断开（第 {self._down_logs} 次）: {why}", flush=True)

    def _mark_link_ok(self) -> None:
        """记下这次连上的地址；配置文件不一致就写回。

        冲突点（2026-11-25 明确）：demo_launcher 复用旧桥的判据是「桥连的地址 == 配置文件」。
        桥自己换过地址却不在文件里，下次双击入口会被判不一致、杀桥重建——所以连上即同步文件。
        """
        self._last_good = (self.jetson, self.port)
        want = f"{self.jetson}:{self.port}"
        if _read_addr_conf() != want:
            write_jetson_addr(want)

    def _probe_last_good(self) -> bool:
        """0.35 s 探一次上一次成功的地址；不通返回 False（不抛、不写文件）。"""
        host, port = self._last_good
        try:
            return probe_gateway(host, port)
        except Exception:  # noqa: BLE001
            return False

    def _try_ap_candidates(self) -> bool:
        """试 Jetson 自建 AP 的固定候选地址；通了就切过去并写回配置。只花 0.35 s/个。"""
        for cand in JETSON_AP_CANDIDATES:
            if cand == self.jetson:
                continue
            try:
                if not probe_gateway(cand, self.port):
                    continue
            except Exception:  # noqa: BLE001
                continue
            self.jetson = cand
            write_jetson_addr(f"{cand}:{self.port}")
            _log(f"[bridge] 改连 Jetson 自建 AP 地址 {cand}:{self.port}（已写回 jetson-addr.txt）",
                  flush=True)
            return True
        return False

    def _rediscover(self) -> None:
        """换网/切 AP 后重新找 Jetson：先重读配置，再探测，最后扫网段。任何异常都不能打死上游线程。"""
        try:
            """换网/切 AP 后重新找 Jetson：先重读配置，再探测，最后扫网段。"""
            # 顺序（2026-11-25 定）：上一次成功地址 → 配置文件 → AP 候选 → 网段扫描（带冷却）。
            # 上次成功地址排第一：它在 0.35 s 内给结论；配置文件可能已被换网改成过期地址。
            lg_host, lg_port = self._last_good
            if probe_gateway(lg_host, lg_port):
                if (lg_host, lg_port) != (self.jetson, self.port):
                    self.jetson, self.port = lg_host, lg_port
                    _log(f"[bridge] 回到上次成功地址 {lg_host}:{lg_port}", flush=True)
                self._mark_link_ok()
                return
            # 配置地址只是候选：必须探测通过才切过去。
            # 2026-11-25 本机假网关压测抓到：无门槛采纳会让桥从「上次成功地址」跳到
            # 配置文件里的旧环境地址（如从实验室回靶场，配置还写着 192.168.137.247），
            # 两边来回抢，表现为「刚连上又跑了」。真机切网时同样会踩。
            conf = _read_addr_conf()
            if conf and conf != f"{self.jetson}:{self.port}":
                host, _, port_s = conf.partition(":")
                conf_port = int(port_s or 8888)
                if probe_gateway(host, conf_port):
                    self.jetson, self.port = host, conf_port
                    _log(f"[bridge] 配置地址已变，改用 {self.jetson}:{self.port}", flush=True)
                    self._mark_link_ok()
                    return
                _log(f"[bridge] 配置地址 {conf} 探测不通（可能是旧环境地址），保持上次成功地址", flush=True)
            if probe_gateway(self.jetson, self.port):
                return
            # 2026-11-24：换网（STA→AP）时先试已知候选地址，扫网段放最后。
            # 切回 STA 时 50.1 不通，仍会走扫描。
            if self._try_ap_candidates():
                return
            # 靶场基线（2026-11-25 用户定）：把「没有网络」当常态来设计。
            # AP 是 Jetson 自开热点 + 固定地址直连——电脑连的就是它，扫本机其他网段
            # 既扫不到 Jetson，又白花十几秒并拖慢桥，所以 AP 模式下一律不扫。
            if _is_ap_addr(self.jetson) or _is_ap_addr(self._last_good[0]):
                # 降噪：这句每轮重发现都会命中，只每 60 s 记一次
                now_ap = time.time()
                if now_ap - getattr(self, "_ap_idle_log_t", 0.0) >= 60.0:
                    self._ap_idle_log_t = now_ap
                    _log(f"[bridge] {self.jetson} 是 Jetson 自建 AP 固定地址：AP 直连模式不扫网段，"
                         f"只等它回来（靶场无网络时扫也扫不到）", flush=True)
                return
            if not SCAN_ENABLED:
                _log("[bridge] 扫网段已禁用（ARMG02_SCAN=0），只等已知地址回来", flush=True)
                return
            now = time.time()
            if now - self._last_scan_at < SCAN_COOLDOWN_S:
                _log(f"[bridge] 上次扫网段才 {now - self._last_scan_at:.0f} s，冷却 {SCAN_COOLDOWN_S:.0f} s 内跳过"
                     f"（避免边扫边卡），{SCAN_COOLDOWN_S - (now - self._last_scan_at):.0f} s 后再扫",
                     flush=True)
                return
            self._last_scan_at = now
            _log(f"[bridge] {self.jetson}:{self.port} 连不通，扫描本机网段找 Jetson…", flush=True)
            found = discover_jetson()
            if not found:
                _log("[bridge] 没扫到 Jetson，等网络恢复后再试", flush=True)
                return
            host, _, port_s = found.partition(":")
            self.jetson, self.port = host, int(port_s or 8888)
            write_jetson_addr(found)
            _log(f"[bridge] 找到 Jetson：{found}（已写回 jetson-addr.txt）", flush=True)
        except Exception as exc:  # noqa: BLE001
            _log(f"[bridge] 重新发现地址失败: {exc}", flush=True)
    def _run_once(self) -> None:
        s = socket.create_connection((self.jetson, self.port), timeout=CONNECT_TIMEOUT_S)
        # 4 s：Jetson 正常每秒都在推遥测，4 s 一个字节都没有说明链路已经死了
        #（切 AP 时旧 TCP 是被静默掐断的，等 10 s 才醒过来会让用户以为"连不上"）
        s.settimeout(4)
        s.sendall(encode_frame(FRAME_CMD_REQ, struct.pack(">H", CMD_TELEMETRY)))
        _log(f"[bridge] 已连 Jetson {self.jetson}:{self.port}，等待遥测", flush=True)
        self.link_up = True
        self._broadcast({"type": "link", "up": True})
        if self.allow_commands:
            # 预热命令连接：第一条按键命令不再付 TCP 握手/网关接受线程的延迟
            try:
                with self._cmd_lock:
                    self._cmd_connect()
            except OSError as exc:
                _log(f"[bridge] 命令连接预热失败: {exc}", flush=True)
        while True:
            head = recv_exact(s, 2)
            if head is None:
                raise OSError("对端关闭")
            total = struct.unpack(">H", head)[0]
            if total == 0 or total > MAX_FRAME:
                raise OSError(f"帧长异常 {total}")
            body = recv_exact(s, total)
            if body is None or not body:
                raise OSError("半帧")
            ftype, payload = body[0], body[1:]
            if ftype != FRAME_TELEMETRY:
                continue
            obj = decode_telemetry(payload)
            if obj is None:
                continue
            # 网关的 hello 帧不带 Jetson 地址：浏览器 REAL.jetsonHost 就永远是空的，
            # 急停/掉电确认同步（直连 Jetson 8899）整条路都发不出去（2026-11-20）。
            # bridge 自己知道地址，这里只补缺省字段，不改帧协议、不改其它字段。
            if obj.get("type") == "hello":
                obj.setdefault("jetson", f"{self.jetson}:{self.port}")
                obj.setdefault("source", "jetson")
            self.rx_count += 1
            self.last_rx_t = time.time()
            now_ns = time.time_ns()
            obj["rx_t"] = now_ns
            kind = obj.get("type")
            if kind == "motor":
                with self._lock:
                    self.motors[int(obj.get("id", 0))] = obj
            elif kind == "imu":
                # 新订阅者进 SSE 时先补一帧最近 IMU，不用等下一拍(20~50 ms)
                with self._lock:
                    self.imus[str(obj.get("role") or "")] = obj
            elif kind == "status":
                self.status = obj
            elif kind == "record":
                with self._lock:
                    self.record = obj
            self._broadcast(obj)

    def _cmd_reader(self, sock: socket.socket) -> None:
        """持久命令连接的后台读线程：只收 0x08 ACK，CAN 推送帧丢弃。"""
        err = "网关命令连接关闭"
        try:
            while True:
                head = recv_exact(sock, 2)
                if head is None:
                    raise OSError(err)
                total = struct.unpack(">H", head)[0]
                if total == 0 or total > MAX_FRAME:
                    raise OSError(f"命令连接帧长异常 {total}")
                frame = recv_exact(sock, total)
                if frame is None or not frame:
                    raise OSError(err)
                if frame[0] != FRAME_CMD_ACK:
                    continue                    # 网关也会把 CAN 推送帧发到这条连接，丢弃
                try:
                    res = json.loads(frame[1:].decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(res, dict):
                    continue
                if res.get("ok") is False:
                    # 0x09 录制等非关节指令的 ACK 也走这条常驻连接，没有 seq/motor_id；
                    # 它们不是网关对 0x07 的拒收，不能混进 cmd_ack。
                    if "seq" not in res and "motor_id" not in res:
                        _log(f"[bridge] 网关回执失败（非关节指令）: {res.get('error')}", flush=True)
                        continue
                    # 把拒收回执推给界面：ok=true 不推（点动 10 Hz，逐条 ACK 会刷屏）。
                    # 字段一律按 ACK 原样转发（拒绝分支的 motor_id/seq 是 0）；kind 从发帧时
                    # 记下的 seq→kind 补，缺失才是 null。
                    kind = res.get("kind")
                    if kind is None:
                        kind = self._lookup_cmd_kind(res.get("seq"))
                    ack = {
                        "type": "cmd_ack",
                        "ok": False,
                        "seq": res.get("seq"),
                        "motor_id": res.get("motor_id"),
                        "kind": kind,
                        "error": res.get("error"),
                    }
                    _log(f"[bridge] 网关拒绝命令 seq={res.get('seq')} kind={kind}: "
                          f"{res.get('error')}", flush=True)
                    self._broadcast(ack)
                else:
                    self._forget_cmd_kind(res.get("seq"))
        except (OSError, ValueError) as exc:
            err = str(exc)
        finally:
            with self._cmd_state_lock:
                # 只有当前连接自己出错时才清空；旧读线程不能把后来新建的连接打掉
                if self._cmd_sock is sock:
                    self._cmd_sock = None
                pending = self._cmd_pending
                self._cmd_pending = {}
            for p in pending.values():
                p["error"] = err
                p["event"].set()
            try:
                sock.close()
            except OSError:
                pass

    def _cmd_connect(self) -> None:
        if self._cmd_sock is not None:
            return
        s = socket.create_connection((self.jetson, self.port), timeout=3)
        s.settimeout(None)
        self._cmd_sock = s
        threading.Thread(target=self._cmd_reader, args=(s,), daemon=True).start()

    def _remember_cmd_kind(self, seq: int, kind) -> None:
        """记下 seq→kind：0x07 的 0x08 ACK 不带 kind，拒收回执要靠这张表补。"""
        try:
            k = int(kind)
        except (TypeError, ValueError):
            return
        now = time.time()
        with self._cmd_state_lock:
            self._last_cmd_kind = k
            self._cmd_kinds[int(seq)] = (now, k)
            if len(self._cmd_kinds) > 128:
                for s in [s for s, (t, _) in self._cmd_kinds.items() if now - t > 10.0]:
                    self._cmd_kinds.pop(s, None)

    def _lookup_cmd_kind(self, seq):
        """按 ACK 的 seq 找当初发出去的 kind；seq=0/缺失时退到最近一条。

        网关拒绝分支回的是 seq=0（gateway_node.py:828 传 0,0），拿不到精确配对，
        所以只用来把 kind 补进给界面的提示，界面不会据此做逐台归因。
        """
        now = time.time()
        with self._cmd_state_lock:
            for s in [s for s, (t, _) in self._cmd_kinds.items() if now - t > 10.0]:
                self._cmd_kinds.pop(s, None)
            try:
                s = int(seq)
            except (TypeError, ValueError):
                s = None
            hit = self._cmd_kinds.get(s) if s is not None else None
            if hit:
                return hit[1]
            return self._last_cmd_kind

    def _forget_cmd_kind(self, seq) -> None:
        """ok=true 的 ACK 到了：这条已经闭环，别再留在表里。"""
        try:
            s = int(seq)
        except (TypeError, ValueError):
            return
        with self._cmd_state_lock:
            self._cmd_kinds.pop(s, None)

    def send_joint_cmd(self, obj: dict) -> dict:
        """发一条语义关节指令(0x07 JSON)；持久连接，写入即返回，不等 ACK。

        每次命令新建 TCP 连接会有 20~100 ms 的握手/线程调度开销（2026-11-11 实测），
        按键点动第一下尤其明显；这里改成一条常驻命令连接 + 后台读 ACK。
        写入即返回：网关了 ok=false 的拒收回执由 _cmd_reader 以 SSE type=cmd_ack 推给界面，
        不阻塞发送；命令是否执行仍看 /arm/cmd_result。
        """
        if not self.allow_commands:
            raise PermissionError("real_bridge 未开启 --allow-commands")
        if not self.link_up or (time.time() - self.last_rx_t) > 2.0:
            raise PermissionError("遥测链路超时，拒绝命令")
        with self._cmd_lock:
            self._cmd_connect()
            with self._cmd_state_lock:
                self.cmd_seq = (self.cmd_seq + 1) & 0xFFFFFFFF
                seq = self.cmd_seq
            obj = dict(obj)
            obj["seq"] = seq
            self._remember_cmd_kind(seq, obj.get("kind"))
            payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            body = bytes([FRAME_JOINT_CMD]) + payload
            sock = self._cmd_sock
            if sock is None:
                raise OSError("网关命令连接不可用")
            try:
                sock.sendall(struct.pack(">H", len(body)) + body)
            except OSError as exc:
                with self._cmd_state_lock:
                    self._cmd_sock = None
                raise OSError(f"网关命令连接发送失败: {exc}") from exc
            return {"ok": True, "seq": seq, "motor_id": obj.get("motor_id"), "sent": True}

    def send_limits(self, obj: dict) -> dict:
        """发软限幅写入(0x0A JSON)并同步等 0x08 ACK；写入寄存器，不碰电机。

        与 /cmd 的常驻连接不同：限幅是一次性写入，必须知道网关/控制器到底收没收到，
        所以走独立短连接同步等 ACK（超时 LIMITS_ACK_TIMEOUT），失败回 ok=false + 原因，
        界面据此报“限位没写进去”，不再把“已写出”当“已生效”。
        不占 _cmd_lock：点动 10 Hz 的常驻连接与发送节奏不受影响。
        """
        if not self.allow_commands:
            raise PermissionError("real_bridge 未开启 --allow-commands")
        if not self.link_up or (time.time() - self.last_rx_t) > 2.0:
            raise PermissionError("遥测链路超时，拒绝限幅写入")
        with self._cmd_state_lock:
            self.cmd_seq = (self.cmd_seq + 1) & 0xFFFFFFFF
            seq = self.cmd_seq
        try:
            # accept_seq0：网关在载荷非法时只能回 seq=0，这种拒收也要如实告诉界面
            return self._send_sync_seq(FRAME_SET_LIMITS, obj, seq, LIMITS_ACK_TIMEOUT,
                                       "限位写入", accept_seq0=True)
        except OSError as exc:
            msg = LIMITS_ACK_TIMEOUT_ERR if isinstance(exc, TimeoutError) else f"限位写入失败：{exc}"
            _log(f"[bridge] {msg} seq={seq}", flush=True)
            return {"ok": False, "error": msg, "seq": seq, "motor_id": obj.get("motor_id")}

    def send_calib(self, obj: dict) -> dict:
        """发零点/偏移标定(0x0B)并同步等 0x08 ACK。

        与 /cmd 不同：标定只写 controller registry，不动电机，适合同步等待结果。
        用独立短连接，避免和持续点动的常驻命令连接抢同一读线程。
        """
        if not self.allow_commands:
            raise PermissionError("real_bridge 未开启 --allow-commands")
        if not self.link_up or (time.time() - self.last_rx_t) > 2.0:
            raise PermissionError("遥测链路超时，拒绝标定")
        with self._cmd_state_lock:
            self.cmd_seq = (self.cmd_seq + 1) & 0xFFFFFFFF
            seq = self.cmd_seq
        body_obj = dict(obj)
        body_obj["seq"] = seq
        payload = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        body = bytes([FRAME_SET_CALIB]) + payload
        s = socket.create_connection((self.jetson, self.port), timeout=3)
        try:
            s.settimeout(15.0)
            s.sendall(struct.pack(">H", len(body)) + body)
            while True:
                head = recv_exact(s, 2)
                if head is None:
                    raise OSError("网关命令连接关闭")
                total = struct.unpack(">H", head)[0]
                if total == 0 or total > MAX_FRAME:
                    raise OSError(f"命令连接帧长异常 {total}")
                frame = recv_exact(s, total)
                if frame is None or not frame:
                    raise OSError("网关命令连接关闭")
                if frame[0] != FRAME_CMD_ACK:
                    continue
                try:
                    res = json.loads(frame[1:].decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(res, dict):
                    continue
                if int(res.get("seq", -1)) != seq:
                    continue
                return res
        finally:
            try:
                s.close()
            except OSError:
                pass

    def _send_sync_frame(self, ftype: int, obj: dict, timeout: float, label: str) -> dict:
        """发一帧 JSON 请求并同步等 0x08 ACK（seq 匹配）。"""
        with self._cmd_state_lock:
            self.cmd_seq = (self.cmd_seq + 1) & 0xFFFFFFFF
            seq = self.cmd_seq
        return self._send_sync_seq(ftype, obj, seq, timeout, label)

    def _send_sync_seq(self, ftype: int, obj: dict, seq: int, timeout: float, label: str,
                       accept_seq0: bool = False) -> dict:
        """按给定 seq 发一帧请求并同步等 0x08 ACK；非 ACK / 别的 seq 一律跳过。

        accept_seq0=True 时也收 seq=0 的 ACK：网关在载荷非法时只能回 0，
        这种拒收比“等到超时”更有信息量。
        """
        body_obj = dict(obj)
        body_obj["seq"] = seq
        payload = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        body = bytes([ftype]) + payload
        s = socket.create_connection((self.jetson, self.port), timeout=3)
        try:
            s.settimeout(timeout)
            s.sendall(struct.pack(">H", len(body)) + body)
            while True:
                head = recv_exact(s, 2)
                if head is None:
                    raise OSError(f"{label}连接被网关关闭")
                total = struct.unpack(">H", head)[0]
                if total == 0 or total > MAX_FRAME:
                    raise OSError(f"{label}连接帧长异常 {total}")
                frame = recv_exact(s, total)
                if frame is None or not frame:
                    raise OSError(f"{label}连接被网关关闭")
                if frame[0] != FRAME_CMD_ACK:
                    continue
                try:
                    res = json.loads(frame[1:].decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(res, dict):
                    continue
                try:
                    ack_seq = int(res.get("seq", -1))
                except (TypeError, ValueError):
                    continue
                if ack_seq != seq and not (accept_seq0 and ack_seq == 0):
                    continue
                return res
        finally:
            try:
                s.close()
            except OSError:
                pass

    def send_registry(self, obj: dict) -> dict:
        """写/删一台电机档案(0x0C)；只写 controller registry，不动电机。"""
        if not self.allow_commands:
            raise PermissionError("real_bridge 未开启 --allow-commands")
        if not self.link_up or (time.time() - self.last_rx_t) > 2.0:
            raise PermissionError("遥测链路超时，拒绝档案写入")
        return self._send_sync_frame(FRAME_SET_REGISTRY, obj, 15.0, "档案写入")

    def send_scan(self, obj: dict) -> dict:
        """总线扫描(0x0D)；只发只读探测，不写任何东西。"""
        if not self.link_up or (time.time() - self.last_rx_t) > 2.0:
            raise PermissionError("遥测链路超时，拒绝扫描")
        return self._send_sync_frame(FRAME_SCAN, obj, 15.0, "扫描")

    def send_safety_reset(self) -> dict:
        """整臂锁定复位(0x0E)；只清 controller 的软件锁，不发运动、不碰电机。

        该不该允许复位由 controller 的 supervisor 判断，拒绝原因放在 ACK 里回给界面。
        """
        if not self.allow_commands:
            raise PermissionError("real_bridge 未开启 --allow-commands")
        if not self.link_up or (time.time() - self.last_rx_t) > 2.0:
            raise PermissionError("遥测链路超时，拒绝复位")
        return self._send_sync_frame(FRAME_SAFETY_RESET, {}, 20.0, "整臂复位")

    def send_rest_fix(self, obj: dict) -> dict:
        """上电参考位核对/修正(0x0F)；只读写 controller 档案里的显示偏移，不发运动。

        apply=false 只核对；apply=true 且网关判定为整数圈丢圈时才写 E4。
        """
        if not self.allow_commands:
            raise PermissionError("real_bridge 未开启 --allow-commands")
        if not self.link_up or (time.time() - self.last_rx_t) > 2.0:
            raise PermissionError("遥测链路超时，拒绝上电位置操作")
        return self._send_sync_frame(FRAME_REST_FIX, obj, 10.0, "上电位置核对")

    def send_record_cmd(self, obj: dict) -> dict:
        """发 IMU 录制控制(0x09 JSON)；只写文件，不经过 controller/运动链。

        走同一条常驻命令连接，写入即返回；真实结果由网关每秒回推的 type="record" 事件更新。
        """
        if not self.link_up or (time.time() - self.last_rx_t) > 2.0:
            raise PermissionError("遥测链路超时，拒绝录制控制")
        with self._cmd_lock:
            self._cmd_connect()
            payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            body = bytes([FRAME_RECORD_CMD]) + payload
            sock = self._cmd_sock
            if sock is None:
                raise OSError("网关命令连接不可用")
            try:
                sock.sendall(struct.pack(">H", len(body)) + body)
            except OSError as exc:
                with self._cmd_state_lock:
                    self._cmd_sock = None
                raise OSError(f"录制控制发送失败: {exc}") from exc
            return {"ok": True, "sent": True, "op": obj.get("op")}

    # ---------- 会话下载到 Windows ----------
    def start_download(self, name: str, dest: str = "") -> dict:
        """从 Jetson input-map-sync(8899) 拉一整段会话（电机帧 + IMU 帧 + channels.json）。

        dest 为空时落到默认根 DOWNLOAD_ROOT/<name>；界面每次弹目录框，选中的就是 dest。
        走独立 HTTP 线程，不占 8888 控制连接；文件名由 Jetson 端递归列目录给出
        （会话里可能有 imu/<时间戳>_imu/base.bin 这种子路径）。
        """
        if not self.link_up:
            return {"ok": False, "error": "遥测链路未连接"}
        name = str(name or "")
        if not name or Path(name).name != name:
            return {"ok": False, "error": "会话名非法"}
        if dest:
            if not os.path.isabs(str(dest)):
                return {"ok": False, "error": "保存目录必须是绝对路径"}
            target = Path(str(dest)) / name
        else:
            # 2026-11-24 用户要求：像 SW 另存为一样「跟着上一次的目录走」，实验时把一堆录制
            # 存在同一个地方，不要每次弹窗。一次都没设过才要求先选。
            last = self._last_dir or str(load_settings().get("download_dir") or "")
            if not last:
                return {"ok": False, "error": "还没有保存目录：先在界面上点『更改目录』选一次"}
            target = Path(last) / name
        with self._download_lock:
            for job, st in self.downloads.items():
                if st.get("session") == name and st.get("state") == "running":
                    return {"ok": True, "job": job, "state": "running", "reused": True}
            job = str(int(time.time() * 1000))
            self.downloads[job] = {
                "job": job, "session": name, "state": "running",
                "done_bytes": 0, "total_bytes": 0, "files": [], "current": "",
                "path": str(target), "error": "", "started": time.time(),
            }
        threading.Thread(target=self._download_session, args=(job, name, str(target)),
                         daemon=True).start()
        return {"ok": True, "job": job, "state": "running", "path": str(target)}

    def download_status(self, job: str) -> dict:
        with self._download_lock:
            st = self.downloads.get(str(job))
            return dict(st) if st else {"ok": False, "error": "下载任务不存在"}

    def list_sessions(self) -> dict:
        """完整会话列表：走 Jetson 8899 的 HTTP，不走遥测帧。

        2026-11-25 用户定：界面要能看全部会话（滚动条翻），不能有「只显示最近 N 个」。
        遥测 record 帧有 4096 字节硬上限，会话一多整帧被网关丢弃，所以列表必须走 HTTP。
        """
        url = f"http://{self.jetson}:8899/api/session-list"
        try:
            with urllib.request.urlopen(url, timeout=8.0) as r:
                data = json.loads(r.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 列表失败不影响遥测
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if not isinstance(data, dict):
            return {"ok": False, "error": "应答不是对象"}
        return data

    def download_dir(self) -> dict:
        """当前保存目录（界面读它，不再每次弹窗）。"""
        d = self._last_dir or str(load_settings().get("download_dir") or "")
        return {"ok": True, "dir": d, "exists": bool(d and os.path.isdir(d))}

    def set_download_dir(self, path: str = "") -> dict:
        """改保存目录；path 为空 = 弹一次原生选择器（用户主动改时才弹）。"""
        path = str(path or "").strip()
        if not path:
            return self.pick_folder()
        if not os.path.isabs(path):
            return {"ok": False, "error": "必须是绝对路径"}
        if not os.path.isdir(path):
            return {"ok": False, "error": "目录不存在：%s" % path}
        self._last_dir = path
        save_settings({"download_dir": path})
        return {"ok": True, "dir": path}

    def pick_folder(self) -> dict:
        """Windows 原生选文件夹对话框（浏览器 file:// 的目录选择器会被系统拦）。

        每次下载都弹一次（用户要求地址自己选），但默认定位到上次选过的目录。
        """
        last = self._last_dir or str(DOWNLOAD_ROOT)
        esc = str(last).replace("'", "''")
        script = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$d.Description = '选择会话保存文件夹'; "
            "$d.SelectedPath = '" + esc + "'; "
            "$d.ShowNewFolderButton = $true; "
            "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { "
            "[Console]::Out.Write($d.SelectedPath) }"
        )
        try:
            # 这里不能用 -WindowStyle Hidden/CREATE_NO_WINDOW：会让 FolderBrowserDialog 一起看不见，
            # 用户只看到界面卡住。PowerShell 控制台会闪一下，但原生文件夹对话框可靠。
            p = subprocess.run(
                ["powershell.exe", "-NoProfile", "-STA", "-WindowStyle", "Normal", "-Command", script],
                capture_output=True, timeout=300,
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
            path = p.stdout.decode("utf-8", "replace").strip()
            if path and os.path.isdir(path):
                self._last_dir = path
                save_settings({"download_dir": path})
                return {"ok": True, "path": path}
            return {"ok": False, "cancelled": True}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"打开文件夹选择器失败: {exc}"}

    def save_dialog(self, name: str) -> dict:
        """Windows 原生「另存为」：文件夹、文件名、保存类型在一次对话框里选。"""
        name = str(name or "imu_session")
        default = (name + ".csv").replace("'", "''")
        lines = [
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)",
            "Add-Type -AssemblyName System.Windows.Forms",
            "$d = New-Object System.Windows.Forms.SaveFileDialog",
            "$d.Title = '导出 IMU 会话'",
            "$d.Filter = 'CSV (Excel, *.csv)|*.csv|JSON (对象数组, *.json)|*.json|JSON Lines (*.jsonl)|*.jsonl|TXT (制表符, *.txt)|*.txt|BIN 原始包 (*.zip)|*.zip'",
            "$d.FilterIndex = 1",
            "$d.AddExtension = $true",
            "$d.OverwritePrompt = $true",
            "$d.FileName = '" + default + "'",
            "$d.InitialDirectory = 'D:\\CodexCache\\ArmGO2_imu'",
            "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {",
            "  @{ path = $d.FileName; filter = $d.FilterIndex } | ConvertTo-Json -Compress",
            "}",
        ]
        try:
            p = subprocess.run(
                ["powershell.exe", "-NoProfile", "-STA", "-WindowStyle", "Normal", "-Command", "\n".join(lines)],
                capture_output=True, timeout=300,
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
            out = p.stdout.decode("utf-8", "replace").strip().splitlines()
            obj = json.loads(out[-1]) if out else {}
            path = str(obj.get("path") or "")
            if not path:
                return {"ok": False, "cancelled": True}
            ext = Path(path).suffix.lower()
            fmt_map = {".csv": "csv", ".json": "json", ".jsonl": "jsonl", ".txt": "txt", ".zip": "bin"}
            fmt = fmt_map.get(ext)
            if not fmt:
                idx = int(obj.get("filter") or 1)
                fmt = ["csv", "json", "jsonl", "txt", "bin"][max(0, min(4, idx - 1))]
                ext = ".zip" if fmt == "bin" else "." + fmt
                path += ext
            return {"ok": True, "path": path, "format": fmt}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"打开另存为对话框失败: {exc}"}

    def start_export(self, name: str, fmt: str, dest: str) -> dict:
        if not self.link_up:
            return {"ok": False, "error": "遥测链路未连接"}
        name = str(name or "")
        fmt = str(fmt or "csv").lower()
        if not name or Path(name).name != name:
            return {"ok": False, "error": "会话名非法"}
        if fmt not in ("csv", "json", "jsonl", "txt", "bin"):
            return {"ok": False, "error": "格式必须是 csv/json/jsonl/txt/bin"}
        if not dest:
            return {"ok": False, "error": "还没有选择保存文件夹"}
        out_path = Path(dest).expanduser()
        if not out_path.is_absolute():
            return {"ok": False, "error": "保存路径必须是绝对路径"}
        with self._download_lock:
            for job, st in self.exports.items():
                if st.get("session") == name and st.get("state") == "running":
                    return {"ok": True, "job": job, "state": "running", "reused": True}
            job = str(int(time.time() * 1000))
            self.exports[job] = {
                "job": job, "session": name, "format": fmt, "state": "running",
                "done_bytes": 0, "total_bytes": 0, "current": "",
                "path": str(out_path), "error": "", "started": time.time(),
            }
        threading.Thread(target=self._export_session, args=(job, name, fmt, str(out_path)),
                         daemon=True).start()
        return {"ok": True, "job": job, "state": "running"}

    def export_status(self, job: str) -> dict:
        with self._download_lock:
            st = self.exports.get(str(job))
            return dict(st) if st else {"ok": False, "error": "导出任务不存在"}

    @staticmethod
    def _http_file_url(host: str, session: str, fn: str) -> str:
        q = urllib.parse.urlencode
        return f"http://{host}:8899/api/imu-file?" + q({"session": session, "file": fn})

    def _export_session(self, job: str, name: str, fmt: str, dest: str) -> None:
        base = f"http://{self.jetson}:8899"
        q = urllib.parse.urlencode
        out_path = Path(dest)
        outdir = out_path.parent
        try:
            with urllib.request.urlopen(base + "/api/imu-files?" + q({"session": name}), timeout=15) as resp:
                listing = json.loads(resp.read().decode("utf-8"))
            files = listing.get("files") or []
            bins = [f for f in files if str(f.get("name") or "").lower().endswith(".bin")]
            if not listing.get("ok") or not bins:
                raise OSError("Jetson 没有返回该会话的 bin 文件")
            total = sum(int(f.get("size") or 0) for f in bins)
            with self._download_lock:
                self.exports[job].update(total_bytes=total, path=str(out_path))
            outdir.mkdir(parents=True, exist_ok=True)
            meta = next((f for f in files if f.get("name") == "meta.json"), None)
            meta_data = b""
            if meta:
                with urllib.request.urlopen(
                        self._http_file_url(self.jetson, name, "meta.json"), timeout=15) as resp:
                    meta_data = resp.read()
                if fmt != "bin":
                    (outdir / (out_path.stem + ".meta.json")).write_bytes(meta_data)
            done = 0
            if fmt == "bin":
                with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
                    if meta_data:
                        zf.writestr("meta.json", meta_data)
                    for f in bins:
                        fn = str(f.get("name") or "")
                        with urllib.request.urlopen(
                                self._http_file_url(self.jetson, name, fn), timeout=30) as resp, \
                                zf.open(fn, "w") as fh:
                            while True:
                                chunk = resp.read(1024 * 1024)
                                if not chunk:
                                    break
                                fh.write(chunk)
                                done += len(chunk)
                                with self._download_lock:
                                    self.exports[job].update(done_bytes=done, current=fn)
            else:
                with open(out_path, "w", encoding="utf-8", newline="") as out:
                    if fmt == "csv":
                        out.write(IMU_CSV_HEADER)
                    elif fmt == "json":
                        out.write("[")
                    elif fmt == "txt":
                        out.write("# role\tt_rel_s\tt_rx_ns\tseq\tt_sys_ms\tax\tay\taz\tgx\tgy\tgz\tqw\tqx\tqy\tqz\tstatus\ttemp\n")
                    first_json = True
                    for f in bins:
                        fn = str(f.get("name") or "")
                        role = fn[:-4] if fn.lower().endswith(".bin") else fn
                        t0 = None
                        carry = b""
                        with urllib.request.urlopen(
                                self._http_file_url(self.jetson, name, fn), timeout=30) as resp:
                            while True:
                                chunk = resp.read(64 * 4096)
                                if not chunk:
                                    break
                                done += len(chunk)
                                carry += chunk
                                n = len(carry) // IMU_RECORD.size
                                for i in range(n):
                                    (t_rx_ns, seq, t_sys_ms, ax, ay, az, gx, gy, gz,
                                     qw, qx, qy, qz, status, temp) = IMU_RECORD.unpack_from(
                                         carry, i * IMU_RECORD.size)
                                    if t0 is None:
                                        t0 = t_rx_ns
                                    t_rel = (t_rx_ns - t0) / 1e9
                                    if fmt == "csv":
                                        out.write(f"{role},{t_rel:.9f},{t_rx_ns},{seq},{t_sys_ms},"
                                                  f"{ax:.9g},{ay:.9g},{az:.9g},{gx:.9g},{gy:.9g},{gz:.9g},"
                                                  f"{qw:.9g},{qx:.9g},{qy:.9g},{qz:.9g},{status},{temp}\n")
                                    elif fmt in ("json", "jsonl"):
                                        item = json.dumps({
                                            "role": role, "t_rel_s": round(t_rel, 9),
                                            "t_rx_ns": int(t_rx_ns), "seq": int(seq),
                                            "t_sys_ms": int(t_sys_ms),
                                            "acc_g": [ax, ay, az], "gyr_dps": [gx, gy, gz],
                                            "quat_wxyz": [qw, qx, qy, qz],
                                            "status": int(status), "temp_c": int(temp),
                                        }, ensure_ascii=False)
                                        if fmt == "json":
                                            out.write(("" if first_json else ",") + item)
                                            first_json = False
                                        else:
                                            out.write(item + "\n")
                                    else:
                                        out.write(f"{role}\t{t_rel:.9f}\t{t_rx_ns}\t{seq}\t{t_sys_ms}\t"
                                                  f"{ax:.9g}\t{ay:.9g}\t{az:.9g}\t{gx:.9g}\t{gy:.9g}\t{gz:.9g}\t"
                                                  f"{qw:.9g}\t{qx:.9g}\t{qy:.9g}\t{qz:.9g}\t{status}\t{temp}\n")
                                carry = carry[n * IMU_RECORD.size:]
                                with self._download_lock:
                                    self.exports[job].update(done_bytes=done, current=fn)
                    if fmt == "json":
                        out.write("]")
            with self._download_lock:
                self.exports[job].update(state="completed", current="", done_bytes=done,
                                         finished=time.time())
            _log(f"[bridge] IMU 导出完成: {out_path} ({fmt})", flush=True)
        except Exception as exc:  # noqa: BLE001
            with self._download_lock:
                self.exports[job].update(state="error", error=str(exc), finished=time.time())
            _log(f"[bridge] IMU 导出失败 {name}: {exc}", flush=True)

    def jetson_api(self, path: str, payload=None, timeout: float = 15) -> dict:
        """直接打 Jetson 8899 的 JSON 小接口（会话回收站/恢复这类不经过 ROS 的操作）。"""
        if not self.link_up:
            return {"ok": False, "error": "遥测链路未连接"}
        url = f"http://{self.jetson}:8899{path}"
        try:
            if payload is None:
                req = urllib.request.Request(url, method="GET")
            else:
                req = urllib.request.Request(
                    url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return json.loads(exc.read().decode("utf-8"))
            except Exception:
                return {"ok": False, "error": f"Jetson 请求失败: HTTP {exc.code}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"Jetson 请求失败: {exc}"}

    def list_trash(self) -> dict:
        """Jetson 会话回收站（~/arm_sessions/_trash）。"""
        return self.jetson_api("/api/session-trash")

    def restore_session(self, trash: str, as_name: str = "") -> dict:
        """把回收站条目恢复回 ~/arm_sessions/<原名>（重名时可用 as 换名）。"""
        return self.jetson_api("/api/session-restore",
                               {"trash": str(trash or ""), "as": str(as_name or "")})

    def purge_session(self, trash: str, confirm: str) -> dict:
        """彻底删除回收站条目（confirm 必须与回收站目录名完全一致）。"""
        return self.jetson_api("/api/session-purge",
                               {"trash": str(trash or ""), "confirm": str(confirm or "")})

    def delete_remote_session(self, name: str) -> dict:
        """把 Jetson ~/arm_sessions/<name> 移入回收站（电机帧+IMU 帧整段）。

        2026-11-25 用户定：这里是「可恢复的删除」，Jetson 侧做 rename 到 _trash/，保留 7 天；
        真正的硬删只能走 /api/session-purge。路径校验与「没收尾的会话拒绝删除」仍在 Jetson 端。
        """
        if not self.link_up:
            return {"ok": False, "error": "遥测链路未连接"}
        name = str(name or "")
        if not name or Path(name).name != name:
            return {"ok": False, "error": "会话名非法"}
        req = urllib.request.Request(
            f"http://{self.jetson}:8899/api/session-delete",
            data=json.dumps({"session": name}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return json.loads(exc.read().decode("utf-8"))
            except Exception:
                return {"ok": False, "error": f"Jetson 删除失败: HTTP {exc.code}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"Jetson 删除失败: {exc}"}

    def _download_session(self, job: str, name: str, dest: str) -> None:
        base = f"http://{self.jetson}:8899"
        q = urllib.parse.urlencode
        outdir = Path(dest)
        try:
            # 先让 Jetson 把原始帧解成 CSV：协议解析的唯一实现是 export_session.py，
            # 电脑侧只读它产出的 CSV；导出失败不挡原始帧下载，但结果会写进 manifest。
            export_info = None
            try:
                req = urllib.request.Request(
                    base + "/api/session-export",
                    data=json.dumps({"session": name}, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=900) as resp:
                    export_info = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                try:
                    export_info = json.loads(exc.read().decode("utf-8"))
                except Exception:
                    export_info = {"ok": False, "error": "HTTP %d" % exc.code}
            except Exception as exc:  # noqa: BLE001 导出失败降级为「只下原始帧」
                export_info = {"ok": False, "error": str(exc)}
            with self._download_lock:
                self.downloads[job]["export"] = export_info
            with urllib.request.urlopen(base + "/api/session-files?" + q({"session": name}),
                                        timeout=30) as resp:
                listing = json.loads(resp.read().decode("utf-8"))
            files = [f for f in (listing.get("files") or []) if f.get("sha256")]
            if not listing.get("ok") or not files:
                raise OSError("Jetson 没有返回该会话的文件清单")
            total = sum(int(f.get("size") or 0) for f in files)
            with self._download_lock:
                self.downloads[job].update(total_bytes=total, files=[])
            outdir.mkdir(parents=True, exist_ok=True)
            done = 0
            manifest = []
            for f in files:
                rel = str(f.get("name") or "")
                parts = [p for p in rel.split("/") if p]
                if not parts or any(p in (".", "..") for p in parts):
                    continue
                url = base + "/api/session-file?" + q({"session": name, "file": rel})
                local = outdir.joinpath(*parts)
                local.parent.mkdir(parents=True, exist_ok=True)
                tmp = local.with_name(local.name + ".part")
                digest = hashlib.sha256()
                got = 0
                with self._download_lock:
                    self.downloads[job]["current"] = rel
                with urllib.request.urlopen(url, timeout=120) as resp, open(tmp, "wb") as fh:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        fh.write(chunk)
                        digest.update(chunk)
                        got += len(chunk)
                        done += len(chunk)
                        with self._download_lock:
                            self.downloads[job]["done_bytes"] = done
                os.replace(tmp, local)
                local_sha = digest.hexdigest()
                remote_sha = str(f.get("sha256") or "")
                item = {"name": rel, "size": got, "sha256_local": local_sha,
                        "sha256_remote": remote_sha, "match": local_sha == remote_sha}
                manifest.append(item)
                with self._download_lock:
                    self.downloads[job]["files"].append(item)
            ok_all = bool(manifest) and len(manifest) == len(files) and all(
                m.get("match") for m in manifest)
            doc = {
                "schema": "armgo2-download-manifest-v1",
                "session": name,
                "source": f"{self.jetson}:8899",
                "downloaded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "root": str(outdir),
                "all_match": ok_all,
                "export": export_info,
                "files": manifest,
            }
            (outdir / "manifest.json").write_text(
                json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
            with self._download_lock:
                self.downloads[job].update(state="completed", current="", done_bytes=done,
                                           finished=time.time(), all_match=ok_all,
                                           mismatch=[m["name"] for m in manifest if not m["match"]])
            _log(f"[bridge] 会话已下载并逐文件核对: {outdir} 全部一致={ok_all}", flush=True)
        except Exception as exc:  # noqa: BLE001 下载线程不能把桥带崩
            with self._download_lock:
                self.downloads[job].update(state="error", error=str(exc), finished=time.time())
            _log(f"[bridge] 会话下载失败 {name}: {exc}", flush=True)

    def snapshot_events(self) -> list[dict]:
        with self._lock:
            motors = list(self.motors.values())
            imus = list(self.imus.values())
            status = self.status
        evs = [{"type": "hello", "source": "real_bridge", "jetson": f"{self.jetson}:{self.port}"}]
        evs.append({"type": "link", "up": self.link_up})
        evs.extend(motors)
        evs.extend(imus)
        if status:
            evs.append(status)
        if self.record:
            evs.append(self.record)
        return evs


class Handler(BaseHTTPRequestHandler):
    hub: Hub = None  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 少噪声：只在错误时打
        pass

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?")[0] == "/health":
            body = json.dumps({
                "source": "real_bridge",
                "jetson": f"{self.hub.jetson}:{self.hub.port}",
                "link_up": self.hub.link_up,
                "motors": len(self.hub.motors),
                "allow_commands": self.hub.allow_commands,
                "record": self.hub.record,
                "rx": self.hub.rx_count,
                "last_rx_age_s": (round(time.time() - self.hub.last_rx_t, 3)
                                  if self.hub.last_rx_t else None),
            }, ensure_ascii=False).encode()
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/record/trash":
            res = self.hub.list_trash()
            body = json.dumps(res, ensure_ascii=False).encode()
            self.send_response(200 if res.get("ok") else 502)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/record/sessions":
            res = self.hub.list_sessions()
            _log("[bridge] 会话列表请求 -> ok=%s 条数=%d err=%s"
                 % (res.get("ok"), len(res.get("sessions") or []), res.get("error", "")), flush=True)
            body = json.dumps(res, ensure_ascii=False).encode()
            self.send_response(200 if res.get("ok") else 502)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/record/download":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            job = (q.get("job") or [""])[0]
            res = self.hub.download_status(job)
            body = json.dumps(res, ensure_ascii=False).encode()
            self.send_response(200 if res.get("ok", True) is not False else 404)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/record/export":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            job = (q.get("job") or [""])[0]
            res = self.hub.export_status(job)
            body = json.dumps(res, ensure_ascii=False).encode()
            self.send_response(200 if res.get("ok", True) is not False else 404)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/record/save-dialog":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            name = (q.get("name") or [""])[0]
            res = self.hub.save_dialog(name)
            body = json.dumps(res, ensure_ascii=False).encode()
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/record/download-dir":
            res = self.hub.download_dir()
            body = json.dumps(res, ensure_ascii=False).encode()
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/record/pick-folder":
            res = self.hub.pick_folder()
            body = json.dumps(res, ensure_ascii=False).encode()
            self.send_response(200 if res.get("ok") else 200)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/state":
            # 整臂状态快照（给界面自检/无头验证用）：控制器档位与锁定原因都在 status 里。
            st = self.hub.status or {}
            body = json.dumps({
                "link_up": self.hub.link_up,
                "allow_commands": self.hub.allow_commands,
                "status": st,
                "motors": {str(k): {"deg": v.get("deg"), "online": bool(v.get("online")),
                                    "err": v.get("err")}
                           for k, v in sorted(self.hub.motors.items())},
            }, ensure_ascii=False).encode()
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] == "/events":
            self._sse()
            return
        self.send_response(404)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/record/download-dir":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                res = self.hub.set_download_dir(str(obj.get("dir") or ""))
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200 if res.get("ok") else 400
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/record/download":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                res = self.hub.start_download(str(obj.get("name") or ""),
                                              str(obj.get("dest") or ""))
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200 if res.get("ok") else 409
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/record/export":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                res = self.hub.start_export(str(obj.get("name") or ""), str(obj.get("format") or "csv"),
                                            str(obj.get("dest") or ""))
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200 if res.get("ok") else 409
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/record/restore":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                res = self.hub.restore_session(str(obj.get("trash") or ""), str(obj.get("as") or ""))
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200 if res.get("ok") else 409
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/record/purge":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                res = self.hub.purge_session(str(obj.get("trash") or ""), str(obj.get("confirm") or ""))
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200 if res.get("ok") else 409
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/record/delete":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                res = self.hub.delete_remote_session(str(obj.get("name") or ""))
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200 if res.get("ok") else 409
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/record":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                op = str(obj.get("op") or "")
                if op not in ("start", "stop", "sessions", "keep", "status"):
                    raise ValueError("op 必须是 start/stop/sessions/keep/status")
                res = self.hub.send_record_cmd(obj)
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200
            except PermissionError as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 403
            except (ValueError, TypeError, json.JSONDecodeError, OSError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/calib":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                mid = int(obj.get("motor_id", 0))
                if not (1 <= mid <= 32):
                    raise ValueError("motor_id 非法")
                calib = float(obj.get("calib_deg"))
                if calib != calib or abs(calib) == float("inf"):
                    raise ValueError("calib_deg 非法")
                res = self.hub.send_calib({"motor_id": mid, "calib_deg": calib})
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200 if res.get("ok") else 409
            except PermissionError as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 403
            except (ValueError, TypeError, json.JSONDecodeError, OSError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/registry":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                op = str(obj.get("op") or "set")
                if op == "remove":
                    mid = int(obj.get("motor_id", 0))
                    if not (1 <= mid <= 32):
                        raise ValueError("motor_id 非法")
                    req = {"op": "remove", "motor_id": mid}
                elif op == "set":
                    entry = obj.get("entry")
                    if not isinstance(entry, dict):
                        raise ValueError("entry 必须是对象")
                    mid = int(entry.get("id", 0))
                    if not (1 <= mid <= 32):
                        raise ValueError("entry.id 非法")
                    req = {"op": "set", "entry": entry}
                else:
                    raise ValueError("op 必须是 set/remove")
                res = self.hub.send_registry(req)
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200 if res.get("ok") else 409
            except PermissionError as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 403
            except (ValueError, TypeError, json.JSONDecodeError, OSError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/scan":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                start = int(obj.get("start_id", 1))
                end = int(obj.get("end_id", 32))
                if not (1 <= start <= end <= 32):
                    raise ValueError("扫描范围非法（1~32）")
                res = self.hub.send_scan({"start_id": start, "end_id": end})
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200 if res.get("ok") else 409
            except PermissionError as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 403
            except (ValueError, TypeError, json.JSONDecodeError, OSError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/reset":
            # 整臂锁定复位：只清控制器软件锁，不发运动、不碰电机。
            try:
                res = self.hub.send_safety_reset()
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200 if res.get("ok") else 409
            except PermissionError as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 403
            except (ValueError, TypeError, OSError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/rest/fix":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                mid = int(obj.get("motor_id", 0))
                if not (1 <= mid <= 32):
                    raise ValueError("motor_id 非法")
                res = self.hub.send_rest_fix({"motor_id": mid,
                                              "apply": bool(obj.get("apply", False))})
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200 if res.get("ok") else 409
            except PermissionError as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 403
            except (ValueError, TypeError, json.JSONDecodeError, OSError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/limits":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                obj = json.loads(self.rfile.read(n).decode("utf-8"))
                if not isinstance(obj, dict):
                    raise ValueError("body must be object")
                mid = int(obj.get("motor_id", 0))
                if not (1 <= mid <= 32):
                    raise ValueError("motor_id 非法")
                def _lim(k):
                    v = obj.get(k)
                    return None if v is None or v == "" else float(v)
                cmd = {"motor_id": mid,
                       "lim_min_deg": _lim("lim_min_deg"), "lim_max_deg": _lim("lim_max_deg"),
                       "lim_max_spd": _lim("lim_max_spd"), "lim_max_iq": _lim("lim_max_iq")}
                res = self.hub.send_limits(cmd)
                body = json.dumps(res, ensure_ascii=False).encode()
                code = 200
            except PermissionError as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 403
            except (ValueError, TypeError, json.JSONDecodeError, OSError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                code = 400
            self.send_response(code)
            self._cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path != "/cmd":
            self.send_response(404)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            obj = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(obj, dict):
                raise ValueError("body must be object")
            mid = int(obj.get("motor_id", 0))
            kind = int(obj.get("kind", 0))
            if not (1 <= mid <= 32) or kind not in (1, 2, 3, 4, 5, 6, 7):
                raise ValueError("motor_id/kind 非法")
            cmd = {"motor_id": mid, "kind": kind,
                   "deg": float(obj.get("deg", 0.0)),
                   "spd_dps": float(obj.get("spd_dps", 0.0))}
            res = self.hub.send_joint_cmd(cmd)
            body = json.dumps(res, ensure_ascii=False).encode()
            code = 200 if res.get("ok") else 409
        except PermissionError as exc:
            body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
            code = 403
        except (ValueError, TypeError, json.JSONDecodeError, OSError) as exc:
            body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
            code = 400
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sse(self) -> None:
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = self.hub.subscribe()
        try:
            self.wfile.write(b"retry: 1000\n\n")
            for ev in self.hub.snapshot_events():
                self._send_event(ev)
            self.wfile.flush()
            while True:
                try:
                    line = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self.wfile.write(f"data: {line}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.hub.unsubscribe(q)

    def _send_event(self, obj: dict) -> None:
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        self.wfile.write(f"data: {line}\n\n".encode())


def _read_addr_conf() -> str | None:
    """读同目录 jetson-addr.txt 的第一行非注释（host:port）；读不到返回 None。

    2026-11-23 换网踩坑：bridge 原来把 Jetson 地址写死在 --jetson 默认值里，换网后如果不带参数直接
    起桥，就会一直连旧 IP（日志 [bridge] 本次断连: timed out），界面 F5 也救不回来。所以没显式给
    --jetson 时先读配置，配置也没有才退回实验室旧地址。
    """
    conf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jetson-addr.txt")
    try:
        with open(conf, "r", encoding="utf-8") as fp:
            for line in fp:
                s = line.strip()
                if s and not s.startswith("#"):
                    return s
    except OSError:
        pass
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description="只读遥测桥: Jetson TCP → 浏览器 SSE")
    ap.add_argument("--jetson", default=None,
                    help="Jetson tcp_gateway 地址 (默认读同目录 jetson-addr.txt；没有就报错，不猜 IP)")
    ap.add_argument("--listen", default="127.0.0.1:8899",
                    help="本机 HTTP 监听地址 (默认 127.0.0.1:8899，只绑本机)")
    ap.add_argument("--allow-commands", action="store_true",
                    help="允许 POST /cmd 发送语义关节指令；不加则整桥只读")
    args = ap.parse_args()
    if not args.jetson:
        args.jetson = _read_addr_conf() or ""
    if not args.jetson:
        # 不猜 IP：靶场有三种网络形态，猜错只会连到一个不存在的主机上白等超时。
        _log("[bridge] 没有可用的 Jetson 地址：先双击 V2\\找Jetson.bat 自动发现，"
              "或在 V2\\jetson-addr.txt 里填一行 host:port", flush=True)
        raise SystemExit(2)
    host, _, port_s = args.jetson.partition(":")
    lhost, _, lport_s = args.listen.partition(":")
    hub = Hub(host, int(port_s or 8888), allow_commands=args.allow_commands)
    Handler.hub = hub
    threading.Thread(target=hub.run_forever, daemon=True).start()
    srv = ThreadingHTTPServer((lhost, int(lport_s or 8899)), Handler)
    srv.daemon_threads = True
    mode = "可发语义指令" if args.allow_commands else "只读"
    _log(f"[bridge] SSE 监听 http://{lhost}:{lport_s}/events  ({mode})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass




# ---------- 换网/切 AP 后的地址重新发现（与 demo_launcher.py 同一套判据） ----------
def read_addr_conf() -> str | None:
    """读同目录 jetson-addr.txt 的第一条非注释行（host:port）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jetson-addr.txt")
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                t = line.strip()
                if t and not t.startswith("#"):
                    return t
    except OSError:
        pass
    return None


def write_jetson_addr(addr: str) -> None:
    """保留注释行，只替换第一条非注释行；没有就追加。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jetson-addr.txt")
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return
    out: list[str] = []
    done = False
    for line in lines:
        if not done and line.strip() and not line.strip().startswith("#"):
            out.append(addr)
            done = True
        else:
            out.append(line)
    if not done:
        out.append(addr)
    # 2026-11-25：改成临时文件 + os.replace 原子替换。桥与启动器都会写这个文件，
    # 直接覆盖写有窗口期，另一边正好读到半截就会把地址判成非法、去全网扫描。
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def probe_gateway(host: str, port: int = 8888, timeout: float = 0.35) -> bool:
    """连上并订阅一帧遥测，收到数据才算真网关。帧头长度含类型字节。"""
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            payload = b"\x0a\x20"
            s.sendall((len(payload) + 1).to_bytes(2, "big") + b"\x01" + payload)
            s.settimeout(2.0)
            return len(s.recv(4096)) > 0
    except OSError:
        return False


def local_subnets() -> list[str]:
    """本机 IPv4 所在 /24 前缀（排除回环与 169.254 链路本地）。"""
    out: list[str] = []
    try:
        txt = subprocess.run(["ipconfig"], capture_output=True, text=True,
                             encoding="gbk", errors="replace", timeout=5,
                             creationflags=CREATE_NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return out
    import re
    for m in re.finditer(r"IPv4[^\d]*?(\d+\.\d+\.\d+)\.\d+", txt):
        prefix = m.group(1)
        if prefix.startswith("127.") or prefix.startswith("169.254."):
            continue
        if prefix not in out:
            out.append(prefix)
    return out


def _is_ap_addr(host: str) -> bool:
    """host 是否是 Jetson 自建 AP 的固定地址（192.168.50.1）。"""
    return (host or "") in JETSON_AP_CANDIDATES


def discover_jetson(timeout_s: float = 12.0) -> str | None:
    """扫本机所有 /24 网段的 8888，返回第一个真网关。"""
    prefixes = local_subnets()
    if not prefixes:
        return None
    found: str | None = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        futures = {
            pool.submit(probe_gateway, f"{p}.{i}", 8888): f"{p}.{i}"
            for p in prefixes for i in range(1, 255)
        }
        for fut in concurrent.futures.as_completed(futures, timeout=timeout_s):
            try:
                if fut.result():
                    found = f"{futures[fut]}:8888"
                    break
            except Exception:
                continue
        for fut in futures:
            fut.cancel()
    return found


if __name__ == "__main__":
    main()
