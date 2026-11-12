#!/usr/bin/env python3
"""手柄离线反馈页（Jetson 屏，GTK3/cairo，独立进程）。

定位：**只做人机提示**，不参与控制。它只读两个文件——/dev/input/js0 与
~/.config/armgo2/input-map.json（界面同步下来的手柄映射），不连 ROS、不连网关、
不给 controller 发任何东西；手柄控制仍由 gamepad_node 负责，本页关掉也不影响操控。

行为：进程常驻。手柄插上（js0 可读）自动全屏显示；拔掉自动隐藏，等下次插上。
显示：手柄图形（摇杆偏向、按键高亮）、映射后的中文动作、最近几条操作、
急停/失能状态（读 gamepad-ctl.json，只读）。
"""
import json
import math
import os
import select
import struct
import time

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

DEV = "/dev/input/js0"
STORE = os.path.expanduser("~/.config/armgo2/input-map.json")
CTL_STORE = os.path.expanduser("~/.config/armgo2/gamepad-ctl.json")

JS_EVENT = struct.Struct("=IhBB")
JS_BUTTON, JS_AXIS = 0x01, 0x02

ACTION_LABEL = {
    "jog:+": "点动 +",
    "jog:-": "点动 −",
    "fast": "加速",
    "nextMotor": "下一台电机",
    "prevMotor": "上一台电机",
    "estopToggle": "急停 锁定 / 解除",
    "stopDisable": "停止（失能）",
    "goDefault": "回默认位置",
}
MODE_LABEL = {"click": "单击", "double": "双击"}

