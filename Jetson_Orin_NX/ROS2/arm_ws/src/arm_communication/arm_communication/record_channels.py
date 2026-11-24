# -*- coding: utf-8 -*-
"""会话通道清单 channels.json（2026-11-24 用户定的录制框架契约）。

一次录制 = 一个 session 目录；目录里到底选了哪些设备、哪些数据项，写在这份清单里。
下游（导出、出图、事实核对）只读它，不去猜。

schema: armgo2-record-channels-v1::

    {
      "schema": "armgo2-record-channels-v1",
      "session": "2026-11-24T13-05-12_P01-S02",
      "created_ns": 1795513100000000000,
      "monotonic": "CLOCK_MONOTONIC",
      "streams": [
        {"kind": "imu", "id": "base", "device": "...", "file": "imu/<子目录>/base.bin",
         "record_size": 64, "params": ["att", "gyr", "acc"]},
        {"kind": "motor", "id": 1, "file": "motors.bin", "record_size": 22,
         "params": ["pos", "vel", "cur"]}
      ],
      "files": {"motors.bin": {"format": "...", "record_size": 22, "records": 27400}},
      "export": {"csv": true}
    }

口径（用户 2026-11-24 定，改前先看 AI间交流/情报 与 V2/AGENTS.md）：
  * 设备级真生效：没选的设备/那一路不写盘，因此不出现在 streams 里；
  * 数据项（params）只管导出与图，原始帧仍是全字段；
  * 记录长度、设备标识、格式一律从采集侧实际落盘的 meta 抄写，**本模块不写死任何设备常量**。
"""
from __future__ import annotations

import json
import os
import re

SCHEMA = "armgo2-record-channels-v1"
NAME = "channels.json"

# 界面下来的一行：{"kind": "imu"|"motor", "id": "base"|1, "param": "acc"}
# 同一个设备可以有多行（每个数据项一行），归一化时合并。
_FORMAT_SIZE_RE = re.compile(r"(\d+)\s*B\s*/\s*record", re.IGNORECASE)


def _record_size_from_format(fmt: str, fallback: int | None = None) -> int | None:
    """从 "ARMREC01/1  22B/record" 这种自描述格式串里取记录长度。

    取不到就返回 fallback（调用方传 meta 里的其它字段）；绝不猜默认值。
    """
    m = _FORMAT_SIZE_RE.search(fmt or "")
    if m:
        return int(m.group(1))
    return fallback


def normalize(selection) -> dict:
    """界面 items -> {''imu'': [角色...], ''motor'': [id...], ''params'': {(kind, key): [参数...]}}。

    顺序保留（设备下拉的先后），重复项合并；无法识别的行直接报错，不静默丢通道。
    """
    imu_roles: list[str] = []
    motor_ids: list[int] = []
    params: dict[tuple[str, object], list[str]] = {}
    # 2026-11-24 修：界面传的是裸数组（[{"kind":..}]），网关/服务把它原样 json.dumps，
    # 这边只认 {"items": [...]}，于是整份清单被当成空——IMU 一路不录、channels.json
    # 收尾时又因同一格式抛异常写不出来。两种形态都接受。
    if isinstance(selection, (list, tuple)):
        items = list(selection)
    elif isinstance(selection, dict):
        items = selection.get("items")
    else:
        items = None
    for i, it in enumerate(items or []):
        if not isinstance(it, dict):
            raise ValueError("第 %d 行通道不是对象：%r" % (i + 1, it))
        kind = str(it.get("kind") or "").strip().lower()
        key = it.get("id")
        param = str(it.get("param") or "").strip()
        if kind == "imu":
            role = str(key or "").strip()
            if not role:
                raise ValueError("第 %d 行 IMU 通道没有 id" % (i + 1))
            if role not in imu_roles:
                imu_roles.append(role)
            bucket = params.setdefault(("imu", role), [])
            if param and param not in bucket:
                bucket.append(param)
        elif kind == "motor":
            try:
                mid = int(key)
            except (TypeError, ValueError):
                raise ValueError("第 %d 行电机 id 不是整数：%r" % (i + 1, key))
            if mid not in motor_ids:
                motor_ids.append(mid)
            bucket = params.setdefault(("motor", mid), [])
            if param and param not in bucket:
                bucket.append(param)
        else:
            raise ValueError("第 %d 行未知设备类型：%r" % (i + 1, kind))
    return {"imu": imu_roles, "motor": motor_ids, "params": params}


