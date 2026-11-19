#!/bin/bash
# -*- coding: utf-8 -*-
# stack_start.sh — 新栈台架安全启动（只生成，本机不执行）
#
# 设计目标：一个人照着做也不会漏步骤；任何一步不满足就停下来，不自动 enable。
#
# 顺序：tmux ops 内确认 -> sudo 认证 -> 停旧栈/新栈 -> 只读预检（含 pcan 基线）
#       -> 手动前台起 node（blackbox:=true）-> 4/4 就绪 -> 采 10 s 日志 -> 交给操作者
#       -> Ctrl-C 时先发 0x81（写模式再可选 0x80 #4）-> 再停 node -> 复核收尾
#
# 用法：
#   bash stack_start.sh                    # 只读台架：4/4，allow_write=false
#   bash stack_start.sh --mode write       # 写入台架：#4，allow_write=true
#   bash stack_start.sh --mode write --disable-id none
#   REMOTE_MOTION=true bash stack_start.sh --mode write   # 允许界面/网关遥控（联调用）
#   bash stack_start.sh --yes              # 跳过只读确认（不跳过写模式口令）
#
# 写模式必须输入 WRITE-BENCH-4；只允许 #4 失能，禁止对其他轴发 0x80。
# 不自动 enable 任何 unit；退出后不会自动起回 arm-motion，恢复命令会打印出来。
set -o pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$0")" && pwd)
WS="/home/nvidia/ROS2/arm_ws"
MODE="readonly"
WRITE=0
ALLOW="false"
REMOTE_MOTION="${REMOTE_MOTION:-false}"
ASSUME_YES=0
ACCEPT_WRITE=0
DISABLE_ID="4"
RECORD="false"
IMU="false"
TAG=""
BASELINE="/tmp/claude/armgo2/preflight-baseline.txt"
LOG_DIR="/tmp/claude/armgo2"
LOG=""
NODE_PID=""
LEAVE_NODE=0
BB_DIR=""
ST_MODE=""
ST_IDS=""
ST_TX=""
ST_RX=""
ST_ALARM=""

usage() {
  cat <<'EOF'
用法：bash stack_start.sh [选项]

  --mode readonly|write   台架模式（默认 readonly；write 必须输入确认口令）
  --write                  等价于 --mode write
  --disable-id 4|none     写模式退出时是否对 #4 发 0x80 失能（默认 4；只允许 4 或 none）
  --yes                    跳过只读模式的交互确认（写模式仍需口令）
  --accept-write-risk      跳过写模式口令（仅限自动化；仍会做全部预检）
  --record                 node 开 record（默认关；blackbox 始终开）
  --imu                    node 开 IMU（默认关）
  --tag NAME               会话 tag（默认 bench_<时间戳>）
  --baseline FILE          pcan 基线文件（默认 /tmp/claude/armgo2/preflight-baseline.txt）
  --ws PATH                ROS 工作区（默认 /home/nvidia/ROS2/arm_ws）
  -h, --help               显示本帮助

必须从 tmux 会话 ops 内运行。脚本只生成/使用手动 node，不 systemctl start 新栈 unit，
不 enable 任何 unit；失败即停，不自动拉起旧栈。
EOF
}

die() { printf '[FAIL] %s\n' "$*" >&2; exit 1; }
info() { printf '[info] %s\n' "$*"; }
ok() { printf '[ OK ] %s\n' "$*"; }
warn() { printf '[WARN] %s\n' "$*"; }
section() { printf '\n== %s ==\n' "$*"; }

while (($#)); do
  case "$1" in
    --mode)
      MODE="$2"
      shift 2
      ;;
    --write)
      MODE="write"
      shift
      ;;
    --disable-id)
      DISABLE_ID="$2"
      shift 2
      ;;
    --yes)
      ASSUME_YES=1
      shift
      ;;
    --accept-write-risk)
      ACCEPT_WRITE=1
      shift
      ;;
    --record)
      RECORD="true"
      shift
      ;;
    --imu)
      IMU="true"
      shift
      ;;
    --tag)
      TAG="$2"
      shift 2
      ;;
    --baseline)
      BASELINE="$2"
      shift 2
      ;;
    --ws)
      WS="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数：$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "$MODE" in
  readonly) WRITE=0; ALLOW="false" ;;
  write) WRITE=1; ALLOW="true" ;;
  *) echo "错误：--mode 只能是 readonly/write（收到 '$MODE'）" >&2; exit 2 ;;
