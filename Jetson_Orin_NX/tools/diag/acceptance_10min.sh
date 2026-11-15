#!/bin/bash
# 第 1 段只读接管 10 分钟验收（2026-11-14 用户定的门槛）。
#
#   bash acceptance_10min.sh [分钟数]
#
# 做三件事：停旧栈 -> 跑只读内核（含录制）-> 无论成败都把 arm-motion 起回来。
# 判据（AGENTS §五）：0x92/0x9C 每台零丢 ≥100 Hz、台间差距 ≤5%、
# /proc/pcan 无新增错误、CPU <70%。被 #3 卡住时本脚本仍会如实出报告，
# 不达标就是"第 1 段未通过"，不要拿它去凑第 2 段。
set +u
MINUTES="${1:-10}"
WS=/home/nvidia/ROS2/arm_ws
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
echo "[2] 只读内核 ${MINUTES} 分钟（录制 + 黑匣子）"
PYTHONPATH="$WS/src/arm_communication:$WS/src/arm_protocol:$WS/src/can_bridge" \
  python3 -m arm_communication.runner --minutes "$MINUTES" --record --tag "accept_${MINUTES}min"
rc=$?
echo "[3] 报告"
python3 - "$WS" <<'PY'
import json, sys
from pathlib import Path
p = Path(sys.argv[1]) / "arm_sessions" / "last_report.json"
if not p.exists():
    print("没有 last_report.json"); raise SystemExit
d = json.loads(p.read_text(encoding="utf-8"))
print(json.dumps({k: d.get(k) for k in ("counts", "per_motor", "duration_s")}, ensure_ascii=False, indent=2)[:2000])
PY
exit "$rc"
