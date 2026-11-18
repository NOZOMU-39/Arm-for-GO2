#!/bin/bash
# -*- coding: utf-8 -*-
# single_master_preflight.sh — P3-D 单主/安全默认预检（只读，fail-closed）
#
# 目的：在手动 `sudo systemctl start arm-communication arm-gateway` 之前，用一次只读检查
#       证明「没有第二个总线主、没有第二份 8888、部署 unit 是只读安全默认」。
#
# 不做什么：不启停服务、不写 CAN、不杀进程、不改 unit、不 enable、不碰真机外设；
#           唯一允许的写操作是 --baseline-out 指定的那个文件（不给就只打印）。
#
# 用法（Jetson，tmux ops 内；先缓存 sudo 凭证，fuser 才看得到 root 进程）：
#   sudo -v
#   bash single_master_preflight.sh
#   bash single_master_preflight.sh --baseline-out /tmp/claude/armgo2/pcan-before.txt
#   bash single_master_preflight.sh --compare /tmp/claude/armgo2/pcan-before.txt
#   bash single_master_preflight.sh -h
#
# 退出码：0=检查全过（WARN 不阻断）；1=有 FAIL，禁止起栈；2=参数/环境错误。
#
# 纪律：任何一项无法确认都按 FAIL 处理（fail-closed）；WARN 只放「不构成双主、
#       但必须知道」的事实（例如 arm-motion 仍 enabled，重启会回旧栈）。
#
# 与 stack_preflight.sh 的分工：
#   - 本脚本：systemd 层单主（Conflicts/只读参数/is-active/fuser/pgrep/8888/pcan 基线）；
#   - stack_preflight.sh：台架起停前后的 pcan 增量、tmux 残留、poststart node 参数。
set -u -o pipefail

BASELINE_OUT=""
COMPARE=""
FAILS=0
WARNS=0
FAIL_LINES=()
WARN_LINES=()

RESIDUAL_RE='arm_communication\.(node|multi|runner)|controller_node|arm_bringup|tcp_gateway|can_bridge|motor_single_probe|send_one_frame|drill_disable|dwtime_probe|acceptance_10min|hand_motor_log'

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

usage() {
  cat <<'EOF'
用法：bash single_master_preflight.sh [选项]

  --baseline-out FILE  把 /proc/pcan 基线写到 FILE（本脚本唯一允许的写操作）
  --compare FILE       与已有基线逐字段比较（兼容 stack_preflight.sh 的 prestart 基线）
  -h, --help           显示本帮助

只读检查：unit 互斥与只读参数、三服务状态、残留进程、两路 CAN 设备占用、
8888 监听、/proc/pcan 基线。任一 FAIL 退出码 1，禁止起栈。
EOF
}

