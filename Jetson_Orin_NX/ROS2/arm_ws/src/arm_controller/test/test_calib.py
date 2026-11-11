"""calib 单测 —— 零点/偏移只改 registry 显示坐标，限位/参考位/默认位置同步平移"""
import math

import pytest

from arm_controller.calib import apply_calibration


def test_v4_shift_moves_e4_and_all_physical_coordinates():
    m = {"id": 3, "proto": "V43", "gear": 1.0, "dir": 1, "E4": -40.75,
         "limMinDeg": -171.5, "limMaxDeg": 77.0,
         "restDeg": -171.46, "defaultPosDeg": -166.0}
    r = apply_calibration(m, current_deg=-171.21, calib_deg=0.0)
    assert math.isclose(m["E4"], -40.75 + 171.21, abs_tol=1e-6)
    assert math.isclose(m["limMinDeg"], -0.29, abs_tol=1e-6)
    assert math.isclose(m["limMaxDeg"], 248.21, abs_tol=1e-6)
    assert math.isclose(m["restDeg"], -0.25, abs_tol=1e-6)
    assert math.isclose(m["defaultPosDeg"], 5.21, abs_tol=1e-6)
    assert math.isnan(r["new_e0"])
    assert math.isclose(r["new_e4"], 130.46, abs_tol=1e-6)


def test_v4_offset_nonzero_target():
    m = {"id": 2, "proto": "V43", "gear": 1.0, "dir": 1, "E4": 170.01,
         "limMinDeg": -40.0, "limMaxDeg": 95.0}
    apply_calibration(m, current_deg=93.71, calib_deg=90.0)
    assert math.isclose(m["E4"], 170.01 - 3.71, abs_tol=1e-6)
    assert math.isclose(m["limMinDeg"], -43.71, abs_tol=1e-6)
    assert math.isclose(m["limMaxDeg"], 91.29, abs_tol=1e-6)


def test_v3_shift_uses_gear_and_direction():
    m = {"id": 1, "proto": "V3", "gear": 6.0, "dir": -1, "E0": -92.97,
         "limMinDeg": -91.0, "limMaxDeg": 91.0}
    apply_calibration(m, current_deg=0.28, calib_deg=0.0)
    # E0' = E0 + (cur-target)*gear*dir = -92.97 + 0.28*6*(-1)
    assert math.isclose(m["E0"], -94.65, abs_tol=1e-6)
    assert math.isclose(m["limMinDeg"], -91.28, abs_tol=1e-6)
    assert math.isclose(m["limMaxDeg"], 90.72, abs_tol=1e-6)


def test_invalid_angle_rejected():
    m = {"id": 1, "proto": "V3", "gear": 1, "dir": 1}
    with pytest.raises(ValueError):
        apply_calibration(m, current_deg=float("nan"), calib_deg=0.0)
    with pytest.raises(ValueError):
        apply_calibration(m, current_deg=0.0, calib_deg=float("inf"))
