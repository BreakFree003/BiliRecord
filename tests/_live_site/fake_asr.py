#!/usr/bin/env python3
"""E2E 用假 ASR：按 mlx-qwen3-asr 的 CLI 形状生成覆盖视频时长的合法 SRT。

真实调用形状（见 bilirec/post/transcribe.py）::

    <asr_bin> <video> --model M --language L --output-format srt \\
        --output-dir DIR --quiet

本脚本不读音频、不联网、不加载模型：读视频时长（优先仓库的
``bilirec.record.media_duration``，退而求其次 ffprobe），按 4 秒间隔生成
覆盖全片的字幕条目，写到 ``<output-dir>/<video.stem>.srt``，随后由真实
``transcribe.run_transcribe`` 改名为 ``<video>.srt`` 并交给真实
``merge_srt_file`` / ``analyze`` 流程。

生成的条目特点：
- 每条 3.2 秒、条间 0.8 秒空隙（> merge 的 0.2 秒无条件合并阈值），文本长度
  大于 3 字，避免被 ``merge_srt_file`` 合并成超长条目；
- 文本按序号变化，不会触发 ``find_repetition`` 的重复循环判据；
- 末条结束时间贴近视频时长，满足 ``srt_is_usable`` 与字幕裁剪口径。

journal（``BILIREC_E2E_POST_JOURNAL``）追加一条 ``source=fake_asr, op=asr``。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

SITE_DIR = Path(__file__).resolve().parent
if str(SITE_DIR) not in sys.path:
    sys.path.insert(0, str(SITE_DIR))

from _live_post_mock import append_journal  # noqa: E402

INTERVAL_SECONDS = 4.0
CUE_SECONDS = 3.2

_TEMPLATES = (
    "这是第 {n} 段测试字幕，用于验证直播录像后处理的端到端链路。",
    "本段继续模拟直播讲解内容，编号 {n}，时间轴保持连续覆盖。",
    "接下来补充一段口播要点，编号 {n}，供分析轨道生成话题提纲。",
    "本段用于校验字幕合并、目录评论与视频字幕上传的真实代码路径，编号 {n}。",
)


def _fmt_ts(seconds: float) -> str:
    total_ms = int(round(max(0.0, float(seconds)) * 1000))
    hours, rem = divmod(total_ms, 3600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def _duration_from_repo(video: Path) -> float:
    try:
        from bilirec.record import media_duration
    except Exception:
        return 0.0
    try:
        return float(media_duration(str(video)) or 0.0)
    except Exception:
        return 0.0


def _duration_from_ffprobe(video: Path) -> float:
    exe = shutil.which("ffprobe")
    if not exe:
        return 0.0
    try:
        proc = subprocess.run(
            [
                exe, "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(video),
            ],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return 0.0
    if proc.returncode != 0:
        return 0.0
    try:
        return float((proc.stdout or "").strip().splitlines()[0])
    except (ValueError, IndexError):
        return 0.0


def _video_duration(video: Path) -> float:
    override = os.environ.get("BILIREC_E2E_ASR_DURATION")
    if override:
        return float(override)
    duration = _duration_from_repo(video)
    if duration <= 0:
        duration = _duration_from_ffprobe(video)
    return duration


def _build_entries(duration: float):
    entries = []
    start = 0.0
    index = 0
    while start < duration - 0.05:
        end = min(start + CUE_SECONDS, duration)
        if end - start < 0.5:
            end = min(duration, start + 0.5)
        text = _TEMPLATES[index % len(_TEMPLATES)].format(n=index + 1)
        entries.append((index + 1, f"{_fmt_ts(start)} --> {_fmt_ts(end)}", text))
        index += 1
        start += INTERVAL_SECONDS
    return entries


def _write_srt(path: Path, entries) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n\n".join(f"{idx}\n{span}\n{body}" for idx, span, body in entries) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="E2E 假 ASR（mlx-qwen3-asr CLI 形状）")
    parser.add_argument("audio", help="视频文件路径")
    parser.add_argument("--model", default="")
    parser.add_argument("--language", default="Chinese")
    parser.add_argument("--output-format", default="srt")
    parser.add_argument("--output-dir", default="")
    parser.add_argument("--quiet", action="store_true")
    args, _unknown = parser.parse_known_args(argv)

    video = Path(args.audio)
    if not video.is_file():
        print(f"fake_asr: 视频文件不存在: {video}", file=sys.stderr)
        return 2
    duration = _video_duration(video)
    if duration <= 0:
        print(f"fake_asr: 读不出视频时长: {video}", file=sys.stderr)
        return 3
    entries = _build_entries(duration)
    if not entries:
        print(f"fake_asr: 时长为 0，无法生成字幕: {video}", file=sys.stderr)
        return 4
    output_dir = Path(args.output_dir) if args.output_dir else video.parent
    target = output_dir / f"{video.stem}.srt"
    try:
        _write_srt(target, entries)
    except OSError as exc:
        print(f"fake_asr: 写 SRT 失败: {exc}", file=sys.stderr)
        return 5

    last_end = entries[-1][1].split("-->")[1].strip()
    append_journal(
        {
            "ts": round(time.time(), 3),
            "source": "fake_asr",
            "op": "asr",
            "ok": True,
            "request": {
                "audio": str(video),
                "model": args.model,
                "language": args.language,
                "output_format": args.output_format,
                "output_dir": str(output_dir),
                "quiet": bool(args.quiet),
            },
            "response": {
                "srt": str(target),
                "entries": len(entries),
                "duration_sec": round(duration, 3),
                "last_end": last_end,
            },
        }
    )
    if not args.quiet:
        print(str(target))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
