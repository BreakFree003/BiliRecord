"""投稿封面生成：每场投稿渲染一张 1152×720（精确 16:10）JPEG，只画三样东西——
UP 主名字 / 直播间标题 / 开播时间。

## 为什么是纯文字，而不是从视频里抽一帧

不传封面时 B 站会自己从视频里抽帧，抽到哪一帧不可控；封面也是审核会看的一环。
纯文字封面**不含任何画面内容** ⇒ 不引入新的审核暴露面；而且输入确定、渲染无随机性，
同一场次重跑必得同一张图。

## 为什么自己产出「精确 16:10 的 JPEG」

B 站 web 封面上传接口 `x/vu/web/cover/up` 对图片形态有要求：实测客户端实现会把图片
字节原样 base64 后贴上**硬编码的 `data:image/jpeg;base64,` 前缀**，不做格式转换，
并且还会**按 16:10 再裁一次**。所以这里直接给「比例正好 16:10 + 真 JPEG」：不给它
裁剪的理由，也不给「PNG 字节配 JPEG 前缀」的机会。

画布取 **1152×720**（16:10 的精确值）而不是常被引用的 1146×717——后者比 16:10
窄 0.1%，遇上有裁剪逻辑的实现会被切掉不足 1 像素。

## 配色与字重

**白底**（2026-10-07 用户裁定，黑底版被否）；主色只用在名字左边那根竖条上，
名字/标题用近黑保证对比度，时间用中灰。整体无任何画面内容。

名字与标题都用**字体族里最粗的 face**（`fonts.load_font`，实测 W3 → W6 墨迹
覆盖率 +58%、advance 不变）：封面在信息流里是以 300~400px 显示的，那个尺寸下
可读性几乎只取决于笔画粗细，不是审美偏好。

## 版面

顶部是**页眉**：主播名（带主色竖条）靠左、日期靠右，同一行，字形给得比一般署名
大得多——这两样是**检索锚点**（用户：「我检索都是按主播名和时间，从标题看不出讲了
什么」）。日期**只到天**（`%Y-%m-%d`），不要时分。标题在页眉以下垂直居中。

**底部要留出 B 站自己的遮罩区**：B 站往封面底部叠一条暗色渐变（时长/数据角标的底），
实测从 0.68H 开始往下越来越暗。标题墨迹进了那一带就会被压暗、糊在阴影里，所以标题
只排在 `_TITLE_SAFE_BOTTOM`（0.667H）以上（详见该常量处的实测数据）。

标题**单行优先**：一行放得下就一行，放不下才断行；**有标点时断在标点之后**（每行
一小段），整个标题一个标点都没有时才退到按字数均衡切，而且只在单行被挤到
`_TITLE_FALLBACK_GATE` 以下才这么做。名字/日期/标题实在放不下时一律截断加省略号：
**宁可少几个字，也不让文字越界**（越界部分被画布静默裁掉，B 站看到的就是缺字）。
具体判据见 `_fit_title`。

产出前会**完整解码验一遍**（`_verify_jpeg`）：B 站封面接口不校验内容、原样存字节，
半张图传上去就是一张破图（2026-10-07 实测），所以坏图必须拦在本地。
"""

from __future__ import annotations

import math
import os
import tempfile
from datetime import datetime
from pathlib import Path

from .fonts import find_font, load_font

# 画布：16:10 → 1152×720（见模块开头为什么不用 1146×717）。
COVER_WIDTH = 1152
COVER_HEIGHT = 720

_MARGIN = 88
# 名字/日期是**检索锚点**（用户：「我检索都是按主播名和时间，从标题看不出讲了什么」），
# 共同构成顶部页眉：名字（带主色竖条）靠左、日期靠右，同一行。都比标题小一档以上，
# 让标题仍是视觉主体。
_NAME_SIZE = 60
# 日期 50 → 56px（2026-10-07 用户「日期改得更明显一点，现在有点淡」）：名字仍是
# 页眉的主体（60px 近黑 16.6:1），日期比它小一档、浅一档，但要在信息流缩略图里
# 站得住——50px 缩到 360px 墨迹只有 12.5px 高。
_DATE_SIZE = 56
_NAME_BAR_GAP = 16  # 竖条与名字之间的间距
_NAME_DATE_GAP = 32  # 名字与日期之间的最小间距（名字太长时先截名字）
_BAR_W = 14
_BAR_H = 68