while (($#)); do
  case "$1" in
    --baseline-out)
      if (($# < 2)); then
        echo "错误：--baseline-out 需要 FILE" >&2
        exit 2
      fi
      BASELINE_OUT="$2"
      shift 2
      ;;
    --compare)
      if (($# < 2)); then
        echo "错误：--compare 需要 FILE" >&2
        exit 2
      fi
      COMPARE="$2"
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

# ---------------------------------------------------------------------------
# 0. 运行环境与可见性
# ---------------------------------------------------------------------------
section "0. 运行环境"

ARCH=$(uname -m 2>/dev/null || echo unknown)
if [ "$ARCH" = "aarch64" ]; then
  ok "架构 aarch64（Jetson）"
else
  fail "当前架构是 $ARCH，不是 aarch64：本脚本只应在 Jetson 上跑"
fi

for c in systemctl pgrep fuser awk grep sed; do
  if command -v "$c" >/dev/null 2>&1; then
    ok "命令存在：$c"
  else
    fail "缺少命令：$c（fuser 属于 psmisc；没有它无法判定设备占用）"
  fi
done

if command -v ss >/dev/null 2>&1; then
  ok "命令存在：ss"
elif command -v python3 >/dev/null 2>&1; then
  warn "没有 ss：8888 监听改用 python3 连 127.0.0.1 探测（绑定在别的地址会漏）"
else
  fail "既没有 ss 也没有 python3：无法判定 8888 是否被占用"
fi

if [ -r /proc/pcan ]; then
  ok "/proc/pcan 可读"
else
  fail "/proc/pcan 不可读：PCAN chardev 驱动没加载或权限不足"
fi

# fuser 只对「自己打开的文件」有完整答案；root 进程要 root/sudo 才看得见。
VIS=none
if [ "$(id -u)" -eq 0 ]; then
  VIS=root
  ok "以 root 运行：fuser 能看到所有进程的设备占用"
elif command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
  VIS=sudo
  ok "sudo 凭证可用：设备占用通过 sudo -n fuser 判定"
else
  fail "非 root 且 sudo 凭证未缓存：无法确认 /dev/pcanusb* 是否被 root 进程占用；先 sudo -v（或 sudo 运行本脚本）再重跑"
fi

# ---------------------------------------------------------------------------
# 通用查询
# ---------------------------------------------------------------------------
svc_active()  { systemctl is-active "$1" 2>/dev/null || true; }
svc_enabled() { systemctl is-enabled "$1" 2>/dev/null || true; }
unit_text()   { systemctl cat "$1" 2>/dev/null || true; }

# 只取非空的 ExecStart= 行：drop-in 里用空 ExecStart= 重置是合法的，不算第二条。
exec_lines() {
  unit_text "$1" | grep -E '^ExecStart=[^[:space:]]' || true
}

check_unit_running_state() {
  local unit="$1" active enabled
  active=$(svc_active "$unit")
  enabled=$(svc_enabled "$unit")
  [ -n "$active" ] || active=unknown
  [ -n "$enabled" ] || enabled=unknown
  info "$unit：ActiveState=$active UnitFileState=$enabled"

  case "$active" in
    inactive) ok "$unit 未运行" ;;
    failed)   fail "$unit 处于 failed：先 sudo systemctl reset-failed $unit 再重跑" ;;
    unknown)  fail "$unit 状态读不出来（unit 不存在？部署副本缺失）" ;;
    *)        fail "$unit 仍在运行/切换中（$active）：本次预检要求 inactive" ;;
  esac

  case "$enabled" in
    enabled|enabled-runtime)
      warn "$unit 已 enable：重启会自动起它（当前策略是人工 start，确认这是有意的）"
      ;;
    disabled|masked|masked-runtime|static|indirect|generated)
      info "$unit UnitFileState=$enabled（不会开机自启）"
      ;;
    not-found|unknown)
      fail "$unit 的 unit 文件不存在：先把 systemd/*.service 装到 /etc/systemd/system 并 daemon-reload"
      ;;
    *)
      warn "$unit UnitFileState=$enabled，无法确认开机行为"
      ;;
  esac
}

# ---------------------------------------------------------------------------
# 1. 部署 unit 的互斥与只读默认
# ---------------------------------------------------------------------------
section "1. 部署 unit 的互斥与只读默认"

check_unit_running_state arm-communication
check_unit_running_state arm-gateway

NODE_READONLY=0
GATEWAY_READONLY=0

COMM_CAT=$(unit_text arm-communication)
if [ -z "$COMM_CAT" ]; then
  fail "读不到 arm-communication.service 的部署内容（systemctl cat 为空）"
else
  if printf '%s\n' "$COMM_CAT" | grep -Eqi '^Conflicts=.*arm-motion\.service'; then
    ok "arm-communication 声明 Conflicts=arm-motion.service（与旧栈互斥）"
  else
    fail "arm-communication 缺 Conflicts=arm-motion.service：旧栈在跑时不会互斥停掉，可能双主"
  fi
  if printf '%s\n' "$COMM_CAT" | grep -Eqi '^After=.*arm-motion\.service'; then
    info "arm-communication After= 含 arm-motion.service（先停旧栈再开设备）"
  else
    warn "arm-communication After= 未含 arm-motion.service：Conflicts 仍会停旧栈，但切换瞬间没有排序"
  fi

  COMM_EXEC=$(exec_lines arm-communication | head -1)
  if [ -z "$COMM_EXEC" ]; then
    fail "arm-communication 读不到 ExecStart=：unit 写法异常"
  else
    info "arm-communication ExecStart：$(printf '%.190s' "$COMM_EXEC")"
    if printf '%s\n' "$(exec_lines arm-communication)" | grep -Fq 'allow_write:=true'; then
      fail "arm-communication ExecStart 含 allow_write:=true：写路径只允许手动台架，绝不进 unit"
    elif printf '%s\n' "$COMM_EXEC" | grep -Fq 'allow_write:=false'; then
      ok "arm-communication ExecStart allow_write=false（只读）"
      NODE_READONLY=1
    else
      fail "arm-communication ExecStart 未显式 allow_write:=false：安全默认必须写死在 unit 里"
    fi

    if printf '%s\n' "$COMM_EXEC" | grep -Fq 'blackbox:=true'; then
      ok "arm-communication ExecStart blackbox=true（事故窗口有原始帧）"
    else
      fail "arm-communication ExecStart 缺 blackbox:=true：出事故时无法回溯总线帧"
    fi

    if printf '%s\n' "$COMM_EXEC" | grep -Fq 'device:=auto'; then
      ok "arm-communication ExecStart device=auto（两路总线自动分配）"
    elif printf '%s\n' "$COMM_EXEC" | grep -Fq 'device:='; then
      fail "arm-communication ExecStart 的 device:= 不是 auto：部署默认要求 device:=auto"
    else
      fail "arm-communication ExecStart 未显式 device:=auto：部署默认必须写明"
    fi
  fi
