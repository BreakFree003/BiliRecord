import io
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import pytest

from bilirec.post.analyze import build_analysis_task_message, run_analyze
from bilirec.post.outline_checks import (
    _check_blank_topics,
    _check_coverage,
    _is_shop_topic,
    parse_outline_from_md,
)


def test_check_coverage_full():
    outline = [{"start_sec": 0.0, "end_sec": 300.0}, {"start_sec": 300.0, "end_sec": 600.0}]
    assert _check_coverage(outline, 600) == []


def test_check_coverage_gap_in_middle():
    outline = [{"start_sec": 0.0, "end_sec": 100.0}, {"start_sec": 400.0, "end_sec": 600.0}]
    gaps = _check_coverage(outline, 600)
    assert len(gaps) == 1
    assert gaps[0] == (100.0, 400.0)


def test_check_coverage_trailing_gap():
    outline = [{"start_sec": 0.0, "end_sec": 100.0}]
    gaps = _check_coverage(outline, 400)
    assert len(gaps) == 1
    assert gaps[0] == (100.0, 400.0)


def test_check_coverage_empty_outline():
    assert _check_coverage([], 400) == [(0.0, 400.0)]
    assert _check_coverage([], 50) == []


def test_check_coverage_small_gap_ignored():
    outline = [{"start_sec": 0.0, "end_sec": 100.0}, {"start_sec": 150.0, "end_sec": 300.0}]
    assert _check_coverage(outline, 300) == []


def test_parse_outline_from_md():
    md = (
        "## [00:00 - 02:08] 开场放歌\n\n**核心观点**：直播开场播放歌曲。\n\n---\n\n"
        "## [02:08 - 10:00] 正题\n\n**核心观点**：主要内容讨论。"
    )
    outline = parse_outline_from_md(md)
    assert len(outline) == 2
    assert outline[0]["start"] == "00:00"
    assert outline[0]["end"] == "02:08"
    assert outline[0]["title"] == "开场放歌"
    assert outline[0]["core"] == "直播开场播放歌曲。"
    assert outline[1]["start_sec"] == 128.0


def test_parse_outline_from_md_reversed_topic_keeps_following_cores():
    """反转话题（end<=start）被过滤后，后续话题 core 不丢失（2026-08-18 修复）。"""
    from bilirec.post.analyze import parse_outline_from_md

    md = (
        "## [00:00 - 05:00] 话题一\n**核心观点**：观点一\n\n"
        "## [05:00 - 04:00] 反转话题\n**核心观点**：观点X\n\n"
        "## [06:00 - 10:00] 话题三\n**核心观点**：观点三\n"
    )
    outline = parse_outline_from_md(md)
    assert [t["title"] for t in outline] == ["话题一", "话题三"]
    assert outline[1]["core"] == "观点三", "反转话题跳过不应影响后续话题 core"


def test_parse_outline_from_md_no_core():
    md = "## [00:00 - 02:08] 无核心观点\n\n内容正文"
    outline = parse_outline_from_md(md)
    assert len(outline) == 1
    assert outline[0]["core"] == ""


def test_run_analyze_llm_exception_returns_none(tmp_path, monkeypatch):
    """P1-2：run_analyze 中 pi 调用抛异常时不得穿透到 main，
    应返回 (None, None) 让调用方统一落 analyze_failed + 通知。"""
    srt = tmp_path / "x.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:05,000\n你好\n",
        encoding="utf-8",
    )
    video = tmp_path / "主播2026-07-31T10_00_00.flv"
    video.write_bytes(b"x")
    payload = {
        "name": "主播",
        "url": "http://x",
        "room_title": "测试",
        "start_time": 1000,
        "end_time": 1005,
    }
    config = {"pi_session_dir": ""}
    with patch("bilirec.post.analyze.run_pi_task", side_effect=RuntimeError("pi down")):
        md, outline, _cost = run_analyze(str(srt), video, payload, config)
    assert md is None
    assert outline is None


