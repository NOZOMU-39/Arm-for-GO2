# -*- coding: utf-8 -*-
"""常驻采集进程（M2）：一次 open、永不 close；内存环形缓冲 + 按需录制 + 配额。

设计要点（都是踩过坑换来的，改之前先看 IMU AGENTS §2.7 与 03「数据契约」）：
  1. **单线程 select 循环**：两路共用一个 reader 线程（P0 基线就是这么跑到 1000 fps x2 的）。
     早先「每路一个线程 + 每帧建 dict/dataclass」实测掉到 937 fps（sys_time 每 ~15 帧缺一帧），
     所以数据面走 driver.read_records() 快路径：一次 struct.unpack 直接产出 64 B 记录。
  2. **只 open 一次**：CH340 楔死的主要触发条件是「满速收流后 close」，本进程不做 close。
  3. **默认不录**：只滚动保留最近 ring_seconds 秒到内存（60 s ≈ 7.7 MB 双路）。
  4. **一路挂了另一路照跑**：读失败只把该路标 DOWN 并后台重连，绝不让一台掉线拖死全进程。

控制接口是 Unix socket 上的一行 JSON（请求一行、应答一行），CLI 见 ctl.py。
"""
import glob
import json
import os
import select
import struct
import socket
import threading
import time
import traceback

from imu_core import quota as quota_mod
from imu_core import record as record_mod
from imu_core import IDENTITY_UUID
from imu_core.registry import assign_roles
from imu_core.ring import MultiRing
from imu_core.roster import Roster, ROLE_UNASSIGNED
from imu_core.sysinfo import usb_port_of

from .driver import Hi12s2Driver

DEFAULTS = {
    "dev_glob": "/dev/ttyUSB*",
    "baud": 921600,
    "rate_hz": 1000,
    "ring_seconds": 60,
    "root": "~/imu_data",
    "socket": "~/.local/share/imu/ctl.sock",
    "roster": "~/.config/imu/imu_roles.json",
    "quota_gb": 2.0,
    "min_age_s": 600,
    "select_timeout": 0.5,
    "reconnect_s": 5.0,
    "stall_s": 3.0,          # 超过这么久没有新帧就判掉线并自动重连（1 kHz 下 3 s = 3000 帧）
    "open_timeout_s": 4.0,   # open 在楔死的 CH340 上会永久挂起，超时即放弃并转人工
    "reconnect_backoff_max_s": 30.0,
    # 2026-11-17：CH340 端点假死时，重开 tty 永远无效（内核无错误、open 成功、就是没数据）。
    # 连续 N 次「无新帧→重连」后才做一次父 HUB 复位（等价 ch340_recover），把 10 分钟空转压到 ~10 s。
    # 只复位父 HUB，绝不 reset CH340 芯片；有订阅/录制时不自动复位，只 WARN。
    # 2026-11-23：进程内自复位从来没生效过——本进程以 nvidia 运行，对 /dev/bus/usb/*
    # 没有写权限（root:root 0664），且"有订阅者/在录制时不复位"的闸门在运行期恒为真。
    # 改为：窗口内重连次数超预算即判定通道失效并退出，由 systemd 先用 root 的
    # imu-hub-reset.service 复位父 HUB 再拉起本进程（权限归 root，单一职责）。
    #
    # 判据必须用「窗口内重连次数」而不是「连续几次无帧」：CH340 有一种半死状态——
    # 每次重连都能读到零星几帧、随后再次卡死，出帧就把连续计数清零，永远攒不到阈值
    # （2026-11-23 实测：muzzle 连续重连 19 次仍未触发退出，界面上表现为曲线断续）。
    "wedge_reconnect_window_s": 60.0,
    "wedge_reconnect_budget": 5,
}


def _expand(p):
    return os.path.expanduser(p)


