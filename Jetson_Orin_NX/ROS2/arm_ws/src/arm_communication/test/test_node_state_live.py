# -*- coding: utf-8 -*-
"""节点级离线回归：P2 那种"kind=3 之后 /arm/motor_states 静默"到底能不能复现。

背景（2026-11-18 P2 写路径台架，日志/2026-11-18_P2写路径台架.md）：
  只对 #4 发了一条 JointCmd(kind=3)，随后 2 s 内 ros2 topic echo /arm/motor_states
  没有消息；但 /arm/status 仍 1 Hz、online=[1,2,3,4]、tx_frames 在涨。现场把
  "motor_states 静默"和"停止确认未完成"写进了结论，但没有 write_stats.stop_hold
  证据。这里用伪 rclpy 把 node.py 真正跑起来，按现场顺序喂帧，回答三个问题：

  1. _publish_states 会不会因为 last_angle=None / 定时器没跑而沉默？——不会：
     从没收到角度帧的台每拍发一条 NaN 占位（P3-C 与旧栈对齐），有角度帧之后
     每拍发真实值；kind=3 与 11 帧 0x81 重发都不影响它。
  2. _tick_hold 能不能在 0x81 之后把 #4 判成"停住"？——能（settle 0.12 s），
     所以现场"停止确认未完成"这个结论没有代码依据。
  3. 没有新的角度帧时会不会拿旧角度谎报"停住"？——不会：超过 1 s 判超时，
     并且升级整臂停止；期间状态发布照常。这同时是 recovery.py 那个
     "recv_ts=None 绕过去重"洞的回归测试。

注意：这里绝不打开任何设备。runner 的 _run 被替换成空函数，pool 是纯内存假池。
"""
from __future__ import annotations

import json
import math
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

from arm_communication.node import CommNode  # noqa: E402
from arm_communication.recovery import HOLD_NONE, HOLD_PENDING, HOLD_STOPPED  # noqa: E402

#: 与真机 registry 同构的最小 4 台（#4 就是现场的 V44 手腕Pitch）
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

DEFAULT_ANGLES = {1: 0.0, 2: 0.0, 3: 0.0, 4: 21.33}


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


def _write_registry(tmp_path):
    p = tmp_path / "registry.json"
    p.write_text(json.dumps(REGISTRY, ensure_ascii=False), encoding="utf-8")
    return p


def make_node(tmp_path, monkeypatch):
    """构造一个 allow_write 的 CommNode；设备访问被完全短路。"""
    reg = _write_registry(tmp_path)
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

    def _no_run(self, *a, **k):
        return {}

    monkeypatch.setattr(CommNode, "_run", _no_run)
    node = CommNode()
    node.runner.pool = FakePool()
    node.runner.assigned.mapping = {int(m["id"]): "/dev/fake32" for m in REGISTRY}
    return node


def feed_angles(node, angles=None):
    """喂 0x9C 角度帧（四台都走同一条"角度+速度+电流"路径）。"""
    angles = DEFAULT_ANGLES if angles is None else angles
    t_ns = time.monotonic_ns()
    for mid, deg in angles.items():
        node._on_reply(int(mid),
                       {"cmd": 0x9C, "values": {"spd": 0.0, "iq": 0.0, "ang": float(deg)}},
                       t_ns)


def feed_heartbeat(node):
    """只喂 0x9A 心跳：电机在线，但没有任何新的角度帧。"""
    t_ns = time.monotonic_ns()
    for mid in DEFAULT_ANGLES:
        node._on_reply(int(mid), {"cmd": 0x9A, "values": {"err": 0}}, t_ns)


def _wire_81(node):
    return [f for f in node.runner.pool.tx if f[2][0] == 0x81]