def _mk_srt_file(tmp_path, seconds=300, step=30):
    srt = tmp_path / "x.flv.srt"
    lines = []
    idx = 1
    for t in range(0, seconds, step):
        end = min(t + step, seconds)
        lines.append(
            f"{idx}\n{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d},000 "
            f"--> {end // 3600:02d}:{end % 3600 // 60:02d}:{end % 60:02d},000\n"
            f"字幕{t}\n"
        )
        idx += 1
    srt.write_text("\n".join(lines), encoding="utf-8")
    return srt


def _fake_run_with_validate():
    """构造 mock run_pi_task：先执行 analyze 传入的 validate 回调，
    校验不过按失败返回（与真实 run_pi_task 的产物校验语义一致）。"""

    def fake_run(config, **kw):
        from bilirec.post.pi_agent import PiResult

        validate = kw.get("validate")
        if validate:
            ok, err = validate()
            if not ok:
                return PiResult(False, error=f"产物校验失败: {err}")
        return PiResult(success=True)

    return fake_run


def _mk_payload(start=0, end=1800):
    return {
        "name": "主播",
        "url": "http://live",
        "room_title": "测试直播",
        "start_time": start,
        "end_time": end,
    }


def test_run_analyze_pi_failure_returns_none(tmp_path):
    """pi 进程失败（超时/退出码非 0 等）→ 返回 (None, None)，原因进 stderr。"""
    srt = _mk_srt_file(tmp_path)
    video = tmp_path / "x.flv"
    video.write_bytes(b"x")
    from bilirec.post.pi_agent import PiResult

    with patch(
        "bilirec.post.analyze.run_pi_task",
        return_value=PiResult(False, error="pi 超时（>1800s）"),
    ), redirect_stderr(io.StringIO()) as err:
        md, outline, _cost = run_analyze(str(srt), video, _mk_payload(), {"pi_session_dir": ""})
    assert (md, outline) == (None, None)
    assert "分析失败: pi 超时" in err.getvalue(), "pi 失败原因必须进 stderr，不能静默返回 None"


def test_run_analyze_coverage_gap_blocks_after_fill(tmp_path):
    """P1-8：产物校验发现覆盖缺口累计 > 5 分钟 → 拦截返回 None（analyze_failed）。"""
    srt = _mk_srt_file(tmp_path, seconds=1800)
    video = tmp_path / "x.flv"
    video.write_bytes(b"x")
    # pi 产物：只覆盖前 5 分钟，缺口 25 分钟 > 300s
    Path(str(video) + ".toc.txt").write_text("00:00 开场\n", encoding="utf-8")
    Path(str(video) + ".analysis.md").write_text(
        "## [00:00 - 05:00] 开场\n**核心观点**：欢迎\n* **要点**\n  * 论据一\n",
        encoding="utf-8",
    )
    with patch("bilirec.post.analyze.run_pi_task", side_effect=_fake_run_with_validate()), \
            redirect_stderr(io.StringIO()) as err:
        md, outline, _cost = run_analyze(
            str(srt), video, _mk_payload(end=1800), {"pi_session_dir": ""}
        )
    assert (md, outline) == (None, None), "缺口超阈值应拦截（analyze_failed）"
    assert "覆盖缺口累计" in err.getvalue(), "应打印缺口拦截原因"


def test_run_analyze_blank_topics_blocks(tmp_path):
    """空白检查：非空话题无要点且超半数 → 校验失败 → analyze_failed。"""
    srt = _mk_srt_file(tmp_path, seconds=600)
    video = tmp_path / "x.flv"
    video.write_bytes(b"x")
    Path(str(video) + ".toc.txt").write_text("00:00 话题一\n05:00 话题二\n", encoding="utf-8")
    Path(str(video) + ".analysis.md").write_text(
        "## [00:00 - 05:00] 话题一\n**核心观点**：内容一\n"
        "## [05:00 - 10:00] 话题二\n**核心观点**：内容二\n",
        encoding="utf-8",
    )
    with patch("bilirec.post.analyze.run_pi_task", side_effect=_fake_run_with_validate()), \
            redirect_stderr(io.StringIO()) as err:
        md, outline, _cost = run_analyze(
            str(srt), video, _mk_payload(end=600), {"pi_session_dir": ""}
        )
    assert (md, outline) == (None, None), "异常空白话题超半数应拦截"
    assert "异常空白话题" in err.getvalue(), "应打印空白拦截原因"


