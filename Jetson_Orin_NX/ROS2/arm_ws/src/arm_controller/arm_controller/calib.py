"""零点/偏移标定（只改 registry 显示坐标，不重写电机内部零位）。

用户 2026-11-12 的硬约束：零点由用户定义，电机的当前上电姿态不得被自动当作零点；
标定只能由用户在界面上显式触发。这里实现的是“把当前位置定义为 calib_deg°”的
软件坐标变换：V4 调 E4、V3 调 E0，并同步平移同一物理行程上的限位、上电参考位
和默认位置。完全不发 0x64/0x76，不碰 ROM，因此可回滚、可复核。
"""
from __future__ import annotations

import math
import time


def _shift_optional_deg(m: dict, key: str, delta: float) -> None:
    """把同一物理位置的旧显示坐标字段一起平移；None 保持 None。"""
    if m.get(key) is None:
        return
    m[key] = float(m[key]) + float(delta)


def apply_calibration(m: dict, current_deg: float, calib_deg: float) -> dict:
    """把 current_deg 的显示位置标定为 calib_deg；返回新档案值。

    公式：
      V4 显示 = rot2out(raw) + E4  -> E4' = E4 + (calib - current)
      V3 显示 = (rotDeg - E0)/(gear*dir)
          -> E0' = E0 + (current - calib)*gear*dir
    限位/restDeg/defaultPosDeg 都是同一显示坐标下的物理位置，必须同步平移
    (calib-current)，否则标定后限位对应的物理行程会错位。
    """
    if not (isinstance(current_deg, (int, float)) and math.isfinite(float(current_deg))):
        raise ValueError("当前角度无效，无法标定")
    if not (isinstance(calib_deg, (int, float)) and math.isfinite(float(calib_deg))):
        raise ValueError("标定角度无效，无法标定")
    cur = float(current_deg)
    tgt = float(calib_deg)
    delta = tgt - cur
    proto = str(m.get("proto") or "")
    gear = float(m.get("gear") or 1.0)
    direction = float(m.get("dir") or 1)
    if gear == 0 or not math.isfinite(gear):
        raise ValueError("减速比无效，无法标定")

    new_e0 = float("nan")
    new_e4 = float("nan")
    if proto == "V3":
        old_e0 = 0.0 if m.get("E0") is None else float(m["E0"])
        # V3 显示 = (rot - E0)/(gear*dir)
        new_e0 = old_e0 + (cur - tgt) * gear * direction
        m["E0"] = new_e0
        m["E0Date"] = time.strftime("%Y-%m-%d")
    else:
        old_e4 = float(m.get("E4") or 0.0)
        new_e4 = old_e4 + delta
        m["E4"] = new_e4

    for key in ("limMinDeg", "limMaxDeg", "restDeg", "defaultPosDeg"):
        _shift_optional_deg(m, key, delta)

    return {
        "new_e0": new_e0,
        "new_e4": new_e4,
        "delta_deg": delta,
        "lim_min_deg": float("nan") if m.get("limMinDeg") is None else float(m["limMinDeg"]),
        "lim_max_deg": float("nan") if m.get("limMaxDeg") is None else float(m["limMaxDeg"]),
        "rest_deg": float("nan") if m.get("restDeg") is None else float(m["restDeg"]),
        "default_pos_deg": float("nan") if m.get("defaultPosDeg") is None else float(m["defaultPosDeg"]),
    }
