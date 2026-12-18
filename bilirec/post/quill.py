import re


def extract_note_body(md):
    """正文范围：首个 `## ` 话题标题到文件尾（去掉结尾分隔行）。

    2026-08-18 修复（pi 链路）：旧实现找"最后一个 ---"并截断在其后——pi 产物
    节间用空行分隔、无结尾 ---，若 md 中部出现 ---（手动编辑/异常输出）会静默
    丢掉末话题。现改为只去掉文件末尾的 ---（旧版产物恒以 --- 结尾，兼容）。"""
    lines = md.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("## ")), None)
    if start is None:
        return ""
    end = len(lines)
    while end > start and not lines[end - 1].strip():
        end -= 1
    if end > start and lines[end - 1].strip() == "---":
        end -= 1
    return "\n".join(lines[start:end])


def markdown_to_quill(md):
    delta = []
    prev_blank = False
    for line in md.splitlines():
        stripped = line.strip()
        if not stripped:
            if prev_blank:
                continue
            prev_blank = True
            delta.append({"insert": "\n"})
            continue
        if stripped == "---":
            # 分隔符不重置空行状态：其两侧空行仍视为连续空行，整体压缩
            continue
        prev_blank = False
        if line.startswith("## "):
            # B 站笔记公开版渲染忽略 quill header 属性；size 只接受 px 值
            # （实测 huge/large 丢弃，22px/24px/18px/20px 生效 → ql-size-XXpx）。
            # 话题标题用 size=22px + bold，与要点标题（纯 bold）区分层级。
            delta.append({"attributes": {"bold": True, "size": "22px"}, "insert": line[3:].strip()})
            delta.append({"insert": "\n"})
        elif line.startswith("# "):
            delta.append({"attributes": {"bold": True, "header": 1}, "insert": line[2:].strip()})
            delta.append({"insert": "\n"})
        elif line.startswith("> "):
            delta.append({"attributes": {"italic": True}, "insert": line[2:].strip()})
            delta.append({"insert": "\n"})
        else:
            # 论据行（顶格 `- ` 或缩进 `* `）→ 真实列表（2026-08-11：bilinote
            # 渲染器源码确认支持 list 属性，`- ` 字面符号方案退役）；要点标题行
            # （顶格 `* **X**`）剥离 `*` 只留加粗，不进列表。
            indent = len(line) - len(line.lstrip())
            stripped = line.strip()
            is_list_item = stripped.startswith("- ") or (stripped.startswith("* ") and indent > 0)
            if is_list_item:
                text = re.sub(r"^[-*]\s+", "", stripped)
                # 统一无 indent（2026-08-12 公开版实测：indent:1 → 76.5px 深缩进，
                # 无 indent → 25.5px 自然缩进 + 圆点；analyze.py 论据均为 `  * `
                # 缩进行，不再映射为 indent 层级）。
                attrs = {"list": "bullet"}
                parts = re.split(r"(\*\*.*?\*\*)", text)
                for part in parts:
                    if not part:
                        continue
                    if part.startswith("**") and part.endswith("**") and len(part) > 4:
                        delta.append({"attributes": {"bold": True}, "insert": part[2:-2]})
                    else:
                        delta.append({"insert": part})
                delta.append({"insert": "\n", "attributes": attrs})
                continue
            line = re.sub(r"^(\s*)\* ", r"\1", line)
            parts = re.split(r"(\*\*.*?\*\*)", line)
            for part in parts:
                if not part:
                    continue
                if part.startswith("**") and part.endswith("**") and len(part) > 4:
                    delta.append({"attributes": {"bold": True}, "insert": part[2:-2]})
                else:
                    delta.append({"insert": part})
            delta.append({"insert": "\n"})
    return delta


