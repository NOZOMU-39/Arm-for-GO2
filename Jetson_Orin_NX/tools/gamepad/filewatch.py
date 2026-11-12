"""目录级 inotify 监视（纯标准库，ctypes 调 libc），给"只做配置"的热加载用。

为什么不用轮询：配置变更本身是事件，inotify 由内核推送，不需要周期性 stat。
为什么监视目录而不是文件：同步服务/编辑器常"写临时文件再 rename"替换，监视文件
会随 inode 一起失效；监视目录则 rename、删除重建都能收到。
"""
import ctypes
import os
import select
import socket
import struct
import threading

IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200

MASK = (IN_MODIFY | IN_ATTRIB | IN_CLOSE_WRITE | IN_MOVED_FROM |
        IN_MOVED_TO | IN_CREATE | IN_DELETE)

_EVENT = struct.Struct("iIII")  # wd, mask, cookie, len


class DirWatch:
    """监视目录，只对 names 里的文件名回调 on_change(name)（在后台线程里调用）。"""

    def __init__(self, directory, names, on_change):
        self.directory = directory
        self.names = set(names)
        self.on_change = on_change
        self.fd = -1
        self.wd = -1
        self._stop = threading.Event()
        self._thread = None
        self._libc = ctypes.CDLL("libc.so.6", use_errno=True)

    def start(self):
        fd = self._libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, "inotify_init1 失败: %s" % os.strerror(err))
        wd = self._libc.inotify_add_watch(fd, self.directory.encode("utf-8"), MASK)
        if wd < 0:
            err = ctypes.get_errno()
            os.close(fd)
            raise OSError(err, "inotify_add_watch 失败: %s" % os.strerror(err))
        self.fd = fd
        self.wd = wd
        self._thread = threading.Thread(target=self._run, name="dirwatch", daemon=True)
        self._thread.start()
        return self

    def close(self):
        self._stop.set()
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1

    def _run(self):
        while not self._stop.is_set():
            try:
                ready, _, _ = select.select([self.fd], [], [], 0.5)
            except (OSError, ValueError):
                return
            if not ready:
                continue
            try:
                data = os.read(self.fd, 8192)
            except OSError:
                return
            off = 0
            while off + _EVENT.size <= len(data):
                _wd, _mask, _cookie, length = _EVENT.unpack_from(data, off)
                raw = data[off + _EVENT.size: off + _EVENT.size + length]
                name = raw.split(b"\0", 1)[0].decode("utf-8", "replace")
                off += _EVENT.size + length
                if name and name in self.names:
                    try:
                        self.on_change(name)
                    except Exception:  # noqa: BLE001
                        pass


NETLINK_KOBJECT_UEVENT = 15


class UdevWatch:
    """监听内核 uevent（netlink），用于设备插拔。

    为什么不用 inotify 听 /dev/input：devtmpfs 上的设备节点是内核直接产生的，
    建/删节点不会像普通文件那样上报 inotify 事件，实测收不到；netlink uevent
    由内核主动推送 add/remove，可靠且同样是事件驱动。
    """

    def __init__(self, names, on_event):
        self.names = set(names)
        self.on_event = on_event      # on_event(action, name)，action 为 add/remove
        self.sock = None
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_KOBJECT_UEVENT)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        sock.bind((0, 1))
        sock.settimeout(0.5)
        self.sock = sock
        self._thread = threading.Thread(target=self._run, name="udevwatch", daemon=True)
        self._thread.start()
        return self

    def close(self):
        self._stop.set()
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _run(self):
        while not self._stop.is_set():
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                return
            head = data.split(b"\0", 1)[0].decode("utf-8", "replace")
            action, _, path = head.partition("@")
            name = path.rsplit("/", 1)[-1]
            if action in ("add", "remove") and name in self.names:
                try:
                    self.on_event(action, name)
                except Exception:  # noqa: BLE001
                    pass
