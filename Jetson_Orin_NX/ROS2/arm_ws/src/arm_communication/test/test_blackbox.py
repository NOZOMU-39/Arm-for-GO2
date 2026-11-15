# -*- coding: utf-8 -*-
"""黑匣子滚动环的离线自测：换段、配额淘汰、记录格式、换段不丢数据。

跑法：python test/test_blackbox.py
"""
import os
import struct
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from arm_communication.blackbox import BlackBox  # noqa: E402

HEADER = b"ARMREC01" + struct.pack("<I", 1)
REC = 22


def _feed(bb, n, every=200, sleep_s=0.13):
    for i in range(n):
        bb.record(time.monotonic_ns(), 0x141, bytes(8), tx=(i % 2 == 0))
        if i % every == 0:
            time.sleep(sleep_s)


def _inspect(root):
    dirs = sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)))
    total, records, bad = 0, 0, []
    for d in dirs:
        p = os.path.join(root, d, "motors.bin")
        if not os.path.isfile(p):
            bad.append(f"{d}: 无 motors.bin")
            continue
        size = os.path.getsize(p)
        total += size
        records += (size - 12) // REC
        with open(p, "rb") as f:
            head = f.read(12)
        if head != HEADER:
            bad.append(f"{d}: 头不对")
        if (size - 12) % REC != 0:
            bad.append(f"{d}: 长度不是 12+22n（{size}）")
    return dirs, total, records, bad


def main() -> int:
    ok = True

    # 第一段：配额足够大，验证「换段不丢数据」
    tmp = tempfile.mkdtemp(prefix="blackbox-")
    bb = BlackBox(root=tmp, segment_s=0.12, quota_bytes=1024 * 1024, log=lambda *a: None)
    bb.start()
    _feed(bb, 1600)
    bb.stop()
    dirs, total, records, bad = _inspect(tmp)
    if bb.segments < 5:
        ok = False
        print(f"FAIL 只换了 {bb.segments} 段（期望 ≥5）")
    if records != 1600:
        ok = False
        print(f"FAIL 换段丢数据：落盘 {records} 条，应为 1600")
    if bad:
        ok = False
        print("FAIL 段文件异常：" + "；".join(bad[:5]))
    print(f"[换段] segments={bb.segments} 保留={len(dirs)} 段 records={records} total={total} B")

    # 第二段：小配额，验证「满了覆盖最旧」
    tmp2 = tempfile.mkdtemp(prefix="blackbox-q-")
    quota = 12 * 1024
    bb2 = BlackBox(root=tmp2, segment_s=0.12, quota_bytes=quota, log=lambda *a: None)
    bb2.start()
    _feed(bb2, 2400)
    bb2.stop()
    dirs2, total2, _, bad2 = _inspect(tmp2)
    if bad2:
        ok = False
        print("FAIL 配额段文件异常：" + "；".join(bad2[:5]))
    if total2 > quota * 2:
        ok = False
        print(f"FAIL 配额失效：剩余 {total2} B > 2×{quota} B")
    if len(dirs2) >= 3 + bb2.segments:
        ok = False
        print("FAIL 配额没有淘汰旧段")
    print(f"[配额] segments={bb2.segments} 保留={len(dirs2)} 段 合计={total2} B 配额={quota} B")

    print("结果: PASS" if ok else "结果: FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
