"""`bilirec/post/feishu.py` 的契约测试：退出码怎么算成功、链接怎么解析、失败不抛异常。

这些用例**不触网**：全部把 `subprocess.run` 换成假进程。真实发布只在线上跑
（`conftest.py` 里还兜了一层 autouse，防别的用例误发文档）。
"""

import subprocess
from pathlib import Path

from bilirec.post import feishu


def _fake_run(returncode, stdout="", stderr=""):
    """伪造 subprocess.CompletedProcess；记录调用参数供断言。"""
    calls = []

    def _run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    return _run, calls


def _md(tmp_path):
    p = tmp_path / "主播2026-11-11T19_31_20.flv.analysis.md"
    p.write_text("## 话题\n内容\n", encoding="utf-8")
    return p


def test_publish_success_returns_url(monkeypatch, tmp_path):
    """退出码 0 + stdout 里那行 URL = 成功，链接原样带出。"""
    run, calls = _fake_run(0, stdout="https://feishu.cn/docx/abc123\n")
    monkeypatch.setattr(feishu.subprocess, "run", run)
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/opt/homebrew/bin/node")

    result = feishu.publish_markdown(_md(tmp_path), title="标题")

    assert result.ok and result.url == "https://feishu.cn/docx/abc123"
    assert result.error == ""
    cmd = calls[0][0]
    # 默认 trim_header=False:发的是原文件本身，不写副本
    assert Path(cmd[2]).name == "主播2026-11-11T19_31_20.flv.analysis.md"
    assert cmd[0].endswith("node")
    assert cmd[1].endswith("feishu-publish.mjs")
    assert cmd[-2:] == ["--title", "标题"]


def test_exit_code_2_with_url_is_still_success_with_warning(monkeypatch, tmp_path):
    """退出码 2 = 文档已建好但补图/设公开有一步失败：链接可用，必须算成功。

    判别点：把 `returncode == 2` 当初失败返回，这条会红 —— 那会把一篇已经能
    打开的文档白白丢掉，还要人工重发。
    """
    run, _ = _fake_run(2, stdout="https://feishu.cn/docx/ok\n", stderr="设公开失败")
    monkeypatch.setattr(feishu.subprocess, "run", run)
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(_md(tmp_path))

    assert result.ok
    assert result.url == "https://feishu.cn/docx/ok"
    assert "设公开失败" in result.warning


def test_exit_code_1_is_failure_with_stderr_reason(monkeypatch, tmp_path):
    """退出码 1 = 没发出去：ok 必须为假，并把 stderr 那句原因带出来。"""
    run, _ = _fake_run(1, stderr="找不到 ~/.agents/feishu.env")
    monkeypatch.setattr(feishu.subprocess, "run", run)
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(_md(tmp_path))

    assert not result.ok
    assert result.url is None
    assert "feishu.env" in result.error


def test_missing_node_does_not_raise(monkeypatch, tmp_path):
    """缺 node:返回失败结果，不抛异常(不能掀翻整场处理)。"""
    monkeypatch.setattr(feishu.shutil, "which", lambda name: None)

    result = feishu.publish_markdown(_md(tmp_path))

    assert not result.ok and "node" in result.error


def test_missing_script_does_not_raise(monkeypatch, tmp_path):
    """脚本被挪走 / 没装：同样只返回失败结果。"""
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")
    monkeypatch.setattr(feishu, "PUBLISH_SCRIPT", Path("/nonexistent/feishu-publish.mjs"))

    result = feishu.publish_markdown(_md(tmp_path))

    assert not result.ok and "发布脚本" in result.error


def test_missing_markdown_is_reported_before_spawning(monkeypatch, tmp_path):
    """正文产物不存在时不调外部脚本（否则会白跑一次导入任务）。"""
    called = []
    monkeypatch.setattr(feishu.subprocess, "run", lambda *a, **kw: called.append(1))
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(tmp_path / "nope.analysis.md")

    assert not result.ok and "文件不存在" in result.error
    assert called == []


def test_last_url_prefers_the_final_line():
    """stdout 里出现多个链接时取最后一个（进度行可能也带 URL）。"""
    text = "进度 https://open.feishu.cn/task/1\nhttps://feishu.cn/docx/final\n"
    assert feishu._last_url(text) == "https://feishu.cn/docx/final"
    assert feishu._last_url("") is None


