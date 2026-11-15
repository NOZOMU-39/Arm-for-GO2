# -*- coding: utf-8 -*-
"""导出器自测：造一个假 session（V4 电机 + 假 IMU），验证 CSV/NPZ 内容。

跑法：python test/test_export.py
"""
import json
import os
import struct
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
WS = os.path.join(HERE, "..", "..")
sys.path.insert(0, os.path.join(HERE, ".."))
for p in ("arm_protocol", "arm_controller", "imu_core"):
    sys.path.insert(0, os.path.join(WS, p))

from arm_communication.export_session import export_session  # noqa: E402

REC = struct.Struct("<QIBB8s")
HEADER = b"ARMREC01" + struct.pack("<I", 1)


def i16(v):
    return struct.pack("<h", v)


def i32(v):
    return struct.pack("<i", v)


def build(tmp):
    sess = os.path.join(tmp, "2026-11-15T00-00-00_test")
    os.makedirs(sess)
    registry = [{"id": 4, "name": "腕", "proto": "V44", "gear": 1, "dir": 1,
                 "E4": 10.0, "limMinDeg": None, "limMaxDeg": None,
                 "limMaxSpd": None, "limMaxIq": None}]
    with open(os.path.join(tmp, "registry.json"), "w", encoding="utf-8") as f:
        json.dump(registry, f)
    frames = []
    t = 1_000_000_000
    for i in range(10):
        # 0x9C：温度 30、电流 1.00 A、速度 0、相位角 0
        d = bytes([0x9C, 30]) + i16(100) + i16(0) + i16(0)
        frames.append((t, 0x244, d, 0))
        t += 10_000_000
    for i in range(10):
        # 0x92：多圈 12.34°（V4 在 D4-D7）
        d = bytes([0x92, 0, 0, 0]) + i32(1234)
        frames.append((t, 0x244, d, 0))
        t += 10_000_000
    with open(os.path.join(sess, "motors.bin"), "wb") as f:
        f.write(HEADER)
        for t_ns, cid, data, flags in frames:
            f.write(REC.pack(t_ns, cid, len(data), flags, data))
    with open(os.path.join(sess, "session.json"), "w", encoding="utf-8") as f:
        json.dump({"tag": "test"}, f)

    # 假 IMU：5 条 64 B 记录
    imu_dir = os.path.join(sess, "imu", "20261115T000000Z_imu")
    os.makedirs(imu_dir)
    fmt = struct.Struct("<QII3f3f4fHb5x")
    with open(os.path.join(imu_dir, "base.bin"), "wb") as f:
        for k in range(5):
            f.write(fmt.pack(t + k * 1_000_000, k, 0,
                             0.0, 0.0, 1.0, 0.0, 0.0, 0.0,
                             1.0, 0.0, 0.0, 0.0, 0, 25))
    with open(os.path.join(imu_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({"schema": "imu-record-v1"}, f)
    return sess, os.path.join(tmp, "registry.json")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="export-")
    sess, reg = build(tmp)
    summary = export_session(sess, reg)
    ok = True

    states = os.path.join(sess, "export", "motors_states.csv")
    with open(states, encoding="utf-8") as f:
        rows = f.read().strip().splitlines()
    n = len(rows) - 1
    if n != 20:
        ok = False
        print(f"FAIL 状态行数 {n}，期望 20")
    last = rows[-1].split(",")
    deg = float(last[3])
    if abs(deg - 22.34) > 0.01:
        ok = False
        print(f"FAIL 末行角度 {deg}，期望 22.34（12.34 + E4 10）")

    imu_csv = os.path.join(sess, "export", "imu_base.csv")
    if not os.path.isfile(imu_csv) or len(open(imu_csv, encoding="utf-8").read().strip().splitlines()) != 6:
        ok = False
        print("FAIL IMU CSV 行数不对")

    npz = os.path.join(sess, "export", "motors_states.npz")
    if os.path.isfile(npz):
        try:
            import numpy as np
            d = np.load(npz)
            if len(d["t_s"]) != 20:
                ok = False
                print("FAIL npz 长度不对")
        except ImportError:
            pass
    else:
        print("（本机无 numpy，跳过 npz 检查）")

    man = json.load(open(os.path.join(sess, "export", "manifest.json"), encoding="utf-8"))
    print(f"states={n} deg={deg} imu={summary.get('imu', {})} "
          f"gaps={list(man['motors']['gaps'])}")
    print("结果: PASS" if ok else "结果: FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
