# -*- coding: utf-8 -*-
"""registry.enable0x88 透传单测（P3-C）。

背景（日志/2026-11-18_P3控制与界面对齐方案.md）：
  node.py 的 kind=7（0x88 使能）依赖每台的 enable0x88 声明，但 registry.normalize
  原来把未知键全部丢掉 → 字段恒缺 → kind=7 恒拒。这里锁住三件事：
    1) 默认 false（X 系列手册无定义，必须显式声明，不替任何型号猜支持）；
    2) JSON 布尔 true 原样保留，非布尔一律降为 false（fail-closed）；
    3) 运行时容器 upsert/set_limits 不丢这个键（否则界面保存一次就抹掉）。
  注意：RegistryEntry.msg 契约不含该字段，界面整页保存的沿用由 node.py 负责
  （见 arm_communication/test/test_p3c_parity.py 的整页保存用例）。
"""
import pytest

from arm_controller.registry import RegistryStore, load_list, normalize


def _base(**kw):
    d = {"id": 4, "name": "手腕Pitch", "proto": "V44", "gear": 1, "dir": 1,
         "E4": 0.0, "limMinDeg": -124.0, "limMaxDeg": 85.0}
    d.update(kw)
    return d


def test_default_is_false():
    """没写就是 false：X 系列不会因为"没这个键"被当成支持 0x88。"""
    assert normalize(_base())["enable0x88"] is False


def test_true_is_kept():
    assert normalize(_base(enable0x88=True))["enable0x88"] is True


def test_false_is_kept():
    assert normalize(_base(enable0x88=False))["enable0x88"] is False


@pytest.mark.parametrize("bad", ["true", 1, 0, None, [], {}, "yes"])
def test_non_bool_falls_back_to_false(bad):
    """只认 JSON 布尔 true；字符串 "true"/数字 1 一律 false（fail-closed）。"""
    assert normalize(_base(enable0x88=bad))["enable0x88"] is False


def test_load_list_keeps_flag_per_motor():
    ms = load_list([_base(id=1, proto="V3"), _base(id=4, enable0x88=True)])
    assert ms[0]["enable0x88"] is False
    assert ms[1]["enable0x88"] is True


def test_store_upsert_keeps_flag_when_entry_carries_it():
    st = RegistryStore([_base(enable0x88=True)])
    m = st.upsert(_base(name="改名", enable0x88=True))
    assert m["enable0x88"] is True
    assert st.get(4)["enable0x88"] is True
    assert st.get(4)["name"] == "改名"


def test_store_upsert_without_flag_defaults_false():
    """不带键 = 显式降为 false（所以 node 必须从旧档案沿用，见 node.py 注释）。"""
    st = RegistryStore([_base(enable0x88=True)])
    st.upsert(_base(name="界面整页保存"))
    assert st.get(4)["enable0x88"] is False


def test_set_limits_and_remove_do_not_clobber_flag():
    st = RegistryStore([_base(enable0x88=True), _base(id=1, proto="V3")])
    st.set_limits(4, -100.0, 80.0, 30.0, 20.0)
    assert st.get(4)["enable0x88"] is True
    assert st.get(4)["limMinDeg"] == -100.0
    st.remove(1)
    assert st.get(4)["enable0x88"] is True