esac

if ((WRITE)); then
  case "$DISABLE_ID" in
    4|none) ;;
    *)
      echo "错误：--disable-id 只允许 4 或 none；禁止对其他轴失能" >&2
      exit 2
      ;;
  esac
else
  DISABLE_ID="none"
fi

if [ -z "$TAG" ]; then
  TAG="bench_$(date +%Y%m%d_%H%M%S)"
fi
LOG="$LOG_DIR/$TAG.log"

# ---------------------------------------------------------------------------
# 前置：tmux ops 与交互确认
# ---------------------------------------------------------------------------
require_tmux_ops() {
  if [ -z "$TMUX" ]; then
    echo "拒绝：必须在 tmux 会话 ops 内运行（项目规定远程操作不旁路）。" >&2
    echo "  ssh -i ~/.ssh/id_ed25519_jetson_go2 nvidia@<jetson>" >&2
    echo "  tmux attach -t ops        # 没有就 tmux new-session -s ops" >&2
    exit 2
  fi
  if ! command -v tmux >/dev/null 2>&1; then
    echo "拒绝：找不到 tmux" >&2
    exit 2
  fi
  local sess
  sess=$(tmux display-message -p '#S' 2>/dev/null || true)
  if [ "$sess" != "ops" ]; then
    echo "拒绝：当前 tmux 会话是 '$sess'，必须用 ops" >&2
    exit 2
  fi
  ok "运行在 tmux 会话 ops"
}

print_physical_checklist() {
  cat <<'EOF'
起栈前逐条确认（不满足就现在退出）：
  [ ] 机械臂已支撑：大臂不高举，#3 小臂在低势能位；#4 手腕下方有软垫
  [ ] 一只手随时能按急停/断电，另一只手不碰臂；工作区无人
  [ ] 电池满电（记录电压；事故当晚低电可能是 bus-off 诱因）
  [ ] 今天只动 #4；#2 角度异常未定论，禁止对 #2 发写帧
  [ ] 已知会停 arm-motion；重启会回到旧栈（它仍 enabled）
  [ ] 写模式：gamepad 与 input-map-sync 已停；gateway 不启动；只允许一个命令源
EOF
}

confirm_or_exit() {
  local ans
  print_physical_checklist
  if ((WRITE)); then
    cat <<'EOF'
写模式风险：本脚本会以 allow_write=true 起 node，能真的发 0x80/0x81/0xA4。
只允许 #4；每次动作后先回 0x81；任何异常立即物理急停/断电，不要靠软件。
EOF
    if (( ! ACCEPT_WRITE )); then
      read -r -p "确认后输入 WRITE-BENCH-4 继续：" ans || exit 2
      if [ "$ans" != "WRITE-BENCH-4" ]; then
        echo "口令不匹配，拒绝启动" >&2
        exit 2
      fi
    fi
  else
    if (( ! ASSUME_YES )); then
      read -r -p "确认后输入 yes 继续：" ans || exit 2
      if [ "$ans" != "yes" ]; then
        echo "未确认，拒绝启动" >&2
        exit 2
      fi
    fi
  fi
}

# ---------------------------------------------------------------------------
# 服务与预检
# ---------------------------------------------------------------------------
svc_active() { systemctl is-active "$1" 2>/dev/null || true; }

stop_services() {
  section "停旧栈/新栈（不 disable）"
  sudo systemctl stop arm-gateway arm-communication 2>/dev/null || true
  sudo systemctl stop arm-motion 2>/dev/null || true
  local i u s all
  for i in $(seq 1 30); do
    all=1
    for u in arm-motion arm-communication arm-gateway; do
      s=$(svc_active "$u")
      if [ "$s" != "inactive" ]; then
        all=0
      fi
    done
    if ((all)); then
      ok "arm-motion / arm-communication / arm-gateway 都已 inactive"
      return 0
    fi
    sleep 0.5
  done
  for u in arm-motion arm-communication arm-gateway; do
    printf '  %s=%s\n' "$u" "$(svc_active "$u")"
  done
  return 1
}

