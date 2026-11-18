#!/bin/bash
# -*- coding: utf-8 -*-
# stack_stop.sh — 新栈台架安全停止（先 0x81/失能，再停 node）
#
# 默认顺序（写模式）：
#   1) kind=3 停止保持（0x81）只对 #4（--all-axes 才 1..4），等 node 回日志；
#   2) 可选 kind=4 失能（0x80）只对 #4（默认；--disable-id none 可关）；
#   3) SIGINT node，等 10 s 收尾；不退再 TERM/KILL；
#   4) poststop 预检（服务/残留/fuser/8888/pcan 无新增）；
#   5) 不自动起回 arm-motion（--restore-motion 显式要求才起）。
#
# 只读模式：不发任何写帧，直接停 node。
#
# 用法：
#   bash stack_stop.sh                  # 正常停（会问一次 STOP）
#   bash stack_stop.sh --now            # 急停：不问，尽力发 0x81/0x80 后强停
#   bash stack_stop.sh --force-kill     # 已物理断电/确认无运动：不发帧直接杀
#   bash stack_stop.sh --restore-motion # 收尾通过后起回旧栈
#
# fail-closed：写模式下如果停止帧发不出去，默认不杀 node（防最后一条运动指令失控），
# 只提示“物理急停/断电”。--now 是唯一例外，执行者需自己确认已急停。
set -o pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$0")" && pwd)
WS="/home/nvidia/ROS2/arm_ws"
BASELINE="/tmp/claude/armgo2/preflight-baseline.txt"
LOG_DIR="/tmp/claude/armgo2"
LOG=""
NOW=0
FORCE=0
FORCE_KILL=0
RESTORE=0
ALL_AXES=0
DISABLE_ID="4"
NODE_PID=""
WRITE=0
FRAMES_OK=0
RESULT=0

usage() {
  cat <<'EOF'
用法：bash stack_stop.sh [选项]

  --now                 急停：跳过交互确认；停止帧尽力发，失败也强停
  --force-kill          已物理断电/确认臂无运动：不发停止帧，直接杀 node
  --all-axes            急停时向 1..4 都发 0x81（默认只 #4；会碰 #2/#3，慎用）
  --restore-motion      收尾通过后 systemctl start arm-motion（不 enable）
  --disable-id 4|none   写模式是否对 #4 发 0x80（默认 4；只允许 4/none）
  --baseline FILE|none  pcan 基线（默认 /tmp/claude/armgo2/preflight-baseline.txt）
  --ws PATH             ROS 工作区（默认 /home/nvidia/ROS2/arm_ws）
  -h, --help            显示本帮助

不碰正在运行的旧栈 arm-motion；如果发现旧栈在跑且没有新栈 node，只报告并退出。
EOF
}

die() { printf '[FAIL] %s\n' "$*" >&2; exit 1; }
info() { printf '[info] %s\n' "$*"; }
ok() { printf '[ OK ] %s\n' "$*"; }
warn() { printf '[WARN] %s\n' "$*"; }
section() { printf '\n== %s ==\n' "$*"; }

while (($#)); do
  case "$1" in
    --now)
      NOW=1
      shift
      ;;
    --force-kill)
      FORCE_KILL=1
      shift
      ;;
    --all-axes)
      ALL_AXES=1
      shift
      ;;
    --force)
      FORCE=1
      shift
      ;;
    --restore-motion)
      RESTORE=1
      shift
      ;;
    --disable-id)
      DISABLE_ID="$2"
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

case "$DISABLE_ID" in
  4|none) ;;
  *)
    echo "错误：--disable-id 只允许 4 或 none；禁止对其他轴失能" >&2
    exit 2
    ;;
esac

svc_active() { systemctl is-active "$1" 2>/dev/null || true; }

find_node_pids() {
  pgrep -f 'arm_communication\.(node|multi)' 2>/dev/null | sort -un | paste -sd' ' - || true
}

find_log() {
  if [ -f "$LOG_DIR/latest.log" ]; then
    LOG="$LOG_DIR/latest.log"
    return 0
  fi
  local f
  f=$(ls -t "$LOG_DIR"/bench_*.log 2>/dev/null | head -1 || true)
  if [ -n "$f" ]; then
    LOG="$f"
  fi
}

