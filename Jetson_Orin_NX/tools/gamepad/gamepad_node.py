#!/usr/bin/env python3
"""Jetson 侧手柄执行程序（标准库读 /dev/input/js0，ROS 2 发 JointCmd）。

为什么需要它：实时曲线界面跑在 Windows，浏览器 Gamepad API 只能看到插在 Windows 上的
接收器；接收器插在 Jetson 上时，浏览器根本看不到设备，必须由本程序直接读 /dev/input/js0。

边界：
- 只发 /arm/joint_cmd，不直接碰 CAN、不碰串口；限幅/在线/急停/看门狗仍由 arm_controller 负责。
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
import select
import struct
import sys
import time

import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy
from std_msgs.msg import String
from arm_interfaces.msg import JointCmd, MotorState

SCHEMA = "armgo2.input-map.v1"
STORE = os.path.expanduser("~/.config/armgo2/input-map.json")
DEV = "/dev/input/js0"

# Linux xpad: 0 A,1 B,2 X,3 Y,4 LB,5 RB,6 Back,7 Start,8 Guide,9 LS,10 RS
# 浏览器标准: 0 A,1 B,2 X,3 Y,4 LB,5 RB,6 LT,7 RT,8 Back,9 Start,10 LS,11 RS,12~15 dpad
BROWSER_BUTTON_TO_LINUX = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 5,
                           8: 6, 9: 7, 10: 9, 11: 10, 16: 8}
# Linux js: 0 LX,1 LY,2 LT,3 RX,4 RY,5 RT,6 dpadX,7 dpadY
BROWSER_AXIS_TO_LINUX = {0: 0, 1: 1, 2: 3, 3: 4, 4: 2, 5: 5}
LINUX_BUTTON_TO_BROWSER = {v: k for k, v in BROWSER_BUTTON_TO_LINUX.items()}
LINUX_AXIS_TO_BROWSER = {v: k for k, v in BROWSER_AXIS_TO_LINUX.items()}

DEFAULT_MAP = {
    "jog": {"stepDeg": 0.5, "rateHz": 30, "fastMul": 5},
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
        self.reload_at = time.monotonic()
        qos = QoSProfile(depth=100, reliability=ReliabilityPolicy.RELIABLE)
        self.pub = self.create_publisher(JointCmd, "/arm/joint_cmd", qos)
        self.pub_event = self.create_publisher(String, "/arm/gamepad_event", qos)
        self.pub_raw = self.create_publisher(String, "/arm/gamepad_raw", qos)
        self.create_subscription(MotorState, "/arm/motor_states", self._on_state, qos)
        self.create_timer(0.02, self._tick)
        print("[ok] gamepad_node 已启动：topic=/arm/joint_cmd，映射=%s" % STORE, flush=True)

    def _mtime(self):
        try:
            return os.path.getmtime(STORE)
        except OSError:
            return 0

    def _reload(self):
        now = time.monotonic()
        if now - self.reload_at < 1.0:
            return
        self.reload_at = now
        m = self._mtime()
        if m and m != self.map_mtime:
            self.map_mtime = m
            self.map_cfg = load_map()
            print("[info] 映射已重载: deadzone=%.2f" % self._deadzone(), flush=True)
            print("[ok] 映射文件已更新", flush=True)

    def _on_state(self, msg):
        mid = int(msg.motor_id)
        if mid not in self.motor_ids:
            self.motor_ids.append(mid)
            self.motor_ids.sort()
            print("[info] 发现电机 #%d，当前可选 %s" % (mid, self.motor_ids), flush=True)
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
            prev = bool(self.axis_down.get(action, False))
            # 回差：推过 dz 才算按下，退回 dz 的 60% 才算松开；避免摇杆在门槛附近抖成连发
            if v > dz:
                down = True
            elif v < dz * 0.6:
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
            if last and now - last <= 0.42:
                self.axis_prev[key] = 0.0
                self._fire(action)
            else:
                self.axis_prev[key] = now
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
        if self.estop and action != "estopToggle":
            print("[warn] 本地急停锁存中，忽略 %s" % action, flush=True)
            return
        if action == "estopToggle":
            self.home_queue = []
            self.estop = not self.estop
            if self.estop:
                self._stop_all()
                self._event("急停 ON（本地锁存，再按一次解除）")
                print("[warn] 本地急停：ON（再按一次解除）", flush=True)
            else:
                self._event("急停 OFF")
                print("[info] 本地急停：OFF", flush=True)
        elif action == "stopDisable":
            self.home_queue = []
            for mid in self._ids():
                self._publish(mid, 4)
            self._event("停止失能（全部 %s）" % self._ids())
            print("[warn] 停止失能：已下发 %s" % self._ids(), flush=True)
        elif action == "goDefault":
            # 与旧界面 goDefaultAllSeq 一致：按 ID 从高到低逐台下发，不能四台同时动。
            # 间隔放宽到 0.5 s，让操作者能看清“依次慢慢动”。
            # 执行中再次双击 Y 不能覆盖队列，否则前面几台会被取消，表现为“有的电机不动”。
            if self.home_queue:
                self._event("回默认位置执行中，忽略重复触发")
                print("[warn] 回默认位置执行中，忽略重复触发", flush=True)
                return
            order = sorted(self._ids(), reverse=True)
            self.home_queue = [(time.monotonic() + 0.5 * i, mid) for i, mid in enumerate(order)]
            self._event("回默认位置排队（%s，从高到低）" % order)
            print("[info] 回默认位置排队（从高到低）: %s" % order, flush=True)
        elif action == "nextMotor":
            self._cycle(1)
        elif action == "prevMotor":
            self._cycle(-1)

    def _jog(self, now):
        wanted = 0
        if self._pressed("jog:+"):
            wanted = 1
        elif self._pressed("jog:-"):
            wanted = -1
        if wanted:
            # 手动点动接管：取消尚未下发的回默认队列，避免“点动时又有电机往默认位置跑”。
            if self.home_queue:
                self.home_queue = []
                self._event("手动点动，已取消未下发的回默认位置")
        if self.estop or wanted == 0 or self.selected is None:
            if self.jog_dir:
                self._stop_hold(self.jog_id)
                self._event("点动停止 #%s" % self.jog_id, motor_id=self.jog_id, action="jog_stop")
                print("[info] 点动停止 #%s（stop-hold 重发）" % self.jog_id, flush=True)
                self.jog_dir = 0
                self.jog_id = None
            return
        if self.jog_dir != wanted or self.jog_id != self.selected:
            if self.jog_dir:
                self._stop_hold(self.jog_id)
            # 新点动开始前清掉该电机尚未发完的 stop-hold 重发；
            # 否则松手后 1 s 内再次推杆，会被上一轮的补发停止帧打断。
            self.stop_queue = [x for x in self.stop_queue if x[1] != self.selected]
            self.jog_dir = wanted
            self.jog_id = self.selected
            self.jog_last = 0.0
            self._event("点动 #%d %s" % (self.jog_id, "正转" if wanted > 0 else "反转"), motor_id=self.jog_id, action="jog")
        if now - self.jog_last >= 0.1:
            self.jog_last = now
            base = 5.0
            speed = base * (float((self.map_cfg.get("jog") or {}).get("fastMul", 5)) if self._pressed("fast") else 1.0)
            self._publish(self.selected, 6, spd=wanted * speed)

    def _tick(self):
        self._reload()
        if self.js.fd is None:
            # 拔掉时先停掉当前速度，再尝试重新打开；controller 另有 350ms 看门狗兜底。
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
                self._publish(mid, 5)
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
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
