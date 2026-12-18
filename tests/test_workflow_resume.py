"""续跑语义：已投稿不重投、人工闸门不碰、文章模式不传视频、审核超时的落态。"""

import json
import time
from pathlib import Path

import pytest

from bilirec.post import article, meta, publish, upload, workflow


def make_video(tmp_path, with_analysis=True):
    video = tmp_path / "测试主播_10005_2026-12-13T14_00_00.flv"
    video.write_bytes(b"FLV" + b"\x00" * 64)
    Path(str(video) + ".srt").write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n",
                                         encoding="utf-8")
    if with_analysis:
        # 真实产物是「代码补的头部 + 正文 + 同轮写的 .toc.txt」；缺任一样都算残稿
        Path(str(video) + ".analysis.md").write_text(
            "# 测试直播间 深度分析\n\n> 录制时间：2026-12-13\n"
            "> 直播间：测试主播（https://live.bilibili.com/10005）\n\n"
            "## [00:00 - 01:00] 开场\n\n内容。\n", encoding="utf-8")
        Path(str(video) + ".toc.txt").write_text("00:00 开场\n", encoding="utf-8")
    return video


def info_for(video):
    return {"file": str(video), "room": "10005",
            "started": "2026-12-13T14:00:00", "duration": "120"}


def config(**overrides):
    cfg = dict(workflow.post_config.DEFAULTS)
    cfg.update({"cookies": "", "cover_enabled": False, "transcribe_enabled": True,
                "upload_enabled": True, "publish_enabled": True})
    cfg.update(overrides)
    return cfg


def read_meta(video):
    return json.loads(Path(str(video) + ".meta.json").read_text(encoding="utf-8"))


def fake_pipeline(monkeypatch, calls):
    def run_upload(info, remark, cfg, log, cover_path=None, cancel=None, **kwargs):
        calls.append("upload")
        return {"bvid": "BV1NEW00001", "avid": 1, "cid": 2, "is_only_self": True}

    def wait(bvid, cfg, log, cancel=None, notify=None, own_private=True, **kwargs):
        calls.append(("wait", bvid, own_private))
        return {"public_flipped": True, "avid": 1, "cid": 2}

    def run_publish(info, remark, cfg, log, uploaded, notify=None, cancel=None,
                    **kwargs):
        calls.append(("publish", uploaded["bvid"]))
        meta.update_meta(info["file"], stage="done")
        return {"stage": "done"}

    monkeypatch.setattr(upload, "run_upload", run_upload)
    monkeypatch.setattr(upload, "wait_until_public", wait)
    monkeypatch.setattr(publish, "run_publish", run_publish)
    monkeypatch.setattr(workflow.biliapi, "get_live_status",
                        lambda room, cookies=None: {"title": "测试直播间"})


def test_resume_with_bvid_never_uploads_again(tmp_path, monkeypatch):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="analyzed", bvid="BV1OLD00001", avid=7, cid=8,
                     is_only_self=True, outline=[], duration_sec=120,
                     start_time=0, end_time=120, room_title="t", streamer="测试主播",
                     video_path=str(video))
    calls = []
    fake_pipeline(monkeypatch, calls)
    workflow.run(info_for(video), remark="测试主播", config=config(),
                 log=lambda *a, **k: None)
    assert "upload" not in calls, "已有 bvid 不能重投"
    assert ("wait", "BV1OLD00001", True) in calls
    assert ("publish", "BV1OLD00001") in calls


def test_manual_gate_skips_before_anything(tmp_path, monkeypatch):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="uploaded", upload_timeout=True)
    calls = []
    fake_pipeline(monkeypatch, calls)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          log=lambda *a, **k: None)
    assert result["skipped"] == "needs_manual"
    assert calls == []


def test_article_mode_does_not_upload(tmp_path, monkeypatch):
    video = make_video(tmp_path)
    calls = []
    fake_pipeline(monkeypatch, calls)
    monkeypatch.setattr(article, "run_article",
                        lambda *a, **k: calls.append("article") or {"pending": True})
    workflow.run(info_for(video), remark="测试主播", config=config(publish_mode="article"),
                 log=lambda *a, **k: None)
    assert "upload" not in calls
    assert "article" in calls


