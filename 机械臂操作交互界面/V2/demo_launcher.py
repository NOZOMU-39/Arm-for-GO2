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
import re
import socket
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
# 靶场网络切换：地址只写在 jetson-addr.txt 里，代码不写死任何 IP（2026-11-23 用户定：
# IP 写死风险极大，现在和未来都不行——靶场有热点级联、Jetson 自开 AP、无网三种形态）。
# 配置缺失或探不通时，start_bridge() 会自动扫本机各 /24 网段的 8888 并写回配置。
JETSON_CONF = BASE / "jetson-addr.txt"
DEFAULT_JETSON = ""   # 空 = 没有可用地址，交给自动发现；不要再填具体 IP


def read_jetson_addr() -> str:
    """读 V2/jetson-addr.txt（第一行非注释即 host:port）；缺失时用实验室默认值。"""
    try:
        for line in JETSON_CONF.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return DEFAULT_JETSON


def write_jetson_addr(addr: str) -> None:
    """把发现到的地址写回 jetson-addr.txt：保留所有注释行，只替换第一条非注释行。"""
    try:
        lines = JETSON_CONF.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = ["# Jetson tcp_gateway 地址（host:port）——换网后只改这一行"]
    out: list[str] = []
    done = False
    for line in lines:
        if not done and line.strip() and not line.strip().startswith("#"):
            out.append(addr)
            done = True
        else:
            out.append(line)
    if not done:
        out.append(addr)
    try:
        JETSON_CONF.write_text("\n".join(out) + "\n", encoding="utf-8")
    except OSError:
        pass


def probe_gateway(host: str, port: int = 8888, timeout: float = 0.35) -> bool:
    """连上并订阅一帧遥测，能收到数据才算真网关（避免把别的 8888 服务误当成 Jetson）。"""
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            payload = b"\x0a\x20"
            # 帧头长度含类型字节：写 len(payload) 会让网关解析错位、一帧都不回（2026-11-23 实测踩过）。
            s.sendall((len(payload) + 1).to_bytes(2, "big") + b"\x01" + payload)
            s.settimeout(2.0)
            return len(s.recv(4096)) > 0
    except OSError:
        return False


def local_subnets() -> list[str]:
    """本机 IPv4 网卡所在的 /24 前缀（排除回环与 169.254 链路本地）。"""
    out: list[str] = []
    try:
        txt = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=8,
                             creationflags=CREATE_NO_WINDOW).stdout
    except Exception:
        return out
    for m in re.finditer(r"IPv4[^\d]*?(\d+\.\d+\.\d+\.\d+)", txt):
        ip = m.group(1)
        if ip.startswith("127.") or ip.startswith("169.254."):
            continue
        pfx = ".".join(ip.split(".")[:3])
        if pfx not in out:
            out.append(pfx)
    return out


def discover_jetson(timeout_s: float = 10.0) -> str | None:
    """扫本机所在 /24 网段的 8888，返回第一个真正能吐遥测的 host:port。

    靶场网络每次都不一样（手机热点 / 电脑热点 / Jetson AP），IP 会变，不能靠人记住。
    """
    import concurrent.futures

    cands = [f"{p}.{i}" for p in local_subnets() for i in range(1, 255)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        futs = {ex.submit(probe_gateway, h): h for h in cands}
        try:
            for f in concurrent.futures.as_completed(futs, timeout=timeout_s):
                try:
                    if f.result():
                        for x in futs:
                            x.cancel()
                        return f"{futs[f]}:8888"
                except Exception:
                    continue
        except Exception:
            pass
    return None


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


def kill_bridge_on_port(port: int = 8899) -> bool:
    """杀掉占用 port 的进程（Windows netstat+taskkill）。换网后旧 bridge 会一直连旧 IP，必须换掉。"""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                             capture_output=True, text=True, timeout=8,
                             creationflags=CREATE_NO_WINDOW).stdout
    except Exception:
        return False
    killed = False
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or f":{port}" not in parts[1] or parts[3].upper() != "LISTENING":
            continue
        pid = parts[4]
        if not pid.isdigit() or int(pid) == 0:
            continue
        try:
            subprocess.run(["taskkill", "/PID", pid, "/F"],
                           capture_output=True, text=True, timeout=8,
                           creationflags=CREATE_NO_WINDOW)
            killed = True
        except Exception:
            pass
    return killed


