# -*- coding: utf-8 -*-
"""第 3 段「算」的最小契约测试：Passthrough 不猜、不补、只交回一次。"""
from arm_controller.algorithm import KIND_STOP, Command, Passthrough


def test_passthrough_empty_by_default():
    p = Passthrough()
    assert p.step({}, 0.01) == []


def test_passthrough_returns_submitted_once():
    p = Passthrough()
    p.submit([Command(1, KIND_STOP)])
    out = p.step({1: {"deg": 0.0, "vel_dps": 0.0, "current_a": 0.0,
                     "t_ns": 0, "angle_src": 1}}, 0.01)
    assert out == [Command(1, KIND_STOP)]
    assert p.step({}, 0.01) == []


def test_passthrough_reset_not_required():
    p = Passthrough()
    p.reset()
    assert p.step({}, 0.01) == []
