#!/usr/bin/env python3
"""Jetson 侧手柄执行程序（标准库读 /dev/input/js0，ROS 2 发 JointCmd）。

为什么需要它：实时曲线界面跑在 Windows，浏览器 Gamepad API 只能看到插在 Windows 上的
接收器；接收器插在 Jetson 上时，浏览器根本看不到设备，必须由本程序直接读 /dev/input/js0。

边界：
- 只发 /arm/remote_cmd（外部映射低频通道），不直接碰 CAN、不碰串口；限幅/在线/急停/看门狗仍由 arm_controller 负责。
- 映射用交互界面同步到 ~/.config/armgo2/input-map.json 的同一份 JSON；
  文件不在时用内置默认映射（Xbox 360 布局），保证换机/没开界面也能先动。
- 急停是本地锁存：触发后挡住点动，再触发一次解除；触发瞬间给所有在线电机发 stop-hold。
- 手柄拔掉/读失败：立刻 stop 全部并等待重新插上；不会带着最后速度继续跑。

坐标注意：界面里的手柄索引是浏览器 Gamepad API 标准布局，本程序读的是 Linux joystick
（/dev/input/js0）布局，二者按钮/轴编号不同，映射在 BROWSER_BUTTON_TO_LINUX /
BROWSER_AXIS_TO_LINUX 里显式转换，不要直接照搬。
"""
import json
import os
import re
import select
import struct
import sys
import threading
import time

import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy
from std_msgs.msg import String
from arm_interfaces.msg import JointCmd, MotorState, ArmStatus
from arm_interfaces.srv import SafetyReset, GetRegistry, SetRegistry
from restcheck import rest_check

from filewatch import DirWatch
from rumble import connect_feedback

SCHEMA = "armgo2.input-map.v1"
STORE = os.path.expanduser("~/.config/armgo2/input-map.json")
CTL_STORE = os.path.expanduser("~/.config/armgo2/gamepad-ctl.json")
DEV = "/dev/input/js0"
DOUBLE_S = 0.90   # 双击窗口；0.42/0.60 都出现过“按三四次才触发”，遥控器双击本就不快

# Linux xpad: 0 A,1 B,2 X,3 Y,4 LB,5 RB,6 Back,7 Start,8 Guide,9 LS,10 RS
# 浏览器标准: 0 A,1 B,2 X,3 Y,4 LB,5 RB,6 LT,7 RT,8 Back,9 Start,10 LS,11 RS,12~15 dpad
BROWSER_BUTTON_TO_LINUX = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 5,
                           8: 6, 9: 7, 10: 9, 11: 10, 16: 8}
# Linux js: 0 LX,1 LY,2 LT,3 RX,4 RY,5 RT,6 dpadX,7 dpadY
# 6/7 是十字方向键；不映射时 _raw 会直接丢掉，界面“按键绑定”就抓不到方向键。
BROWSER_AXIS_TO_LINUX = {0: 0, 1: 1, 2: 3, 3: 4, 4: 2, 5: 5, 6: 6, 7: 7}
LINUX_BUTTON_TO_BROWSER = {v: k for k, v in BROWSER_BUTTON_TO_LINUX.items()}
LINUX_AXIS_TO_BROWSER = {v: k for k, v in BROWSER_AXIS_TO_LINUX.items()}

DEFAULT_MAP = {
    "jog": {"stepDeg": 0.5, "rateHz": 10, "fastMul": 5},
    "gamepad": {"enabled": True, "deadzone": 0.35},
    "triggers": {"nextMotor": "click", "prevMotor": "click",
                 "estopToggle": "double", "stopDisable": "double", "goDefault": "click"},
    "map": {"gamepad": {
        "jog:+": {"type": "axis", "index": 1, "dir": -1},
        "jog:-": {"type": "axis", "index": 1, "dir": 1},
        "fast": {"type": "button", "index": 0, "dir": 1},
        "nextMotor": {"type": "axis", "index": 0, "dir": 1},
        "prevMotor": {"type": "axis", "index": 0, "dir": -1},
        "estopToggle": {"type": "button", "index": 9, "dir": 1},
        "stopDisable": {"type": "button", "index": 8, "dir": 1},
        "goDefault": {"type": "button", "index": 3, "dir": 1},
    }},
}

JS_EVENT = struct.Struct("=IhBB")
JS_BUTTON, JS_AXIS, JS_INIT = 0x01, 0x02, 0x00
# 同一根摇杆的轴配对（Linux js 轴号）：0/1=左杆 X/Y，3/4=右杆 X/Y；2/5 是扳机，不配对
AXIS_PAIR = {0: 1, 1: 0, 3: 4, 4: 3}


