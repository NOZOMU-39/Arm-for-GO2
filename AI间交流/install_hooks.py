#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安装版本化 pre-commit：把 core.hooksPath 指向 AI间交流/git-hooks。

用法：
    python AI间交流/install_hooks.py
卸载：
    git config --local --unset core.hooksPath
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    try:
        subprocess.run(
            ["git", "-C", str(ROOT), "config", "--local", "core.hooksPath", "AI间交流/git-hooks"],
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"安装失败：{exc}")
        return 1
    print("OK: core.hooksPath = AI间交流/git-hooks")
    print("卸载：git config --local --unset core.hooksPath")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
