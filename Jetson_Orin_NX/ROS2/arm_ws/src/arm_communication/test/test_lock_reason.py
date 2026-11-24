# -*- coding: utf-8 -*-
"""P3-A 状态语义回归：只读栈(3) vs 写路径下的安全层闩锁(4)。

背景（2026-11-18 P3 方案，日志/2026-11-18_P3控制与界面对齐方案.md）：
  新栈曾把「只读栈」和「写路径安全闩锁」都报成 mode=6 + lock_reason=3。界面据此
  判只读：真闩锁被当成配置，隐藏了「复位整臂锁定」，还跳过 restGate 同步。
  现在约定（不改 ArmStatus.msg、不改网关帧格式）：
    - mode=6 + lock_reason=3 = 只读栈（写路径未开启，不是故障，无需复位）；
    - mode=6 + lock_reason=4 = 安全闩锁（写路径下，界面必须可复位）；
    - read_only 优先于安全闩锁：两者同时成立时报 3。

本文件用 fake_ros 真正构造 CommNode 并调用 _publish_status()，检查发布出去的
ArmStatus 字段，而不是只对源码做字符串断言。UI 侧是静态契约检查（本机有前端源码
时才跑；Jetson 上包被单独拷走时 skip），运行期验证仍以 node --check + 界面回归为准。
"""
from __future__ import annotations

import json
import re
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

import fake_ros  # noqa: E402  （必须先装伪模块，再 import node）

fake_ros.install()

from arm_communication.node import (  # noqa: E402
    LOCK_REASON_OTHER, LOCK_REASON_SAFETY, CommNode,
)
from arm_communication.safety import SafetySupervisor  # noqa: E402
from arm_controller.supervisor import MODE_LOCKED  # noqa: E402

#: 与真机 registry 同构的最小 4 台；只需让节点有电机、能构造写路径。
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


def _write_registry(tmp_path):
    p = tmp_path / "registry.json"
    p.write_text(json.dumps(REGISTRY, ensure_ascii=False), encoding="utf-8")
    return p


def make_node(tmp_path, monkeypatch, *, allow_write):
    """构造 CommNode；_run 换成空函数，绝不打开任何设备。"""
    reg = _write_registry(tmp_path)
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
    return CommNode()


def publish_status(node):
    node._publish_status()
    return node.publishers["/arm/status"].messages[-1]


def latch_safety(node):
    """把 runner 的安全层闩上；只读节点本来没有写路径，就补一个纯内存实例。"""
    if node.runner.safety is None:
        node.runner.safety = SafetySupervisor(
            {int(m["id"]): 1.5 for m in REGISTRY})
    node.runner.safety.request_stop(time.monotonic_ns(), "离线测试：安全层闩锁")
    assert node.runner.safety.latched is True


# ---------------------------------------------------------------- 节点语义

def test_read_only_reports_lock_reason_3(tmp_path, monkeypatch):
    """只读栈：mode=6 + lock_reason=3（配置态，不是安全闩锁）。"""
    node = make_node(tmp_path, monkeypatch, allow_write=False)
    assert node._read_only is True
    st = publish_status(node)
    assert st.mode == MODE_LOCKED
    assert st.lock_reason == LOCK_REASON_OTHER == 3


def test_write_path_safety_latch_reports_lock_reason_4(tmp_path, monkeypatch):
    """写路径下 safety.latched：mode=6 + lock_reason=4（界面可复位）。"""
    node = make_node(tmp_path, monkeypatch, allow_write=True)
    assert node._read_only is False
    assert node.runner.safety is not None

    st = publish_status(node)
    assert st.mode != MODE_LOCKED        # 未闩锁时不许冒充锁定

    latch_safety(node)
    st = publish_status(node)
    assert st.mode == MODE_LOCKED
    assert st.lock_reason == LOCK_REASON_SAFETY == 4


def test_read_only_outranks_safety_latch(tmp_path, monkeypatch):
    """只读优先：read_only 与 safety.latched 同时成立时仍报 3。"""
    node = make_node(tmp_path, monkeypatch, allow_write=False)
    latch_safety(node)
    st = publish_status(node)
    assert st.mode == MODE_LOCKED
    assert st.lock_reason == LOCK_REASON_OTHER == 3


# ---------------------------------------------------------------- UI 契约
# 前端没有可离线运行的单元测试框架；这里只锁定本次改动的三条契约。
def _project_root():
    """向上找同时有 Jetson_Orin_NX 与界面目录的项目根；包被单独拷走时返回 None。"""
    for parent in PKG.parents:
        if ((parent / "Jetson_Orin_NX").is_dir()
                and (parent / "机械臂操作交互界面").is_dir()):
            return parent
    return None


PROJECT = _project_root()
UI_JS = (PROJECT / "机械臂操作交互界面" / "V2" / "demo" / "js" / "ui.js"
         if PROJECT is not None else None)
CORE_JS = (PROJECT / "机械臂操作交互界面" / "V2" / "demo" / "js" / "core.js"
           if PROJECT is not None else None)


def _squash(text):
    return re.sub(r"\s+", " ", text)


def _between(text, start, end):
    i = text.index(start)
    j = text.index(end, i + len(start))
    return text[i:j]


needs_ui = pytest.mark.skipif(
    UI_JS is None or not UI_JS.exists() or CORE_JS is None or not CORE_JS.exists(),
    reason="前端源码不在本工作区（包被单独拷到 Jetson 时只跑节点语义）")


@needs_ui
def test_ui_lock_banner_separates_read_only_from_safety_latch():
    """横幅只把 3 当只读；4 必须保留复位按钮并给出安全闩锁文案。"""
    banner = _squash(_between(
        UI_JS.read_text(encoding="utf-8"),
        "UI.syncLockBanner = function", "UI.resetArmLock = function"))
    assert ("var readOnly = Number(st.mode) === 6 "
            "&& Number(st.lock_reason) === 3;") in banner
    assert ("var safetyLatch = Number(st.mode) === 6 "
            "&& Number(st.lock_reason) === 4;") in banner
    assert 'btn.classList.toggle("hidden", readOnly);' in banner
    assert "安全层已闩锁" in banner


@needs_ui
def test_ui_reset_arm_lock_only_short_circuits_read_only():
    """复位入口只对 mode=6 + 3 提前返回；reason=4 继续走 resetSafety。"""
    reset = _squash(_between(
        UI_JS.read_text(encoding="utf-8"),
        "UI.resetArmLock = function", "UI.syncAlarmBadge = function"))
    assert ("Number(UI._lockState.mode) === 6 "
            "&& Number(UI._lockState.lock_reason) === 3") in reset
    assert "APP.real.resetSafety()" in reset


@needs_ui
def test_core_skips_rest_gate_sync_only_for_read_only():
    """restGate 只对只读栈跳过；安全闩锁(4) 必须继续同步。"""
    core = CORE_JS.read_text(encoding="utf-8")
    block = _squash(_between(core, "var _readOnlyStack",
                             "if (st && typeof st.restGate"))
    assert ("Number(REAL.status.mode) === 6 "
            "&& Number(REAL.status.lock_reason) === 3") in block
    assert "=== 4" not in block
