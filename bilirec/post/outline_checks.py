"""产物契约校验（只做校验与读文件，供流水线与 `python -m bilirec.post.check_artifacts` 共用）。

只校验**硬契约**（平台上限 / 解析格式 / 覆盖 / 空白），内容质量不在这里判。
流水线在 pi 回合结束后用它做最终把关；agent 在循环里也能跑同一个函数，
把「哪里不合法」提前看到并修掉——两处判据必须同源，否则会漂移。
"""

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .srt_utils import _parse_ts, format_mmss

COVERAGE_GAP_THRESHOLD = 120
MAX_TOC_CHARS = 1000
MAX_MD_CHARS = 20000

_ANCHORED_TS = re.compile(r"^\[(\d+:\d{2}(?::\d{2})?)\]", re.MULTILINE)
_TOC_LINE = re.compile(r"^\d+:\d{2}(?::\d{2})? \S+")


def parse_outline_from_md(md_text):
    """从已生成的 analysis.md（## [MM:SS - MM:SS] 标题 + **核心观点**：...）解析 outline。

    幂等兜底：analysis.md 存在但 meta.outline 缺失时，重建 outline。
    """
    outline = []
    pattern = re.compile(
        r"^## \[(\d+:\d{2}(?::\d{2})?) - (\d+:\d{2}(?::\d{2})?)\] (.+?)$",
        re.MULTILINE,
    )
    core_pattern = re.compile(r"^\*\*核心观点\*\*[：:]\s*(.+)$", re.MULTILINE)
    matches = list(pattern.finditer(md_text))
    for i, m in enumerate(matches):
        start_sec = _parse_ts(m.group(1))
        end_sec = _parse_ts(m.group(2))
        if end_sec <= start_sec:
            continue
        sec_end = matches[i + 1] if i + 1 < len(matches) else None
        slice_end = sec_end.start() if sec_end else len(md_text)
        core_m = core_pattern.search(md_text[m.end() : slice_end])
        outline.append(
            {
                "start": m.group(1),
                "end": m.group(2),
                "title": m.group(3).strip(),
                "core": core_m.group(1).strip() if core_m else "",
                "cut": False,
                "start_sec": start_sec,
                "end_sec": end_sec,
            }
        )
    return outline


def _check_coverage(outline, duration_sec, gap_threshold=COVERAGE_GAP_THRESHOLD):
    if not outline:
        return [(0.0, float(duration_sec))] if duration_sec > gap_threshold else []
    sorted_outline = sorted(outline, key=lambda x: x["start_sec"])
    gaps = []
    prev_end = 0.0
    for t in sorted_outline:
        if t["start_sec"] - prev_end > gap_threshold:
            gaps.append((prev_end, t["start_sec"]))
        prev_end = max(prev_end, t["end_sec"])
    if duration_sec - prev_end > gap_threshold:
        gaps.append((prev_end, float(duration_sec)))
    return gaps


def _is_shop_topic(topic):
    """带货类话题只留标题占位（R4）：LLM 对"不输出要点"指令不完全遵守，
    组装层按标题/core 关键词兜底，避免卖货清单混入笔记。

    LLM 显式标记 cut 的话题直接命中（cut 字段 = 带货段标注，文章/笔记中
    只留标题占位；避免 LLM 标了 cut 但标题不带带货关键词时卖货要点泄漏
    进笔记）；
    关键词判定仅对未标 cut 的话题生效。
    core 判定要求"推荐"+ 强带货词（下单/货源/缺货/购物车/直播间）双命中，
    避免"推荐关注某政策"类有信息话题被误伤。
    """
    if topic.get("cut"):
        return True
    title = topic.get("title", "")
    core = topic.get("core", "")
    if any(k in title for k in _SHOP_TOPIC_KEYWORDS):
        return True
    return "推荐" in core and any(k in core for k in _SHOP_CORE_KEYWORDS)


_SHOP_TOPIC_KEYWORDS = ("直播带货", "带货", "卖货", "推销")
_SHOP_CORE_KEYWORDS = ("下单", "货源", "缺货", "购物车", "直播间")


_TOPIC_HEAD = re.compile(r"^## \[\d+:\d{2}(?::\d{2})? - ", re.MULTILINE)
_CORE_HEAD = re.compile(r"^## 本期核心判断[ \t]*$", re.MULTILINE)


