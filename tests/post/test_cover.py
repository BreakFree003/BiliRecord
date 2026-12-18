"""投稿封面渲染契约（`bilirec/post/cover.py`）。

期望值来源是**外部规格**，不是实现：B 站封面要求 16:10，封面上传接口会把图片字节
按 `image/jpeg` 处理并可能再裁一次（见 cover.py 模块开头的取证）。所以「精确 16:10 +
真 JPEG + 文字不越界」是契约，写死在用例里。
"""

import hashlib
import re
from collections import Counter
from pathlib import Path

import pytest
from PIL import Image

from bilirec.post.cover import _date_text, _fit_title, render_cover
from bilirec.post.fonts import find_font, load_font

# B 站封面 16:10；本项目取 16:10 的精确值。
BILIBILI_COVER_SIZE = (1152, 720)

# 页眉拆成「名字区 / 日期区」两个框：主色竖条在 x=88..102，名字从 x≈118 起，
# 所以**名字框必须从竖条右边开始**——否则「只画了竖条、名字没画」也能骗过用例
# （变异检查实测过）。日期右对齐到 x=1064。
_NAME_BOX = (110, 0, 700, 176)
_DATE_BOX = (700, 0, 1152, 176)
# 标题可能落笔的范围：页眉以下、B 站遮罩区以上（`_TITLE_SAFE_BOTTOM`）。
_TITLE_BOX = (0, 176, 1152, 480)

# B 站自己往封面底部叠的暗色遮罩（时长角标底）起点，**外部规格**：2026-10-07 从真实
# 投稿卡片截图逐列量出来的（y/H=0.65 灰阶 238 / 0.70→217 / 0.81→175 / 0.92→130，
# 本底约 247）。写在这里是为了让「标题不许进遮罩区」这条**能独立于 `_TITLE_SAFE_BOTTOM`
# 变红**——直接断言 <= 那个常量等于同义反复。
BILIBILI_OVERLAY_START = 0.68


def _gray(img, box):
    """框内灰度字节。"""
    return img.crop(box).convert("L").tobytes()


def _ink(img, box, blank):
    """框内相对**同一底图的空白渲染**的灰度差绝对值之和。

    底图（含 JPEG 量化噪声）是确定性的，所以差值纯粹是画上去的文字；
    这样白底/黑底都不用改阈值（白底上文字变暗、黑底上变亮，取绝对值即可）。
    """
    return sum(
        abs(a - b) for a, b in zip(_gray(img, box), _gray(blank, box), strict=True)
    )


def _rgb(img, box):
    """框内 RGB 三元组列表。"""
    raw = img.convert("RGB").crop(box).tobytes()
    return list(zip(raw[0::3], raw[1::3], raw[2::3], strict=True))


