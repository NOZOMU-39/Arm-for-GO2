# -*- coding: utf-8 -*-
"""常开「黑匣子」滚动录制：每 segment_s 秒换一个会话目录，只保留最近 quota_bytes 的数据。

用途（2026-11-15 用户大纲 A 段）：它不是实验数据，而是**事故复盘**用的——总线异常、
控制接管失败、电机异常掉线时，事后能回看最近十几分钟的总线全貌（原始帧，不落解析值）。

口径：
  - 目录 `~/arm_sessions/_blackbox/`，每段 5 分钟、默认总配额 40 MB（约 16 分钟）；
  - 帧率按四台满载约 1800 帧/s × 22 B ≈ 2.4 MB/min；
  - 换段发生在总线线程里，代价是一次 flush + 建目录（毫秒级），5 分钟一次可接受；
  - 与实验录制互相独立：两者都开就是两份写，磁盘代价很小，但复盘时互不干扰。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from .recorder import SessionRecorder

DEFAULT_ROOT = "~/arm_sessions/_blackbox"
DEFAULT_SEGMENT_S = 300.0
DEFAULT_QUOTA_BYTES = 40 * 1024 ** 2


class BlackBox:
    """常开滚动录制；record() 与总线线程同频调用。"""

    def __init__(self, root: str = DEFAULT_ROOT, segment_s: float = DEFAULT_SEGMENT_S,
                 quota_bytes: int = DEFAULT_QUOTA_BYTES, meta: dict | None = None,
                 log=print):
        self.root = Path(root).expanduser()
        self.segment_s = float(segment_s)
        self.quota_bytes = int(quota_bytes)
        self.meta = dict(meta or {})
        self.log = log
        self._rec: SessionRecorder | None = None
        self._t0 = 0.0
        self._lock = threading.Lock()
        self.segments = 0
        self.dir: Path | None = None

    def start(self) -> Path:
        self._open()
        return self.dir  # type: ignore[return-value]

    def stop(self) -> dict:
        with self._lock:
            if self._rec is None:
                return {"ok": False, "error": "未启动"}
            summary = self._rec.stop()
            self._rec = None
            return {"segments": self.segments, "last": summary}

    def record(self, t_ns: int, can_id: int, data: bytes, tx: bool = False) -> None:
        if time.monotonic() - self._t0 >= self.segment_s:
            self._rotate()
        rec = self._rec
        if rec is not None:
            rec.record(t_ns, can_id, data, tx=tx)

    # ---- 内部 ---------------------------------------------------------
    def _open(self) -> None:
        rec = SessionRecorder(self.root, meta=self.meta, tag="blackbox",
                              quota_bytes=self.quota_bytes)
        self.dir = rec.start()
        self._rec = rec
        self._t0 = time.monotonic()
        self.segments += 1

    def _rotate(self) -> None:
        with self._lock:
            # 拿锁后再看一次时间：别的线程可能已经换过段
            if time.monotonic() - self._t0 < self.segment_s:
                return
            # 先开新段、再关旧段：新段开失败时旧段继续写，绝不让黑匣子静默死掉
            try:
                new = SessionRecorder(self.root, meta=self.meta, tag="blackbox",
                                      quota_bytes=self.quota_bytes)
                new_dir = new.start()
            except Exception as exc:
                self.log(f"[blackbox] 新段打开失败，继续写旧段：{type(exc).__name__}: {exc}")
                return
            old = self._rec
            self._rec = new
            self.dir = new_dir
            self._t0 = time.monotonic()
            self.segments += 1
            try:
                if old is not None:
                    old.stop()
            except Exception as exc:  # 旧段收尾失败不影响新段
                self.log(f"[blackbox] 旧段关闭失败：{type(exc).__name__}: {exc}")
