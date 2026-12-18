"""可中止的子进程执行：取消或超时时杀掉整个进程组。"""

import os
import signal
import subprocess
import time
from dataclasses import dataclass


class Canceled(Exception):
    pass


@dataclass
class Capture:
    returncode: int
    stdout: str
    stderr: str


def pid_alive(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _process_table():
    """pid -> (ppid, pgid)；拿不到 ps 时返回 None，调用方退回只杀 root 进程组。"""
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,pgid="], capture_output=True,
            text=True, timeout=5, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    table = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            pid, ppid, pgid = (int(parts[0]), int(parts[1]), int(parts[2]))
        except ValueError:
            continue
        table[pid] = (ppid, pgid)
    return table


def process_tree(pid):
    """返回 root 及全部后代 pid 集合、以及它们所在的进程组集合。

    ASR/pi 为了各自超时可杀会 setsid 到新进程组，单杀 job 的 pgid 杀不到它们；
    直接杀 job 前先把整棵进程树抓出来一起 SIGKILL。
    """
    root = int(pid)
    table = _process_table()
    if not table:
        return {root}, {root}
    children = {}
    for child, (parent, _pgid) in table.items():
        children.setdefault(parent, []).append(child)
    pids = set()
    stack = [root]
    while stack:
        current = stack.pop()
        if current in pids:
            continue
        pids.add(current)
        stack.extend(children.get(current, []))
    pgids = {table[p][1] for p in pids if p in table}
    pgids.add(root)
    return pids, pgids


def kill_tree(pid, sig=signal.SIGKILL):
    """直接杀掉 root 进程树（含嵌套进程组），复播/关机用 SIGKILL。"""
    try:
        pids, pgids = process_tree(pid)
    except (OSError, ValueError):
        pids, pgids = {int(pid)}, {int(pid)}
    # 先杀根进程组（阻止 job 再派生子进程），再杀已经抓到的后代及其进程组。
    try:
        os.killpg(int(pid), sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    for group in pgids:
        try:
            os.killpg(group, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    for target in pids:
        try:
            os.kill(target, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def process_started_at(pid):
    """进程启动的 epoch 秒；拿不到（已退出/ps 不可用）返回 None。"""
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    try:
        out = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "lstart="], capture_output=True,
            text=True, timeout=5, check=False, env=env,
        ).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not out:
        return None
    try:
        return time.mktime(time.strptime(" ".join(out.split()),
                                         "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


def process_command(pid):
    try:
        return subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "command="], capture_output=True,
            text=True, timeout=5, check=False,
        ).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def is_post_job_pid(pid):
    """避免 PID 复用后误杀无关进程：只认命令行里真是 post job 的进程。"""
    return "bilirec.post.job" in process_command(pid)


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
    try:
        proc.communicate(timeout=2.0)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass


def run_capture(cmd, *, timeout, cwd=None, cancel):
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel.is_set():
                _kill_group(proc)
                raise Canceled("canceled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_group(proc)
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                out, err = proc.communicate(timeout=min(0.2, remaining))
                return Capture(proc.returncode, out or "", err or "")
            except subprocess.TimeoutExpired:
                continue
    finally:
        if proc.poll() is None:
            _kill_group(proc)
