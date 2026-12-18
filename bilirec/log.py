"""统一的日志格式：墙钟日期时间 + 级别 + 一条消息。

默认往 stdout 打，由调用方决定重定向到哪；`--json` 这类机器可读模式在
`setup(to_stderr=True)` 后改走 stderr，保证 stdout 只有一条结果 JSON。
级别用 INFO / WARN / ERR 三个词，grep 的时候按级别或按 `source:`、`encoder:`、
`client:` 这些前缀过滤。
"""

import logging
import re
import sys
import time

_to_stderr = False

# CDN 播放地址带签名查询串；异常里整条 URL 带进来，日志只保留路径。
_URL_QUERY_RE = re.compile(r"(https?://[^\s'\"<>]+)\?[^\s'\"<>]*")


def redact_urls(text):
    return _URL_QUERY_RE.sub(r"\1?<redacted>", text)


def setup(level=logging.INFO, to_stderr=False):
    """把标准 logging（bili.py 里的 warning）也接到同一套格式上，只配一次。

    `to_stderr=True` 时自定义 `log()` 与标准 logging 都改走 stderr，
    给 `--json`/`--status --json` 这类要求 stdout 只有 JSON 的调用方用。
    每次调用都会更新日志流（测试里同一进程会多次进 main）。
    """
    global _to_stderr
    _to_stderr = bool(to_stderr)
    root = logging.getLogger()
    if root.handlers:
        return
    handler = logging.StreamHandler(sys.stderr if to_stderr else sys.stdout)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-4s %(name)s: %(message)s", datefmt="%H:%M:%S"))
    root.addHandler(handler)
    root.setLevel(level)


def log(msg, level="INFO"):
    stream = sys.stderr if _to_stderr else sys.stdout
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {level:<4} {redact_urls(msg)}",
          file=stream, flush=True)
