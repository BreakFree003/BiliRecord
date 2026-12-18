"""可中止子进程：取消/超时要杀掉整个进程组，正常路径保留输出。"""

import subprocess
import sys
import threading
import time

import pytest

from bilirec.post import proc


def test_run_capture_returns_output_on_success():
    result = proc.run_capture(
        [sys.executable, "-c", "print('out'); print('err', file=__import__('sys').stderr)"],
        timeout=5, cancel=threading.Event())
    assert result.returncode == 0
    assert result.stdout.strip() == "out"
    assert result.stderr.strip() == "err"


def test_run_capture_cancel_kills_process_group_promptly():
    cancel = threading.Event()
    timer = threading.Timer(0.2, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(proc.Canceled):
            proc.run_capture(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                timeout=30, cancel=cancel)
    finally:
        timer.cancel()
    assert time.monotonic() - started < 3.0


def test_run_capture_timeout_kills_process():
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        proc.run_capture(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            timeout=0.2, cancel=threading.Event())
    assert time.monotonic() - started < 3.0


def test_kill_tree_kills_nested_new_session_child(tmp_path):
    """ASR/pi 用 start_new_session 另起进程组，单杀 job pgid 不够。"""
    import subprocess

    from bilirec.post import proc

    pidfile = tmp_path / "child.pid"
    parent = subprocess.Popen(
        [sys.executable, "-c",
         "import subprocess, sys, time; "
         "p = subprocess.Popen([sys.executable, '-c', "
         "'import os,sys,time; open(sys.argv[1], \"w\").write(str(os.getpid())); "
         "time.sleep(60)', sys.argv[1]], start_new_session=True); "
         "time.sleep(60)", str(pidfile)],
        start_new_session=True)
    try:
        deadline = time.monotonic() + 5
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        child_pid = int(pidfile.read_text().strip())
        assert proc.pid_alive(child_pid)
        proc.kill_tree(parent.pid)
        parent.wait(timeout=3)
        deadline = time.monotonic() + 3
        while proc.pid_alive(child_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not proc.pid_alive(child_pid)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()
