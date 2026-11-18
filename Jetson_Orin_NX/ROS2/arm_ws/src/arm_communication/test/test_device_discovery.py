# -*- coding: utf-8 -*-
"""离线验证设备路径自动发现：不写死 USBCAN 路径，多块时不静默选错。

全部用临时目录里的假设备名，不碰真机 /dev：
    python -m pytest test/test_device_discovery.py -q
"""
import sys
import types
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2]      # .../arm_ws/src
sys.path.insert(0, str(SRC / "arm_communication"))
sys.path.insert(0, str(SRC / "arm_protocol"))

from arm_communication import device as device_mod
from arm_communication import runner as runner_mod
from arm_communication import self_calibration as calib_mod
from arm_communication.device import CanDevice, discover_devices, resolve_device


@pytest.fixture()
def fake_dev_dir(tmp_path, monkeypatch):
    """把扫描口径指到临时目录，测试不依赖也不会触碰真机 /dev。"""
    monkeypatch.setattr(device_mod, "DEVICE_GLOBS", (str(tmp_path / "pcanusb*"),))
    return tmp_path


def _touch(dirpath: Path, *names: str) -> None:
    for name in names:
        (dirpath / name).write_text("", encoding="utf-8")


def _fake_linux_modules(monkeypatch) -> list:
    """Windows 上也能跑：替掉 fcntl 与 can_bridge.pcan_chardev，只记录打开的路径。"""
    fcntl = types.ModuleType("fcntl")
    fcntl.LOCK_EX = 2
    fcntl.LOCK_NB = 4
    fcntl.flock = lambda fd, op: None
    monkeypatch.setitem(sys.modules, "fcntl", fcntl)

    opened: list = []

    class PcanChardev(object):
        def __init__(self, path, baud):
            self.path = path
            self.baud = baud

        def open(self):
            opened.append(self.path)

        def close(self):
            pass

    chardev = types.ModuleType("can_bridge.pcan_chardev")
    chardev.PCAN_BAUD_1M = 0x0014
    chardev.PcanChardev = PcanChardev
    monkeypatch.setitem(sys.modules, "can_bridge.pcan_chardev", chardev)
    return opened


# ---- 扫描：按名字排序，空目录不炸 ---------------------------------------
def test_discover_sorted_by_name_not_numeric(fake_dev_dir):
    # 编号不固定：7 与 32/33 混在一起时按**字符串**排序，且不假设 32 一定存在
    _touch(fake_dev_dir, "pcanusb33", "pcanusb7", "pcanusb32", "other")
    found = [Path(p).name for p in discover_devices()]
    assert found == ["pcanusb32", "pcanusb33", "pcanusb7"]


def test_discover_empty_returns_empty_list(fake_dev_dir):
    assert discover_devices() == []          # 返回空，不抛异常、不是 None


# ---- 解析：显式覆盖 / 唯一自动 / 0 与多块报错 ---------------------------
def test_explicit_device_still_overrides_discovery(fake_dev_dir):
    _touch(fake_dev_dir, "pcanusb32")
    assert resolve_device("/dev/pcanusb99") == "/dev/pcanusb99"


def test_resolve_single_device_is_adopted(fake_dev_dir):
    _touch(fake_dev_dir, "pcanusb41")
    expected = str(fake_dev_dir / "pcanusb41")
    assert resolve_device(None) == expected
    assert resolve_device("") == expected
    assert resolve_device("auto") == expected
    assert resolve_device("AUTO") == expected


def test_resolve_no_device_raises_clear_error(fake_dev_dir):
    with pytest.raises(RuntimeError) as excinfo:
        resolve_device(None)
    msg = str(excinfo.value)
    assert "未发现 CAN 设备" in msg
    assert "--device" in msg               # 明确告诉用户怎么覆盖
    assert "pcanusb*" in msg               # 说明扫描口径


def test_resolve_multiple_devices_refuses_to_guess(fake_dev_dir):
    _touch(fake_dev_dir, "pcanusb32", "pcanusb33")
    with pytest.raises(RuntimeError) as excinfo:
        resolve_device("auto")
    msg = str(excinfo.value)
    assert "pcanusb32" in msg and "pcanusb33" in msg   # 列出全部候选
    assert "--device" in msg


# ---- CanDevice：open() 才解析，没设备时在碰驱动之前报错 -----------------
def test_can_device_open_resolves_auto(fake_dev_dir, monkeypatch, tmp_path):
    _touch(fake_dev_dir, "pcanusb41")
    opened = _fake_linux_modules(monkeypatch)
    # 锁文件在 Linux 上是 /tmp/arm_communication_<dev>.lock；这里换成本地临时文件，
    # 让 Windows 也能跑（生产路径不变）。
    monkeypatch.setattr(device_mod, "LOCK_DIR", str(tmp_path))
    monkeypatch.setattr(device_mod, "_lock_path",
                        lambda path: str(tmp_path / "can.lock"))
    monkeypatch.setattr(device_mod, "_foreign_holders", lambda path: [])

    dev = CanDevice()
    dev.open()
    try:
        assert dev.dev_path == str(fake_dev_dir / "pcanusb41")
        assert opened == [dev.dev_path]
    finally:
        dev.close()


def test_can_device_open_without_device_fails_before_driver(fake_dev_dir):
    # 故意不 mock fcntl/chardev：没设备时必须在导入驱动之前就给出本层的清楚报错
    dev = CanDevice("auto")
    with pytest.raises(RuntimeError) as excinfo:
        dev.open()
    assert "未发现 CAN 设备" in str(excinfo.value)


# ---- CLI：--device 默认不再写死 -----------------------------------------
def test_runner_cli_device_default_is_auto():
    assert runner_mod._build_parser().parse_args([]).device is None
    assert runner_mod._build_parser().parse_args(
        ["--device", "/dev/x"]).device == "/dev/x"


def test_self_calibration_cli_device_default_is_auto():
    assert calib_mod._build_parser().parse_args([]).device is None
    assert calib_mod._build_parser().parse_args(
        ["--device", "/dev/x"]).device == "/dev/x"


def test_runner_main_exits_cleanly_when_no_device(monkeypatch):
    def _no_device(_arg):
        raise RuntimeError("未发现 CAN 设备：扫描 /dev/pcanusb* 为空。")

    monkeypatch.setattr(runner_mod, "resolve_device", _no_device)
    with pytest.raises(SystemExit) as excinfo:
        runner_mod.main([])
    assert "未发现 CAN 设备" in str(excinfo.value)


# ---- 静态：三个入口里不许再出现写死的设备路径 ---------------------------
@pytest.mark.parametrize("name", ["device.py", "runner.py", "self_calibration.py"])
def test_source_has_no_hardcoded_device_path(name):
    text = (SRC / "arm_communication" / "arm_communication" / name).read_text(
        encoding="utf-8")
    assert "pcanusb32" not in text
    assert "pcanusb33" not in text
    assert "DEFAULT_DEVICE" not in text
