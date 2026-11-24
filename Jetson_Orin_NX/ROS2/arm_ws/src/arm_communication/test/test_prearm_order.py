# -*- coding: utf-8 -*-
"""preArm 时序回归（2026-11-18 P3-B 任务 2）：kind=3 → kind=1 不再被自己顶掉。

现场路径（机械臂操作交互界面/V2/demo/js/core.js:435-444,949）：界面每条运动前
先发一帧 kind=3（0x81 停止保持/重新上力），紧接着发 kind=1（位置）。新栈把停止帧
放在独立通道（command.py），停止还没发出去时同台位置帧会被判
outranked_by_priority_0 直接丢弃。

离线复现（本文件 test_rapid_prearm_kind3_then_kind1_*，真 CommNode + 假总线）：
同一事件循环发 kind=3→kind=1，旧实现第二条 cmd_result 为 ok=false /
"outranked_by_priority_0"，总线上只有 0x81，位置帧从未发出；P2 台架没暴露是因为
总线线程 ~145 Hz 每拍都会 _service_write_path，停止帧常在位置帧到达前就发完了
（见 test_after_stop_sent_motion_is_accepted）。

修复口径（最小）：只允许**同一台、同为用户来源**（node.py 的 /arm/joint_cmd，
source="joint"）的停止与新运动让路——停止帧仍先发（重新上力的 0x81 不丢），
用户运动排到它后面并保留自己的 TTL。安全层/看门狗/失能/越限产生的停止不带
这个来源，用户运动照旧被拒。

    python -m pytest test/test_prearm_order.py -q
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

from arm_communication.command import (                          # noqa: E402
    CommandPort, PRIORITY_ALGORITHM, PRIORITY_SAFETY, STOP_KIND, USER_SOURCE,
)
from arm_communication.node import CommNode                      # noqa: E402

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

STOP = bytes([0x81, 0, 0, 0, 0, 0, 0, 0])
POS = bytes.fromhex("A4002C01AFDBFFFF")


# ---- 1. CommandPort 单元语义（不依赖 ROS 桩） ------------------------------
def test_user_motion_queues_behind_pending_user_stop():
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    assert port.submit_ex(1, STOP, priority=PRIORITY_SAFETY, kind=STOP_KIND,
                          source=USER_SOURCE).ok
    res = port.submit_ex(1, POS, priority=PRIORITY_ALGORITHM, kind="1",
                         source=USER_SOURCE)
    assert res.ok is True, res.reason
    assert port.stats()["queued_behind_stop"] == 1
    assert port.stats()["drop_reasons"] == {}
    # 停止帧仍然先发；运动帧只是排到它后面（同拍不给同台第二条）
    assert [it.frame[0] for it in port.due()] == [0x81]
    assert [it.frame[0] for it in port.due()] == [0xA4]


def test_internal_stop_still_rejects_user_motion():
    """安全层/看门狗/失能/越限的停止：没有用户来源，用户运动照旧不能插队。"""
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    port.submit_ex(1, STOP, priority=PRIORITY_SAFETY, kind=STOP_KIND)   # 内部停止
    res = port.submit_ex(1, POS, priority=PRIORITY_ALGORITHM, kind="1",
                         source=USER_SOURCE)
    assert res.ok is False and res.reason == "outranked_by_priority_0"
    assert port.stats()["drop_reasons"]["outranked_by_stop"] == 1
    assert port.stats()["queued_behind_stop"] == 0
    assert [it.frame[0] for it in port.due()] == [0x81]


def test_only_user_source_counts():
    """只有 /arm/joint_cmd 的 source 算用户；遥控来源的停止不享受让路。"""
    port = CommandPort({1: 0.0}, default_ttl_ms=500.0)
    port.submit_ex(1, STOP, priority=PRIORITY_SAFETY, kind=STOP_KIND,
                   source="remote")
    res = port.submit_ex(1, POS, priority=PRIORITY_ALGORITHM, kind="1",
                         source=USER_SOURCE)
    assert res.ok is False and res.reason == "outranked_by_priority_0"


def test_motion_behind_user_stop_keeps_its_ttl():
    """让路只改队列顺序，不改 TTL：停止没发完就把运动放过去是不允许的。"""
    port = CommandPort({1: 0.0}, default_ttl_ms=1.0)
    t0 = time.monotonic_ns()
    port.submit_ex(1, STOP, priority=PRIORITY_SAFETY, kind=STOP_KIND,
                   source=USER_SOURCE, now_ns=t0)
    assert port.submit_ex(1, POS, priority=PRIORITY_ALGORITHM, kind="1",
                          source=USER_SOURCE, now_ns=t0).ok
    out = port.due(now_ns=t0 + 50_000_000)     # 50 ms 后：运动帧早过 1 ms TTL
    assert [it.frame[0] for it in out] == [0x81]
    assert port.stats()["expired"] == 1
    assert port.due(now_ns=t0 + 50_000_000) == []


# ---- 2. 真 CommNode + 假总线（复现现场时序） -------------------------------
class FakePool:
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
def node(tmp_path, monkeypatch):
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps(REGISTRY, ensure_ascii=False), encoding="utf-8")
    fake_ros.install({
        "registry": str(reg),
        "profile": str(tmp_path / "no_profile.json"),
        "device": "auto",
        "blackbox": False,
        "record": False,
        "allow_write": True,
        "state_hz": 30.0,
        "status_hz": 1.0,
    })
    fake_ros.set_ok(True)
    monkeypatch.setattr(CommNode, "_run", lambda self, *a, **k: {})
    n = CommNode()
    n.runner.pool = FakePool()
    n.runner.assigned.mapping = {int(m["id"]): "/dev/fake32" for m in REGISTRY}
    _feed(n)
    return n


def _feed(node, deg=21.33):
    t_ns = time.monotonic_ns()
    for mid in (1, 2, 3, 4):
        node._on_reply(int(mid), {"cmd": 0x9C,
                                  "values": {"spd": 0.0, "iq": 0.0,
                                             "ang": float(deg) if mid == 4 else 0.0}},
                       t_ns)


def _results(node):
    return [json.loads(m.data) for m in node.publishers["/arm/cmd_result"].messages]


def _frames(node):
    return [(cid - 0x140, data[0]) for _path, cid, data in node.runner.pool.tx]


def _service(node):
    node.runner._service_write_path(time.perf_counter_ns())


def test_rapid_prearm_kind3_then_kind1_is_accepted_and_ordered(node):
    """旧实现在这里第二条 ok=false/outranked_by_priority_0；现在两条都要进队列。"""
    node._on_joint_cmd(fake_ros.JointCmd(seq=101, motor_id=4, kind=3))
    node._on_joint_cmd(fake_ros.JointCmd(seq=102, motor_id=4, kind=1, deg=25.0))

    out = _results(node)
    assert [(r["seq"], r["ok"]) for r in out] == [(101, True), (102, True)], out
    assert node.runner.port.stats()["queued_behind_stop"] == 1
    assert node.runner.port.stats()["drop_reasons"] == {}

    _service(node)                    # 先发停止帧（重新上力）
    time.sleep(0.02)                  # 让同台最小间隔过去；Windows 睡眠粒度 ~15 ms
    _service(node)                    # 再发位置帧
    assert _frames(node) == [(4, 0x81), (4, 0xA4)], "必须停止在前、位置在后"
    assert node.tx.snapshot()["tx_fail"] == 0


def test_after_stop_sent_motion_is_accepted(node):
    """P2 台架为什么没暴露：总线线程每拍都服务，停止帧常先发完。"""
    node._on_joint_cmd(fake_ros.JointCmd(seq=111, motor_id=4, kind=3))
    _service(node)                    # 停止帧已发
    node._on_joint_cmd(fake_ros.JointCmd(seq=112, motor_id=4, kind=1, deg=26.0))

    assert _results(node)[-1]["ok"] is True
    assert node.runner.port.stats()["queued_behind_stop"] == 0

    time.sleep(0.02)
    _service(node)
    assert _frames(node) == [(4, 0x81), (4, 0xA4)]


def test_user_motion_behind_user_stop_repeat(node):
    """停止重发也是用户 kind=3 的：运动照样排到它后面，不能把位置帧丢掉。"""
    node._on_joint_cmd(fake_ros.JointCmd(seq=121, motor_id=4, kind=3))
    _service(node)                    # 首帧 0x81
    time.sleep(0.07)                  # 越过 StopRepeater 的 50 ms 重发间隔
    node._tick_stops()                # 重发一帧 0x81，来源仍是 joint
    assert node.runner.port.stats()["stop_pending"] == 1

    node._on_joint_cmd(fake_ros.JointCmd(seq=122, motor_id=4, kind=1, deg=27.0))

    assert _results(node)[-1]["ok"] is True
    assert node.runner.port.stats()["queued_behind_stop"] == 1
    _service(node)                    # 重发停止
    time.sleep(0.02)
    _service(node)                    # 位置帧
    assert _frames(node) == [(4, 0x81), (4, 0x81), (4, 0xA4)]


def test_internal_stop_repeat_still_blocks_user_motion(node):
    """看门狗/失能/越限的停止重发没有用户来源，重发期间运动必须继续被拒。"""
    node._send_stop_and_repeat(4)     # 与 _jog_watchdog/kind=4 同一条内部路径
    _service(node)
    time.sleep(0.07)
    node._tick_stops()                # 内部重发
    node._on_joint_cmd(fake_ros.JointCmd(seq=131, motor_id=4, kind=1, deg=28.0))

    last = _results(node)[-1]
    assert last["ok"] is False
    assert "更急" in last["reason"] or "outranked" in last["reason"]
    assert node.runner.port.stats()["drop_reasons"]["outranked_by_stop"] == 1
    assert node.runner.port.stats()["queued_behind_stop"] == 0
    _service(node)
    time.sleep(0.02)
    _service(node)
    assert (4, 0xA4) not in _frames(node), "内部停止期间不得发出位置帧"


def test_safety_latch_blocks_user_motion(node):
    """安全层闩锁不是用户停止，任何运动都不放行（与让路逻辑无关）。"""
    node.runner.safety.latched = True
    node._on_joint_cmd(fake_ros.JointCmd(seq=141, motor_id=4, kind=1, deg=29.0))

    last = _results(node)[-1]
    assert last["ok"] is False
    assert "安全层已闩锁" in last["reason"]
    assert node.runner.pool.tx == []