def _check_core_judgment(md_text):
    """「本期核心判断」必须是二级标题，且位于第一个话题节之前。

    2026-11-19（线上）：模型把标题写成加粗行 `**本期核心判断**`，
    `extract_note_body` 只从第一个 `## ` 取正文 ⇒ 整节被静默丢进笔记之外。
    只校验位置与标题形式，条数/内容质量不在这里判。
    """
    first_topic = _TOPIC_HEAD.search(md_text)
    limit = first_topic.start() if first_topic else len(md_text)
    head = _CORE_HEAD.search(md_text)
    if head is None:
        if re.search(r"^\*\*本期核心判断\*\*[ \t]*$", md_text, re.MULTILINE):
            return [
                "「本期核心判断」不能写成加粗行（**本期核心判断**），"
                "必须是二级标题「## 本期核心判断」"
                "（笔记正文只从第一个 ## 取起，加粗行会被整段丢掉）"
            ]
        if re.search(r"^# 本期核心判断[ \t]*$", md_text, re.MULTILINE):
            return [
                "「本期核心判断」写成了文件头（# 本期核心判断），"
                "必须是二级标题「## 本期核心判断」"
            ]
        return ["缺少「本期核心判断」一节：第一个话题节之前必须有「## 本期核心判断」"]
    if head.start() > limit:
        return ["「本期核心判断」必须写在第一个话题节之前（现在排在其后）"]
    if not any(ln.strip() for ln in md_text[head.end() : limit].splitlines()):
        return ["「本期核心判断」下没有内容（至少写一条完整判断）"]
    return []


def _check_blank_topics(outline, md_text):
    """按话题切分 analysis.md，检查非空话题是否都有要点内容（防空白结果）。

    允许空（无有效信息话题）：cut=true / _is_shop_topic 命中 / core 含
    "无实质内容"。其余话题正文为空 → 异常空，返回标题列表。
    判空规则：md 核心观点行标注"无实质内容/无有效信息"即允许空正文。
    """
    hdr = re.compile(r"^## \[(\d+:\d{2}(?::\d{2})?) - (\d+:\d{2}(?::\d{2})?)\]")
    sections = []
    current = None
    for line in md_text.splitlines():
        m = hdr.match(line)
        if m:
            if current:
                sections.append(current)
            current = [line]
        elif current is not None:
            current.append(line)
    if current:
        sections.append(current)

    def _body_blank(body):
        cleaned = "\n".join(
            ln.strip()
            for ln in body[1:]
            if ln.strip() and not ln.lstrip().startswith("**核心观点**") and ln.strip() != "---"
        ).strip()
        if not cleaned:
            return True
        if "无有效信息" in cleaned:
            return True
        return False

    blank = []
    for i, topic in enumerate(outline):
        body = sections[i] if i < len(sections) else []
        if _body_blank(body):
            # md 是 pi 写的最终产物：核心观点行标注"无实质内容/无有效信息"
            # 视为 pi 自行判定为无有效信息话题（outline.json 的 core 措辞
            # 与 md 不保证一致，2026-08-18 实测）
            core_line = "".join(ln for ln in body if "**核心观点**" in ln)
            allowed = (
                bool(topic.get("cut"))
                or _is_shop_topic(topic)
                or "无实质内容" in core_line
                or "无有效信息" in core_line
                or "无实质内容" in (topic.get("core") or "")
            )
            if not allowed:
                blank.append(topic["title"])
    if blank:
        print(f"  警告: 异常空白话题 {len(blank)} 个: {blank}", file=sys.stderr)
    return blank


def parse_anchored_times(anchored_path):
    """锚文本里真实存在的字幕行首时间（秒，升序）。

    发布前代码会把 10s 内的边界吸附到这些时间；超出容差的保留原值。
    """
    text = Path(anchored_path).read_text(encoding="utf-8")
    return sorted({_parse_ts(m.group(1)) for m in _ANCHORED_TS.finditer(text)})


@dataclass
class CheckReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    @property
    def ok(self):
        return not self.errors


