"""test_bridge_ack.py —— real_bridge 回执收口的离线单测（只用标准库 unittest）。

覆盖 2026-11-18 task-1「网关/桥回执收口」：
  (a) _cmd_reader 把网关 ok=false 的 0x08 ACK 以 SSE type=cmd_ack 广播，字段原样带出；
      0x07 的 ACK 本来不带 kind，kind 由 real_bridge 发帧时记的 seq→kind 补上；
  (b) 非 ACK 帧（遥测 / CAN 推送）、ok=true 的 ACK、非关节 ACK（录制）都不广播；
  (c) send_limits 同步等 0x08 ACK：
      - 本机一次性 TCP server 回 ok=true → 返回网关/控制器的 ACK（ok/motor_id/seq 都在）；
      - 回 ok=false → 原样把拒收原因带回界面（ok=false + error）；
      - 不回 ACK → 2.0 s 超时后返回 ok=false（不再“写入即成功”）。

不连真机、不碰 Jetson、不启服务：socketpair 与 127.0.0.1 的一次性 server 而已。
"""
from __future__ import annotations

import json
import os
import socket
import struct
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
V2 = os.path.dirname(HERE)
if V2 not in sys.path:
    sys.path.insert(0, V2)

import real_bridge  # noqa: E402


def _recv_frame(conn: socket.socket):
    """读一整帧（2 B 长度 + body）；对端关闭返回 None。"""
    head = real_bridge.recv_exact(conn, 2)
    if head is None:
        return None
    total = struct.unpack(">H", head)[0]
    if total == 0 or total > real_bridge.MAX_FRAME:
        return None
    body = real_bridge.recv_exact(conn, total)
    if body is None or not body:
        return None
    return body[0], body[1:]


class _OneShotGateway:
    """本机一次性 TCP server：收一帧请求，用 reply(ftype, req) 决定回什么。"""

    def __init__(self, reply):
        self.reply = reply
        self.frames = []
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(1)
        self._srv.settimeout(8.0)
        self.host, self.port = self._srv.getsockname()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        conn = None
        try:
            conn, _ = self._srv.accept()
            conn.settimeout(8.0)
            got = _recv_frame(conn)
            if got is None:
                return
            ftype, payload = got
            req = json.loads(payload.decode("utf-8"))
            self.frames.append({"type": ftype, "req": req})
            out = self.reply(ftype, req)
            if out is not None:
                raw = json.dumps(out, ensure_ascii=False).encode("utf-8")
                conn.sendall(real_bridge.encode_frame(real_bridge.FRAME_CMD_ACK, raw))
        except (OSError, ValueError):
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            try:
                self._srv.close()
            except OSError:
                pass

    def join(self, timeout: float = 10.0) -> None:
        self._thread.join(timeout)


