#!/usr/bin/env python3
"""输入映射同步服务。

用途：Windows 上的交互界面改完键位后，把映射 JSON 推到这里落盘；Jetson 上的手柄执行程序读同一份文件。
不依赖第三方库，只用标准库；界面不开、甚至 Windows 关机时，手柄执行程序照样能用最后一次同步的配置。

接口：
  GET  /api/health       健康检查，返回文件路径与是否已有一份配置
  GET  /api/input-map    取回当前保存的映射
  POST /api/input-map    写入映射（校验 schema=armgo2.input-map.v1，原子替换）
  GET  /api/gamepad-ctl  读取界面→手柄控制状态（急停/失能/掉电确认门）
  POST /api/gamepad-ctl  写入界面→手柄控制状态（只由 Windows 界面调用）
                         白名单：estop、stopDisable、restConfirm、restConfirmBy、
                         restGate、restGateReason；读-合并-写，不覆盖其它字段

默认监听 0.0.0.0:8899，默认落盘 ~/.config/armgo2/input-map.json；
可用环境变量覆盖：PORT、ARMG02_INPUT_MAP、ARMG02_GAMEPAD_CTL。
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCHEMA = "armgo2.input-map.v1"
PORT = int(os.environ.get("PORT", "8899"))
STORE = os.environ.get("ARMG02_INPUT_MAP") or os.path.expanduser("~/.config/armgo2/input-map.json")
CTL = os.environ.get("ARMG02_GAMEPAD_CTL") or os.path.expanduser("~/.config/armgo2/gamepad-ctl.json")
IMU_ROOT = os.environ.get("ARMG02_IMU_DATA") or os.path.expanduser("~/imu_data")
# 2026-11-24 录制框架：电机+IMU 同会话落在 ~/arm_sessions（旧的 ~/imu_data 只由 IMU 单录使用）。
ARM_ROOT = os.environ.get("ARMG02_ARM_SESSIONS") or os.path.expanduser("~/arm_sessions")
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")

# 会话回收站（2026-11-25 用户定：删除不再硬删，必须留可还原的时限）。
# 删除 = 同一文件系统内 rename 到 ~/arm_sessions/_trash/<会话名>__<epoch>/，秒级、无覆盖风险；
# 保留 TRASH_DAYS 天，期间可原样恢复。只有用户显式「彻底删除」才真删。
ARM_TRASH = os.path.join(ARM_ROOT, "_trash")
TRASH_DAYS = float(os.environ.get("ARMG02_TRASH_DAYS", "7"))
TRASH_SCHEMA = "armgo2.trash.v1"

# 导出器（唯一协议解析源在 arm_communication/export_session.py）：下载时先让 Jetson 把
# 原始帧解成 CSV，电脑侧只读 CSV 出图，不另写一套解析。
EXPORT_SCRIPT = os.environ.get("ARMG02_EXPORT_SCRIPT") or os.path.expanduser(
    "~/ROS2/arm_ws/src/arm_communication/arm_communication/export_session.py")
EXPORT_REGISTRY = os.environ.get("ARMG02_EXPORT_REGISTRY") or os.path.expanduser(
    "~/ROS2/arm_ws/config/registry.json")
EXPORT_PYTHONPATH = os.environ.get("ARMG02_EXPORT_PYTHONPATH")

# 控制状态文件（gamepad-ctl.json）里允许界面写、也允许界面读的字段。
# 2026-11-12 教训：旧实现只认 estop/stopDisable，restConfirm 被静默丢弃——界面点了
# 「已摆好，确认并核对」，Jetson 手柄节点永远收不到，屏幕一直要求确认、两页面锁定
# 状态也不同步（待办 #27，19:27:53 实测）。新增字段必须同时进这两个白名单，
# 否则又是一次静默丢弃。
CTL_BOOL_FIELDS = ("estop", "stopDisable", "restGate")
CTL_TEXT_FIELDS = ("restConfirm", "restConfirmBy", "restGateReason")
CTL_LOCK = threading.Lock()


def imu_session_dir(name):
    """只允许 ~/imu_data 下的单层目录名；拒绝路径穿越，也只返回目录。"""
    if not name or not SAFE_NAME.match(name) or name in (".", ".."):
        return None
    root = os.path.realpath(IMU_ROOT)
    path = os.path.realpath(os.path.join(root, name))
    if not (path == root or path.startswith(root + os.sep)):
        return None
    return path if os.path.isdir(path) else None


def imu_session_files(name):
    path = imu_session_dir(name)
    if not path:
        return None
    out = []
    for fn in sorted(os.listdir(path)):
        fp = os.path.join(path, fn)
        if os.path.isfile(fp) and SAFE_NAME.match(fn):
            out.append({"name": fn, "size": os.path.getsize(fp)})
    return out


def export_pythonpath():
    """导出器需要的三个源码根（ament_python 包的父目录，不是包目录）。"""
    if EXPORT_PYTHONPATH:
        return EXPORT_PYTHONPATH
    return os.pathsep.join(os.path.expanduser(p) for p in (
        "~/ROS2/arm_ws/src/arm_protocol",
        "~/ROS2/arm_ws/src/arm_controller",
        "~/ROS2/arm_ws/src/arm_communication",
    ))


QUIET_S = 300   # 目录里最新的文件 5 分钟没动过，就当作「已停」（重启/异常中断留下的残骸）


def session_closed(path):
    """会话是否已经停了（删除/导出前的护栏）。

    判据按顺序：
      1) 有 channels.json        -> 正常收尾的新会话；
      2) session.json 有 ended_ns -> 正常收尾的旧会话；
      3) 目录里最新的文件 5 分钟没被写过 -> 已停（重启、拔电、进程被杀留下的残骸）。
    只有「正在录」才拒绝动手；录制中 motors.bin 每秒都在写，不可能满足第 3 条。
    """
    if os.path.isfile(os.path.join(path, "channels.json")):
        return True
    sess = {}
    try:
        with open(os.path.join(path, "session.json"), "r", encoding="utf-8") as fh:
            sess = json.load(fh) or {}
    except (OSError, ValueError):
        sess = {}
    if sess.get("ended_ns"):
        return True
    newest = 0.0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            if fn.startswith("."):
                continue
            try:
                newest = max(newest, os.path.getmtime(os.path.join(root, fn)))
            except OSError:
                continue
    return bool(newest) and (time.time() - newest) > QUIET_S


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def arm_session_dir(name):
    """~/arm_sessions 下的单层会话目录；拒绝路径穿越，只返回目录。"""
    if not name or not SAFE_NAME.match(name) or name in (".", ".."):
        return None
    root = os.path.realpath(ARM_ROOT)
    path = os.path.realpath(os.path.join(root, name))
    if not path.startswith(root + os.sep):
        return None
    return path if os.path.isdir(path) else None


def arm_trash_root():
    return os.path.realpath(ARM_TRASH)


def arm_trash_dir(name):
    """~/arm_sessions/_trash 下的单层条目；拒绝路径穿越，只返回目录。"""
    if not name or not SAFE_NAME.match(name) or name in (".", ".."):
        return None
    root = arm_trash_root()
    path = os.path.realpath(os.path.join(root, name))
    if not path.startswith(root + os.sep):
        return None
    return path if os.path.isdir(path) else None


def _trash_meta(path):
    try:
        with open(os.path.join(path, "TRASH.json"), "r", encoding="utf-8") as fh:
            return json.load(fh) or {}
    except (OSError, ValueError):
        return {}


def _dir_usage(path):
    """(总字节数, 文件数)。"""
    total = 0
    files = 0
    for dp, _dn, fns in os.walk(path):
        for fn in fns:
            try:
                total += os.path.getsize(os.path.join(dp, fn))
                files += 1
            except OSError:
                pass
    return total, files


def arm_trash_list():
    """回收站清单（按删除时刻倒序）。expired=True 表示已超过保留期，但仍不自动删。"""
    root = arm_trash_root()
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    now = time.time()
    for name in names:
        path = arm_trash_dir(name)
        if not path:
            continue
        meta = _trash_meta(path)
        size, files = _dir_usage(path)
        deleted = float(meta.get("deleted_epoch") or 0.0)
        if not deleted:
            try:
                deleted = os.path.getmtime(path)
            except OSError:
                deleted = now
        left = deleted + TRASH_DAYS * 86400.0 - now
        out.append({
            "trash": name,
            "session": meta.get("name") or "",
            "deleted_epoch": round(deleted, 3),
            "deleted_utc": meta.get("deleted_utc") or "",
            "size": size,
            "files": files,
            "keep_days": TRASH_DAYS,
            "expires_in_s": round(left, 1),
            "expired": left <= 0,
        })
    out.sort(key=lambda x: x.get("deleted_epoch") or 0.0, reverse=True)
    return out


def safe_rel(rel):
    """会话内相对路径逐段校验：不许 ..、不许隐藏项，段内只允许 [A-Za-z0-9._-]。"""
    parts = [p for p in str(rel or "").replace("\\", "/").split("/") if p]
    if not parts:
        return None
    for p in parts:
        if p in (".", "..") or p.startswith(".") or not SAFE_NAME.match(p):
            return None
    return "/".join(parts)


def arm_session_files(name):
    """递归列出会话文件（含 sha256），供电脑侧逐文件核对。会话不存在返回 None。"""
    path = arm_session_dir(name)
    if not path:
        return None
    out = []
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            fp = os.path.join(dirpath, fn)
            rel = os.path.relpath(fp, path).replace(os.sep, "/")
            try:
                st = os.stat(fp)
                digest = _sha256_file(fp)
            except OSError as e:
                out.append({"name": rel, "error": str(e)})
                continue
            out.append({"name": rel, "size": int(st.st_size), "sha256": digest})
    return out


def arm_session_list():
    """列出 ~/arm_sessions 下**全部**会话（按数据文件写完的时刻倒序）。

    2026-11-25 用户定：界面必须能看全部会话、用滚动条翻，不能有「只显示最近 N 个」的上限。
    遥测帧那条路有 4096 字节硬上限（会话一多整帧被丢弃），所以完整列表走这个 HTTP 接口。
    排序键用 motors.bin 的 mtime：Jetson 无外网时墙钟可能停在 1970，目录名不可信；
    目录 mtime 会被「导出」改掉（导出新建 export/），也要避开。
    """
    root = os.path.realpath(ARM_ROOT)
    out = []
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for name in names:
        if name.startswith("_") or name.startswith("."):
            continue
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        has_ch = os.path.isfile(os.path.join(path, "channels.json"))
        has_sess = os.path.isfile(os.path.join(path, "session.json"))
        if not (has_ch or has_sess):
            continue
        try:
            stamp = os.path.getmtime(os.path.join(path, "motors.bin"))
        except OSError:
            try:
                stamp = os.stat(path).st_mtime
            except OSError:
                continue
        size = 0
        for dp, _dn, fns in os.walk(path):
            for fn in fns:
                try:
                    size += os.path.getsize(os.path.join(dp, fn))
                except OSError:
                    pass
        rec = {"name": name, "size": size, "created": stamp,
               "keep": os.path.isfile(os.path.join(path, ".keep")),
               "state": "closed" if has_ch else "recording",
               "frames": 0, "streams": []}
        try:
            with open(os.path.join(path, "session.json"), encoding="utf-8") as fh:
                sess = json.load(fh)
            if not has_ch and sess.get("ended_ns"):
                rec["state"] = "closed"
            counts = sess.get("counts") or {}
            rec["frames"] = int(counts.get("rx", 0)) + int(counts.get("tx", 0))
            if sess.get("duration_s") is not None:
                rec["duration_s"] = float(sess["duration_s"])
            if sess.get("tag"):
                rec["tag"] = str(sess["tag"])
        except (OSError, ValueError):
            pass
        try:
            with open(os.path.join(path, "channels.json"), encoding="utf-8") as fh:
                ch = json.load(fh)
            rec["streams"] = [{"kind": s.get("kind"), "id": s.get("id")}
                              for s in ch.get("streams") or []]
        except (OSError, ValueError):
            pass
        out.append(rec)
    out.sort(key=lambda r: r.get("created") or 0.0, reverse=True)
    return out


def load_map():
    try:
        with open(STORE, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:  # 坏文件不吞掉，报出来
        print("[warn] 读取失败 %s: %s" % (STORE, e), flush=True)
        return None


def save_map(obj):
    os.makedirs(os.path.dirname(STORE) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".input-map-", dir=os.path.dirname(STORE) or ".")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STORE)


def load_ctl():
    try:
        with open(CTL, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:  # 坏文件不吞掉，报出来
        print("[warn] 读取控制状态失败 %s: %s" % (CTL, e), flush=True)
        return None


def save_ctl(obj):
    os.makedirs(os.path.dirname(CTL) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".gamepad-ctl-", dir=os.path.dirname(CTL) or ".")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CTL)


def _ctl_stamp():
    """控制状态文件的身份指纹（inode + mtime 纳秒）。

    手柄节点和屏幕程序都在写同一个文件（原子 replace，每次换 inode），
    合并写期间指纹一变就说明别人改过，必须重读重合并，否则会把对方刚写的
    restGate/estop 覆盖回旧值。
    """
    st = os.stat(CTL)
    return (st.st_ino, st.st_mtime_ns)


def merge_ctl(patch):
    """读-合并-写控制状态：只覆盖 patch 里的字段，其余字段原样保留。

    三条纪律：
    1. 合并写，不是整份覆盖——文件里还有手柄节点写的 estop/restGate、
       屏幕程序写的 restConfirmBy，界面这次只改一两个字段。
    2. 写前重核指纹，被改过就重来（最多 5 轮）；同一进程内的并发 POST
       由 CTL_LOCK 串行化。
    3. 文件存在但读不出来时拒绝覆盖——当成空字典保存会把急停/失能状态
       一次抹掉（fail-closed）。
    """
    with CTL_LOCK:
        for _ in range(5):
            try:
                before = _ctl_stamp()
            except FileNotFoundError:
                before = None
            state = load_ctl()
            if state is None:
                if before is not None:
                    raise ValueError("控制状态文件读不出来，拒绝覆盖")
                state = {}
            if not isinstance(state, dict):
                raise ValueError("控制状态不是 JSON 对象，拒绝覆盖")
            state.update(patch)
            # 统一盖新的 requestId：手柄节点靠它判断「这是新请求」，
            # 只改 restConfirm 的请求也必须带着新 requestId 落盘。
            state["requestId"] = str(time.time_ns())
            state["savedAt"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")
            try:
                after = _ctl_stamp()
            except FileNotFoundError:
                after = None
            if after != before:
                continue
            save_ctl(state)
            return state
    raise RuntimeError("控制状态文件连续被改写，请稍后重试")


class Handler(BaseHTTPRequestHandler):
    server_version = "armgo2-input-map/1.0"

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Max-Age", "600")

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path == "/api/health":
            data = load_map()
            self._json(200, {"ok": True, "store": STORE, "hasMap": data is not None,
                             "schema": (data or {}).get("schema")})
            return
        if self.path == "/api/input-map":
            data = load_map()
            if data is None:
                self._json(404, {"ok": False, "error": "还没有保存过映射"})
            else:
                self._json(200, data)
            return
        if self.path == "/api/gamepad-ctl":
            data = load_ctl()
            self._json(200, {"ok": True, "store": CTL, "state": data})
            return
        if self.path.startswith("/api/imu-files"):
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            name = (q.get("session") or [""])[0]
            files = imu_session_files(name)
            if files is None:
                self._json(404, {"ok": False, "error": "会话不存在或目录名非法"})
            else:
                self._json(200, {"ok": True, "session": name, "root": IMU_ROOT, "files": files})
            return
        if self.path.startswith("/api/imu-file"):
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            name = (q.get("session") or [""])[0]
            fn = (q.get("file") or [""])[0]
            session = imu_session_dir(name)
            if not session or not SAFE_NAME.match(fn or "") or fn in (".", ".."):
                self._json(404, {"ok": False, "error": "文件不存在或路径非法"})
                return
            fp = os.path.realpath(os.path.join(session, fn))
            if not (fp.startswith(session + os.sep) and os.path.isfile(fp)):
                self._json(404, {"ok": False, "error": "文件不存在"})
                return
            try:
                size = os.path.getsize(fp)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", "attachment; filename=\"" + fn + "\"")
                self.send_header("Content-Length", str(size))
                self._cors()
                self.end_headers()
                with open(fp, "rb") as fh:
                    while True:
                        chunk = fh.read(1024 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except OSError as e:
                print("[imu] 读取失败 %s: %s" % (fp, e), flush=True)
            return
        path_only = urllib.parse.urlsplit(self.path).path
        if path_only == "/api/session-trash":
            self._json(200, {"ok": True, "root": arm_trash_root(),
                             "keep_days": TRASH_DAYS, "items": arm_trash_list()})
            return
        if path_only == "/api/session-list":
            # 2026-11-25：完整会话列表（不限条数），界面列表走这里而不是遥测帧。
            try:
                sessions = arm_session_list()
            except Exception as e:  # noqa: BLE001
                self._json(500, {"ok": False, "error": "扫描会话失败: %s" % e})
                return
            self._json(200, {"ok": True, "root": ARM_ROOT, "sessions": sessions})
            return
        if path_only == "/api/session-files":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            name = (q.get("session") or [""])[0]
            files = arm_session_files(name)
            if files is None:
                self._json(404, {"ok": False, "error": "会话不存在或目录名非法"})
            else:
                self._json(200, {"ok": True, "session": name, "root": ARM_ROOT, "files": files})
            return
        if path_only == "/api/session-file":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            name = (q.get("session") or [""])[0]
            rel = safe_rel((q.get("file") or [""])[0])
            session = arm_session_dir(name)
            if not session or not rel:
                self._json(404, {"ok": False, "error": "文件不存在或路径非法"})
                return
            fp = os.path.realpath(os.path.join(session, rel))
            if not (fp.startswith(session + os.sep) and os.path.isfile(fp)):
                self._json(404, {"ok": False, "error": "文件不存在"})
                return
            try:
                size = os.path.getsize(fp)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", "attachment; filename=\"" +
                                 os.path.basename(fp) + "\"")
                self.send_header("Content-Length", str(size))
                self._cors()
                self.end_headers()
                with open(fp, "rb") as fh:
                    while True:
                        chunk = fh.read(1024 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except OSError as e:
                print("[arm] 读取失败 %s: %s" % (fp, e), flush=True)
            return
        self._json(404, {"ok": False, "error": "未知路径"})

    def do_POST(self):
        if self.path == "/api/imu-delete":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(n).decode("utf-8"))
                name = str((data or {}).get("session") or "")
            except Exception as e:
                self._json(400, {"ok": False, "error": "读不到合法 JSON：%s" % e})
                return
            path = imu_session_dir(name)
            if not path:
                self._json(404, {"ok": False, "error": "会话不存在或目录名非法"})
                return
            meta = {}
            try:
                with open(os.path.join(path, "meta.json"), "r", encoding="utf-8") as fh:
                    meta = json.load(fh)
            except Exception:
                pass
            if meta.get("state") == "recording":
                self._json(409, {"ok": False, "error": "会话正在录制，先停止录制"})
                return
            try:
                shutil.rmtree(path)
            except Exception as e:
                self._json(500, {"ok": False, "error": "删除失败：%s" % e})
                return
            print("[imu] 已删除会话 %s" % path, flush=True)
            self._json(200, {"ok": True, "session": name, "deleted": path})
            return
        if self.path == "/api/session-delete":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(n).decode("utf-8"))
                name = str((data or {}).get("session") or "")
            except Exception as e:
                self._json(400, {"ok": False, "error": "读不到合法 JSON：%s" % e})
                return
            path = arm_session_dir(name)
            if not path:
                self._json(404, {"ok": False, "error": "会话不存在或目录名非法"})
                return
            if not session_closed(path):
                self._json(409, {"ok": False, "error": "会话还没收尾（缺 channels.json 且 session.json 无 ended_ns），先停止录制"})
                return
            # 2026-11-25 用户定：删除 = 移入回收站，不再是 shutil.rmtree 硬删。
            # 误删一条实验数据的代价远高于多占几天盘；真删要显式走 /api/session-purge。
            root = arm_trash_root()
            try:
                os.makedirs(root, exist_ok=True)
                stamp = int(time.time())
                trash_name = "%s__%d" % (name, stamp)
                dest = os.path.join(root, trash_name)
                seq = 1
                while os.path.exists(dest):
                    seq += 1
                    trash_name = "%s__%d_%d" % (name, stamp, seq)
                    dest = os.path.join(root, trash_name)
                size, files = _dir_usage(path)
                os.rename(path, dest)
                with open(os.path.join(dest, "TRASH.json"), "w", encoding="utf-8") as fh:
                    json.dump({
                        "schema": TRASH_SCHEMA,
                        "name": name,
                        "deleted_epoch": round(time.time(), 3),
                        "deleted_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "size": size,
                        "files": files,
                        "keep_days": TRASH_DAYS,
                        "source": "ui",
                    }, fh, ensure_ascii=False, indent=2)
            except OSError as e:
                self._json(500, {"ok": False, "error": "移入回收站失败：%s" % e})
                return
            print("[arm] 已移入回收站 %s -> %s（保留 %.0f 天）" % (path, dest, TRASH_DAYS), flush=True)
            self._json(200, {"ok": True, "session": name, "trashed": True, "trash": trash_name,
                             "keep_days": TRASH_DAYS, "size": size, "files": files,
                             "restore_before_epoch": round(time.time() + TRASH_DAYS * 86400.0, 3)})
            return
        if self.path == "/api/session-restore":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(n).decode("utf-8"))
                trash_name = str((data or {}).get("trash") or "")
                alt = str((data or {}).get("as") or "").strip()
            except Exception as e:
                self._json(400, {"ok": False, "error": "读不到合法 JSON：%s" % e})
                return
            path = arm_trash_dir(trash_name)
            if not path:
                self._json(404, {"ok": False, "error": "回收站里没有这一条（名字非法或已被彻底删除）"})
                return
            meta = _trash_meta(path)
            name = alt or meta.get("name") or trash_name.split("__")[0]
            if not SAFE_NAME.match(name or "") or name in (".", ".."):
                self._json(400, {"ok": False, "error": "恢复后的目录名非法"})
                return
            root = os.path.realpath(ARM_ROOT)
            dest = os.path.join(root, name)
            if os.path.exists(dest):
                self._json(409, {"ok": False, "error": "同名会话已存在：%s（可换个名字恢复）" % name})
                return
            try:
                meta_path = os.path.join(path, "TRASH.json")
                if os.path.isfile(meta_path):
                    os.remove(meta_path)   # 回收站元数据不带回正式目录
                os.rename(path, dest)
            except OSError as e:
                self._json(500, {"ok": False, "error": "恢复失败：%s" % e})
                return
            print("[arm] 已从回收站恢复 %s -> %s" % (path, dest), flush=True)
            self._json(200, {"ok": True, "session": name, "restored": True, "path": dest})
            return
        if self.path == "/api/session-purge":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(n).decode("utf-8"))
                trash_name = str((data or {}).get("trash") or "")
                confirm = str((data or {}).get("confirm") or "")
            except Exception as e:
                self._json(400, {"ok": False, "error": "读不到合法 JSON：%s" % e})
                return
            path = arm_trash_dir(trash_name)
            if not path:
                self._json(404, {"ok": False, "error": "回收站里没有这一条"})
                return
            if confirm != trash_name:
                self._json(400, {"ok": False, "error": "彻底删除需要 confirm 与回收站目录名完全一致"})
                return
            try:
                shutil.rmtree(path)
            except OSError as e:
                self._json(500, {"ok": False, "error": "彻底删除失败：%s" % e})
                return
            print("[arm] 已彻底删除回收站条目 %s" % path, flush=True)
            self._json(200, {"ok": True, "trash": trash_name, "purged": True})
            return
        if self.path == "/api/session-export":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(n).decode("utf-8"))
                name = str((data or {}).get("session") or "")
            except Exception as e:
                self._json(400, {"ok": False, "error": "读不到合法 JSON：%s" % e})
                return
            path = arm_session_dir(name)
            if not path:
                self._json(404, {"ok": False, "error": "会话不存在或目录名非法"})
                return
            if not session_closed(path):
                self._json(409, {"ok": False, "error": "会话还没收尾（缺 channels.json 且 session.json 无 ended_ns），先停止录制"})
                return
            if not os.path.isfile(EXPORT_SCRIPT):
                self._json(500, {"ok": False, "error": "导出脚本不存在：%s" % EXPORT_SCRIPT})
                return
            if not os.path.isfile(EXPORT_REGISTRY):
                self._json(500, {"ok": False, "error": "电机档案不存在：%s" % EXPORT_REGISTRY})
                return
            env = dict(os.environ)
            pre = env.get("PYTHONPATH")
            env["PYTHONPATH"] = export_pythonpath() + (os.pathsep + pre if pre else "")
            t0 = time.time()
            try:
                p = subprocess.run(
                    [sys.executable, EXPORT_SCRIPT, path, "--registry", EXPORT_REGISTRY],
                    env=env, capture_output=True, timeout=900)
            except subprocess.TimeoutExpired:
                self._json(500, {"ok": False, "error": "导出超时（900 s）"})
                return
            out = p.stdout.decode("utf-8", "replace")
            err = p.stderr.decode("utf-8", "replace")
            if p.returncode != 0:
                self._json(500, {"ok": False, "error": "导出失败（退出码 %d）：%s" %
                                 (p.returncode, (err or out)[-1200:])})
                return
            export_dir = os.path.join(path, "export")
            try:
                files = sorted(os.listdir(export_dir))
            except OSError:
                files = []
            print("[arm] 已导出会话 %s → %s（%.1f s）" %
                  (name, export_dir, time.time() - t0), flush=True)
            self._json(200, {"ok": True, "session": name, "export_dir": export_dir,
                             "files": files, "elapsed_s": round(time.time() - t0, 2),
                             "stdout": out[-2000:]})
            return
        if self.path not in ("/api/input-map", "/api/gamepad-ctl"):
            self._json(404, {"ok": False, "error": "未知路径"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n)
            data = json.loads(raw.decode("utf-8"))
        except Exception as e:
            self._json(400, {"ok": False, "error": "读不到合法 JSON：%s" % e})
            return
        if self.path == "/api/gamepad-ctl":
            if not isinstance(data, dict):
                self._json(400, {"ok": False, "error": "需要 JSON 对象"})
                return
            patch = {}
            bad = None
            for key in CTL_BOOL_FIELDS:
                val = data.get(key)
                if val is None:
                    continue
                if not isinstance(val, bool):
                    bad = "%s 必须是 bool" % key
                    break
                # stopDisable 只允许置真：手柄节点靠 0.5 s 一次的巡检来消费它，
                # 界面若在同一窗口里又写一次 false，这次失能请求就被吞了（安全倒退）。
                # 复位成 false 由手柄节点自己做完失能后写。
                if key == "stopDisable" and not val:
                    continue
                patch[key] = val
            if bad is None:
                for key in CTL_TEXT_FIELDS:
                    val = data.get(key)
                    if val is None:
                        continue
                    if isinstance(val, (bool, dict, list)):
                        bad = "%s 必须是字符串" % key
                        break
                    patch[key] = str(val)
            if bad is not None:
                self._json(400, {"ok": False, "error": bad})
                return
            # 不认识/不让界面写的字段单独报出来：静默忽略正是 #27 的病根，
            # 以后多一个字段忘了加白名单，这里会立刻在界面日志里现形。
            ignored = sorted(k for k in data if k not in CTL_BOOL_FIELDS and k not in CTL_TEXT_FIELDS)
            if ignored:
                print("[warn] 控制状态里有不允许界面写的字段，已忽略：%s" % ", ".join(ignored), flush=True)
            if not patch:
                self._json(400, {"ok": False, "ignored": ignored,
                                 "error": "没有可写的字段（允许：%s）" %
                                          "/".join(CTL_BOOL_FIELDS + CTL_TEXT_FIELDS)})
                return
            try:
                state = merge_ctl(patch)
            except Exception as e:
                self._json(500, {"ok": False, "error": "写盘失败：%s" % e})
                return
            print("[ctl] %s  %s → %s" %
                  (state["savedAt"],
                   " ".join("%s=%s" % (k, patch[k]) for k in sorted(patch)), CTL), flush=True)
            self._json(200, {"ok": True, "state": state, "store": CTL, "ignored": ignored})
            return
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            self._json(400, {"ok": False, "error": "schema 不对，期望 %s" % SCHEMA})
            return
        if not isinstance(data.get("map"), dict):
            self._json(400, {"ok": False, "error": "缺少 map"})
            return
        data["savedAt"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        try:
            save_map(data)
        except Exception as e:
            self._json(500, {"ok": False, "error": "写盘失败：%s" % e})
            return
        kb = data["map"].get("keyboard") or {}
        print("[sync] %s  键盘绑定 %d 条  → %s" % (data["savedAt"], len(kb), STORE), flush=True)
        self._json(200, {"ok": True, "savedAt": data["savedAt"], "store": STORE})


def main():
    print("输入映射同步服务：监听 0.0.0.0:%d，落盘 %s" % (PORT, STORE), flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
