#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""github_sync.py — 把工作区项目镜像到 GitHub（文档/代码镜像，排除大资料目录）。

口径（2026-11-29 定，见 情报/05_协议与文档.md）：
  - 本地 git 仓库是唯一权威源；GitHub 只是「文档与代码」镜像。
  - 排除路径：Database/、武器臂三维模型/、实验/（厂商资料、三维模型、实验原始数据不入公开仓库）。
  - 机制：裸克隆本地仓库 → git filter-repo 排除上述路径 → 强制推送 main。
    镜像提交的作者/时间/信息与原提交一致；sha 因树被过滤而不同，不参与回查。

用法：
  python AI间交流/github_sync.py             # 过滤后推送
  python AI间交流/github_sync.py --dry-run   # 只过滤与比对，不推送
  python AI间交流/github_sync.py --no-proxy  # 直连（GitHub 通常需要代理）

要求：git、Python 3、gh CLI 已登录（提供 https 凭据）、代理 127.0.0.1:7890 可用。
"""

from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REMOTE = "https://github.com/NOZOMU-39/Arm-for-GO2.git"
DEFAULT_MIRROR = Path(r"E:\CodexCache\gh-sync\local.git")
EXCLUDES = ["Database/", "武器臂三维模型/", "实验/"]
FILTER_REPO_URL = "https://raw.githubusercontent.com/newren/git-filter-repo/main/git-filter-repo"


def run(cmd, cwd=None, env=None, check=True):
    print("$ " + " ".join(str(c) for c in cmd), flush=True)
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip()
    if out:
        print(out)
    if err:
        print(err, file=sys.stderr)
    if check and p.returncode != 0:
        raise SystemExit(f"命令失败（{p.returncode}）：{cmd[0]}")
    return out


def ensure_filter_repo(tmp: Path, proxy: str | None):
    p = subprocess.run([sys.executable, "-c", "import git_filter_repo, sys; sys.stdout.write(git_filter_repo.__file__)"],
                       capture_output=True, text=True)
    if p.returncode == 0:
        return [sys.executable, p.stdout.strip()]
    exe = shutil.which("git-filter-repo")
    if exe:
        return [exe]
    dst = tmp / "git-filter-repo"
    if not dst.exists():
        print(f"下载 git-filter-repo → {dst}")
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy}) if proxy else urllib.request.ProxyHandler({})
        opener = urllib.request.build_opener(handler)
        with opener.open(FILTER_REPO_URL, timeout=180) as r, open(dst, "wb") as f:
            shutil.copyfileobj(r, f)
    return [sys.executable, str(dst)]


def force_rmtree(path: Path) -> None:
    """Windows 下 git 对象是只读的，shutil.rmtree 会半途失败；先清只读再删，最后退回系统命令。"""
    if not path.exists():
        return

    def on_error(func, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            pass

    shutil.rmtree(path, onerror=on_error)
    if path.exists():
        subprocess.run(["cmd", "/c", "rmdir", "/s", "/q", str(path)], capture_output=True)


def count_lines(text: str) -> int:
    return len([x for x in text.splitlines() if x.strip()])


def main() -> int:
    ap = argparse.ArgumentParser(description="把工作区项目镜像到 GitHub（排除 Database/、武器臂三维模型/、实验/）。")
    ap.add_argument("--remote", default=DEFAULT_REMOTE, help="远程仓库 URL")
    ap.add_argument("--mirror", default=str(DEFAULT_MIRROR), help="镜像裸库目录")
    ap.add_argument("--proxy", default="http://127.0.0.1:7890", help="HTTP/HTTPS 代理")
    ap.add_argument("--no-proxy", action="store_true", help="不使用代理")
    ap.add_argument("--dry-run", action="store_true", help="只过滤与比对，不推送")
    args = ap.parse_args()

    proxy = None if args.no_proxy else args.proxy
    proxy_args = ["-c", f"http.proxy={proxy}", "-c", f"https.proxy={proxy}"] if proxy else []
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    mirror = Path(args.mirror)
    tmp = Path(tempfile.gettempdir()) / "dsh" / "gh-sync"
    tmp.mkdir(parents=True, exist_ok=True)

    if not (REPO_ROOT / ".git").exists():
        raise SystemExit(f"找不到 git 仓库：{REPO_ROOT}")

    filter_cmd = ensure_filter_repo(tmp, proxy)
    exclude_file = tmp / "exclude.txt"
    exclude_file.write_text("\n".join(EXCLUDES) + "\n", encoding="utf-8")

    if mirror.exists():
        print(f"清理旧镜像：{mirror}")
        force_rmtree(mirror)
    if mirror.exists():
        raise SystemExit(f"旧镜像删不掉（可能被占用）：{mirror}")

    mirror.parent.mkdir(parents=True, exist_ok=True)
    same_drive = str(mirror.drive).upper() == str(REPO_ROOT.drive).upper()
    print(f"克隆本地仓库 → {mirror}（{'同卷硬链接' if same_drive else '跨卷复制'}）")
    run(["git", "clone", "--bare", "--local" if same_drive else "--no-hardlinks", str(REPO_ROOT), str(mirror)])

    print("过滤路径：排除 " + "、".join(x.rstrip("/") for x in EXCLUDES))
    run(filter_cmd + ["--force", "--refs", "main", "--paths-from-file", str(exclude_file), "--invert-paths"],
        cwd=str(mirror), env=env)

    local_tip = run(["git", "rev-parse", "main"], cwd=str(mirror)).strip()
    commits = run(["git", "rev-list", "--count", "main"], cwd=str(mirror)).strip()
    files = run(["git", "ls-tree", "-r", "--name-only", "main"], cwd=str(mirror))
    print(f"镜像 HEAD={local_tip[:12]} 提交={commits} 文件={count_lines(files)}")

    ls = run(["git", *proxy_args, "ls-remote", args.remote, "refs/heads/main"], cwd=str(mirror), check=False)
    remote_tip = ls.split()[0] if ls.strip() else ""
    print(f"远程 HEAD={remote_tip[:12] if remote_tip else '(空仓库)'}")
    if remote_tip == local_tip:
        print("结论：远程已是最新，无需推送。")
        return 0
    if args.dry_run:
        print("结论：dry-run，未推送。")
        return 0

    print("强制推送 main …")
    run(["git", *proxy_args, "push", "--force", args.remote, "main:main"], cwd=str(mirror), env=env)
    print(f"完成：远程 main → {local_tip}（提交 {commits} 条）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
