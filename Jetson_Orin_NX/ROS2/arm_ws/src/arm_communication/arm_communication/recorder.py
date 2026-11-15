# -*- coding: utf-8 -*-
"""本地录制：一次实验一个 session 目录，原始帧落盘，写盘线程与总线解耦。

口径（2026-11-14 用户定）：
  - 外设统一一套：电机原始帧与 IMU 两路原始帧放同一个 session 目录；
  - 总配额 5 GB，满了覆盖最旧的会话；带「保留」标记（.keep）的永不自动删；
  - 以短时录制为主（电池约 1 小时），录完即导出。

记录格式（小端、定长 22 字节，便于 C/NumPy 直接 mmap 读取）::

    header   : b"ARMREC01" + u32 version=1
    record   : u64 t_ns | u32 can_id | u8 dlc | u8 flags | 8s data
    flags    : bit0 = 1 表示发送(tx)，0 表示接收(rx)

不落解析值：解析可事后用同一份 arm_protocol 重算，原始帧是唯一事实源。
"""
from __future__ import annotations

import json
import queue
import struct
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

HEADER = b"ARMREC01" + struct.pack("<I", 1)
RECORD = struct.Struct("<QIBB8s")
DEFAULT_QUOTA_BYTES = 5 * 1024 ** 3
KEEP_MARKER = ".keep"


class SessionRecorder:
    """一个 session 的录制器；record() 永不阻塞、永不被磁盘拖慢。"""

    def __init__(self, root: str | Path, meta: dict | None = None, tag: str = "",
                 quota_bytes: int = DEFAULT_QUOTA_BYTES, keep: bool = False,
                 queue_size: int = 200_000):
        self.root = Path(root).expanduser()
        self.meta = dict(meta or {})
        self.tag = tag
        self.quota_bytes = int(quota_bytes)
        self.keep = bool(keep)
        self._queue: "queue.Queue[tuple]" = queue.Queue(maxsize=queue_size)
        self._thread: threading.Thread | None = None
        self._fp = None
        self._running = False
        self._t0_ns = 0
        self._t_end_ns = 0
        self.dir: Path | None = None
        self.counts = {"rx": 0, "tx": 0, "dropped": 0}
        self._pruned: list[str] = []

    # ---- 生命周期 -------------------------------------------------------
    def start(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        self._pruned = self._enforce_quota()
        stamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%dT%H-%M-%S")
        name = f"{stamp}_{self.tag}" if self.tag else stamp
        self.dir = self.root / name
        # 秒级时间戳在同一秒内多次开会撞名（黑匣子换段时尤其容易）：
        # 撞了就加序号，绝不静默失败。
        if self.dir.exists():
            for i in range(2, 100):
                alt = self.root / f"{name}-{i}"
                if not alt.exists():
                    self.dir = alt
                    break
            else:
                raise RuntimeError(f"会话目录名冲突且序号用尽：{self.dir}")
        self.dir.mkdir(parents=True, exist_ok=False)
        if self.keep:
            (self.dir / KEEP_MARKER).write_text("keep\n", encoding="utf-8")
        self._fp = open(self.dir / "motors.bin", "wb", buffering=1024 * 1024)
        self._fp.write(HEADER)
        self._running = True
        self._t0_ns = time.monotonic_ns()
        self._thread = threading.Thread(target=self._writer, name="recorder", daemon=True)
        self._thread.start()
        self._write_meta(started=True)
        return self.dir

    def stop(self) -> dict:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        if self._fp is not None:
            self._fp.flush()
            self._fp.close()
            self._fp = None
        self._t_end_ns = time.monotonic_ns()
        summary = self._write_meta(started=False)
        return summary

    # ---- 写入（总线线程调用，O(1)） -------------------------------------
    def record(self, t_ns: int, can_id: int, data: bytes, tx: bool = False) -> None:
        if not self._running:
            return
        rec = (t_ns, can_id & 0x1FFFFFFF, len(data) & 0xFF, 1 if tx else 0, bytes(data)[:8])
        try:
            self._queue.put_nowait(rec)
        except queue.Full:
            self.counts["dropped"] += 1

    # ---- 内部 -----------------------------------------------------------
    def _writer(self) -> None:
        buf = bytearray()
        while self._running or not self._queue.empty():
            try:
                rec = self._queue.get(timeout=0.05)
            except queue.Empty:
                if buf:
                    self._flush(buf)
                continue
            buf += RECORD.pack(*rec)
            self.counts["tx" if rec[3] else "rx"] += 1
            # 攒够 1 MB 或队列将空时落盘，避免每帧一次 write
            if len(buf) >= 1024 * 1024:
                self._flush(buf)
            elif self._queue.empty():
                self._flush(buf)

    def _flush(self, buf: bytearray) -> None:
        if self._fp is not None and buf:
            self._fp.write(bytes(buf))
            buf.clear()

    def _write_meta(self, started: bool) -> dict:
        assert self.dir is not None
        meta = dict(self.meta)
        meta.update({
            "tag": self.tag,
            "keep": self.keep,
            "started_ns": self._t0_ns,
            "ended_ns": self._t_end_ns,
            "counts": dict(self.counts),
            "format": "ARMREC01/1  22B/record",
        })
        if not started:
            meta["duration_s"] = round((self._t_end_ns - self._t0_ns) / 1e9, 3)
        (self.dir / "session.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return meta

    # ---- 配额：5 GB，满则删最旧；.keep 永不删 --------------------------
    def _enforce_quota(self) -> list[str]:
        # 下划线开头的是内部目录（如 `_blackbox`，它自己管 40 MB 配额），不参与本配额
        sessions = [p for p in self.root.iterdir()
                    if p.is_dir() and not p.name.startswith("_")]
        if not sessions:
            return []
        sessions.sort(key=lambda p: p.stat().st_mtime)
        total = sum(_dir_size(p) for p in sessions)
        pruned: list[str] = []
        for p in sessions:
            if total <= self.quota_bytes * 0.9:
                break
            if (p / KEEP_MARKER).exists():
                continue
            total -= _dir_size(p)
            _remove_tree(p)
            pruned.append(p.name)
        return pruned

    def free_bytes(self) -> int:
        return max(0, self.quota_bytes - sum(_dir_size(p) for p in self.root.iterdir() if p.is_dir()))


def _dir_size(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def _remove_tree(p: Path) -> None:
    for f in sorted(p.rglob("*"), reverse=True):
        if f.is_file():
            f.unlink(missing_ok=True)
        elif f.is_dir():
            f.rmdir()
    p.rmdir()
