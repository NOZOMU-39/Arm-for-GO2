"""上电参考位（多圈丢失）判定 —— 纯函数，与 `arm_controller/rest.py` 同一公式。

为什么网关里也要有一份：
  「核对上电位置」与「修正显示偏移」必须在 Jetson 侧用**控制器档案**（restDeg/turnDeg/E4）
  和控制器自己算出的显示角来判，界面缓存可能过期——2026-11-12 实况：界面本地 #3 还留着
  11-07 的 restDeg=-171.46，而控制器档案里 #3 的 restDeg/turnDeg 是空的。
  网关拿不到原始 0x92 角，但显示角 = rot2out(raw) + E4，所以
  E4_new = restDeg − rot2out(raw) = E4 + (restDeg − display)，不需要 raw。

判定（与 rest.py 逐行同义）：
  short = rest − display;  N = round(short / turn);  残差 = short − N×turn
  |残差| ≤ tol → 认整数圈（N 正 = 丢圈、显示不足；N 负 = 多计）；
  否则 → 不在参考位 / 档案过期 → 不校，交人工。
  容差硬界 tol < turn/2（turn=10° 时 2° 合法）。
"""
from __future__ import annotations

DEFAULT_TOL_DEG = 2.0


def _result(status, short=None, n=None, residual=None, new_e4=None):
    return {"status": status, "short": short, "n": n,
            "residual": residual, "new_e4": new_e4}


def rest_check(display_deg, e4_deg, rest_deg, turn_deg,
               tol_deg: float = DEFAULT_TOL_DEG) -> dict:
    """显示角 + 档案 → 判定结果。

    display_deg: 控制器算出的显示角（已含 E4）
    e4_deg: registry.E4 | rest_deg: registry.restDeg（显示语义）| turn_deg: registry.turnDeg
    返回 {status, short, n, residual, new_e4}：
      ok          显示与上电位置一致（N=0）
      fix         整数圈偏差，可写回 new_e4
      no_archive  缺 restDeg/turnDeg 档案
      no_data     没有实测显示角
      bad_turn    圈角非法
      not_integer 非整圈（不在参考位/档案过期），new_e4 为 None
    """
    if display_deg is None or e4_deg is None:
        return _result("no_data")
    if rest_deg is None or turn_deg is None:
        return _result("no_archive")
    try:
        turn = float(turn_deg)
        rest = float(rest_deg)
        disp = float(display_deg)
        e4 = float(e4_deg)
        tol = float(tol_deg)
    except (TypeError, ValueError):
        return _result("no_data")
    if not (turn > 0):
        return _result("bad_turn")
    if not (0 < tol < abs(turn) / 2.0):
        return _result("bad_turn")
    short = rest - disp
    n = int(round(short / turn))
    resid = short - n * turn
    if abs(resid) > tol:
        return _result("not_integer", short=short, n=n, residual=resid)
    if n == 0:
        return _result("ok", short=short, n=0, residual=resid, new_e4=e4)
    return _result("fix", short=short, n=n, residual=resid, new_e4=e4 + short)