run_preflight() {
  local phase="$1"
  if ((WRITE)); then
    bash "$SCRIPT_DIR/stack_preflight.sh" --phase "$phase" --baseline "$BASELINE" --ws "$WS" --write
  else
    bash "$SCRIPT_DIR/stack_preflight.sh" --phase "$phase" --baseline "$BASELINE" --ws "$WS"
  fi
}

source_ros() {
  # shellcheck disable=SC1091
  if ! source /opt/ros/humble/setup.bash; then
    return 1
  fi
  # shellcheck disable=SC1091
  if ! source "$WS/install/setup.bash"; then
    return 1
  fi
  if [ -n "$PYTHONPATH" ]; then
    export PYTHONPATH="$WS/src/arm_communication:$WS/src/arm_controller:$WS/src/arm_protocol:$WS/src/can_bridge:$PYTHONPATH"
  else
    export PYTHONPATH="$WS/src/arm_communication:$WS/src/arm_controller:$WS/src/arm_protocol:$WS/src/can_bridge"
  fi
  return 0
}

# ---------------------------------------------------------------------------
# 写帧：只用于停止序列，绝不用于运动
# ---------------------------------------------------------------------------
publish_joint() {
  local kind="$1" id="$2" seq="$3"
  timeout 6 ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
    "{seq: $seq, motor_id: $id, kind: $kind, deg: 0.0, spd_dps: 0.0}" \
    >/dev/null 2>&1
}

safe_stop_frames() {
  if (( ! WRITE )); then
    info "只读模式：不发任何写帧"
    return 0
  fi
  if [ -z "$NODE_PID" ] || ! kill -0 "$NODE_PID" 2>/dev/null; then
    warn "node 已不在，无法发 0x81/0x80"
    return 1
  fi
  section "安全停止序列（只对 #4：先 0x81 停止保持，再可选 0x80 失能）"
  local seq=900 id rc=0
  # 本台架只允许 #4；#1/#2/#3 的异常一律物理急停，不靠软件写帧。
  for id in 4; do
    if publish_joint 3 "$id" "$seq"; then
      ok "已发布 kind=3（0x81） #$id seq=$seq"
    else
      warn "发布 kind=3 #$id 失败/超时"
      rc=1
    fi
    seq=$((seq + 1))
    sleep 0.2
  done
  if [ "$DISABLE_ID" != "none" ]; then
    if publish_joint 4 "$DISABLE_ID" "$seq"; then
      ok "已发布 kind=4（0x80） #$DISABLE_ID seq=$seq（手腕势能最低）"
    else
      warn "发布 kind=4 #$DISABLE_ID 失败/超时"
      rc=1
    fi
  fi
  sleep 0.6
  if [ -n "$LOG" ] && [ -r "$LOG" ]; then
    local n3 n4
    n3=$(grep -c 'kind=3' "$LOG" 2>/dev/null || true)
    n4=$(grep -c 'kind=4' "$LOG" 2>/dev/null || true)
    info "node 日志：kind=3 记录 $n3 条，kind=4 记录 $n4 条"
  fi
  return "$rc"
}

# ---------------------------------------------------------------------------
# 启动、就绪、10 s 采集
# ---------------------------------------------------------------------------
launch_node() {
  section "起新栈（手动 node，blackbox:=true，allow_write=$ALLOW）"
  mkdir -p "$LOG_DIR" || die "无法创建日志目录 $LOG_DIR"
  : > "$LOG" || die "无法写日志 $LOG"
  ln -sfn "$LOG" "$LOG_DIR/latest.log" 2>/dev/null || true
  info "日志：$LOG"
  (
    if ! source_ros; then
      echo "[FAIL] source ROS 失败"
      exit 1
    fi
    export PYTHONUNBUFFERED=1
    exec python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' \
      python3 -m arm_communication.node --ros-args \
      -p device:=auto \
      -p blackbox:=true \
      -p record:="$RECORD" \
      -p imu:="$IMU" \
      -p allow_write:="$ALLOW" \
      -p remote_motion_enabled:="$REMOTE_MOTION" \
      -p tag:="$TAG"
  ) >"$LOG" 2>&1 &
  NODE_PID=$!
  info "node pid=$NODE_PID（独立会话，Ctrl-C 只会打到本脚本，先发停止帧再停 node）"
}

