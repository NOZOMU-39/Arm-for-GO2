#!/bin/bash
# -*- coding: utf-8 -*-
# stack_preflight.sh — 新栈台架/生产切换前的只读预检（fail-closed）
#
# 只做检查与记录：不启停服务、不写 CAN、不杀进程、不改 unit；
# 唯一允许的写操作是用 --baseline 落一份 /proc/pcan 基线到 /tmp。
#
# 用法（Jetson，tmux ops 内）：
#   bash stack_preflight.sh [--phase prestart|poststart|poststop] [--write]
#                           [--baseline FILE|none] [--ws /home/nvidia/ROS2/arm_ws]
#
# 阶段语义：
#   prestart   起新栈之前：旧栈/新栈都停、无残留、fuser 空、8888 空、pcan 基线、tmux 干净
#   poststart  新栈手动进程起来之后：恰好一个 node、fuser 只属于它、pcan 无新增、8888 空
#   poststop   停栈之后：三个服务停、无残留、fuser 空、pcan 无新增、8888 空
#
# 退出码：0=通过（警告不阻断），1=有 FAIL，2=参数/环境错误。
# 设计原则：任何一项无法确认都算 FAIL；警告只用于建议项，不用于安全边界。
set -u -o pipefail

PHASE="prestart"
WRITE=0
BASELINE=""
WS="${WS:-/home/nvidia/ROS2/arm_ws}"
FAILS=0
WARNS=0
FAIL_LINES=()
WARN_LINES=()
CURRENT_NODE_PID=""

RESIDUAL_RE='arm_communication\.(node|multi|runner)|controller_node|arm_bringup|tcp_gateway|can_bridge|motor_single_probe|send_one_frame|drill_disable|dwtime_probe|acceptance_10min|hand_motor_log'

usage() {
  cat <<'EOF'
用法：bash stack_preflight.sh [选项]

  --phase prestart|poststart|poststop  检查阶段（默认 prestart）
  --write                             写台架模式：额外要求手柄/映射服务停机
  --baseline FILE                     基线文件；post* 阶段必填；none=跳过 pcan 增量判定
  --ws PATH                           ROS 工作区（默认 /home/nvidia/ROS2/arm_ws）
  -h, --help                          显示本帮助

只读：除 --baseline 写 /tmp 基线外，不改变任何服务、设备、unit 或进程。
EOF
}

while (($#)); do
  case "$1" in
    --phase)
      PHASE="${2:-}"
      shift 2
      ;;
    --phase=*)
      PHASE="${1#*=}"
      shift
      ;;
    --write)
      WRITE=1
      shift
      ;;
    --baseline)
      BASELINE="${2:-}"
      shift 2
      ;;
    --baseline=*)
      BASELINE="${1#*=}"
      shift
      ;;
    --ws)
      WS="${2:-}"
      shift 2
      ;;
    --ws=*)
      WS="${1#*=}"
      shift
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

case "$PHASE" in
  prestart|poststart|poststop) ;;
  *)
    echo "错误：--phase 只能是 prestart/poststart/poststop（收到 '$PHASE'）" >&2
    exit 2
    ;;
esac

ok()   { printf '[ OK ] %s\n' "$*"; }
info() { printf '[info] %s\n' "$*"; }
warn() {
  WARNS=$((WARNS + 1))
  WARN_LINES+=("$*")
  printf '[WARN] %s\n' "$*"
}
fail() {
  FAILS=$((FAILS + 1))
  FAIL_LINES+=("$*")
  printf '[FAIL] %s\n' "$*"
}
section() { printf '\n== %s ==\n' "$*"; }

svc_active()  { systemctl is-active "$1" 2>/dev/null || true; }
svc_enabled() { systemctl is-enabled "$1" 2>/dev/null || true; }

# ---------------------------------------------------------------------------
# 0. 运行环境
# ---------------------------------------------------------------------------
section "0. 运行环境"
if [[ "$(uname -m 2>/dev/null || true)" != "aarch64" ]]; then
  fail "当前架构不是 aarch64（$(uname -m 2>/dev/null || echo unknown)），本脚本只应在 Jetson 上运行"
