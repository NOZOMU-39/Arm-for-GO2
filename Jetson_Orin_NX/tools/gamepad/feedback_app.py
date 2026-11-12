#!/usr/bin/env python3
"""手柄离线反馈页（Jetson 屏，GTK3/cairo）。

独立进程：只读 /dev/input/js0、手柄映射与 gamepad-ctl.json，不连 ROS/网关、不发命令。
手柄插上铺满工作区（留顶栏），拔掉隐藏，重插显示。
映射文件的 index 是浏览器布局，读到的 js 事件是 Linux 布局，按 B2L_* 换算后匹配。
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

from filewatch import DirWatch, UdevWatch

DEV = "/dev/input/js0"
STORE = os.path.expanduser("~/.config/armgo2/input-map.json")
CTL_STORE = os.path.expanduser("~/.config/armgo2/gamepad-ctl.json")

JS_EVENT = struct.Struct("=IhBB")
JS_BUTTON, JS_AXIS = 0x01, 0x02

B2L_BUTTON = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 8: 6, 9: 7, 10: 9, 11: 10, 16: 8}
B2L_AXIS = {0: 0, 1: 1, 2: 3, 3: 4, 4: 2, 5: 5, 6: 6, 7: 7}

LABEL = {
    "jog:+": "点动 +",
    "jog:-": "点动 −",
    "fast": "加速",
    "nextMotor": "下一台电机",
    "prevMotor": "上一台电机",
    "estopToggle": "急停 锁定 / 解除",
    "stopDisable": "停止（失能）",
    "goDefault": "回默认位置",
}

DEFAULT_MAP = {
    "gamepad": {"deadzone": 0.35},
    "triggers": {"nextMotor": "click", "prevMotor": "click",
                 "estopToggle": "double", "stopDisable": "double", "goDefault": "click"},
    "map": {"gamepad": {
        "jog:+": {"type": "axis", "index": 1, "dir": -1},
        "jog:-": {"type": "axis", "index": 1, "dir": 1},
        "fast": {"type": "axis", "index": 4, "dir": 1},
        "nextMotor": {"type": "axis", "index": 0, "dir": 1},
        "prevMotor": {"type": "axis", "index": 0, "dir": -1},
        "estopToggle": {"type": "button", "index": 9, "dir": 1},
        "stopDisable": {"type": "button", "index": 8, "dir": 1},
        "goDefault": {"type": "button", "index": 3, "dir": 1},
    }},
}

BG_TOP = (0.043, 0.071, 0.125)
BG_BOT = (0.071, 0.102, 0.169)
TEXT = (0.92, 0.94, 0.97)
DIM = (0.55, 0.63, 0.73)
LINE = (0.19, 0.25, 0.35)
PANEL = (0.075, 0.106, 0.165)
ACCENT = (0.25, 0.72, 0.96)
CYAN = (0.45, 0.86, 1.0)
GOOD = (0.20, 0.78, 0.52)
WARN = (0.95, 0.42, 0.34)
ORANGE = (1.00, 0.62, 0.20)
BTN = {"Y": (0.95, 0.80, 0.28), "B": (0.93, 0.36, 0.31),
       "A": (0.35, 0.82, 0.45), "X": (0.38, 0.62, 0.97)}


def load_json(path, fallback):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return fallback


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

    def open_now(self):
        """不带节流地尝试打开（插拔事件后重试用；udev 事件可能早于 /dev 节点就绪）。"""
        try:
            self.fd = os.open(DEV, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            self.fd = None
            return False
        self.axes = {}
        self.buttons = {}
        return True

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.fd = None

    def poll(self):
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
        self._map_mtime = 0.0
        self.apply_map(load_json(STORE, DEFAULT_MAP))
        try:
            self._map_mtime = os.path.getmtime(STORE)
        except OSError:
            pass
        self.joy = Joy()
        self.action = ""
        self.hint = ""
        self.history = []
        self.last_press = {}
        self.axis_on = {}
        self.estop = False
        self.stop_disable = False
        self.rest_gate = False
        self.gate_reason = ""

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
        self.area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.area.connect("button-press-event", self.on_click)
        self._gate_btn = (0, 0, 0, 0)
        self.win.add(self.area)
        self.win.connect("destroy", Gtk.main_quit)
        self.win.set_default_size(800, 450)
        self._mon = None
        self._reload_pending = False
        self._io_id = None
        self._devwatch = None
        self._show_timer = None
        self._hide_timer = None
        self._dev_present = os.path.exists(DEV)
        self._watch_map()
        self._watch_device()
        # 启动先读一次控制状态：手柄刚连上时页面就是锁定的，就必须直接显示「锁定中」，
        # 不能等下一次文件事件才对齐（此前这里是空白状态，要切两次才正常）。
        self.refresh_ctl()
        self._attach_js()

    # ---- 映射 ----
    def _watch_map(self):
        try:
            self._mon = DirWatch(os.path.dirname(STORE),
                                 {os.path.basename(STORE), os.path.basename(CTL_STORE)},
                                 self._on_file).start()
        except Exception as exc:  # noqa: BLE001
            self._mon = None
            print("[map] 目录监视不可用，退回 mtime 轮询：%s" % exc, flush=True)

    def _on_file(self, name):
        GLib.idle_add(self._on_file_idle, name)

    def _on_file_idle(self, name):
        if name == os.path.basename(STORE):
            if not self._reload_pending:
                self._reload_pending = True
                GLib.timeout_add(80, self._do_reload)
        else:
            self.refresh_ctl()
        return False

    def _do_reload(self):
        self._reload_pending = False
        self.apply_map(load_json(STORE, DEFAULT_MAP))
        print("[map] 映射已重新载入", flush=True)
        self.area.queue_draw()
        return False

    def apply_map(self, cfg):
        cfg = cfg or DEFAULT_MAP
        self.map = cfg.get("map", {}).get("gamepad", {}) or {}
        self.triggers = cfg.get("triggers", {}) or {}
        try:
            self.deadzone = float(cfg.get("gamepad", {}).get("deadzone", 0.35))
        except (TypeError, ValueError):
            self.deadzone = 0.35
        self.axis_bind = {}
        self.button_bind = {}
        for act, b in self.map.items():
            if not isinstance(b, dict):
                continue
            try:
                idx, d = int(b.get("index", -1)), int(b.get("dir", 1))
            except (TypeError, ValueError):
                continue
            if b.get("type") == "axis" and idx in B2L_AXIS:
                self.axis_bind.setdefault(B2L_AXIS[idx], []).append((act, d))
            elif b.get("type") == "button" and idx in B2L_BUTTON:
                self.button_bind.setdefault(B2L_BUTTON[idx], []).append((act, d))
        self.axis_on = {}

    def refresh_map(self):
        try:
            m = os.path.getmtime(STORE)
        except OSError:
            return
        if m == self._map_mtime:
            return
        self._map_mtime = m
        self.apply_map(load_json(STORE, DEFAULT_MAP))
        print("[map] 映射已重新载入", flush=True)

    # ---- 状态 ----
    def note(self, act, hint):
        now = time.time()
        last = self.last_press.get(act, 0.0)
        self.last_press[act] = now
        name = LABEL.get(act, act)
        if self.triggers.get(act) == "double":
            name += " · 已触发" if now - last < 0.9 else " · 需双击"
        self.action = name
        self.hint = hint
        self.history.insert(0, (time.strftime("%H:%M:%S"), name))
        del self.history[6:]

    def on_events(self, evs):
        for kind, num, value in evs:
            if kind == "button" and value:
                for act, d in self.button_bind.get(num, ()):
                    if d == 1:
                        self.note(act, "按键")
            elif kind == "axis":
                v = self.joy.axes.get(num, 0.0)
                for act, d in self.axis_bind.get(num, ()):
                    key = (num, act)
                    on = abs(v) > self.deadzone and v * d > 0
                    if act not in ("jog:+", "jog:-", "nextMotor", "prevMotor"):
                        on = on and abs(v) > 0.5
                    if on and not self.axis_on.get(key):
                        self.axis_on[key] = True
                        self.note(act, "扳机" if num in (2, 5) else "摇杆")
                    elif not on:
                        self.axis_on[key] = False

    def refresh_ctl(self):
        # 触发源是 filewatch.DirWatch（inotify，内核推送），不是定时器；这里只做取值比较，
        # 值没变就不重画。以前这里先 getmtime 判一次 mtime，那是为轮询兜底设计的，
        # 事件驱动下多余（而且用户明确反对在配置路径上用 getmtime 轮询），已去掉。
        ctl = load_json(CTL_STORE, {})
        before = (self.estop, self.stop_disable, self.rest_gate, self.gate_reason)
        self.estop = bool(ctl.get("estop"))
        self.stop_disable = bool(ctl.get("stopDisable"))
        self.rest_gate = bool(ctl.get("restGate"))
        self.gate_reason = str(ctl.get("restGateReason") or "")
        if (self.estop, self.stop_disable, self.rest_gate, self.gate_reason) != before:
            # 屏幕以前只有“手柄来输入”时才重画：掉电、确认这类没人碰手柄的时刻，
            # 页面会一直停在旧画面（2026-11-12 实测：断电后要拨一下摇杆才弹提示，
            # Back+Start 确认后也得再按一下才消）。控制状态一变就主动重画一次。
            area = getattr(self, "area", None)
            if area is not None:
                area.queue_draw()

    # ---- 设备 ----
    def _watch_device(self):
        """手柄插拔用内核 uevent（netlink）听 js0，不再每帧猜测。"""
        try:
            self._devwatch = UdevWatch({"js0"}, self._on_dev_event).start()
            print("[dev] uevent 监视已启动（js0 插拔）", flush=True)
        except Exception as exc:  # noqa: BLE001
            self._devwatch = None
            print("[dev] 设备目录监视不可用，退回 1 s 重试：%s" % exc, flush=True)
            GLib.timeout_add(1000, self._retry_js)
        if self._mon is None:
            GLib.timeout_add(1000, self._retry_cfg)

    def _on_dev_event(self, action, name):
        GLib.idle_add(self._apply_dev, action)

    def _apply_dev(self, action):
        print("[dev] %s js0" % action, flush=True)
        if action == "add":
            self._dev_present = True
            if self._hide_timer is not None:
                GLib.source_remove(self._hide_timer)
                self._hide_timer = None
            if not self.win.get_visible() and self._show_timer is None:
                self._show_timer = GLib.timeout_add(200, self._delayed_attach)
        else:
            self._dev_present = False
            if self._show_timer is not None:
                GLib.source_remove(self._show_timer)
                self._show_timer = None
            self._schedule_hide()
        return False

    def _schedule_hide(self):
        """拔掉后 1 s 内没有重新出现就关窗；这 1 s 用来吸收 udev 连发事件。
        用户要求：断开 1 s 内关闭、插上 1 s 内打开。"""
        if self._hide_timer is None:
            print("[dev] 1 s 后无设备则隐藏", flush=True)
            self._hide_timer = GLib.timeout_add(1000, self._delayed_hide)

    def _delayed_hide(self):
        self._hide_timer = None
        if not self._dev_present:
            self._detach_js()
        return False

    def _delayed_attach(self):
        self._show_timer = None
        self._attach_js()
        return False

    def _detach_js(self):
        print("[dev] hide %s" % time.strftime("%H:%M:%S"), flush=True)
        self.joy.close()
        if self._io_id is not None:
            GLib.source_remove(self._io_id)
            self._io_id = None
        if self.win.get_visible():
            self.win.hide()

    def _retry_js(self):
        self._attach_js()
        return True

    def _retry_attach(self, tries):
        self._attach_js(tries)
        return False

    def _retry_cfg(self):
        self.refresh_map()
        self.refresh_ctl()
        return True

    def _attach_js(self, tries=0):
        if not self._dev_present:
            return
        if self.joy.fd is None:
            self.joy.open_now()
        if self.joy.fd is None:
            # udev 的 add 事件可能早于 /dev/input/js0 节点就绪：有界重试，不轮询
            if tries < 10:
                GLib.timeout_add(120, self._retry_attach, tries + 1)
            else:
                print("[dev] 打不开 %s，已停止重试" % DEV, flush=True)
            if self.win.get_visible():
                self.win.hide()
            return
        print("[dev] js0 已打开", flush=True)
        if self._io_id is None:
            self._io_id = GLib.io_add_watch(
                self.joy.fd, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self._on_js)
        if not self.win.get_visible():
            print("[dev] show %s" % time.strftime("%H:%M:%S"), flush=True)
            self.refresh_ctl()
            self.fit_workarea()
            self.win.show_all()
            self.area.queue_draw()

    def _on_js(self, fd, cond):
        evs = self.joy.poll()
        if evs is None:
            self.joy.close()
            if self._io_id is not None:
                GLib.source_remove(self._io_id)
                self._io_id = None
            self._schedule_hide()
            return False
        if evs:
            self.on_events(evs)
            self.area.queue_draw()
        return True

    def fit_workarea(self):
        try:
            screen = self.win.get_screen()
            area = screen.get_monitor_workarea(screen.get_primary_monitor())
            self.win.move(area.x, area.y)
            self.win.resize(area.width, area.height)
        except Exception:
            self.win.resize(800, 450)

    # ---- 绘图 ----
    @staticmethod
    def rr(cr, x, y, w, h, r):
        cr.new_sub_path()
        cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
        cr.arc(x + w - r, y + r, r, 1.5 * math.pi, 2 * math.pi)
        cr.arc(x + w - r, y + h - r, r, 0, 0.5 * math.pi)
        cr.arc(x + r, y + h - r, r, 0.5 * math.pi, math.pi)
        cr.close_path()

    def text(self, cr, x, y, s, size, color=TEXT, bold=False, align="left"):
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

    def fit(self, cr, s, max_w, start, low=10):
        size = start
        while size > low:
            cr.set_font_size(size)
            if cr.text_extents(s).width <= max_w:
                break
            size -= 1
        return size

    def on_click(self, widget, ev):
        if not self.rest_gate or ev.button != 1:
            return False
        x, y, w, h = self._gate_btn
        if not (x <= ev.x <= x + w and y <= ev.y <= y + h):
            return True   # 弹窗开着时吞掉其它点击，避免误触
        try:
            ctl = load_json(CTL_STORE, {})
            if not isinstance(ctl, dict):
                ctl = {}
            ctl["restConfirm"] = str(time.time_ns())
            ctl["restConfirmBy"] = "jetson-screen"
            tmp = CTL_STORE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(ctl, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, CTL_STORE)
            print("[info] 屏幕已确认上电位置，等待本地核对", flush=True)
        except Exception as exc:  # noqa: BLE001
            print("[warn] 写确认请求失败: %s" % exc, flush=True)
        return True

    def paint(self, widget, cr):
        w = widget.get_allocated_width()
        h = widget.get_allocated_height()
        g = cairo.LinearGradient(0, 0, 0, h)
        g.add_color_stop_rgb(0, *BG_TOP)
        g.add_color_stop_rgb(1, *BG_BOT)
        cr.set_source(g)
        cr.rectangle(0, 0, w, h)
        cr.fill()

        m = 20
        ext = self.text(cr, m, m + 18, "手柄 · 离线反馈", 20, TEXT, True)
        self.text(cr, m + ext.width + 16, m + 18, "独立提示程序：只读手柄与映射，不参与控制", 11, DIM)
        live = self.joy.fd is not None
        word = "手柄已连接" if live else "等待手柄…"
        cr.set_font_size(13)
        tw = cr.text_extents(word).width
        self.text(cr, w - m, m + 18, word, 13, TEXT, False, "right")
        cr.set_source_rgb(*(GOOD if live else WARN))
        cr.arc(w - m - tw - 12, m + 13, 4, 0, 2 * math.pi)
        cr.fill()

        top = m + 34
        left_w = (w - 2 * m) * 0.58
        self.paint_pad(cr, m, top, left_w, h - top - m)
        rx = m + left_w + 16
        rw = w - rx - m
        self.paint_lock(cr, rx, top, rw, 54)
        card_y = top + 54 + 12
        self.paint_card(cr, rx, card_y, rw, 112)
        self.paint_history(cr, rx, card_y + 112 + 14, rw, h - card_y - 126 - m)
        if self.rest_gate:
            # 掉电强制绑定：确认门改成盖在页面之上的居中弹窗。以前是左下角一条
            # 小红条，位置偏、字小、容易被忽略（用户 2026-11-12 要求改成居中弹窗）。
            self.paint_gate_modal(cr, w, h)
        return False

    def paint_gate_modal(self, cr, w, h):
        """确认门弹窗：半透明遮罩 + 居中卡片 + 居中按钮。"""
        cr.set_source_rgba(0.015, 0.030, 0.060, 0.66)
        cr.rectangle(0, 0, w, h)
        cr.fill()
        cw = min(w - 100, 560)
        ch = 200
        cx = (w - cw) / 2.0
        cy = (h - ch) / 2.0
        self.rr(cr, cx, cy, cw, ch, 16)
        cr.set_source_rgb(0.070, 0.100, 0.155)
        cr.fill_preserve()
        cr.set_source_rgba(*WARN, 0.90)
        cr.set_line_width(1.6)
        cr.stroke()

        cr.set_source_rgba(*WARN, 1.0)
        cr.arc(cx + 26, cy + 30, 5, 0, 2 * math.pi)
        cr.fill()
        self.text(cr, cx + 42, cy + 37, "掉电：请先确认上电位置", 19, TEXT, True)
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.0)
        cr.move_to(cx + 24, cy + 56)
        cr.line_to(cx + cw - 24, cy + 56)
        cr.stroke()

        yy = cy + 84
        for line in ("掉电后电机会丢圈，界面显示的角度可能与真实姿态差整圈。",
                     "请先把各轴摆到上次记录的上电位置（记录上电位置时的那套姿态）。"):
            size = self.fit(cr, line, cw - 52, 13, 11)
            self.text(cr, cx + 26, yy, line, size, TEXT)
            yy += 25

        # 底部一行同时给出两种确认方式：手柄按键图形（Back + Start 按住两秒）| 按钮。
        # 以前这里是一行小字说明，用户要求把手柄按键画成图形、与按钮并到同一行。
        cap_h = 30.0
        back_w, start_w = 64.0, 68.0
        plus_gap, hint_gap, div_gap = 12.0, 10.0, 24.0
        hint = "按住两秒"
        cr.select_font_face("Noto Sans CJK SC", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(11)
        hint_w = cr.text_extents(hint).width
        plus_gap_w = 10.0
        bw, bh = 200.0, 38.0
        total = (back_w + plus_gap * 2 + plus_gap_w + start_w + hint_gap + hint_w
                 + div_gap * 2 + 1 + bw)
        row_cy = cy + ch - 44.0
        x = cx + (cw - total) / 2.0
        cap_y = row_cy - cap_h / 2.0
        self.key_chip(cr, x, cap_y, back_w, cap_h, "Back", False)
        x += back_w + plus_gap
        self.text(cr, x, row_cy + 5, "+", 14, DIM)
        x += plus_gap_w + plus_gap
        self.key_chip(cr, x, cap_y, start_w, cap_h, "Start", False)
        x += start_w + hint_gap
        self.text(cr, x, row_cy + 4, hint, 11, DIM)
        x += hint_w + div_gap
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.0)
        cr.move_to(x, row_cy - 11)
        cr.line_to(x, row_cy + 11)
        cr.stroke()
        x += 1 + div_gap
        by = row_cy - bh / 2.0
        self._gate_btn = (x, by, bw, bh)
        self.rr(cr, x, by, bw, bh, 10)
        cr.set_source_rgba(*WARN, 0.92)
        cr.fill()
        self.text(cr, x + bw / 2.0, by + 24, "已摆好，确认核对", 15, (1, 1, 1), True, "center")

    # ---- 手柄 ----
    def paint_pad(self, cr, x, y, w, h):
        self.rr(cr, x, y, w, h, 18)
        cr.set_source_rgb(*PANEL)
        cr.fill_preserve()
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.4)
        cr.stroke()

        ix, iy = x + 16, y + 14
        iw, ih = w - 32, h - 28

        chip_h = 18
        tw = iw * 0.235
        self.trigger(cr, ix, iy, tw, chip_h, max(0.0, self.joy.axes.get(2, -1.0)), "LT")
        self.trigger(cr, ix + iw - tw, iy, tw, chip_h, max(0.0, self.joy.axes.get(5, -1.0)), "RT")
        self.key_chip(cr, ix + iw * 0.04, iy + chip_h + 8, iw * 0.205, chip_h,
                      "LB", self.joy.buttons.get(4))
        self.key_chip(cr, ix + iw * 0.755, iy + chip_h + 8, iw * 0.205, chip_h,
                      "RB", self.joy.buttons.get(5))

        r = min(iw * 0.125, ih * 0.185)
        high_y = iy + ih * 0.375
        self.stick(cr, ix + iw * 0.22, high_y, r,
                   self.joy.axes.get(0, 0.0), self.joy.axes.get(1, 0.0),
                   self.joy.buttons.get(9), "L3")
        self.abxy(cr, ix + iw * 0.765, high_y, r * 0.44)
        low_y = iy + ih * 0.745
        self.stick(cr, ix + iw * 0.66, low_y, r,
                   self.joy.axes.get(3, 0.0), self.joy.axes.get(4, 0.0),
                   self.joy.buttons.get(10), "R3")
        s = 2 * r / 3.1
        self.dpad(cr, ix + iw * 0.33, low_y, s,
                  self.joy.axes.get(6, 0.0), self.joy.axes.get(7, 0.0))

        bw, gap = iw * 0.088, 14
        bx = ix + iw * 0.5 - bw - gap / 2
        self.key_chip(cr, bx, iy + ih * 0.485, bw, chip_h, "Back", self.joy.buttons.get(6))
        self.key_chip(cr, bx + bw + gap, iy + ih * 0.485, bw, chip_h,
                      "Start", self.joy.buttons.get(7))

    def trigger(self, cr, x, y, w, h, value, label):
        self.rr(cr, x, y, w, h, h * 0.32)
        cr.set_source_rgb(0.12, 0.16, 0.23)
        cr.fill()
        if value > 0.02:
            self.rr(cr, x + 1.5, y + 1.5, (w - 3) * min(1.0, value), h - 3, (h - 3) * 0.32)
            cr.set_source_rgb(*ACCENT)
            cr.fill()
        self.rr(cr, x, y, w, h, h * 0.32)
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.1)
        cr.stroke()
        self.text(cr, x + w / 2, y + h * 0.74, label, h * 0.56,
                  TEXT if value > 0.1 else DIM, False, "center")

    def key_chip(self, cr, x, y, w, h, label, active):
        self.rr(cr, x, y, w, h, h * 0.32)
        if active:
            cr.set_source_rgb(*ACCENT)
        else:
            cr.set_source_rgb(0.12, 0.16, 0.23)
        cr.fill()
        self.rr(cr, x, y, w, h, h * 0.32)
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.1)
        cr.stroke()
        self.text(cr, x + w / 2, y + h * 0.74, label, h * 0.56,
                  TEXT if active else DIM, active, "center")

    def stick(self, cr, x, y, r, ax, ay, pressed, label):
        if pressed:
            cr.set_source_rgba(*ACCENT, 0.20)
            cr.arc(x, y, r * 1.16, 0, 2 * math.pi)
            cr.fill()
        cr.set_source_rgb(0.10, 0.14, 0.20)
        cr.arc(x, y, r, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.4)
        cr.arc(x, y, r, 0, 2 * math.pi)
        cr.stroke()
        kx, ky = x + ax * r * 0.58, y + ay * r * 0.58
        cr.set_source_rgb(0.17, 0.22, 0.31)
        cr.arc(kx, ky, r * 0.44, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgb(0.34, 0.42, 0.55)
        cr.set_line_width(1.2)
        cr.arc(kx, ky, r * 0.44, 0, 2 * math.pi)
        cr.stroke()
        self.text(cr, x, y + r * 1.42, label, 10, DIM, False, "center")

    def dpad(self, cr, x, y, s, dx, dy):
        self.key(cr, x - s * 0.5, y - s * 1.5, s, dy < -0.5)
        self.key(cr, x - s * 0.5, y + s * 0.5, s, dy > 0.5)
        self.key(cr, x - s * 1.5, y - s * 0.5, s, dx < -0.5)
        self.key(cr, x + s * 0.5, y - s * 0.5, s, dx > 0.5)
        self.text(cr, x, y + s * 2.35, "十字键", 10, DIM, False, "center")

    def key(self, cr, x, y, s, on):
        cr.rectangle(x, y, s, s)
        if on:
            cr.set_source_rgb(*ACCENT)
        else:
            cr.set_source_rgb(0.12, 0.16, 0.23)
        cr.fill()
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.0)
        cr.rectangle(x, y, s, s)
        cr.stroke()

    def abxy(self, cr, x, y, r):
        spots = {"Y": (x, y - r * 1.5), "B": (x + r * 1.5, y),
                 "A": (x, y + r * 1.5), "X": (x - r * 1.5, y)}
        names = {"Y": 3, "B": 1, "A": 0, "X": 2}
        for name, (cx, cy) in spots.items():
            on = bool(self.joy.buttons.get(names[name]))
            col = BTN[name]
            cr.set_source_rgb(0.10, 0.14, 0.20)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.fill()
            if on:
                cr.set_source_rgba(*col, 0.55)
                cr.arc(cx, cy, r, 0, 2 * math.pi)
                cr.fill()
            cr.set_source_rgba(*col, 0.95)
            cr.set_line_width(2.0)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.stroke()
            self.text(cr, cx, cy + r * 0.34, name, r * 0.95, col, True, "center")

    # ---- 右栏 ----
    def paint_card(self, cr, x, y, w, h):
        self.rr(cr, x, y, w, h, 12)
        cr.set_source_rgb(*PANEL)
        cr.fill_preserve()
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1.2)
        cr.stroke()

        self.text(cr, x + 14, y + 22, "当前动作", 11, DIM)
        live = self.joy.fd is not None
        main = self.action or ("等待操作…" if live else "未连接")
        size = self.fit(cr, main, w - 28, 30)
        baseline = y + 26 + size + 10
        self.text(cr, x + 14, baseline, main, size, CYAN, True)

        if self.hint:
            self.text(cr, x + 14, baseline + 24, "触发方式：" + self.hint, 11, DIM)
        if self.stop_disable:
            self.chip(cr, x + w - 14, y + 15, "已停止（失能）")

    def paint_lock(self, cr, x, y, w, h):
        self.rr(cr, x, y, w, h, 12)
        cr.set_source_rgb(*PANEL)
        cr.fill_preserve()
        if self.estop:
            cr.set_source_rgba(*ORANGE, 0.9)
            cr.set_line_width(2.0)
        else:
            cr.set_source_rgb(*LINE)
            cr.set_line_width(1.2)
        cr.stroke()
        cr.set_font_size(30)
        tw = cr.text_extents("锁定中" if self.estop else "未锁定").width
        self.text(cr, x + (w - tw) / 2, y + h * 0.50 + 11,
                  "锁定中" if self.estop else "未锁定", 30,
                  ORANGE if self.estop else DIM, self.estop, "left")

    def chip(self, cr, x, y, s):
        cr.set_font_size(11)
        tw = cr.text_extents(s).width
        bw, bh = tw + 18, 20
        bx = x - bw
        self.rr(cr, bx, y - bh / 2, bw, bh, 6)
        cr.set_source_rgba(*WARN, 0.16)
        cr.fill_preserve()
        cr.set_source_rgba(*WARN, 0.85)
        cr.set_line_width(1.1)
        cr.stroke()
        self.text(cr, bx + bw / 2, y + 4, s, 11, WARN, True, "center")
        return bx

    def paint_history(self, cr, x, y, w, h):
        self.text(cr, x, y + 10, "最近操作", 11, DIM)
        cr.set_source_rgb(*LINE)
        cr.set_line_width(1)
        cr.move_to(x, y + 18)
        cr.line_to(x + w, y + 18)
        cr.stroke()
        yy = y + 38
        for ts, label in self.history[:5]:
            self.text(cr, x, yy, ts, 10, DIM)
            size = self.fit(cr, label, w - 58, 13)
            self.text(cr, x + 54, yy, label, size, TEXT)
            yy += 22
        if not self.history:
            self.text(cr, x, yy, "还没有操作", 11, DIM)


def main():
    Feedback()
    Gtk.main()


if __name__ == "__main__":
    main()

