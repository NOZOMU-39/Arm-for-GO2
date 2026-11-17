#!/bin/bash
# 第 1 段只读接管 10 分钟验收（2026-11-17 双总线版）。
#
#   bash acceptance_10min.sh [分钟数]
#
# 做四件事：停新栈 -> 跑多总线只读内核（含录制 + IMU）-> 出通过/未通过表 -> 无论成败起回新栈。
#
# 判据（2026-11-17 用户确认，取代原「台间 ≤5%」）：
#   - 每台 0x9C/0x92 收回 ≥100 Hz，且每命令丢包 ≤0.1%（计数式，不用窗口配对）；
#   - 每台 0x9A 丢包 ≤1%；
#   - 每台相邻发送间隔最大 <100 ms（无 100 ms 静默）；
#   - 所有电机都落位（assignment.unmapped 为空）；
#   - /proc/pcan 所有总线 errors 无新增；
#   - 只读内核进程 CPU <70%（单核百分比；另打印整机 CPU 供参考）。
# 不达标就是「第 1 段未通过」，不要拿它去凑第 2 段。
set +u
MINUTES="${1:-10}"
DEVICES="${2:-auto}"
WS=/home/nvidia/ROS2/arm_ws
SESS="$HOME/arm_sessions"
cd "$WS" || exit 1

restore() {
  echo "[restore] 起回 arm-communication + arm-gateway"
  echo 1 | sudo -S systemctl start arm-communication >/dev/null 2>&1
  echo 1 | sudo -S systemctl start arm-gateway >/dev/null 2>&1
}
trap restore EXIT

echo "[1] 停新栈（arm-motion 已 disable，仍显式停一次防外部拉起）"
echo 1 | sudo -S systemctl stop arm-communication arm-gateway >/dev/null 2>&1
echo 1 | sudo -S systemctl stop arm-motion >/dev/null 2>&1
sleep 2
fuser -v /dev/pcanusb32 /dev/pcanusb33 2>&1 | head -6

CPU0=$(head -1 /proc/stat)
ERR0=$(python3 - <<'PY'
import re
s = 0
try:
    for line in open('/proc/pcan'):
        f = line.split()
        if f and f[0].isdigit():
            s += int(f[-1], 0)
except OSError:
    pass
print(s)
PY
)

echo "[2] 多总线只读内核 ${MINUTES} 分钟（录制 + IMU）"
PYTHONPATH="$WS/src/arm_communication:$WS/src/arm_protocol:$WS/src/can_bridge" \
  python3 -m arm_communication.multi --minutes "$MINUTES" --record --imu \
  --tag "accept_${MINUTES}min" --devices "$DEVICES"
rc=$?

CPU1=$(head -1 /proc/stat)
ERR1=$(python3 - <<'PY'
import re
s = 0
try:
    for line in open('/proc/pcan'):
        f = line.split()
        if f and f[0].isdigit():
            s += int(f[-1], 0)
except OSError:
    pass
print(s)
PY
)

echo "[3] 判定"
SESSION=$(ls -dt "$SESS"/*"accept_${MINUTES}min" 2>/dev/null | head -1)
python3 - "$SESS" "$SESSION" "$CPU0" "$CPU1" "$ERR0" "$ERR1" <<'PY'
import json
import sys
from pathlib import Path

sess_root, sess_dir, cpu0, cpu1, err0, err1 = sys.argv[1:7]
if sess_dir:
    p = Path(sess_dir) / "report.json"
else:
    p = Path(sess_root) / "last_report.json"
if not p.exists():
    p = Path(sess_root) / "last_report.json"
if not p.exists():
    print("没有 report.json / last_report.json，无法判定")
    raise SystemExit(1)
d = json.loads(p.read_text(encoding="utf-8"))

def cpu_usage(a: str, b: str) -> float:
    x = [int(v) for v in a.split()[1:]]
    y = [int(v) for v in b.split()[1:]]
    busy = sum(y[:8]) - sum(y[3:5]) - (sum(x[:8]) - sum(x[3:5]))
    total = sum(y) - sum(x)
    return 100.0 * busy / total if total > 0 else 0.0

def hexint(s: str) -> int:
    return int(s, 16) if s.lower().startswith("0x") else int(s, 0)

cpu = cpu_usage(cpu0, cpu1)
proc_cpu = d.get("cpu_pct")
print(f"会话：{p.parent}")
print(f"总帧率 tx={d.get('buses', {}).get('tx', 0)}/s "
      f"rx={d.get('buses', {}).get('rx', 0)}/s  "
      f"整机 CPU={cpu:.1f}%  内核进程 CPU={proc_cpu}%")
print(f"pcan errors {err0} -> {err1}")
print()
print(f"{'总线':<16}{'电机':<6}{'命令':<8}{'发出':>9}{'收回':>9}{'Hz':>8}{'丢包':>8}  判定")

ok_all = True
unmapped = d.get("assignment", {}).get("unmapped", [])
if unmapped:
    print(f"未落位电机：{unmapped}")
    ok_all = False

for mid_s, m in sorted(d.get("per_motor", {}).items(), key=lambda kv: int(kv[0])):
    mid = int(mid_s)
    bus = m.get("bus") or "-"
    gap = m.get("tx_gap_ms") or {}
    if (gap.get("max") or 0) >= 100.0:
        print(f"{str(bus):<16}#{mid:<5}{'':<8}{'':>9}{'':>9}{'':>8}{'':>8}  FAIL 静默 {gap.get('max')} ms")
        ok_all = False
    for cmd_s, v in sorted(m.get("commands", {}).items()):
        cmd = int(cmd_s, 16)
        if cmd not in (0x92, 0x9C, 0x9A):
            continue
        hz = float(v.get("hz") or 0.0)
        loss = v.get("loss_pct")
        sent = int(v.get("sent") or 0)
        if cmd in (0x92, 0x9C):
            ok = sent > 0 and hz >= 100.0 and loss is not None and loss <= 0.1
        else:
            ok = sent > 0 and loss is not None and loss <= 1.0
        ok_all = ok_all and ok
        loss_s = "  -  " if loss is None else f"{loss:5.2f}%"
        print(f"{str(bus):<16}#{mid:<5}{cmd:#06x}  {sent:>9}{int(v.get('recv') or 0):>9}"
              f"{hz:>8.1f}{loss_s:>8}  {'OK' if ok else 'FAIL'}")

d_err = hexint(err1) - hexint(err0)
print()
print(f"pcan 新增错误 = {d_err}")
if d_err != 0:
    ok_all = False
if proc_cpu is not None and proc_cpu >= 70.0:
    print(f"内核进程 CPU {proc_cpu}% ≥70%")
    ok_all = False
if cpu >= 70.0:
    print(f"整机 CPU {cpu:.1f}% ≥70%（仅提示；判定看内核进程 CPU）")
print()
print("第 1 段双总线结论：" + ("通过" if ok_all else "未通过"))
if float(d.get("elapsed_s") or 0) < 120:
    print("注意：小于 2 分钟的窗口含启动爬升，只用于冒烟，不作判定依据。")
PY
echo "[4] 会话：$SESSION"
if [ "$rc" -ne 0 ]; then
  echo "[warn] 内核返回码 $rc"
fi
exit "$rc"