_ARTIFACT_FAILURES = [
    pytest.param({}, "TOC 缺失", id="toc-missing"),
    pytest.param({"toc": "   \n",
                  "md": "## [00:00 - 05:00] 开场\n**核心观点**：欢迎\n"}, "TOC 为空",
                 id="toc-empty"),
    pytest.param({"toc": "不是时间戳格式的标题行\n",
                  "md": "## [00:00 - 05:00] 开场\n**核心观点**：欢迎\n"},
                 "TOC 行格式非法", id="toc-bad-format"),
    pytest.param({"toc": "00:00 开场\n"}, "analysis.md 缺失", id="md-missing"),
    pytest.param({"toc": "00:00 开场\n", "md": "没有话题标题的纯文本\n"},
                 "解析失败", id="md-parse-fail"),
    pytest.param({"toc": "00:00 话题一\n05:00 话题二\n",
                  "md": "## [00:00 - 05:00] 话题一\n**核心观点**：内容一\n"},
                 "TOC 行数", id="count-mismatch"),
]


@pytest.mark.parametrize("files, reason", _ARTIFACT_FAILURES)
def test_artifact_validation_failure_returns_none(tmp_path, files, reason):
    """产物校验不通过 → None，且原因必须进 stderr。

    只断 `md is None` 不够：去掉 analyze 的失败分支后，后续读文件抛的异常会被
    外层兜住、同样返回 None（假绿）。所以必须断 stderr 里的「分析失败」。
    """
    srt = _mk_srt_file(tmp_path)
    video = tmp_path / "x.flv"
    video.write_bytes(b"x")
    for suffix, text in files.items():
        path = (Path(str(video) + ".toc.txt") if suffix == "toc"
                else Path(str(video) + ".analysis.md"))
        path.write_text(text, encoding="utf-8")
    with patch("bilirec.post.analyze.run_pi_task", side_effect=_fake_run_with_validate()), \
            redirect_stderr(io.StringIO()) as err:
        md, outline, _cost = run_analyze(str(srt), video, _mk_payload(), {"pi_session_dir": ""})
    assert (md, outline) == (None, None), f"{reason}: 校验失败必须返回 None"
    assert "分析失败" in err.getvalue(), f"{reason}: 失败原因必须进 stderr（否则假绿）"
    assert reason in err.getvalue(), f"{reason}: stderr 应包含具体原因"


def test_run_analyze_e2e_pi(tmp_path, monkeypatch):
    """端到端：pi 产物通过校验 → 组装（header 补写 + snap + outline_out）。"""
    srt = _mk_srt_file(tmp_path, seconds=1800)
    video = tmp_path / "x.flv"
    video.write_bytes(b"x")
    # 预写一个行数合法、内容与 outline 不同的 toc：run_analyze 必须按 outline 重排覆盖，
    # 不重写（或只做校验）都会留下「旧话题」，这里就会红。
    toc_path = Path(str(video) + ".toc.txt")
    toc_path.write_text("00:00 旧话题\n", encoding="utf-8")
    md_path = Path(str(video) + ".analysis.md")
    md_path.write_text(
        "## 本期核心判断\n\n* 一句话判断。\n\n"
        "## [00:00 - 30:00] 开场闲聊\n**核心观点**：欢迎\n* **要点**\n  * 论据一\n",
        encoding="utf-8",
    )
    with patch("bilirec.post.analyze.run_pi_task", side_effect=_fake_run_with_validate()):
        md_path2, outline, _cost = run_analyze(
            str(srt), video, _mk_payload(end=1800), {"pi_session_dir": ""}
        )
    assert md_path2 is not None
    assert outline is not None and len(outline) == 1
    assert outline[0]["title"] == "开场闲聊"
    md_text = md_path2.read_text(encoding="utf-8")
    assert "录制时间" in md_text
    assert "## [00:00 - 30:00]" in md_text  # 2026-08-18：pi 原样时间戳（不再吸附）
    toc_text = toc_path.read_text(encoding="utf-8")
    assert toc_text.strip() == "00:00 开场闲聊", f"toc 必须由 outline 重排生成：{toc_text!r}"


