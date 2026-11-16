"""demo_launcher.py — 交互界面 demo 桌面启动器（2026-11-11）

目标（P0）:
  1. 双击后自动保证 real_bridge.py 在 127.0.0.1:8899 提供真机遥测；
  2. 用 Edge 的应用窗口打开 demo/index.html?real=1，固定真机、隐藏虚拟开关；
  3. 启动器自己起的 bridge，在窗口关闭后停掉；用户原本就开着的 bridge 不碰。

边界:
  - 不改旧 index.html / main.py；
  - 不启动 Jetson 控制栈，不发送任何运动命令；
  - 只读/显示优先，使能仍要用户在界面里点。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
BASE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
BRIDGE = BASE / "real_bridge.py"
DEMO = BASE / "demo" / "index.html"
BRIDGE_LOG = Path(tempfile.gettempdir()) / "armgo2_demo_bridge.log"
HEALTH = "http://127.0.0.1:8899/health"
EDGE_CANDIDATES = [
    Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
]
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def health() -> dict | None:
    try:
        with urllib.request.urlopen(HEALTH, timeout=1.2) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def wait_health(timeout_s: float = 20.0) -> dict | None:
    end = time.time() + timeout_s
    while time.time() < end:
        h = health()
        if h:
            return h
        time.sleep(0.25)
    return None


def start_bridge() -> subprocess.Popen | None:
    """只有 8899 没有现成 bridge 时才起；返回 None 表示复用别人的。"""
    if health():
        return None
    if FROZEN:
        cmd = [sys.executable, "--bridge"]
    else:
        if not BRIDGE.exists():
            raise FileNotFoundError(str(BRIDGE))
        cmd = [sys.executable, str(BRIDGE), "--allow-commands"]
    log = open(BRIDGE_LOG, "ab", buffering=0)
    return subprocess.Popen(
        cmd,
        cwd=str(Path(sys.executable).resolve().parent if FROZEN else BASE),
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=CREATE_NO_WINDOW,
    )


def open_window() -> subprocess.Popen | None:
    url = DEMO.as_uri() + "?real=1"
    for edge in EDGE_CANDIDATES:
        if edge.exists():
            return subprocess.Popen(
                [str(edge), "--app=" + url],
                cwd=str(BASE),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
    import webbrowser
    webbrowser.open(url)
    return None


def main() -> int:
    if not DEMO.exists():
        return 2
    owned = start_bridge()
    h = wait_health()
    if not h:
        # 没有遥测也打开界面，让界面自己显示「真机未接通」，不静默停住。
        print("real_bridge 未在 8899 就绪；仍打开界面，状态会显示未接通", file=sys.stderr)
    elif not h.get("allow_commands"):
        print("real_bridge 已在运行但 --allow-commands 未开，使能/失能按钮不会生效", file=sys.stderr)

    proc = open_window()
    elapsed = 0.0
    if proc is not None:
        t0 = time.time()
        proc.wait()
        elapsed = time.time() - t0
    if owned is not None and owned.poll() is None and elapsed >= 5.0:
        # Edge 把 --app 交给已有进程时会立刻退出（elapsed 很小），此时不能杀 bridge；
        # 只有窗口确实持续了至少 5 s、随后关闭，才认为 bridge 是启动器独占的。
        owned.terminate()
        try:
            owned.wait(timeout=5)
        except Exception:
            owned.kill()
    return 0


if __name__ == "__main__":
    if "--bridge" in sys.argv[1:]:
        # PyInstaller 打包后，启动器用同一个 exe 拉第二个进程跑桥；
        # 不能依赖外部 python/real_bridge.py，所以走这个内部分支。
        sys.argv = [sys.argv[0], "--allow-commands"]
        from real_bridge import main as bridge_main
        bridge_main()
        raise SystemExit(0)
    raise SystemExit(main())
