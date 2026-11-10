# -*- coding: utf-8 -*-
"""imu_ros_node：把 daemon 的双路原始记录发布成 ROS 2 话题。

设计要点（M4）：
- 不自己开串口：串口由常驻 daemon 独占（一根总线只允许一个主），本节点只是
  Unix socket 的订阅者。这样录制、状态查询、ROS 发布看的是同一份数据。
- 时间戳用记录里的 t_rx_ns（同机 CLOCK_MONOTONIC 接收时刻），换算到 ROS 时间时
  加一个启动时测定的 wall/mono 偏移——不要用帧内 system_time（u32 毫秒、24h 回绕）。
- 录制仍全速 1 kHz，话题默认降频到 200 Hz（可配），避免订阅端被淹没。
- 单位换算：文件里存 g 与 deg/s，ROS 里必须是 m/s² 与 rad/s。
"""
import json
import math
import os
import socket
import struct
import sys
import time

import rclpy
from rclpy.node import Node
from sensor_msgs.msg import Imu
from std_msgs.msg import String

from imu_core.quality import Quality

G_TO_MS2 = 9.80665
DEG_TO_RAD = math.pi / 180.0

REC = struct.Struct("<QII3f3f4fHb5x")   # imu-record-v1 的 64 字节记录
RECORD_SIZE = REC.size
ROLES = {0: "muzzle", 1: "base"}