def load_map():
    try:
        with open(STORE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("schema") == SCHEMA and isinstance(data.get("map"), dict):
            return data
        print("[warn] 映射 schema 不对，用默认映射: %s" % STORE, flush=True)
    except FileNotFoundError:
        print("[warn] 没有映射文件，用默认映射: %s" % STORE, flush=True)
    except Exception as exc:  # noqa: BLE001
        print("[warn] 读映射失败，用默认映射: %s" % exc, flush=True)
    return DEFAULT_MAP


class JsReader:
    def __init__(self):
        self.fd = None
        self.axes = {}
        self.buttons = {}
        self.failed = False
        self._last_warn = 0.0

    def open(self):
        try:
            self.fd = os.open(DEV, os.O_RDONLY | os.O_NONBLOCK)
            self.axes = {}
            self.buttons = {}
            self.failed = False
            print("[ok] 手柄已打开: %s" % DEV, flush=True)
            return True
        except OSError as exc:
            self.fd = None
            self.failed = True
            now = time.time()
            if now - self._last_warn > 10.0:
                self._last_warn = now
                print("[warn] 打不开 %s: %s（每 10 s 最多提示一次）" % (DEV, exc), flush=True)
            return False

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def read(self, timeout=0.02):
        if self.fd is None:
            return []
        try:
            r, _, _ = select.select([self.fd], [], [], timeout)
        except OSError as exc:
            print("[warn] 手柄 select 失败: %s" % exc, flush=True)
            self.failed = True
            self.close()
            return []
        if not r:
            return []
        out = []
        try:
            data = os.read(self.fd, 4096)
        except OSError as exc:
            print("[warn] 读手柄失败: %s" % exc, flush=True)
            self.failed = True
            self.close()
            return []
        for off in range(0, len(data) - 7, 8):
            _t, value, typ, num = JS_EVENT.unpack_from(data, off)
            if typ == JS_BUTTON:
                self.buttons[num] = bool(value)
                out.append(("button", num, value))
            elif typ == JS_AXIS:
                self.axes[num] = max(-1.0, min(1.0, value / 32767.0))
                out.append(("axis", num, value))
            # JS_INIT 只报告初值，不影响
        return out


class GamepadNode(Node):
    def __init__(self):
        super().__init__("gamepad_node")
        self.map_cfg = load_map()
        self.map_mtime = self._mtime()
        self.jog_map_bad = self._jog_binding_error()
        self.js = JsReader()
        self.js.open()
        self.motor_ids = []
        self.selected = None
        self.selected_auto = True   # 初始选中由最小 ID 决定；用户左/右切过之后不再自动改
        self._js_next_try = 0.0     # js0 不在时每 2 s 重试，避免 50 Hz 空转刷日志
        self.estop = False
        self.seq = 0
        self.jog_dir = 0
        self.jog_id = None
        self.jog_last = 0.0
        self.fast = False
        self.axis_prev = {}
        self.axis_down = {}
        self.stick_latch = {}
        self.last_switch = 0.0
        self.stop_queue = []
        self.home_queue = []
        self.home_seq = {}          # 回默认命令 seq → motor_id，用于接 cmd_result 报失败
        self._rearm_at = {}         # motor_id → 上次自动补停止保持的时刻（1.5 s 防抖）
        self.deg = {}               # motor_id → 最近一次遥测角度（回默认下发后校验用）
        self._home_check = {}       # motor_id → {start, at, tries}：回默认是否真的动了（2026-11-12）
        self._home_target = {}      # motor_id → 回默认目标角（从 cmd_result 文案解析，判断“本来就在默认位置”）
        self.jog_want_since = 0.0   # 摇杆连续推过死区的起点，防止漂移立刻取消回默认队列
        self.jog_locked = False     # 失能后必须等点动输入回中，才允许再次点动
        self._jog_bad_logged = ""
        self.ctl_mtime = 0.0
        self.ctl_check_at = 0.0
        self.ctl_request_id = ""
        self._map_dirty = False
        self._ctl_dirty = False
        self._watch = None
        self._announced = False     # 连接成功提示（振动）是否已给过；拔插后重来
        self._rest_gate = False     # 掉电强制绑定：电机异常掉线后，须摆到上电位置并手动确认
        self._gate_chord = 0.0      # Back+Start 长按起点
        self._online = {}           # 上一次各台在线状态，用来抓 online -> offline 的跳变
        # 掉电期间点的确认：2026-11-12 实测用户流程是「断电 → 点确认 → 上电」，
        # 确认到达时电机还离线。直接核对会拿掉电前的旧角度算（写错 E4），
        # 直接拒绝又让人以为纠圈失效——所以记下这次确认，等电机全部上线后自动执行。
        self._pending_confirm = False
        self._pending_ids = []
        self._pending_ready_at = None
        self._pending_registry = False   # registry 服务刚重启还没就绪：稍后自动重试核对
        self._pending_registry_at = 0.0
        self._ctl_first_read = True      # 启动首读：文件里已有的 restConfirm 视为已消费
        self.reload_at = time.monotonic()
        qos = QoSProfile(depth=100, reliability=ReliabilityPolicy.RELIABLE)
        # 外部映射设备只走低频遥控通道；controller 负责排队/限幅/急停安全链。
        self.pub = self.create_publisher(JointCmd, "/arm/remote_cmd", qos)
        self.pub_event = self.create_publisher(String, "/arm/gamepad_event", qos)
        self.pub_raw = self.create_publisher(String, "/arm/gamepad_raw", qos)
        self.create_subscription(MotorState, "/arm/motor_states", self._on_state, qos)
        self.create_subscription(String, "/arm/cmd_result", self._on_cmd_result, qos)
        self.create_subscription(ArmStatus, "/arm/status", self._on_arm_status, qos)
        self.cli_reset = self.create_client(SafetyReset, "/safety_reset")
        self.cli_get_reg = self.create_client(GetRegistry, "/get_registry")
        self.cli_set_reg = self.create_client(SetRegistry, "/set_registry")
        self._fix_queue = []
        self._fix_done = []
        self._fix_fail = []
        self._ok_count = 0
        self._last_confirm_id = ""
        self.create_timer(0.02, self._tick)
        self._read_ctl(force=True)
        # 手柄每次连上都要求解锁：断开或服务重启后，哪怕上次是「已解锁」，
        # 也重新锁存（安全语义：没有手柄在手时不留可控状态）。_set_estop 只发
        # stop-hold（保持力矩），不失能、不掉力。
        if self.js.fd is not None:
            self._set_estop(True, source="手柄连接")
        self._pad_was = self.js.fd is not None
        self._start_watch()
        print("[ok] gamepad_node 已启动：topic=/arm/remote_cmd，映射=%s" % STORE, flush=True)

    def _mtime(self):
        try:
            return os.path.getmtime(STORE)
        except OSError:
            return 0

    def _on_file(self, name):
        if name == os.path.basename(STORE):
            self._map_dirty = True
        elif name == os.path.basename(CTL_STORE):
            self._ctl_dirty = True

    def _start_watch(self):
        try:
            self._watch = DirWatch(os.path.dirname(STORE),
                                   {os.path.basename(STORE), os.path.basename(CTL_STORE)},
                                   self._on_file).start()
            print("[ok] 配置目录已监视（inotify）：%s" % os.path.dirname(STORE), flush=True)
        except Exception as exc:  # noqa: BLE001
            self._watch = None
            print("[warn] inotify 不可用，退回低频轮询：%s" % exc, flush=True)

    def _reload(self):
        now = time.monotonic()
        if now - self.reload_at < 1.0:
            return
        self.reload_at = now
        m = self._mtime()
        if m and m != self.map_mtime:
            self._reload_now()

    def _reload_now(self):
        self.map_mtime = self._mtime()
        self.map_cfg = load_map()
        self.jog_map_bad = self._jog_binding_error()
        if self.jog_map_bad:
            print("[error] 映射里的点动绑定不安全：%s；已禁止点动，请重设左摇杆" % self.jog_map_bad, flush=True)
        print("[info] 映射已重载: deadzone=%.2f" % self._deadzone(), flush=True)
        print("[ok] 映射文件已更新", flush=True)

    def _write_ctl(self, **patch):
        """把本地安全状态写回控制文件，界面读得到；失败只告警，不影响手柄。"""
        try:
            data = {}
            if os.path.exists(CTL_STORE):
                try:
                    with open(CTL_STORE, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    data = {}
            data.update(patch)
            data["requestId"] = str(time.time_ns())
            data["savedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            tmp = CTL_STORE + ".tmp"
            os.makedirs(os.path.dirname(CTL_STORE), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, CTL_STORE)
            self.ctl_mtime = os.path.getmtime(CTL_STORE)
            self.ctl_request_id = data["requestId"]
        except Exception as exc:  # noqa: BLE001
            print("[warn] 写控制状态失败: %s" % exc, flush=True)

    def _read_ctl(self, force=False):
        """界面按钮 → 手柄本地急停/失能。0.5 s 轮询，文件变了才动作。"""
        now = time.monotonic()
        if not force and now - self.ctl_check_at < 0.5:
            return
        self.ctl_check_at = now
        try:
            mtime = os.path.getmtime(CTL_STORE)
        except OSError:
            return
        if not force and mtime == self.ctl_mtime:
            return
        self.ctl_mtime = mtime
        try:
            with open(CTL_STORE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:  # noqa: BLE001
            print("[warn] 读控制状态失败: %s" % exc, flush=True)
            return
        # 门是持久状态：以前只存在进程内存里，服务一重启就静默丢掉（屏幕还在
        # 提示、控制文件里 restGate 还是 true，节点却不再拦运动）。控制文件才是
        # 唯一事实源，读回时以它为准恢复门；门关掉时 _finish_rest_confirm 会把
        # restGate 写回 false，所以这里不会自己把门复活（2026-11-12 实测教训）。
        if bool(data.get("restGate")) and not self._rest_gate:
            self._rest_gate = True
            self._gate_chord = 0.0
            print("[warn] 从控制文件恢复上电位置确认门：%s"
                  % (data.get("restGateReason") or "",), flush=True)
            if not self.estop:
                # 确认门必须伴随真实锁定：门在而没锁是“假锁定”，fail-closed 补锁一次
                # （2026-11-12 调试写文件开门的场景实测到）
                self._set_estop(True, source="确认门恢复（补锁）")
            self._event("上电位置确认门（恢复）", action="rest_gate")
        if self._rest_gate and not bool(data.get("restGate")):
            # 门被关掉（目前只有节点自己 _finish_rest_confirm 会写 false）：同步内存态
            self._rest_gate = False
            self._gate_chord = 0.0
            self._pending_confirm = False
            self._pending_ready_at = None
            if self.estop:
                # 门关掉而整臂仍锁定：把保持力矩补回去（门开着时为了能掰臂是故意不保持的）
                self._stop_all()
            # 门是被别的路径关掉的（不是本节点核对通过）：也要广播一次，否则浏览器那边
            # 继续拿旧的门拦运动、确认框也不收（2026-11-12 调试时页面被卡住就是这条）。
            self._event("上电位置确认门已关闭", action="rest_gate_closed")
        rid = str(data.get("requestId") or "")
        cid = str(data.get("restConfirm") or "")
        if self._ctl_first_read:
            # 启动时文件里那条 restConfirm 可能是上一次（甚至上一次开机前）点的，
            # 绝不能再执行一遍：2026-11-12 重启时就是这么在 registry 未就绪时
            # 把门关掉、还让整臂保持锁定的。
            self._ctl_first_read = False
            self._last_confirm_id = cid
        elif cid and cid != self._last_confirm_id:
            self._last_confirm_id = cid
            if self._rest_gate:
                print("[info] 收到上电位置确认请求（控制文件）", flush=True)
                self._confirm_rest_gate()
            else:
                print("[info] 收到确认请求，但不在掉电确认门内，忽略", flush=True)
        if rid and rid == self.ctl_request_id:
            return
        self.ctl_request_id = rid
        if "estop" in data and bool(data["estop"]) != self.estop:
            self._set_estop(bool(data["estop"]), source="界面")
        if data.get("stopDisable"):
            self._stop_disable(source="界面")
            self._write_ctl(stopDisable=False)

    def _set_estop(self, on, source="手柄"):
        on = bool(on)
        if on == self.estop:
            return
        self.estop = on
        if on:
            self.home_queue = []
            self.stop_queue = []
            self.jog_dir = 0
            self.jog_id = None
            self.jog_locked = True
            self._stop_all()
            self._event("急停 ON（本地锁存，再按一次解除）", action="estop", estop=True)
            print("[warn] 本地急停：ON（来源 %s）" % source, flush=True)
        else:
            self._event("急停 OFF", action="estop", estop=False)
            print("[info] 本地急停：OFF（来源 %s）" % source, flush=True)
        self._write_ctl(estop=on)

    def _stop_disable(self, source="手柄"):
        # 失能前必须先撤销本节点的点动状态；否则摇杆仍推着时，下一 tick 的
        # kind=6 速度命令会紧接着 0x80 发出，把电机重新推起来。
        self.jog_dir = 0
        self.jog_id = None
        self.jog_last = 0.0
        self.jog_want_since = 0.0
        self.jog_locked = True
        self.stop_queue = []
        self.home_queue = []
        for mid in self._ids():
            self._publish(mid, 4)
        self._event("停止失能（全部 %s）" % self._ids(), action="disable_all")
        print("[warn] 停止失能：已下发 %s（来源 %s；点动已清并锁定到摇杆回中）" % (self._ids(), source), flush=True)

    def _on_cmd_result(self, msg):
        """控制器最终结果：回默认被拒/命令被拒必须可见，不能再静默。"""
        try:
            obj = json.loads(msg.data)
        except Exception:
            return
        if obj.get("ok"):
            # 记下控制器接受的回默认目标角：电机本来就在默认位置时不会动，不能当成“没执行”
            if int(obj.get("kind") or 0) == 5 and obj.get("motor_id") is not None:
                mm = re.search(r"绝对定位\s*(-?\d+(?:\.\d+)?)", str(obj.get("reason") or ""))
                if mm:
                    self._home_target[int(obj.get("motor_id"))] = float(mm.group(1))
            return
        mid = obj.get("motor_id")
        kind = obj.get("kind")
        why = obj.get("reason") or "未知原因"
        self.home_seq.pop(obj.get("seq"), None)
        print("[warn] 控制器拒绝 seq=%s #%s kind=%s：%s" % (obj.get("seq"), mid, kind, why), flush=True)
        if int(kind or 0) == 5:
            self._event("回默认 #%s 被拒绝：%s" % (mid, why), action="home_fail", motor_id=mid)
        else:
            self._event("命令 #%s kind=%s 被拒绝：%s" % (mid, kind, why), action="cmd_fail", motor_id=mid)
        # 控制器回「已失能」= 这台的运动帧会一直被拒，直到先补一帧停止保持。
        # 不补的话切换电机后第一次推摇杆必然空推（2026-11-12 真机实测：第二次才动）。
        if mid is not None and int(kind or 0) in (1, 2, 5, 6) and "失能" in str(why):
            self._auto_rearm(int(mid), int(kind))

    def _auto_rearm(self, mid, kind):
        """控制器把这台当「已失能」：补一次停止保持恢复上力，再把被拒的运动重发一次。
        每台 1.5 s 内只救一次，避免持续拒绝时反复补帧。"""
        now = time.monotonic()
        if now - self._rearm_at.get(mid, 0.0) < 1.5:
            return
        self._rearm_at[mid] = now
        self._publish(mid, 3)
        cfg = self.map_cfg.get("jog") or {}
        if kind == 6 and self.jog_id == mid and self.jog_dir:
            base = float(cfg.get("baseDps", 10.0) or 10.0)
            mul = float(cfg.get("fastMul", 5.0) or 5.0) if self._fast_pressed() else 1.0
            self._publish(mid, 6, spd=self.jog_dir * base * mul)
            self._event("点动 #%s 控制器报已失能：已补停止保持并重发" % mid, motor_id=mid, action="rearm")
        elif kind == 5:
            self.home_queue.append((now + 0.2, mid))
            self._event("回默认 #%s 控制器报已失能：已补停止保持并重试" % mid, action="rearm", motor_id=mid)
        else:
            self._event("命令 #%s 控制器报已失能：已补停止保持" % mid, action="rearm", motor_id=mid)
        print("[warn] #%s 控制器报已失能：已补 stop-hold（kind=%s 重发）" % (mid, kind), flush=True)

    def _announce(self):
        """连接成功提示：手柄振三下（不同于上电时固件自己那一长下）。

        条件 = js0 已打开 + 已收到电机状态（说明 Jetson 侧 controller 在跑）。
        手柄不支持力反馈时只打一行日志，不影响控制。
        """
        self._announced = True

        def run():
            ok, why = connect_feedback()
            if ok:
                print("[ok] 手柄已连上 Jetson（%d 台电机在线），已振动提示" % len(self.motor_ids), flush=True)
                self._event("手柄已连接 Jetson", action="connected")
            else:
                print("[info] 手柄不支持振动，连接提示跳过：%s" % why, flush=True)

        threading.Thread(target=run, daemon=True).start()

    def _on_arm_status(self, msg):
        """整臂级：只有「全失联」才是掉电，才开确认门。

        2026-11-24 修（用户实测"掉电保护关不掉了"）：旧判据是「任何 mode=6 都开门」，
        但安全闩锁（lock_reason=4，单台静默/停止保持未确认）也让控制器报 mode=6。
        闩锁期间每一帧 status 都把门重新打开——用户点完确认门刚关，下一帧又弹，
        怎么都关不掉（13:28 实测，#4 静默 364 ms 触发闩锁后死循环）。
        界面侧 2026-11-20 已按同一判据修过（只认真实掉线或 lock_reason=1 边沿触发），
        手柄节点这里跟它对齐：reason=1（全失联）才开门；reason=3 只读栈、4 安全闩锁
        都不是掉电，该做的是复位整臂锁定。
        """
        try:
            if int(msg.mode) == 6 and int(getattr(msg, "lock_reason", 0)) == 1:
                self._enter_rest_gate("整臂全失联锁定")
        except Exception:  # noqa: BLE001
            pass

    def _on_state(self, msg):
        mid = int(msg.motor_id)
        was_on = self._online.get(mid)
        now_on = bool(msg.online)
        self._online[mid] = now_on
        if was_on is True and not now_on:
            # 掉电强制绑定：任何一台从在线变离线都要求重新确认上电位置
            self._enter_rest_gate("电机 #%d 突然掉线" % mid)
        if was_on is not True and now_on and self.estop and not self._rest_gate:
            # 电机重新上电：主动补一次停止保持。否则界面显示“锁定”，电机其实还停在失能状态，
            # 是假锁定（2026-11-12 用户实测指出）。确认门开着时不补——那段时间要人手掰臂摆位。
            self._stop_hold(mid)
            print("[warn] #%d 上线且整臂锁定中：补发 stop-hold（真实保持力矩）" % mid, flush=True)
        if mid not in self.motor_ids:
            self.motor_ids.append(mid)
            self.motor_ids.sort()
            print("[info] 发现电机 #%d，当前可选 %s" % (mid, self.motor_ids), flush=True)
        d = float(msg.deg)
        if d == d and msg.online:          # NaN 检查：角度未知的样本不参与校验
            self.deg[mid] = d
        if self.selected is None:
            self.selected = mid
        elif self.selected_auto and mid < self.selected:
            # 控制器实际先回哪台不确定（实测先发现 #2），初始选中必须取最小 ID，
            # 否则连接后第一次右推会从 #2 跳到 #3，看着像“每次都切到 3”。
            self.selected = mid
            self._event("初始选中 #%d" % mid, motor_id=mid, action="select")
            print("[info] 初始选中 #%d" % mid, flush=True)

    def _cfg(self):
        return self.map_cfg.get("map", {}).get("gamepad", {}) if isinstance(self.map_cfg, dict) else {}

    def _deadzone(self):
        return float(self.map_cfg.get("gamepad", {}).get("deadzone", 0.35))

    def _binding(self, action):
        return self._cfg().get(action)

    def _jog_binding_error(self):
        """点动绑定安全检查（2026-11-11 事故后加）。

        扳机轴静止时是 -1，若把 jog 绑到 LT-/RT+，`_pressed` 会一直为真，
        电机在失能后下一帧又被速度命令推起来。点动必须是回中轴（左/右摇杆），
        且 +/− 不能是同一个轴、同一个方向。
        """
        g = self._cfg()
        a, b = g.get("jog:+"), g.get("jog:-")
        for name, x in (("jog:+", a), ("jog:-", b)):
            if isinstance(x, dict) and x.get("type") == "axis":
                try:
                    idx = int(x.get("index", -1))
                except Exception:
                    idx = -1
                if idx in (4, 5):
                    return "%s 绑到扳机轴 %d（静止值不为 0）" % (name, idx)
        if isinstance(a, dict) and isinstance(b, dict) and a.get("type") == "axis" and b.get("type") == "axis":
            if int(a.get("index", -1)) == int(b.get("index", -1)) and int(a.get("dir", 1)) == int(b.get("dir", 1)):
                return "点动+ 与点动- 同轴同向"
        return ""

    def _axis_allowed(self, idx):
        """同一根摇杆的 X/Y 互斥，且必须回正后才能换方向。

        一旦某个方向过死区，就锁住这个方向：从上直接转到右不会触发切换，
        只有 X/Y 都回到死区 40% 以内（回正）才解锁。这样遥控没有线性映射，
        也不会出现斜推同时点动+切换。
        """
        pair = AXIS_PAIR.get(int(idx))
        if pair is None:
            return True
        key = min(int(idx), pair)
        dz = self._deadzone()
        a = abs(float(self.js.axes.get(int(idx), 0.0)))
        b = abs(float(self.js.axes.get(pair, 0.0)))
        # 回正：两个轴都退到死区 40% 以内，才允许下一次换方向
        if a <= dz * 0.4 and b <= dz * 0.4:
            self.stick_latch.pop(key, None)
            return True
        latched = self.stick_latch.get(key)
        if latched is None:
            if max(a, b) <= dz:
                return True
            # 主方向：幅度大的；相等时优先纵向(Y=1/4)，宁可点动不误切
            if abs(a - b) < 1e-9:
                latched = int(idx) if int(idx) in (1, 4) else pair
            else:
                latched = int(idx) if a > b else pair
            self.stick_latch[key] = latched
        return int(idx) == latched

    def _fast_pressed(self):
        """加速：优先用映射里的 fast 绑定；同时兜底 A（浏览器 button 0）。

        2026-11-11：映射文件里的 fast 曾绑成 axis4（LT），而界面默认是 A；
        用户在界面上改倍率后按 A 完全没反应，误以为倍率无效。这里保留映射，
        但 A 仍能加速，避免两套默认互相打架。
        """
        if self._pressed("fast"):
            return True
        return bool(self.js.buttons.get(0))

    def _pressed(self, action):
        b = self._binding(action)
        if not isinstance(b, dict):
            return False
        if b.get("type") == "button":
            idx = BROWSER_BUTTON_TO_LINUX.get(int(b.get("index", -1)))
            return bool(idx is not None and self.js.buttons.get(idx))
        if b.get("type") == "axis":
            idx = BROWSER_AXIS_TO_LINUX.get(int(b.get("index", -1)))
            if idx is None:
                return False
            if not self._axis_allowed(idx):
                self.axis_down[action] = False
                return False
            val = float(self.js.axes.get(idx, 0.0))
            sign = 1.0 if int(b.get("dir", 1)) >= 0 else -1.0
            v = val * sign
            dz = self._deadzone()
            # 松开门槛 = 死区的 80%（0.55→0.44，0.35→0.28），不能低于回中漂移值。
            # 2026-11-11 修正：此前改成 0.35 倍（0.55→0.19）反而更粘——摇杆停在 0.2 时
            # 仍被锁存为按下，表现为 #3 一直动、双击回默认被当成手动点动清掉。
            rel = max(0.20, dz * 0.8)
            prev = bool(self.axis_down.get(action, False))
            if v > dz:
                down = True
            elif v < rel:
                down = False
            else:
                down = prev
            self.axis_down[action] = down
            return down
        return False

    def _edge(self, action, now):
        """按钮/轴跨过死区时触发一次；返回是否触发。"""
        pressed = self._pressed(action)
        prev = self.axis_prev.get(action, False)
        self.axis_prev[action] = pressed
        if pressed and not prev:
            return True
        return False

    def _publish(self, mid, kind, deg=0.0, spd=0.0):
        # 上电位置确认门：确认前只允许停止保持（kind=3），其余运动/失能/使能一律不发
        if self._rest_gate and int(kind) in (1, 2, 4, 5, 6, 7):
            return None
        msg = JointCmd()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.seq = self.seq
        msg.motor_id = int(mid)
        msg.kind = int(kind)
        msg.deg = float(deg)
        msg.spd_dps = float(spd)
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        self.pub.publish(msg)
        return msg.seq

    def _ids(self):
        return list(self.motor_ids) if self.motor_ids else []

    def _stop_hold(self, mid, repeats=5, gap=0.2):
        """停止保持重复发：与旧界面 jogStop 一致，防止单帧丢失后电机继续转。"""
        now = time.monotonic()
        self._publish(mid, 3)
        for i in range(1, int(repeats)):
            self.stop_queue.append((now + gap * i, mid))

    def _stop_all(self):
        ids = self._ids()
        if not ids:
            return
        for mid in ids:
            self._stop_hold(mid)
        print("[warn] 已给 %s 发 stop-hold（含重发）" % ids, flush=True)

    def _cycle(self, step):
        ids = self._ids()
        if not ids:
            return
        self.selected_auto = False
        if self.selected not in ids:
            self.selected = min(ids)
        i = (ids.index(self.selected) + step) % len(ids)
        self.selected = ids[i]
        self._event("切换电机 #%d（%d/%d）" % (self.selected, i + 1, len(ids)), motor_id=self.selected, action="select")
        print("[info] 当前电机 #%d（%d/%d）" % (self.selected, i + 1, len(ids)), flush=True)

    def _edge_action(self, action, now):
        trig = (self.map_cfg.get("triggers") or {}).get(action, "click")
        if trig == "double":
            key = "double:" + action
            last = self.axis_prev.get(key, 0.0)
            if last and now - last <= DOUBLE_S:
                self.axis_prev[key] = 0.0
                self._fire(action)
            else:
                self.axis_prev[key] = now
                print("[dbg] 第一次点击 %s（%.0f ms 内再按一次生效）" % (action, DOUBLE_S * 1000), flush=True)
        elif trig == "hold":
            # 手柄按住 2s 触发；本程序用按下/松开边沿近似，避免引入长定时器
            self._fire(action)
        else:
            self._fire(action)

    def _raw(self, kind, num, value):
        """原始手柄事件(按键/轴)转浏览器索引, 给界面做"按键绑定"用。"""
        obj = {"connected": True, "kind": kind}
        if kind == "button":
            idx = LINUX_BUTTON_TO_BROWSER.get(int(num))
            if idx is None:
                return
            obj["index"] = idx
            obj["value"] = 1.0 if value else 0.0
        elif kind == "axis":
            idx = LINUX_AXIS_TO_BROWSER.get(int(num))
            if idx is None:
                return
            obj["index"] = idx
            obj["value"] = max(-1.0, min(1.0, float(value) / 32767.0))
        else:
            return
        msg = String()
        msg.data = json.dumps(obj, ensure_ascii=False)
        self.pub_raw.publish(msg)

    def _event(self, text, **extra):
        """把手柄操作推到 /arm/gamepad_event，界面日志页显示。"""
        obj = {"text": str(text)}
        obj.update(extra)
        msg = String()
        msg.data = json.dumps(obj, ensure_ascii=False)
        self.pub_event.publish(msg)

    def _fire(self, action):
        # 遥控不需要高控制频率：切电机加 180ms 冷却，避免摇杆/按键抖动连续跳台
        if action in ("nextMotor", "prevMotor"):
            now = time.monotonic()
            if now - self.last_switch < 0.18:
                return
            self.last_switch = now
        # 失能是比急停更低一层的安全动作：急停锁存中也必须允许执行。
        if self.estop and action not in ("estopToggle", "stopDisable"):
            print("[warn] 本地急停锁存中，忽略 %s" % action, flush=True)
            return
        if action == "estopToggle":
            self._set_estop(not self.estop, source="手柄")
        elif action == "stopDisable":
            self._stop_disable(source="手柄")
        elif action == "goDefault":
            # 与旧界面 goDefaultAllSeq 一致：按 ID 从高到低逐台下发，不能四台同时动。
            # 间隔放宽到 1 s（2026-11-12 用户要求），让操作者能看清“依次慢慢动”。
            # 执行中再次双击 Y 不能覆盖队列，否则前面几台会被取消，表现为“有的电机不动”。
            if self.home_queue:
                self._event("回默认位置执行中，忽略重复触发")
                print("[warn] 回默认位置执行中，忽略重复触发", flush=True)
                return
            order = sorted(self._ids(), reverse=True)
            self.home_queue = [(time.monotonic() + 1.0 * i, mid) for i, mid in enumerate(order)]
            self._event("回默认位置排队（%s，从高到低）" % order, action="home_queue")
            print("[info] 双击回默认：排队（从高到低）: %s" % order, flush=True)
        elif action == "nextMotor":
            self._cycle(1)
        elif action == "prevMotor":
            self._cycle(-1)

    def _jog(self, now):
        if self.estop or self.jog_map_bad:
            if self.jog_dir:
                self._stop_hold(self.jog_id)
                self.jog_dir = 0
                self.jog_id = None
            if self.jog_map_bad and self._jog_bad_logged != self.jog_map_bad:
                self._jog_bad_logged = self.jog_map_bad
                print("[error] 点动绑定不安全，已禁止点动：%s" % self.jog_map_bad, flush=True)
                self._event("点动绑定不安全，已禁止点动：" + self.jog_map_bad, action="jog_invalid")
            return
        if self.jog_locked:
            if not (self._pressed("jog:+") or self._pressed("jog:-")):
                self.jog_locked = False
                print("[info] 点动输入已回中，失能锁解除", flush=True)
            return
        wanted = 0
        if self._pressed("jog:+"):
            wanted = 1
        elif self._pressed("jog:-"):
            wanted = -1
        if wanted:
            # 手动点动接管回默认队列。但不能第一帧就取消：摇杆漂移/回中不到位
            # 会让“双击回默认”刚排队就被清掉，表现为偶尔完全不执行。
            if self.home_queue:
                if not self.jog_want_since:
                    self.jog_want_since = now
                elif now - self.jog_want_since >= 0.18:
                    self.home_queue = []
                    self._event("手动点动，已取消未下发的回默认位置")
                    self.jog_want_since = 0.0
        else:
            self.jog_want_since = 0.0
        if self.estop or wanted == 0 or self.selected is None:
            if self.jog_dir:
                self._stop_hold(self.jog_id)
                self._event("点动停止 #%s" % self.jog_id, motor_id=self.jog_id, action="jog_stop")
                ax = float(self.js.axes.get(1, 0.0))
                print("[info] 点动停止 #%s（axis1=%+.2f，stop-hold 重发）" % (self.jog_id, ax), flush=True)
                self.jog_dir = 0
                self.jog_id = None
            return
        if self.jog_dir != wanted or self.jog_id != self.selected:
            if self.jog_dir:
                self._stop_hold(self.jog_id)
            # 新点动开始前清掉该电机尚未发完的 stop-hold 重发；
            # 否则松手后 1 s 内再次推杆，会被上一轮的补发停止帧打断。
            self.stop_queue = [x for x in self.stop_queue if x[1] != self.selected]
            # 先补一帧停止保持恢复上力：controller 处于失能闩锁时第一条点动必被拒，
            # 界面日志会先冒一行红错误（用户 2026-11-12 报"第一次拨杆必报错"）。
            self._publish(self.selected, 3)
            self.jog_dir = wanted
            self.jog_id = self.selected
            self.jog_last = 0.0
            ax = float(self.js.axes.get(1, 0.0))
            self._event("点动 #%d %s" % (self.jog_id, "正转" if wanted > 0 else "反转"), motor_id=self.jog_id, action="jog")
            print("[info] 点动开始 #%d %s（axis1=%+.2f）" % (self.jog_id, "正转" if wanted > 0 else "反转", ax), flush=True)
        rate = float((self.map_cfg.get("jog") or {}).get("rateHz", 10) or 10)
        rate = max(5.0, min(50.0, rate))
        if now - self.jog_last >= 1.0 / rate:
            self.jog_last = now
            base = float((self.map_cfg.get("jog") or {}).get("baseDps", 10.0) or 10.0)
            speed = base * (float((self.map_cfg.get("jog") or {}).get("fastMul", 5)) if self._fast_pressed() else 1.0)
            self._publish(self.selected, 6, spd=wanted * speed)

    def _poll_pending_confirm(self, now):
        """掉电期间已经点过确认：等参与核对的电机全部上线、角度刷新后再真正核对。

        2026-11-12 实测：用户流程是「断电 → 点确认 → 上电」。确认到达时电机离线，
        拿掉电前的旧角度核对会把 E4 写错；但直接拒绝又让用户以为纠圈失效
        （物理 #2 在 93.76°、界面还显示 83.76°）。这里只在全部在线后放行一次。
        """
        if not (self._pending_confirm and self._rest_gate):
            return
        ids = self._pending_ids
        if (not ids or not all(self._online.get(i) for i in ids)
                or not all(i in self.deg for i in ids)):
            self._pending_ready_at = None
            return
        if self._pending_ready_at is None:
            self._pending_ready_at = now + 1.0   # 等一帧新角度，避开上电瞬间的空值/旧值
            return
        if now < self._pending_ready_at:
            return
        self._pending_confirm = False
        self._pending_ready_at = None
        print("[info] 电机已全部上线，执行掉电期间记下的上电位置确认", flush=True)
        self._event("电机已全部上线，开始核对圈数", action="rest_check")
        self._confirm_rest_gate()

    def _enter_rest_gate(self, reason):
        if self._rest_gate:
            return
        self._rest_gate = True
        self._gate_chord = 0.0
        self._set_estop(True, source=reason)
        self._write_ctl(restGate=True, restGateReason=reason)
        self._event("需确认上电位置：" + reason, action="rest_gate")
        print("[warn] 上电位置确认门：%s（摆好电机后按住 Back+Start 2 秒确认）" % reason, flush=True)

    def _confirm_rest_gate(self):
        """用户按 Back+Start 确认「已摆到上电位置」→ Jetson 本地核对并纠圈，不依赖界面。"""
        self._gate_chord = 0.0
        print("[info] 收到上电位置确认，开始本地核对圈数", flush=True)
        self._event("已确认上电位置，正在核对圈数", action="rest_check")
        self._fix_queue = []
        self._fix_done = []
        self._fix_fail = []
        self._ok_count = 0
        if not self.cli_get_reg.service_is_ready():
            # 刚重启时服务还没上线：别立刻判失败关门，1 s 后再试（最多 5 s）。
            self._pending_registry = True
            self._pending_registry_at = time.monotonic() + 5.0
            print("[info] registry 服务还没就绪，稍后自动重试核对", flush=True)
            return
        fut = self.cli_get_reg.call_async(GetRegistry.Request())
        fut.add_done_callback(self._on_rest_registry)

    def _on_rest_registry(self, fut):
        try:
            res = fut.result()
        except Exception as exc:  # noqa: BLE001
            self._finish_rest_confirm("读取电机档案失败：%s" % exc)
            return
        entries = list(getattr(res, "entries", []) or [])
        if not entries:
            self._finish_rest_confirm("控制器没有电机档案，跳过自动纠圈")
            return
        # 断电期间点确认（屏幕按钮/手柄/界面都拦不住）会拿掉电前的旧角度去核对，
        # 极可能把 E4 写错——正是 2026-11-12 之前 #2 从 190.29 变 201.04 那类事故。
        # 参与核对的电机没全部在线就只提示：不清门、不写档案，等上电后再确认。
        participants = [e for e in entries
                        if str(getattr(e, "proto", "")) != "V3"]
        offline = [int(getattr(e, "id")) for e in participants
                   if not self._online.get(int(getattr(e, "id")))]
        if offline:
            # 记下这次确认，等电机全部上线、角度刷新后再核对（见 _poll_pending_confirm）。
            self._pending_confirm = True
            self._pending_ids = [int(getattr(e, "id")) for e in participants]
            self._pending_ready_at = None
            msg = ("已记下确认：电机 #%s 不在线；等整臂全部上电后自动核对圈数（保持上电参考位不要动）"
                   % "、#".join(str(i) for i in offline))
            print("[info] %s" % msg, flush=True)
            self._event(msg, action="rest_check")
            return
        # 2026-11-12 20:19 实况（推翻我先前的错误判断）：用户就是按老界面流程，
        # 上电前把臂摆在上电参考位（#2 物理 93.76°），掉电丢 1 圈后显示 83.80°。
        # 这个显示值碰巧接近 defaultPosDeg(83.0)，但**物理位置在参考位**——用显示角
        # 去猜物理姿态正是丢圈要修的东西，不能拿来做「在默认位」的否决条件。
        # 那次核对（E4 200.05→210.01、显示回到 93.76）是正确的，别再拦。
        results = []
        for e in entries:
            if str(getattr(e, "proto", "")) == "V3":
                continue
            mid = int(e.id)
            disp = self.deg.get(mid)
            if disp is None:
                continue
            try:
                rc = rest_check(disp, e.e4_deg, e.rest_deg, e.turn_deg)
            except Exception as exc:  # noqa: BLE001
                print("[warn] #%d 核对异常: %s" % (mid, exc), flush=True)
                continue
            results.append((e, rc))
        if not results:
            self._finish_rest_confirm("核对未执行：没有可核对的电机角度")
            return
        bad = [(e, rc) for e, rc in results if rc.get("status") in ("not_integer", "bad_turn")]
        if bad:
            detail = "；".join("#%d 差 %.2f°（非整圈）" % (int(e.id), float(rc.get("short") or 0.0))
                              for e, rc in bad)
            self._finish_rest_confirm("整臂不在上电参考位，未做任何修正：" + detail)
            return
        self._ok_count = len([1 for _, rc in results if rc.get("status") == "ok"])
        fixes = [(e, rc) for e, rc in results if rc.get("status") == "fix"]
        if not self._ok_count and fixes:
            self._finish_rest_confirm("没有任何一台确认在参考位，拒绝自动纠圈")
            return
        if not fixes:
            self._finish_rest_confirm("核对完成：%d 台正常，无需纠圈；整臂保持锁定" % self._ok_count, passed=True)
            return
        self._fix_queue = list(fixes)
        print("[info] 需要纠圈 %d 台，开始写入" % len(fixes), flush=True)
        self._apply_next_fix()

    def _apply_next_fix(self):
        if not self._fix_queue:
            msg = "核对完成：%d 台正常、%d 台已纠圈" % (self._ok_count, len(self._fix_done))
            if self._fix_fail:
                msg += "；未成功：" + "、".join(self._fix_fail)
            self._finish_rest_confirm(msg, passed=not self._fix_fail)
            return
        e, rc = self._fix_queue.pop(0)
        old_e4 = float(e.e4_deg)          # 必须在改 entry 之前取，否则日志里新旧值相同
        e.e4_deg = float(rc["new_e4"])
        fut = self.cli_set_reg.call_async(SetRegistry.Request(entry=e))
        fut.add_done_callback(
            lambda f, ent=e, r=rc, old=old_e4: self._on_fix_applied(f, ent, r, old))

    def _on_fix_applied(self, fut, entry, rc, old_e4):
        mid = int(entry.id)
        try:
            res = fut.result()
            if getattr(res, "ok", False):
                self._fix_done.append(mid)
                # 2026-11-12 实测：这里原来读 rc["e4"]（rest_check 结果里没有这个键，
                # 实际字段是 new_e4），抛 KeyError 被下面 except 吞掉，于是 E4 已经
                # 写进控制器、日志却报「未成功：#2 'e4'」并把整臂保持锁定。
                print("[ok] #%d 已纠圈：E4 %.2f→%.2f（差 %.2f°，%d 圈）"
                      % (mid, old_e4, float(rc["new_e4"]),
                         float(rc["short"]), abs(int(rc.get("n") or 0))), flush=True)
            else:
                self._fix_fail.append("#%d %s" % (mid, getattr(res, "msg", "写入失败")))
        except Exception as exc:  # noqa: BLE001
            self._fix_fail.append("#%d %s" % (mid, exc))
        self._apply_next_fix()

    def _finish_rest_confirm(self, summary, passed=False):
        print("[info] " + summary, flush=True)
        # rest_ok 只表示“核对通过了”（界面据此收起确认门），**不再代表已解锁**：
        # 2026-11-12 用户要求确认/纠圈之后整臂继续锁定，必须由人再显式解锁一次。
        # 核对未通过时仍发 rest_fail，界面不会把门当成“已完成”。
        self._event(summary, action="rest_ok" if passed else "rest_fail")
        self._rest_gate = False
        self._gate_chord = 0.0
        self._pending_confirm = False
        self._pending_ready_at = None
        self._pending_registry = False
        self._write_ctl(restGate=False, restGateReason="")
        if self.estop:
            # 确认门开着的这段时间故意不给保持力矩（要人手掰臂）；门一关、整臂仍锁定时，
            # 必须重新施加停止保持，让“锁定”是真实的保持力矩而不是只显示在界面上。
            self._stop_all()
            print("[info] 确认门已关：整臂锁定中，已重新施加停止保持", flush=True)
        try:
            if self.cli_reset.service_is_ready():
                fut = self.cli_reset.call_async(SafetyReset.Request())
                fut.add_done_callback(lambda f: print(
                    "[info] SafetyReset：%s" % (getattr(f.result(), "msg", "") or "ok"), flush=True))
            else:
                print("[warn] /safety_reset 未就绪，整臂锁定请在界面点「复位整臂锁定」", flush=True)
        except Exception as exc:  # noqa: BLE001
            print("[warn] 调用 SafetyReset 失败: %s" % exc, flush=True)
        # 这里**不再自动解除本地急停**（以前 unlock=True 会 _set_estop(False)）。
        # 安全要求：确认/纠圈完成后整臂保持锁定，由人再点一次「解除锁定」或双击 Start。
        if passed:
            print("[info] 核对通过：整臂保持锁定，请解除锁定（界面「解除锁定」/ 手柄双击 Start）后再操作",
                  flush=True)
        else:
            print("[warn] 核对未通过：整臂保持锁定，摆正后可重新按住 Back+Start 确认", flush=True)


    def _tick(self):
        if self._watch is not None:
            if self._map_dirty:
                self._map_dirty = False
                self._reload_now()
            if self._ctl_dirty:
                self._ctl_dirty = False
                self._read_ctl(force=True)
        else:
            self._reload()
            self._read_ctl()
        # 放在手柄探测之前：拔掉手柄时 _tick 会提前 return，掉电期间的确认就永远等不到执行。
        self._poll_pending_confirm(time.monotonic())
        if self._pending_registry:
            if self.cli_get_reg.service_is_ready():
                self._pending_registry = False
                self._confirm_rest_gate()
            elif time.monotonic() > self._pending_registry_at:
                self._pending_registry = False
                self._finish_rest_confirm("核对未执行：registry 服务未就绪")
        if self.js.fd is None:
            # 拔掉时先停掉当前速度，再尝试重新打开；controller 另有 350ms 看门狗兜底。
            # 只在「刚拔掉」这一下锁存（边沿触发）。若每帧都锁，没手柄时就永远解不开锁，
            # 界面点「解除锁定」会被下一帧重新锁上。
            if self._pad_was:
                self._pad_was = False
                self._set_estop(True, source="手柄断开")
            self._announced = False     # 重新插上后再给一次连接提示
            if self.jog_dir and self.jog_id is not None:
                self._publish(self.jog_id, 3)
            self.jog_dir = 0
            self.jog_id = None
            now = time.monotonic()
            if now < self._js_next_try:
                return
            self._js_next_try = now + 2.0
            self.js.open()
            if self.js.fd is None:
                return
            self._pad_was = True
            self._set_estop(True, source="手柄连接")
        if self._rest_gate:
            now_g = time.monotonic()
            if self.js.buttons.get(6) and self.js.buttons.get(7):
                if not self._gate_chord:
                    self._gate_chord = now_g
                elif now_g - self._gate_chord >= 2.0:
                    self._confirm_rest_gate()
            else:
                self._gate_chord = 0.0
        if not self._announced and self.motor_ids:
            self._announce()
        evs = self.js.read(0.0)
        for kind, num, value in evs:
            self._raw(kind, num, value)
        if evs and os.environ.get("GAMEPAD_DEBUG"):
            print("[dbg] %s" % evs, flush=True)
        now = time.monotonic()
        # 本地急停优先；点动只允许一个方向，轴回中即停
        self.fast = self._pressed("fast")
        for action in ("estopToggle", "stopDisable", "goDefault"):
            if self._edge(action, now):
                self._edge_action(action, now)
        if not self.estop:
            for action in ("nextMotor", "prevMotor"):
                if self._edge(action, now):
                    self._edge_action(action, now)
            self._jog(now)
        else:
            self._jog(now)   # 里面会因 estop 停车
        # 回默认位置的排队
        due = [x for x in self.home_queue if x[0] <= now]
        if due:
            self.home_queue = [x for x in self.home_queue if x[0] > now]
            for _t, mid in due:
                # 同点动：先恢复上力再回默认，否则失能过的台这条位置命令会被拒
                self._publish(mid, 3)
                seq = self._publish(mid, 5)
                self.home_seq[seq] = mid
                # 下发后校验：电机偶尔收到位置帧却不动（2026-11-12 真机），1.2 s 后没动就重发一次
                self._home_check[mid] = {"start": self.deg.get(mid), "at": now + 1.2, "tries": 0}
                print("[info] 回默认下发 #%d（seq=%d）" % (mid, seq), flush=True)
        # 回默认是否真的动了：没动就补一帧停止保持 + 重发一次；再不动只报日志，不无限重试
        for mid in list(self._home_check):
            chk = self._home_check[mid]
            if now < chk["at"]:
                continue
            del self._home_check[mid]
            cur, start = self.deg.get(mid), chk.get("start")
            tgt = self._home_target.pop(mid, None)
            if cur is None:
                continue
            if tgt is not None and abs(cur - tgt) <= 0.6:
                continue                       # 已经在默认位置：不动是正常的
            if start is None:
                continue
            if abs(cur - start) >= 0.3:
                continue
            if chk["tries"] >= 1:
                self._event("回默认 #%s 重发后仍未动（保持在 %.1f°）" % (mid, cur), action="home_fail", motor_id=mid)
                print("[error] 回默认 #%d 重发后仍未动（保持在 %.2f°）" % (mid, cur), flush=True)
                continue
            self._publish(mid, 3)
            seq = self._publish(mid, 5)
            self.home_seq[seq] = mid
            print("[warn] 回默认 #%d 未动（%.2f°），已补停止保持并重发一次" % (mid, cur), flush=True)
        # 停止重发队列（速度模式丢 stop 的兜底，controller 还有 350ms 看门狗）
        due = [x for x in self.stop_queue if x[0] <= now]
        if due:
            self.stop_queue = [x for x in self.stop_queue if x[0] > now]
            for _t, mid in due:
                self._publish(mid, 3)

    def destroy_node(self):
        try:
            self._stop_all()
        except Exception:  # noqa: BLE001
            pass
        self.js.close()
        super().destroy_node()


def main():
    rclpy.init()
    node = GamepadNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            node.destroy_node()
        except Exception:  # noqa: BLE001
            pass
        try:
            rclpy.shutdown()
        except Exception:  # rclpy 可能已被信号处理先 shutdown，不要再抛
            pass


if __name__ == "__main__":
    main()
