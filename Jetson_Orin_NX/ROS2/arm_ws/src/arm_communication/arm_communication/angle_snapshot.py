# -*- coding: utf-8 -*-
"""角度快照：跨掉电记住每台的**电轴角**，用来识别"多圈跳变"（丢圈）。

为什么需要（2026-11-24 #1 基座云台自转 60°+丢一圈事故）：
  绝对位置族（0xA4 定位、0xA4 保持、界面显示）都以「固件多圈角」为基准。
  单圈绝对值编码器／异常断电时固件圈号可能丢一圈 = 电轴 360° = 输出 360°/gear。
  此时任何"保持在当前角"或"定位到 X°"都会先转整整一圈才到对的位置，
  界面与物理同时差一圈，操作者看到的就是"电机自己转 60° 并丢圈"。

判据（只用整圈残差，不用阈值猜）：
  重启后第一次拿到的**显示角**与快照之差 ≈ N × 该台的「一圈」判为丢圈（N≠0，残余 ≤ tol）。
  「一圈」= 注册表 turnDeg（V4 系多圈计数一档，如 10°/12.78°）；缺 turnDeg 的协议
  （V3 单圈编码器）用 360/gear（电轴整圈折算到输出轴，如 6:1 时 60°）。
  被手推着走了别的角度不会精确落在整圈上；只有"圈号"丢了才会这样。
  判丢圈的台在人工确认（设零/标定）之前**不允许绝对位置帧**，只允许点动与停止。

存储：JSON，原子写（tmp + replace），默认 2 s 节流落盘。文件损坏按"无基准"处理，
绝不因为读不到快照就拒绝开机。
"""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

DEFAULT_TOL_DEG = 2.0            # 整圈判定残余容差（电轴角，度）
DEFAULT_SAVE_INTERVAL_S = 2.0    # 快照落盘节流（s）


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(float(x))


class AngleSnapshot:
    """每台电轴角的掉电快照 + 首次观测时的丢圈判定。"""

    def __init__(self, path, tol_deg: float = DEFAULT_TOL_DEG,
                 save_interval_s: float = DEFAULT_SAVE_INTERVAL_S,
                 logger=None):
        self.path = Path(str(path)).expanduser()
        self.tol = max(0.1, float(tol_deg))
        self.save_interval_s = max(0.0, float(save_interval_s))
        self._log = logger
        self._saved: dict[str, dict] = {}
        self._now: dict[str, dict] = {}
        self._verdict: dict[int, dict | None] = {}   # 每台只判一次（首帧定终身）
        self._last_save = 0.0
        self.load()

    # ---- 持久化 ---------------------------------------------------------
    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._saved = {}
            return
        except (OSError, ValueError) as exc:
            # 损坏/半截文件按"无基准"处理：宁可少一层保护，也不能让节点起不来
            self._saved = {}
            if self._log is not None:
                self._log.warn(f"角度快照读取失败({self.path}): {exc}；本次按无基准处理")
            return
        motors = raw.get("motors") if isinstance(raw, dict) else None
        self._saved = dict(motors) if isinstance(motors, dict) else {}

    def save(self, force: bool = False) -> None:
        """把当前电轴角写盘（节流）。`force=True` 用于收尾/退出。"""
        now = time.monotonic()
        if not force and (now - self._last_save) < self.save_interval_s:
            return
        if not self._now:
            return
        payload = {
            "version": 1,
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "tol_deg": self.tol,
            "motors": self._now,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
            os.replace(tmp, self.path)      # 原子替换：掉电不会留下半截 JSON
            self._last_save = now
        except OSError as exc:
            if self._log is not None:
                self._log.warn(f"角度快照写入失败({self.path}): {exc}")

    # ---- 判定 -----------------------------------------------------------
    def verdict(self, mid: int) -> dict | None:
        """该台的丢圈判决；None = 正常/未判定。"""
        return self._verdict.get(int(mid))

    def observe(self, mid: int, out_deg, step_deg, proto: str = "") -> dict | None:
        """记录一台的当前**显示角**，并在第一次观测时做丢圈判定。

        out_deg ：显示语义角（输出轴，含 E0/E4/方向），与 restcheck 同一口径。
        step_deg：该台「多圈计数掉一档」在输出轴上的角度 = turnDeg；
                  没有 turnDeg 的协议（V3 单圈编码器）传 360/gear。
        返回本次（或已缓存的）判决；None = 正常或无法判定。
        """
        if not _finite(out_deg) or not _finite(step_deg) or float(step_deg) <= 0:
            return self.verdict(mid)
        key = str(int(mid))
        cur = float(out_deg)
        step = float(step_deg)
        self._now[key] = {
            "out_deg": round(cur, 3),
            "step_deg": round(step, 4),
            "proto": str(proto or ""),
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        if int(mid) in self._verdict:
            return self._verdict[int(mid)]
        snap = self._saved.get(key)
        base = snap.get("out_deg") if isinstance(snap, dict) else None
        if not _finite(base):
            # 首次运行/快照缺失：没有基准就不判（不拿"猜"当安全边界）
            self._verdict[int(mid)] = None
            return None
        delta = cur - float(base)
        # 丢的「一档」由本台 turnDeg 决定（V3 用 360/gear）：不同电机的圈大小不同，
        # 写死 360° 会让 V4 系 10° 一档的丢圈完全漏判（2026-11-24 #2 实测）。
        jumps = int(round(delta / step))
        residual = delta - jumps * step
        if jumps != 0 and abs(residual) <= self.tol:
            v = {
                "mid": int(mid),
                "jumps": jumps,
                "before_out_deg": round(float(base), 3),
                "after_out_deg": round(cur, 3),
                "step_deg": round(step, 3),
                "delta_deg": round(delta, 3),
                "residual_deg": round(residual, 3),
                "reason": (f"显示角较掉电前跳了 {jumps} 个丢圈档"
                           f"（每档 {step:.2f}°，残差 {residual:+.2f}°）；"
                           "绝对位置基准已不可信"),
            }
            self._verdict[int(mid)] = v
            return v
        self._verdict[int(mid)] = None
        return None

    def clear(self, mid: int) -> None:
        """人工确认后解除该台的丢圈判决（设零/标定成功时调用）。"""
        self._verdict.pop(int(mid), None)