# 标题字号上限**由用户观感定**，不是算出来的：144px 时 "inflation" 这类短标题视觉上
# 过大（2026-10-07 用户裁定），调回 104px。改这个值等于改观感，先给用户看样图。
_TITLE_MAX_SIZE = 104
_TITLE_MIN_SIZE = 40
_TITLE_MAX_LINES = 3
_LINE_SPACING = 1.32
# 断行点：中英文标点（标点跟着它前面的那段走）。
_BREAK_CHARS = "，。、；：！？,.;:!?…"
# 无标点长标题的**受限兜底**门槛：标题一个标点都没有时，"只在标点后断行"这条规则
# 永远不触发，整条只能一路缩到 40~68px——比 60px 的主播名还小，层级就塌了。
# 所以低于这个字号才允许按字数均衡折行（97 条真实标题里命中 2 条）。
# 取 72 ≈ 名字字号 60 的 1.2 倍：低于它标题就不再明显大于名字。
_TITLE_FALLBACK_GATE = 72
# 兜底折行时**不许甩在行尾**的单字虚词（「日本新特高课和 / 我们的反诈之路」很难读，
# 挪成「日本新特高课 / 和我们的反诈之路」）。
_LINE_TAIL_AVOID = "和与或及跟同对为把被在就都也而则"

_HEADER_CY = _MARGIN  # 页眉（名字 + 日期）的垂直中心
# 标题带 = 页眉以下、**B 站遮罩区以上**。
#
# B 站自己要往封面底部叠一条暗色渐变（时长/数据角标用的底），2026-10-07 从真实投稿
# 卡片截图实测：遮罩从 **0.68H** 开始往下越来越暗（y/H=0.65 灰阶 238、0.70→217、
# 0.81→175、0.92→130，而本底浅灰渐变约 247）。所以 0.68H 以下算**安全区外**：
# 标题墨迹进去就会被压暗、糊在阴影里（改之前 2 行标题到 0.75、3 行到 0.81，都已越界）。
# 用户 2026-10-07 的原话是「b 站有阴影, 标题看起来不好看」。
_TITLE_TOP = 176
_TITLE_SAFE_BOTTOM = 480  # 0.667×720：实测遮罩起点 0.68 再留一点余量
_TITLE_BAND = _TITLE_SAFE_BOTTOM - _TITLE_TOP
# 标题块的垂直基准，**不取标题带的几何中心**：页眉墨迹底在 y=122、安全底线在 480，
# 视觉平衡要求墨迹在这两条线之间居中；而墨迹中心比 _TITLE_CY 高约 19px（行框上沿 =
# cy - 行高/2，汉字墨迹坐在行框上半），所以取 320（实测 1/2/3 行上下留白都接近 1:1）。
_TITLE_CY = 320

_BG_TOP = (255, 255, 255)
_BG_BOTTOM = (240, 242, 246)
# 白底上的主色。黑底那版是金色（#F0C85A），白底上金色对比度太低、发灰；
# 之后试过 B 站品牌粉 #FB7299，2026-10-07 用户裁定换**标准红**（#FF0000）：
# 只用在名字左边那根竖条上，名字/标题用近黑（保证正文对比度）。
_ACCENT = (255, 0, 0)
_NAME_FG = (26, 29, 36)
_TITLE_FG = (15, 17, 22)
# 日期 (64,71,84) 对近白底 9.34:1。演变：黑底那版 (108,115,128) 只有 4.29:1，
# 低于 WCAG AA 小字 4.5:1；白底先提到 (85,92,104)（6.74:1），2026-10-07 用户说
# 「日期有点淡」再加深一档——日期是检索锚点，本来就该比一般署名更显眼。
_DATE_FG = (64, 71, 84)


def _gradient(width, height):
    """竖向渐变底（纯白 → 极浅灰）：整张纯白太生硬，压一点灰有纸感。"""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(img)
    span = max(1, height - 1)
    for y in range(height):
        t = y / span
        draw.line(
            [(0, y), (width, y)],
            fill=tuple(
                int(a + (b - a) * t) for a, b in zip(_BG_TOP, _BG_BOTTOM, strict=True)
            ),
        )
    return img


def _ellipsize(draw, font, text, max_width) -> str:
    """把文字截到「含省略号」仍不超 max_width 为止；**放得下就原样返回**。"""
    text = text.rstrip()
    if draw.textlength(text, font=font) <= max_width:
        return text
    kept = text
    while kept and draw.textlength(kept + "…", font=font) > max_width:
        kept = kept[:-1]
    return kept + "…"