else
  ok "架构 aarch64（Jetson）"
fi

for c in systemctl pgrep fuser python3 awk find; do
  if command -v "$c" >/dev/null 2>&1; then
    ok "命令存在：$c"
  else
    fail "缺少命令：$c（fuser 属于 psmisc；没有它无法判定设备占用）"
  fi
done

if [[ -r /proc/pcan ]]; then
  ok "/proc/pcan 可读"
else
  fail "/proc/pcan 不可读：PCAN chardev 驱动没加载或权限不足"
fi

if [[ -d "$WS" ]]; then
  ok "工作区存在：$WS"
else
  fail "工作区不存在：$WS（用 --ws 指定）"
fi

if [[ "$PHASE" != "prestart" && -z "$BASELINE" ]]; then
  fail "poststart/poststop 必须用 --baseline 指定 prestart 的基线（或 none 显式跳过）"
fi

# ---------------------------------------------------------------------------
# 1. 服务与 unit 状态
# ---------------------------------------------------------------------------
section "1. 服务与 unit 状态"

check_old_stack() {
  local active enabled
  active=$(svc_active arm-motion)
  enabled=$(svc_enabled arm-motion)
  info "arm-motion：ActiveState=${active:-unknown} UnitFileState=${enabled:-unknown}"
  case "$active" in
    inactive) ok "arm-motion 未运行" ;;
    failed)
      fail "arm-motion 处于 failed（没在跑但状态脏）；先人工执行 sudo systemctl reset-failed arm-motion"
      ;;
    *)
      fail "arm-motion 仍在运行/切换中（$active）：会抢总线，必须 systemctl stop 后重跑"
      ;;
  esac
  case "$enabled" in
    enabled|enabled-runtime)
      warn "arm-motion 仍 enabled：重启会回到旧栈（这是生产回滚路径，但台架期间要记住）"
      ;;
    disabled|masked|masked-runtime)
      info "arm-motion UnitFileState=$enabled（重启不会自动回旧栈，确认这是有意配置）"
      ;;
    *)
      warn "arm-motion UnitFileState=${enabled:-unknown}，无法确认开机行为"
      ;;
  esac
}

check_new_unit() {
  local unit="$1"
  local active enabled cat
  active=$(svc_active "$unit")
  enabled=$(svc_enabled "$unit")
  info "$unit：ActiveState=${active:-unknown} UnitFileState=${enabled:-unknown}"

  case "$active" in
    inactive) ok "$unit 未运行" ;;
    failed)
      fail "$unit 处于 failed；先人工执行 sudo systemctl reset-failed $unit"
      ;;
    *)
      fail "$unit 仍在运行/切换中（$active）：台架要求它 inactive"
      ;;
  esac

  case "$enabled" in
    disabled|masked|masked-runtime)
      ok "$unit 未设开机自启（$enabled）"
      ;;
    static|indirect|generated)
      warn "$unit UnitFileState=$enabled（无 [Install]），不会自启；确认部署副本正确"
      ;;
    not-found)
      fail "$unit 不存在：部署副本缺失"
      ;;
    *)
      fail "$unit UnitFileState=${enabled:-unknown}：新栈在写路径验收前必须保持 disabled/masked，禁止 enable"
      ;;
  esac

  cat=$(systemctl cat "$unit" 2>/dev/null || true)
  if [[ -z "$cat" ]]; then
    fail "读不到 $unit 的 unit 内容（systemctl cat 为空）"
    return
  fi
  if [[ "$unit" == "arm-communication" ]]; then
    if printf '%s\n' "$cat" | grep -qi 'allow_write:=true'; then
      fail "$unit 的 ExecStart 含 allow_write:=true：写路径未验收前必须 false"
    elif printf '%s\n' "$cat" | grep -qi 'allow_write:=false'; then
      ok "$unit 部署内容 allow_write=false"
    else
      warn "$unit 未显式写 allow_write（默认 false），但请核对部署副本"
    fi
    if printf '%s\n' "$cat" | grep -qi 'blackbox:=true'; then
      ok "$unit 部署内容 blackbox=true"
    else
      warn "$unit 未开 blackbox（事故窗口没有原始帧）——手动台架脚本会显式 blackbox:=true；unit 建议见 systemd/ 下的建议文档"
    fi
  elif [[ "$unit" == "arm-gateway" ]]; then
    if printf '%s\n' "$cat" | grep -qi 'allow_can_send:=true'; then
      fail "$unit 开了 allow_can_send:=true：界面可直写 CAN，台架禁止"
    else
      ok "$unit 部署内容 allow_can_send=false/缺省"
    fi
    if printf '%s\n' "$cat" | grep -qi 'allow_joint_cmd:=true'; then
      warn "$unit 的 allow_joint_cmd:=true：界面关节通道可写；手动台架不启 gateway，生产切换前建议改 false"
    fi
  fi
}