class ImuRosNode(Node):
    def __init__(self):
        super().__init__("imu_ros_node")
        self.declare_parameter("socket_path", "~/.local/share/imu/ctl.sock")
        self.declare_parameter("publish_rate_hz", 200.0)
        self.declare_parameter("frame_prefix", "imu")
        self.declare_parameter("orientation_variance", 0.001)
        self.declare_parameter("angular_variance", 1e-4)
        self.declare_parameter("linear_variance", 4e-4)

        self.sock_path = os.path.expanduser(
            self.get_parameter("socket_path").value)
        self.publish_rate = float(self.get_parameter("publish_rate_hz").value)
        prefix = self.get_parameter("frame_prefix").value
        v_or = float(self.get_parameter("orientation_variance").value)
        v_ang = float(self.get_parameter("angular_variance").value)
        v_lin = float(self.get_parameter("linear_variance").value)

        self.pubs = {}
        for role in ROLES.values():
            topic = "/%s/%s/data_raw" % (prefix, role)
            self.pubs[role] = self.create_publisher(Imu, topic, 10)
            self.get_logger().info("发布 %s（frame_id=%s_%s_link）"
                                   % (topic, prefix, role))
        self.frame_ids = {r: "%s_%s_link" % (prefix, r) for r in ROLES.values()}

        # 状态话题（M4 附加）：64 B 记录里有温度/main_status/seq，但 sensor_msgs/Imu
        # 装不下这些字段。这里低频发 JSON，供 tcp_gateway 合并进界面遥测；
        # 不改动 data_raw 话题、不改记录格式，也不影响采集/录制速率。
        self.declare_parameter("status_hz", 5.0)
        self.status_hz = max(0.5, float(self.get_parameter("status_hz").value))
        self.status_pubs = {}
        for role in ROLES.values():
            topic = "/%s/%s/status" % (prefix, role)
            self.status_pubs[role] = self.create_publisher(String, topic, 10)
            self.get_logger().info("发布 %s（JSON：温度/质量位/uuid）" % topic)
        self.uuids = {}
        self.daemon_rate = 0.0
        self._last_status_t = {r: 0.0 for r in ROLES.values()}

        # 协方差：先给数据手册的噪声量级，P3 标定后再换实测值
        self.cov = {"orientation": self._diag(v_or, v_or, v_or),
                    "angular": self._diag(v_ang, v_ang, v_ang),
                    "linear": self._diag(v_lin, v_lin, v_lin)}

        self.sock = None
        self.buf = bytearray()
        self.count = {r: 0 for r in ROLES.values()}
        self.sent = {r: 0 for r in ROLES.values()}
        self.step = {r: 1 for r in ROLES.values()}
        self.wall_off_ns = time.time_ns() - time.monotonic_ns()
        self.connect()

    @staticmethod
    def _diag(a, b, c):
        m = [0.0] * 9
        m[0], m[4], m[8] = a, b, c
        return m

    def connect(self):
        while rclpy.ok():
            s = None
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(10.0)
                s.connect(self.sock_path)
                s.sendall(b'{"cmd": "subscribe"}\n')
                # 应答是第一行 JSON，后面紧跟二进制流；两者可能落在同一个 recv 里。
                # 必须按第一个换行切，不能要求整块以换行结尾（2026-11-11 开机竞态实锤：
                # ACK+二进制同包时旧写法会一直读二进制、永远等不到结尾换行）。
                head = b""
                deadline = time.monotonic() + 10.0
                while b"\n" not in head:
                    if time.monotonic() > deadline:
                        raise OSError("等待 subscribe 应答超时")
                    chunk = s.recv(4096)
                    if not chunk:
                        raise OSError("daemon 在应答前关闭了连接")
                    head += chunk
                    if len(head) > 65536:
                        raise OSError("subscribe 应答过长")
                line, rest = head.split(b"\n", 1)
                info = json.loads(line.decode("utf-8"))
                rate = float(info.get("rate_hz") or 1000)
                self.daemon_rate = rate
                step = max(1, int(round(rate / self.publish_rate)))
                for r in ROLES.values():
                    self.step[r] = step
                s.setblocking(True)
                self.sock = s
                self.buf.clear()
                self.buf.extend(rest)
                self.get_logger().info(
                    "已订阅 daemon（源 %d Hz → 发布 %.0f Hz，每 %d 帧取 1）"
                    % (rate, self.publish_rate, step))
                self.query_uuids()
                return
            except (OSError, ValueError) as exc:
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
                self.get_logger().warn("连不上 daemon（%s），2 s 后重试：%s"
                                       % (self.sock_path, exc))
                time.sleep(2.0)

    def query_uuids(self):
        """一次性查 daemon status，拿 role→UUID（subscribe 应答里没有）。

        失败不影响数据面：uuid 只是给界面显示/核对身份用。
        """
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(2.0)
            s.connect(self.sock_path)
            s.sendall(b'{"cmd": "status"}\n')
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            s.close()
            info = json.loads(buf.decode("utf-8").split("\n")[0])
            for d in info.get("devices", []):
                ident = str(d.get("identity") or "")
                role = d.get("role")
                if ident.startswith("uuid:") and role in ROLES.values():
                    self.uuids[role] = ident[5:]
        except (OSError, ValueError):
            pass

    def poll(self, timeout=0.05):
        if self.sock is None:
            self.connect()
            return 0
        try:
            self.sock.settimeout(timeout)
            chunk = self.sock.recv(65536)
        except socket.timeout:
            return 0
        except OSError as exc:
            self.get_logger().error("订阅断开：%s（重连）" % exc)
            self.sock = None
            return 0
        if not chunk:
            self.get_logger().warn("daemon 关闭了订阅，重连")
            self.sock = None
            return 0
        self.buf += chunk
        n = 0
        off = 0
        size = 1 + RECORD_SIZE
        while len(self.buf) - off >= size:
            idx = self.buf[off]
            rec = bytes(self.buf[off + 1:off + size])
            off += size
            role = ROLES.get(idx)
            if role is None:
                continue
            n += 1
            self.count[role] += 1
            if self.count[role] % self.step[role] == 0:
                self.publish_one(role, rec)
        if off:
            del self.buf[:off]
        return n

    def publish_one(self, role, rec):
        (t_ns, seq, t_sys, ax, ay, az, gx, gy, gz,
         qw, qx, qy, qz, status, temp) = REC.unpack(rec)
        msg = Imu()
        msg.header.stamp = rclpy.time.Time(
            nanoseconds=int(t_ns + self.wall_off_ns)).to_msg()
        msg.header.frame_id = self.frame_ids[role]
        msg.orientation.w = qw
        msg.orientation.x = qx
        msg.orientation.y = qy
        msg.orientation.z = qz
        msg.orientation_covariance = self.cov["orientation"]
        msg.angular_velocity.x = gx * DEG_TO_RAD
        msg.angular_velocity.y = gy * DEG_TO_RAD
        msg.angular_velocity.z = gz * DEG_TO_RAD
        msg.angular_velocity_covariance = self.cov["angular"]
        msg.linear_acceleration.x = ax * G_TO_MS2
        msg.linear_acceleration.y = ay * G_TO_MS2
        msg.linear_acceleration.z = az * G_TO_MS2
        msg.linear_acceleration_covariance = self.cov["linear"]
        self.pubs[role].publish(msg)
        self.sent[role] += 1

        # 低频状态：温度/质量位/序号/uuid，随 0x06 遥测进界面；5 Hz 足够
        now = time.monotonic()
        if now - self._last_status_t[role] >= 1.0 / self.status_hz:
            self._last_status_t[role] = now
            q = Quality.from_status(status)
            self.status_pubs[role].publish(String(data=json.dumps({
                "role": role,
                "uuid": self.uuids.get(role),
                "t_rx_ns": int(t_ns),
                "temp": int(temp),
                "status": int(status),
                "acc_sat": bool(q.acc_sat),
                "gyr_sat": bool(q.gyr_sat),
                "static": bool(q.static),
                "utc_unsync": bool(q.utc_unsync),
                "sout_pulse": bool(q.sout_pulse),
                "seq": int(seq),
                "rate_hz": int(round(self.daemon_rate or 0)),
            }, ensure_ascii=False)))


def main(argv=None):
    rclpy.init(args=argv)
    node = ImuRosNode()
    try:
        while rclpy.ok():
            got = node.poll()
            rclpy.spin_once(node, timeout_sec=0.0)
            if got == 0:
                time.sleep(0.005)
    except KeyboardInterrupt:
        pass
    finally:
        if node.sock is not None:
            try:
                node.sock.close()
            except OSError:
                pass
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main(sys.argv[1:])
