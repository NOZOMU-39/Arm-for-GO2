"""real_bridge.py —— 只读遥测桥（P6.1）：Jetson TCP 8888 → 浏览器 SSE

为什么需要它：
  demo 是纯 HTML/JS，浏览器不能开原始 TCP；这个桥是唯一一条到 Jetson 的 TCP 连接，
  把 0x06 遥测帧转成 SSE 事件流，界面用 EventSource 订阅。

只读红线（2026-11-10 用户要求）：
  - 本桥只发送「订阅遥测」命令，从不发送 CAN 帧、从不发运动指令；
  - Jetson 侧遥测模式同时以 allow_can_send=false 启动网关，误发也会被丢。

用法：
  python real_bridge.py                      # 连 192.168.31.114:8888，听 127.0.0.1:8899
  python real_bridge.py --jetson 192.168.31.114:8888 --listen 127.0.0.1:8899

浏览器端：
  EventSource("http://127.0.0.1:8899/events")
  事件 data 为 JSON：{"type":"motor"|"status"|"hello"|"link", ...}

依赖：仅标准库（http.server / socket / queue / threading）。
"""
from __future__ import annotations

import argparse
import json
import queue
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FRAME_TELEMETRY = 0x06
FRAME_CMD_REQ = 0x01
CMD_TELEMETRY = 0x0A20
MAX_FRAME = 4096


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

    def __init__(self, jetson: str, port: int):
        self.jetson = jetson
        self.port = port
        self._lock = threading.Lock()
        self._clients: set[queue.Queue] = set()
        self.link_up = False
        self.motors: dict[int, dict] = {}
        self.status: dict | None = None
        self.last_rx_t: float = 0.0
        self.rx_count = 0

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
            try:
                self._run_once()
            except (OSError, TimeoutError) as exc:
                print(f"[bridge] 上游断开: {exc}", flush=True)
            self.link_up = False
            self._broadcast({"type": "link", "up": False})
            time.sleep(backoff)
            backoff = min(5.0, backoff * 1.5)

    def _run_once(self) -> None:
        s = socket.create_connection((self.jetson, self.port), timeout=5)
        s.settimeout(10)
        s.sendall(encode_frame(FRAME_CMD_REQ, struct.pack(">H", CMD_TELEMETRY)))
        print(f"[bridge] 已连 Jetson {self.jetson}:{self.port}，等待遥测", flush=True)
        self.link_up = True
        self._broadcast({"type": "link", "up": True})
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
            self.rx_count += 1
            self.last_rx_t = time.time()
            now_ns = time.time_ns()
            obj["rx_t"] = now_ns
            kind = obj.get("type")
            if kind == "motor":
                with self._lock:
                    self.motors[int(obj.get("id", 0))] = obj
            elif kind == "status":
                self.status = obj
            self._broadcast(obj)

    def snapshot_events(self) -> list[dict]:
        with self._lock:
            motors = list(self.motors.values())
        evs = [{"type": "hello", "source": "real_bridge", "jetson": f"{self.jetson}:{self.port}"}]
        evs.append({"type": "link", "up": self.link_up})
        evs.extend(motors)
        if self.status:
            evs.append(self.status)
        return evs


class Handler(BaseHTTPRequestHandler):
    hub: Hub = None  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 少噪声：只在错误时打
        pass

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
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
        if self.path.split("?")[0] == "/events":
            self._sse()
            return
        self.send_response(404)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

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


def main() -> None:
    ap = argparse.ArgumentParser(description="只读遥测桥: Jetson TCP → 浏览器 SSE")
    ap.add_argument("--jetson", default="192.168.31.114:8888",
                    help="Jetson tcp_gateway 地址 (默认 192.168.31.114:8888)")
    ap.add_argument("--listen", default="127.0.0.1:8899",
                    help="本机 HTTP 监听地址 (默认 127.0.0.1:8899，只绑本机)")
    args = ap.parse_args()
    host, _, port_s = args.jetson.partition(":")
    lhost, _, lport_s = args.listen.partition(":")
    hub = Hub(host, int(port_s or 8888))
    Handler.hub = hub
    threading.Thread(target=hub.run_forever, daemon=True).start()
    srv = ThreadingHTTPServer((lhost, int(lport_s or 8899)), Handler)
    srv.daemon_threads = True
    print(f"[bridge] SSE 监听 http://{lhost}:{lport_s}/events  (只读)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
