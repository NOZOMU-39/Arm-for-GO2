"""使能闩锁与失能回显确认（2026-11-11 主动力事故后的安全链补丁）

背景: 0x80(失能) 有回显, 但旧 controller 只把回显当心跳; 失能帧丢失时无人知道,
且失能后仍会放行 0x81/0xA2, 可能把电机重新施力。这里把两件事拆成纯逻辑:
  - command_allowed: 失能后拒绝运动类指令; 停止保持(kind=3)与显式使能(kind=7)都可恢复上力
  - DisableTracker: 0x80 发出后等回显, 超时重发, 仍无则报失败
纯 Python, 无 ROS 依赖, 便于单测。
"""

# kind=3(停止保持/0x81) 不在此列: 它是失能后的恢复上力动作, 语义已在控制器里限定。
MOVELIKE_KINDS = frozenset({1, 2, 5, 6})


def command_allowed(kind: int, armed) -> bool:
    """armed: True=已使能, False=已失能, None=未知(冷启动, 放行)。

    失能态下放行 kind=3(停止保持, 会恢复上力)、kind=4(失能, 幂等)、kind=7(使能);
    其它运动类(0xA2/定位/相对/回位)一律拒绝, 避免 0x80 之后被运动帧重新施力。
    """
    if armed is False and int(kind) in MOVELIKE_KINDS:
        return False
    return True


class DisableTracker:
    """按电机跟踪 0x80 回显: 超时重发, 最多 max_tries 次, 仍无回显则失败。

    tick() 返回动作列表: ("retry", mid, tries, seq) / ("fail", mid, tries, seq)。
    """

    # 2026-11-12 真机: #3 小臂的驱动会静默丢弃命令帧(位置帧已证 28%)，失能帧
    # 同样会被丢——实测一次双击失能里连续 4 帧 0x80(约 550 ms)都没回显，3 s 后
    # 再发一帧立刻回显；同一台 15 次探测里首帧约 1/3 不回显、1~2 次重发就能恢复。
    # 实测里还见到回显拖到 1.3 s 才来，因此确认窗口从 0.48 s 放宽到 2.0 s(9 帧)，\n    # 仍无回显才是真问题。
    def __init__(self, interval: float = 0.25, max_tries: int = 8):
        self.interval = float(interval)
        self.max_tries = int(max_tries)
        self._pending = {}

    def start(self, mid: int, seq: int, now: float):
        """登记一次失能; 返回被替换掉的旧 seq(没有则 None)。"""
        old = self._pending.get(mid)
        self._pending[mid] = {"seq": int(seq), "deadline": float(now) + self.interval,
                              "tries": 0}
        return old["seq"] if old else None

    def on_echo(self, mid: int):
        """收到 0x80 回显; 返回对应 seq(没有 pending 则 None)。"""
        st = self._pending.pop(mid, None)
        return st["seq"] if st else None

    def cancel(self, mid: int):
        """取消(如停止保持/使能命令抢先到达); 返回对应 seq。"""
        st = self._pending.pop(mid, None)
        return st["seq"] if st else None

    def tick(self, now: float):
        out = []
        for mid, st in list(self._pending.items()):
            if float(now) < st["deadline"]:
                continue
            if st["tries"] < self.max_tries:
                st["tries"] += 1
                st["deadline"] = float(now) + self.interval
                out.append(("retry", mid, st["tries"], st["seq"]))
            else:
                self._pending.pop(mid, None)
                out.append(("fail", mid, st["tries"], st["seq"]))
        return out

    def pending(self):
        return dict(self._pending)