class CmdReaderAckTest(unittest.TestCase):
    """(a)(b) 常驻命令连接的读线程 → SSE 广播。"""

    def setUp(self) -> None:
        self.hub = real_bridge.Hub("127.0.0.1", 1, allow_commands=True)
        self.events: list[dict] = []
        self.acked = threading.Event()

        def fake_broadcast(obj: dict) -> None:
            self.events.append(obj)
            if obj.get("type") == "cmd_ack":
                self.acked.set()

        self.hub._broadcast = fake_broadcast            # type: ignore[method-assign]
        self.srv_sock, self.peer = socket.socketpair()
        self.thread = threading.Thread(target=self.hub._cmd_reader,
                                       args=(self.srv_sock,), daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        try:
            self.peer.close()
        except OSError:
            pass
        self.thread.join(2.0)
        try:
            self.srv_sock.close()
        except OSError:
            pass

    def _feed(self, ftype: int, body: bytes) -> None:
        self.peer.sendall(real_bridge.encode_frame(ftype, body))

    def _acks(self) -> list[dict]:
        return [e for e in self.events if e.get("type") == "cmd_ack"]

    def test_reject_ack_broadcast_with_fields(self) -> None:
        """(a) ok=false 的 0x08 ACK → type=cmd_ack，seq/motor_id/error 原样带出。"""
        self.hub._remember_cmd_kind(17, 4)              # 发帧时记下的 kind
        self._feed(real_bridge.FRAME_CMD_ACK, json.dumps({
            "ok": False, "error": "allow_joint_cmd=false", "motor_id": 3, "seq": 17,
        }).encode("utf-8"))
        self.assertTrue(self.acked.wait(2.0), "没有收到 cmd_ack 广播")
        ack = self._acks()[0]
        self.assertIs(ack["ok"], False)
        self.assertEqual(ack["seq"], 17)
        self.assertEqual(ack["motor_id"], 3)
        self.assertEqual(ack["kind"], 4)                # ACK 不带 kind，靠 seq→kind 补
        self.assertEqual(ack["error"], "allow_joint_cmd=false")

    def test_reject_ack_without_seq_hits_zero(self) -> None:
        """真实网关拒绝分支回 seq=0/motor_id=0：值按 ACK 转发，kind 用最近一条补。"""
        self.hub._last_cmd_kind = 6
        self._feed(real_bridge.FRAME_CMD_ACK, json.dumps({
            "ok": False, "error": "allow_joint_cmd=false", "motor_id": 0, "seq": 0,
        }).encode("utf-8"))
        self.assertTrue(self.acked.wait(2.0))
        ack = self._acks()[0]
        self.assertEqual(ack["seq"], 0)
        self.assertEqual(ack["motor_id"], 0)
        self.assertEqual(ack["kind"], 6)
        self.assertEqual(ack["error"], "allow_joint_cmd=false")

    def test_non_ack_and_ok_ack_ignored(self) -> None:
        """(b) 遥测帧、CAN 推送帧、ok=true 的 ACK、非关节 ACK 都不广播。"""
        self.hub._remember_cmd_kind(18, 1)
        self._feed(real_bridge.FRAME_TELEMETRY, b'\x01{"type":"motor","id":1}')
        self._feed(0x20, b"")
        self._feed(real_bridge.FRAME_CMD_ACK, json.dumps({
            "ok": True, "error": "", "motor_id": 3, "seq": 18}).encode("utf-8"))
        # 录制 ACK（0x09）与关节指令共用这条连接，没有 seq/motor_id，不能混进 cmd_ack
        self._feed(real_bridge.FRAME_CMD_ACK, json.dumps({
            "ok": False, "error": "imu_daemon 控制口不可用"}).encode("utf-8"))
        time.sleep(0.3)
        self.assertEqual(self._acks(), [])


class SendLimitsSyncTest(unittest.TestCase):
    """(c) /limits 同步等 0x08 ACK。"""

    LIMITS = {"motor_id": 5, "lim_min_deg": -10.0, "lim_max_deg": 10.0,
              "lim_max_spd": 20.0, "lim_max_iq": None}

    def setUp(self) -> None:
        self.hub = real_bridge.Hub("127.0.0.1", 1, allow_commands=True)

    def _point_at(self, gw: _OneShotGateway) -> None:
        self.hub.jetson = gw.host
        self.hub.port = gw.port
        self.hub.link_up = True
        self.hub.last_rx_t = time.time()

    def test_ack_ok_returns_gateway_receipt(self) -> None:
        gw = _OneShotGateway(lambda ftype, req: {
            "kind": "limits", "ok": True, "error": "",
            "motor_id": req["motor_id"], "seq": req["seq"]})
        self._point_at(gw)
        res = self.hub.send_limits(dict(self.LIMITS))
        gw.join()
        self.assertIs(res["ok"], True, res)
        self.assertEqual(res["motor_id"], 5)
        self.assertEqual(len(gw.frames), 1)
        self.assertEqual(gw.frames[0]["type"], real_bridge.FRAME_SET_LIMITS)
        self.assertEqual(res["seq"], gw.frames[0]["req"]["seq"])
        self.assertEqual(gw.frames[0]["req"]["lim_min_deg"], -10.0)

    def test_reject_returns_ok_false_with_reason(self) -> None:
        gw = _OneShotGateway(lambda ftype, req: {
            "kind": "limits", "ok": False, "error": "controller /set_limits 不在线",
            "motor_id": req["motor_id"], "seq": req["seq"]})
        self._point_at(gw)
        res = self.hub.send_limits(dict(self.LIMITS))
        gw.join()
        self.assertIs(res["ok"], False, res)
        self.assertEqual(res["error"], "controller /set_limits 不在线")
        self.assertIn("seq", res)

    def test_bad_payload_seq0_is_reported_not_timed_out(self) -> None:
        """网关载荷非法只能回 seq=0：也应当立刻把拒收原因交回，而不是等超时。"""
        gw = _OneShotGateway(lambda ftype, req: {
            "kind": "limits", "ok": False, "error": "bad_payload", "motor_id": 0, "seq": 0})
        self._point_at(gw)
        t0 = time.monotonic()
        res = self.hub.send_limits(dict(self.LIMITS))
        elapsed = time.monotonic() - t0
        gw.join()
        self.assertIs(res["ok"], False, res)
        self.assertEqual(res["error"], "bad_payload")
        self.assertLess(elapsed, 1.5, "seq=0 的拒收不该等到超时")

    def test_timeout_returns_ok_false(self) -> None:
        def slow_reply(ftype, req):
            time.sleep(2.5)                             # 网关/控制器不回执
            return None

        gw = _OneShotGateway(slow_reply)
        self._point_at(gw)
        t0 = time.monotonic()
        res = self.hub.send_limits(dict(self.LIMITS))
        elapsed = time.monotonic() - t0
        gw.join()
        self.assertIs(res["ok"], False, res)
        self.assertEqual(res["error"], real_bridge.LIMITS_ACK_TIMEOUT_ERR)
        self.assertIsNotNone(res["seq"])
        self.assertGreaterEqual(elapsed, real_bridge.LIMITS_ACK_TIMEOUT * 0.9)
        self.assertLess(elapsed, 4.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