def test_run_analyze_success_removes_anchored_and_workspace(tmp_path, monkeypatch):
    """分析成功：`.anchored.txt` 与 `.work/` 都是只服务本次分析的中间产物，一并清掉。

    锚文本成稿后没有消费方（重跑会从 srt 重建）；留着只会被 archive 永久收进归档。
    """
    srt = _mk_srt_file(tmp_path, seconds=1800)
    video = tmp_path / "x.flv"
    video.write_bytes(b"x")
    Path(str(video) + ".toc.txt").write_text("00:00 开场闲聊\n", encoding="utf-8")
    Path(str(video) + ".analysis.md").write_text(
        "## 本期核心判断\n\n* 一句话判断。\n\n"
        "## [00:00 - 30:00] 开场闲聊\n**核心观点**：欢迎\n* **要点**\n  * 论据一\n",
        encoding="utf-8",
    )
    with patch("bilirec.post.analyze.run_pi_task", side_effect=_fake_run_with_validate()):
        md, outline, _cost = run_analyze(
            str(srt), video, _mk_payload(end=1800), {"pi_session_dir": ""}
        )
    assert md is not None and outline is not None
    assert not Path(str(video) + ".anchored.txt").exists(), "成功后锚文本应删除"
    assert not Path(str(video) + ".work").exists(), "成功后草稿工作区应删除"


def test_run_analyze_failure_keeps_anchored_for_debug(tmp_path, monkeypatch):
    """分析失败：锚文本保留供排查（与 .work/ 同口径），不得提前清掉。"""
    from bilirec.post.pi_agent import PiResult

    srt = _mk_srt_file(tmp_path, seconds=1800)
    video = tmp_path / "x.flv"
    video.write_bytes(b"x")
    with patch("bilirec.post.analyze.run_pi_task", return_value=PiResult(False, error="pi down")):
        md, outline, _cost = run_analyze(
            str(srt), video, _mk_payload(end=1800), {"pi_session_dir": ""}
        )
    assert md is None and outline is None
    assert Path(str(video) + ".anchored.txt").is_file(), "失败时锚文本要留着排查"


def test_run_analyze_e2e_pi_millisecond_srt(tmp_path, monkeypatch):
    """端到端回归：真实 SRT 行首时间戳带毫秒（00:00:06,560），
    校验 ts_set 必须按整秒口径（与锚文本 format_mmss 截断一致），
    否则真实产物必被误拦（2026-08-19 修复）。"""
    srt = Path(__file__).parent / "fixtures" / "test_segment.srt"
    video = tmp_path / "x.flv"
    video.write_bytes(b"x")
    toc_path = Path(str(video) + ".toc.txt")
    toc_path.write_text("00:06 开场闲聊\n00:11 实质话题\n", encoding="utf-8")
    md_path = Path(str(video) + ".analysis.md")
    md_path.write_text(
        "## 本期核心判断\n\n* 一句话判断。\n\n"
        "## [00:06 - 00:11] 开场闲聊\n**核心观点**：欢迎\n* **要点**\n  * 论据一。\n"
        "## [00:11 - 15:00] 实质话题\n**核心观点**：内容\n* **要点**\n  * 论据一。\n",
        encoding="utf-8",
    )
    with patch("bilirec.post.analyze.run_pi_task", side_effect=_fake_run_with_validate()):
        md_path2, outline, _cost = run_analyze(
            str(srt), video, _mk_payload(end=900), {"pi_session_dir": ""}
        )
    assert md_path2 is not None, "带毫秒 srt 的真实产物不应被 ts_set 校验误拦"
    assert outline is not None and len(outline) == 2