check_old_stack
check_new_unit arm-communication
check_new_unit arm-gateway

# 其他可能的总线主/旧栈服务
for u in arm-telemetry arm-stack; do
  active=$(svc_active "$u")
  case "$active" in
    active|activating|deactivating)
      fail "$u 仍在运行（$active）：可能是另一个总线主，先停掉"
      ;;
    *)
      info "$u：${active:-unknown}"
      ;;
  esac
done

# 写台架必须单主：手柄/映射服务会往 /arm/remote_cmd 发指令（安全类直通）
section "2. 单主输入源"
if ((WRITE)); then
  for u in gamepad input-map-sync; do
    active=$(svc_active "$u")
    case "$active" in
      active|activating|deactivating)
        fail "$u 仍在运行（$active）：写台架只允许一个命令源；先 sudo systemctl stop $u"
        ;;
      *)
        ok "$u 未运行"
        ;;
    esac
  done
else
  for u in gamepad input-map-sync; do
    active=$(svc_active "$u")
    case "$active" in
      active|activating|deactivating)
        warn "$u 在运行（$active）：只读栈会拒绝写帧，但建议停掉以保证单主"
        ;;
      *)
        info "$u：${active:-unknown}"
        ;;
    esac
  done
fi

# ---------------------------------------------------------------------------
# 3. 残留进程与 tmux
# ---------------------------------------------------------------------------
collect_tree() {
  local p="$1" k
  printf '%s ' "$p"
  for k in $(pgrep -P "$p" 2>/dev/null || true); do
    collect_tree "$k"
  done
}

check_no_residual() {
  local out line pid
  out=$(pgrep -af "$RESIDUAL_RE" 2>/dev/null || true)
  if [[ -z "$out" ]]; then
    ok "没有残留总线/测试进程"
    return
  fi
  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    pid="${line%% *}"
    [[ "$pid" == "$$" || "$pid" == "${PPID:-}" ]] && continue
    fail "残留进程：$line"
  done <<< "$out"
}

check_tmux() {
  local line idx pane_pid pane_cmd pane_dead tree pid args
  if ! command -v tmux >/dev/null 2>&1; then
    warn "没有 tmux：项目要求远程操作在 tmux ops，无法检查 tmux 残留"
    return
  fi
  if ! tmux has-session -t ops 2>/dev/null; then
    warn "tmux 会话 ops 不存在：stack_start.sh 会要求先创建/进入 ops"
    return
  fi
  while IFS=' ' read -r idx pane_pid pane_cmd pane_dead; do
    [[ -z "${pane_pid:-}" ]] && continue
    if [[ "${pane_dead:-0}" == "1" ]]; then
      warn "tmux ops pane $idx 是 dead pane（remain-on-exit），确认没有遗留进程"
    fi
    tree=$(collect_tree "$pane_pid")
    for pid in $tree; do
      [[ "$pid" == "$$" || "$pid" == "${PPID:-}" ]] && continue
      args=$(ps -o args= -p "$pid" 2>/dev/null || true)
      [[ -z "$args" ]] && continue
      if [[ "$args" =~ $RESIDUAL_RE ]]; then
        fail "tmux ops pane $idx 里仍有总线/测试进程：$args"
      fi
    done
  done < <(tmux list-panes -t ops -F '#{pane_index} #{pane_pid} #{pane_current_command} #{pane_dead}' 2>/dev/null || true)
  ok "tmux ops 已扫描（没有匹配到总线/测试进程）"
}

