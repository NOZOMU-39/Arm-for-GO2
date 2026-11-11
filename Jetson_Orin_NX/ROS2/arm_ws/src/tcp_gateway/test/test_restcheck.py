"""上电参考位判定单测 —— 与 arm_controller/rest.py 同公式（丢圈 N 与残差）"""
import pytest

from tcp_gateway.restcheck import rest_check


def test_zero_turns_is_ok():
    """在参考位、没丢圈：N=0，不需要改 E4"""
    r = rest_check(display_deg=93.47, e4_deg=170.01, rest_deg=93.76, turn_deg=10.0)
    assert r["status"] == "ok"
    assert r["n"] == 0
    assert r["new_e4"] == pytest.approx(170.01)
    assert r["residual"] == pytest.approx(0.29)


def test_lost_one_turn_needs_fix():
    """显示比上电位置少 1 圈(10°)：E4 要加 10°(去掉残差后按 short 加)"""
    r = rest_check(display_deg=83.76, e4_deg=170.01, rest_deg=93.76, turn_deg=10.0)
    assert r["status"] == "fix"
    assert r["n"] == 1
    assert r["residual"] == pytest.approx(0.0)
    assert r["new_e4"] == pytest.approx(180.01)


def test_lost_two_turns_wrist():
    """手腕 turnDeg=12.78：差 25.56° 判 2 圈"""
    r = rest_check(display_deg=-3.65, e4_deg=-0.01, rest_deg=21.91, turn_deg=12.78)
    assert r["status"] == "fix"
    assert r["n"] == 2
    assert r["new_e4"] == pytest.approx(-0.01 + 25.56)


def test_not_integer_turns_is_refused():
    """残差超容差 = 不在参考位/档案过期：不校（2026-11-12 实况 #4 差 27.6°、残差 2.04°）"""
    r = rest_check(display_deg=-5.69, e4_deg=-0.01, rest_deg=21.91, turn_deg=12.78)
    assert r["status"] == "not_integer"
    assert r["new_e4"] is None
    assert r["residual"] == pytest.approx(2.04)


def test_missing_archive():
    """#3 现状：控制器档案没有 restDeg/turnDeg"""
    r = rest_check(display_deg=-169.93, e4_deg=-169.93, rest_deg=None, turn_deg=None)
    assert r["status"] == "no_archive"
    assert r["new_e4"] is None


def test_bad_inputs():
    assert rest_check(None, 0.0, 10.0, 10.0)["status"] == "no_data"
    assert rest_check(0.0, 0.0, 10.0, 0.0)["status"] == "bad_turn"
    # 容差必须小于半圈：turn=10 时 tol=5 无效
    assert rest_check(0.0, 0.0, 10.0, 10.0, tol_deg=5.0)["status"] == "bad_turn"
    assert rest_check("x", 0.0, 10.0, 10.0)["status"] == "no_data"