def test_is_shop_topic_uses_cut_field():
    """v9：LLM 标 cut:true 但标题不带带货关键词时，组装层仍占位拦截。"""
    assert _is_shop_topic({"title": "书籍推荐", "core": "推荐《某某》", "cut": True})
    assert not _is_shop_topic({"title": "书籍推荐", "core": "推荐《某某》", "cut": False})
    # 关键词兜底保留（未标 cut 的带货标题仍命中）
    assert _is_shop_topic({"title": "直播带货", "cut": False})


def test_build_analysis_task_message_fields():
    """v16：字幕落盘只给路径（不再内联全文）+ 产物路径 + 工作区 + 自检命令。"""
    msg = build_analysis_task_message(
        anchored_path="/x/主播.flv.anchored.txt",
        line_count=2698,
        duration="2:14:11",
        toc_path="/x/主播.flv.toc.txt",
        md_path="/x/主播.flv.analysis.md",
        work_dir="/x/主播.flv.work",
        check_cmd="python -m bilirec.post.check_artifacts ...",
        md_budget=19750,
    )
    assert "字幕全文" not in msg, "v16 起字幕不再内联（不内联才会强制分段读）"
    assert "[00:06] 开播试音" not in msg
    assert "/x/主播.flv.anchored.txt" in msg
    assert "共 2698 行" in msg
    assert "视频时长：2:14:11" in msg
    assert "/x/主播.flv.toc.txt" in msg
    assert "/x/主播.flv.analysis.md" in msg
    assert "/x/主播.flv.work" in msg
    assert "python -m bilirec.post.check_artifacts" in msg
    assert "19750" in msg
    assert "目录评论 TOC" in msg and "详细分析文档" in msg
    assert "主播：" not in msg


def test_check_blank_topics_allowed_empty():
    """空白检查：带货/无实质内容话题允许空正文。"""
    outline = [
        {"start": "00:00", "end": "01:00", "title": "直播带货", "core": "推荐商品", "cut": True},
        {"start": "01:00", "end": "02:00", "title": "开场闲聊", "core": "无实质内容", "cut": False},
    ]
    md = (
        "## [00:00 - 01:00] 直播带货\n**核心观点**：推荐商品\n---\n"
        "## [01:00 - 02:00] 开场闲聊\n**核心观点**：无实质内容\n---\n"
    )
    assert _check_blank_topics(outline, md) == []


def test_check_blank_topics_allowed_when_md_marks_no_content():
    """2026-08-18：pi 独立写 outline.json 与 md，md 核心观点行标
    "无实质内容"但 outline core 不含（措辞不一致）→ 以 md 为准允许空正文。"""
    outline = [
        {"start": "00:00", "end": "00:06", "title": "开场试音", "core": "测试麦克风", "cut": False},
    ]
    md = "## [00:00 - 00:06] 开场试音\n**核心观点**：开场测试麦克风，无实质内容。\n"
    assert _check_blank_topics(outline, md) == []


def test_check_blank_topics_abnormal_empty_detected():
    """空白检查：非空话题无要点 → 判异常空白（超半数由调用方拦截）。"""
    outline = [
        {"start": "00:00", "end": "01:00", "title": "德银报告", "core": "分析内容", "cut": False},
        {"start": "01:00", "end": "02:00", "title": "学区房分析", "core": "分析内容", "cut": False},
    ]
    md = (
        "## [00:00 - 01:00] 德银报告\n**核心观点**：分析内容\n---\n"
        "## [01:00 - 02:00] 学区房分析\n**核心观点**：分析内容\n---\n"
    )
    assert _check_blank_topics(outline, md) == ["德银报告", "学区房分析"]


def test_check_blank_topics_with_points_not_blank():
    """空白检查：有要点的段不判空（含 --- 分隔符也不误判）。"""
    outline = [
        {"start": "00:00", "end": "01:00", "title": "德银报告", "core": "分析内容", "cut": False}
    ]
    md = (
        "## [00:00 - 01:00] 德银报告\n**核心观点**：分析内容\n"
        "* **要点标题**\n  * 论据一。\n  * 论据二。\n---\n"
    )
    assert _check_blank_topics(outline, md) == []
