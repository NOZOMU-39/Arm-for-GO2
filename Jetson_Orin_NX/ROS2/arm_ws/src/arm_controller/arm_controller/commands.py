"""JointCmd 意图 → 帧 纯逻辑（移植 index.html moveToAngle/sendToAngle/v3Home/v4Home 语义）

关键语义(2026-09-05 读码直译, 勿凭直觉改):
  - 目标换算: V3 协议角 = E0 + out2rot(deg)(E0=机械零点固件角档案, 未标 E0 按 0 处理但需相位已开张);
              V4 协议角 = out2rot(deg − E4)(E4=显示偏移);
  - 速度: 传入(默认 60)经 spd2rot = |out2rot| 换算成协议侧; 与 limMaxSpd 取小(契约 JointCmd 注释);
  - 相对增量(REL) = 当前显示角 + deg → 走绝对路径(JS 相对按钮同款);
  - V3 发送前必须相位已开张(lastEnc 就绪)——否则拒绝(发不出正确固件角目标);
  - 发送前 limitBlock(显示语义校验: 目标 deg 与 eff_spd);
  - STOP_HOLD(0x81)/DISABLE(0x80) 为安全指令, 豁免 limitBlock(JS 同: 越限锁定态也能停/失能)。
  - V3 的 0x81 只是"停", 不保持位置(2026-11-18 真机 #1: 锁定后手能推动); V3 停止保持
    需要控制器再补一帧 0xA4 到当前显示角顶住(plan_hold_frame); V4/V43 的 0x81 本身即保持。
"""
from __future__ import annotations

import math

from arm_protocol import build as ab
from arm_protocol.angles import e4_of, out2rot, spd2rot
from arm_protocol.capability import absolute_angle_sources
from .limit import limit_block

DEFAULT_SPD = 60.0      # 默认运动速度 °/s(JS sendToAngle/moveToAngle 同款)
HOME_SPD = 60.0         # 回默认位置速度(JS btnMoveDefault 走 moveToAngle 默认 60)
# STOP_HOLD 的 V3 位置保持帧速度: 取用户真机确认"能顶住手扳"的 kind=1 默认 60 °/s 同值
HOLD_SPD = DEFAULT_SPD
# 绝对位置帧(0xA4 定位/相对/回默认、V3 位置保持)的当前角新鲜度上限。
# 0x9C/0x92 轮询是毫秒级，超过 1 s 没有新角度帧就说明反馈断了——此时"保持到当前角"
# 等于"追一个过期目标"，宁可只发 0x81。
ANGLE_STALE_S = 1.0


def absolute_angle_trust(m: dict, angle_src=None, age_s=None) -> tuple[bool, str]:
    """绝对位置目标的**当前角**可信判据（2026-11-24 #1 自转事故根因闸）。

    两条同时成立才放行：
      1) 来源必须是该协议族声明的多圈绝对来源（见 arm_protocol.capability）：
         单圈绝对值编码器掉电丢圈号，0x9C 相位与真实位置差 360° 的整数倍，
         拿它反算 0xA4 目标就是"整圈自转"（6:1 下 360° 电轴 = 60° 输出）；
      2) 必须新鲜：陈旧角度会把"保持"变成"追一个过期目标"。

    参数为 None 一律按**不可信**处理——宁可只发停止帧，也不发猜出来的目标。
    """
    if angle_src is None:
        return False, "缺少角度来源标记（调用方未声明），拒绝绝对位置帧"
    try:
        src = int(angle_src)
    except (TypeError, ValueError):
        return False, f"角度来源非法 {angle_src!r}，拒绝绝对位置帧"
    allowed = absolute_angle_sources(m.get("proto", ""))
    if src not in allowed:
        return False, (
            f"当前角来源 {src} 不是该协议族的多圈绝对值（允许 {sorted(allowed)}），"
            "丢圈时会整差一圈，拒绝绝对位置帧")
    if age_s is None or not isinstance(age_s, (int, float)) or not math.isfinite(float(age_s)):
        return False, "角度反馈没有可用的时间戳，拒绝绝对位置帧"
    if float(age_s) > ANGLE_STALE_S:
        return False, (
            f"角度反馈已陈旧 {float(age_s):.2f}s（> {ANGLE_STALE_S:.1f}s），"
            "拒绝绝对位置帧；先恢复反馈再操作")
    return True, ""


def _eff_spd(spd_dps: float, m: dict) -> float:
    """契约: 请求速度与 limMaxSpd 取小; <=0 用默认"""
    s = spd_dps if spd_dps and spd_dps > 0 else DEFAULT_SPD
    lim = m.get("limMaxSpd")
    if isinstance(lim, (int, float)) and lim > 0:
        s = min(s, float(lim))
    return s


