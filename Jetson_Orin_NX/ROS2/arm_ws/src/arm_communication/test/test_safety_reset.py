# -*- coding: utf-8 -*-
"""SafetyReset 回归（2026-11-18 P3-B 任务 1）。

背景：runner 的 SafetySupervisor 只要**单台**静默/连续缺轮就闩锁，而
ArmSupervisor 只在**全失联 ≥2s** 时进 LOCKED。旧实现的 _on_safety_reset 先调
supervisor.reset()，非 LOCKED 直接失败——于是"安全层已闩锁、supervisor 未锁"
这种最常见的事故后状态，界面上有复位按钮却永远清不掉。

本文件用伪 rclpy 真构造 CommNode（不打开任何设备、不起线程），覆盖：
  1) read_only 仍拒绝；
  2) supervisor LOCKED 时仍走 supervisor.reset（含"曾在线电机必须全部在线"）；
  3) supervisor 未锁但安全层闩锁时，清 runner 闩锁并 ok=true；
  4) 通信证据不退化：一台都不在线时拒绝，且两条闩锁不会只清一条。

    python -m pytest test/test_safety_reset.py -q
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
SRC = PKG.parent
# 只插本仓的包目录，**不插整个 src**：src 下还有 arm_interfaces（ROS 生成包），
# 整目录插入会让源码目录遮蔽 install 里生成好的 arm_interfaces（srv 解析成
# namespace package → unknown location），测试在 Jetson 上就永远收集失败。
for _p in (str(HERE), str(PKG), str(SRC / "arm_protocol"),
           str(SRC / "can_bridge"), str(SRC / "arm_controller")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fake_ros  # noqa: E402  (必须先装伪模块，再 import node)

fake_ros.install()

from arm_communication.node import CommNode                       # noqa: E402
from arm_controller.supervisor import MODE_LOCKED, MODE_MANUAL     # noqa: E402
from arm_interfaces.srv import SafetyReset                         # noqa: E402

REGISTRY = [
    {"id": 1, "name": "手腕Roll", "proto": "V3", "gear": 1, "dir": 1, "E0": 0.0,
     "limMinDeg": -91.0, "limMaxDeg": 91.0, "v9cSemantics": "angle"},
    {"id": 2, "name": "手腕Yaw", "proto": "V43", "gear": 1, "dir": 1, "E4": 0.0,
     "limMinDeg": -40.0, "limMaxDeg": 94.0},
    {"id": 3, "name": "小臂", "proto": "V43", "gear": 1, "dir": 1, "E4": 0.0,
     "limMinDeg": -171.5, "limMaxDeg": 77.0},
    {"id": 4, "name": "手腕Pitch", "proto": "V44", "gear": 1, "dir": 1, "E4": 0.0,
     "limMinDeg": -124.0, "limMaxDeg": 85.0},
]


class FakePool:
    """纯内存总线：记录每一帧，绝不碰 /dev。"""

    def __init__(self):
        self.tx = []
        self.bus = "/dev/fake32"

    def set_devices(self, devices=None):
        return None

    def open_all(self):
        return {}

    def rescan(self, *a, **k):
        return {}

    def paths(self):
        return [self.bus]

    def send(self, path, can_id, data):
        self.tx.append((path, int(can_id), bytes(data)))
        return time.monotonic_ns()

    def collect(self, timeout=0.0):
        return []

    def down(self):
        return {}

    def stats(self):
        return {}

    def close(self):
        return None


@pytest.fixture()
def make_node(tmp_path, monkeypatch):
    def _factory(allow_write=True):
        reg = tmp_path / "registry.json"
        reg.write_text(json.dumps(REGISTRY, ensure_ascii=False), encoding="utf-8")
        fake_ros.install({
            "registry": str(reg),
            "profile": str(tmp_path / "no_profile.json"),
            "device": "auto",
            "blackbox": False,
            "record": False,
            "allow_write": bool(allow_write),
            "state_hz": 30.0,
            "status_hz": 1.0,
        })
        fake_ros.set_ok(True)
        monkeypatch.setattr(CommNode, "_run", lambda self, *a, **k: {})
        node = CommNode()
        node.runner.pool = FakePool()
        node.runner.assigned.mapping = {int(m["id"]): "/dev/fake32" for m in REGISTRY}
        return node

    return _factory


def _feed(node, mids=(1, 2, 3, 4), deg=21.33):
    """喂 0x9C 角度帧：刷新 views[*].last_recv_ts（在线窗口用它算 online_ids）。"""
    t_ns = time.monotonic_ns()
    for mid in mids:
        node._on_reply(int(mid), {"cmd": 0x9C,
                                  "values": {"spd": 0.0, "iq": 0.0,
                                             "ang": float(deg) if mid == 4 else 0.0}},
                       t_ns)


def _call(node):
    req = SafetyReset.Request()
    resp = SafetyReset.Response()
    return node._on_safety_reset(req, resp)


# ---- 1. 只读栈仍拒绝 -------------------------------------------------------
def test_read_only_still_rejected(make_node):
    node = make_node(allow_write=False)
    out = _call(node)
    assert out.ok is False
    assert "只读" in out.msg


# ---- 2. supervisor 已 LOCKED：沿用原路径（曾在线电机必须全部在线） --------
def test_supervisor_locked_uses_supervisor_reset(make_node):
    node = make_node()
    _feed(node)                              # 四台都在线
    node.supervisor.mode = MODE_LOCKED
    node.supervisor.ever_ids = {1, 2, 3, 4}
    node.runner.safety.latched = True        # 两条闩锁同时存在

    out = _call(node)

    assert out.ok is True, out.msg
    assert "已复位回 MANUAL" in out.msg
    assert node.supervisor.mode == MODE_MANUAL
    assert node.runner.safety.latched is False


def test_supervisor_locked_with_missing_motor_does_not_clear_safety(make_node):
    """supervisor 校验失败时不许"顺手"把安全层闩锁也清了（不退化）。"""
    node = make_node()
    _feed(node, mids=(4,))                   # 只有 #4 在线
    node.supervisor.mode = MODE_LOCKED
    node.supervisor.ever_ids = {1, 2, 3, 4}
    node.runner.safety.latched = True

    out = _call(node)

    assert out.ok is False
    assert "尚未全部恢复在线" in out.msg
    assert node.supervisor.mode == MODE_LOCKED
    assert node.runner.safety.latched is True


def test_supervisor_unlock_but_runner_safety_reset_fails_is_fail_closed(make_node):
    """P3-B2：supervisor 解锁成功、runner 安全层复位失败时必须 ok=False。

    旧实现忽略 _reset_runner_safety() 的返回值：界面收到 ok=true，以为整臂已复位，
    实际安全层仍闩锁、运动继续被拦。这里把安全层 reset 打成失败（fake 方式：直接让
    SafetySupervisor.reset 返回 False，且**不碰** latched），验证：
      - 服务 fail-closed，msg 说明"整臂已解锁但安全层闩锁清除失败"；
      - 不伪造 safety.latched（仍为 True，事故闩锁原样保留）；
      - 不擦掉 _last_alarm（事故原因不能被一次没成功的复位清空）。
    """
    node = make_node()
    _feed(node)                              # 四台都在线：supervisor.reset 会成功
    node.supervisor.mode = MODE_LOCKED
    node.supervisor.ever_ids = {1, 2, 3, 4}
    node.runner.safety.latched = True
    node.runner.safety.lock_reason = "# 1 连续 3 轮无回复"
    node._last_alarm = "#1 驱动报错: 旧报警未处理"

    def _reset_fails(_t_ns):
        return False                         # 复位没生效，latched/lock_reason 原样保留

    node.runner.safety.reset = _reset_fails

    out = _call(node)

    assert out.ok is False, out.msg
    assert "整臂已解锁但安全层闩锁清除失败" in out.msg
    assert node.supervisor.mode == MODE_MANUAL      # 整臂确实已解锁（消息前提成立）
    assert node.runner.safety.latched is True       # 没有假装清掉闩锁
    assert node.runner.safety.lock_reason == "# 1 连续 3 轮无回复"
    assert node._last_alarm == "#1 驱动报错: 旧报警未处理"


# ---- 3. 安全层单独闩锁（本次修复的主场景） --------------------------------
def test_runner_safety_latch_reset_without_supervisor_lock(make_node):
    """单台静默触发 safety.latched、supervisor 仍 MANUAL：复位必须成功。"""
    node = make_node()
    _feed(node, mids=(4,))                   # 只有 #4 在线（模拟单台静默）
    node.supervisor.mode = MODE_MANUAL
    node.runner.safety.latched = True
    node.runner.safety.lock_reason = "# 1 连续 3 轮无回复"
    node.runner.port.latch(True)             # 总线线程会按 safety.latched 同步闩锁

    out = _call(node)

    assert out.ok is True, out.msg
    assert "安全层" in out.msg and "连续 3 轮无回复" in out.msg
    assert node.runner.safety.latched is False
    assert node.runner.port.latched is False
    assert node.supervisor.mode == MODE_MANUAL


def test_runner_safety_latch_reset_refused_when_all_offline(make_node):
    """一台都不在线 = 全失联前夜：拒绝复位，等 supervisor LOCKED 并先恢复通信。"""
    node = make_node()
    node.runner.safety.latched = True        # 没有任何在线电机

    out = _call(node)

    assert out.ok is False
    assert "离线" in out.msg
    assert node.runner.safety.latched is True


def test_no_latch_keeps_original_rejection(make_node):
    node = make_node()
    _feed(node)
    node.supervisor.mode = MODE_MANUAL
    assert node.runner.safety.latched is False

    out = _call(node)

    assert out.ok is False
    assert "非 LOCKED" in out.msg