fi

GW_CAT=$(unit_text arm-gateway)
if [ -z "$GW_CAT" ]; then
  fail "读不到 arm-gateway.service 的部署内容（systemctl cat 为空）"
else
  if printf '%s\n' "$GW_CAT" | grep -Eqi '^Conflicts=.*arm-motion\.service'; then
    ok "arm-gateway 声明 Conflicts=arm-motion.service（网关与旧栈互斥）"
  else
    fail "arm-gateway 缺 Conflicts=arm-motion.service：旧栈网关在跑时 8888 会互抢"
  fi
  if printf '%s\n' "$GW_CAT" | grep -Eqi '^After=.*arm-communication\.service'; then
    ok "arm-gateway After= 含 arm-communication.service（网关在通信节点之后启动）"
  else
    fail "arm-gateway After= 未含 arm-communication.service：不满足“网关在通信节点之后启动”"
  fi

  GW_EXEC=$(exec_lines arm-gateway | head -1)
  if [ -z "$GW_EXEC" ]; then
    fail "arm-gateway 读不到 ExecStart=：unit 写法异常"
  else
    info "arm-gateway ExecStart：$(printf '%.190s' "$GW_EXEC")"
    if printf '%s\n' "$GW_EXEC" | grep -Fq 'allow_can_send:=true'; then
      fail "arm-gateway ExecStart 含 allow_can_send:=true：界面可直写 CAN"
    elif printf '%s\n' "$GW_EXEC" | grep -Fq 'allow_can_send:=false'; then
      ok "arm-gateway ExecStart allow_can_send=false（界面不能直写 CAN）"
    else
      fail "arm-gateway ExecStart 未显式 allow_can_send:=false：代码默认是 True，不能靠默认值"
    fi

    if printf '%s\n' "$GW_EXEC" | grep -Fq 'allow_joint_cmd:=true'; then
      fail "arm-gateway ExecStart 含 allow_joint_cmd:=true：界面会进入关节写路径"
    elif printf '%s\n' "$GW_EXEC" | grep -Fq 'allow_joint_cmd:=false'; then
      ok "arm-gateway ExecStart allow_joint_cmd=false（界面不进入写路径）"
      GATEWAY_READONLY=1
    else
      fail "arm-gateway ExecStart 未显式 allow_joint_cmd:=false：安全默认必须写死在 unit 里"
    fi
  fi
fi

if ((NODE_READONLY == 1 && GATEWAY_READONLY == 1)); then
  ok "成对只读：node allow_write=false + gateway allow_can_send=false / allow_joint_cmd=false"
else
  warn "只读三件套没有全部确认（见上面 FAIL/WARN）：不要在这一版上起栈"
fi

# ---------------------------------------------------------------------------
# 2. 旧栈与其他可能的总线主
# ---------------------------------------------------------------------------
section "2. 旧栈与其他总线主"

OLD_ACTIVE=$(svc_active arm-motion)
[ -n "$OLD_ACTIVE" ] || OLD_ACTIVE=unknown
case "$OLD_ACTIVE" in
  inactive) ok "arm-motion 未运行" ;;
  failed)   fail "arm-motion 处于 failed（没在跑但状态脏）：先 sudo systemctl reset-failed arm-motion" ;;
  unknown)  fail "arm-motion 状态读不出来：无法证明旧栈已停" ;;
  *)        fail "arm-motion 仍在运行/切换中（$OLD_ACTIVE）：会抢总线，先 systemctl stop 再重跑" ;;
esac

