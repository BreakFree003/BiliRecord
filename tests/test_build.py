"""构建标识与场次标识：日志和 meta 靠它追溯「跑的是哪份代码、哪一次进程」。"""

import os
import subprocess
import sys

import pytest

from bilirec import build

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(repo), *args],
        check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.py").write_text("x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def head_short(repo):
    return git(repo, "rev-parse", "--short", "HEAD")


def test_build_label_is_the_commit_short_hash(repo, monkeypatch):
    monkeypatch.delenv("BILIREC_BUILD", raising=False)
    assert build.build_label(repo) == head_short(repo)


def test_build_label_marks_dirty_only_for_tracked_changes(repo, monkeypatch):
    """只改未跟踪文件不算 dirty：`git status --porcelain --untracked-files=no`。"""
    monkeypatch.delenv("BILIREC_BUILD", raising=False)
    (repo / "untracked.py").write_text("y = 1\n")
    assert build.build_label(repo) == head_short(repo)

    (repo / "a.py").write_text("x = 2\n")
    assert build.build_label(repo) == head_short(repo) + "-dirty"


def test_build_label_override_wins(monkeypatch):
    monkeypatch.setenv("BILIREC_BUILD", "release-2026-12-13")
    assert build.build_label() == "release-2026-12-13"


def test_build_label_unknown_without_git(tmp_path, monkeypatch):
    monkeypatch.delenv("BILIREC_BUILD", raising=False)
    assert build.build_label(tmp_path) == "unknown"


def test_session_id_is_stable_within_a_process():
    first = build.session_id()
    assert first == build.session_id()
    assert first.startswith(f"{os.getpid()}-")


def test_session_id_differs_between_processes():
    code = "from bilirec.build import session_id; print(session_id())"
    first = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                           capture_output=True, text=True, check=True).stdout.strip()
    second = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                            capture_output=True, text=True, check=True).stdout.strip()
    assert first and second and first != second
