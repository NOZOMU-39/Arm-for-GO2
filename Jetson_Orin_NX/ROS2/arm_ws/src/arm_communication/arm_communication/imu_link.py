# -*- coding: utf-8 -*-
"""把 IMU 两路录制挂进同一个 session 目录。

用户口径（2026-11-14 / 15）：一次实验 = 一个 session 目录，电机原始帧与 IMU 两路原始帧
放在一起；不接受电机一套、IMU 另一套。

实现方式：不改 IMU 的采集与落盘格式，只让它的「会话根」指向电机 session 目录。
`imu_ctl record start --parent <session>` 会在 `<session>/imu/<UTC时间戳>_<tag>/` 下
写 meta.json + base.bin + muzzle.bin（64 B/条，CLOCK_MONOTONIC），与电机两份数据
天然同目录、同会话名、同时基。

失败不影响主流程：daemon 没起、socket 不通、正在录制，都只记一条告警，电机侧继续录。
"""
from __future__ import annotations

import json
import os
import socket

DEFAULT_SOCKET = "~/.local/share/imu/ctl.sock"


def _call(cmd: str, socket_path: str | None = None, timeout: float = 5.0, **kwargs) -> dict:
    path = os.path.expanduser(socket_path or DEFAULT_SOCKET)
    req = {"cmd": cmd}
    req.update(kwargs)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    return json.loads(buf.decode("utf-8"))


class ImuSession:
    """IMU 录制的开关；与电机 session 生命周期绑定。"""

    def __init__(self, socket_path: str | None = None, log=print):
        self.socket_path = socket_path
        self.log = log
        self.dir: str | None = None
        self.last: dict = {}

    def start(self, parent_dir, tag: str = "imu", roles=None) -> dict:
        """roles: 只录这些岗位（界面通道清单里的 IMU 设备）；None = 不裁剪，两路都录。"""
        kw = {"parent": str(parent_dir), "tag": tag}
        if roles is not None:
            kw["roles"] = [str(r) for r in roles]
        try:
            resp = _call("record.start", socket_path=self.socket_path, **kw)
        except Exception as exc:  # daemon 没起 / socket 不通：不阻断电机录制
            resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self.last = resp
        if resp.get("ok"):
            self.dir = resp.get("dir")
            self.log(f"[imu] 已并入 session：{self.dir}")
        else:
            self.log(f"[imu] 未并入（电机录制继续）：{resp.get('error')}")
        return resp

    def stop(self) -> dict:
        try:
            resp = _call("record.stop", socket_path=self.socket_path)
        except Exception as exc:
            resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self.last = resp
        if resp.get("ok"):
            self.log(f"[imu] 已停止：{resp.get('dir')}")
        else:
            self.log(f"[imu] 停止失败：{resp.get('error')}")
        return resp

    def status(self) -> dict:
        try:
            return _call("status", socket_path=self.socket_path)
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
