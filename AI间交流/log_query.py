#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按模块和关键词查日志：先索引，命中后只打印命中节。

用法：
    python AI间交流/log_query.py --module ESP32_for_WiFi_and_BLE_CAN --keyword 回显
    python AI间交流/log_query.py --module Jetson_Orin_NX --keyword CAN --max-bytes 3000
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
FENCE = chr(96) * 3


def rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"读取失败 {rel(path)}: {exc}")
        return None


def split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    s = s.replace("\\|", "\x00")
    return [c.strip().replace("\x00", "|") for c in s.split("|")]


def parse_index(text: str) -> list[list[str]]:
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.strip().startswith("|"):
            start = i
            break
    if start is None:
        return []
    end = start
    while end < len(lines) and lines[end].strip().startswith("|"):
        end += 1
    rows = lines[start:end]
    if len(rows) < 3:
        return []
    sep = split_row(rows[1])
    if not sep or not all(re.fullmatch(r":?-{3,}:?", c) for c in sep):
        return []
    return [split_row(r) for r in rows[2:]]


def link_target(cell: str) -> str | None:
    m = re.search(r"\[[^\]]*\]\(\s*<?([^)>]+?)>?\s*\)", cell)
    if not m:
        return None
    raw = m.group(1).strip()
    if raw.startswith("<") and raw.endswith(">"):
        raw = raw[1:-1].strip()
    target = raw.split("#", 1)[0].strip()
    if not target or target.startswith(("http://", "https://", "mailto:")):
        return None
    return unquote(target).replace("\\", "/")


def slugify(text: str) -> str:
    s = text.strip().lower()
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", s, flags=re.UNICODE)
    s = re.sub(r"-+", "-", s).strip("-")
    return s


def headings(lines: list[str]) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    fence: str | None = None
    for i, line in enumerate(lines):
        st = line.strip()
        if st.startswith(FENCE) or st.startswith("~~~"):
            marker = st[:3]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is not None:
            continue
        if line.startswith("# ") or line.startswith("## "):
            level = 1 if line.startswith("# ") else 2
            text = line[level + 1:].strip()
            out.append((i, level, text))
    return out


def section_for(detail: str, anchor: str | None) -> str:
    lines = detail.splitlines()
    hs = headings(lines)
    if not hs:
        return "\n".join(lines[:20])
    target = None
    if anchor:
        a = anchor.lstrip("#").lower()
        for idx, (i, level, text) in enumerate(hs):
            slug = slugify(text)
            if a in slug or slug in a:
                target = idx
                break
    if target is None:
        target = 0
    i, level, _ = hs[target]
    end = len(lines)
    for j, (k, lv, _) in enumerate(hs):
        if j > target and lv <= level:
            end = k
            break
    return "\n".join(lines[i:end])


def truncate(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = raw[:max_bytes].decode("utf-8", errors="ignore")
    return cut.rstrip() + "\n[截断到 " + str(max_bytes) + " 字节]"


def fallback_rg(log_dir: Path, keyword: str, limit: int) -> None:
    print("索引无命中；以下为详情行号（不含整篇）：")
    q = keyword.casefold()
    count = 0
    for p in sorted(log_dir.rglob("*.md")):
        if p.name == "索引.md" or "raw" in p.parts or "归档" in p.parts:
            continue
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for i, line in enumerate(lines, 1):
            if q in line.casefold():
                print(f"{rel(p)}:{i}: {line.strip()[:200]}")
                count += 1
                if count >= limit:
                    print(f"[达到 {limit} 条上限，停止]")
                    return
    if count == 0:
        print("未命中。")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--module", required=True, help="模块目录，如 ESP32_for_WiFi_and_BLE_CAN")
    parser.add_argument("--keyword", required=True, help="关键词，大小写不敏感")
    parser.add_argument("--max-hits", type=int, default=20)
    parser.add_argument("--max-bytes", type=int, default=4096)
    parser.add_argument("--max-total", type=int, default=12288)
    args = parser.parse_args()

    module = Path(args.module)
    if not module.is_absolute():
        module = ROOT / module
    # 模块可能嵌套（如 demo 在 当前版本_新版界面 下）：先按完整相对路径，再按目录名唯一匹配。
    if not (module / "日志" / "索引.md").is_file():
        matches = sorted(
            p.parent.parent for p in ROOT.rglob("索引.md")
            if p.parent.name == "日志" and p.parent.parent.name == module.name
        )
        if len(matches) == 1:
            module = matches[0]
        elif len(matches) > 1:
            print(f"模块名 {module.name!r} 不唯一：" + "、".join(rel(m) for m in matches))
            return 1
    log_dir = module / "日志"
    index = log_dir / "索引.md"
    if not index.is_file():
        print(f"没有日志索引：{rel(index)}")
        return 1
    text = read_text(index)
    if text is None:
        return 1
    rows = parse_index(text)
    q = args.keyword.casefold()
    hits = [r for r in rows if q in " | ".join(r).casefold()]
    print(f"索引：{rel(index)}；命中 {len(hits)}/{len(rows)} 行")
    if not hits:
        fallback_rg(log_dir, args.keyword, args.max_hits)
        return 0

    total = 0
    shown = 0
    for cells in hits[: args.max_hits]:
        shown += 1
        print("\n索引行：" + " | ".join(cells))
        if len(cells) < 6:
            print("[行不完整，跳过详情]")
            continue
        anchor = None
        m = re.search(r"\[[^\]]*\]\(\s*<?([^)>]+?)>?\s*\)", cells[4])
        if m:
            raw = m.group(1).strip().strip("<>")
            if "#" in raw:
                anchor = raw.split("#", 1)[1]
        target = link_target(cells[4])
        if not target:
            print("[详情链接无效]")
            continue
        detail_path = (index.parent / target).resolve()
        if not detail_path.is_file():
            print(f"[详情不存在：{rel(detail_path)}]")
            continue
        detail = read_text(detail_path)
        if detail is None:
            continue
        section = truncate(section_for(detail, anchor), args.max_bytes)
        print(f"详情：{rel(detail_path)}")
        print(section)
        total += len(section.encode("utf-8"))
        if total >= args.max_total:
            print(f"\n[总输出达到 {args.max_total} 字节上限，停止]")
            break
    if shown == 0:
        print("没有可显示的行。")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