def load_config(path=None):
    cfg = dict(DEFAULTS)
    path = path or _expand("~/.config/imu/daemon.json")
    try:
        with open(path, encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    except FileNotFoundError:
        pass
    except ValueError as exc:
        print("[warn] 配置文件 %s 解析失败，用默认值：%s" % (path, exc))
    for key in ("root", "socket", "roster"):
        cfg[key] = _expand(cfg[key])
    return cfg


class _Subscriber(object):
    """控制 socket 上的一条订阅长连接：daemon 把 1 字节角色号 + 64 B 记录直接推给它。

    用非阻塞发送 + 本地缓冲：订阅端一慢就丢订阅，绝不让推送拖住 1 kHz 采集循环
    （M2 已经证明主循环多花一点开销就会静默丢 6% 帧）。
    """
    MAX_BUF = 4 * 1024 * 1024

    def __init__(self, conn):
        self.conn = conn
        self.buf = bytearray()
        self.dead = False
        try:
            conn.setblocking(False)
        except OSError:
            self.dead = True

    def push(self, data):
        if self.dead:
            return
        if self.buf:
            self.buf += data
        else:
            self.buf = bytearray(data)
        if len(self.buf) > self.MAX_BUF:
            self.dead = True
            return
        while self.buf:
            try:
                n = self.conn.send(self.buf)
            except BlockingIOError:
                return
            except OSError:
                self.dead = True
                return
            if n <= 0:
                self.dead = True
                return
            del self.buf[:n]

    def close(self):
        self.dead = True
        try:
            self.conn.close()
        except OSError:
            pass


class DeviceWorker(object):
    """一路设备的持有者（**不自己开线程**，I/O 由 Daemon 的 select 循环统一驱动）。"""

    def __init__(self, dev, cfg):
        self.dev = dev
        self.cfg = cfg
        self.driver = Hi12s2Driver(dev, baud=cfg["baud"], rate_hz=cfg["rate_hz"])
        self.role = ROLE_UNASSIGNED
        self.identity = None
        self.state = "init"
        self.last_error = ""
        self.frames = 0
        self.reconnects = 0
        self.empty_reconnects = 0         # 连续「重连成功但没有帧」的次数；有帧即清零
        self.reconnect_times = []         # 「无新帧/读失败」重连的时间戳，供窗口判据使用
        self.last_data_ts = time.time()   # 帧数不动就报警（USB 重枚举后 daemon 曾假活 12h）
        self.stalled = False
        self.reconnecting = False
        self.hung = False                 # open 挂起（楔死）：停止自动重连，等人工恢复
        self.usb_port = None              # USB 物理口，重枚举后靠它找回同一个口
        self.uuid = None                  # 这台设备的 UUID，重连时用来确认"还是它"
        # 质量门（M3）：状态位每 50 帧抽样一次——饱和是秒级慢变量，
        # 每帧解析会给 1 kHz 主循环白加开销（M2 已证明这点开销足以掉帧）。
        self.q_sat_acc = 0
        self.q_sat_gyr = 0
        self.q_static = 0
        self.q_sampled = 0
        self.q_last_status = 0

    def open_and_identify(self):
        self.driver.open()
        self.identity = self.driver.identify()
        # CH340 刚枚举/刚上电时第一条 LOG VERSION 可能丢，先按 USB 口降级；
        # 这里多问两次，拿到 UUID 再定角色（2026-11-11 开机 base 被记成 usb_path:1-3.2.3 的实锤）。
        for _ in range(2):
            if self.identity is not None and self.identity.kind == IDENTITY_UUID:
                break
            time.sleep(0.6)
            self.identity = self.driver.identify(force=True)
        self.driver.start_stream(self.cfg["rate_hz"])
        self.state = "streaming"
        self.last_error = ""
        self.usb_port = usb_port_of(self.dev)
        self.uuid = self.identity.key if self.identity is not None else None
        self.last_data_ts = time.time()
        self.stalled = False
        self.hung = False
        return True

    def sample_quality(self, status):
        self.q_sampled += 1
        self.q_last_status = status
        if status & (1 << 5):
            self.q_sat_acc += 1
        if status & (1 << 6):
            self.q_sat_gyr += 1
        if status & (1 << 9):
            self.q_static += 1

    def info(self):
        ident = self.identity
        return {
            "dev": self.dev,
            "role": self.role,
            "state": self.state,
            "identity": ident.key if ident else "",
            "serial": getattr(ident, "serial", "") if ident else "",
            "frames": self.frames,
            "reconnects": self.reconnects,
            "last_error": self.last_error,
            "usb_port": self.usb_port or "",
            "stalled": self.stalled,
            "hung": self.hung,
            "idle_s": round(time.time() - self.last_data_ts, 2),
            "driver": self.driver.stats(),
            "quality": {
                "sampled": self.q_sampled,
                "acc_sat": self.q_sat_acc,
                "gyr_sat": self.q_sat_gyr,
                "static": self.q_static,
                "static_ratio": round(self.q_static / self.q_sampled, 3) if self.q_sampled else 0.0,
                "last_status": hex(self.q_last_status),
            },
        }


class Daemon(object):
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = cfg["root"]
        self.started = time.time()
        self.workers = []
        self.lock = threading.RLock()
        self.ring = MultiRing(max(1, int(cfg["ring_seconds"] * cfg["rate_hz"])))
        self.roster = Roster.load(cfg["roster"])
        self.writer = None
        self.record_info = {}
        self.record_lock = threading.Lock()
        self.subscribers = []          # ROS 桥等订阅者（见 _Subscriber）
        self.quota_removed = []
        self._quota_counter = {}
        self.log_lock = threading.Lock()
        self._stop = threading.Event()
        os.makedirs(self.root, exist_ok=True)
        os.makedirs(os.path.dirname(cfg["socket"]), exist_ok=True)

    # ---- 日志

    def log(self, msg):
        with self.log_lock:
            print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)

    # ---- 设备

    def scan(self):
        return sorted(p for p in glob.glob(self.cfg["dev_glob"]) if os.path.exists(p))

    def start_devices(self):
        failed = []
        for dev in self.scan():
            w = DeviceWorker(dev, self.cfg)
            w.usb_port = usb_port_of(dev)
            box = self._try_open(dev)
            if box.get("hung"):
                # 开机时 CH340 还没开始出流，先不阻塞 serve；留一个 down 的 worker，
                # 由后台线程复位父 HUB 再重试一次。2026-11-17 用户要求：只在开机/未录制时自动复位。
                w.state = "down"
                w.hung = True
                w.last_error = "打开 %s 挂起，疑似 CH340 楔死" % dev
                self.workers.append(w)
                failed.append(w)
                self.log("WARN 打开 %s 超时 %.0f s：疑似 CH340 楔死；"
                         "开机模式先复位父 HUB 再重试" % (dev, self.cfg["open_timeout_s"]))
                continue
            if "err" in box:
                # 2026-11-17：楔死时 open 也可能很快返回 EIO（不是挂起）。这同样是
                # “开机自动卡死”，必须走一次父 HUB 复位，不能只打印一句“跳过”。
                w.state = "down"
                w.hung = True
                w.last_error = box["err"]
                self.workers.append(w)
                failed.append(w)
                self.log("打不开 %s：%s；开机模式先复位父 HUB 再重试"
                         % (dev, box["err"]))
                continue
            self._attach(w, box, dev)
            self.workers.append(w)
            self.log("已打开 %s -> %s" % (dev, w.identity.key if w.identity else "?"))
        if failed:
            # 同一父 HUB 上的两路只复位一次：复位是 USB 端口级操作，重复/并发复位
            # 会把刚恢复的那一路再打下去。所以用**一个**后台线程按 HUB 分组处理。
            threading.Thread(target=self._startup_recover_batch, args=(failed,),
                             daemon=True, name="startup-recover").start()
        self.refresh_roles()

    def _attach(self, w, box, dev=None):
        """把 _try_open() 的成果挂到 worker 上（开机与重连共用）。"""
        w.driver = box["drv"]
        w.identity = box["ident"]
        w.uuid = getattr(w.identity, "key", None) or w.uuid
        if dev:
            w.dev = dev
        w.usb_port = usb_port_of(w.dev)
        w.state = "streaming"
        w.stalled = False
        w.hung = False
        w.reconnecting = False
        w.last_error = ""
        w.last_data_ts = time.time()

    def _startup_recover_batch(self, workers):
        """开机楔死恢复：按 USB 父 HUB 分组，每个 HUB 只复位一次，再逐台重试。

        2026-11-17 实测：开机两路 CH340 同时 EIO 时，若每台各起一个恢复线程，
        两个线程会并发复位同一个父 HUB，把对方刚恢复的设备再打下去。
        """
        groups = {}
        for w in workers:
            hub = self._parent_hub_port(w.usb_port)
            if hub:
                groups.setdefault(hub, []).append(w)
        for hub, ws in groups.items():
            if self._stop.is_set():
                return
            self.log("开机恢复：复位父 HUB %s（%d 台：%s）"
                     % (hub, len(ws), ", ".join(os.path.basename(x.dev) for x in ws)))
            self._reset_parent_hub(ws[0])
        if groups:
            time.sleep(1.0)
        for w in workers:
            if self._stop.is_set():
                return
            self._startup_recover_one(w)
        self.refresh_roles()

    def _startup_recover_one(self, w):
        """在父 HUB 已复位后，按 USB 物理口找回同一台设备。"""
        for dev in self._candidates_for(w):
            if self._stop.is_set():
                return
            if not os.path.exists(dev):
                continue
            box = self._try_open(dev)
            if box.get("hung"):
                continue
            if "err" in box:
                w.last_error = box["err"]
                continue
            ident = box["ident"]
            if w.uuid and getattr(ident, "key", None) != w.uuid:
                self._quiet_close(box["drv"])
                continue
            self._attach(w, box, dev)
            w.reconnects += 1
            self.log("开机恢复成功：%s -> %s，UUID %s" % (dev, w.role, w.uuid))
            self.refresh_roles()
            return
        w.hung = True
        w.state = "down"
        w.last_error = "开机恢复失败；请跑 ch340_recover.py 后 imu_ctl rescan"
        self.log("WARN 开机恢复 %s 失败，等人工恢复" % w.dev)

    def refresh_roles(self):
        idents = [w.identity for w in self.workers if w.identity is not None]
        if not idents:
            return None
        result = assign_roles(idents, self.roster)
        by_key = {a.identity.key: a for a in result.assignments}
        for w in self.workers:
            if w.identity is None:
                continue
            a = by_key.get(w.identity.key)
            w.role = a.role if a else ROLE_UNASSIGNED
            self.ring.ensure(w.role)
        for msg in result.warnings:
            self.log("WARN " + msg)
        for w in self.workers:
            self.log("岗位 %s <- %s" % (w.role, w.dev))
        return result

    def _candidates_for(self, w):
        """重连候选口：先试这台原来所在的 USB 物理口，再扫其它没被别的 worker 占着的口。

        为什么先按物理口找：USB 重新枚举后 ttyUSB 编号会变（实测一次掉线就从
        ttyUSB0 变成 ttyUSB2），按路径重试永远打在空处。物理口通常不变，先试它代价最低。
        """
        owned = set()
        for other in self.workers:
            if other is not w and other.state == "streaming" and other.dev:
                owned.add(os.path.realpath(other.dev))
        found = []
        if w.usb_port:
            for dev in self.scan():
                if usb_port_of(dev) == w.usb_port and dev not in found:
                    found.append(dev)
        for dev in self.scan():
            if dev in found:
                continue
            if os.path.realpath(dev) in owned:      # 别去抢另一路健康的设备
                continue
            found.append(dev)
        if w.dev and w.dev not in found and os.path.exists(w.dev):
            found.append(w.dev)
        return found

    def _try_open(self, dev):
        """带超时地打开一个口；返回 {'drv','ident'} / {'err'} / {'hung': True}。

        open 在楔死的 CH340 上会**永久挂起**（M0 复测过，60 s+ 不返回），
        所以必须放进线程里 join(timeout)：超时就判挂起、停止自动重连、转人工。
        代价是可能漏掉一个线程；超时后置 abandoned，线程若之后才 open 成功会把句柄关掉，不泄漏。
        """
        box = {}

        def run():
            drv = None
            try:
                drv = Hi12s2Driver(dev, baud=self.cfg["baud"], rate_hz=self.cfg["rate_hz"])
                drv.open()
                if box.get("abandoned"):
                    self._quiet_close(drv)
                    return
                ident = drv.identify()
                if box.get("abandoned"):
                    self._quiet_close(drv)
                    return
                drv.start_stream(self.cfg["rate_hz"])
                box["drv"] = drv
                box["ident"] = ident
            except BaseException as exc:            # noqa: BLE001 —— 线程里什么都不能漏
                if drv is not None:
                    self._quiet_close(drv)
                box["err"] = "%s: %s" % (type(exc).__name__, exc)

        th = threading.Thread(target=run, daemon=True, name="open-%s" % os.path.basename(dev))
        th.start()
        th.join(self.cfg["open_timeout_s"])
        if th.is_alive():
            box["abandoned"] = True
            # 线程可能在我们置位之后才返回；等它结束，若已开成功则关掉。
            def reap():
                th.join()
                self._quiet_close(box.get("drv"))
            threading.Thread(target=reap, daemon=True, name="reap-%s"
                             % os.path.basename(dev)).start()
            return {"hung": True}
        if "err" in box:
            return {"err": box["err"]}
        return {"drv": box["drv"], "ident": box["ident"]}

    def reconnect_loop(self, w):
        """后台把一路掉线的设备找回来，成功后交回 select 循环。

        判据：**UUID 必须与原来那台一致**（拿不到 UUID 的设备不认领，避免两路互相顶替）。
        重连不影响录制：录制按岗位写文件，岗位不变，帧直接续写同一个 bin。
        """
        delay = self.cfg["reconnect_s"]
        while not self._stop.is_set():
            for dev in self._candidates_for(w):
                if self._stop.is_set():
                    break
                if not os.path.exists(dev):
                    continue
                box = self._try_open(dev)
                if box.get("hung"):
                    w.hung = True
                    w.last_error = "打开 %s 挂起，疑似 CH340 楔死" % dev
                    w.reconnecting = False
                    self.log("WARN 打开 %s 超时 %.0f s：疑似 CH340 楔死，"
                             "停止自动重连。跑 ch340_recover.py 恢复后执行 imu_ctl rescan"
                             % (dev, self.cfg["open_timeout_s"]))
                    return
                if "err" in box:
                    w.last_error = box["err"]
                    continue
                ident = box["ident"]
                if w.uuid and getattr(ident, "key", None) != w.uuid:
                    # 开到了另一台：立刻关掉，别占着别人的口
                    try:
                        box["drv"].close()
                    except Exception:               # noqa: BLE001
                        pass
                    continue
                old = w.driver
                self._attach(w, box, dev)
                w.reconnects += 1
                self.log("设备已重连（第 %d 次）：%s -> %s，UUID %s"
                         % (w.reconnects, dev, w.role, w.uuid))
                self.refresh_roles()
                # 旧句柄异步关掉：close 在个别情况下也会卡，不能让它拖住重连线程
                threading.Thread(target=lambda d=old: self._quiet_close(d),
                                 daemon=True).start()
                return
            time.sleep(delay)
            delay = min(delay * 1.5, self.cfg["reconnect_backoff_max_s"])
        w.reconnecting = False

    @staticmethod
    def _quiet_close(driver):
        try:
            driver.close()
        except Exception:                           # noqa: BLE001
            pass

    def _start_reconnect(self, w, reason):
        w.state = "down"
        w.stalled = True
        w.last_error = reason
        w.reconnecting = True
        # 「节点在、就是没帧」是端点假死：重开 tty 永远无效
        # （open 成功、select 可读、读回 0 字节——2026-11-07 与 2026-11-23 两次实测）。
        # 本进程没有复位 /dev/bus/usb 的权限，所以不再尝试；连续 N 次无帧即退出，
        # 把「复位父 HUB + 重启」交给 systemd：Restart=on-failure +
        # Wants=imu-hub-reset.service 保证每次拉起前先由 root 复位一次。
        if "无新帧" in reason or "读失败" in reason:
            w.empty_reconnects += 1
            now = time.time()
            win = float(self.cfg.get("wedge_reconnect_window_s", 60.0))
            budget = int(self.cfg.get("wedge_reconnect_budget", 5))
            w.reconnect_times.append(now)
            w.reconnect_times = [t for t in w.reconnect_times if now - t <= win]
            if budget > 0 and len(w.reconnect_times) >= budget:
                self.log("ERROR 设备 %s（%s）%.0f 秒内已重连 %d 次，判定通道失效"
                         "（半死或楔死，重开 tty 无效）；退出进程交由 systemd 复位 HUB 并重启"
                         % (w.dev, w.role, win, len(w.reconnect_times)))
                try:
                    if self.writer is not None:
                        self.writer.flush()
                except Exception:                   # noqa: BLE001
                    pass
                os._exit(1)
        self.log("WARN 设备 %s（%s）%s：开始自动重连（按 UUID 找回）" % (w.dev, w.role, reason))
        threading.Thread(target=self.reconnect_loop, args=(w,), daemon=True,
                         name="reconnect-%s" % os.path.basename(w.dev)).start()

    def _reset_parent_hub(self, w):
        """【2026-11-23 停用，daemon 不再调用】只复位 CH340 的**父 HUB** 的实现。

        停用原因（实测）：本进程以 nvidia 运行，/dev/bus/usb/* 是 root:root 0664，
        os.open(path, O_WRONLY) 必然 PermissionError；叠加"有订阅者/在录制时不复位"
        的闸门，运行期永远走不到。保留此函数仅供人工排查时对照，
        自动复位已改由 root 的 imu-hub-reset.service 承担（daemon 退出后由 systemd 拉起）。
        """
        if self.subscribers or self.writer is not None:
            self.log("WARN %s 疑似楔死；正在采集/录制，跳过自动复位，只做重连" % w.dev)
            return False
        port = getattr(w, "usb_port", "") or usb_port_of(w.dev)
        hub = self._parent_hub_port(port)
        if not hub:
            self.log("WARN 复位跳过：%s 的父级不是可复位的 HUB（port=%s）"
                     % (w.dev, port))
            return False
        base = "/sys/bus/usb/devices/%s" % hub
        try:
            bus = int(open(base + "/busnum").read().strip())
            dev = int(open(base + "/devnum").read().strip())
        except Exception as exc:                     # noqa: BLE001
            self.log("WARN 复位失败：读父 HUB %s 的 busnum/devnum 出错：%s"
                     % (hub, exc))
            return False
        path = "/dev/bus/usb/%03d/%03d" % (bus, dev)
        done = {}

        def run():
            try:
                import fcntl

                fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                try:
                    fcntl.ioctl(fd, 0x5514, 0)          # USBDEVFS_RESET
                    done["ok"] = True
                finally:
                    os.close(fd)
            except BaseException as exc:             # noqa: BLE001
                done["err"] = "%s: %s" % (type(exc).__name__, exc)

        th = threading.Thread(target=run, daemon=True, name="hub-reset")
        th.start()
        th.join(3.0)
        if th.is_alive():
            self.log("WARN 复位父 HUB %s 挂起（已放弃；可人工跑 ch340_recover.py）" % hub)
            return False
        if "err" in done:
            self.log("WARN 复位父 HUB %s 失败：%s（可人工跑 ch340_recover.py）"
                     % (hub, done["err"]))
            return False
        self.log("已复位父 HUB %s（%s），等待设备重新枚举" % (hub, path))
        return True

    @staticmethod
    def _parent_hub_port(port):
        # 1-3.2.4 -> 1-3.2；1-3 直接挂在根 HUB 上，不能为一路 IMU 复位整条根总线
        if not port:
            return None
        return port.rsplit(".", 1)[0] if "." in port else None

    # ---- 数据面

    def ingest(self, role, blob, t_ns):
        self.ring.append(role, t_ns, blob)
        cnt = self._quota_counter.get(role, 0) + 1
        self._quota_counter[role] = cnt
        if cnt % 60000 == 0 and self.cfg["quota_gb"]:
            self.maybe_quota()
        with self.record_lock:
            if self.writer is not None:
                self.writer.append_blob(role, blob, t_ns)

    def reader_loop(self):
        self.log("采集循环启动（select 单线程）")
        while not self._stop.is_set():
            fds = {}
            for w in list(self.workers):
                if w.state == "streaming":
                    fds[w.driver.link.fd] = w
            if not fds:
                time.sleep(0.5)
                continue
            try:
                ready, _, _ = select.select(list(fds), [], [], self.cfg["select_timeout"])
            except OSError as exc:
                self.log("select 异常：%s" % exc)
                time.sleep(0.5)
                continue
            now = time.time()
            for w in list(self.workers):
                if w.state != "streaming" or w.reconnecting:
                    continue
                idle = now - w.last_data_ts
                # 两种情况都算掉线：
                #  ① 设备节点消失（USB 重新枚举；实测掉线后 ttyUSB0 会变成 ttyUSB2）
                #  ② 节点还在但 3 s 没有新帧（fd 死掉时 select 仍返回可读、读回 0 字节，
                #     2026-11-07 就是这样「假活」的：状态一直 streaming、帧数原地不动）
                if not os.path.exists(w.dev):
                    self._start_reconnect(w, "设备节点已消失")
                elif idle > self.cfg["stall_s"]:
                    self._start_reconnect(w, "%.1f s 无新帧" % idle)
            for fd in ready:
                w = fds.get(fd)
                if w is None:
                    continue
                try:
                    recs = w.driver.read_records()
                except (OSError, IOError) as exc:
                    if not w.reconnecting:
                        self._start_reconnect(w, "读失败 %s: %s"
                                              % (type(exc).__name__, exc))
                    continue
                except Exception as exc:
                    w.last_error = "%s: %s" % (type(exc).__name__, exc)
                    self.log("设备 %s 解析异常：%s" % (w.dev, w.last_error))
                    traceback.print_exc()
                    continue
                if recs:
                    w.frames += len(recs)
                    w.last_data_ts = time.time()
                    w.stalled = False
                    w.empty_reconnects = 0       # 真的出数了，假死计数清零
                    self.publish(w, recs)
                for i, (_seq, blob, t_ns) in enumerate(recs):
                    self.ingest(w.role, blob, t_ns)
                    if i % 50 == 0:                      # 质量位抽样，见 sample_quality
                        w.sample_quality(struct.unpack_from("<H", blob, 56)[0])

    # ---- 订阅推送（ROS 桥用）

    def publish(self, worker, recs):
        subs = self.subscribers
        if not subs:
            return
        idx = 1 if worker.role == "base" else 0
        payload = bytearray()
        for _seq, blob, _t in recs:
            payload.append(idx)
            payload += blob
        data = bytes(payload)
        for sub in list(subs):
            sub.push(data)
            if sub.dead:
                subs.remove(sub)
                sub.close()
                self.log("订阅端断开（缓冲写满或对端关闭）")

    # ---- 录制

    def record_start(self, tag="", parent="", roles=None):
        with self.record_lock:
            if self.writer is not None:
                return {"ok": False, "error": "已在录制：%s" % self.writer.dir}
            # roles：只录选中的岗位（界面通道清单里勾了的 IMU 设备）；None = 不裁剪，两路都录（旧行为）。
            # 未选岗位的帧在 append_blob 里按 stream 不存在自动丢弃，无需在这里拦。
            wanted = None
            if roles is not None:
                wanted = set(str(r) for r in roles if str(r))
            streams = {}
            for w in self.workers:
                if wanted is not None and w.role not in wanted:
                    continue
                streams[w.role] = {"device": w.identity.key if w.identity else w.dev}
            if wanted is not None:
                missing = sorted(wanted - set(streams))
                if missing:
                    return {"ok": False,
                            "error": "选中的 IMU 岗位没有在采的设备：%s" % ", ".join(missing)}
            # parent：把本次录制放进调用方给的会话目录（2026-11-15，电机与 IMU 同一 session）。
            # 不传则沿用原来的 ~/imu_data，行为与旧版完全一致。
            root = self.root
            if parent:
                parent = os.path.abspath(os.path.expanduser(parent))
                if not os.path.isdir(parent):
                    return {"ok": False, "error": "parent 目录不存在：%s" % parent}
                root = os.path.join(parent, "imu")
                os.makedirs(root, exist_ok=True)
            if not streams:
                return {"ok": False, "error": "没有在采的 IMU 设备，拒绝录制"}
            self.writer = record_mod.SessionWriter(
                root, tag=tag, streams=streams,
                config={"baud": self.cfg["baud"], "rate_hz": self.cfg["rate_hz"],
                        "parent_session": parent or "",
                        "selected_roles": sorted(streams),
                        "devices": [w.info() for w in self.workers]},
            )
            self.record_info = {"dir": self.writer.dir, "tag": tag,
                                "roles": sorted(streams),
                                "started_utc": self.writer.meta.get("created_utc")}
            self.log("开始录制 -> %s" % self.writer.dir)
            return {"ok": True, **self.record_info}

    def record_stop(self):
        with self.record_lock:
            if self.writer is None:
                return {"ok": False, "error": "当前没有录制"}
            meta = self.writer.close()
            path = self.writer.dir
            self.writer = None
            self.record_info = {}
            self.log("停止录制 -> %s" % path)
            return {"ok": True, "dir": path, "streams": meta.get("streams")}

    def dump(self, seconds=30, tag="倒带"):
        """把环形缓冲里最近 seconds 秒写成新目录（要求当前没有录制，避免双写交叉）。"""
        with self.record_lock:
            if self.writer is not None:
                return {"ok": False, "error": "正在录制中；先 record stop 再 dump"}
            streams = {}
            for w in self.workers:
                streams[w.role] = {"device": w.identity.key if w.identity else w.dev}
            w = record_mod.SessionWriter(self.root, tag=tag, streams=streams,
                                         config={"source": "ring_dump",
                                                 "seconds": seconds})
            counts = {}
            for role in list(self.ring.roles):
                items = self.ring.last(role, seconds=seconds)
                counts[role] = len(items)
                for t_ns, blob in items:
                    w.append_blob(role, blob, t_ns)
            meta = w.close()
        return {"ok": True, "dir": w.dir, "seconds": seconds, "frames": counts,
                "streams": meta.get("streams")}

    # ---- 配额

    def maybe_quota(self):
        gb = float(self.cfg["quota_gb"] or 0)
        if gb <= 0:
            return []
        protected = [self.writer.dir] if self.writer is not None else []
        removed = quota_mod.enforce(self.root, int(gb * (1024 ** 3)),
                                    min_age_s=self.cfg["min_age_s"], protected=protected)
        if removed:
            self.quota_removed.extend(removed)
            self.log("配额触发，删除 %d 个旧目录：%s" % (len(removed), removed))
        return removed

    # ---- 状态

    def status(self):
        with self.record_lock:
            recording = self.writer is not None
            record = dict(self.record_info)
        return {
            "ok": True,
            "pid": os.getpid(),
            "uptime_s": round(time.time() - self.started, 1),
            "root": self.root,
            "recording": recording,
            "record": record,
            "devices": [w.info() for w in self.workers],
            "ring": self.ring.stats(),
            "usage_bytes": quota_mod.usage(self.root),
            "quota_gb": self.cfg["quota_gb"],
            "quota_removed": len(self.quota_removed),
        }

    # ---- 控制 socket

    def handle(self, req):
        cmd = (req.get("cmd") or "").strip()
        if cmd == "status":
            return self.status()
        if cmd == "record.start":
            return self.record_start(tag=req.get("tag") or "",
                                     parent=req.get("parent") or "",
                                     roles=req.get("roles"))
        if cmd == "record.stop":
            return self.record_stop()
        if cmd == "dump":
            return self.dump(seconds=float(req.get("seconds") or 30),
                             tag=req.get("tag") or "倒带")
        if cmd == "sessions":
            return {"ok": True, "sessions": quota_mod.list_sessions(self.root)}
        if cmd == "keep":
            path = req.get("dir") or ""
            target = path if os.path.isabs(path) else os.path.join(self.root, path)
            if not os.path.isdir(target):
                return {"ok": False, "error": "目录不存在：%s" % target}
            keep = bool(req.get("keep", True))
            quota_mod.mark_keep(target, keep)
            return {"ok": True, "dir": target, "keep": keep}
        if cmd == "quota":
            return {"ok": True, "removed": self.maybe_quota()}
        if cmd == "rescan":
            # 人工恢复（ch340_recover.py）之后调它：清挂起标志、把掉线的几路重新拉起来
            for w in list(self.workers):
                w.hung = False
                if w.state != "streaming" and not w.reconnecting:
                    self._start_reconnect(w, "人工 rescan")
            if not self.workers:
                self.start_devices()
            self.refresh_roles()
            return {"ok": True, "devices": [w.info() for w in self.workers]}
        if cmd == "subscribe":
            # 应答这行 JSON 之后，这条连接就变成二进制流：每帧 1 字节角色号 + 64 B 记录
            return {"ok": True, "subscribe": True, "rate_hz": self.cfg["rate_hz"],
                    "record_format": record_mod.FMT, "record_size": record_mod.RECORD_SIZE}
        if cmd == "shutdown":
            return {"ok": True, "bye": True}
        return {"ok": False, "error": "未知命令：%s" % cmd}

    def serve(self):
        threading.Thread(target=self.reader_loop, daemon=True, name="reader").start()
        path = self.cfg["socket"]
        try:
            os.unlink(path)
        except OSError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(8)
        self.log("控制 socket：%s" % path)
        while True:
            conn, _ = srv.accept()
            fh = None
            try:
                if True:
                    fh = conn.makefile("rwb")
                    line = fh.readline()
                    if not line:
                        continue
                    try:
                        req = json.loads(line.decode("utf-8"))
                    except ValueError:
                        resp = {"ok": False, "error": "请求不是合法 JSON"}
                    else:
                        try:
                            resp = self.handle(req)
                        except Exception as exc:
                            resp = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
                    fh.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                    fh.flush()
                    if resp.get("bye"):
                        self.log("收到 shutdown，退出")
                        os._exit(0)
                    if resp.get("subscribe"):
                        sub = _Subscriber(conn)
                        self.subscribers.append(sub)
                        self.log("订阅端接入，开始推送（%d 个订阅者）"
                                 % len(self.subscribers))
                        conn = None          # 所有权交给 _Subscriber，别在这里关
                        continue
            except (BrokenPipeError, ConnectionResetError):
                continue
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="IMU 常驻采集（M2）")
    ap.add_argument("--config", default=None)
    ap.add_argument("--root", default=None)
    ap.add_argument("--socket", default=None)
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    if args.root:
        cfg["root"] = _expand(args.root)
    if args.socket:
        cfg["socket"] = _expand(args.socket)

    d = Daemon(cfg)
    d.log("启动：root=%s baud=%d rate=%dHz ring=%ss quota=%.1fGB"
          % (cfg["root"], cfg["baud"], cfg["rate_hz"], cfg["ring_seconds"], cfg["quota_gb"]))
    # 变频器会把 CPU 降到 1.19 GHz，此时每帧 Python 开销吃不下 2 kHz——实测掉到 937 fps
    # （sys_time 每 16 帧缺 1 帧，CRC 全 0，采集侧看不出来）。这里只报警，不改系统设置。
    for pol in sorted(glob.glob("/sys/devices/system/cpu/cpufreq/policy*")):
        try:
            gov = open(os.path.join(pol, "scaling_governor")).read().strip()
        except OSError:
            continue
        if gov != "performance":
            d.log("WARN 调频策略 %s = %s（建议 performance）：低主频下会静默丢 6%% 帧"
                  % (os.path.basename(pol), gov))
    d.start_devices()
    if not d.workers:
        d.log("一台设备都没打开：先跑 ch340_recover.py，再重启本进程")
    try:
        d.serve()
    except KeyboardInterrupt:
        d.log("收到 Ctrl-C，退出（注意：正常退出会 close 串口，可能触发 CH340 楔死）")


if __name__ == "__main__":
    main()