OLD_ENABLED=$(svc_enabled arm-motion)
[ -n "$OLD_ENABLED" ] || OLD_ENABLED=unknown
case "$OLD_ENABLED" in
  enabled|enabled-runtime)
    warn "arm-motion 仍 enabled：重启会回到旧栈（这是回滚路径，但它与新栈不能同时起）"
    ;;
  not-found)
    info "arm-motion 未安装（本机没有旧栈 unit，Conflicts 退化为无操作）"
    ;;
  *)
    info "arm-motion UnitFileState=$OLD_ENABLED"
    ;;
esac

for u in arm-telemetry arm-stack; do
  a=$(svc_active "$u")
  case "$a" in
    active|activating|deactivating)
      fail "$u 仍在运行（$a）：可能是另一个总线主（它们不在 Conflicts 里），先停掉"
      ;;
    *)
      [ -n "$a" ] || a=unknown
      info "$u：$a"
      ;;
  esac
done

# 手柄/映射是命令源，不是总线主：只读栈会拒绝写帧，但写路径前必须停。
for u in gamepad input-map-sync; do
  a=$(svc_active "$u")
  case "$a" in
    active|activating|deactivating)
      warn "$u 仍在运行（$a）：只读栈会拒绝写帧，但写路径/单主前必须先停"
      ;;
    *)
      [ -n "$a" ] || a=unknown
      info "$u：$a"
      ;;
  esac
done

if command -v systemctl >/dev/null 2>&1; then
  OTHER=$(systemctl list-units --type=service --state=active --no-legend --plain 'arm-*' 2>/dev/null | awk '{ print $1 }' | grep -vE '^(arm-communication|arm-gateway|arm-motion|arm-telemetry|arm-stack)\.service$' || true)
  if [ -n "$OTHER" ]; then
    while IFS= read -r u; do
      [ -z "$u" ] && continue
      warn "其他 arm-* 服务在跑：$u（确认它不是另一个总线主）"
    done <<< "$OTHER"
  else
    info "没有其他 arm-* 服务在跑"
  fi
fi

# ---------------------------------------------------------------------------
# 3. 残留进程
# ---------------------------------------------------------------------------
section "3. 残留进程"

RESIDUAL=$(pgrep -af "$RESIDUAL_RE" 2>/dev/null || true)
if [ -z "$RESIDUAL" ]; then
  ok "没有残留总线/测试进程"
else
  while IFS= read -r line; do
    [ -z "$line" ] && continue
    pid=${line%% *}
    [ "$pid" = "$$" ] && continue
    [ "$pid" = "$PPID" ] && continue
    fail "残留进程：$line"
  done <<< "$RESIDUAL"
fi

NODE_N=$(pgrep -fc 'arm_communication\.node' 2>/dev/null || true)
[ -n "$NODE_N" ] || NODE_N=0
info "arm_communication.node 进程数：$NODE_N"

# ---------------------------------------------------------------------------
# 4. CAN 设备占用
# ---------------------------------------------------------------------------
section "4. CAN 设备占用"

fuser_out() {
  local dev="$1"
  case "$VIS" in
    root) fuser "$dev" 2>/dev/null || true ;;
    sudo) sudo -n fuser "$dev" 2>/dev/null || true ;;
    *)    : ;;
  esac
}

for dev in /dev/pcanusb32 /dev/pcanusb33; do
  if [ ! -e "$dev" ]; then
    fail "$dev 不存在：USB-CAN 没插好或驱动没加载"
    continue
  fi
  if [ "$VIS" = "none" ]; then
    fail "$dev 是否被占用无法确认（没有 root/sudo 可见性）"
    continue
  fi
  PIDS=$(fuser_out "$dev" | tr -s ' ' '\n' | grep -E '^[0-9]+$' | sort -un | paste -sd, - || true)
  if [ -z "$PIDS" ]; then
    ok "$dev 没有被任何进程打开"
  else
    fail "$dev 被占用：pid=$PIDS（不能绕过设备独占）"
    ps -o pid=,user=,args= -p "$PIDS" 2>/dev/null | sed 's/^/       /' || true
  fi
done

# ---------------------------------------------------------------------------
# 5. 8888 监听
# ---------------------------------------------------------------------------
section "5. 8888 端口"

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
  fail "8888 有监听：新栈网关/旧栈网关/其他进程已占端口，界面会连到不确定的一方"
  if command -v ss >/dev/null 2>&1; then
    ss -ltnp 2>/dev/null | grep -E '[:.]8888$' | sed 's/^/       /' || true
  fi
else
  ok "8888 没有监听"
fi