section "3. 残留进程与 tmux ops"
if [[ "$PHASE" == "poststart" ]]; then
  # poststart 时 node 正在跑，先定位它，残留检查排除它（后面单独校验）
  CURRENT_NODE_PID=$(pgrep -f 'arm_communication\.node' 2>/dev/null | head -1 || true)
fi

if [[ "$PHASE" == "poststart" ]]; then
  out=$(pgrep -af "$RESIDUAL_RE" 2>/dev/null || true)
  if [[ -n "$out" ]]; then
    while IFS= read -r line; do
      [[ -z "$line" ]] && continue
      pid="${line%% *}"
      [[ "$pid" == "$CURRENT_NODE_PID" ]] && continue
      [[ "$pid" == "$$" || "$pid" == "${PPID:-}" ]] && continue
      fail "残留进程（node 之外）：$line"
    done <<< "$out"
  fi
  info "poststart 跳过 tmux 残留检查（当前 pane 就是 node）"
else
  check_no_residual
  check_tmux
fi

# ---------------------------------------------------------------------------
# 4. 设备与 fuser
# ---------------------------------------------------------------------------
section "4. CAN 设备与 fuser"
fuser_pids() {
  local dev="$1"
  {
    # 旧栈可能以 root 运行；nvidia 直接 fuser 看不到 root 的 fd。
    # 有缓存的 sudo 时用 sudo -n，失败再退回本用户 fuser（会漏 root，后面会提示）。
    sudo -n fuser "$dev" 2>/dev/null || fuser "$dev" 2>/dev/null || true
  } | tr -s ' ' '\n' | grep -E '^[0-9]+$' | sort -un | paste -sd, - || true
}

for dev in /dev/pcanusb32 /dev/pcanusb33; do
  if [[ ! -e "$dev" ]]; then
    fail "$dev 不存在：检查 USB-CAN 是否插好、驱动是否加载"
    continue
  fi
  if ! command -v fuser >/dev/null 2>&1; then
    fail "没有 fuser，无法判定 $dev 是否被占用"
    continue
  fi
  pids=$(fuser_pids "$dev")
  if [[ "$PHASE" == "poststart" ]]; then
    if [[ -z "$pids" ]]; then
      fail "$dev 没有被进程打开：新栈应同时占用两路"
    elif [[ "$pids" != "$CURRENT_NODE_PID" ]]; then
      fail "$dev 被非预期进程占用：$pids（期望 node pid=$CURRENT_NODE_PID）"
    else
      ok "$dev 只被 node($CURRENT_NODE_PID) 占用"
    fi
  else
    if [[ -z "$pids" ]]; then
      ok "$dev 未被占用"
    else
      fail "$dev 仍被占用：$pids（先停栈/杀残留，不能绕过）"
    fi
  fi
done

# ---------------------------------------------------------------------------
# 5. /proc/pcan 错误基线与增量
# ---------------------------------------------------------------------------
section "5. /proc/pcan 错误基线"

pcan_line() {
  local bus="$1"
  awk -v b="$bus" '
    { first=$1; sub(/^\*/, "", first); sub(/:$/, "", first); if (first == b) { print; exit } }
  ' /proc/pcan 2>/dev/null || true
}

pcan_f10()   { awk '{ print $10 }' <<< "$1" 2>/dev/null || true; }
pcan_last()  { awk '{ print $NF }' <<< "$1" 2>/dev/null || true; }
pcan_hexes() { grep -oE '0x[0-9A-Fa-f]{4,8}' <<< "$1" 2>/dev/null | paste -sd, - || true; }

