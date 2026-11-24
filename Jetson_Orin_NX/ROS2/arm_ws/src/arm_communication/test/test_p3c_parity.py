# -*- coding: utf-8 -*-
"""P3-C 功能对齐回归（离线）：无角度台上报、2.0 s 在线窗、点动 1.0° 余量、
/scan 显式降级、enable0x88 透传，以及与旧栈共享纯函数的黄金对拍。

背景与决策见 日志/2026-11-18_P3控制与界面对齐方案.md（P3-C）。本文件全部离线：
伪 rclpy + 纯内存总线，不打开任何设备、不发真帧、不起 ROS。

与旧栈的关系（只读事实，不是猜测）：
  - 旧栈 controller_node.py:670-694 对注册表**每台都发** MotorState，缺值用 NaN；
  - 旧栈 controller_node.py:57 OFFLINE_AFTER=2.0 是它的在线窗；
  - 旧栈 controller_node.py:598 点动余量 = 2.0(越限锁定) / 1.0(正常)；
  - 旧栈 controller_node.py:827-846 在服务回调里逐 ID 发 0x9A 探测，新栈不能照搬
    （读取在总线线程，没有线程安全的同步探针），因此只做**显式降级**并说明不探测；
  - 0x88 只在 MC 系列 V2.4 手册有定义，X 系列手册 0 命中，默认必须明确拒绝。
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

from arm_communication.node import (  # noqa: E402
    LOCK_REASON_SAFETY, ONLINE_WINDOW_S, CommNode,
)
from arm_protocol.capability import from_registry  # noqa: E402
from arm_communication.recovery import HOLD_NONE, HOLD_PENDING  # noqa: E402
from arm_controller.commands import plan_command  # noqa: E402
from arm_controller.limit import limit_block  # noqa: E402
from arm_controller.supervisor import MODE_LOCKED, MODE_MANUAL  # noqa: E402
from arm_interfaces.srv import Scan  # noqa: E402

#: 与真机 registry 同构的最小 4 台（限位/协议与部署副本一致；#4 = V44 手腕Pitch）
REGISTRY = [
    {"id": 1, "name": "手腕Roll", "proto": "V3", "gear": 1, "dir": 1, "E0": 0.0,
     "limMinDeg": -91.0, "limMaxDeg": 91.0, "limMaxSpd": 30.0,
     "v9cSemantics": "angle"},
    {"id": 2, "name": "手腕Yaw", "proto": "V43", "gear": 1, "dir": 1, "E4": 0.0,
     "limMinDeg": -40.0, "limMaxDeg": 94.0, "limMaxSpd": 30.0},
    {"id": 3, "name": "小臂", "proto": "V43", "gear": 1, "dir": 1, "E4": 0.0,
     "limMinDeg": -171.5, "limMaxDeg": 77.0, "limMaxSpd": 30.0},
    {"id": 4, "name": "手腕Pitch", "proto": "V44", "gear": 1, "dir": 1, "E4": 0.0,
     "limMinDeg": -124.0, "limMaxDeg": 85.0, "limMaxSpd": 30.0},
]


class FakePool:
    """纯内存总线：记录每一帧，绝不碰 /dev。"""

    def __init__(self):
        self.tx = []                 # [(path, can_id, payload)]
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


def make_node(tmp_path, monkeypatch, *, allow_write=True, registry=None):
    """构造 CommNode；设备访问被完全短路（_run 换成空函数）。"""
    reg_list = REGISTRY if registry is None else registry
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps(reg_list, ensure_ascii=False), encoding="utf-8")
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

    def _no_run(self, *a, **k):
        return {}

    monkeypatch.setattr(CommNode, "_run", _no_run)
    node = CommNode()
    node.runner.pool = FakePool()
    node.runner.assigned.mapping = {int(m["id"]): "/dev/fake32" for m in reg_list}
    return node


def feed_angle(node, mid, deg, spd=0.0, iq=0.0):
    """喂 0x9C 角度帧（角度+速度+电流）。"""
    node._on_reply(int(mid), {"cmd": 0x9C,
                              "values": {"spd": float(spd), "iq": float(iq),
                                         "ang": float(deg)}},
                   time.monotonic_ns())


def feed_beat(node, mid):
    """只喂 0x9A 心跳：在线，但不产生任何新的角度帧。"""
    node._on_reply(int(mid), {"cmd": 0x9A, "values": {"err": 0}}, time.monotonic_ns())


def flush(node, tries=12):
    """把指令口里的帧送上线（纯内存），返回 pool.tx。"""
    for _ in range(tries):
        node.runner._service_write_path(time.perf_counter_ns())
        if node.runner.pool.tx:
            return node.runner.pool.tx
        time.sleep(0.002)
    return node.runner.pool.tx


def states(node):
    return node.publishers["/arm/motor_states"].messages


def last_cmd_result(node):
    return json.loads(node.publishers["/arm/cmd_result"].messages[-1].data)


# =====================================================================
# 1) 从未收到角度帧的台：发 NaN 占位，语义仍是 online/error/angle_src
# =====================================================================
def test_never_angle_motor_reports_nan_placeholder(tmp_path, monkeypatch):
    """从没角度帧 ≠ 不发消息：旧栈每台都发 NaN 占位，新栈必须一致。"""
    node = make_node(tmp_path, monkeypatch)
    node._publish_states()
    msgs = states(node)
    assert [m.motor_id for m in msgs] == [1, 2, 3, 4]
    for m in msgs:
        assert m.online is False              # 一个回包都没有
        assert m.error == 1                   # 通信超时
        assert m.angle_src == 0               # SRC_NONE
        assert math.isnan(m.deg) and math.isnan(m.vel_dps) and math.isnan(m.current_a)
    snap = node.state_stats.snapshot(time.monotonic())
    assert snap["skipped_no_angle"] == 4      # 计数语义 = 这一拍的 NaN 占位数
    assert snap["published"] == 4


def test_heartbeat_only_motor_is_online_with_nan_angle(tmp_path, monkeypatch):
    """只回 0x9A 的台：在线（error=0）但角度仍是 NaN —— 与旧栈同语义。"""
    node = make_node(tmp_path, monkeypatch)
    feed_beat(node, 4)
    node._publish_states()
    m4 = [m for m in states(node) if m.motor_id == 4][-1]
    assert m4.online is True
    assert m4.error == 0                      # 在线、无越限、无驱动错误
    assert m4.angle_src == 0 and math.isnan(m4.deg)
    # 其它没回包的台照旧是 NaN + error=1
    m1 = [m for m in states(node) if m.motor_id == 1][-1]
    assert m1.online is False and m1.error == 1 and math.isnan(m1.deg)


def test_offline_after_angle_keeps_last_value_with_error_1(tmp_path, monkeypatch):
    """有角度→离线：保留最后一帧角度（不改成 NaN），但 online=False、error=1。"""
    node = make_node(tmp_path, monkeypatch)
    feed_angle(node, 4, 21.33)
    node.views[4].last_recv_ts = time.time() - (ONLINE_WINDOW_S + 0.5)
    node._publish_states()
    m4 = [m for m in states(node) if m.motor_id == 4][-1]
    assert m4.online is False
    assert m4.error == 1
    assert m4.deg == pytest.approx(21.33)     # 旧栈同样保留最后值
    assert m4.angle_src == 2                  # SRC_9C


# =====================================================================
# 2) 在线窗 2.0 s：与旧栈 OFFLINE_AFTER 对齐，且不改变停止确认/闩锁判据
# =====================================================================
def test_online_window_is_two_seconds_and_used_by_status(tmp_path, monkeypatch):
    assert ONLINE_WINDOW_S == 2.0            # 旧栈 controller_node.py:57

    node = make_node(tmp_path, monkeypatch)
    for mid in (1, 2, 3, 4):
        feed_angle(node, mid, 0.0)
    # 1.0 s 没回包：旧栈仍算在线；新栈 0.6 s 时代会误判离线
    for mid in (1, 2, 3, 4):
        node.views[mid].last_recv_ts = time.time() - 1.0
    node._publish_states()
    assert all(m.online is True for m in states(node)[-4:])

    node._publish_status()
    st = node.publishers["/arm/status"].messages[-1]
    assert st.online_ids == [1, 2, 3, 4]
    assert st.mode == MODE_MANUAL           # 没有因为 1 s 静默就进 LOCKED

    # 2.5 s 没回包：超过 2.0 s 才判离线；整臂 LOCKED 还需要 supervisor 再确认 2 s
    for mid in (1, 2, 3, 4):
        node.views[mid].last_recv_ts = time.time() - 2.5
    node._publish_states()
    assert all(m.online is False for m in states(node)[-4:])
    node._publish_status()
    st = node.publishers["/arm/status"].messages[-1]
    assert st.online_ids == []
    assert st.mode != MODE_LOCKED, "全失联还要再持续 2 s 才锁，不能一拍就锁"


def test_hold_timeout_escalates_while_motor_still_online(tmp_path, monkeypatch):
    """窗放宽后：停止超时、该台仍在 2 s 内回过包 → 升级整臂停止（fail-closed）。"""
    node = make_node(tmp_path, monkeypatch)
    feed_angle(node, 4, 21.33)
    node._on_joint_cmd(fake_ros.JointCmd(seq=1, motor_id=4, kind=3))
    assert node._hold.state(4) == HOLD_PENDING

    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline and node._hold.state(4) == HOLD_PENDING:
        time.sleep(0.05)
        feed_beat(node, 4)          # 在线，但没有新的角度帧（不能当"停住"证据）
        node._tick_hold()

    assert node._hold.state(4) == HOLD_NONE
    assert "停止保持未确认" in node._last_alarm
    assert node.runner.safety.latched is True
    node._publish_status()
    st = node.publishers["/arm/status"].messages[-1]
    assert st.mode == MODE_LOCKED and st.lock_reason == LOCK_REASON_SAFETY


def test_hold_timeout_cancels_without_latch_when_motor_already_silent(tmp_path, monkeypatch):
    """该台在 begin 时就已经静默 > 2 s：只取消等待，不升级（没有反馈就没有证据）。"""
    node = make_node(tmp_path, monkeypatch)
    feed_angle(node, 4, 21.33)
    node._on_joint_cmd(fake_ros.JointCmd(seq=2, motor_id=4, kind=3))
    node.views[4].last_recv_ts = time.time() - (ONLINE_WINDOW_S + 1.0)

    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline and node._hold.state(4) == HOLD_PENDING:
        time.sleep(0.05)
        node._tick_hold()

    assert node._hold.state(4) == HOLD_NONE
    assert node.runner.safety.latched is False
    node._publish_status()
    st = node.publishers["/arm/status"].messages[-1]
    assert st.mode != MODE_LOCKED


# =====================================================================
# 3) 点动限位余量 1.0°（越限锁定态 2.0°）
# =====================================================================
def _jog(node, seq, mid, spd):
    node._on_joint_cmd(fake_ros.JointCmd(seq=seq, motor_id=mid, kind=6,
                                        deg=0.0, spd_dps=float(spd)))


def test_jog_rejected_within_one_degree_of_upper_limit(tmp_path, monkeypatch):
    node = make_node(tmp_path, monkeypatch)
    feed_angle(node, 4, 85.0 - 1.0)          # 84.0 = 上限 - 1.0
    _jog(node, 10, 4, +10.0)
    res = last_cmd_result(node)
    assert res["ok"] is False and res["kind"] == 6
    assert "已到上限" in res["reason"]
    assert node.runner.pool.tx == []          # 一帧都没发

    # 83.9 在余量之外（严格 < 84.0）→ 放行，帧是 V44 的 0xA2 速度帧
    feed_angle(node, 4, 83.9)
    _jog(node, 11, 4, +10.0)
    assert last_cmd_result(node)["ok"] is True
    tx = flush(node)
    frame = [d for _, cid, d in tx if cid == 0x140 + 4][-1]
    assert frame[0] == 0xA2
    assert frame == bytes.fromhex("a2003200e8030000")   # 力矩50% + 10.00°/s


def test_jog_rejected_within_one_degree_of_lower_limit(tmp_path, monkeypatch):
    node = make_node(tmp_path, monkeypatch)
    feed_angle(node, 4, -124.0 + 0.8)        # -123.2 = 下限 + 0.8
    _jog(node, 20, 4, -10.0)
    res = last_cmd_result(node)
    assert res["ok"] is False and "已到下限" in res["reason"]

    feed_angle(node, 4, -124.0 + 1.2)        # -122.8 → 放行
    _jog(node, 21, 4, -10.0)
    assert last_cmd_result(node)["ok"] is True


def test_jog_alarm_uses_two_degree_margin(tmp_path, monkeypatch):
    """越限锁定态余量放大到 2.0°：83.5（上限 - 1.5）也要拒。"""
    node = make_node(tmp_path, monkeypatch)
    feed_angle(node, 4, 83.5)
    node.views[4].alarm["ang"] = True
    _jog(node, 30, 4, +10.0)
    assert last_cmd_result(node)["ok"] is False

    feed_angle(node, 4, 82.9)               # 82.9 < 85-2.0=83.0 → 放行
    node.views[4].alarm["ang"] = True       # 再置一次（喂帧可能刷新 alarm）
    _jog(node, 31, 4, +10.0)
    assert last_cmd_result(node)["ok"] is True


# =====================================================================
# 4) /scan：显式降级（只报已有视图，不发探测帧）
# =====================================================================
def _scan(node, start=1, end=32):
    req, resp = Scan.Request(), Scan.Response()
    req.start_id, req.end_id = start, end
    node._on_scan(req, resp)
    return resp


def test_scan_is_explicitly_degraded_never_fakes_discovery(tmp_path, monkeypatch):
    node = make_node(tmp_path, monkeypatch, allow_write=False)
    for mid in (1, 2):
        feed_angle(node, mid, 0.0)
    resp = _scan(node)
    assert resp.ok is True
    assert list(resp.online_ids) == [1, 2]
    assert resp.diag.startswith("未探测(显式降级)")
    assert "不会发现新电机" in resp.diag
    assert "没有向总线发 0x9A/0x92" in resp.diag
    assert "注册 4 台" in resp.diag
    assert node.runner.pool.tx == [], "降级路径一个探测帧都不许发"


def test_scan_without_any_view_reports_zero_online(tmp_path, monkeypatch):
    node = make_node(tmp_path, monkeypatch, allow_write=False)
    resp = _scan(node)
    assert resp.ok is True
    assert list(resp.online_ids) == []
    assert "未探测(显式降级)" in resp.diag
    assert "其中在线 0 台" in resp.diag
    assert node.runner.pool.tx == []


# =====================================================================
# 5) enable0x88：注册表字段透传 + 只在 true 时发 0x88
# =====================================================================
def test_kind7_refused_when_registry_does_not_declare_0x88(tmp_path, monkeypatch):
    node = make_node(tmp_path, monkeypatch)
    assert node._motor_cfg[4]["enable0x88"] is False       # 默认 false
    node._on_joint_cmd(fake_ros.JointCmd(seq=40, motor_id=4, kind=7))
    res = last_cmd_result(node)
    assert res["ok"] is False and res["kind"] == 7
    assert "未声明 0x88" in res["reason"]
    assert "enable0x88=true" in res["reason"]              # 告诉操作者怎么显式声明
    assert "kind=7 被拒" in node._last_alarm
    assert node.runner.pool.tx == []
    assert node._armed.get(4) is None                      # 没有假装已使能


def test_kind7_sends_0x88_only_when_declared(tmp_path, monkeypatch):
    reg = [dict(e) for e in REGISTRY]
    reg[3]["enable0x88"] = True
    node = make_node(tmp_path, monkeypatch, registry=reg)
    assert node._motor_cfg[4]["enable0x88"] is True
    node._on_joint_cmd(fake_ros.JointCmd(seq=41, motor_id=4, kind=7))
    assert last_cmd_result(node)["ok"] is True
    tx = flush(node)
    frames = [d for _, cid, d in tx if cid == 0x140 + 4]
    assert frames and frames[-1] == bytes.fromhex("8800000000000000")
    assert node._armed[4] is True
    assert 4 not in node.runner.disabled


def test_set_registry_keeps_enable0x88_after_ui_full_page_save(tmp_path, monkeypatch):
    """RegistryEntry.msg 里没有 enable0x88：界面整页保存不能把它抹掉。"""
    reg = [dict(e) for e in REGISTRY]
    reg[3]["enable0x88"] = True
    node = make_node(tmp_path, monkeypatch, registry=reg)
    nan = float("nan")
    entry = fake_ros.RegistryEntry(
        id=4, name="手腕Pitch改名", proto="V44", gear=1, dir=1, e0_deg=nan,
        e0_date="", e4_deg=0.0, lim_min_deg=nan, lim_max_deg=nan, lim_max_spd=nan,
        lim_max_iq=nan, default_pos_deg=nan, note="", rest_deg=nan,
        rest_deg_date="", turn_deg=nan)
    req = type("Req", (), {"entry": entry})()
    resp = type("Resp", (), {})()
    node._on_set_registry(req, resp)
    assert resp.ok is True
    assert node.store.get(4)["name"] == "手腕Pitch改名"
    assert node.store.get(4)["enable0x88"] is True, "整页保存把使能声明抹掉了"
    assert node._motor_cfg[4]["enable0x88"] is True
    on_disk = json.loads((tmp_path / "registry.json").read_text(encoding="utf-8"))
    assert [e for e in on_disk if e["id"] == 4][0]["enable0x88"] is True


def test_capability_book_passes_enable0x88_from_registry():
    """能力档案只透传注册表声明（profile 是测量档案，不决定支持哪些命令）。"""
    reg = [dict(e) for e in REGISTRY]
    reg[3]["enable0x88"] = True
    book = from_registry(reg)
    assert book.by_id(4).enable0x88 is True
    assert book.by_id(1).enable0x88 is False


# =====================================================================
# 6) 与旧栈 plan_command / limit_block 黄金对拍
# =====================================================================
#: 旧栈 controller_node.py 与本栈**共用** arm_controller.commands.plan_command 与
#: arm_controller.limit.limit_block（同一个包、同一份源码）。所以"新旧一致"在这两条
#: 纯函数上等价于"冻结它们的输出"：任何改动帧字节或放行/拦截判定的行为都会打破下表。
#: 真正的旧栈 node 需要 rclpy + 真机，离线无法对拍——这里锁的是它们共同的下游契约。
GOLDEN = [
    # (名字, kind, deg, spd, cur_angle, cur_spd, alarm, v3_ready, ok, why关键字, 帧hex)
    ("abs20", 1, 20.0, 60.0, 0.0, 0.0, None, True, True, "V4 绝对定位", "a4001e00d0070000"),
    ("abs_over_hi", 1, 90.0, 60.0, 0.0, 0.0, None, True, False, "超过上限", None),
    ("abs_under_lo", 1, -130.0, 60.0, 0.0, 0.0, None, True, False, "低于下限", None),
    ("rel_plus5_at20", 2, 5.0, 60.0, 20.0, 0.0, None, True, True, "25.0", "a4001e00c4090000"),
    ("home", 5, 0.0, 60.0, 20.0, 0.0, None, True, True, "0.0", "a4001e0000000000"),
    ("spd_clamped_to_lim", 1, 20.0, 200.0, 0.0, 0.0, None, True, True, "V4", "a4001e00d0070000"),
    ("alarm_outward", 1, 100.0, 60.0, 90.0, 0.0, {"ang": True}, True, False, "越过限幅线", None),
    ("alarm_back_inside", 1, 80.0, 60.0, 90.0, 0.0, {"ang": True}, True, True, "80.0", "a4001e00401f0000"),
    ("alarm_no_current", 1, 80.0, 60.0, None, 0.0, {"ang": True}, True, False, "无当前位置", None),
    ("iq_alarm_blocks", 1, 20.0, 60.0, 20.0, 0.0, {"iq": True}, True, False, "电流锁定", None),
    ("v3_abs10", 1, 10.0, 60.0, 0.0, 0.0, None, True, True, "V3", "a4001e00e8030000"),
    ("v3_not_ready", 1, 10.0, 60.0, 0.0, 0.0, None, False, False, "尚未开张", None),
    ("stop", 3, 0.0, 0.0, 0.0, 0.0, None, True, True, "停止保持", "8100000000000000"),
    ("disable", 4, 0.0, 0.0, 0.0, 0.0, None, True, True, "失能", "8000000000000000"),
    ("enable", 7, 0.0, 0.0, 0.0, 0.0, None, True, True, "使能", "8800000000000000"),
]

M4 = dict(REGISTRY[3], defaultPosDeg=0.0, limMaxIq=20.0, limMaxSpd=30.0)
M1 = dict(REGISTRY[0], defaultPosDeg=0.0)


@pytest.mark.parametrize("row", GOLDEN, ids=[r[0] for r in GOLDEN])
def test_golden_plan_command_matches_old_stack(row):
    name, kind, deg, spd, cur, cur_spd, alarm, ready, exp_ok, why_kw, exp_hex = row
    m = M1 if name.startswith("v3") else M4
    ok, why, frame = plan_command(m, alarm, kind, deg, spd, cur, cur_spd, ready)
    assert ok is exp_ok, f"{name}: ok={ok} why={why}"
    if exp_ok:
        assert frame is not None, f"{name}: 放行却没有帧"
        assert frame.hex() == exp_hex, f"{name}: 帧字节变了"
    else:
        assert frame is None
        assert why_kw in why, f"{name}: 拒绝原因变了 -> {why}"


def test_golden_limit_block_boundaries():
    """限位/速度/电流边界：等于上限放行、超过一位拒（旧栈同一函数）。"""
    assert limit_block(M4, None, {"deg": 85.0})[0] is True
    assert limit_block(M4, None, {"deg": 85.0001})[0] is False
    assert limit_block(M4, None, {"deg": -124.0})[0] is True
    assert limit_block(M4, None, {"deg": -124.0001})[0] is False
    assert limit_block(M4, None, {"spd": 30.0})[0] is True
    assert limit_block(M4, None, {"spd": 30.01})[0] is False
    m_iq = dict(M4, limMaxIq=20.0)
    assert limit_block(m_iq, None, {"iq": 20.0})[0] is True
    assert limit_block(m_iq, None, {"iq": -20.5})[0] is False
    # 未锁定态不看方向：越限就拦
    assert limit_block(M4, None, {"deg": 200.0})[0] is False
    # 锁定态：同向越限拦、反向回限幅内放行
    assert limit_block(M4, {"ang": True}, {"deg": 100.0}, cur_angle=90.0)[0] is False
    assert limit_block(M4, {"ang": True}, {"deg": 80.0}, cur_angle=90.0)[0] is True
    # 锁定态 + 无当前位置：一律拦（不允许猜方向）
    assert limit_block(M4, {"ang": True}, {"deg": 80.0}, cur_angle=None)[0] is False
