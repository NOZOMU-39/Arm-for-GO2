# -*- coding: utf-8 -*-
"""角度快照 / 丢圈（多圈跳变）检测的离线自检（不发帧、不开设备）。

判据来自 2026-11-24 的两类实际丢圈：
  * #2 大臂（V43，turnDeg=10°）掉电丢一档 → 显示 83.91 vs 参考 93.74，差 9.83°；
  * #1 基座（V3 单圈编码器，gear=6）丢整圈电轴 = 输出 60°。
两类的「一圈」不是一个数，所以判据必须按每台的 turnDeg（缺失时 360/gear）算，
写死 360° 会把 V4 系 10° 一档的丢圈整个漏掉。
"""
import json
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]          # .../arm_ws/src
PKG_ROOT = SRC / "arm_communication"
sys.path.insert(0, str(PKG_ROOT))
sys.path.insert(0, str(SRC / "arm_protocol"))
sys.path.insert(0, str(SRC / "arm_controller"))

from arm_communication.angle_snapshot import AngleSnapshot                   # noqa: E402


def _snap(tmp_path, motors):
    p = tmp_path / "snap.json"
    p.write_text(json.dumps({"version": 1, "motors": motors}), encoding="utf-8")
    return AngleSnapshot(p)


def test_v4_one_turn_jump_is_flagged(tmp_path):
    """#2 实测：turnDeg=10°，掉一档就是 10°。"""
    s = _snap(tmp_path, {"2": {"out_deg": 93.74}})
    v = s.observe(2, 83.91, 10.0, proto="V43")
    assert v is not None and v["jumps"] == -1
    assert abs(v["residual_deg"]) < 0.5
    assert abs(v["step_deg"] - 10.0) < 1e-6


def test_v3_full_electric_turn_in_output_units(tmp_path):
    """#1 V3：gear=6，电轴整圈 = 输出 60°，丢圈就是 60°。"""
    s = _snap(tmp_path, {"1": {"out_deg": 0.0}})
    v = s.observe(1, -60.0, 360.0 / 6.0, proto="V3")
    assert v is not None and v["jumps"] == -1


def test_wrist_turn_size_differs(tmp_path):
    """#4 turnDeg=12.78：按本台一圈算，不是 10 也不是 360。"""
    s = _snap(tmp_path, {"4": {"out_deg": 21.67}})
    v = s.observe(4, 21.67 - 2 * 12.78, 12.78, proto="V44")
    assert v is not None and v["jumps"] == -2


def test_small_drift_not_flagged(tmp_path):
    s = _snap(tmp_path, {"2": {"out_deg": 93.74}})
    assert s.observe(2, 88.0, 10.0) is None


def test_off_by_whole_turn_not_flagged(tmp_path):
    """被手推了 7°（不到一档）不是丢圈特征，不拦。"""
    s = _snap(tmp_path, {"2": {"out_deg": 93.74}})
    assert s.observe(2, 86.74, 10.0) is None


def test_within_tolerance_counts_as_jump(tmp_path):
    s = _snap(tmp_path, {"2": {"out_deg": 93.74}})
    assert s.observe(2, 83.74 + 1.0, 10.0) is not None


def test_missing_baseline_passes(tmp_path):
    s = AngleSnapshot(tmp_path / "nope.json")
    assert s.observe(3, 123.4, 10.0) is None


def test_corrupt_file_does_not_block_startup(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    s = AngleSnapshot(p)
    assert s.observe(1, 60.0, 60.0) is None


def test_legacy_axle_format_treated_as_no_baseline(tmp_path):
    """旧快照用 axle_deg 口径：读不到 out_deg 就当无基准，绝不拿错口径比。"""
    s = _snap(tmp_path, {"1": {"axle_deg": -88.6}})
    assert s.observe(1, -60.0, 60.0) is None


def test_non_finite_and_zero_step_ignored(tmp_path):
    s = _snap(tmp_path, {"1": {"out_deg": 0.0}})
    assert s.observe(1, float("nan"), 60.0) is None
    assert s.observe(1, 60.0, 0.0) is None
    assert s.verdict(1) is None


def test_verdict_is_sticky_and_clearable(tmp_path):
    s = _snap(tmp_path, {"1": {"out_deg": 0.0}})
    assert s.observe(1, 60.0, 60.0) is not None
    assert s.observe(1, 60.0, 60.0) is not None
    s.clear(1)
    assert s.verdict(1) is None


def test_save_roundtrip(tmp_path):
    p = tmp_path / "s.json"
    s = AngleSnapshot(p)
    s.observe(2, 45.5, 10.0, proto="V43")
    s.save(force=True)
    again = AngleSnapshot(p)
    assert again._saved["2"]["out_deg"] == 45.5
    assert again._saved["2"]["step_deg"] == 10.0
