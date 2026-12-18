"""check_artifacts：agent 自检命令与流水线共用的产物硬契约校验。"""

from bilirec.post.check_artifacts import main
from bilirec.post.outline_checks import check_artifacts


def _write(tmp_path, toc_text, md_text, anchored_text=None):
    toc = tmp_path / "x.toc.txt"
    md = tmp_path / "x.analysis.md"
    toc.write_text(toc_text, encoding="utf-8")
    md.write_text(md_text, encoding="utf-8")
    anchored = None
    if anchored_text is not None:
        anchored = tmp_path / "x.anchored.txt"
        anchored.write_text(anchored_text, encoding="utf-8")
    return toc, md, anchored


def _valid_md():
    return (
        "## 本期核心判断\n\n"
        "* 这场在讲测试。\n\n"
        "## [00:00 - 05:00] 开场\n"
        "**核心观点**：测试开场\n\n"
        "* **要点一**\n  * 论据一。\n\n"
        "## [05:00 - 10:00] 收尾\n"
        "**核心观点**：测试收尾\n\n"
        "* **要点二**\n  * 论据二。\n"
    )


def _valid_toc():
    return "00:00 开场\n05:00 收尾\n"


def test_ok_report_stats(tmp_path):
    toc, md, _ = _write(tmp_path, _valid_toc(), _valid_md())
    report = check_artifacts(toc_path=toc, md_path=md, duration_sec=600)
    assert report.ok, report.errors
    assert report.stats["topics"] == 2
    assert report.stats["gap_sec"] == 0
    assert report.stats["toc_chars"] == len(_valid_toc())
    assert report.stats["md_chars"] == len(_valid_md())


def test_reports_all_errors_at_once(tmp_path):
    """旧实现只返回第一条；自检命令必须一次列全，agent 才能一轮改完。"""
    toc, md, _ = _write(tmp_path, "00:00 " + "标题" * 600 + "\n", _valid_md())
    report = check_artifacts(toc_path=toc, md_path=md, duration_sec=600, max_md_chars=50)
    assert not report.ok
    text = "；".join(report.errors)
    assert "TOC 超限" in text
    assert "analysis.md 正文超限" in text


def test_missing_files(tmp_path):
    report = check_artifacts(
        toc_path=tmp_path / "no.toc.txt",
        md_path=tmp_path / "no.analysis.md",
        duration_sec=600,
    )
    assert "TOC 缺失" in report.errors[0]
    assert "analysis.md 缺失" in report.errors[1]


def test_toc_line_count_mismatch(tmp_path):
    toc, md, _ = _write(tmp_path, "00:00 开场\n", _valid_md())
    report = check_artifacts(toc_path=toc, md_path=md, duration_sec=600)
    assert any("TOC 行数 1 与话题数 2 不一致" in e for e in report.errors)


def test_bad_toc_line_format(tmp_path):
    toc, md, _ = _write(tmp_path, "[00:00] 开场\n05:00 收尾\n", _valid_md())
    report = check_artifacts(toc_path=toc, md_path=md, duration_sec=600)
    assert any("TOC 行格式非法" in e for e in report.errors)


def test_coverage_gap_over_limit(tmp_path):
    md = (
        "## [00:00 - 01:00] 开场\n**核心观点**：开场\n\n* **p**\n  * x。\n\n"
        "## [09:00 - 10:00] 收尾\n**核心观点**：收尾\n\n* **p**\n  * y。\n"
    )
    toc, md_path, _ = _write(tmp_path, "00:00 开场\n09:00 收尾\n", md)
    report = check_artifacts(toc_path=toc, md_path=md_path, duration_sec=600)
    assert any("覆盖缺口累计" in e for e in report.errors)
    assert report.stats["gap_sec"] > 300


def test_blank_topics_majority(tmp_path):
    md = (
        "## [00:00 - 05:00] 甲\n**核心观点**：有内容\n\n"
        "## [05:00 - 10:00] 乙\n**核心观点**：有内容\n"
    )
    toc, md_path, _ = _write(tmp_path, "00:00 甲\n05:00 乙\n", md)
    report = check_artifacts(toc_path=toc, md_path=md_path, duration_sec=600)
    assert any("异常空白话题 2/2" in e for e in report.errors)


def test_boundary_warnings_advisory_only(tmp_path):
    anchored = "[00:00] 一\n[00:02] 二\n[05:00] 三\n"
    md = (
        "## 本期核心判断\n\n* 一句话判断。\n\n"
        "## [00:01 - 05:00] 开场\n**核心观点**：开场\n\n* **p**\n  * x。\n\n"
        "## [05:00 - 10:00] 收尾\n**核心观点**：收尾\n\n* **p**\n  * y。\n"
    )
    toc, md_path, anchored_path = _write(
        tmp_path, "00:01 开场\n05:00 收尾\n", md, anchored_text=anchored
    )
    report = check_artifacts(
        toc_path=toc, md_path=md_path, duration_sec=600, anchored_path=anchored_path
    )
    assert report.ok, report.errors
    assert any("第 1 节 start 00:01" in w and "吸附" in w for w in report.warnings)


def test_boundary_far_off_says_wont_snap(tmp_path):
    anchored = "[00:00] 一\n[05:00] 三\n"
    md = (
        "## [00:30 - 05:00] 开场\n**核心观点**：开场\n\n* **p**\n  * x。\n\n"
        "## [05:00 - 10:00] 收尾\n**核心观点**：收尾\n\n* **p**\n  * y。\n"
    )
    toc, md_path, anchored_path = _write(
        tmp_path, "00:30 开场\n05:00 收尾\n", md, anchored_text=anchored
    )
    report = check_artifacts(
        toc_path=toc, md_path=md_path, duration_sec=600, anchored_path=anchored_path
    )
    assert any("不会吸附" in w for w in report.warnings)


