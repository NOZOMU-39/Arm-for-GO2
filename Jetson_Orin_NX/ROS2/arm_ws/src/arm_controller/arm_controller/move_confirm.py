"""位置帧执行确认（丢帧自动重发）。

真机实测（2026-11-12，待办 #24）：#3 小臂在同一目标上偶发"控制器已接受、
总线帧已发出、电机就是不动"，驱动回报 err=0、抱闸已松；随后重发同一目标
就能一次到位。界面侧 900 ms 校验、手柄侧 1.2 s 校验都只能兜界面/手柄自己
发的命令，管不到算法话题和其他来源。

这里把"确认位置帧是否真的被执行"下沉到 controller：发完 0xA4 后登记
(目标角, 起始角, 帧)；tick() 用 30 Hz 遥测比对，超时且毫无进展就返回该帧
让 controller 原样重发。只在"一点没动"时才重发，运动中（已越过进展阈值）
不打扰，避免把正常慢速运动重复下发。

判据（真机标定值）：
- 到达容差 0.5°：显示角已落在目标旁，无需重发；
- 进展阈值 0.3°：相对上次采样动了这么多，就认为帧已被执行，刷新截止时间；
- 超时 0.45 s：比界面 900 ms、手柄 1.2 s 都早，先由 controller 兜；
- 最多重发 2 次，仍不动则放弃并让调用方报警（驱动器层面问题）。
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional, Tuple

DEFAULT_TIMEOUT_S = 0.45
DEFAULT_TOL_DEG = 0.5
DEFAULT_PROGRESS_DEG = 0.3
DEFAULT_MAX_RESENDS = 2

Entry = Dict[str, object]
Action = Tuple[str, int, int, int, bytes]
AngleFn = Callable[[int], Optional[float]]


class MoveConfirm:
    """每台电机独立的位置帧确认计划。

    arm() 登记一帧（首帧由调用方立即发出）；tick() 返回需要重发的
    (action, motor_id, tries, seq, frame)：
      action="resend"  原样重发；tries 为本次是第几次重发（1 起）；
      action="gaveup"  已达重发上限仍无进展，调用方应报警。
    """

    def __init__(self, timeout_s: float = DEFAULT_TIMEOUT_S,
                 tol_deg: float = DEFAULT_TOL_DEG,
                 progress_deg: float = DEFAULT_PROGRESS_DEG,
                 max_resends: int = DEFAULT_MAX_RESENDS):
        if timeout_s <= 0:
            raise ValueError("timeout_s must be > 0")
        if tol_deg < 0 or progress_deg < 0:
            raise ValueError("tol_deg/progress_deg must be >= 0")
        if max_resends < 0:
            raise ValueError("max_resends must be >= 0")
        self.timeout_s = float(timeout_s)
        self.tol_deg = float(tol_deg)
        self.progress_deg = float(progress_deg)
        self.max_resends = int(max_resends)
        self._plan: Dict[int, Entry] = {}

    # ---------------- 登记 ----------------
    def arm(self, mid: int, target_deg: float, start_deg: float, now: float,
            frame: bytes, seq: int = 0) -> None:
        """登记一帧绝对位置：目标角（显示语义）、下发时角度、原始帧。重复登记覆盖。"""
        self._plan[int(mid)] = {
            "target": float(target_deg),
            "last": float(start_deg),
            "deadline": float(now) + self.timeout_s,
            "tries": 0,
            "frame": bytes(frame),
            "seq": int(seq),
        }

    def cancel(self, mid: int) -> None:
        self._plan.pop(int(mid), None)

    def cancel_all(self) -> None:
        self._plan.clear()

    def pending(self) -> List[int]:
        return sorted(self._plan)

    def tries_of(self, mid: int) -> int:
        e = self._plan.get(int(mid))
        return int(e["tries"]) if e else 0

    # ---------------- 推进 ----------------
    def tick(self, now: float, angle_of: AngleFn) -> List[Action]:
        """按当前角度推进所有计划，返回到期动作（最多每台一条）。"""
        out: List[Action] = []
        for mid in list(self._plan):
            e = self._plan[mid]
            angle = angle_of(mid)
            if angle is not None:
                target = float(e["target"])
                if abs(float(angle) - target) <= self.tol_deg:
                    self._plan.pop(mid, None)      # 已到位
                    continue
                if abs(float(angle) - float(e["last"])) >= self.progress_deg:
                    e["last"] = float(angle)       # 还在动：刷新截止时间
                    e["deadline"] = float(now) + self.timeout_s
            if now < float(e["deadline"]):
                continue
            tries = int(e["tries"])
            if tries >= self.max_resends:
                self._plan.pop(mid, None)
                out.append(("gaveup", mid, tries, int(e["seq"]), bytes(e["frame"])))
                continue
            e["tries"] = tries + 1
            e["deadline"] = float(now) + self.timeout_s
            out.append(("resend", mid, tries + 1, int(e["seq"]), bytes(e["frame"])))
        return out
