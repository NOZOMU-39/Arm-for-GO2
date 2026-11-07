# -*- coding: utf-8 -*-
"""设备与系统层的小工具（厂商无关，纯标准库；Windows 上也能导入，便于单测）。

为什么单列一个模块：daemon 要判断"这台设备还在不在、掉线后回来了没有"，
这属于**设备拓扑**问题，不属于任何一家 IMU 的协议；放在 imu_core 里，
将来换厂家、换平台都不用改。daemon 依赖它，而 daemon 会 import termios
（Linux 专有），所以这些纯函数不能留在 daemon 里，否则 Windows 上没法测。
"""
import os


def port_from_sysfs(path):
    """从 sysfs 真实路径里取 USB 物理端口号（`1-3.2` 这种），取不到返回 None。

    /sys/class/tty/ttyUSB2/device 的真身形如

        /sys/devices/platform/3610000.usb/usb1/1-3/1-3.2/1-3.2:1.0/ttyUSB2/tty/ttyUSB2

    端口号是那个"带冒号且以数字开头"的路径段的前半部分（`1-3.2:1.0` -> `1-3.2`）。
    为什么按这个规则：Linux 的 USB 接口节点一律叫 <端口>:<配置>.<接口号>，
    而盘符（`C:`）、其它带冒号的东西不以数字开头，天然被排除。
    """
    if not path:
        return None
    for part in str(path).replace("\\", "/").split("/"):
        if ":" in part and part[:1].isdigit():
            return part.split(":")[0]
    return None


def usb_port_of(dev):
    """当前设备节点（如 `/dev/ttyUSB2`）对应的 USB 物理端口；节点不存在返回 None。"""
    link = os.path.join("/sys/class/tty", os.path.basename(dev), "device")
    try:
        return port_from_sysfs(os.path.realpath(link))
    except OSError:
        return None
