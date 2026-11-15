#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文档自检：模块 AGENTS、日志索引/详情、01/99。

用法：
    python AI间交流/check_docs.py --staged
    python AI间交流/check_docs.py --all
    python AI间交流/check_docs.py --file ESP32_for_WiFi_and_BLE_CAN/AGENTS.md
"""
from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "AI间交流" / "AGENTS.md"
ROOT_AGENTS = ROOT / "AGENTS.md"

MAX_BYTES = 12 * 1024
MAX_LINES = 180
MAX_INDEX_LINES = 80
MAX_INDEX_ROW = 100
MAX_CODE_LINES = 20
FENCE = chr(96) * 3

STATUSES = {"有效", "争议", "作废", "待定", "待定（用户亦未知）"}
APPROVALS = {"用户批准", "用户知情", "未批"}
HEADER = ["状态", "结论", "批准状态", "证据（类型+句柄）", "有效条件"]
LOG_HEADER = ["日期", "关键词", "现象/任务", "结论（含状态）", "详情锚点", "commit"]
H2_EXPECTED = [
    "## 0. 定位与边界",
    "## 1. 结论表",
    "## 2. 快速上手",
    "## 3. 接口与数据",
    "## 4. 操作 SOP",
    "## 5. 坑与验证判据",
    "## 6. 日志与细节",
    "## 7. 维护规则",
]
DETAIL_SECTIONS = ("现象", "条件", "根因", "动作", "证据", "结论")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
DATE_H2 = re.compile(r"^#{2,3}\s*20\d{2}-\d{2}-\d{2}")
DATE_BLOCK = re.compile(r"^>\s*(?:\*\*)?20\d{2}-\d{2}-\d{2}")
VERSION_H2 = re.compile(r"第[0-9一二三四五六七八九十百零〇]+版|改了什么|变更记录|更新日志|版本史")
STATUS_RE = re.compile(r"\[(有效|争议|作废|待定[^\]]*)\]")
LINK_RE = re.compile(r"\[[^\]]*\]\(\s*<?([^)>]+?)>?\s*\)")
SKIP_PARTS = {".git", "node_modules", "dist", "build", "__pycache__", "构建产物", "Temp"}
SKIP_PREFIXES = ("历史版本", "dist_")


def rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def read_text(path: Path, errors: list[str]) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        errors.append(f"{rel(path)}: 不是 UTF-8：{exc}")
        return None
    except OSError as exc:
        errors.append(f"{rel(path)}: 读取失败：{exc}")
        return None


def split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    s = s.replace("\\|", "\x00")
    return [c.strip().replace("\x00", "|") for c in s.split("|")]


def is_separator(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", c) for c in cells)


def h2_entries(lines: list[str]) -> list[tuple[int, str]]:
    entries: list[tuple[int, str]] = []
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
        if fence is None and line.startswith("## "):
            entries.append((i, line.strip()))
    return entries


def section_after(lines: list[str], entries: list[tuple[int, str]], prefix: str) -> list[str] | None:
    for idx, (i, heading) in enumerate(entries):
        if heading.startswith("## " + prefix):
            end = entries[idx + 1][0] if idx + 1 < len(entries) else len(lines)
            return lines[i + 1:end]
    return None


def first_table(block: list[str]) -> tuple[list[str], list[list[str]]] | None:
    start = None
    for i, line in enumerate(block):
        if line.strip().startswith("|"):
            start = i
            break
    if start is None:
        return None
    end = start
    while end < len(block) and block[end].strip().startswith("|"):
        end += 1
    rows = block[start:end]
    if len(rows) < 3:
        return None
    header = split_row(rows[0])
    sep = split_row(rows[1])
    if not is_separator(sep):
        return None
    return header, [split_row(r) for r in rows[2:]]


def check_size(path: Path, text: str, errors: list[str]) -> None:
    nbytes = len(text.encode("utf-8"))
    nlines = len(text.splitlines())
    if nbytes > MAX_BYTES:
        errors.append(f"{rel(path)}: {nbytes} B，超过 AGENTS 上限 {MAX_BYTES} B；过程移日志/拆子文档")
    if nlines > MAX_LINES:
        errors.append(f"{rel(path)}: {nlines} 行，超过 AGENTS 上限 {MAX_LINES} 行；过程移日志/拆子文档")


def check_forbidden(path: Path, lines: list[str], errors: list[str]) -> None:
    for i, line in enumerate(lines, 1):
        if DATE_H2.match(line):
            errors.append(f"{rel(path)}:{i}: 禁止日期章节：{line.strip()}")
        if DATE_BLOCK.match(line):
            errors.append(f"{rel(path)}:{i}: 禁止日期块：{line.strip()}")
        if line.startswith("## ") and VERSION_H2.search(line):
            errors.append(f"{rel(path)}:{i}: 禁止版本史/变更记录章节：{line.strip()}")


def check_code_blocks(path: Path, lines: list[str], errors: list[str]) -> None:
    fence: str | None = None
    start = 0
    count = 0
    for i, line in enumerate(lines, 1):
        st = line.strip()
        if st.startswith(FENCE) or st.startswith("~~~"):
            marker = st[:3]
            if fence is None:
                fence = marker
                start = i
                count = 0
            elif marker == fence:
                if count > MAX_CODE_LINES:
                    errors.append(f"{rel(path)}:{start}: 代码块 {count} 行 > {MAX_CODE_LINES} 行；长输出放日志/")
                fence = None
            continue
        if fence is not None:
            count += 1
    if fence is not None:
        errors.append(f"{rel(path)}:{start}: 代码块未闭合")


def iter_paragraphs(lines: list[str]):
    buf: list[str] = []
    start = 0
    for i, line in enumerate(lines, 1):
        if line.strip() == "":
            if buf:
                yield start, "\n".join(buf)
                buf = []
        else:
            if not buf:
                start = i
            buf.append(line)
    if buf:
        yield start, "\n".join(buf)


def check_duplicates(path: Path, lines: list[str], errors: list[str], seen: dict[str, tuple[Path, int]]) -> None:
    for start, block in iter_paragraphs(lines):
        if "AGENTS-MAINTENANCE" in block or block.lstrip().startswith("<!--"):
            continue
        if FENCE in block or "~~~" in block:
            continue
        norm = re.sub(r"\s+", " ", block).strip()
        if len(norm) < 80:
            continue
        digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()
        old = seen.get(digest)
        if old is not None and old[0] != path:
            errors.append(
                f"{rel(path)}:{start}: 与 {rel(old[0])}:{old[1]} 段落重复；删重复留指针，禁止原文复制"
            )
        elif old is not None:
            errors.append(f"{rel(path)}:{start}: 文件内段落重复（首次在第 {old[1]} 行）；删重复")
        else:
            seen[digest] = (path, start)


def check_conclusion_table(path: Path, lines: list[str], entries: list[tuple[int, str]], errors: list[str]) -> None:
    block = section_after(lines, entries, "1.")
    if block is None:
        errors.append(f"{rel(path)}: 缺少第 1 节「结论表」")
        return
    parsed = first_table(block)
    if parsed is None:
        errors.append(f"{rel(path)}: 第 1 节没有合法的五列表格")
        return
    header, data = parsed
    if header != HEADER:
        errors.append(f"{rel(path)}: 结论表表头必须是 {HEADER}，实际 {header}")
        return
    if not data:
        errors.append(f"{rel(path)}: 结论表没有数据行")
        return
    for idx, cells in enumerate(data, 1):
        where = f"{rel(path)}: 结论表第 {idx} 行"
        if len(cells) != 5:
            errors.append(f"{where}: 需要 5 列，实际 {len(cells)} 列：{cells}")
            continue
        status, conclusion, approval, evidence, condition = cells
        if status not in STATUSES:
            errors.append(f"{where}: 状态非法 {status!r}；允许 {sorted(STATUSES)}")
        if approval not in APPROVALS:
            errors.append(f"{where}: 批准状态非法 {approval!r}；允许 {sorted(APPROVALS)}")
        if not conclusion:
            errors.append(f"{where}: 结论为空")
        if not evidence:
            errors.append(f"{where}: 证据为空")
        if not condition:
            errors.append(f"{where}: 有效条件为空")
        if approval in ("用户批准", "用户知情"):
            if "用户" not in evidence or not DATE_RE.search(evidence):
                errors.append(f"{where}: {approval} 必须在证据里写用户+日期+渠道；AI 不能自标")
        if status == "待定（用户亦未知）" and "用户" not in evidence:
            errors.append(f"{where}: 待定（用户亦未知）必须在证据里写明用户也不知道")


def check_module_agents(path: Path, lines: list[str], errors: list[str], seen: dict[str, tuple[Path, int]]) -> None:
    entries = h2_entries(lines)
    if len(entries) != 8:
        errors.append(f"{rel(path)}: 模块 AGENTS 必须有且只有 8 个 H2，实际 {len(entries)} 个")
    for expected in H2_EXPECTED:
        matches = [h for _, h in entries if h.startswith(expected)]
        if len(matches) != 1:
            errors.append(f"{rel(path)}: 缺少或重复章节 {expected!r}")
    for _, heading in entries:
        if not any(heading.startswith(e) for e in H2_EXPECTED):
            errors.append(f"{rel(path)}: 多出未允许的 H2：{heading}")
    check_conclusion_table(path, lines, entries, errors)
    check_duplicates(path, lines, errors, seen)


def check_log_detail(path: Path, text: str, errors: list[str], index_text: str | None) -> None:
    lines = text.splitlines()
    head = "\n".join(lines[:12])
    for marker in ("- 日期：", "- 关键词：", "- 一句话结论：", "- 关联："):
        if marker not in head:
            errors.append(f"{rel(path)}: 文首 12 行缺少 {marker!r}")
    entries = h2_entries(lines)
    headings = [h for _, h in entries]
    for section in DETAIL_SECTIONS:
        if f"## {section}" not in headings:
            errors.append(f"{rel(path)}: 缺少详情小节 ## {section}")
    if any(DATE_H2.match(h) for h in headings):
        errors.append(f"{rel(path)}: 详情禁止日期章节")
    if index_text is not None and path.name not in index_text:
        errors.append(f"{rel(path)}: 详情未写入同目录 日志/索引.md")


def check_log_index(path: Path, text: str, errors: list[str], seen: set[Path]) -> None:
    lines = text.splitlines()
    if len(lines) > MAX_INDEX_LINES:
        errors.append(f"{rel(path)}: {len(lines)} 行，超过日志索引上限 {MAX_INDEX_LINES} 行")
    parsed = first_table(lines)
    if parsed is None:
        errors.append(f"{rel(path)}: 日志索引没有合法表格")
        return
    header, data = parsed
    if header != LOG_HEADER:
        errors.append(f"{rel(path)}: 索引表头必须是 {LOG_HEADER}，实际 {header}")
        return
    for raw_line in lines:
        if raw_line.strip().startswith("|") and len(raw_line) > MAX_INDEX_ROW:
            errors.append(f"{rel(path)}: 索引行超过 {MAX_INDEX_ROW} 字：{raw_line.strip()[:40]}...")
    for idx, cells in enumerate(data, 1):
        where = f"{rel(path)}: 索引第 {idx} 行"
        if len(cells) != 6:
            errors.append(f"{where}: 需要 6 列，实际 {len(cells)} 列：{cells}")
            continue
        date, keywords, task, conclusion, anchor, commit = cells
        if not DATE_RE.fullmatch(date):
            errors.append(f"{where}: 日期必须是 YYYY-MM-DD，实际 {date!r}")
        if not keywords:
            errors.append(f"{where}: 关键词为空")
        if not task:
            errors.append(f"{where}: 现象/任务为空")
        if not STATUS_RE.search(conclusion):
            errors.append(f"{where}: 结论必须含 [有效]/[争议]/[作废]/[待定] 状态")
        if not commit:
            errors.append(f"{where}: commit 为空；没有就写 —")
        m = LINK_RE.search(anchor)
        if not m:
            errors.append(f"{where}: 详情锚点必须是 Markdown 链接")
            continue
        raw = m.group(1).strip()
        if raw.startswith("<") and raw.endswith(">"):
            raw = raw[1:-1].strip()
        target = raw.split("#", 1)[0].strip()
        if not target or target.startswith(("http://", "https://", "mailto:")):
            errors.append(f"{where}: 详情锚点不是本地文件：{raw}")
            continue
        target = unquote(target).replace("\\", "/")
        resolved = (path.parent / target).resolve()
        if not resolved.is_file():
            errors.append(f"{where}: 详情文件不存在：{raw}")
            continue
        if resolved.suffix != ".md":
            errors.append(f"{where}: 详情必须是 .md：{raw}")
            continue
        if "日志" not in resolved.parts:
            errors.append(f"{where}: 详情不在 日志/ 下：{raw}")
            continue
        if resolved not in seen:
            seen.add(resolved)
            detail_text = read_text(resolved, errors)
            if detail_text is not None:
                check_log_detail(resolved, detail_text, errors, text)
    if len(data) == 0:
        errors.append(f"{rel(path)}: 索引没有数据行")


def check_logs_for_dir(log_dir: Path, errors: list[str], seen: set[Path]) -> None:
    index = log_dir / "索引.md"
    details = [
        p for p in log_dir.rglob("*.md")
        if p.name != "索引.md" and "raw" not in p.parts and "归档" not in p.parts
    ]
    if not index.is_file():
        if details:
            errors.append(f"{rel(log_dir)}: 有详情文件但没有 日志/索引.md")
        return
    text = read_text(index, errors)
    if text is None:
        return
    check_log_index(index, text, errors, seen)
    for detail in details:
        if detail.name not in text:
            errors.append(f"{rel(detail)}: 详情未写入 {rel(index)}（孤儿日志）")
            if detail not in seen:
                seen.add(detail)
                dt = read_text(detail, errors)
                if dt is not None:
                    check_log_detail(detail, dt, errors, text)


def check_agents(path: Path, text: str, errors: list[str], seen: dict[str, tuple[Path, int]]) -> None:
    check_size(path, text, errors)
    lines = text.splitlines()
    check_forbidden(path, lines, errors)
    check_code_blocks(path, lines, errors)
    if path.resolve() in (SPEC.resolve(), ROOT_AGENTS.resolve()):
        check_duplicates(path, lines, errors, seen)
        return
    check_module_agents(path, lines, errors, seen)


def check_one(path: Path, errors: list[str], seen: set[Path], para_seen: dict[str, tuple[Path, int]]) -> None:
    if not path.is_file():
        errors.append(f"{rel(path)}: 文件不存在")
        return
    text = read_text(path, errors)
    if text is None:
        return
    if path.name == "AGENTS.md":
        check_agents(path, text, errors, para_seen)
    elif path.name == "索引.md" and path.parent.name == "日志":
        if path not in seen:
            seen.add(path)
            check_log_index(path, text, errors, seen)
    elif path.suffix == ".md" and "日志" in path.parts and path.name != "索引.md":
        if path not in seen:
            seen.add(path)
            idx = path.parent / "索引.md"
            if not idx.is_file():
                errors.append(f"{rel(path)}: 缺少同目录 日志/索引.md")
                idx_text = None
            else:
                idx_text = read_text(idx, errors)
            check_log_detail(path, text, errors, idx_text)


def staged_paths(errors: list[str]) -> list[Path]:
    proc = subprocess.run(
        ["git", "-C", str(ROOT), "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
        capture_output=True,
    )
    if proc.returncode != 0:
        errors.append("git diff --cached 失败：" + proc.stderr.decode("utf-8", "replace").strip())
        return []
    raw = proc.stdout.decode("utf-8", "surrogateescape")
    out: list[Path] = []
    for item in raw.split("\x00"):
        if not item:
            continue
        p = ROOT / item
        if p.name == "AGENTS.md":
            out.append(p)
        elif p.name == "索引.md" and p.parent.name == "日志":
            out.append(p)
        elif p.suffix == ".md" and "日志" in p.parts:
            out.append(p)
    return out


def skip_path(path: Path) -> bool:
    for part in path.parts:
        if part in SKIP_PARTS:
            return True
        if part.startswith(SKIP_PREFIXES):
            return True
    return False


def all_paths() -> tuple[list[Path], list[Path]]:
    agents: list[Path] = []
    indexes: list[Path] = []
    for p in ROOT.rglob("AGENTS.md"):
        if p.is_file() and not skip_path(p):
            agents.append(p)
    for p in ROOT.rglob("索引.md"):
        if p.is_file() and p.parent.name == "日志" and not skip_path(p):
            indexes.append(p)
    return agents, indexes


def run_intel(errors: list[str]) -> None:
    script = ROOT / "AI间交流" / "check_intel.py"
    if not script.is_file():
        return
    proc = subprocess.run([sys.executable, str(script)], cwd=ROOT, capture_output=True)
    if proc.returncode != 0:
        out = proc.stdout.decode("utf-8", "replace").strip()
        err = proc.stderr.decode("utf-8", "replace").strip()
        tail = "\n".join((out + "\n" + err).strip().splitlines()[-20:])
        errors.append("check_intel.py 失败：\n" + tail)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--staged", action="store_true", help="只查本次 staged 的 AGENTS/日志/01/99")
    parser.add_argument("--all", action="store_true", help="全仓检查（迁移期会报旧超限文件）")
    parser.add_argument("--file", action="append", default=[], help="只查指定文件，可重复")
    parser.add_argument("--no-intel", action="store_true", help="不调用 check_intel.py")
    args = parser.parse_args()

    errors: list[str] = []
    para_seen: dict[str, tuple[Path, int]] = {}
    seen: set[Path] = set()

    if args.file:
        for raw in args.file:
            p = Path(raw)
            if not p.is_absolute():
                p = ROOT / p
            check_one(p, errors, seen, para_seen)
    elif args.staged:
        paths = staged_paths(errors)
        for p in paths:
            check_one(p, errors, seen, para_seen)
        if not args.no_intel:
            run_intel(errors)
    else:
        agents, indexes = all_paths()
        for p in agents:
            check_one(p, errors, seen, para_seen)
        for idx in indexes:
            check_logs_for_dir(idx.parent, errors, seen)
        if not args.no_intel:
            run_intel(errors)

    if errors:
        print(f"FAIL: {len(errors)} 项")
        for e in errors:
            print(" - " + e)
        return 1
    print("OK: AGENTS/日志索引/详情格式通过。")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
