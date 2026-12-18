"""桌面通知：程序性错误（后处理失败等）通知到人，由人工处理。

只在 macOS 上用 osascript 弹系统通知；发不出去只记日志，不影响录制。
"""

import json
import subprocess


def desktop(title, message, log=None):
    script = (
        f"display notification {json.dumps(message, ensure_ascii=False)} "
        f"with title {json.dumps('BiliRecord', ensure_ascii=False)} "
        f"subtitle {json.dumps(title, ensure_ascii=False)}"
    )
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        if log is not None:
            log(f"notify: 发送失败 {type(e).__name__}: {e}", "WARN")
