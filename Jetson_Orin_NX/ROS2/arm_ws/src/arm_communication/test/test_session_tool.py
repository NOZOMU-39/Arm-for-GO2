# -*- coding: utf-8 -*-
"""session_tool 离线自检：list / keep / quota / prune 的目录语义。

不碰总线、不依赖 ROS，用临时目录造假会话即可：
    python -m pytest test/test_session_tool.py -q
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arm_communication.recorder import KEEP_MARKER
from arm_communication.session_tool import main


def _mk(root: Path, name: str, size: int) -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "motors.bin").write_bytes(b"\0" * size)
    (d / "session.json").write_text(json.dumps({"tag": name, "duration_s": 1.0}), encoding="utf-8")
    return d


def test_list_and_keep(tmp_path, capsys):
    _mk(tmp_path, "2026-01-01T00-00-00_a", 1000)
    _mk(tmp_path, "2026-01-01T00-01-00_b", 1000)
    assert main(["--root", str(tmp_path), "list"]) == 0
    out = capsys.readouterr().out
    assert "2026-01-01T00-00-00_a" in out and "合计" in out

    assert main(["--root", str(tmp_path), "keep", "2026-01-01T00-01-00_b"]) == 0
    assert (tmp_path / "2026-01-01T00-01-00_b" / KEEP_MARKER).exists()
    # 前缀唯一时可简写
    assert main(["--root", str(tmp_path), "keep", "2026-01-01T00-01", "--off"]) == 0
    assert not (tmp_path / "2026-01-01T00-01-00_b" / KEEP_MARKER).exists()


def test_prune_respects_keep(tmp_path):
    # 三个会话各 40 MB；配额 0.1 GB → 90% = 90 MB，必须删到剩 ≤90 MB
    a = _mk(tmp_path, "2026-01-01T00-00-00_a", 40 * 1024 * 1024)
    b = _mk(tmp_path, "2026-01-01T00-01-00_b", 40 * 1024 * 1024)
    c = _mk(tmp_path, "2026-01-01T00-02-00_c", 40 * 1024 * 1024)
    (a / KEEP_MARKER).write_text("keep\n", encoding="utf-8")

    # dry-run 不删
    assert main(["--root", str(tmp_path), "--quota-gib", "0.1", "prune", "--dry-run"]) == 0
    assert a.exists() and b.exists() and c.exists()

    assert main(["--root", str(tmp_path), "--quota-gib", "0.1", "prune"]) == 0
    assert a.exists(), "保留的会话不能被删"
    assert not b.exists(), "最旧的未保留会话应被删"
    assert c.exists(), "删掉一个后已回到 90% 阈值以内，不该继续删"


def test_quota_report(tmp_path, capsys):
    _mk(tmp_path, "2026-01-01T00-00-00_a", 10 * 1024 * 1024)
    assert main(["--root", str(tmp_path), "--quota-gib", "0.1", "quota"]) == 0
    out = capsys.readouterr().out
    assert "已用" in out and "可被删" in out


def test_internal_dirs_are_ignored(tmp_path, capsys):
    """`_blackbox` 这类内部目录不列、不参与配额清理。"""
    _mk(tmp_path, "2026-01-01T00-00-00_a", 1000)
    bb = tmp_path / "_blackbox"
    bb.mkdir()
    (bb / "motors.bin").write_bytes(b"\0" * 4096)
    assert main(["--root", str(tmp_path), "list"]) == 0
    out = capsys.readouterr().out
    assert "_blackbox" not in out
    assert main(["--root", str(tmp_path), "--quota-gib", "0.1", "prune"]) == 0
    assert bb.exists(), "内部目录不能被配额清理删掉"


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        test_list_and_keep(Path(td))
        print("ok  list/keep")
    with tempfile.TemporaryDirectory() as td:
        test_prune_respects_keep(Path(td))
        print("ok  prune")
    with tempfile.TemporaryDirectory() as td:
        test_quota_report(Path(td))
        print("ok  quota")
    print("ALL PASS")
