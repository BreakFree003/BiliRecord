"""产物自检命令（agent 在循环内跑，流水线最终校验共用同一函数）。

用法：
    python -m bilirec.post.check_artifacts <anchored.txt> <toc.txt> <analysis.md> <时长>

校验对象是 **agent 草稿**（analysis.md 不含代码补的头部）。对已发布文件跑会
因开头 `#` 被判「正文不要写文件头」，属预期。

时长支持 `5:17:34` / `1:30:00` / 秒数。有 error 时 exit 1；只有 WARN 时 exit 0。
"""

import argparse
import sys
from pathlib import Path

from .outline_checks import MAX_MD_CHARS, MAX_TOC_CHARS, check_artifacts
from .srt_utils import _parse_ts, format_mmss


def _duration_sec(text):
    text = text.strip()
    if ":" in text:
        return _parse_ts(text)
    return int(float(text))


def main(argv=None):
    parser = argparse.ArgumentParser(description="校验 analysis.md / toc.txt 的硬契约")
    parser.add_argument("anchored", help="落盘的字幕锚文本（用于边界提醒）")
    parser.add_argument("toc", help="目录评论 TOC 文件")
    parser.add_argument("md", help="详细分析文档")
    parser.add_argument("duration", help="视频时长（MM:SS / HH:MM:SS / 秒）")
    parser.add_argument("--max-md-chars", type=int, default=MAX_MD_CHARS)
    args = parser.parse_args(argv)

    duration_sec = _duration_sec(args.duration)
    report = check_artifacts(
        toc_path=Path(args.toc),
        md_path=Path(args.md),
        duration_sec=duration_sec,
        max_md_chars=args.max_md_chars,
        anchored_path=Path(args.anchored),
    )
    st = report.stats
    print(
        f"md {st['md_chars']}/{args.max_md_chars} 字 | {st['topics']} 话题 | "
        f"TOC {st['toc_chars']}/{MAX_TOC_CHARS} 字 | 覆盖缺口 {st['gap_sec']}s | "
        f"边界偏离 {st['boundary_off']} 处（预计时长 {format_mmss(duration_sec)}）"
    )
    for err in report.errors:
        print(f"ERROR {err}")
    for warn in report.warnings:
        print(f"WARN  {warn}")
    print("OK" if report.ok else f"FAILED（{len(report.errors)} 个 error）")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