def plan_command(m: dict, alarm: dict | None, kind: int, deg: float, spd_dps: float,
                 cur_angle=None, cur_spd=None, v3_ready: bool = False,
                 abs_gate=None) -> tuple[bool, str, bytes | None]:
    """JointCmd 意图 → 帧。返回 (放行?, 原因/说明, 帧或 None)。kind 见 JointCmd.msg 注释。

    abs_gate=(angle_src, age_s)：绝对位置类指令(kind=1/2/5)的当前角可信闸。
    调用方**必须**传；不传=不做该检查，仅保留给离线单测/旧栈兼容，生产路径不许省。
    """
    proto = m["proto"]
    if kind == 3:                                   # STOP_HOLD 停止保持(安全指令豁免)
        return True, "停止保持", bytes([0x81, 0, 0, 0, 0, 0, 0, 0])
    if kind == 4:                                   # DISABLE 失能(安全指令豁免)
        return True, "失能", bytes([0x80, 0, 0, 0, 0, 0, 0, 0])
    if kind == 7:                                   # ENABLE 使能(0x88, 手册 V2.4: 无回复, 速度清零)
        return True, "使能", bytes([0x88, 0, 0, 0, 0, 0, 0, 0])
    # ⚠️ 运动防呆(2026-09-05 事故教训: 曾因 SetLimits 全量替换被误清限幅致 200° 命令放行):
    # 运动类指令要求该台至少设了一侧角度软限——双侧全无 = 无软限保护, 拒绝运动。
    if kind in (1, 2, 5) and m.get("limMinDeg") is None and m.get("limMaxDeg") is None:
        return False, "该台未设角度软限(limMinDeg/limMaxDeg), 拒绝运动——请先设置限幅", None
    if kind == 5:                                   # HOME 回默认位置
        home = m.get("defaultPosDeg")
        if not isinstance(home, (int, float)):
            return False, "未设置默认位置(defaultPosDeg)", None
        deg = float(home)
    elif kind == 1:                                 # ABS_POS
        if not isinstance(deg, (int, float)):
            return False, "ABS_POS 需带目标角度", None
    elif kind == 2:                                 # REL_DELTA
        if not isinstance(deg, (int, float)):
            return False, "REL_DELTA 需带增量角度", None
        if not isinstance(cur_angle, (int, float)):
            return False, "尚无当前角度反馈, 无法计算相对目标", None
        deg = float(cur_angle) + float(deg)
    else:
        return False, f"未知指令类型 {kind}", None

    if abs_gate is not None:
        gate_ok, gate_why = absolute_angle_trust(m, abs_gate[0], abs_gate[1])
        if not gate_ok:
            return False, gate_why, None

    spd = _eff_spd(spd_dps if kind != 5 else HOME_SPD, m)
    ok, why = limit_block(m, alarm, {"deg": deg, "spd": spd}, cur_angle, cur_spd)
    if not ok:
        return False, why, None

    if proto == "V3":
        if not v3_ready:
            return False, "V3 相位尚未开张(无 9C/0x92 反馈), 拒绝运动", None
        e0 = m.get("E0")
        proto_deg = round(((e0 if isinstance(e0, (int, float)) else 0.0) + out2rot(deg, m)) * 100) / 100
        return True, f"V3 绝对定位 {deg}°(固件角 {proto_deg}°)", \
            ab.v3_pos(0xA4, spd2rot(spd, m), proto_deg)
    proto_deg = round(out2rot(deg - e4_of(m), m) * 100) / 100
    return True, f"V4 绝对定位 {deg}°(协议角 {proto_deg}°)", \
        ab.v44_pos(0xA4, spd2rot(spd, m), proto_deg)


def plan_hold_frame(m: dict, cur_angle=None, v3_ready: bool = False, *,
                    rot_deg=None, angle_src=None, age_s=None
                    ) -> tuple[bytes | None, str]:
    """STOP_HOLD(0x81) 之后要补的位置保持帧(只有 V3 需要; V4/V43 返回 None)。

    2026-11-18 真机: #1(X8-Pro V3) 顶栏锁定时 0x81 只"停"不保持, 手能推动; 解除锁定后
    用 kind=1 绝对定位到当前角(0xA4) 能顶住手扳。因此 V3 的停止保持 = 0x81 停止 +
    80ms 后补一帧 0xA4 顶住当前位置。

    **目标角优先直接用 0x92 多圈固件角(rot_deg)**——目标就是电机自己最后报告的位置，
    零位移，且不受 E0/gear/dir、标定/设零临时改写的影响；只有拿不到固件角时才回退到
    "显示角反算"（旧路径）。

    2026-11-24 事故后两道闸（缺一不发）：
      - angle_src 必须是该协议族的多圈绝对来源（单圈相位丢圈后差整圈，见
        absolute_angle_trust）；
      - age_s 必须是新鲜反馈（陈旧角度 = 追过期目标）。
    当前角未知/非有限/相位未开张/来源不可信 → (None, 原因)：调用方仍发 0x81 停止，
    **绝不发猜出来的目标**。保持帧与 0x81 同为安全指令，豁免 limitBlock。
    """
    if m.get("proto") != "V3":
        return None, "V4/V43 的 0x81 本身即位置保持, 不补保持帧"
    ok, why = absolute_angle_trust(m, angle_src, age_s)
    if not ok:
        return None, "V3 保持帧不发：" + why
    if not v3_ready:
        return None, "V3 相位尚未开张(无 9C/0x92 反馈), 只发 0x81"
    spd = _eff_spd(HOLD_SPD, m)
    if isinstance(rot_deg, (int, float)) and math.isfinite(float(rot_deg)):
        proto_deg = round(float(rot_deg) * 100) / 100
        return ab.v3_pos(0xA4, spd2rot(spd, m), proto_deg), \
            f"V3 位置保持 固件角 {proto_deg}°(0x92 多圈角)"
    if not isinstance(cur_angle, (int, float)) or not math.isfinite(float(cur_angle)):
        return None, "V3 当前角未知(无 0x92 多圈角), 只发 0x81"
    e0 = m.get("E0")
    proto_deg = round(((e0 if isinstance(e0, (int, float)) else 0.0)
                       + out2rot(float(cur_angle), m)) * 100) / 100
    return ab.v3_pos(0xA4, spd2rot(spd, m), proto_deg), \
        f"V3 位置保持 {float(cur_angle)}°(固件角 {proto_deg}°)"