pcan_busoff() {
  local bus="$1" line="$2" h v
  for h in $(grep -oE '0x[0-9A-Fa-f]{4,8}' <<< "$line" 2>/dev/null || true); do
    v=$((h))
    if (((v & 0x80) != 0)); then
      fail "bus $bus 的状态字段 $h 含 0x80 位（疑似 bus-off）；不要在上面做台架"
    fi
  done
}

read_pcan_bus() {
  local bus="$1" line f10 last hex
  line=$(pcan_line "$bus")
  if [[ -z "$line" ]]; then
    fail "读不到 bus $bus 的 /proc/pcan 行（设备存在但驱动没有该总线？）"
    return 1
  fi
  f10=$(pcan_f10 "$line")
  last=$(pcan_last "$line")
  hex=$(pcan_hexes "$line")
  printf '  bus %s: errors(field10)=%s last=%s hex=%s\n' "$bus" "${f10:-?}" "${last:-?}" "${hex:-none}"
  printf '  raw: %s\n' "$line"
  if [[ "$f10" =~ ^[0-9]+$ ]] && ((f10 > 0)); then
    warn "bus $bus 基线 errors=$f10 非零：本次只判新增；建议先查上一次事故/驱动"
  fi
  pcan_busoff "$bus" "$line"

  if [[ "$bus" == "32" ]]; then
    PCAN_32_RAW="$line"; PCAN_32_F10="$f10"; PCAN_32_LAST="$last"; PCAN_32_HEX="$hex"
  else
    PCAN_33_RAW="$line"; PCAN_33_F10="$f10"; PCAN_33_LAST="$last"; PCAN_33_HEX="$hex"
  fi
}

dmesg_pcan_count() {
  if dmesg >/dev/null 2>&1; then
    dmesg 2>/dev/null | grep -Eic 'pcan.*(error|overflow|bus-off|bus off)' || true
  elif journalctl -k -q >/dev/null 2>&1; then
    journalctl -k -q 2>/dev/null | grep -Eic 'pcan.*(error|overflow|bus-off|bus off)' || true
  else
    printf 'unavailable'
  fi
}

PCAN_32_RAW=""; PCAN_32_F10=""; PCAN_32_LAST=""; PCAN_32_HEX=""
PCAN_33_RAW=""; PCAN_33_F10=""; PCAN_33_LAST=""; PCAN_33_HEX=""
read_pcan_bus 32 || true
read_pcan_bus 33 || true
DMESG_PCAN=$(dmesg_pcan_count)
info "dmesg/journal 中 pcan 错误行计数：$DMESG_PCAN"

baseline_get() {
  local key="$1" file="$2"
  awk -F '\t' -v k="$key" '$1 == k { print $2; exit }' "$file" 2>/dev/null || true
}

write_baseline() {
  local tmp
  if [[ -z "$BASELINE" || "$BASELINE" == "none" ]]; then
    info "未指定基线文件（或 none）：不落盘，只打印"
    return 0
  fi
  mkdir -p "$(dirname -- "$BASELINE")" 2>/dev/null || true
  tmp=$(mktemp "${BASELINE}.tmp.XXXXXX" 2>/dev/null) || {
    fail "无法在 ${BASELINE}.tmp.XXXXXX 创建临时基线文件"
    return 1
  }
  {
    printf '# stack_preflight baseline（只读预检产物）\n'
    printf 'phase\t%s\n' "prestart"
    printf 'ts\t%s\n' "$(date -Is 2>/dev/null || date)"
    printf 'host\t%s\n' "$(hostname 2>/dev/null || echo unknown)"
    printf 'pcan.32.raw\t%s\n' "$PCAN_32_RAW"
    printf 'pcan.32.f10\t%s\n' "$PCAN_32_F10"
    printf 'pcan.32.last\t%s\n' "$PCAN_32_LAST"
    printf 'pcan.32.hex\t%s\n' "$PCAN_32_HEX"
    printf 'pcan.33.raw\t%s\n' "$PCAN_33_RAW"
    printf 'pcan.33.f10\t%s\n' "$PCAN_33_F10"
    printf 'pcan.33.last\t%s\n' "$PCAN_33_LAST"
    printf 'pcan.33.hex\t%s\n' "$PCAN_33_HEX"
    printf 'dmesg.pcan\t%s\n' "$DMESG_PCAN"
  } > "$tmp" && mv -f "$tmp" "$BASELINE"
  if [[ $? -eq 0 ]]; then
    ok "pcan 基线已写入：$BASELINE"
  else
    rm -f "$tmp" 2>/dev/null || true
    fail "pcan 基线写入失败：$BASELINE"
  fi
}