def test_motor_states_keeps_publishing_through_stop_hold(tmp_path, monkeypatch):
    """现场序列：有角度 -> 一条 #4 kind=3 -> 11 帧 0x81 -> 状态每拍仍 4 条。"""
    node = make_node(tmp_path, monkeypatch)
    pub = node.publishers["/arm/motor_states"]

    # 1) 还没有任何角度帧：每台发一条 **NaN 占位**（与旧栈 controller_node.py:670-694
    #    同语义），而不是逐台跳过——跳过会让这台从界面整表里消失，分不清"从未反馈"
    #    和"状态发布停了"。NaN 是契约里的"未知"（不是 0：0 会被当成真实角度画曲线/判限位）；
    #    此时没回过任何帧 → online=False、error=1（通信超时）、angle_src=0（无角度源）。
    node._publish_states()
    assert [m.motor_id for m in pub.messages] == [1, 2, 3, 4]
    for m in pub.messages:
        assert m.online is False
        assert m.error == 1, "从没回帧的台 error 必须是 1(通信超时)，不是 0"
        assert m.angle_src == 0
        assert math.isnan(m.deg) and math.isnan(m.vel_dps) and math.isnan(m.current_a)
    snap = node.state_stats.snapshot(time.monotonic())
    assert snap["skipped_no_angle"] == 4      # = 这一拍的 NaN 占位条数（键名沿用旧口径）
    assert snap["published"] == 4
    assert snap["last_age_ms"] is not None

    # 2) 角度帧到达后：每拍 4 条，deg 正确、不再是 NaN。
    feed_angles(node)
    node._publish_states()
    assert [m.motor_id for m in pub.messages[-4:]] == [1, 2, 3, 4]
    assert pub.messages[-1].deg == pytest.approx(21.33)
    assert all(m.online for m in pub.messages[-4:])
    assert all(not math.isnan(m.deg) for m in pub.messages[-4:])

    # 3) P2 的动作：只对 #4 发一条 kind=3，首帧 0x81 立刻上线。
    node._on_joint_cmd(fake_ros.JointCmd(seq=1001, motor_id=4, kind=3,
                                        deg=0.0, spd_dps=0.0))
    assert node._hold.state(4) == HOLD_PENDING
    node.runner._service_write_path(time.perf_counter_ns())
    assert len(_wire_81(node)) == 1
    ok = json.loads(node.publishers["/arm/cmd_result"].messages[-1].data)
    assert ok["ok"] is True and ok["kind"] == 3

    # 4) 重发期（StopRepeater 10 次）：一边喂新角度，一边走完所有定时器。
    #    sleep 取 60 ms（> 重发间隔 50 ms），否则 Windows 的 47 ms 睡眠粒度会让
    #    每一拍都差几毫秒，重发次数取决于调度抖动而不是被测逻辑。
    for _ in range(15):
        time.sleep(0.06)
        feed_angles(node)
        node._tick_stops()
        node.runner._service_write_path(time.perf_counter_ns())
        node._tick_hold()
        before = len(pub.messages)
        node._publish_states()
        assert len(pub.messages) - before == 4   # ← 这就是"静默"的反证
        node._publish_status()

    # 5) 停止确认已结算：#4 停住，11 帧 0x81 = 首帧 + 10 次重发（与现场一致）。
    assert node._hold.state(4) == HOLD_STOPPED
    assert len(_wire_81(node)) == 11
    stats = node.tx.snapshot()
    assert stats["per_motor"]["4"]["0x81"]["ok"] == 11
    assert stats["tx_fail"] == 0

    # 6) /arm/write_stats 现在自带"状态发布活着"和"停止保持已确认"两项证据。
    node._publish_write_stats()
    body = json.loads(node.publishers["/arm/write_stats"].messages[-1].data)
    # 4 条 NaN 占位(步骤1) + 4 条(步骤2) + 15 拍 × 4：占位也算"发出去了一条状态"。
    assert body["states"]["published"] == 4 + 4 + 15 * 4
    assert body["states"]["last_age_ms"] is not None
    assert body["stop_hold"]["motors"]["4"]["state"] == HOLD_STOPPED
    # stop_hold.frames 只在 PENDING 期间累加（停住后不再记），真正的线数看 tx/线上计数
    assert body["stop_hold"]["motors"]["4"]["frames"] >= 1
    assert body["arm"]["per_motor"]["4"]["0x81"]["ok"] == 11
    assert body["allow_write"] is True


def test_state_timer_shares_default_group_not_cmd_group(tmp_path, monkeypatch):
    """state/status/write_stats 同属默认组；_tick_hold/_tick_stops 在 _cmd_group。

    现场怀疑"状态定时器被写路径回调组挡住"。接线层面它们不是同一组；这里再给出
    单拍耗时上界：_tick_hold/_tick_stops 只做内存比较，不会把 30 Hz 发布拖死。
    """
    node = make_node(tmp_path, monkeypatch)
    assert node.state_timer.callback_group is node.default_callback_group
    assert node.status_timer.callback_group is node.default_callback_group
    assert node.write_stats_timer.callback_group is node.default_callback_group
    assert node.state_timer.callback_group is not node._cmd_group
    assert node.state_timer.period == pytest.approx(1.0 / 30.0)
    assert node.state_timer not in [t for t in node.timers if t.callback_group is node._cmd_group]

    feed_angles(node)
    node._on_joint_cmd(fake_ros.JointCmd(seq=7, motor_id=4, kind=3))
    t0 = time.perf_counter()
    for _ in range(20):
        node._tick_stops()
        node._tick_hold()
    dt = time.perf_counter() - t0
    assert dt < 0.2, f"写路径 tick 单拍过慢: 20 次共 {dt * 1000:.1f} ms"


def test_stale_angle_never_claims_stopped_and_escalates(tmp_path, monkeypatch):
    """没有新角度帧时：不许拿旧角度说"停住"，1 s 后超时并升级整臂停止。

    这条同时守住 recovery.StopHoldTracker 的"新证据"语义：只喂 0x9A 心跳（在线，
    但角度帧断了）时，停止确认必须在 timeout_s 后判 TIMEOUT，而不是用 begin 时的
    那个旧角度算出一个 0 位移窗口。
    """
    node = make_node(tmp_path, monkeypatch)
    pub = node.publishers["/arm/motor_states"]
    feed_angles(node)
    node._publish_states()
    node._on_joint_cmd(fake_ros.JointCmd(seq=1002, motor_id=4, kind=3))

    states_seen = set()
    for _ in range(26):                      # 1.3 s
        time.sleep(0.05)
        feed_heartbeat(node)                 # 在线，但角度帧断了
        node._tick_stops()
        node.runner._service_write_path(time.perf_counter_ns())
        before = len(pub.messages)
        node._tick_hold()
        states_seen.add(node._hold.state(4))
        node._publish_states()
        assert len(pub.messages) - before == 4   # 超时/升级期间状态照发

    assert HOLD_STOPPED not in states_seen      # 旧角度没有变成"停住"证据
    assert HOLD_NONE in states_seen             # 升级后 cancel，不再 pending
    assert "停止保持未确认" in node._last_alarm
    assert node.runner.safety is not None and node.runner.safety.latched is True
    node._publish_write_stats()
    body = json.loads(node.publishers["/arm/write_stats"].messages[-1].data)
    assert body["states"]["published"] >= 16 * 4  # 至少 1 s 的 30 Hz 发布都还在
