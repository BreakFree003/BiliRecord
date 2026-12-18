import pytest

from bilirec.post.quill import (
    extract_note_body,
    markdown_to_quill,
    md_to_article_paragraphs,
)


def test_heading_bold():
    delta = markdown_to_quill("# 标题")
    assert delta[0]["insert"] == "标题"
    assert delta[0]["attributes"]["bold"] is True


def test_h2_bold():
    # B 站公开版渲染忽略 header 属性；size 只接受 px 值（实测 huge/large 丢弃，
    # 22px 生效 → ql-size-22px）。话题标题用 size=22px 产生字号层级。
    delta = markdown_to_quill("## 话题")
    assert delta[0]["insert"] == "话题"
    assert delta[0]["attributes"]["bold"] is True
    assert delta[0]["attributes"]["size"] == "22px"
    assert "header" not in delta[0]["attributes"]


def test_inline_bold():
    delta = markdown_to_quill("**核心观点**：内容")
    bold_parts = [d for d in delta if d.get("attributes", {}).get("bold")]
    assert any(d["insert"] == "核心观点" for d in bold_parts)
    inserts = [d.get("insert") for d in delta]
    assert "：内容" in inserts


def test_empty_line():
    delta = markdown_to_quill("A\n\nB")
    assert any(d.get("insert") == "\n" for d in delta)


def test_quote_italic():
    delta = markdown_to_quill("> 引用")
    assert delta[0]["insert"] == "引用"
    assert delta[0]["attributes"]["italic"] is True


def test_extract_note_body_strips_header_and_footer():
    """2026-08-18（pi 链路）：只去文件末尾 ---；中部 --- 保留不丢末话题。"""
    md = "# 标题\n\n> 录制时间\n> 直播间\n\n## 话题\n\n**核心观点**：内容\n\n---\n\n尾注"
    body = extract_note_body(md)
    assert "# 标题" not in body
    assert "录制时间" not in body
    assert "## 话题" in body
    assert "核心观点" in body
    assert "尾注" in body, "中部 --- 后的内容保留（末话题不丢）"
    assert not body.rstrip().endswith("---")


def test_extract_note_body_pi_shape_no_separator():
    """pi 真实产物形状：节间空行、无 ---，正文完整到文件尾。"""
    md = (
        "## [00:06 - 10:11] 放歌\n**核心观点**：无实质内容\n\n"
        "## [10:23 - 14:53] 市场风险提示\n**核心观点**：警告\n"
        "* **要点**\n  * 论据"
    )
    body = extract_note_body(md)
    assert body.endswith("论据"), "无 --- 时正文到文件尾（末话题不丢）"


def test_extract_note_body_trailing_separator_stripped():
    """旧版产物形状：文件末尾 ---（剥离后正文不以此为结尾）。"""
    md = "## 话题\n\n**核心观点**：内容\n\n---"
    body = extract_note_body(md)
    assert body.rstrip().endswith("内容")
    assert "---" not in body


def test_extract_note_body_no_h2_returns_empty():
    assert extract_note_body("# 只有标题\n\n> 元信息") == ""
    assert extract_note_body("") == ""


@pytest.mark.parametrize(
    ("md", "expected", "bold_head", "list_count"),
    [
        ("* **标签**：内容\n  * 子要点", "标签：内容\n子要点\n", "标签", 1),
        ("* **要点标题**\n  * 论据一\n  * 论据二",
         "要点标题\n论据一\n论据二\n", "要点标题", 2),
    ],
    ids=["bold-with-tail", "multiple-list-items"],
)
def test_strips_list_markers_bullet_no_indent(md, expected, bold_head, list_count):
    # PHASE2 输出 `* **标签**：内容` 与 `  * 子要点`：要点标题剥离 `*` 保留加粗；
    # 缩进论据行 → 真实列表项，统一无 indent（2026-08-12：indent:1 → 76.5px
    # 深缩进，无 indent → 25.5px 自然缩进）
    delta = markdown_to_quill(md)
    assert "".join(d.get("insert", "") for d in delta) == expected
    assert delta[0] == {"insert": bold_head, "attributes": {"bold": True}}
    list_ops = [d for d in delta if "list" in d.get("attributes", {})]
    assert len(list_ops) == list_count
    assert all(op["attributes"] == {"list": "bullet"} for op in list_ops)


def test_dash_list_items_use_real_list():
    # 论据行 `- 内容` → quill list 属性（真实列表渲染，不再用 `- ` 字面符号）。
    # quill 标准格式：文本 op 无属性 + 结尾换行 op 带 list 属性。
    delta = markdown_to_quill("**核心观点**：内容\n- 论据一\n- **加粗论据**：细节")
    list_ops = [d for d in delta if "list" in d.get("attributes", {})]
    assert len(list_ops) == 2
    assert list_ops[0]["attributes"] == {"list": "bullet"}
    assert list_ops[0]["insert"] == "\n"
    assert "论据一" in [d.get("insert") for d in delta]
    # 加粗论据的加粗部分保留
    bold_ops = [d for d in delta if d.get("attributes", {}).get("bold")]
    assert any(o["insert"] == "加粗论据" for o in bold_ops)
    assert delta[0].get("attributes") == {"bold": True}


def test_consecutive_blank_lines_collapsed():
    # 连续空行合并为单个空行（段落间距均匀，避免话题间 2-3 个 `<p><br></p>`）
    delta = markdown_to_quill("## 话题一\n\n\n\n**核心观点**：内容\n\n---\n\n\n## 话题二")
    inserts = [d.get("insert") for d in delta]
    text = "".join(inserts)
    assert "\n\n\n" not in text
    assert text.count("\n\n") == 2


def test_list_marker_only_at_line_start():
    # 行内 `*`（如乘法或编号外）不应被误剥离
    delta = markdown_to_quill("价格 2*3=6")
    inserts = [d.get("insert") for d in delta]
    assert "2*3=6" in "".join(inserts)


def test_extract_note_body_strips_trailing_blank_lines():
    """正文尾部多行空行 → 剥离（while 循环）；无 --- 也正确截断。"""
    md = "## 话题\n\n**核心观点**：内容\n\n\n\n"
    body = extract_note_body(md)
    assert body.rstrip().endswith("内容")
    assert body == "## 话题\n\n**核心观点**：内容"


def test_list_flush_on_heading():
    """md_to_article_paragraphs：list 项后紧跟 ## 标题 → 列表先 flush（para_type 6，
    同组 combine_hash），标题另起段（para_type 9，保留完整时间戳）。"""
    ps = md_to_article_paragraphs("- 论据一\n- 论据二\n## [00:01 - 00:02] 新话题")
    types = [p["para_type"] for p in ps]
    assert types == [6, 6, 9], f"实际段落类型: {types}"
    assert ps[0]["format"]["list_format"]["theme"] == "dot"
    assert ps[0]["format"]["combine_hash"] == ps[1]["format"]["combine_hash"]
    title_text = "".join(n.get("word", {}).get("words", "") for n in ps[2]["text"]["nodes"])
    assert title_text == "[00:01 - 00:02] 新话题"
