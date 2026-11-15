# -*- coding: utf-8 -*-
"""会话管理小工具：列出 / 标记保留 / 看配额 / 手动清配额。

为什么单独做：`runner --record` 开录时才有 `--keep`，但**录完才决定哪一段要留**是常态
（靶场现场尤其如此）。IMU 侧有 `imu_ctl keep`，这边同样要有一条命令，
否则「保留」只能靠手戳 `.keep` 文件——手戳容易戳错目录，也容易忘。

规则与 `recorder.py` 完全一致（单一实现，不复制）：
  - 会话目录 = `~/arm_sessions/<时间戳>_<tag>/`
  - 带 `.keep` 的永不自动删
  - 配额 5 GB，超过 **90%** 才删，且只删最旧的、未保留的

用法（Jetson，一般不需要 PYTHONPATH，装好之后直接 `arm_session`）：

    arm_session list                      # 按时间列出，标出保留与大小
    arm_session keep  2026-11-15T15-18-11_accept_10min      # 标记保留
    arm_session keep  2026-11-15T15-18-11_accept_10min --off # 取消保留
    arm_session quota                     # 已用 / 上限 / 可删列表
    arm_session prune --dry-run           # 预览会删哪些
    arm_session prune                     # 真删（等同一次配额检查）
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .recorder import DEFAULT_QUOTA_BYTES, KEEP_MARKER, _dir_size, _remove_tree

DEFAULT_ROOT = "~/arm_sessions"
# 配额按 GiB 计（recorder 里是 5 * 1024**3），显示也用 GiB，避免 5.0/5.4 两套数打架
GIB = 1024 ** 3


def _sessions(root: Path) -> list[Path]:
    """真实实验会话；下划线开头的是内部目录（`_blackbox` 自管配额），不列不删。"""
    if not root.exists():
        return []
    return sorted((p for p in root.iterdir()
                   if p.is_dir() and not p.name.startswith("_")), key=lambda p: p.name)


def _meta(p: Path) -> dict:
    f = p / "session.json"
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def cmd_list(root: Path, args) -> int:
    sessions = _sessions(root)
    if not sessions:
        print(f"{root} 下没有会话")
        return 0
    total = 0
    print(f"{'会话':<46}{'大小':>9}  {'保留':<4}{'tag':<16}{'时长':>9}")
    for p in sessions:
        size = _dir_size(p)
        total += size
        m = _meta(p)
        keep = "keep" if (p / KEEP_MARKER).exists() else "-"
        dur = m.get("duration_s")
        dur_s = f"{dur:.1f}s" if isinstance(dur, (int, float)) else "-"
        print(f"{p.name:<46}{size / 1e6:>8.1f}M  {keep:<4}{str(m.get('tag', ''))[:15]:<16}{dur_s:>9}")
    print(f"\n合计 {total / GIB:.2f} GiB / 上限 {args.quota_gib:.1f} GiB"
          f"（{100.0 * total / (args.quota_gib * GIB):.1f}% 已用；超 90% 才开始删最旧的未保留会话）")
    return 0


def _resolve(root: Path, name: str) -> Path:
    p = root / name
    if not p.exists():
        # 允许用唯一前缀（现场手打时间戳太长）
        cands = [q for q in _sessions(root) if q.name.startswith(name)]
        if len(cands) == 1:
            return cands[0]
        if len(cands) > 1:
            raise SystemExit(f"前缀 {name} 命中多个会话：{[c.name for c in cands]}")
        raise SystemExit(f"找不到会话 {p}")
    return p


def cmd_keep(root: Path, args) -> int:
    p = _resolve(root, args.session)
    marker = p / KEEP_MARKER
    if args.off:
        if not marker.exists():
            print(f"{p.name} 本来就没标记保留")
            return 0
        marker.unlink()
        print(f"已取消保留：{p.name}")
        return 0
    if marker.exists():
        print(f"{p.name} 已经是保留状态")
        return 0
    marker.write_text("keep\n", encoding="utf-8")
    print(f"已标记保留：{p.name}（配额清理不会删它）")
    return 0


def cmd_quota(root: Path, args) -> int:
    sessions = _sessions(root)
    limit = int(args.quota_gib * GIB)
    sizes = {p: _dir_size(p) for p in sessions}
    total = sum(sizes.values())
    print(f"根目录 {root}")
    print(f"已用 {total / GIB:.2f} GiB / 上限 {args.quota_gib:.1f} GiB"
          f"（{100.0 * total / limit:.1f}%）")
    victims, kept = [], 0
    for p in sessions:  # 已按名字（≈时间）升序
        if (p / KEEP_MARKER).exists():
            kept += 1
            continue
        victims.append(p)
    print(f"会话 {len(sessions)} 个，其中 {kept} 个保留；未保留、可被删的最旧优先：")
    for p in victims[:5]:
        print(f"  {p.name}  {sizes[p] / 1e6:.1f} MB")
    if total > limit * 0.9:
        need = total - int(limit * 0.9)
        freed, pick = 0, []
        for p in victims:
            if freed >= need:
                break
            pick.append(p)
            freed += sizes[p]
        print(f"超阈值，需要释放至少 {need / 1e6:.0f} MB；将删 {len(pick)} 个：{[p.name for p in pick]}")
    return 0


def cmd_prune(root: Path, args) -> int:
    sessions = _sessions(root)
    limit = int(args.quota_gib * GIB)
    if not sessions:
        print("没有会话，无需清理")
        return 0
    total = sum(_dir_size(p) for p in sessions)
    if total <= limit * 0.9:
        print(f"已用 {total / GIB:.2f} GiB ≤ 90% 阈值，无需清理")
        return 0
    pruned = []
    for p in sessions:
        if total <= limit * 0.9:
            break
        if (p / KEEP_MARKER).exists():
            continue
        size = _dir_size(p)
        print(f"{'[dry-run] 会删' if args.dry_run else '删除'} {p.name}  {size / 1e6:.1f} MB")
        if not args.dry_run:
            _remove_tree(p)
        total -= size
        pruned.append(p.name)
    print(f"{'预览' if args.dry_run else '完成'}：{len(pruned)} 个会话，剩余约 {total / GIB:.2f} GiB")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="arm_session", description="arm_communication 会话管理")
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--quota-gib", type=float, default=DEFAULT_QUOTA_BYTES / GIB)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出会话").set_defaults(fn=cmd_list)
    k = sub.add_parser("keep", help="标记 / 取消保留")
    k.add_argument("session")
    k.add_argument("--off", action="store_true", help="取消保留")
    k.set_defaults(fn=cmd_keep)
    sub.add_parser("quota", help="看已用与可删列表").set_defaults(fn=cmd_quota)
    pr = sub.add_parser("prune", help="手动清理（默认真删）")
    pr.add_argument("--dry-run", action="store_true")
    pr.set_defaults(fn=cmd_prune)

    args = ap.parse_args(argv)
    root = Path(args.root).expanduser()
    return args.fn(root, args)


if __name__ == "__main__":
    sys.exit(main())
