# -*- coding: utf-8 -*-
"""设备拓扑工具的单测（纯逻辑，不需要硬件，Windows 也能跑）。

跑法：cd src/imu_core && python -m unittest discover -s test -t . -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from imu_core.sysinfo import port_from_sysfs  # noqa: E402


class TestPortFromSysfs(unittest.TestCase):
    """USB 重枚举后 ttyUSB 编号会变（实测 ttyUSB0 -> ttyUSB2），靠物理口找回同一台设备，
    所以这个解析必须认对，且不能被 Windows 盘符之类的冒号骗到。"""

    def test_typical_path(self):
        p = ("/sys/devices/platform/3610000.usb/usb1/1-3/1-3.2/1-3.2:1.0/"
             "ttyUSB2/tty/ttyUSB2")
        self.assertEqual(port_from_sysfs(p), "1-3.2")

    def test_deep_hub_path(self):
        p = ("/sys/devices/platform/3610000.usb/usb1/1-3/1-3.3/1-3.3.2/1-3.3.2:1.0/"
             "ttyUSB0")
        self.assertEqual(port_from_sysfs(p), "1-3.3.2")

    def test_windows_drive_letter_not_mistaken(self):
        p = "C:\\sys\\usb1\\1-3\\1-3.4\\1-3.4:1.0\\ttyUSB1"
        self.assertEqual(port_from_sysfs(p), "1-3.4")

    def test_no_usb_segment(self):
        self.assertIsNone(port_from_sysfs("/sys/class/tty/ttyUSB0/device"))
        self.assertIsNone(port_from_sysfs(""))
        self.assertIsNone(port_from_sysfs(None))

    def test_leading_non_digit_is_ignored(self):
        self.assertIsNone(port_from_sysfs("/some/where/abc:1.0/ttyUSB1"))


if __name__ == "__main__":
    unittest.main()
