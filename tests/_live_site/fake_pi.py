#!/usr/bin/env python3
"""E2E 用假 pi：按真实 pi CLI 参数写 analysis.md / toc.txt 并输出 agent_end NDJSON。

真实调用形状（见 bilirec/post/pi_agent.py::_build_command）::

    pi --print --mode json --provider P --model M [--thinking X] \\
       --no-context-files --no-extensions ... --tools read,bash,edit,write \\
       --system-prompt ... --append-system-prompt ... \\
       --session-dir DIR --session-id SID "<task_message>"

本脚本只做三件事：
1. 从 task message 里解析 anchored.txt / toc.txt / analysis.md 路径、视频时长与
   正文预算（与 analyze.build_analysis_task_message 的文案一致）；
2. 读 anchored.txt 的真实字幕行首时间，生成 1–6 个覆盖全片的话题，写出满足
   ``outline_checks.check_artifacts`` / ``analyze`` 契约的 analysis.md（正文不带
   代码补的 H1 头部，以 ``## 本期核心判断`` 开头）与 toc.txt；
3. 往 stdout 打印 ``agent_end`` NDJSON（最后一条 assistant 消息带最终文本，
   两条 assistant 消息的 usage 累计对齐真实验收量级），退出码 0。

不联网、不调用模型、不写仓库；journal 追加 ``source=fake_pi, op=pi``。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

SITE_DIR = Path(__file__).resolve().parent
if str(SITE_DIR) not in sys.path:
    sys.path.insert(0, str(SITE_DIR))

from _live_post_mock import append_journal  # noqa: E402

DEFAULT_MD_BUDGET = 20000
MAX_TOPICS = 6

_THEMES = (
    "开场与本期主题",
    "核心议题展开",
    "关键案例拆解",
    "数据与事实核对",
    "争议点回应",
    "后续安排与收尾",
)


def _mmss(sec) -> str:
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        sec = 0
    if sec < 0:
        sec = 0
    if sec >= 3600:
        hours, rem = divmod(sec, 3600)
        minutes, seconds = divmod(rem, 60)
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    minutes, seconds = divmod(sec, 60)
    return f"{minutes:02d}:{seconds:02d}"


def _parse_ts(text: str) -> int:
    parts = str(text).strip().split(":")
    if len(parts) == 2:
        return int(float(parts[0])) * 60 + int(float(parts[1]))
    if len(parts) == 3:
        return int(float(parts[0])) * 3600 + int(float(parts[1])) * 60 + int(float(parts[2]))
    return int(float(parts[0]))


def _parse_duration(text: str) -> int:
    text = str(text or "").strip()
    if ":" in text:
        return _parse_ts(text)
    return int(float(text))


def _parse_task(task: str):
    toc_match = re.search(r"^-\s+(.+?)（目录评论 TOC）\s*$", task, re.MULTILINE)
    md_match = re.search(r"^-\s+(.+?)（详细分析文档）\s*$", task, re.MULTILINE)
    anchored_match = re.search(r"按时间戳区间分段读）：\s*\n\s*([^\n]+)", task)
    duration_match = re.search(r"^视频时长：\s*(\S+)\s*$", task, re.MULTILINE)
    budget_match = re.search(r"正文预算\s*≤\s*(\d+)\s*字", task)
    line_count_match = re.search(r"共\s*(\d+)\s*行", task)
    missing = []
    if not toc_match:
        missing.append("toc_path")
    if not md_match:
        missing.append("md_path")
    if not anchored_match:
        missing.append("anchored_path")
    if not duration_match:
        missing.append("duration")
    if missing:
        raise ValueError(f"task message 缺少字段: {', '.join(missing)}")
    return {
        "toc_path": Path(toc_match.group(1).strip()),
        "md_path": Path(md_match.group(1).strip()),
        "anchored_path": Path(anchored_match.group(1).strip()),
        "duration_str": duration_match.group(1).strip(),
        "duration_sec": max(1, _parse_duration(duration_match.group(1))),
        "md_budget": int(budget_match.group(1)) if budget_match else DEFAULT_MD_BUDGET,
        "line_count": int(line_count_match.group(1)) if line_count_match else None,
    }


def _read_anchors(anchored_path: Path):
    try:
        text = anchored_path.read_text(encoding="utf-8")
    except OSError:
        return []
    times = set()
    for match in re.finditer(r"^\[(\d+:\d{2}(?::\d{2})?)\]", text, re.MULTILINE):
        try:
            times.add(_parse_ts(match.group(1)))
        except ValueError:
            continue
    return sorted(times)


def _choose_boundaries(anchors, duration_sec):
    # 末个锚点之后的时段归最后一个话题，end 用视频时长（吸附时 10s 内会落到末尾锚点，
    # 所以最后话题起点取倒数第二个锚点，避免 start == end）。
    candidates = [sec for sec in anchors[:-1] if 0 <= sec < duration_sec]
    if not candidates:
        candidates = [0]
    if len(candidates) > MAX_TOPICS:
        last = len(candidates) - 1
        picked = sorted(
            {
                round(i * last / (MAX_TOPICS - 1))
                for i in range(MAX_TOPICS)
            }
        )
        candidates = [candidates[i] for i in picked]
    return candidates


def _build_topics(anchors, duration_sec):
    starts = _choose_boundaries(anchors, duration_sec)
    topics = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else duration_sec
        if end <= start:
            end = min(duration_sec, start + 1)
        if end <= start:
            end = start + 1
        theme = _THEMES[index % len(_THEMES)]
        title = f"测试话题{index + 1}：{theme}"
        topics.append(
            {
                "start_sec": start,
                "end_sec": end,
                "start": _mmss(start),
                "end": _mmss(end),
                "title": title,
                "core": f"本段聚焦{theme}，覆盖字幕锚点 {_mmss(start)} 至 {_mmss(end)}。",
            }
        )
    return topics


def _build_md(topics, duration_sec):
    lines = [
        "## 本期核心判断",
        f"- 本场为端到端测试直播录像（时长 {_mmss(duration_sec)}），"
        "用于验证真实 workflow / upload / publish / transcribe / analyze 链路。",
        "- 核心判断：外部服务替身下应完整产出目录评论、笔记与飞书兜底，"
        "最终落到 note_fallback_published。",
        "",
    ]
    for index, topic in enumerate(topics):
        lines += [
            f"## [{topic['start']} - {topic['end']}] {topic['title']}",
            f"**核心观点**：{topic['core']}",
            "",
            f"- 依据字幕锚点 {topic['start']} 至 {topic['end']} 的讲解整理本段要点。",
            f"- 第 {index + 1} 个话题边界与字幕行首对齐，内容非空，"
            "供目录评论、笔记与飞书文档使用。",
            "",
        ]
    return "\n".join(lines).rstrip() + "\n"


def _build_toc(topics):
    return "\n".join(f"{topic['start']} {topic['title']}" for topic in topics) + "\n"


def _write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _self_check(anchored_path, toc_path, md_path, duration_sec, md_budget):
    """复用真实 check_artifacts 判据；仓库不在 sys.path 时跳过（仅冒烟便利）。"""
    try:
        from bilirec.post.outline_checks import check_artifacts
    except Exception:
        return []
    report = check_artifacts(
        toc_path=toc_path,
        md_path=md_path,
        duration_sec=duration_sec,
        max_md_chars=md_budget,
        anchored_path=anchored_path,
    )
    return list(report.errors)


def _events(summary_text: str):
    # 两条 assistant 消息：usage 累计 input=185028 / output=44716 / cacheRead=5202304，
    # 与 2026-12-17 真实验收的 pi 用量同量级，让 _log_summary / estimate_cost_cny 有数可算。
    messages = [
        {
            "role": "assistant",
            "content": [
                {"type": "toolCall", "name": "read",
                 "args": {"path": "anchored.txt"}},
                {"type": "toolCall", "name": "write",
                 "args": {"path": "analysis.md"}},
            ],
            "usage": {
                "input": 120000,
                "output": 9000,
                "cacheRead": 2500000,
                "totalTokens": 2509000,
                "cost": {"total": 0.0, "currency": "USD"},
            },
            "stopReason": "toolUse",
        },
        {
            "role": "assistant",
            "content": [{"type": "text", "text": summary_text}],
            "usage": {
                "input": 65028,
                "output": 35716,
                "cacheRead": 2702304,
                "totalTokens": 2767352,
                "cost": {"total": 0.0, "currency": "USD"},
            },
            "stopReason": "stop",
        },
    ]
    return [
        {"type": "session", "version": 3},
        {"type": "message_start", "message": {"role": "user", "content": []}},
        {"type": "agent_end", "messages": messages, "willRetry": False},
    ]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="E2E 假 pi（pi CLI 参数形状）")
    parser.add_argument("task", nargs="*", help="分析任务消息（最后一个位置参数）")
    parser.add_argument("--print", action="store_true")
    parser.add_argument("--mode", default="")
    parser.add_argument("--provider", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--thinking", default="")
    parser.add_argument("--no-context-files", action="store_true")
    parser.add_argument("--no-extensions", action="store_true")
    parser.add_argument("--extension", action="append", default=[])
    parser.add_argument("--no-skills", action="store_true")
    parser.add_argument("--no-prompt-templates", action="store_true")
    parser.add_argument("--tools", default="")
    parser.add_argument("--system-prompt", default="")
    parser.add_argument("--append-system-prompt", default="")
    parser.add_argument("--session-dir", default="")
    parser.add_argument("--session-id", default="")
    args, unknown = parser.parse_known_args(argv)

    task = args.task[-1] if args.task else ""
    if not task.strip():
        print("fake_pi: 缺少 task message", file=sys.stderr)
        return 2
    try:
        parsed = _parse_task(task)
    except ValueError as exc:
        print(f"fake_pi: {exc}", file=sys.stderr)
        return 3

    anchors = _read_anchors(parsed["anchored_path"])
    topics = _build_topics(anchors, parsed["duration_sec"])
    md = _build_md(topics, parsed["duration_sec"])
    toc = _build_toc(topics)
    md_path, toc_path = parsed["md_path"], parsed["toc_path"]
    try:
        _write_text(md_path, md)
        _write_text(toc_path, toc)
    except OSError as exc:
        print(f"fake_pi: 写产物失败: {exc}", file=sys.stderr)
        return 4

    errors = _self_check(
        parsed["anchored_path"], toc_path, md_path,
        parsed["duration_sec"], parsed["md_budget"],
    )
    if errors:
        print("fake_pi: 产物自检失败: " + "；".join(errors), file=sys.stderr)
        return 5

    session_file = ""
    if args.session_dir and args.session_id:
        try:
            safe_id = re.sub(r"[^0-9A-Za-z_.-]", "_", args.session_id)
            session_dir = Path(args.session_dir)
            session_dir.mkdir(parents=True, exist_ok=True)
            path = session_dir / f"{safe_id}.json"
            path.write_text(
                json.dumps(
                    {
                        "id": args.session_id,
                        "model": args.model,
                        "provider": args.provider,
                        "created_at": int(time.time()),
                        "topics": len(topics),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            session_file = str(path)
        except OSError:
            session_file = ""

    summary = (
        f"已生成分析产物：{len(topics)} 个话题，analysis.md {len(md)} 字，"
        f"toc.txt {len(toc)} 字。"
    )
    append_journal(
        {
            "ts": round(time.time(), 3),
            "source": "fake_pi",
            "op": "pi",
            "ok": True,
            "request": {
                "session_id": args.session_id,
                "session_dir": args.session_dir,
                "provider": args.provider,
                "model": args.model,
                "thinking": args.thinking,
                "tools": args.tools,
                "extensions": list(args.extension or []),
                "print": bool(args.print),
                "mode": args.mode,
                "cwd": os.getcwd(),
                "task_chars": len(task),
                "anchored_path": str(parsed["anchored_path"]),
                "md_path": str(md_path),
                "toc_path": str(toc_path),
                "duration": parsed["duration_str"],
                "md_budget": parsed["md_budget"],
                "line_count": parsed["line_count"],
            },
            "response": {
                "md_path": str(md_path),
                "toc_path": str(toc_path),
                "md_chars": len(md),
                "toc_chars": len(toc),
                "topics": [
                    {"start": t["start"], "end": t["end"], "title": t["title"]}
                    for t in topics
                ],
                "anchors": len(anchors),
                "session_file": session_file,
                "text": summary,
            },
        }
    )

    out = "".join(
        json.dumps(event, ensure_ascii=False) + "\n" for event in _events(summary)
    )
    sys.stdout.write(out)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