wait_startup() {
  local i
  for i in $(seq 1 40); do
    if ! kill -0 "$NODE_PID" 2>/dev/null; then
      echo "[FAIL] node 启动即退出" >&2
      tail -n 40 "$LOG" 2>/dev/null || true
      return 1
    fi
    if grep -q '通信节点启动' "$LOG" 2>/dev/null; then
      ok "node 已打印启动行"
      return 0
    fi
    sleep 0.5
  done
  echo "[FAIL] 20 s 内没看到“通信节点启动”" >&2
  tail -n 40 "$LOG" 2>/dev/null || true
  return 1
}

status_read() {
  local yaml tmp parsed rc
  yaml=$(timeout 8 ros2 topic echo /arm/status --once --qos-reliability reliable 2>/dev/null) || return 1
  [ -n "$yaml" ] || return 1
  tmp=$(mktemp) || return 1
  printf '%s\n' "$yaml" > "$tmp"
  parsed=$(python3 - "$tmp" <<'PY'
import re
import sys

text = open(sys.argv[1], encoding="utf-8", errors="replace").read()
m = re.search(r"^mode:\s*(\d+)\s*$", text, re.M)
if not m:
    raise SystemExit(2)
mode = int(m.group(1))
ids = []
mm = re.search(r"^online_ids:\s*\[([^\]]*)\]", text, re.M)
if mm:
    ids = [int(x) for x in re.findall(r"\d+", mm.group(1))]
else:
    mm = re.search(r"^online_ids:\s*\n((?:[ \t]*-[ \t]*\d+[ \t]*\n)+)", text, re.M)
    if mm:
        ids = [int(x) for x in re.findall(r"-\s*(\d+)", mm.group(1))]

def field(name, default=""):
    fm = re.search(r"^" + re.escape(name) + r":\s*(.*)$", text, re.M)
    return fm.group(1).strip() if fm else default

alarm = field("last_alarm", "")
if len(alarm) >= 2 and alarm[0] == alarm[-1] and alarm[0] in ("'", '"'):
    alarm = alarm[1:-1]
print(mode)
print(",".join(str(x) for x in sorted(set(ids))))
print(field("tx_frames", "?"))
print(field("rx_frames", "?"))
print(alarm)
PY
)
  rc=$?
  rm -f "$tmp"
  ((rc == 0)) || return 1
  ST_MODE=$(sed -n '1p' <<< "$parsed")
  ST_IDS=$(sed -n '2p' <<< "$parsed")
  ST_TX=$(sed -n '3p' <<< "$parsed")
  ST_RX=$(sed -n '4p' <<< "$parsed")
  ST_ALARM=$(sed -n '5,$p' <<< "$parsed")
  return 0
}

wait_ready() {
  section "等 /arm/status 就绪（4/4）"
  local i
  for i in $(seq 1 10); do
    if status_read; then
      info "mode=$ST_MODE online_ids=[$ST_IDS] tx=$ST_TX rx=$ST_RX"
      if ((WRITE)); then
        if [ "$ST_MODE" = "6" ]; then
          warn "写模式却 mode=6（LOCKED）；继续等"
        elif [ "$ST_IDS" = "1,2,3,4" ]; then
          ok "写模式就绪：mode=$ST_MODE，4/4 在线"
          [ -z "$ST_ALARM" ] || warn "last_alarm=$ST_ALARM（写台架前先查清）"
          return 0
        fi
      else
        if [ "$ST_MODE" != "6" ]; then
          warn "只读模式期望 mode=6（只读锁），实际 $ST_MODE；继续等"
        elif [ "$ST_IDS" = "1,2,3,4" ]; then
          ok "只读就绪：mode=6，4/4 在线"
          [ -z "$ST_ALARM" ] || warn "last_alarm=$ST_ALARM"
          return 0
        fi
      fi
      warn "在线不齐或档位不对：mode=$ST_MODE ids=[$ST_IDS]"
    else
      warn "读不到 /arm/status（第 $i 次）"
    fi
    sleep 1
  done
  return 1
}