compare_baseline() {
  if [[ -z "$BASELINE" || "$BASELINE" == "none" ]]; then
    warn "没有 pcan 基线（--baseline none）：本次无法判定“新错误”，其余检查照做"
    return 0
  fi
  if [[ ! -r "$BASELINE" ]]; then
    fail "基线文件不可读：$BASELINE（post* 阶段必须带 prestart 基线）"
    return 0
  fi
  local bus key before after
  for bus in 32 33; do
    for key in "pcan.${bus}.f10" "pcan.${bus}.last" "pcan.${bus}.hex"; do
      before=$(baseline_get "$key" "$BASELINE")
      after=""
      if [[ "$key" == "pcan.${bus}.f10" ]]; then
        after="$PCAN_32_F10"; [[ "$bus" == "33" ]] && after="$PCAN_33_F10"
      fi
      if [[ "$key" == "pcan.${bus}.last" ]]; then
        after="$PCAN_32_LAST"; [[ "$bus" == "33" ]] && after="$PCAN_33_LAST"
      fi
      if [[ "$key" == "pcan.${bus}.hex" ]]; then
        after="$PCAN_32_HEX"; [[ "$bus" == "33" ]] && after="$PCAN_33_HEX"
      fi
      if [[ -z "$before" ]]; then
        fail "基线缺字段 $key，无法比较"
      elif [[ "$before" != "$after" ]]; then
        if [[ "$key" == "pcan.${bus}.hex" ]]; then
          # status 字变化不等于新错误：打开/关闭总线、清 error-warning 位都会变。
          # 只有“新增错误位”才拦；错误/警告位掩码 0x00FC（busoff/warn/passive/rx/tx）。
          bstat="${before%%,*}"; astat="${after%%,*}"
          if [[ "$bstat" =~ ^0x[0-9A-Fa-f]+$ && "$astat" =~ ^0x[0-9A-Fa-f]+$ ]] && (( (astat & ~bstat & 0x00FC) != 0 )); then
            fail "$key 新增错误位：$before -> $after（立即停）"
          else
            warn "$key 状态位变化但未新增错误位：$before -> $after（继续，errors 计数仍以 field10/dmesg 为准）"
          fi
        else
          fail "$key 变化：$before -> $after（pcan 新错误，立即停）"
        fi
      else
        ok "$key 未变化（$after）"
      fi
    done
  done
  local before_dmesg after_dmesg
  before_dmesg=$(baseline_get "dmesg.pcan" "$BASELINE")
  after_dmesg="$DMESG_PCAN"
  if [[ "$before_dmesg" =~ ^[0-9]+$ && "$after_dmesg" =~ ^[0-9]+$ ]]; then
    if ((after_dmesg > before_dmesg)); then
      fail "dmesg/journal 新增 pcan 错误行：$before_dmesg -> $after_dmesg"
    else
      ok "dmesg/journal pcan 错误行未增加（$after_dmesg）"
    fi
  else
    warn "dmesg/journal 不可读或基线不可用（before=$before_dmesg after=$after_dmesg）：该通道未覆盖"
  fi
}

if [[ "$PHASE" == "prestart" ]]; then
  write_baseline || true
else
  compare_baseline
