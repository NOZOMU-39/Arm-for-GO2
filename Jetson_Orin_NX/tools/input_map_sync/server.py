#!/usr/bin/env python3
"""输入映射同步服务。

用途：Windows 上的交互界面改完键位后，把映射 JSON 推到这里落盘；Jetson 上的手柄执行程序读同一份文件。
不依赖第三方库，只用标准库；界面不开、甚至 Windows 关机时，手柄执行程序照样能用最后一次同步的配置。

接口：
  GET  /api/health       健康检查，返回文件路径与是否已有一份配置
  GET  /api/input-map    取回当前保存的映射
  POST /api/input-map    写入映射（校验 schema=armgo2.input-map.v1，原子替换）
  GET  /api/gamepad-ctl  读取界面→手柄控制状态（急停/失能请求）
  POST /api/gamepad-ctl  写入界面→手柄控制状态（只由 Windows 界面调用）

默认监听 0.0.0.0:8899，默认落盘 ~/.config/armgo2/input-map.json；
可用环境变量覆盖：PORT、ARMG02_INPUT_MAP、ARMG02_GAMEPAD_CTL。
"""
import json
import os
import re
import shutil
import sys
import tempfile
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
            estop = data.get("estop")
            if estop is not None and not isinstance(estop, bool):
                self._json(400, {"ok": False, "error": "estop 必须是 bool"})
                return
            stop = data.get("stopDisable")
            if stop is not None and not isinstance(stop, bool):
                self._json(400, {"ok": False, "error": "stopDisable 必须是 bool"})
                return
            state = load_ctl() or {}
            if estop is not None:
                state["estop"] = estop
            if stop:
                state["stopDisable"] = True
            state["requestId"] = str(time.time_ns())
            state["savedAt"] = datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")
            try:
                save_ctl(state)
            except Exception as e:
                self._json(500, {"ok": False, "error": "写盘失败：%s" % e})
                return
            print("[ctl] %s  estop=%s stopDisable=%s → %s" %
                  (state["savedAt"], state.get("estop"), stop, CTL), flush=True)
            self._json(200, {"ok": True, "state": state, "store": CTL})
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