def start_bridge() -> subprocess.Popen | None:
    """只有 8899 没有现成 bridge（或它连的 Jetson 与配置不一致）时才起；返回 None 表示复用别人的。"""
    h = health()
    if h:
        want = read_jetson_addr()
        have = str(h.get("jetson") or "")
        # 2026-11-23 深夜实测：只比地址不够。切到 Jetson AP 后配置与旧桥都还是 STA 的
        # 192.168.137.247，两者"一致"，于是这里直接复用了一个**连不上**的旧桥，界面永远
        # 显示未接通（bridge 日志反复 "上游断开: timed out"）。必须同时要求 link_up 为真。
        if have == want and h.get("link_up"):
            return None
        # 2026-11-23 实测踩坑：换网后只改 jetson-addr.txt 不会生效，因为旧 bridge 还在 8899 上连旧 IP，
        # 界面日志会显示「遥测源 real_bridge <旧IP>」，点 F5 也没用（F5 只重连 SSE，不重启桥）。
        # 所以这里发现地址不一致就杀掉旧桥，用新地址重建。
        kill_bridge_on_port(8899)
        for _ in range(20):
            if not health():
                break
            time.sleep(0.2)
    addr = read_jetson_addr()
    # 靶场网络每次都不同（手机热点/电脑热点/Jetson AP），IP 会变，不能靠人记住：
    # 配置里的地址连不通就自动扫本机所在网段，找到真网关后写回配置。
    _host, _, _port_s = addr.partition(":")
    if not probe_gateway(_host, int(_port_s or 8888)):
        print(f"[launcher] {addr} 连不通，扫描本机网段找 Jetson…", flush=True)
        found = discover_jetson()
        if found:
            addr = found
            write_jetson_addr(found)
            print(f"[launcher] 找到 Jetson：{found}（已写回 jetson-addr.txt）", flush=True)
        else:
            print("[launcher] 没扫到 Jetson，仍用配置地址启动（界面会显示未接通）", flush=True)
    if FROZEN:
        cmd = [sys.executable, "--bridge", "--jetson", addr]
    else:
        if not BRIDGE.exists():
            raise FileNotFoundError(str(BRIDGE))
        cmd = [sys.executable, str(BRIDGE), "--allow-commands", "--jetson", addr]
    log = open(BRIDGE_LOG, "ab", buffering=0)
    return subprocess.Popen(
        cmd,
        cwd=str(Path(sys.executable).resolve().parent if FROZEN else BASE),
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=CREATE_NO_WINDOW,
    )


def _port_open(port: int) -> bool:
    """本机端口是否已在监听（用于自检观测口是否真的起来了）。"""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def debug_port() -> int | None:
    """观测口端口：**默认关闭**（用户日常启动方式完全不变）。
       只有显式设置 ARMG02_DEBUG_PORT=9333 时才开——供"临时需要 AI 看一眼"的入口使用。
       Edge 是单实例：若已有 Edge 在跑，这个参数不会生效，启动器会明确提示。"""
    raw = os.environ.get("ARMG02_DEBUG_PORT")
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return 9333


def open_window() -> subprocess.Popen | None:
    url = DEMO.as_uri() + "?real=1"
    port = debug_port()
    for edge in EDGE_CANDIDATES:
        if edge.exists():
            args = [str(edge)]
            # 观测口（2026-11-27 用户要求）：窗口被遮挡或最小化时，AI 仍能截图取证。
            # 不加 --user-data-dir：仍用用户默认配置目录，localStorage 位置不变（换目录=模型全丢）。
            if port:
                args.append("--remote-debugging-port=" + str(port))
            args.append("--app=" + url)
            return subprocess.Popen(
                args,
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
    port = debug_port()
    if proc is not None and port:
        # Edge 是单实例：若已有 Edge 在跑，新加的调试端口参数不会生效，这里明确提示而不是静默失败。
        for _ in range(12):
            if _port_open(port):
                break
            time.sleep(0.25)
        else:
            print(f"[launcher] 观测口 {port} 未启用：Edge 已在运行。要让 AI 在你最小化时也能看，"
                  f"请先关闭所有 Edge 窗口再双击本 bat。", file=sys.stderr)
    if proc is not None:
        proc.wait()
    # 2026-11-24 22:38 实测（本次"重启后界面连不上"的真因）：**不能凭窗口进程退出就收桥**。
    # Edge 是单实例架构，`--app` 在已有 Edge 实例时 Popen 会立刻返回（窗口其实已经开了），
    # 原逻辑据此判"窗口关了"→ terminate 自己刚起的 bridge → 界面永远停在"真机连接中"、
    # 所有字段为 "—"，而 Jetson 与 8888 一直是通的（bridge 日志 22:38:02 起桥后无下文）。
    # 现改为**桥不跟窗口走**：启动器退出后桥继续服务（占一个端口 + 一条上行连接，开销很小）；
    # 下次启动时 start_bridge() 会按 /health 复用或重建，不会留下连错 IP 的僵尸桥。
    _ = owned   # 保留引用语义，仅用于日志/调试，不再 terminate
    return 0


if __name__ == "__main__":
    if "--bridge" in sys.argv[1:]:
        # PyInstaller 打包后，启动器用同一个 exe 拉第二个进程跑桥；
        # 不能依赖外部 python/real_bridge.py，所以走这个内部分支。
        sys.argv = [sys.argv[0], "--allow-commands", "--jetson", read_jetson_addr()]
        from real_bridge import main as bridge_main
        bridge_main()
        raise SystemExit(0)
    raise SystemExit(main())