# ---------------------------------------------------------------------------
# 6. /proc/pcan 基线
# ---------------------------------------------------------------------------
section "6. /proc/pcan 基线"

pcan_line() {
  awk -v b="$1" '{ first=$1; sub(/^\*/, "", first); sub(/:$/, "", first); if (first == b) { print; exit } }' /proc/pcan 2>/dev/null || true
}

PCAN_32_RAW=""; PCAN_32_F10=""; PCAN_32_LAST=""; PCAN_32_HEX=""
PCAN_33_RAW=""; PCAN_33_F10=""; PCAN_33_LAST=""; PCAN_33_HEX=""

read_bus() {
  local bus="$1" line f10 last hex
  line=$(pcan_line "$bus")
  if [ -z "$line" ]; then
    fail "读不到 bus $bus 的 /proc/pcan 行（设备存在但驱动没有该总线？）"
    return
  fi
  f10=$(awk '{ print $10 }' <<< "$line")
  last=$(awk '{ print $NF }' <<< "$line")
  hex=$(grep -oE '0x[0-9A-Fa-f]{4,8}' <<< "$line" | paste -sd, - || true)
  [ -n "$f10" ] || f10="?"
  [ -n "$last" ] || last="?"
  [ -n "$hex" ] || hex="none"
  printf '  bus %s raw: %s\n' "$bus" "$line"
  printf '  bus %s f10=%s last=%s hex=%s\n' "$bus" "$f10" "$last" "$hex"
  if printf '%s' "$line" | grep -qiE 'bus[-_ ]?off'; then
    fail "bus $bus 的 /proc/pcan 行含 bus-off 标记：不要在总线上做任何操作"
  fi
  if [ "$bus" = "32" ]; then
    PCAN_32_RAW="$line"; PCAN_32_F10="$f10"; PCAN_32_LAST="$last"; PCAN_32_HEX="$hex"
  else
    PCAN_33_RAW="$line"; PCAN_33_F10="$f10"; PCAN_33_LAST="$last"; PCAN_33_HEX="$hex"
  fi
}

read_bus 32
read_bus 33

if [ -n "$BASELINE_OUT" ] && [ -z "$PCAN_32_RAW" ] && [ -z "$PCAN_33_RAW" ]; then
  warn "两路 /proc/pcan 都没读到：拒绝写空基线（先修驱动/权限再重跑 --baseline-out）"
elif [ -n "$BASELINE_OUT" ]; then
  mkdir -p "$(dirname -- "$BASELINE_OUT")" 2>/dev/null || true
  if {
    printf '# single_master_preflight baseline（只读预检产物；字段名与 stack_preflight.sh 一致）\n'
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
  } > "$BASELINE_OUT"; then
    ok "pcan 基线已写入：$BASELINE_OUT"
  else
    fail "pcan 基线写入失败：$BASELINE_OUT"
  fi
else
  info "未指定 --baseline-out：基线只打印，不落盘"
fi

compare_baseline() {
  local key before after
  if [ ! -r "$COMPARE" ]; then
    fail "基线文件不可读：$COMPARE"
    return
  fi
  for key in pcan.32.f10 pcan.32.last pcan.32.hex pcan.33.f10 pcan.33.last pcan.33.hex; do
    before=$(awk -F '\t' -v k="$key" '$1 == k { print $2; exit }' "$COMPARE")
    case "$key" in
      pcan.32.f10)  after="$PCAN_32_F10" ;;
      pcan.32.last) after="$PCAN_32_LAST" ;;
      pcan.32.hex)  after="$PCAN_32_HEX" ;;
      pcan.33.f10)  after="$PCAN_33_F10" ;;
      pcan.33.last) after="$PCAN_33_LAST" ;;
      pcan.33.hex)  after="$PCAN_33_HEX" ;;
    esac
    if [ -z "$before" ]; then
      warn "基线缺字段 $key：该字段本次不比较"
    elif [ "$before" = "$after" ]; then
      ok "$key 未变化（$after）"
    else
      fail "$key 变化：$before -> $after"
    fi
  done
}

if [ -n "$COMPARE" ]; then
  compare_baseline
fi

# ---------------------------------------------------------------------------
# 7. 汇总
# ---------------------------------------------------------------------------
section "7. 汇总"
printf '失败：%d  警告：%d\n' "$FAILS" "$WARNS"
if ((FAILS > 0)); then
  printf '预检结论：FAIL —— 禁止起栈。逐条处理下面各项后重跑，不要绕过：\n'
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