def check_artifacts(
    *,
    toc_path,
    md_path,
    duration_sec,
    max_toc_chars=MAX_TOC_CHARS,
    max_md_chars=MAX_MD_CHARS,
    anchored_path=None,
):
    """校验双产物，返回**全部**错误与提醒（不是只报第一条）。

    max_md_chars 由调用方扣掉代码补的头部与吸附余量（发布文件才受 20000 硬限）。
    """
    toc_path = Path(toc_path)
    md_path = Path(md_path)
    errors = []
    warnings = []
    stats = {
        "toc_chars": 0,
        "md_chars": 0,
        "topics": 0,
        "gap_sec": 0,
        "boundary_off": 0,
    }

    toc_text = ""
    toc_lines = []
    if not toc_path.is_file():
        errors.append(f"TOC 缺失: {toc_path.name}")
    else:
        toc_text = toc_path.read_text(encoding="utf-8")
        stats["toc_chars"] = len(toc_text)
        if not toc_text.strip():
            errors.append("TOC 为空")
        elif len(toc_text) > max_toc_chars:
            errors.append(f"TOC 超限 {len(toc_text)} 字 > {max_toc_chars}（B 站评论硬上限）")
        else:
            toc_lines = [ln for ln in toc_text.splitlines() if ln.strip()]
            if not all(_TOC_LINE.match(ln) for ln in toc_lines):
                errors.append(f"TOC 行格式非法（应为「时间戳 标题」）: {toc_lines[:2]}")

    md_text = ""
    if not md_path.is_file():
        errors.append(f"analysis.md 缺失: {md_path.name}")
    else:
        md_text = md_path.read_text(encoding="utf-8")
        stats["md_chars"] = len(md_text)
        if not md_text.strip():
            errors.append("analysis.md 为空")
        elif len(md_text) > max_md_chars:
            errors.append(
                f"analysis.md 正文超限 {len(md_text)} 字 > {max_md_chars}"
                "（发布上限 20000，含代码头部）"
            )
        if md_text.lstrip().startswith("# "):
            errors.append("analysis.md 正文不要写文件头（# 标题由代码补，写了会双 H1）")

    outline = parse_outline_from_md(md_text) if md_text.strip() else []
    stats["topics"] = len(outline)
    if md_text.strip() and not outline:
        errors.append("analysis.md 解析失败或为空（无 ## 话题节）")
    if md_text.strip():
        errors.extend(_check_core_judgment(md_text))

    if toc_lines and outline and len(toc_lines) != len(outline):
        errors.append(f"TOC 行数 {len(toc_lines)} 与话题数 {len(outline)} 不一致")

    if outline:
        gaps = _check_coverage(outline, duration_sec) or []
        remaining = sum(g[1] - g[0] for g in gaps)
        stats["gap_sec"] = int(remaining)
        # 单缺口 >120s 才计入；累计 >300s 拦截（≤5 分钟纯音乐等放行）
        if remaining > 300:
            detail = "、".join(f"[{format_mmss(g[0])}-{format_mmss(g[1])}]" for g in gaps)
            errors.append(f"覆盖缺口累计 {remaining:.0f}s > 300s（{detail}）")
        blank = _check_blank_topics(outline, md_text)
        if len(blank) > len(outline) / 2:
            errors.append(f"异常空白话题 {len(blank)}/{len(outline)} 超半数: {blank[:5]}")

    if anchored_path and outline:
        try:
            times = parse_anchored_times(anchored_path)
        except OSError:
            times = []
        if times:
            import bisect

            for i, t in enumerate(outline):
                checks = [("start", t["start_sec"])]
                if i != len(outline) - 1:
                    checks.append(("end", t["end_sec"]))
                for label, sec in checks:
                    # 开场静默允许首话题 start 早于首条字幕（规则明确允许），
                    # 这种边界本来就不该吸附，不能报「不会吸附」误导模型。
                    if i == 0 and label == "start" and sec < times[0]:
                        continue
                    if sec in times:
                        continue
                    pos = bisect.bisect_left(times, sec)
                    near = min(
                        (times[j] for j in (pos - 1, pos) if 0 <= j < len(times)),
                        key=lambda x: abs(x - sec),
                        default=None,
                    )
                    if near is None:
                        continue
                    diff = abs(near - sec)
                    stats["boundary_off"] += 1
                    if diff <= 10:
                        warnings.append(
                            f"[边界] 第 {i + 1} 节 {label} {format_mmss(sec)} 不在字幕行首"
                            f"（最近 {format_mmss(near)}，差 {diff}s，发布时会吸附）"
                        )
                    else:
                        warnings.append(
                            f"[边界] 第 {i + 1} 节 {label} {format_mmss(sec)} 不在字幕行首"
                            f"（最近 {format_mmss(near)}，差 {diff}s > 10s，发布时不会吸附）"
                        )

    return CheckReport(errors=errors, warnings=warnings, stats=stats)