DEFAULT_MAP = {
    "gamepad": {"deadzone": 0.35},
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

BG_TOP = (0.043, 0.071, 0.125)
BG_BOT = (0.071, 0.102, 0.169)
INK = (0.88, 0.91, 0.96)
DIM = (0.47, 0.55, 0.66)
LINE = (0.18, 0.24, 0.34)
ACCENT = (0.22, 0.74, 0.97)
ACCENT2 = (0.13, 0.83, 0.60)
WARN = (0.97, 0.45, 0.32)
STICK_EDGE = (0.33, 0.41, 0.55)


def load_map():
    try:
        with open(STORE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data.get("map"), dict):
            return data
    except (OSError, ValueError):
        pass
    return DEFAULT_MAP


def load_ctl():
    try:
        with open(CTL_STORE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


class Joy:
    def __init__(self):
        self.fd = None
        self.axes = {}
        self.buttons = {}
        self._next_try = 0.0

    def try_open(self):
        now = time.monotonic()
        if now < self._next_try:
            return
        self._next_try = now + 0.8
        try:
            self.fd = os.open(DEV, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            self.fd = None
            return
        self.axes = {}
        self.buttons = {}

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.fd = None

    def poll(self):
        """返回事件列表；掉线返回 None。"""
        if self.fd is None:
            self.try_open()
            return [] if self.fd is None else None
        try:
            r, _, _ = select.select([self.fd], [], [], 0)
        except OSError:
            self.close()
            return None
        if not r:
            return []
        try:
            data = os.read(self.fd, 4096)
        except OSError:
            self.close()
            return None
        out = []
        for off in range(0, len(data) - 7, 8):
            _t, value, typ, num = JS_EVENT.unpack_from(data, off)
            if typ == JS_BUTTON:
                self.buttons[num] = bool(value)
                out.append(("button", num, value))
            elif typ == JS_AXIS:
                self.axes[num] = max(-1.0, min(1.0, value / 32767.0))
                out.append(("axis", num, value))
        return out


class Feedback:
    def __init__(self):
        cfg = load_map()
        self.map = cfg.get("map", {}).get("gamepad", {}) or {}
        self.triggers = cfg.get("triggers", {}) or {}
        self.deadzone = float(cfg.get("gamepad", {}).get("deadzone", 0.35))
        self.joy = Joy()
        self.action = ""
        self.action_hint = ""
        self.history = []
        self.last_press = {}
        self.estop = False
        self.stop_disable = False
        self._ctl_mtime = 0.0

        self.win = Gtk.Window()
        self.win.set_title("手柄反馈")
        self.win.set_decorated(False)
        self.win.set_app_paintable(True)
        self.win.modify_bg(Gtk.StateType.NORMAL, Gdk.Color(0, 0, 0))
        vis = self.win.get_screen().get_rgba_visual()
        if vis is not None:
            self.win.set_visual(vis)
        self.area = Gtk.DrawingArea()
        self.area.connect("draw", self.paint)
        self.win.add(self.area)
        self.win.connect("destroy", Gtk.main_quit)
        GLib.timeout_add(33, self.tick)

    # ---------- 状态 ----------
    def label(self, action):
        name = ACTION_LABEL.get(action, action)
        mode = MODE_LABEL.get(self.triggers.get(action, ""), "")
        return (mode + " · " if mode else "") + name

    def note(self, action, how):
        now = time.time()
        last = self.last_press.get(action, 0.0)
        self.last_press[action] = now
        text = self.label(action)
        if self.triggers.get(action) == "double" and now - last < 0.9:
            text = "双击 · " + ACTION_LABEL.get(action, action)
        self.action = text
        self.action_hint = how
        self.history.insert(0, (time.strftime("%H:%M:%S"), text))
        del self.history[6:]

    def on_events(self, evs):
        for kind, num, value in evs:
            if kind == "button" and value:
                for action, b in self.map.items():
                    if (b.get("type") == "button" and int(b.get("index", -1)) == num
                            and int(b.get("dir", 1)) == 1):
                        self.note(action, "按键")
            elif kind == "axis":
                v = self.joy.axes.get(num, 0.0)
                for action, b in self.map.items():
                    if b.get("type") != "axis" or int(b.get("index", -1)) != num:
                        continue
                    d = int(b.get("dir", 1))
                    if abs(v) <= self.deadzone:
                        continue
                    if action.startswith("jog") or action in ("nextMotor", "prevMotor"):
                        if v * d > 0:
                            self.note(action, "摇杆")
                    elif abs(v) > 0.5 and v * d > 0:
                        self.note(action, "摇杆")

    def refresh_ctl(self):
        try:
            m = os.path.getmtime(CTL_STORE)
        except OSError:
            return
        if m == self._ctl_mtime:
            return
        self._ctl_mtime = m
        ctl = load_ctl()
        self.estop = bool(ctl.get("estop"))
        self.stop_disable = bool(ctl.get("stopDisable"))

    def tick(self):
        if self.joy.fd is None:
            self.joy.try_open()
        if self.joy.fd is not None:
            evs = self.joy.poll()
            if evs is None:
                self.joy.close()
            elif evs:
                self.on_events(evs)
        want = self.joy.fd is not None
        if want and not self.win.get_visible():
            self.fit_workarea()
            self.win.show_all()
            self.win.present()
        elif not want and self.win.get_visible():
            self.win.hide()
        self.refresh_ctl()
        self.area.queue_draw()
        return True

    def fit_workarea(self):
        """铺满工作区（不盖任务栏/顶栏），这样随时能点终端或切桌面。"""
        try:
            screen = self.win.get_screen()
            monitor = screen.get_primary_monitor()
            area = screen.get_monitor_workarea(monitor)
            self.win.move(area.x, area.y)
            self.win.resize(area.width, area.height)
        except Exception:
            self.win.resize(800, 450)

    # ---------- 绘图工具 ----------
    @staticmethod
    def rr(cr, x, y, w, h, r):
        cr.new_sub_path()
        cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
        cr.arc(x + w - r, y + r, r, 1.5 * math.pi, 2 * math.pi)
        cr.arc(x + w - r, y + h - r, r, 0, 0.5 * math.pi)
        cr.arc(x + r, y + h - r, r, 0.5 * math.pi, math.pi)
        cr.close_path()

    def text(self, cr, x, y, s, size, color=INK, bold=False, align="left"):
        cr.select_font_face("Noto Sans CJK SC", cairo.FONT_SLANT_NORMAL,
                            cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(size)
        ext = cr.text_extents(s)
        if align == "center":
            x -= ext.width / 2
        elif align == "right":
            x -= ext.width
        cr.set_source_rgb(*color)
        cr.move_to(x, y)
        cr.show_text(s)
        return ext

    def fit_size(self, cr, s, max_w, start, low=14):
        size = start
        while size > low:
            cr.set_font_size(size)
            if cr.text_extents(s).width <= max_w:
                break
            size -= 2
        return size

    # ---------- 绘制 ----------
    def paint(self, widget, cr):
        w = widget.get_allocated_width()
        h = widget.get_allocated_height()
        g = cairo.LinearGradient(0, 0, 0, h)
        g.add_color_stop_rgb(0, *BG_TOP)
        g.add_color_stop_rgb(1, *BG_BOT)
        cr.set_source(g)
        cr.rectangle(0, 0, w, h)
        cr.fill()

        self.paint_header(cr, w, h)
        self.paint_pad(cr, 0.02 * w, 0.15 * h, 0.58 * w, 0.82 * h)
        self.paint_card(cr, 0.62 * w, 0.15 * h, 0.36 * w, 0.36 * h)
        self.paint_history(cr, 0.62 * w, 0.56 * h, 0.36 * w, 0.40 * h)
        return False

    def paint_header(self, cr, w, h):
        self.text(cr, 0.025 * w, 0.075 * h, "手柄 · 离线反馈", 0.055 * h, INK, True)
        self.text(cr, 0.025 * w, 0.125 * h,
                  "独立提示程序：只读手柄与映射，不参与控制", 0.028 * h, DIM)
        live = self.joy.fd is not None
        word = "手柄已连接" if live else "等待手柄…"
        size = 0.040 * h
        cr.set_font_size(size)
        tw = cr.text_extents(word).width
        tx = w - 0.03 * w
        cy = 0.062 * h
        self.text(cr, tx, cy + 0.016 * h, word, size, INK, True, "right")
        cr.set_source_rgb(*(ACCENT2 if live else WARN))
        cr.arc(tx - tw - 0.018 * w, cy, 0.013 * h, 0, 2 * math.pi)
        cr.fill()
        if self.estop:
            csize = 0.026 * h
            cw = cr.text_extents("急停 已锁存").width + csize * 1.2
            cr.set_font_size(csize)
            cw = cr.text_extents("急停 已锁存").width + csize * 1.2
            self.chip(cr, tx - cw, 0.135 * h, "急停 已锁存", WARN, csize)

    def chip(self, cr, x, y, s, color, size):
        cr.set_font_size(size)
        tw = cr.text_extents(s).width
        self.rr(cr, x, y - size * 1.1, tw + size * 1.2, size * 1.7, size * 0.45)
        cr.set_source_rgba(*color, 0.16)
        cr.fill()
        cr.set_source_rgb(*color)
        cr.set_line_width(1.2)
        self.rr(cr, x, y - size * 1.1, tw + size * 1.2, size * 1.7, size * 0.45)
        cr.stroke()
        self.text(cr, x + size * 0.6, y + size * 0.15, s, size, color, True)

    def paint_pad(self, cr, px, py, pw, ph):
        bx, by, bw, bh = px, py + 0.03 * ph, pw, ph - 0.03 * ph
        self.rr(cr, bx, by, bw, bh, min(bw, bh) * 0.16)
        cr.set_source_rgb(0.106, 0.141, 0.212)
        cr.fill_preserve()
        cr.set_source_rgb(0.184, 0.239, 0.333)
        cr.set_line_width(2.2)
        cr.stroke()

        lt = max(0.0, self.joy.axes.get(2, -1.0))
        rt = max(0.0, self.joy.axes.get(5, -1.0))
        tw, th = bw * 0.24, bh * 0.055
        self.trigger(cr, bx + bw * 0.05, by + bh * 0.05, tw, th, lt, "LT")
        self.trigger(cr, bx + bw * 0.71, by + bh * 0.05, tw, th, rt, "RT")
        self.small_pill(cr, bx + bw * 0.05, by + bh * 0.13, bw * 0.24, bh * 0.05,
                        "LB", self.joy.buttons.get(4))
        self.small_pill(cr, bx + bw * 0.71, by + bh * 0.13, bw * 0.24, bh * 0.05,
                        "RB", self.joy.buttons.get(5))

        r = min(bw, bh) * 0.115
        self.stick(cr, bx + bw * 0.21, by + bh * 0.42, r,
                   self.joy.axes.get(0, 0.0), self.joy.axes.get(1, 0.0),
                   self.joy.buttons.get(9), "L3")
        self.dpad(cr, bx + bw * 0.30, by + bh * 0.75, min(bw, bh) * 0.045,
                  self.joy.axes.get(6, 0.0), self.joy.axes.get(7, 0.0), bw)
        self.abxy(cr, bx + bw * 0.63, by + bh * 0.40, min(bw, bh) * 0.058)
        self.stick(cr, bx + bw * 0.82, by + bh * 0.72, r,
                   self.joy.axes.get(3, 0.0), self.joy.axes.get(4, 0.0),
                   self.joy.buttons.get(10), "R3")
        self.small_pill(cr, bx + bw * 0.37, by + bh * 0.42, bw * 0.08, bh * 0.05,
                        "Back", self.joy.buttons.get(6))
        self.small_pill(cr, bx + bw * 0.47, by + bh * 0.42, bw * 0.08, bh * 0.05,
                        "Start", self.joy.buttons.get(7))

    def trigger(self, cr, x, y, w, h, value, label):
        self.rr(cr, x, y, w, h, h * 0.35)
        cr.set_source_rgb(0.13, 0.17, 0.25)
        cr.fill()
        if value > 0.02:
            self.rr(cr, x, y, w * min(1.0, value), h, h * 0.35)
            cr.set_source_rgba(*ACCENT, 0.9)
            cr.fill()
        self.rr(cr, x, y, w, h, h * 0.35)
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.2)
        cr.stroke()
        self.text(cr, x + w / 2, y + h * 0.78, label, h * 0.62, INK, True, "center")

    def small_pill(self, cr, x, y, w, h, label, active):
        self.rr(cr, x, y, w, h, h * 0.4)
        if active:
            cr.set_source_rgba(*ACCENT, 0.55)
        else:
            cr.set_source_rgb(0.13, 0.17, 0.25)
        cr.fill()
        self.rr(cr, x, y, w, h, h * 0.4)
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.1)
        cr.stroke()
        self.text(cr, x + w / 2, y + h * 0.75, label, h * 0.55,
                  INK if active else DIM, active, "center")

    def stick(self, cr, x, y, r, ax, ay, pressed, label):
        if pressed:
            cr.set_source_rgba(*ACCENT, 0.20)
            cr.arc(x, y, r * 1.22, 0, 2 * math.pi)
            cr.fill()
        cr.set_source_rgb(0.10, 0.13, 0.19)
        cr.arc(x, y, r, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgb(*STICK_EDGE)
        cr.set_line_width(1.8)
        cr.arc(x, y, r, 0, 2 * math.pi)
        cr.stroke()
        kx, ky = x + ax * r * 0.60, y + ay * r * 0.60
        cr.set_source_rgb(0.16, 0.21, 0.30)
        cr.arc(kx, ky, r * 0.42, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgb(*STICK_EDGE)
        cr.set_line_width(1.5)
        cr.arc(kx, ky, r * 0.42, 0, 2 * math.pi)
        cr.stroke()
        self.text(cr, x, y + r * 1.55, label, r * 0.42, DIM, False, "center")

    def dpad(self, cr, x, y, s, dx, dy, bw):
        self.key(cr, x - s * 0.5, y - s * 1.6, s, dy < -0.5)
        self.key(cr, x - s * 0.5, y + s * 0.6, s, dy > 0.5)
        self.key(cr, x - s * 1.6, y - s * 0.5, s, dx < -0.5)
        self.key(cr, x + s * 0.6, y - s * 0.5, s, dx > 0.5)
        self.text(cr, x, y + s * 2.8, "十字键", s * 0.62, DIM, False, "center")

    def key(self, cr, x, y, s, on):
        cr.rectangle(x, y, s, s)
        if on:
            cr.set_source_rgba(*ACCENT, 0.6)
        else:
            cr.set_source_rgb(0.13, 0.17, 0.25)
        cr.fill()
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.1)
        cr.rectangle(x, y, s, s)
        cr.stroke()

    def abxy(self, cr, x, y, r):
        colors = {"Y": (0.85, 0.72, 0.20), "B": (0.90, 0.35, 0.30),
                  "A": (0.30, 0.78, 0.42), "X": (0.32, 0.58, 0.95)}
        spots = {"Y": (x, y - r * 1.5), "B": (x + r * 1.5, y),
                 "A": (x, y + r * 1.5), "X": (x - r * 1.5, y)}
        names = {"Y": 3, "B": 1, "A": 0, "X": 2}
        for name, (cx, cy) in spots.items():
            on = bool(self.joy.buttons.get(names[name]))
            cr.set_source_rgb(0.12, 0.16, 0.23)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.fill()
            if on:
                cr.set_source_rgba(*colors[name], 0.8)
                cr.arc(cx, cy, r * 0.84, 0, 2 * math.pi)
                cr.fill()
            cr.set_source_rgba(*colors[name], 0.95)
            cr.set_line_width(2)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.stroke()
            self.text(cr, cx, cy + r * 0.35, name, r * 0.95,
                      (0.05, 0.07, 0.10) if on else colors[name], True, "center")

    def paint_card(self, cr, x, y, w, h):
        self.rr(cr, x, y, w, h, 14)
        cr.set_source_rgba(0.07, 0.10, 0.16, 0.94)
        cr.fill_preserve()
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.5)
        cr.stroke()

        self.text(cr, x + 18, y + 26, "当前动作", 15, DIM)
        live = self.joy.fd is not None
        main = self.action or ("等待操作…" if live else "未连接手柄")
        size = self.fit_size(cr, main, w - 36, min(40, h * 0.30))
        self.text(cr, x + 18, y + 26 + size * 1.25, main, size, ACCENT, True)
        if self.action_hint:
            self.text(cr, x + 18, y + 26 + size * 1.25 + 24,
                      "触发方式：" + self.action_hint, 15, DIM)

        cy = y + h - 24
        self.chip(cr, x + 18, cy, "急停锁存" if self.estop else "急停未锁存",
                  WARN if self.estop else ACCENT2, 13)
        if self.stop_disable:
            self.chip(cr, x + 120, cy, "已停止（失能）", WARN, 13)

    def paint_history(self, cr, x, y, w, h):
        self.text(cr, x + 6, y + 8, "最近操作", 15, DIM)
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1)
        cr.move_to(x + 6, y + 18)
        cr.line_to(x + w - 6, y + 18)
        cr.stroke()
        yy = y + 44
        for (ts, label) in self.history[:5]:
            self.text(cr, x + 6, yy, ts, 13, DIM)
            size = self.fit_size(cr, label, w - 78, 17, 12)
            self.text(cr, x + 68, yy, label, size, INK)
            yy += 28
        if not self.history:
            self.text(cr, x + 6, yy, "还没有操作记录", 15, DIM)


def main():
    app = Feedback()
    app.win.set_default_size(800, 480)
    app.joy.try_open()
    app.win.show_all()
    if app.joy.fd is None:
        app.win.hide()
    else:
        app.fit_workarea()
    Gtk.main()


if __name__ == "__main__":
    main()