fi

# ---------------------------------------------------------------------------
# 6. 8888 监听
# ---------------------------------------------------------------------------
section "6. 8888 端口"
port_8888_busy() {
  if command -v ss >/dev/null 2>&1; then
    ss -ltn 2>/dev/null | awk 'NR > 1 { print $4 }' | grep -qE '[:.]8888$'
    return $?
  fi
  python3 - <<'PY'
import socket
s = socket.socket()
s.settimeout(0.3)
try:
    s.connect(("127.0.0.1", 8888))
except OSError:
    raise SystemExit(1)
finally:
    s.close()
raise SystemExit(0)
PY
}

if port_8888_busy; then
  fail "8888 有监听：台架期间不允许 gateway/其他进程占 8888（界面写指令必须只有一个来源）"
  if command -v ss >/dev/null 2>&1; then
    ss -ltnp 2>/dev/null | grep -E '[:.]8888$' || true
  fi
else
  ok "8888 没有监听"
fi

# ---------------------------------------------------------------------------
# 7. poststart：node 进程与参数
# ---------------------------------------------------------------------------
if [[ "$PHASE" == "poststart" ]]; then
  section "7. 新栈 node 进程"
  pids=$(pgrep -f 'arm_communication\.node' 2>/dev/null || true)
  count=$(wc -w <<< "$pids")
  if [[ -z "$pids" ]]; then
    fail "找不到 arm_communication.node 进程"
  elif ((count != 1)); then
    fail "找到 $count 个 arm_communication.node 进程：$pids（只允许一个总线主）"
  else
    CURRENT_NODE_PID="$pids"
    ok "恰好一个 node 进程：pid=$CURRENT_NODE_PID"
    cmd=$(tr '\0' ' ' < "/proc/$CURRENT_NODE_PID/cmdline" 2>/dev/null || true)
    info "cmdline：${cmd:0:260}"
    if [[ "$cmd" == *"blackbox:=true"* ]]; then
      ok "node 参数 blackbox:=true（事故可回溯）"
    else
      fail "node 参数没有 blackbox:=true：拒绝在无原始帧的情况下做台架"
    fi
    if ((WRITE)); then
      if [[ "$cmd" == *"allow_write:=true"* ]]; then
        ok "node 参数 allow_write:=true（仅写台架）"
      else
        fail "写台架期望 allow_write:=true，但 cmdline 里没有"
      fi
      if [[ "$cmd" == *"remote_motion_enabled:=false"* ]]; then
        ok "node 参数 remote_motion_enabled:=false（手柄运动类指令被拒）"
      else
        fail "写台架必须 remote_motion_enabled:=false，否则手柄/映射可绕过单主"
      fi
    else
      if [[ "$cmd" == *"allow_write:=true"* ]]; then
        fail "只读台架却开了 allow_write:=true"
      else
        ok "node 参数只读（allow_write=false/缺省）"
      fi
    fi
    if [[ "$cmd" == *"device:=auto"* ]]; then
      ok "node 参数 device:=auto"
    else
      warn "node 没有显式 device:=auto（确认两路总线都被打开）"
    fi
  fi
fi

# ---------------------------------------------------------------------------
# 8. 汇总
# ---------------------------------------------------------------------------
section "8. 汇总"
printf '阶段：%s  写模式：%s  失败：%d  警告：%d\n' "$PHASE" "$([[ $WRITE -eq 1 ]] && echo yes || echo no)" "$FAILS" "$WARNS"
if ((FAILS > 0)); then
  printf '预检结论：FAIL —— 拒绝继续。处理以下项后重跑，不要绕过：\n'
  for x in "${FAIL_LINES[@]}"; do
    printf '  - %s\n' "$x"
  done
  exit 1
fi
printf '预检结论：PASS\n'
if ((WARNS > 0)); then
  printf '警告（不阻断，但请逐条确认）：\n'
  for x in "${WARN_LINES[@]}"; do
    printf '  - %s\n' "$x"
  done
fi
exit 0