def build(session_dir: str, selection, motor_meta: dict | None = None,
          imu_meta: dict | None = None, imu_dir: str | None = None,
          created_ns: int | None = None) -> dict:
    """按实际落盘的 meta 拼出 channels.json。

    motor_meta : 电机 session.json（SessionRecorder 写的）
    imu_meta   : IMU meta.json（imu_core.record.SessionWriter 写的）
    imu_dir    : IMU 子目录绝对路径（用于把 imu/*.bin 写成相对 session_dir 的路径）
    """
    if selection is None:
        # 全录模式（旧 --record 行为）：从两侧 meta 反推实际落盘的设备，不猜。
        motor_ids = [int(m["id"]) for m in (motor_meta or {}).get("motors") or []]
        imu_roles = list((imu_meta or {}).get("streams") or {})
        sel = {"imu": imu_roles, "motor": motor_ids, "params": {}}
    elif isinstance(selection, (list, tuple)):
        # 界面原始清单（裸数组）
        sel = normalize(list(selection))
    elif isinstance(selection, dict) and "items" in selection:
        # 界面原始结构
        sel = normalize(selection)
    elif isinstance(selection, dict) and ("imu" in selection or "motor" in selection):
        # 已经归一化过的结构（start_record 内部保存的那种），直接用
        sel = dict(selection)
        sel.setdefault("params", {})
    else:
        raise ValueError("selection 既不是 {items:[...]} 也不是归一化结构：%r" % (selection,))
    session_dir = os.path.abspath(os.path.expanduser(session_dir))
    streams: list[dict] = []
    files: dict[str, dict] = {}

    if sel["motor"] and motor_meta is not None:
        fmt = str(motor_meta.get("format") or "")
        rec_size = _record_size_from_format(fmt)
        counts = motor_meta.get("counts") or {}
        records = int(counts.get("rx", 0)) + int(counts.get("tx", 0))
        files["motors.bin"] = {"format": fmt, "record_size": rec_size, "records": records}
        # 设备名从电机 session 的 motors[].name 抄（如「基座云台Yaw」）：出图与核对
        # 要用它给子图起名，不能只留 #1 这种编号（用户 2026-11-24 明确要求）。
        names = {}
        for m in (motor_meta or {}).get("motors") or []:
            try:
                names[int(m.get("id"))] = str(m.get("name") or "")
            except (TypeError, ValueError):
                continue
        for mid in sel["motor"]:
            streams.append({
                "kind": "motor", "id": mid, "name": names.get(int(mid), ""),
                "file": "motors.bin", "record_size": rec_size,
                "params": list(sel["params"].get(("motor", mid), [])),
            })

    if sel["imu"] and imu_meta is not None:
        imu_meta = dict(imu_meta)
        base = imu_dir or session_dir
        rec_size = imu_meta.get("record_size")
        for role, info in (imu_meta.get("streams") or {}).items():
            if role not in sel["imu"]:
                continue
            rel = os.path.relpath(os.path.join(base, info["file"]), session_dir)
            rel = rel.replace(os.sep, "/")
            files[rel] = {
                "format": imu_meta.get("schema") or "",
                "record_size": rec_size,
                "records": int(info.get("frames", 0)),
            }
            streams.append({
                "kind": "imu", "id": role, "name": str(info.get("role") or role),
                "device": info.get("device", ""),
                "file": rel, "record_size": rec_size,
                "params": list(sel["params"].get(("imu", role), [])),
            })

    return {
        "schema": SCHEMA,
        "session": os.path.basename(session_dir),
        "created_ns": created_ns,
        "monotonic": "CLOCK_MONOTONIC",
        "streams": streams,
        "files": files,
        "export": {"csv": True},
    }


def write(session_dir: str, doc: dict) -> str:
    """原子写 channels.json（先写 .tmp 再 replace，崩溃不留半份）。"""
    path = os.path.join(session_dir, NAME)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def read(session_dir: str) -> dict | None:
    path = os.path.join(session_dir, NAME)
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