def test_strip_note_header_keeps_text_when_headings_are_missing():
    """结构异常（没有 `## `）时原样发——宁可多几行抬头，也不发空文档。"""
    text = "纯文本没有二级标题\n第二行\n"
    assert feishu._strip_note_header(text) == text


def test_publish_trims_header_from_a_same_directory_copy(monkeypatch, tmp_path):
    """`trim_header=True` 时上传的是剥过头的副本，且副本落在**同目录**、跑完删掉。

    同目录是硬要求：`.mjs` 按文件所在目录解析相对图片路径，放 /tmp 会让图全丢。
    """
    md = _md(tmp_path)
    md.write_text("# 房间 深度分析\n\n> 录制时间：2026-11-11\n## 话题\n正文\n", encoding="utf-8")
    run, calls = _fake_run(0, stdout="https://feishu.cn/docx/t\n")
    monkeypatch.setattr(feishu.subprocess, "run", run)
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(md, title="T", trim_header=True)

    assert result.ok
    uploaded = Path(calls[0][0][2])
    assert uploaded.parent == md.parent, "必须与源文件同目录（相对图片路径才解析得到）"
    assert uploaded.name.endswith(".md")
    assert not uploaded.exists(), "临时副本要清掉，否则留在录播目录被当文本产物归档"
    assert md.read_text(encoding="utf-8").startswith("# 房间 深度分析"), "源文件不得被改写"


# ---------------------------------------------------------------------------
# 2026-11-12 评审之后的补测：超时 / 信号杀救 URL、退出码 2 的公开区分、
# 读写异常不穿透、剥头与 `quill.extract_note_body` 同口径、错误原文取头部。
# ---------------------------------------------------------------------------


def test_timeout_still_salvages_the_url_already_printed(monkeypatch, tmp_path):
    """超时点常落在「打印 URL」之后：文档可能已建好甚至已公开，链接不能丢。

    `.mjs` 是**先** `console.log(url)` 再补图再设公开，而封装超时(300s)与脚本
    内部的轮询预算几乎同量级，这条边界现实会撞上。判别点：超时分支只返回
    `PublishResult(error=...)` 而不从已捕获的 stdout 里救 URL,这条必红 ——
    后果是下一轮再建第二篇文档(幂等守卫只拦成功)。
    """
    def boom(cmd, **kwargs):
        raise subprocess.TimeoutExpired(
            cmd,
            kwargs.get("timeout", 0),
            output="https://feishu.cn/docx/late\n",
            stderr="可见性: 互联网上拿到链接的人都能读\n",
        )

    monkeypatch.setattr(feishu.subprocess, "run", boom)
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(_md(tmp_path), timeout=5)

    assert result.ok, result.error
    assert result.url == "https://feishu.cn/docx/late"
    assert "超时" in result.warning


def test_timeout_without_url_is_still_a_failure(monkeypatch, tmp_path):
    """超时且 stdout 里没有链接 = 真没发出去，照旧算失败(别把兜底放过去)。"""
    def boom(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 0), output="导入中...\n")

    monkeypatch.setattr(feishu.subprocess, "run", boom)
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(_md(tmp_path), timeout=5)

    assert not result.ok and "超时" in result.error


def test_killed_process_keeps_the_url_it_already_printed(monkeypatch, tmp_path):
    """被信号杀掉(负返回码)= 输出已经拿到了，只是进程没走完：有链接就算发成了。"""
    run, _ = _fake_run(
        -9,
        stdout="https://feishu.cn/docx/killed\n",
        stderr="可见性: 互联网上拿到链接的人都能读\n",
    )
    monkeypatch.setattr(feishu.subprocess, "run", run)
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(_md(tmp_path))

    assert result.ok, result.error
    assert result.url == "https://feishu.cn/docx/killed"
    assert "被信号" in result.warning or "signal" in result.warning.lower()


def test_exit_code_2_image_failure_counts_as_public(monkeypatch, tmp_path):
    """退出码 2 里「补图失败」是外观问题：文档确实对互联网公开了。"""
    run, _ = _fake_run(
        2,
        stdout="https://feishu.cn/docx/img\n",
        stderr="可见性: 互联网上拿到链接的人都能读\n图片: 0/2 成功\n",
    )
    monkeypatch.setattr(feishu.subprocess, "run", run)
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(_md(tmp_path))

    assert result.ok and result.public is True