def md_to_article_paragraphs(md):
    """analysis.md 正文（extract_note_body 范围）转专栏文章 editor paragraphs（eva3）。

    规则（对齐编辑器 OpusNodeFactory，2026-08-10 实测）：
    - `## [MM:SS - MM:SS] 标题` → para_type=9 标题段，**保留时间戳前缀**
      （2026-08-13 用户裁定：与笔记渲染一致，文章也显示 [MM:SS]；原先
      剥离时间戳的决策撤销），font_size=22 / font_level="xLarge"
    - `**核心观点**：xxx` → para_type=1 文本段，"核心观点："部分加粗
    - 顶格 `* **标题**`（无缩进）→ para_type=1 加粗文本段，**不进列表**
      （2026-08-13 用户裁定：与笔记渲染一致；原先误作列表项导致标题与
      论据同级、丢失层次关系）
    - 缩进 `  * 论据` / `- 论据` → para_type=6 无序列表项（连续项同
      combine_hash 成一组，theme="dot"）
    - 其他普通行 → para_type=1 文本段
    - 空行与 `---` 跳过
    """
    paragraphs = []
    list_hash = None

    def word_node(words, font_size=17, font_level="regular", bold=False):
        node = {
            "node_type": 1,
            "word": {
                "words": words,
                "font_size": font_size,
                "color": "",
                "dark_color": "",
                "style": {"bold": True} if bold else {},
                "font_level": font_level,
            },
        }
        return node

    def flush_list(nodes_list, hash_key):
        nonlocal list_hash
        if list_hash is not None:
            for nodes in nodes_list:
                paragraphs.append(
                    {
                        "para_type": 6,
                        "format": {
                            "align": 0,
                            "list_format": {"level": 1, "order": 0, "theme": "dot"},
                            "combine_hash": hash_key,
                        },
                        "text": {"nodes": nodes},
                    }
                )
            list_hash = None
            nodes_list.clear()

    def text_paragraph(nodes):
        return {
            "para_type": 1,
            "format": {"indent": {"first_line_indent": 0, "indent": 0}},
            "text": {"nodes": nodes},
        }

    list_nodes = []
    for line in md.splitlines():
        if not line.strip() or line.strip() == "---":
            if list_nodes:
                flush_list(list_nodes, list_hash)
            continue
        if line.startswith("## "):
            if list_nodes:
                flush_list(list_nodes, list_hash)
            # 保留完整 `[MM:SS - MM:SS] 标题`（2026-08-13 用户裁定，与笔记一致）
            title = line[3:].strip()
            paragraphs.append(
                {
                    "para_type": 9,
                    "format": {},
                    "text": {"nodes": [word_node(title, font_size=22, font_level="xLarge")]},
                }
            )
            continue
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        # 列表项：`- ` 任意缩进、或缩进 `* `（顶格 `* **标题**` 是标题行不进列表）
        is_list = stripped.startswith("- ") or (stripped.startswith("* ") and indent > 0)
        if is_list:
            text = re.sub(r"^[-*]\s+", "", stripped)
            nodes = []
            for part in re.split(r"(\*\*.*?\*\*)", text):
                if not part:
                    continue
                if part.startswith("**") and part.endswith("**") and len(part) > 4:
                    nodes.append(word_node(part[2:-2], bold=True))
                else:
                    nodes.append(word_node(part))
            if list_hash is None:
                list_hash = f"list_{len(paragraphs)}_{len(list_nodes)}"
            list_nodes.append(nodes)
            continue
        if list_nodes:
            flush_list(list_nodes, list_hash)
        if line.startswith(("# ", "> ")):
            continue
        # 顶格 `* **标题**` 标题行：剥离 `* `，按加粗文本段输出（不进列表）
        line = re.sub(r"^(\s*)\* ", r"\1", line)
        stripped = line.strip()
        if stripped.startswith("**核心观点**"):
            rest = stripped[len("**核心观点**") :]
            nodes = [word_node("核心观点", bold=True)]
            if rest:
                nodes.append(word_node(rest))
            paragraphs.append(text_paragraph(nodes))
            continue
        nodes = []
        for part in re.split(r"(\*\*.*?\*\*)", stripped):
            if not part:
                continue
            if part.startswith("**") and part.endswith("**") and len(part) > 4:
                nodes.append(word_node(part[2:-2], bold=True))
            else:
                nodes.append(word_node(part))
        paragraphs.append(text_paragraph(nodes))
    if list_nodes:
        flush_list(list_nodes, list_hash)
    return paragraphs
