# -*- coding: utf-8 -*-
"""PEAK chardev 后端（/dev/pcanusbN）。

为什么有它：netdev（SocketCAN）版 pcan 8.20.0 在高流量下会在
pcan_netdev_rx 崩溃（2026-11-10 两次 Oops 实锤）；chardev 走另一条收发路径，
同负载 30Hz/台、180s 已验证不崩。本模块把 chardev 包装成与 CanSocket 相同的
open/send/recv/close 接口，供 can_bridge 切换后端，不动 ROS 话题与上层。

chardev ABI（来自 /usr/include/pcan.h）：
  TPCANInit {u16 wBTR0BTR1; u8 ucCANMsgType; u8 ucListenOnly}  -> PCAN_INIT(_IOWR)
  TPCANMsg  {u32 ID; u8 MSGTYPE; u8 LEN; u8 DATA[8]}           -> PCAN_WRITE_MSG(_IOW)
  TPCANRdMsg{TPCANMsg Msg; u32 dwTime; u16 wUsec}              -> PCAN_READ_MSG(_IOR)
⚠ 直接 read()/write() 是文本/旧接口；必须用上述 ioctl，否则收到的是 ASCII 文本。
"""
import ctypes
import fcntl
import os
import select
import struct

PCAN_MAGIC = ord("z")
PCAN_INIT = 0xC0000000 | (4 << 16) | (PCAN_MAGIC << 8) | 0x80
PCAN_WRITE_MSG = 0x40000000 | (16 << 16) | (PCAN_MAGIC << 8) | 0x81
PCAN_READ_MSG = 0x80000000 | (24 << 16) | (PCAN_MAGIC << 8) | 0x82
PCAN_BAUD_1M = 0x0014
MSGTYPE_STANDARD = 0x00
MSGTYPE_STATUS = 0x80


class _Init(ctypes.Structure):
    _fields_ = [("wBTR0BTR1", ctypes.c_uint16),
                ("ucCANMsgType", ctypes.c_uint8),
                ("ucListenOnly", ctypes.c_uint8)]


class _Msg(ctypes.Structure):
    _fields_ = [("ID", ctypes.c_uint32),
                ("MSGTYPE", ctypes.c_uint8),
                ("LEN", ctypes.c_uint8),
                ("DATA", ctypes.c_uint8 * 8)]


class _RdMsg(ctypes.Structure):
    _fields_ = [("Msg", _Msg),
                ("dwTime", ctypes.c_uint32),
                ("wUsec", ctypes.c_uint16),
                ("_pad", ctypes.c_uint16)]   # 对齐到 24B，与内核 sizeof(TPCANRdMsg) 一致


class PcanChardev:
    """chardev 通道；异常用 OSError（bridge 统一按 CanError 处理时再包一层）。"""

    def __init__(self, dev="/dev/pcanusb32", baud=PCAN_BAUD_1M):
        self.dev = dev
        self.iface = dev
        self._baud = baud
        self.fd = -1

    def open(self):
        self.fd = os.open(self.dev, os.O_RDWR | os.O_NONBLOCK)
        init = _Init(self._baud, MSGTYPE_STANDARD, 0)
        fcntl.ioctl(self.fd, PCAN_INIT, init)

    def close(self):
        if self.fd >= 0:
            try:
                os.close(self.fd)
            finally:
                self.fd = -1

    def send(self, can_id, data):
        m = _Msg()
        m.ID = can_id
        m.MSGTYPE = MSGTYPE_STANDARD
        d = bytes(data)[:8]
        m.LEN = len(d)
        for i, b in enumerate(d):
            m.DATA[i] = b
        fcntl.ioctl(self.fd, PCAN_WRITE_MSG, m)

    def recv(self, timeout=0.05):
        got = self.recv_ts(timeout)
        if got is None:
            return None
        return got[0], got[1]

    def recv_ts(self, timeout=0.05):
        """收一帧 → (can_id, data, t_driver_ns)。

        `t_driver_ns` 来自驱动 `TPCANRdMsg.dwTime`(ms) + `wUsec`(µs)，是**驱动侧**
        的时间基（不是 CLOCK_MONOTONIC）。要跟 IMU/系统时钟对齐，需先测两者偏置与抖动，
        见 `Jetson_Orin_NX/tools/diag/dwtime_probe.py`。
        """
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return None
        while True:
            rd = _RdMsg()
            try:
                fcntl.ioctl(self.fd, PCAN_READ_MSG, rd, True)
            except OSError:
                return None
            if rd.Msg.MSGTYPE & MSGTYPE_STATUS:
                continue
            n = rd.Msg.LEN
            t_ns = int(rd.dwTime) * 1_000_000 + int(rd.wUsec) * 1_000
            return int(rd.Msg.ID), bytes(rd.Msg.DATA[:n]), t_ns, int(rd.dwTime), int(rd.wUsec)