def test_wait_timeout_marks_uploaded_not_upload_failed(tmp_path, monkeypatch):
    """等审核超时：留在 uploaded 并排复查，不许判成投稿失败（下一轮会重投）。"""
    video = make_video(tmp_path)
    calls = []
    fake_pipeline(monkeypatch, calls)

    def timeout(*args, **kwargs):
        raise upload.UploadTimeout("wait_public", "30 分钟没等到公开")

    monkeypatch.setattr(upload, "wait_until_public", timeout)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          log=lambda *a, **k: None)
    data = read_meta(video)
    assert data["stage"] == "uploaded"
    assert not data.get("upload_timeout"), "第一次超时不该直接转人工"
    assert data["upload_check_attempts"] == 1
    assert data["next_retry_at"] > time.time()
    assert result.get("skipped") == "auditing"


def test_audit_timeout_goes_to_manual_only_after_the_limit(tmp_path, monkeypatch):
    """复查次数用完才转人工：稿件后来真过审了，还要有人能翻公开。"""
    video = make_video(tmp_path)
    calls = []
    fake_pipeline(monkeypatch, calls)
    meta.update_meta(video, stage="uploaded", bvid="BV1OLD00001",
                     upload_check_attempts=workflow.AUDIT_RECHECK_LIMIT - 1)

    def timeout(*args, **kwargs):
        raise upload.UploadTimeout("wait_public", "又没有回执")

    monkeypatch.setattr(upload, "wait_until_public", timeout)
    with pytest.raises(workflow.WorkflowError):
        workflow.run(info_for(video), remark="测试主播", config=config(),
                     log=lambda *a, **k: None)
    data = read_meta(video)
    assert data["upload_timeout"] is True
    assert "upload" not in calls, "复审期间不能重投"


def test_force_clears_upload_timeout_gate(tmp_path, monkeypatch):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="uploaded", upload_timeout=True,
                     bvid="BV1OLD00001")
    calls = []
    fake_pipeline(monkeypatch, calls)
    skipped = workflow.run(info_for(video), remark="测试主播", config=config(),
                           log=lambda *a, **k: None)
    assert skipped["skipped"] == "needs_manual"
    calls.clear()
    workflow.run(info_for(video), remark="测试主播", config=config(),
                 log=lambda *a, **k: None, force=True)
    assert "upload" not in calls, "force 也不能重投已有 bvid 的稿件"
    assert ("publish", "BV1OLD00001") in calls
    assert read_meta(video)["upload_timeout"] is None


def test_cancel_during_upload_is_not_a_failure(tmp_path, monkeypatch):
    import threading

    video = make_video(tmp_path)
    calls = []
    fake_pipeline(monkeypatch, calls)
    meta.update_meta(video, session_resumable=True)
    cancel = threading.Event()

    def cancel_upload(*args, **kwargs):
        cancel.set()
        raise upload.UploadError("chunk", "上传被取消")

    monkeypatch.setattr(upload, "run_upload", cancel_upload)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          log=lambda *a, **k: None, cancel=cancel)
    assert result == {"canceled": True}
    assert read_meta(video)["stage"] != "upload_failed"
    assert read_meta(video)["session_resumable"] is True


def test_resume_from_note_pending_does_not_rewind_stage(tmp_path, monkeypatch):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="note_pending", bvid="BV1OLD00001", avid=7,
                     cid=8, public_flipped=True, outline=[], duration_sec=120,
                     start_time=0, end_time=120, room_title="t", streamer="测试主播",
                     video_path=str(video))
    calls = []
    fake_pipeline(monkeypatch, calls)
    workflow.run(info_for(video), remark="测试主播", config=config(),
                 log=lambda *a, **k: None)
    data = read_meta(video)
    assert data["stage"] == "done"
    assert not data.get("stage_violations"), "续跑不能写状态机没登记的回退边"