def _split_segments(text: str) -> list[str]:
    """按标点把标题切段，标点留在段尾——**断行只允许发生在这里**。

    只整段丢掉空壳（「，，」这种），不 strip 段内空白：调用方与测试都依赖
    「各段拼回来恰好等于原标题」这条不变式，多删一个空格就破坏了它。
    """
    segments: list[str] = []
    current = ""
    for ch in text:
        current += ch
        if ch in _BREAK_CHARS:
            if current.strip():
                segments.append(current)
            current = ""
    if current.strip():
        segments.append(current)
    return segments


def _group_segments(segments: list[str], max_lines: int) -> list[str]:
    """段数超 max_lines 时按字数**均衡**合并成 max_lines 组。

    合并点仍然落在标点上（段尾自带标点），所以合并出来的长行读起来依然是
    完整句子，而不是被切断的词。
    """
    if len(segments) <= max_lines:
        return segments
    target = sum(len(s) for s in segments) / max_lines
    groups: list[str] = []
    current = ""
    for i, seg in enumerate(segments):
        current += seg
        if len(current) >= target and max_lines - len(groups) > 1 and i < len(segments) - 1:
            groups.append(current)
            current = ""
    if current:
        groups.append(current)
    return groups


def _fit_layout(draw, lines, font_path, max_width, max_height):
    """给一组**已断好**的行挑最大字号：每行 ≤ max_width 且块高 ≤ max_height。

    返回 `(font, lines)`；最小字号仍放不下时用最小字号，并把放不下的行各自
    截断加省略号（宁可少字，也不让文字被画布静默裁掉）。
    """
    for size in range(_TITLE_MAX_SIZE, _TITLE_MIN_SIZE - 1, -4):
        if int(size * _LINE_SPACING) * len(lines) > max_height:
            continue
        font = load_font(font_path, size)
        if all(draw.textlength(line, font=font) <= max_width for line in lines):
            return font, lines
    font = load_font(font_path, _TITLE_MIN_SIZE)
    return font, [_ellipsize(draw, font, line, max_width) for line in lines]


def _balanced_lines(text: str, parts: int) -> list[str]:
    """把**无标点**的标题按字数均衡切成 parts 段（兜底用，不按像素宽）。"""
    n = len(text)
    per = math.ceil(n / parts)
    lines: list[str] = []
    start = 0
    for i in range(1, parts):
        cut = min(start + per, n - (parts - i))  # 给后面的段留够位置
        # 切点前面那个字是单字虚词时**往回挪一格**，让它去下一行开头
        # （per ≥ 3 由调用方保证，所以往回挪一格不会切出空行）
        if cut - 1 > start and text[cut - 1] in _LINE_TAIL_AVOID:
            cut -= 1
        lines.append(text[start:cut])
        start = cut
    lines.append(text[start:])
    return [line for line in lines if line]


def _fit_title(draw, text, font_path, max_width, max_height):
    """挑标题排版，返回 `(font, lines)`：**单行优先，只有换来更大字号才断行**。

    三个候选——整条一行、按标点断行（每段一行，段数超 `_TITLE_MAX_LINES` 时均衡
    合并成那么多组）、以及**无标点长标题的受限兜底**（按字数均衡切）——各自求出
    自己的最大字号，**谁的字号大用谁**，一样大则用行数少的。

    "谁字号大用谁" 这条判据同时挡住了两个坏结果：① 短标题被无意义地拆成两行
    （单行就已经吃满 `_TITLE_MAX_SIZE`，断行不会更大）；② 段数多时断行反而被
    块高挤小（3 行的「行高×3」会超过标题带 456px，字号被压到比单行还小）。

    断行位置：有标点时一律在标点之后（不会出现「经济结 / 构不变」这种拦腰切断）；
    **整条一个标点都没有**时才退到按字数均衡切，而且只在单行被挤到
    `_TITLE_FALLBACK_GATE` 以下才这么做（否则宁可保持单行）。
    """
    text = text.replace("\n", " ").strip()
    font, lines = _fit_layout(draw, [text], font_path, max_width, max_height)
    segments = _split_segments(text)
    if len(segments) >= 2:
        grouped = _group_segments(segments, _TITLE_MAX_LINES)
        split_font, split_lines = _fit_layout(draw, grouped, font_path, max_width, max_height)
        return (split_font, split_lines) if split_font.size > font.size else (font, lines)

    if font.size >= _TITLE_FALLBACK_GATE:
        return font, lines
    best = (font, lines)
    for parts in (2, 3):
        if len(text) < parts * 3:  # 每段至少 3 个字，否则均衡切没有意义
            continue
        cand_font, cand_lines = _fit_layout(
            draw, _balanced_lines(text, parts), font_path, max_width, max_height
        )
        if cand_font.size > best[0].size:
            best = (cand_font, cand_lines)
    return best


