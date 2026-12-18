import os
import subprocess
import time
from pathlib import Path

_SESSION_ID = None
# 进程启动时刻取模块导入时间：daemon 起来第一件事就是 import build，误差毫秒级。
_PROCESS_STARTED_AT = time.time()


def _git(root, *args):
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def session_id():
    """本次进程的场次标识：pid + 进程启动时间。

    只靠 pid 不够：daemon 进程活几天，重启后 pid 会复用；只靠时间也不够：
    两个房间同一个进程。pid + 启动时间才能唯一对上「这一场是谁在录、录的哪份代码」。
    """
    global _SESSION_ID
    if _SESSION_ID is None:
        started = time.strftime("%Y%m%dT%H%M%S", time.localtime(_PROCESS_STARTED_AT))
        _SESSION_ID = f"{os.getpid()}-{started}"
    return _SESSION_ID


def build_label(root=None):
    override = os.environ.get("BILIREC_BUILD", "").strip()
    if override:
        return override
    root = Path(root or Path(__file__).resolve().parent.parent)
    revision = _git(root, "rev-parse", "--short", "HEAD")
    if not revision:
        return "unknown"
    dirty = bool(_git(root, "status", "--porcelain", "--untracked-files=no"))
    return f"{revision}{'-dirty' if dirty else ''}"