def test_exit_code_2_public_failure_is_flagged_not_hidden(monkeypatch, tmp_path):
    """退出码 2 里「设公开失败」(1063003 等)= 外人点开无权访问，必须能被识别。

    判别点：把两种情况都当 `public=True`,调用方就只剩一行 stderr,读者点开是
    无权访问而无人值守不知道 —— 这条必红。
    """
    run, _ = _fake_run(
        2,
        stdout="https://feishu.cn/docx/private\n",
        stderr="可见性: 设公开失败 —— 飞书拒绝了这个操作(1063003)\n",
    )
    monkeypatch.setattr(feishu.subprocess, "run", run)
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(_md(tmp_path))

    assert result.ok, "文档建好了，链接仍要带出来"
    assert result.public is False
    assert "1063003" in result.warning


def test_non_utf8_markdown_does_not_raise(monkeypatch, tmp_path):
    """非 UTF-8 的 analysis.md:剥头要在**不抛**的前提下做(以前 UnicodeDecodeError 穿透)。"""
    md = tmp_path / "主播.flv.analysis.md"
    md.write_bytes("## 中文话题\n正文\n".encode("gbk"))
    run, _ = _fake_run(0, stdout="https://feishu.cn/docx/gbk\n")
    monkeypatch.setattr(feishu.subprocess, "run", run)
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(md, trim_header=True)

    assert result.ok, result.error


def test_write_failure_does_not_raise_and_leaves_no_copy(monkeypatch, tmp_path):
    """临时副本写一半就失败(磁盘满 / 目录只读):返回失败结果,**不留半截 .trim.md**。

    半截副本留在录播目录会被当文本产物归档/上传；以前 `write_text` 在 try 之外,
    既穿透异常又留残骸。
    """
    md = _md(tmp_path)
    md.write_text("# 房间 深度分析\n## 话题\n正文\n", encoding="utf-8")
    real_write = Path.write_text

    def flaky(self, text, encoding=None, *a, **kw):
        real_write(self, text[:2], encoding=encoding)
        raise OSError("磁盘满")

    monkeypatch.setattr(Path, "write_text", flaky)
    called = []
    monkeypatch.setattr(feishu.subprocess, "run", lambda *a, **kw: called.append(1))
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(md, trim_header=True)

    assert not result.ok and "磁盘满" in result.error
    assert called == [], "副本没写成就别去跑外部脚本"
    assert not (tmp_path / f".{md.stem}.trim{md.suffix}").exists()


def test_strip_note_header_drops_trailing_separator_like_note_body():
    """剥头与 `quill.extract_note_body` 同口径：尾部空行与结尾 `---` 也一并去掉。

    B 站笔记提交的就是这一段；飞书那份不该多出一行分隔线。
    """
    from bilirec.post.quill import extract_note_body

    md = "# 房间 深度分析\n\n## 话题\n正文\n\n---\n"

    out = feishu._strip_note_header(md)

    assert out.strip() == "## 话题\n正文"
    assert "---" not in out, "结尾分隔线也要去掉"
    assert "深度分析" not in out
    # 与 B 站笔记正文同一口径(同一份实现，不是各写一遍)
    assert out == extract_note_body(md)


def test_long_stderr_keeps_the_human_reason_at_the_head(monkeypatch, tmp_path):
    """脚本失败时人话在 stderr **开头**(`错误: <原因>`),JSON detail 在后。

    判别点：取末尾 300 字符,`错误:` 那行会被截掉，只剩 JSON 中段 —— 通知里
    就看不到到底哪一步失败了。
    """
    run, _ = _fake_run(
        1,
        stderr='错误: 文件不存在: /x/y.md\n{"code": 123, "msg": "detail", "data": "'
        + "x" * 400
        + '"}\n',
    )
    monkeypatch.setattr(feishu.subprocess, "run", run)
    monkeypatch.setattr(feishu.shutil, "which", lambda name: "/usr/local/bin/node")

    result = feishu.publish_markdown(_md(tmp_path))

    assert not result.ok
    assert "错误: 文件不存在" in result.error