def test_cli_exit_codes(tmp_path, capsys):
    toc, md, anchored = _write(tmp_path, _valid_toc(), _valid_md(), anchored_text="[00:00] a\n")
    assert main([str(anchored), str(toc), str(md), "10:00"]) == 0
    out = capsys.readouterr().out
    assert "OK" in out and "2 话题" in out

    toc.write_text("00:00 " + "标" * 400 + "\n", encoding="utf-8")
    assert main([str(anchored), str(toc), str(md), "10:00"]) == 1
    out = capsys.readouterr().out
    assert "ERROR" in out and "FAILED" in out


def test_toc_empty(tmp_path):
    toc, md, _ = _write(tmp_path, "", _valid_md())
    report = check_artifacts(toc_path=toc, md_path=md, duration_sec=600)
    assert "TOC 为空" in report.errors


def test_selfcheck_command_survives_quotes_and_spaces(tmp_path):
    """任务消息里的自检命令是拼给 bash 的：路径含空格/单引号也必须能原样跑。"""
    import subprocess

    from bilirec.post.analyze import _build_check_cmd

    d = tmp_path / "a b'c"
    d.mkdir()
    toc, md, anchored = _write(d, _valid_toc(), _valid_md(), anchored_text="[00:00] a\n")
    cmd = _build_check_cmd(anchored, toc, md, "10:00", 20000)
    r = subprocess.run(cmd, shell=True, cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "OK" in r.stdout


def _md_without_lead():
    return (
        "## [00:00 - 05:00] 开场\n"
        "**核心观点**：测试开场\n\n"
        "* **要点一**\n  * 论据一。\n\n"
        "## [05:00 - 10:00] 收尾\n"
        "**核心观点**：测试收尾\n\n"
        "* **要点二**\n  * 论据二。\n"
    )


def test_missing_core_judgment_rejected(tmp_path):
    """「本期核心判断」是硬契约：缺了它，笔记照样能发，但读者入口没了。"""
    toc, md, _ = _write(tmp_path, _valid_toc(), _md_without_lead())
    report = check_artifacts(toc_path=toc, md_path=md, duration_sec=600)
    assert any("缺少「本期核心判断」" in e for e in report.errors)


def test_bold_core_judgment_rejected(tmp_path):
    """2026-11-19 线上：标题写成加粗行，extract_note_body 从首个 ## 取起，整节被丢。"""
    md_text = "**本期核心判断**\n\n* 一句话判断。\n\n" + _md_without_lead()
    toc, md, _ = _write(tmp_path, _valid_toc(), md_text)
    report = check_artifacts(toc_path=toc, md_path=md, duration_sec=600)
    assert any("加粗行" in e and "## 本期核心判断" in e for e in report.errors)


def test_core_judgment_must_precede_first_topic(tmp_path):
    md_text = _md_without_lead() + "\n## 本期核心判断\n\n* 一句话判断。\n"
    toc, md, _ = _write(tmp_path, _valid_toc(), md_text)
    report = check_artifacts(toc_path=toc, md_path=md, duration_sec=600)
    assert any("必须写在第一个话题节之前" in e for e in report.errors)


def test_core_judgment_needs_content(tmp_path):
    md_text = "## 本期核心判断\n\n" + _md_without_lead()
    toc, md, _ = _write(tmp_path, _valid_toc(), md_text)
    report = check_artifacts(toc_path=toc, md_path=md, duration_sec=600)
    assert any("没有内容" in e for e in report.errors)


def test_md_header_in_body_rejected(tmp_path):
    """任务消息要求正文不写文件头（代码会补），否则发布稿双 H1。"""
    toc, md, _ = _write(tmp_path, _valid_toc(), "# 我自己写的标题\n" + _valid_md())
    report = check_artifacts(toc_path=toc, md_path=md, duration_sec=600)
    assert any("不要写文件头" in e for e in report.errors)


def test_first_topic_before_first_subtitle_is_not_warned(tmp_path):
    """开场静默允许首话题 start 早于首条字幕，不该报「不会吸附」误导模型。"""
    anchored = "[00:30] 一\n[05:00] 二\n"
    toc, md, anchored_path = _write(
        tmp_path, _valid_toc(), _valid_md(), anchored_text=anchored
    )
    report = check_artifacts(
        toc_path=toc, md_path=md, duration_sec=600, anchored_path=anchored_path
    )
    assert report.ok, report.errors
    assert not any("第 1 节 start" in w for w in report.warnings)


def test_selfcheck_command_resolves_relative_paths(tmp_path, monkeypatch):
    """单视频入口允许相对路径：命令必须 resolve 成绝对路径，否则 pi 的
    cwd=mv_dir 会把它们再解析一次。"""
    import subprocess

    from bilirec.post.analyze import _build_check_cmd

    _write(tmp_path, _valid_toc(), _valid_md(), anchored_text="[00:00] a\n")
    monkeypatch.chdir(tmp_path)
    cmd = _build_check_cmd(
        "x.anchored.txt", "x.toc.txt", "x.analysis.md", "10:00", 20000
    )
    r = subprocess.run(cmd, shell=True, cwd="/", capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
