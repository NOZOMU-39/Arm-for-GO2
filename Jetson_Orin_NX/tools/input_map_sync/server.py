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
import json
import os
import re
import shutil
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
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")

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