run_preflight() {
  local phase="$1" baseline="$2"
  if ((WRITE)); then
    bash "$SCRIPT_DIR/stack_preflight.sh" --phase "$phase" --baseline "$baseline" --ws "$WS" --write
  else
    bash "$SCRIPT_DIR/stack_preflight.sh" --phase "$phase" --baseline "$baseline" --ws "$WS"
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

publish_joint() {
  local kind="$1" id="$2" seq="$3" tmo="$4"
  timeout "$tmo" ros2 topic pub --once -w 1 /arm/joint_cmd arm_interfaces/msg/JointCmd \
    "{seq: $seq, motor_id: $id, kind: $kind, deg: 0.0, spd_dps: 0.0}" \
    >/dev/null 2>&1
}

send_stop_sequence() {
  section "停止帧：kind=3（0x81）只对 #4（--all-axes 才 1..4），再可选 kind=4（0x80） #$DISABLE_ID"
  if ! source_ros; then
    warn "source ROS 失败，无法发停止帧"
    return 1
  fi
  if ! command -v ros2 >/dev/null 2>&1; then
    warn "source 后仍没有 ros2 命令，无法发停止帧"
    return 1
  fi
  local tmo=6
  ((NOW)) && tmo=2
  local ids="4" seq=900 id rc=0
  if ((ALL_AXES)); then
    ids="1 2 3 4"
    warn "--all-axes：会向 #2/#3 发 0x81；仅急停且已接受风险时使用"
  fi
  for id in $ids; do
    if publish_joint 3 "$id" "$seq" "$tmo"; then
      ok "kind=3 #$id seq=$seq 已发布"
    else
      warn "kind=3 #$id 发布失败/超时"
      rc=1
    fi
    seq=$((seq + 1))
    sleep 0.15
  done
  if [ "$DISABLE_ID" != "none" ]; then
    if publish_joint 4 "$DISABLE_ID" "$seq" "$tmo"; then
      ok "kind=4 #$DISABLE_ID seq=$seq 已发布"
    else
      warn "kind=4 #$DISABLE_ID 发布失败/超时"
      rc=1
    fi
  fi
  sleep 0.5
  find_log
  if [ -n "$LOG" ] && [ -r "$LOG" ]; then
    local n3 n4
    n3=$(grep -c 'kind=3' "$LOG" 2>/dev/null || true)
    n4=$(grep -c 'kind=4' "$LOG" 2>/dev/null || true)
    info "node 日志：kind=3 记录 $n3 条，kind=4 记录 $n4 条（日志：$LOG）"
  else
    warn "找不到本次 bench 日志，无法交叉核对停止帧"
  fi
  return "$rc"
}

stop_node_pid() {
  local pid="$1" mainpid i
  mainpid=$(systemctl show -p MainPID --value arm-communication 2>/dev/null || true)
  if [ "$mainpid" = "$pid" ]; then
    info "node 是 arm-communication.service 的 MainPID；用 systemctl stop（不 disable）"
    sudo systemctl stop arm-communication 2>/dev/null || true
  else
    info "给 node($pid) 发 SIGINT"
    kill -INT "$pid" 2>/dev/null || true
  fi
  for i in $(seq 1 20); do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.5
  done
  warn "10 s 内没退出，发 SIGTERM"
  kill -TERM "$pid" 2>/dev/null || true
  sleep 2
  if kill -0 "$pid" 2>/dev/null; then
    warn "SIGTERM 后仍活着，发 SIGKILL（原始帧可能来不及收尾）"
    kill -KILL "$pid" 2>/dev/null || true
  fi
  for i in $(seq 1 10); do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.2
  done
  return 1
}

main() {
  section "0. 定位新栈 node"
  local pids count
  pids=$(find_node_pids)
  count=$(wc -w <<< "$pids")
  if [ -z "$pids" ]; then
    info "没有手动 arm_communication node/multi 进程"
    if [ "$(svc_active arm-motion)" = "active" ]; then
      ok "生产旧栈 arm-motion 在跑；本脚本不碰它"
      exit 0
    fi
    section "poststop 预检（无 node，只做环境复核）"
    if [ ! -r "$BASELINE" ]; then
      warn "没有基线文件 $BASELINE；无法证明 pcan 无新增错误"
      BASELINE="none"
      RESULT=1
    fi
    run_preflight poststop "$BASELINE" || RESULT=1
    exit "$RESULT"
  fi
  if ((count != 1)); then
    echo "发现多个 node 进程：$pids" >&2
    echo "拒绝自动选择；先人工确认单主（ps -o pid,args -p $pids）" >&2
    exit 2
  fi
  NODE_PID="$pids"
  ok "node pid=$NODE_PID"

  local cmd
  cmd=$(tr '\0' ' ' < "/proc/$NODE_PID/cmdline" 2>/dev/null || true)
  if [[ "$cmd" == *"allow_write:=true"* ]]; then
    WRITE=1
    ok "检测到写模式（allow_write:=true）"
  else
    WRITE=0
    info "只读模式（allow_write=false/缺省），不发写帧"
  fi
  if [ "$(svc_active arm-motion)" = "active" ]; then
    warn "arm-motion 也在 active：疑似双主；先按停止顺序处理新栈，再查旧栈"
  fi

  if ((WRITE)) && (( ! FORCE_KILL )); then
    if (( ! NOW && ! FORCE )); then
      local ans
      read -r -p "确认臂已支撑/手在急停，输入 STOP 继续：" ans || exit 2
      if [ "$ans" != "STOP" ]; then
        echo "未确认，拒绝继续" >&2
        exit 2
      fi
    fi
    if send_stop_sequence; then
      FRAMES_OK=1
      ok "停止帧已发布"
    else
      FRAMES_OK=0
      warn "停止帧未能全部确认"
      if (( ! NOW )); then
        printf '[FAIL] 写模式下停止帧失败：默认不杀 node（防最后一条运动指令失控）。\n' >&2
        printf '       立即物理急停/断电；确认无运动后重跑：bash %s/stack_stop.sh --force-kill\n' "$SCRIPT_DIR" >&2
        exit 4
      fi
      warn "--now：仍继续强停；请确认已物理急停"
    fi
  elif ((FORCE_KILL)); then
    warn "--force-kill：跳过 0x81/0x80，直接停 node（仅限已物理断电/确认无运动）"
  fi

  section "1. 停 node"
  if ! stop_node_pid "$NODE_PID"; then
    RESULT=1
    warn "node 进程可能仍在：$NODE_PID"
  else
    ok "node 已退出"
  fi

  section "2. 确认新栈 unit 也不在跑"
  sudo systemctl stop arm-gateway arm-communication 2>/dev/null || true
  if [ "$(svc_active arm-communication)" = "inactive" ] && [ "$(svc_active arm-gateway)" = "inactive" ]; then
    ok "arm-communication/arm-gateway inactive"
  else
    warn "新栈 unit 未完全 inactive；检查 systemctl status"
    RESULT=1
  fi

  section "3. poststop 预检"
  if [ ! -r "$BASELINE" ]; then
    warn "没有基线文件 $BASELINE；poststop 无法证明 pcan 无新增错误"
    BASELINE="none"
    RESULT=1
  fi
  if ! run_preflight poststop "$BASELINE"; then
    RESULT=1
  fi

  if ((RESTORE)); then
    section "4. 起回生产旧栈"
    if ((RESULT != 0)); then
      warn "收尾预检未通过，拒绝自动起回旧栈；修好后再手动：sudo systemctl start arm-motion"
    else
      sudo systemctl start arm-motion 2>/dev/null || true
      if [ "$(svc_active arm-motion)" = "active" ]; then
        ok "arm-motion active（未 enable，开机行为不变）"
        warn "旧栈只开 32 总线，#3 在 33 上仍离线，属已知回滚路径不完整"
      else
        warn "arm-motion 没起来；查 journalctl -u arm-motion -n 50"
        RESULT=1
      fi
    fi
  else
    printf '\n停止完成；旧栈未自动启动。恢复生产：sudo systemctl start arm-motion\n'
  fi

  exit "$RESULT"
}

main "$@"