def _verify_jpeg(path) -> None:
    """完整解码一遍确认不是半张图；坏了就抛 `OSError`（由调用方 fail-soft）。

    为什么值得这道（2026-10-07 真实投稿实测）：**上传接口不校验封面内容**，B 站也
    **原样存字节**——把一个 1200 字节的截断 JPEG 传上去，投稿照常成功
    （bvid 正常返回、B 站给它分配 url），封面就是那张打不开的图。所以坏图必须拦在
    **本地**：宁可回退成「不传封面」（B 站自动抽帧），也不要挂一张破图。
    触发场景是磁盘写满——`save()` 可能正常返回，刷盘时才截断。

    注意用 `load()` 而不是 `verify()`：后者按 PIL 文档只做轻量结构检查，不解码。
    """
    from PIL import Image

    with Image.open(path) as im:
        im.load()


def _save_atomic(img, out_path: Path) -> None:
    """先写临时文件再 replace：避免进程中途死掉留下半张图被当封面传上去。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(out_path.parent), prefix=out_path.name + ".", suffix=".tmp")
    os.close(fd)
    try:
        # subsampling=0：金色名字/白色标题的边缘不留 4:2:0 色度锯齿
        img.convert("RGB").save(tmp, format="JPEG", quality=92, subsampling=0)
        _verify_jpeg(tmp)  # 坏图绝不 replace 成正式封面
        os.replace(tmp, str(out_path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _date_text(start_time: int) -> str:
    """页眉里的日期文本：**只到天**（2026-10-07 用户裁定，不要"具体时分"）。"""
    return datetime.fromtimestamp(start_time).strftime("%Y-%m-%d")


def render_cover(out_path, *, name: str, title: str, start_time: int | None = None) -> Path:
    """渲染封面并落盘，返回该路径。

    name / title 为空串时对应元素不画；start_time 为 None 时不画日期。
    找不到中文字体时抛 `fonts.FontNotFoundError`，由调用方 fail-soft。
    """
    from PIL import ImageDraw

    font_path = find_font()
    img = _gradient(COVER_WIDTH, COVER_HEIGHT)
    draw = ImageDraw.Draw(img)

    # 页眉：名字靠左（带主色竖条）、日期靠右。日期**只到天**（2026-10-07 用户裁定）：
    # 同一天开播两场时两张封面日期相同，靠标题区分。
    name_right = COVER_WIDTH - _MARGIN
    if start_time is not None:
        date_font = load_font(font_path, _DATE_SIZE)
        date_text = _date_text(start_time)
        draw.text(
            (COVER_WIDTH - _MARGIN, _HEADER_CY),
            date_text,
            font=date_font,
            fill=_DATE_FG,
            anchor="rm",
        )
        name_right -= draw.textlength(date_text, font=date_font) + _NAME_DATE_GAP

    if name:
        # 名字不缩字号，但要**按日期让出的宽度裁一刀**：溢出画布会被静默切掉，
        # 尤其在页眉里顶着日期画会糊成一团，宁可显示省略号。
        name_font = load_font(font_path, _NAME_SIZE)
        bar_gap = _BAR_W + _NAME_BAR_GAP
        name_text = _ellipsize(draw, name_font, name, name_right - _MARGIN - bar_gap)
        draw.rectangle(
            [_MARGIN, _HEADER_CY - _BAR_H // 2, _MARGIN + _BAR_W, _HEADER_CY + _BAR_H // 2],
            fill=_ACCENT,
        )
        draw.text(
            (_MARGIN + bar_gap, _HEADER_CY),
            name_text,
            font=name_font,
            fill=_NAME_FG,
            anchor="lm",
        )

    if title:
        # 标题：单行优先，长标题按标点断行（字号自动缩到放得下），整块摆在中线上
        font, lines = _fit_title(
            draw, title, font_path, COVER_WIDTH - 2 * _MARGIN, _TITLE_BAND
        )
        line_h = int(font.size * _LINE_SPACING)
        y = _TITLE_CY - line_h * len(lines) // 2
        for line in lines:
            draw.text((_MARGIN, y), line, font=font, fill=_TITLE_FG, anchor="lt")
            y += line_h

    out = Path(out_path)
    _save_atomic(img, out)
    return out
