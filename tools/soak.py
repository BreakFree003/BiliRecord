#!/usr/bin/env python3
"""长跑采样：按固定间隔记目标进程的 RSS、线程数、fd 数和子进程 RSS。

进程退出后打印一段汇总（RSS 最小/最大/最后、线程与 fd 的范围、采样时长），
用来判断长跑有没有内存/句柄/线程泄漏。macOS 的 `ps -o thcount` 不可用，线程
数走 `ps -M` 的行数。

    .venv/bin/python tools/soak.py --pid 12345 --label 德云色 --output /tmp/soak.csv
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path


def _ps(*args):
    try:
        out = subprocess.run(["ps", *args], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.strip()


def _threads(pid):
    lines = _ps("-M", "-p", str(pid)).splitlines()
    return max(0, len(lines) - 1)


def _fds(pid):
    try:
        out = subprocess.run(["lsof", "-p", str(pid)], capture_output=True,
                             text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return 0
    return max(0, len(out.splitlines()) - 1)


def _children(pid):
    out = _ps("-o", "pid=", "-P", str(pid))
    return [int(line.strip()) for line in out.splitlines() if line.strip()]


def _sample(pid):
    rss = _ps("-o", "rss=", "-p", str(pid))
    if not rss:
        return None
    child_rss = 0
    for child in _children(pid):
        raw = _ps("-o", "rss=", "-p", str(child))
        if raw:
            child_rss += int(raw)
    return {"ts": int(time.time()), "rss_kb": int(rss), "threads": _threads(pid),
            "fds": _fds(pid), "children_rss_kb": child_rss}


def _summary(rows, interval):
    if not rows:
        return {"samples": 0}
    rss = [r["rss_kb"] for r in rows]
    threads = [r["threads"] for r in rows]
    fds = [r["fds"] for r in rows]
    return {
        "samples": len(rows),
        "duration_seconds": rows[-1]["ts"] - rows[0]["ts"],
        "interval_seconds": interval,
        "rss_kb": {"min": min(rss), "max": max(rss), "last": rss[-1]},
        "threads": {"min": min(threads), "max": max(threads)},
        "fds": {"min": min(fds), "max": max(fds)},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="长跑采样")
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--interval", type=float, default=300)
    parser.add_argument("--output", default="/tmp/bilirec-soak.csv")
    parser.add_argument("--label", default="")
    parser.add_argument("--max-hours", type=float, default=0,
                        help="到点自动停，0 表示目标进程退出才停")
    args = parser.parse_args(argv)

    output = Path(args.output).expanduser()
    started = time.time()
    limit = args.max_hours * 3600 if args.max_hours > 0 else None
    with open(output, "w", encoding="utf-8") as fh:
        fh.write("ts,rss_kb,threads,fds,children_rss_kb\n")
        fh.flush()
        while True:
            row = _sample(args.pid)
            if row is None:
                break
            fh.write(",".join(str(row[key]) for key in
                              ("ts", "rss_kb", "threads", "fds",
                               "children_rss_kb")) + "\n")
            fh.flush()
            if limit is not None and time.time() - started >= limit:
                break
            time.sleep(args.interval)

    rows = []
    for line in output.read_text(encoding="utf-8").splitlines()[1:]:
        try:
            parts = [int(float(x)) for x in line.split(",")]
        except ValueError:
            continue
        rows.append(dict(zip(("ts", "rss_kb", "threads", "fds",
                              "children_rss_kb"), parts, strict=True)))
    summary = {"label": args.label, "pid": args.pid, "output": str(output),
               **_summary(rows, args.interval)}
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