collect_and_check() {
  section "采 10 s 日志并复核"
  local i
  for i in $(seq 10 -1 1); do
    printf '\r  采集 %2d s...' "$i"
    sleep 1
  done
  printf '\r  采集完成      \n'

  if ! kill -0 "$NODE_PID" 2>/dev/null; then
    echo "[FAIL] 采集期间 node 退出" >&2
    tail -n 40 "$LOG" 2>/dev/null || true
    return 1
  fi

  if ! run_preflight poststart; then
    echo "[FAIL] poststart 预检未通过" >&2
    return 1
  fi

  local expect_log="False"
  ((WRITE)) && expect_log="True"
  if grep -q "allow_write=$expect_log" "$LOG" 2>/dev/null; then
    ok "node 自报 allow_write=$expect_log"
  else
    echo "[FAIL] node 日志里没有 allow_write=$expect_log" >&2
    return 1
  fi

  if grep -nE '\[ERROR\]|通信内核退出|Traceback|PermissionError|FileNotFoundError|OSError' "$LOG" >/dev/null 2>&1; then
    echo "[FAIL] 启动日志里出现错误：" >&2
    grep -nE '\[ERROR\]|通信内核退出|Traceback|PermissionError|FileNotFoundError|OSError' "$LOG" | tail -n 10 >&2
    return 1
  fi

  local bb
  bb=$(find "$HOME/arm_sessions/_blackbox" -mindepth 1 -maxdepth 1 -type d -mmin -2 2>/dev/null | sort | tail -1)
  if [ -n "$bb" ] && [ -f "$bb/session.json" ]; then
    ok "blackbox 段落已落盘：$bb"
  else
    echo "[FAIL] 最近 2 分钟没有 blackbox 段落落盘：事故时又没有原始帧" >&2
    return 1
  fi

  if status_read; then
    info "10 s 后：mode=$ST_MODE ids=[$ST_IDS] tx=$ST_TX rx=$ST_RX"
    if [ "$ST_IDS" != "1,2,3,4" ]; then
      echo "[FAIL] 10 s 后在线不齐：[$ST_IDS]" >&2
      return 1
    fi
  else
    echo "[FAIL] 10 s 后读不到 /arm/status" >&2
    return 1
  fi

  BB_DIR="$bb"
  return 0
}

print_ready() {
  section "就绪"
  if ((WRITE)); then
    cat <<EOF
写台架进程已在跑：allow_write=true，blackbox=true，remote_motion_enabled=$REMOTE_MOTION。
  - 只允许 #4；每步先回 0x81（kind=3）到 #4，再发 0.5° 的 kind=1。
  - 界面/网关默认不连；仅联调时用 REMOTE_MOTION=true 起栈并接网关。gamepad/input-map-sync 保持停。
  - 停止：本脚本 Ctrl-C（先 0x81，再可选 0x80 #4，最后停 node）。
  - 日志：$LOG
  - 黑匣子：$BB_DIR
EOF
  else
    cat <<EOF
只读台架进程已在跑：allow_write=false，blackbox=true。
  - 4/4 在线，mode=6；不要连界面/网关；不要发任何运动命令。
  - 停止：Ctrl-C（只停 node，不发写帧）。
  - 日志：$LOG
  - 黑匣子：$BB_DIR
EOF
  fi
  cat <<EOF

停止后不会自动起回旧栈。恢复生产：
  sudo systemctl start arm-motion
EOF
}

