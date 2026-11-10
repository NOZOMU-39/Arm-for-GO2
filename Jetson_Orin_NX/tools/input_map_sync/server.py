#!/usr/bin/env python3
"""输入映射同步服务。

用途：Windows 上的交互界面改完键位后，把映射 JSON 推到这里落盘；Jetson 上的手柄执行程序读同一份文件。
不依赖第三方库，只用标准库；界面不开、甚至 Windows 关机时，手柄执行程序照样能用最后一次同步的配置。

接口：
  GET  /api/health       健康检查，返回文件路径与是否已有一份配置
  GET  /api/input-map    取回当前保存的映射
  POST /api/input-map    写入映射（校验 schema=armgo2.input-map.v1，原子替换）

默认监听 0.0.0.0:8899，默认落盘 ~/.config/armgo2/input-map.json；
可用环境变量覆盖：PORT、ARMG02_INPUT_MAP。
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCHEMA = "armgo2.input-map.v1"
PORT = int(os.environ.get("PORT", "8899"))
STORE = os.environ.get("ARMG02_INPUT_MAP") or os.path.expanduser("~/.config/armgo2/input-map.json")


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
        self._json(404, {"ok": False, "error": "未知路径"})

    def do_POST(self):
        if self.path != "/api/input-map":
            self._json(404, {"ok": False, "error": "未知路径"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n)
            data = json.loads(raw.decode("utf-8"))
        except Exception as e:
            self._json(400, {"ok": False, "error": "读不到合法 JSON：%s" % e})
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