def _rel_luminance(rgb):
    """WCAG 相对亮度（sRGB → 线性）。"""

    def _lin(v):
        c = v / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (_lin(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def test_render_cover_never_leaves_an_unreadable_cover(tmp_path, monkeypatch):
    """解码不过的封面**绝不落盘**——上传接口不校验它，B 站会原样存成破图。

    2026-10-07 真实投稿实测：把 1200 字节的截断 JPEG 传上去，B 站照存（远端字节数、
    sha256 与本地那张破图完全一致）、稿件照发 ⇒ 封面就是一张打不开的图。所以
    `_save_atomic` 必须在 `replace` **之前**验一遍。
    这里模拟"save 正常返回、只写出半张"（磁盘写满的形态）。
    """
    real_save = Image.Image.save

    def half_save(self, fp, *a, **kw):
        real_save(self, fp, *a, **kw)
        data = Path(fp).read_bytes()
        Path(fp).write_bytes(data[: max(1, len(data) // 8)])

    monkeypatch.setattr(Image.Image, "save", half_save)
    out = tmp_path / "x.cover.jpg"
    with pytest.raises(OSError):
        render_cover(out, name="测试主播", title="测试标题", start_time=None)
    assert not out.exists(), "坏封面被 replace 成正式文件了（再传上去就是一张破图）"


def test_render_cover_writes_16_10_jpeg(tmp_path):
    out = tmp_path / "x.cover.jpg"
    p = render_cover(out, name="测试主播", title="测试标题", start_time=1791285479)

    assert p == out and out.is_file()
    with Image.open(out) as im:
        assert im.size == BILIBILI_COVER_SIZE
        assert im.format == "JPEG", "封面上传按 image/jpeg 处理，必须是真 JPEG"
        assert im.mode == "RGB"
    assert out.stat().st_size > 10_000, "封面不可能是空白图"


def test_render_cover_is_deterministic(tmp_path):
    """同一场次重跑必须得到逐字节相同的图（无随机性，重跑不会换封面）。"""
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    for path in (a, b):
        render_cover(path, name="主播", title="标题", start_time=1791285479)
    assert hashlib.sha256(a.read_bytes()).digest() == hashlib.sha256(b.read_bytes()).digest()


def test_render_cover_draws_name_date_and_title(tmp_path):
    """三块信息都要真的画上去——只画了底图（或某一块被重构吃掉）必须红。

    三块分开渲染（各自只留一块），这样"名字/日期搬到页眉后有一块被漏画"能定位到
    具体的元素，而不是三块合成一坨墨。
    """
    blank = tmp_path / "blank.jpg"
    date_only = tmp_path / "date.jpg"
    name_only = tmp_path / "name.jpg"
    titled = tmp_path / "title.jpg"
    render_cover(blank, name="", title="", start_time=None)
    render_cover(date_only, name="", title="", start_time=1791285479)
    render_cover(name_only, name="测试主播", title="", start_time=None)
    render_cover(titled, name="", title="测试标题", start_time=None)

    with (
        Image.open(blank) as b,
        Image.open(date_only) as d,
        Image.open(name_only) as n,
        Image.open(titled) as t,
    ):
        assert _ink(d, _DATE_BOX, b) > 1_000, "日期没画上去"
        assert _ink(n, _NAME_BOX, b) > 1_000, "主播名没画上去"
        assert _ink(t, _TITLE_BOX, b) > 5_000, "标题没画上去"


def test_date_text_is_date_only():
    """页眉日期**只到天**：用户明确不要"具体时分"（2026-10-07）。

    断言形状而不是具体日期，这样换时区跑也不会假红；但把格式改回
    `%Y-%m-%d %H:%M`（或加上任何后缀）都会红。
    """
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", _date_text(1791285479)), _date_text(1791285479)


def test_accent_bar_is_a_red_not_the_old_pink(tmp_path):
    """名字左边那根竖条是**红色**（2026-10-07 用户裁定，此前是 B 站品牌粉）。

    判据故意写得松（`R - G >= 150`），换任何一种正红都仍然绿：
    #FF0000 → 255、#E60012 → 230、#D32F2F → 164、#F44336 → 209；
    而退回粉色 #FB7299 只有 137 ⇒ 红。只画了竖条没画名字另有用例管。
    """
    out = tmp_path / "cover.jpg"
    render_cover(out, name="测试主播", title="", start_time=None)
    with Image.open(out) as im:
        r, g, b = im.convert("RGB").getpixel((95, 88))  # 竖条 x=88..102 的中心
    assert r - g >= 150, f"竖条不是红色：rgb{(r, g, b)}"


def test_date_colour_is_dark_enough_to_read_in_a_feed(tmp_path):
    """日期**实际画上去的那个颜色**必须够深——用户裁定过两次「日期是检索锚点」（2026-10-07「有点淡」）。

    量渲染结果：取日期框里墨迹像素的**众数颜色**（笔画内部是平色 ⇒ 众数就是实际落笔的颜色，
    抗锯齿与 JPEG 振铃只是少数），对同框内**最亮的底色像素**算 WCAG 对比度，要求 ≥ 7:1。
    历史值：(108,115,128)=4.29:1 连 AA 都不到、(85,92,104)=6.74:1（用户仍觉得淡），
    现值 (64,71,84)=9.34:1。

    **判据不能只拿 `_DATE_FG` 算**（2026-10-07 复查发现的假绿）：只读常量的版本，把渲染
    改成 `fill=(205,210,215)`（≈1.5:1）时**照样绿**——它守的是常量，不是封面。也不能取
    「最暗的墨迹像素」（JPEG 振铃会把最暗像素压到比真实墨色更深，6.74:1 那一档会因此假绿）。
    """
    blank = tmp_path / "blank.jpg"
    dated = tmp_path / "dated.jpg"
    render_cover(blank, name="", title="", start_time=None)
    render_cover(dated, name="", title="", start_time=1791285479)

    with Image.open(blank) as b, Image.open(dated) as d:
        base, drawn = _rgb(b, _DATE_BOX), _rgb(d, _DATE_BOX)

    # 与**空白底图同一像素**比较：底图确定性一致 ⇒ 差值纯粹来自日期文字（含 JPEG 噪声）。
    # 小差值（≤20）是文字块内被重算过的背景像素，算底色；大差值的是墨迹（含边缘抗锯齿）。
    def _changed(p, q):
        return max(abs(a - c) for a, c in zip(p, q, strict=True)) > 20

    ink = [p for p, q in zip(drawn, base, strict=True) if _changed(p, q)]
    paper = [q for p, q in zip(drawn, base, strict=True) if not _changed(p, q)]
    assert ink, "日期一个字都没画出来（用例空转，对比度无从谈起）"

    colour = Counter(ink).most_common(1)[0][0]
    bg = max(paper, key=_rel_luminance)
    ratio = (_rel_luminance(bg) + 0.05) / (_rel_luminance(colour) + 0.05)
    assert ratio >= 7.0, (
        f"日期实际画成 {colour}，对底色 {bg} 只有 {ratio:.2f}:1，信息流里偏淡"
        "（用户两次强调日期是检索锚点）"
    )


def test_render_cover_long_title_stays_inside_canvas(tmp_path):
    """超长标题/超长主播名都要被消化，不能顶到画布最右列。

    溢出的部分会被画布**静默裁掉**——B 站看到的就是缺字，而本用例是唯一能
    发现它的地方（右边缘只有标题可能画到：主色竖条在最左，横线在 margin 内）。
    """
    blank = tmp_path / "blank.cover.jpg"
    out = tmp_path / "long.cover.jpg"
    render_cover(blank, name="", title="", start_time=None)
    render_cover(out, name="很长" * 30, title="很长" * 60, start_time=None)

    with Image.open(blank) as b, Image.open(out) as im:
        w, _ = im.size
        assert im.size == BILIBILI_COVER_SIZE
        # 白底 ⇒ 文字是深的：右边缘仍有文字的话灰度会掉下来
        edge = _gray(im, (w - 4, 0, w, im.size[1]))
        assert min(edge) > 180, "文字画到了画布右边缘 ⇒ 标题溢出了"
        assert _ink(im, _TITLE_BOX, b) > 5_000, "长标题一个字都没画出来（用例空转）"


def test_ellipsize_keeps_fitting_text_untouched():
    """放得下就必须原样返回——多一个省略号同样是封面被改坏。"""
    from PIL import ImageDraw

    from bilirec.post.cover import _ellipsize

    draw = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    font = load_font(find_font(), 40)
    assert _ellipsize(draw, font, "测试主播", 950) == "测试主播"

    kept = _ellipsize(draw, font, "很长的名字" * 12, 950)
    assert kept.endswith("…")
    assert draw.textlength(kept, font=font) <= 950


def test_fit_title_lines_fit_width_and_block_height():
    """`_fit_title` 的契约：每行宽 ≤ max_width、行数 ≤ 3、块高 ≤ 标题带高。

    调用方（render_cover）靠这三条保证文字不越界、不压到分割线/时间行。
    """
    from PIL import ImageDraw

    from bilirec.post.cover import _LINE_SPACING, _TITLE_BAND, _TITLE_MAX_LINES

    draw = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    font_path = find_font()
    max_width = 1152 - 2 * 88

    cases = [
        "测试标题",
        "知青大返城，经济结构不变不行？",
        "西藏行看团结，美军约旦基地挨打分析，沙特现在危了",
        "很长" * 40,
        "a" * 300,
        "中文混English和123数字，" * 20,
    ]
    for text in cases:
        font, lines = _fit_title(draw, text, font_path, max_width, _TITLE_BAND)
        assert 1 <= len(lines) <= _TITLE_MAX_LINES, f"行数 {len(lines)} 超上限"
        for line in lines:
            assert draw.textlength(line, font=font) <= max_width, f"{line!r} 超出内容宽"
        block = int(font.size * _LINE_SPACING) * len(lines)
        assert block <= _TITLE_BAND, f"{text[:12]}… 块高 {block} 压进分割线区"


def test_fit_title_breaks_only_at_punctuation_and_keeps_every_char():
    """长标题断行只发生在标点之后，且**一个字都不许丢**。

    这是用户定的读法：长标题一般用逗号分段、每行只放一小段；断在词中间
    （「知青大返城，经济结 / 构不变不行？」）是被明确否决的形态。
    "拼回来等于原标题" 同时挡住分割/合并逻辑吞字或多字。
    """
    from PIL import ImageDraw

    from bilirec.post.cover import _BREAK_CHARS, _TITLE_BAND

    draw = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    font_path = find_font()
    max_width = 1152 - 2 * 88
    cases = [
        "知青大返城，经济结构不变不行？",
        "胡塞和沙特要换家，都发起了进攻？",
        "西藏行看团结，美军约旦基地挨打分析，沙特现在危了",
    ]
    for text in cases:
        font, lines = _fit_title(draw, text, font_path, max_width, _TITLE_BAND)
        assert len(lines) > 1, f"{text[:12]}… 没分行 ⇒ 这条用例空转了"
        assert "".join(lines) == text, "断行吞字或多字"
        for line in lines[:-1]:
            assert line[-1] in _BREAK_CHARS, f"断在了非标点处：{line!r}"


def test_title_never_enters_the_bilibili_overlay_zone(tmp_path):
    """标题墨迹**不许进 B 站底部遮罩区**（外部规格：遮罩从 0.68H 起，见上方常量）。

    改之前 2 行标题到 0.75H、3 行到 0.81H，下半截糊在 B 站的暗色渐变里
    （用户 2026-10-07 的原话：「b 站有阴影, 标题看起来不好看」，我按截图逐列量了
    遮罩剖面复核）。把 `_TITLE_CY` 挪回 440、或把行数/字号上限塞大到让标题重新
    越界，这条就会红——注意它断言的是**外部量出来的 0.68H**，不是 `_TITLE_SAFE_BOTTOM`
    那个常量，所以改常量本身骗不过它（单改 `_TITLE_SAFE_BOTTOM` 而 `_TITLE_CY` 不动
    也**不该**红：真正把标题推出遮罩区的是摆放位置）。
    """
    overlay_y = BILIBILI_OVERLAY_START * BILIBILI_COVER_SIZE[1]
    cases = [
        "测试标题",  # 1 行
        "知青大返城，经济结构不变不行？",  # 2 行
        "西藏行看团结，美军约旦基地挨打分析，沙特现在危了",  # 3 行（最长）
        "全球资本环流下中国的经济策略与影响因素",  # 无标点兜底
    ]
    for title in cases:
        blank = tmp_path / "blank.jpg"
        out = tmp_path / f"{len(title)}.jpg"
        render_cover(blank, name="", title="", start_time=None)
        render_cover(out, name="主播", title=title, start_time=None)
        with Image.open(blank) as b, Image.open(out) as im:
            w, h = im.size
            base, drawn = _gray(b, (0, 176, w, h)), _gray(im, (0, 176, w, h))
        width = w
        offset = 176
        rows = {
            offset + i // width
            for i, (a, c) in enumerate(zip(drawn, base, strict=True))
            if abs(a - c) > 40
        }
        assert rows, f"{title[:12]}… 标题没画出来"
        assert max(rows) < overlay_y, (
            f"{title[:12]}… 标题墨迹到 y={max(rows)}，越过了 B 站遮罩起点 {overlay_y:.0f}"
        )


def test_title_block_is_optically_centred_between_header_and_safe_bottom(tmp_path):
    """标题**墨迹**要在「页眉墨迹底 ~ B 站遮罩安全线」之间居中（容差 ±20px）。

    这是实测出来的视觉平衡要求（2026-10-07 独立评审指出、我复核过）：按标题带的
    几何中心摆会让下方留白比上方多 70px，看着"下坠"。
    注意量的是**墨迹**中心而不是行框中心——两者差约 19px，这也是 `_TITLE_CY`
    不取几何中心而取 320 的原因。把 `_TITLE_CY` 改成几何中心会让这条变红。
    """
    cases = [
        "测试标题",  # 1 行
        "知青大返城，经济结构不变不行？",  # 2 行
        "西藏行看团结，美军约旦基地挨打分析，沙特现在危了",  # 3 行
    ]
    for title in cases:
        blank = tmp_path / "blank.jpg"
        out = tmp_path / f"{len(title)}.jpg"
        render_cover(blank, name="", title="", start_time=None)
        render_cover(out, name="主播", title=title, start_time=None)

        with Image.open(blank) as b, Image.open(out) as im:
            w, h = im.size
            base, drawn = _gray(b, (0, 0, w, h)), _gray(im, (0, 0, w, h))
            rows = sorted(
                {
                    i // w
                    for i, (a, c) in enumerate(zip(drawn, base, strict=True))
                    if abs(a - c) > 40
                }
            )
        # 页眉与标题之间一定有一条空档：按**最大间隙**切，不要把固定 176 当契约
        # （3 行标题的字号变大/上移时，墨迹刚好能压到 176 上面一两个像素）。
        gaps = [(b - a, a, b) for a, b in zip(rows, rows[1:], strict=False)]
        _, header_bottom, title_top = max(gaps)
        title_rows = [r for r in rows if r >= title_top]
        assert title_rows, f"{title[:12]}… 标题没画出来"
        title_center = (min(title_rows) + max(title_rows)) / 2
        # 安全线用**外部量出来的遮罩起点**：可见区域的下边界不是画布底，是 0.68H
        safe_bottom = BILIBILI_OVERLAY_START * h
        ideal = (header_bottom + safe_bottom) / 2
        assert abs(title_center - ideal) <= 20, (
            f"{title[:12]}… 标题墨迹中心 {title_center} 偏离理想中线 {ideal}，上下留白不均"
        )


def test_fit_title_falls_back_to_balanced_split_only_when_tiny():
    """**整条无标点**的长标题：只在单行被挤到 `_TITLE_FALLBACK_GATE` 以下才折行。

    这类标题用不上"只在标点后断行"的规则，一路缩下去会比 60px 的主播名还小，
    层级就塌了（2026-10-07 用户裁定：加这条受限兜底）。门槛之上必须保持单行——
    否则"短标题不分行"就白定了。
    """
    from PIL import ImageDraw

    from bilirec.post.cover import _TITLE_BAND, _TITLE_FALLBACK_GATE

    draw = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    font_path = find_font()
    max_width = 1152 - 2 * 88

    tiny = "全球资本环流下中国的经济策略与影响因素"  # 19 字，无标点，单行只到 48px
    font, lines = _fit_title(draw, tiny, font_path, max_width, _TITLE_BAND)
    assert len(lines) > 1, f"仍然单行（{font.size}px）⇒ 兜底没生效"
    assert font.size > _TITLE_FALLBACK_GATE, "折行没换来更大字号"
    assert "".join(lines) == tiny, "兜底折行吞字或多字"

    ok = "电磁弹射改蒸汽和美韩同盟"  # 12 字无标点，单行 80px > 门槛
    font, lines = _fit_title(draw, ok, font_path, max_width, _TITLE_BAND)
    assert lines == [ok], f"门槛之上不该折行，却排成了 {lines}"


def test_balanced_split_never_leaves_a_function_word_at_line_end():
    """兜底折行的切点不许把单字虚词甩在行尾（「…特高课和 / 我们的…」很难读）。"""
    from bilirec.post.cover import _balanced_lines

    text = "日本新特高课和我们的反诈之路"
    lines = _balanced_lines(text, 2)
    assert "".join(lines) == text
    # 期望值写死：把 `_LINE_TAIL_AVOID` 掏空后 `endswith(())` 恒为 False，
    # 只写"不等于常量里的字"那种断言会**假绿**（变异检查实测过）。
    assert lines == ["日本新特高课", "和我们的反诈之路"], f"切点没避开行尾虚词：{lines}"
    func_words = (
        "和", "与", "或", "及", "跟", "同", "对", "为",
        "把", "被", "在", "就", "都", "也", "而", "则",
    )
    for line in lines[:-1]:
        assert not line.endswith(func_words), f"行尾是虚词：{line!r}"
    probes = [
        "美国中期选举之后全球经济格局到底会往哪个方向走",
        text,
        "全球资本环流下中国的经济策略与影响因素",
    ]
    for parts in (2, 3):
        for probe in probes:
            got = _balanced_lines(probe, parts)
            assert "".join(got) == probe, f"{probe[:8]}… 切成 {parts} 段时吞字"
            assert len(got) <= parts
            for line in got[:-1]:
                assert not line.endswith(func_words), f"行尾是虚词：{line!r}"


def test_short_title_stays_on_one_line(tmp_path):
    """短标题不分行——单行已经是字号上限，分行换不来更大字号就不该分。"""
    blank = tmp_path / "blank.jpg"
    out = tmp_path / "one-line.jpg"
    render_cover(blank, name="", title="", start_time=None)
    render_cover(out, name="", title="黄金军，集合", start_time=None)  # 6 字，含逗号

    left, top, right, bottom = _TITLE_BOX
    with Image.open(blank) as b, Image.open(out) as im:
        base, drawn = _gray(b, _TITLE_BOX), _gray(im, _TITLE_BOX)

    width = right - left
    rows = {
        i // width
        for i, (a, c) in enumerate(zip(drawn, base, strict=True))
        if abs(a - c) > 40
    }
    assert rows, "标题一个字都没画出来"
    span = max(rows) - min(rows) + 1
    assert span < (bottom - top) / 2, f"短标题墨迹纵向跨 {span}px ⇒ 被拆成了多行"


def test_short_title_uses_the_full_size_cap():
    """短标题必须吃满字号上限——不是"随便挑个能看的大小"。

    防的是退化版：把短标题也按某个固定小字号画（封面在信息流里发空）。
    **上限本身是用户定的观感值**（2026-10-07 从 144 调回 104，因为
    "inflation" 这类短标题在 144px 下视觉过大），改上限不该让这条变红。
    """
    from PIL import ImageDraw

    from bilirec.post.cover import _TITLE_BAND, _TITLE_MAX_SIZE

    draw = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    max_width = 1152 - 2 * 88
    font, lines = _fit_title(draw, "测试标题", find_font(), max_width, _TITLE_BAND)
    assert lines == ["测试标题"]
    assert font.size == _TITLE_MAX_SIZE, f"短标题只用了 {font.size}px，没吃满上限"
