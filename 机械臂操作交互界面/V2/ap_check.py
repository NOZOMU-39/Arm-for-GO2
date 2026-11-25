# -*- coding: utf-8 -*-
"""ArmGO2 热点端到端自检（2026-11-23）
用途：电脑连上 Jetson 的 ArmGO2 热点后双击「测AP连接.bat」，一条命令测完
      AP 是否真的可用。结果同时打印到屏幕并写入 ap_check_result.txt。
关键：AI 在 AP 模式下会断网，所以本脚本必须自己给出结论，不依赖 AI。
"""
import socket
import json
import subprocess
import sys
import time
import os

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))


def _resolve_jetson() -> str:
    """Jetson 地址：命令行 > ARMGO2_JETSON > jetson-addr.txt > AP 默认网关。

    不把某个 IP 当作唯一事实：换网段只要改 jetson-addr.txt，或直接
    `python ap_check.py 192.168.137.247` 传参，不用改代码。
    """
    for i, a in enumerate(sys.argv[1:]):
        if a in ("--jetson", "-j") and i + 2 <= len(sys.argv) - 1:
            return sys.argv[i + 2].split(":")[0]
        if a[:1].isdigit() and ":" in a:
            return a.split(":")[0]
    env = (os.environ.get("ARMGO2_JETSON") or "").strip()
    if env:
        return env.split(":")[0]
    try:
        with open(os.path.join(HERE, "jetson-addr.txt"), encoding="utf-8") as fh:
            for line in fh:
                item = line.strip()
                if item and not item.startswith("#"):
                    return item.split(":")[0]
    except OSError:
        pass
    return "192.168.50.1"   # 最后兜底：Jetson 自建热点的默认网关


JETSON = _resolve_jetson()
OUT = os.path.join(HERE, "ap_check_result.txt")
lines = []


def log(s=""):
    print(s)
    lines.append(s)


CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def gbk_run(args):
    """跑一个 Windows 控制台命令并返回 stdout。

    2026-11-25：必须带 CREATE_NO_WINDOW——ipconfig/ping/netsh 都是控制台程序，
    不带这个标志时每调一次就闪一个 conhost 黑框。
    """
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              encoding="gbk", errors="replace", timeout=20,
                              creationflags=CREATE_NO_WINDOW).stdout
    except Exception:
        return ""


def tcp_ok(port, timeout=4.0):
    try:
        s = socket.create_connection((JETSON, port), timeout=timeout)
        s.close()
        return True
    except Exception:
        return False


log("=" * 62)
log(" ArmGO2 热点端到端自检   " + time.strftime("%Y-%m-%d %H:%M:%S"))
log("=" * 62)

# 1 当前连接的 WiFi
ssid = ""
for ln in gbk_run(["netsh", "wlan", "show", "interfaces"]).splitlines():
    if "SSID" in ln and "BSSID" not in ln:
        ssid = ln.split(":", 1)[1].strip()
        break
if ssid == "ArmGO2":
    log("[1] 当前 WiFi : ArmGO2  ✓")
else:
    log("[1] 当前 WiFi : %s  ✗（应该是 ArmGO2，请先连上热点再运行）" % (ssid or "未知"))

# 2 本机 IP
ips = [ln.split(":", 1)[1].strip() for ln in gbk_run(["ipconfig"]).splitlines() if "IPv4" in ln]
log("[2] 本机 IPv4 : %s" % ", ".join(ips))

# 3 ping
r = gbk_run(["ping", "-n", "3", JETSON])
ping_ok = "TTL=" in r or "ttl=" in r
log("[3] ping %-14s: %s" % (JETSON, "通 ✓" if ping_ok else "不通 ✗"))

# 4 三个 TCP 端口
port_state = {}
for port, name in ((22, "SSH 远程"), (8888, "网关遥测/命令"), (8899, "输入映射/录制")):
    ok = tcp_ok(port)
    port_state[port] = ok
    log("[4] TCP %-5d %-14s: %s" % (port, name, "通 ✓" if ok else "不通 ✗"))

# 5 订阅 8888 遥测（最重要：能收到 motor 帧就说明界面一定能用）
log("[5] 订阅 8888 遥测 6 秒 ……")
import collections
counts = collections.Counter()
hello = None
try:
    s = socket.create_connection((JETSON, 8888), timeout=6)
    payload = b"\x0a\x20"
    s.sendall((len(payload) + 1).to_bytes(2, "big") + b"\x01" + payload)
    s.settimeout(1.5)
    buf = b""
    t0 = time.time()
    while time.time() - t0 < 6:
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            continue
        if not chunk:
            break
        buf += chunk
        while len(buf) >= 2:
            n = int.from_bytes(buf[:2], "big")
            if len(buf) < 2 + n:
                break
            fr = buf[2:2 + n]
            buf = buf[2 + n:]
            if not fr or fr[0] != 0x06:
                continue
            # 0x06 帧 = [类型][1 字节 ver][JSON]；漏掉 ver 字节会让 json.loads 全部失败，
            # 表现为"8888 能连但一帧都收不到"（2026-11-23 踩过，误判成网关故障）。
            body = fr[2:] if len(fr) >= 2 and fr[1] == 1 else fr[1:]
            try:
                obj = json.loads(body.decode("utf-8", "replace"))
            except Exception:
                continue
            counts[obj.get("type", "?")] += 1
            if obj.get("type") == "hello":
                hello = obj
    s.close()
    log("    帧统计 : %s" % dict(counts))
    if hello:
        log("    hello  : %s" % json.dumps(hello, ensure_ascii=False))
    if counts.get("motor", 0) > 0:
        log("    => 遥测正常，界面能拿到电机数据 ✓")
    else:
        log("    => 一帧 motor 都没收到 ✗（网关没在推，或订阅没生效）")
except Exception as e:
    log("    8888 遥测失败 : %s: %s" % (type(e).__name__, e))

# 6 8899 HTTP 探测
log("[6] 8899 HTTP 探测 ……")
try:
    s = socket.create_connection((JETSON, 8899), timeout=4)
    s.sendall(("GET / HTTP/1.1\r\nHost: " + JETSON + "\r\nConnection: close\r\n\r\n").encode())
    data = s.recv(2048)
    s.close()
    first = data.split(b"\r\n")[0].decode("utf-8", "replace")
    log("    响应 : %s" % first)
except Exception as e:
    log("    8899 失败 : %s" % type(e).__name__)

# 7 结论
log("")
log("=" * 62)
verdict = []
if ssid != "ArmGO2":
    verdict.append("没连上 ArmGO2，先连热点")
if not ping_ok:
    verdict.append("ping 不通：网络层就没通")
if not port_state.get(8888):
    verdict.append("8888 端口不通：界面一定连不上（先看上面 ping 通不通）")
elif counts.get("motor", 0) == 0:
    verdict.append("8888 能连但一帧电机数据都没收到：网关侧问题")
if not verdict:
    verdict.append("全部通过 ✓  现在可以双击桌面「ArmGO2 回WiFi」切回来了")
for v in verdict:
    log(" 结论：" + v)
log("=" * 62)
log("结果已写入：" + OUT)

with open(OUT, "w", encoding="utf-8") as f:
    f.write("\n".join(lines))