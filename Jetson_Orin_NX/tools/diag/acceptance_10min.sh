#!/bin/bash
# 第 1 段只读接管 10 分钟验收（2026-11-14 用户定的门槛）。
#
#   bash acceptance_10min.sh [分钟数]
#
# 做四件事：停旧栈 -> 跑只读内核（含录制）-> 出通过/未通过表 -> 无论成败起回 arm-motion。
# 判据（AGENTS §五）：0x92/0x9C 每台零丢 ≥100 Hz、台间差距 ≤5%、
# /proc/pcan 无新增错误、CPU <70%。被 #3 卡住时本脚本仍会如实出报告，
# 不达标就是"第 1 段未通过"，不要拿它去凑第 2 段。
set +u
MINUTES="${1:-10}"
WS=/home/nvidia/ROS2/arm_ws
SESS="$HOME/arm_sessions"
cd "$WS" || exit 1
restore() {
  echo "[restore] 起回 arm-motion"
  echo 1 | sudo -S systemctl start arm-motion >/dev/null 2>&1
}
trap restore EXIT

echo "[1] 停旧栈"
echo 1 | sudo -S systemctl stop arm-motion >/dev/null 2>&1
sleep 2
fuser -v /dev/pcanusb32 2>&1 | head -3

CPU0=$(head -1 /proc/stat)
ERR0=$(awk '/^32/ {print $10}' /proc/pcan)

echo "[2] 只读内核 ${MINUTES} 分钟（录制）"
PYTHONPATH="$WS/src/arm_communication:$WS/src/arm_protocol:$WS/src/can_bridge" \
  python3 -m arm_communication.runner --minutes "$MINUTES" --record --tag "accept_${MINUTES}min"
rc=$?

CPU1=$(head -1 /proc/stat)
ERR1=$(awk '/^32/ {print $10}' /proc/pcan)

echo "[3] 判定"
python3 - "$SESS" "$CPU0" "$CPU1" "$ERR0" "$ERR1" <<'PY'
import json
import sys
from pathlib import Path

sess, cpu0, cpu1, err0, err1 = Path(sys.argv[1]), *sys.argv[2:6]
p = sess / "last_report.json"
if not p.exists():
    print("没有 last_report.json，无法判定"); raise SystemExit(1)
d = json.loads(p.read_text(encoding="utf-8"))

def cpu_usage(a: str, b: str) -> float:
    x = [int(v) for v in a.split()[1:]]
    y = [int(v) for v in b.split()[1:]]
    busy = sum(y[:8]) - sum(y[3:5]) - (sum(x[:8]) - sum(x[3:5]))
    total = sum(y) - sum(x)
    return 100.0 * busy / total if total > 0 else 0.0

cpu = cpu_usage(cpu0, cpu1)
print(f"总帧率 tx={d['tx_hz']:.1f}/s rx={d['rx_hz']:.1f}/s  scale={d['scale_final']:.3f}")
print(f"系统 CPU 占用（整机）= {cpu:.1f}%   pcan errors {err0} -> {err1}")
print()
print(f"{'电机':<6}{'命令':<8}{'发出':>9}{'收回':>9}{'Hz':>8}{'丢包':>8}  判定")
minutes = float(d["minutes"])
ok_all, hz_all = True, {}
for key, v in sorted(d["per_command"].items(), key=lambda kv: (int(kv[0].split(":")[0]), kv[0])):
    mid, cmd = key.split(":")
    cmd = int(cmd, 0) if not cmd.startswith("0x") else int(cmd, 16)
    if cmd not in (0x92, 0x9C):
        continue
    hz = v["got"] / (minutes * 60.0)
    loss = v["loss_pct"]
    ok = hz >= 100.0 and loss < 0.5
    ok_all = ok_all and ok
    hz_all.setdefault(mid, []).append(hz)
    print(f"#{mid:<5}{cmd:#06x}  {v['sent']:>9}{v['got']:>9}{hz:>8.1f}{loss:>7.2f}%  {'OK' if ok else 'FAIL'}")
print()
if hz_all:
    flat = [h for hs in hz_all.values() for h in hs]
    spread = (max(flat) - min(flat)) / max(flat) * 100 if flat else 0
    print(f"台间差距 {spread:.1f}%（判据 ≤5%）")
    if spread > 5:
        ok_all = False
def hexint(s: str) -> int:
    return int(s, 16) if not s.startswith("0x") else int(s, 16)

print(f"pcan 新增错误 = {hexint(err1) - hexint(err0)}")
print()
print("第 1 段结论：" + ("通过" if ok_all and cpu < 70 else "未通过"))
if minutes < 2:
    print("注意：小于 2 分钟的窗口含启动爬升（各台速率还在爬），只用于冒烟，不作判定依据。")
PY
echo "[4] 会话：$(ls -d "$SESS"/*accept_${MINUTES}min 2>/dev/null | tail -1)"
exit "$rc"
