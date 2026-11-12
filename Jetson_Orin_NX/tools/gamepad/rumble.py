"""手柄连接提示：evdev 力反馈振动（纯标准库，无第三方依赖）。

为什么单独一个文件：js0（legacy joystick）不提供力反馈，振动要走同一台设备的
event 节点，而且"能不能振"因手柄/驱动而异——比如 Flydigi 这类在 Linux 下以
Xbox 360 兼容柄出现的接收器，evdev 能力位里 EV_FF/FF_RUMBLE 是 0，上传效果
直接 EINVAL。所以这里把"找 event 节点 → 探测能力 → 上传效果 → 播脉冲"封在一起，
调用方拿到失败原因就安静跳过，不影响手柄控制本身。

振动图案（连接提示）：三下短促脉冲（140 ms 振 / 120 ms 停），与手柄上电时
固件自己那一长下明显不同。
"""
import fcntl
import os
import struct
import time

EV_FF = 0x15
FF_RUMBLE = 0x50
JS_DEV = "/dev/input/js0"
EVIOCSFF = 0x40304580      # _IOW('E', 0x80, struct ff_effect)，ff_effect 在 64 位下 48 字节
EVIOCRMFF = 0x40044581     # _IOW('E', 0x81, int)
EVIOCGBIT = 0x80000000 | (8 << 16) | (ord("E") << 8) | (0x20 + EV_FF)   # 读 8 字节 FF 能力位


def event_node_for(js_dev=JS_DEV):
    """js0 对应的 event 节点：同一 sysfs 目录里的 eventN。"""
    try:
        base = os.path.realpath("/sys/class/input/%s/device" % os.path.basename(js_dev))
        for name in sorted(os.listdir(base)):
            if name.startswith("event") and name[5:].isdigit():
                return "/dev/input/" + name
    except OSError:
        pass
    return None


class Rumbler:
    """一个手柄的振动通道；构造失败时 ok=False，error 里是给人看的原因。"""

    def __init__(self, event_node=None, strong=0x8000, weak=0x4000):
        self.fd = None
        self.effect = None
        self.error = ""
        node = event_node or event_node_for()
        if not node:
            self.error = "找不到手柄的 event 节点"
            return
        try:
            self.fd = os.open(node, os.O_RDWR | os.O_NONBLOCK)
        except OSError as exc:
            self.error = "打不开 %s：%s" % (node, exc)
            self.fd = None
            return
        try:
            bits = bytearray(8)
            fcntl.ioctl(self.fd, EVIOCGBIT, bits, True)
        except OSError as exc:
            self.error = "读不到力反馈能力：%s" % exc
            self.close()
            return
        # 能力位全 0 = 这个手柄在 Linux 下没有任何力反馈（Flydigi 这类 X360 兼容柄常见）。
        # 非 0 时仍以 EVIOCSFF 是否成功为准，避免个别驱动位图不全。
        if not any(bits):
            self.error = "设备不支持力反馈（EVIOCGBIT ff=0）"
            self.close()
            return
        buf = bytearray(48)
        struct.pack_into("<HhHHHHH", buf, 0, FF_RUMBLE, -1, 0, 0, 0, 0, 0)
        struct.pack_into("<HH", buf, 16, strong, weak)
        try:
            fcntl.ioctl(self.fd, EVIOCSFF, buf, True)
        except OSError as exc:
            self.error = "上传振动效果失败：%s" % exc
            self.close()
            return
        self.effect = struct.unpack_from("<h", buf, 2)[0]

    @property
    def ok(self):
        return self.fd is not None and self.effect is not None

    def _write(self, code, value):
        # struct input_event（64 位）：timeval 16 字节 + type/code/value
        os.write(self.fd, struct.pack("<qqHHi", 0, 0, EV_FF, code, value))

    def pulse(self, ms=140):
        if not self.ok:
            return False
        try:
            self._write(self.effect, 1)
            time.sleep(max(0.0, ms / 1000.0))
            self._write(self.effect, 0)
            return True
        except OSError as exc:
            self.error = "播放振动失败：%s" % exc
            return False

    def close(self):
        if self.fd is None:
            return
        try:
            if self.effect is not None:
                fcntl.ioctl(self.fd, EVIOCRMFF, struct.pack("<i", self.effect), True)
        except OSError:
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.fd = None


def connect_feedback(pulses=3, ms=140, gap=0.12):
    """连接成功提示：三下短脉冲。返回 (ok, 说明)。"""
    r = Rumbler()
    if not r.ok:
        return False, r.error
    try:
        for i in range(int(pulses)):
            if not r.pulse(ms):
                return False, r.error
            if i != int(pulses) - 1:
                time.sleep(max(0.0, gap))
        return True, "已播 %d 下振动" % int(pulses)
    finally:
        r.close()
