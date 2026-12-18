"""投稿和转录/分析必须并行：上传只在等字幕时才等，不能排在转录后面。"""

import threading
from pathlib import Path

from bilirec.post import workflow


def _video(tmp_path):
    v = tmp_path / "测试主播_10001_2026-12-14T10_00_00.flv"
    v.write_bytes(b"FLV" + b"\x00" * 64)
    return v


def _info(video):
    return {"file": str(video), "room": "10001",
            "started": "2026-12-14T10:00:00", "duration": "600"}


def _patch_cookies(monkeypatch):
    monkeypatch.setattr("bilirec.post.biliapi.load_cookies", lambda *a, **k: {})


def _config(**overrides):
    cfg = dict(workflow.post_config.DEFAULTS)
    cfg.update({"cookies": "", "cover_enabled": True, "transcribe_enabled": True,
                "upload_enabled": True, "publish_enabled": True,
                "public_visible": False, "publish_mode": "video"})
    cfg.update(overrides)
    return cfg


def test_upload_starts_before_transcribe_finishes(tmp_path, monkeypatch):
    """转录还没结束时上传就必须已经开始。

    判据用「转录线程还在跑」这个瞬时事实，不用超时兜底：串行实现里 release.wait()
    会等到超时再返回，那样也会让断言看着像个成功。
    """
    _patch_cookies(monkeypatch)
    video = _video(tmp_path)
    state = {"transcribe_done": False, "upload_saw_done": None}
    uploaded = threading.Event()

    def slow_transcribe(path, cfg, cancel=None):
        # 一直等到上传已经发生才结束：串行实现会在这里卡死，测试超时后报错。
        assert uploaded.wait(10), "上传始终没有开始，两条轨道是串行的"
        state["transcribe_done"] = True
        srt = Path(str(path) + ".srt")
        srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
        return str(srt)

    def upload_records(*a, **k):
        state["upload_saw_done"] = state["transcribe_done"]
        uploaded.set()
        return {"bvid": "BV1xx411c7AB", "avid": 1, "cid": 2, "is_only_self": True}

    monkeypatch.setattr(workflow, "run_transcribe", slow_transcribe)
    monkeypatch.setattr(workflow, "merge_srt_file", lambda srt: 1)
    monkeypatch.setattr(workflow, "run_analyze", lambda *a, **k: (
        str(Path(str(a[1]) + ".analysis.md")), [], 0.01))
    monkeypatch.setattr(workflow.cover, "render_cover", lambda *a, **k: None)
    monkeypatch.setattr(workflow.biliapi, "get_live_status",
                        lambda *a, **k: {"title": "测试", "live_status": 0})
    monkeypatch.setattr("bilirec.post.upload.run_upload", upload_records)
    monkeypatch.setattr("bilirec.post.upload.biliapi.get_archive_info",
                        lambda *a, **k: {"code": 0, "data": {"archive": {
                            "state": 0, "is_only_self": 1, "aid": 1}}})

    workflow.run(_info(video), remark="测试主播", config=_config(),
                 log=lambda *a, **k: None)
    assert state["upload_saw_done"] is False, "上传开始时转录已经结束了，没有并行"


def test_analysis_does_not_overwrite_upload_stage(tmp_path, monkeypatch):
    """两轨共用 stage 会互相覆盖：分析写自己的 analysis_stage，不碰 stage。"""
    _patch_cookies(monkeypatch)
    video = _video(tmp_path)

    def fake_transcribe(path, cfg, cancel=None):
        srt = Path(str(path) + ".srt")
        srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
        return str(srt)

    def failing_upload(*a, **k):
        from bilirec.post.upload import UploadError
        raise UploadError("add", "boom")

    monkeypatch.setattr(workflow, "run_transcribe", fake_transcribe)
    monkeypatch.setattr(workflow, "merge_srt_file", lambda srt: 1)
    monkeypatch.setattr(workflow, "run_analyze", lambda *a, **k: (
        str(Path(str(a[1]) + ".analysis.md")), [], 0.01))
    monkeypatch.setattr(workflow.cover, "render_cover", lambda *a, **k: None)
    monkeypatch.setattr(workflow.biliapi, "get_live_status",
                        lambda *a, **k: {"title": "测试", "live_status": 0})
    monkeypatch.setattr("bilirec.post.upload.run_upload", failing_upload)

    try:
        workflow.run(_info(video), remark="测试主播", config=_config(),
                     log=lambda *a, **k: None)
    except workflow.WorkflowError:
        pass
    from bilirec.post import meta as meta_mod
    m = meta_mod.load_meta(video) or {}
    assert m.get("stage") == "upload_failed", m.get("stage")
    # 分析轨道同时完成，写的是自己的字段，没被上传失败覆盖
    assert m.get("analysis_stage") == "analyzed", m.get("analysis_stage")