# ---------------------------------------------------------------------------
# 收尾
# ---------------------------------------------------------------------------
stop_node() {
  if [ -z "$NODE_PID" ]; then
    return 0
  fi
  if kill -0 "$NODE_PID" 2>/dev/null; then
    info "给 node 发 SIGINT（让它收尾 blackbox/report）"
    kill -INT "$NODE_PID" 2>/dev/null || true
    local i
    for i in $(seq 1 20); do
      kill -0 "$NODE_PID" 2>/dev/null || break
      sleep 0.5
    done
    if kill -0 "$NODE_PID" 2>/dev/null; then
      warn "10 s 内没退出，发 SIGTERM"
      kill -TERM "$NODE_PID" 2>/dev/null || true
      sleep 2
    fi
    if kill -0 "$NODE_PID" 2>/dev/null; then
      warn "SIGTERM 后仍活着，发 SIGKILL（原始帧可能来不及收尾）"
      kill -KILL "$NODE_PID" 2>/dev/null || true
    fi
  fi
  wait "$NODE_PID" 2>/dev/null || true
  NODE_PID=""
}

on_signal() {
  trap - INT TERM HUP
  printf '\n[stop] 收到停止信号\n'
  if [ -z "$NODE_PID" ]; then
    info "node 还没启动；直接退出"
    exit 130
  fi
  if ! kill -0 "$NODE_PID" 2>/dev/null; then
    info "node 已经不在；直接收尾"
    NODE_PID=""
    run_preflight poststop || true
    exit 130
  fi
  if ! safe_stop_frames; then
    LEAVE_NODE=1
    printf '[FAIL] 停止帧未能确认，不自动杀 node（防最后一条运动指令失控）。\n' >&2
    printf '       立即物理急停/断电，然后另开 pane 跑：bash %s/stack_stop.sh --now\n' "$SCRIPT_DIR" >&2
    exit 3
  fi
  stop_node
  run_preflight poststop || true
  exit 130
}

on_exit() {
  local rc=$?
  trap - EXIT
  if ((LEAVE_NODE == 0)) && [ -n "$NODE_PID" ] && kill -0 "$NODE_PID" 2>/dev/null; then
    kill -INT "$NODE_PID" 2>/dev/null || true
    sleep 2
    kill -TERM "$NODE_PID" 2>/dev/null || true
  fi
  exit "$rc"
}

fail_startup() {
  printf '\n[FAIL] 启动/就绪检查未通过，开始收尾\n' >&2
  tail -n 40 "$LOG" 2>/dev/null || true
  if ((WRITE)); then
    if ! safe_stop_frames; then
      LEAVE_NODE=1
      printf '[FAIL] 停止帧失败，保留 node；先物理急停，再跑 stack_stop.sh --now\n' >&2
      exit 3
    fi
  fi
  stop_node
  run_preflight poststop || true
  exit 1
}

main() {
  section "0. 交互确认"
  require_tmux_ops
  confirm_or_exit

  section "1. sudo 认证"
  sudo -v || die "sudo 认证失败"

  section "2. 停栈"
  stop_services || die "服务没能在 15 s 内全部 inactive；先查 systemctl status"

  section "3. prestart 预检（只读）"
  if ! run_preflight prestart; then
    printf '\n[FAIL] prestart 预检未通过：旧栈已停，本脚本不会自动拉起。\n' >&2
    printf '       修好后重跑；若要恢复生产：sudo systemctl start arm-motion\n' >&2
    exit 1
  fi

  if ! source_ros; then
    printf '\n[FAIL] source ROS 失败（/opt/ros/humble 或 $WS/install）；旧栈已停，本脚本不会自动拉起。\n' >&2
    printf '       修好后重跑；若要恢复生产：sudo systemctl start arm-motion\n' >&2
    exit 1
  fi
  launch_node
  wait_startup || fail_startup
  wait_ready || fail_startup
  collect_and_check || fail_startup
  print_ready

  section "运行中"
  info "Ctrl-C = 安全停止；不要直接 kill -9 node（会跳过 0x81 且黑匣子来不及收尾）"
  local rc
  set +e
  wait "$NODE_PID"
  rc=$?
  NODE_PID=""
  printf '\n[exit] node 自行退出 rc=%s\n' "$rc"
  if ((WRITE)); then
    printf '[warn] 写台架：确认臂已静止/已失能；若刚才在运动，立即物理急停。\n'
  fi
  if ((rc != 0)); then
    tail -n 40 "$LOG" 2>/dev/null || true
  fi
  run_preflight poststop || true
  exit "$rc"
}

trap on_signal INT TERM HUP
trap on_exit EXIT
main "$@"
