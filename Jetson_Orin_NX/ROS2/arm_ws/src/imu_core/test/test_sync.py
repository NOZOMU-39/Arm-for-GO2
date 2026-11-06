# -*- coding: utf-8 -*-
"""M3 单测：双路互相关时延估计（合成信号，已知延迟）。"""
import math
import os
import shutil
import tempfile
import unittest

from imu_core import record
from imu_core.sync import cross_lag


def _write_session(root, delay_ms, seconds=15.0, rate=1000):
    """写一段合成录制：两路受同一宽带激励，B 相对 A 延迟 delay_ms。

    必须用宽带信号：纯正弦的互相关是周期性的，峰值会落在相邻周期上
    （第一版就是这么测出 -178 ms 假峰）。真实敲击/晃动本来就是宽带，
    这条也顺便说明了「激励要敲得短、能量要宽」。
    """
    import random
    rnd = random.Random(1234)
    n = int(seconds * rate)
    d = int(round(delay_ms / 1000.0 * rate))
    src = []
    v = 0.0
    for _ in range(n):
        v = 0.9 * v + rnd.gauss(0.0, 1.0)      # 低通一点，更像真实机械响应
        src.append(v)
    w = record.SessionWriter(root, tag="syn", streams={"muzzle": {}, "base": {}})
    t0 = 1_700_000_000_000_000_000
    for i in range(n):
        a = src[i]
        b = src[i - d] if i >= d else 0.0
        ns = t0 + i * 1_000_000
        rec_a = record.pack_fields(ns, i, i, (0.0, 0.0, 0.0), (a, 0.0, 0.0),
                                   (1.0, 0.0, 0.0, 0.0), 0x1a00, 30)
        rec_b = record.pack_fields(ns, i, i, (0.0, 0.0, 0.0), (b, 0.0, 0.0),
                                   (1.0, 0.0, 0.0, 0.0), 0x1a00, 30)
        w.append_blob("muzzle", rec_a, ns)
        w.append_blob("base", rec_b, ns)
    w.close()
    return w.dir


class TestSyncLag(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="imu-sync-")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_recovers_known_delay(self):
        d = _write_session(self.root, delay_ms=12.0)
        res = cross_lag(d, "muzzle", "base", decim=10, max_lag_ms=200.0)
        self.assertTrue(res["ok"], res)
        self.assertAlmostEqual(res["lag_ms"], 12.0, delta=2.0)
        self.assertGreater(res["peak_ncc"], 0.5)

    def test_zero_delay(self):
        d = _write_session(self.root, delay_ms=0.0)
        res = cross_lag(d, "muzzle", "base")
        self.assertTrue(res["ok"], res)
        self.assertAlmostEqual(res["lag_ms"], 0.0, delta=2.0)

    def test_uncorrelated_gives_low_ncc(self):
        import math as m
        w = record.SessionWriter(self.root, tag="nc", streams={"muzzle": {}, "base": {}})
        t0 = 1_700_000_000_000_000_000
        for i in range(15000):
            t = i / 1000.0
            a = m.sin(2 * m.pi * 3.0 * t)
            b = m.sin(2 * m.pi * 7.0 * t + 0.7)
            ns = t0 + i * 1_000_000
            w.append_blob("muzzle", record.pack_fields(ns, i, i, (0.0, 0.0, 0.0), (a, 0.0, 0.0),
                                                       (1.0, 0.0, 0.0, 0.0), 0x1a00, 30), ns)
            w.append_blob("base", record.pack_fields(ns, i, i, (0.0, 0.0, 0.0), (b, 0.0, 0.0),
                                                     (1.0, 0.0, 0.0, 0.0), 0x1a00, 30), ns)
        w.close()
        res = cross_lag(w.dir, "muzzle", "base")
        self.assertTrue(res["ok"], res)
        self.assertLess(res["peak_ncc"], 0.3)


if __name__ == "__main__":
    unittest.main()
