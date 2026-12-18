"""按阶段执行 workflow.run：analysis / upload / publish 与默认 all 的边界。"""

import json
import threading
import time
from pathlib import Path

import pytest

from bilirec.post import article, meta, publish, upload, workflow


def make_video(tmp_path, stamp="2026-12-17T10_00_00", room="10005"):
    video = tmp_path / f"测试主播_{room}_{stamp}.flv"
    video.write_bytes(b"FLV" + b"\x00" * 128)
    return video


def info_for(video, room="10005"):
    return {"file": str(video), "room": room,
            "started": "2026-12-17T10:00:00", "duration": "120",
            "segments": [video.name]}


def config(**overrides):
    cfg = dict(workflow.post_config.DEFAULTS)
    cfg.update({"cookies": "", "upload_enabled": True, "publish_enabled": True,
                "transcribe_enabled": True, "cover_enabled": True,
                "public_visible": True})
    cfg.update(overrides)
    return cfg


def read_meta(video):
    return json.loads(Path(str(video) + ".meta.json").read_text(encoding="utf-8"))


def no_log(*args, **kwargs):
    return None


class Pipeline:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.calls = []
        self.attachments = None
        self.public_flipped = True

    def transcribe(self, video, cfg, cancel=None):
        self.calls.append("transcribe")
        srt = Path(str(video) + ".srt")
        srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n",
                       encoding="utf-8")
        return str(srt)

    def merge(self, srt):
        self.calls.append("merge")
        return 1

    def analyze(self, srt, video, payload, cfg, cancel=None):
        self.calls.append("analyze")
        md = Path(str(video) + ".analysis.md")
        md.write_text(
            "# 测试直播间 深度分析\n\n> 录制时间：2026-12-17\n"
            "> 直播间：测试主播（https://live.bilibili.com/10005）\n\n"
            "## [0:00 - 1:00] 开场\n\n内容。\n", encoding="utf-8")
        Path(str(video) + ".toc.txt").write_text("0:00 开场\n", encoding="utf-8")
        return str(md), [{"start": "0:00", "end": "1:00", "title": "开场"}], 0.1

    def cover(self, out_path, **kwargs):
        self.calls.append("cover")
        Path(out_path).write_bytes(b"jpg")
        return out_path

    def upload(self, info, remark, cfg, log, cover_path=None, cancel=None,
               **kwargs):
        self.calls.append("upload")
        return {"bvid": "BV1new00001", "avid": 11, "cid": 22,
                "is_only_self": True, "deduped": False}

    def wait_public(self, bvid, cfg, log, *args, **kwargs):
        self.calls.append("wait_public")
        if self.public_flipped:
            return {"public_flipped": True, "is_only_self": False,
                    "avid": 11, "cid": 22}
        return {"public_flipped": False, "is_only_self": True,
                "avid": 11, "cid": 22}

    def publish(self, info, remark, cfg, log, uploaded, notify=None, cancel=None,
                **kwargs):
        self.calls.append("publish")
        self.attachments = dict(uploaded)
        video = info["file"]
        if (meta.load_meta(video) or {}).get("stage") == "pending":
            meta.update_meta(video, stage="uploaded")
        meta.update_meta(video, stage="done")
        return {"stage": "done"}

    def article(self, info, remark, cfg, log, notify=None, cancel=None,
                **kwargs):
        self.calls.append("article")
        meta.update_meta(info["file"], stage="done")
        return {"stage": "done"}


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    fake = Pipeline(tmp_path)
    monkeypatch.setattr(workflow, "run_transcribe", fake.transcribe)
    monkeypatch.setattr(workflow, "merge_srt_file", fake.merge)
    monkeypatch.setattr(workflow, "run_analyze", fake.analyze)
    monkeypatch.setattr(workflow.cover, "render_cover", fake.cover)
    monkeypatch.setattr(upload, "run_upload", fake.upload)
    monkeypatch.setattr(upload, "wait_until_public", fake.wait_public)
    monkeypatch.setattr(publish, "run_publish", fake.publish)
    monkeypatch.setattr(article, "run_article", fake.article)
    monkeypatch.setattr(
        workflow.biliapi, "get_live_status",
        lambda room, cookies=None: {"live_status": 0, "title": "测试直播间"},
    )
    return fake


def test_default_all_runs_full_pipeline_without_step_field(tmp_path, pipeline):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="pending")
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          log=no_log)
    assert sorted(pipeline.calls) == [
        "analyze", "cover", "merge", "publish", "transcribe", "upload",
        "wait_public",
    ]
    assert "step" not in result
    assert result["bvid"] == "BV1new00001"
    assert result["topics"] == 1
    assert result["publish"] == {"stage": "done"}
    data = read_meta(video)
    assert data["stage"] == "done"
    assert data["public_flipped"] is True
    assert data["analysis_stage"] == "analyzed"


@pytest.mark.parametrize(
    "fields",
    [
        {"stage": "video_rejected", "upload_need_manual": True},
        {"stage": "uploaded",
         "wait_reason": "public_visible=false：等人工翻公开",
         "next_retry_at": time.time() + 30 * 86400},
    ],
    ids=["manual-gate", "hold"],
)
def test_analysis_step_only_runs_local_analysis_on_gated_sessions(
        tmp_path, pipeline, fields):
    video = make_video(tmp_path)
    prior = dict(fields)
    meta.update_meta(video, session_resumable=True, **prior)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="analysis", log=no_log)
    assert sorted(pipeline.calls) == ["analyze", "merge", "transcribe"]
    assert result["step"] == "analysis"
    assert result["topics"] == 1
    assert Path(result["md"]).exists()
    data = read_meta(video)
    assert data["stage"] == prior["stage"]
    assert data["analysis_stage"] == "analyzed"
    assert data["session_resumable"] is True
    if "upload_need_manual" in prior:
        assert data["upload_need_manual"] is True
    if "wait_reason" in prior:
        assert data["wait_reason"] == prior["wait_reason"]
        assert data["next_retry_at"] == prior["next_retry_at"]
    assert not Path(str(video) + ".cover.jpg").exists()


def test_analysis_step_leaves_unset_stage_untouched(tmp_path, pipeline):
    video = make_video(tmp_path)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="analysis", log=no_log)
    assert result["step"] == "analysis"
    data = read_meta(video)
    assert data.get("stage") is None
    assert data["analysis_stage"] == "analyzed"


def test_upload_step_uploads_and_flips_public_without_publishing(
        tmp_path, pipeline):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="pending", session_resumable=True)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="upload", log=no_log)
    assert sorted(pipeline.calls) == ["cover", "upload", "wait_public"]
    assert result == {"bvid": "BV1new00001",
                      "cover": str(video) + ".cover.jpg", "step": "upload"}
    data = read_meta(video)
    assert data["bvid"] == "BV1new00001"
    assert data["public_flipped"] is True
    assert data["stage"] == "pending", "上传段公开成功后只留给 publish 段收尾"
    assert data["session_resumable"] is False


def test_upload_then_publish_steps_finish_the_session(tmp_path, pipeline):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="pending")
    workflow.run(info_for(video), remark="测试主播", config=config(),
                 step="upload", log=no_log)
    assert read_meta(video)["stage"] != "done"
    pipeline.calls.clear()
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="publish", log=no_log)
    assert pipeline.calls == ["publish"]
    assert pipeline.attachments == {
        "bvid": "BV1new00001", "avid": 11, "cid": 22,
        "is_only_self": False, "public_flipped": True,
    }
    assert result == {"bvid": "BV1new00001", "publish": {"stage": "done"},
                      "step": "publish"}
    assert read_meta(video)["stage"] == "done"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"stage": "video_rejected", "upload_need_manual": True},
         {"skipped": "needs_manual", "stage": "video_rejected",
          "step": "upload"}),
        ({"stage": "uploaded", "bvid": "BV1old00001", "public_flipped": False,
          "wait_reason": "public_visible=false：等人工翻公开",
          "next_retry_at": time.time() + 30 * 86400},
         {"skipped": "hold", "stage": "uploaded", "step": "upload"}),
    ],
    ids=["needs-manual", "hold"],
)
def test_upload_step_skips_gated_sessions_without_force(
        tmp_path, pipeline, fields, expected):
    video = make_video(tmp_path)
    prior = dict(fields)
    meta.update_meta(video, **prior)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="upload", log=no_log)
    assert result == expected
    assert pipeline.calls == []
    data = read_meta(video)
    assert data["stage"] == prior["stage"]
    for key in ("upload_need_manual", "wait_reason", "next_retry_at"):
        if key in prior:
            assert data[key] == prior[key]


def test_upload_step_with_force_clears_gates_and_uploads(tmp_path, pipeline):
    video = make_video(tmp_path)
    meta.update_meta(
        video, stage="pending", upload_need_manual=True, upload_timeout=True,
        wait_reason="upload_enabled=false：投稿关闭",
        next_retry_at=time.time() + 30 * 86400,
        public_flip_attempted=True,
    )
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="upload", force=True, log=no_log)
    assert sorted(pipeline.calls) == ["cover", "upload", "wait_public"]
    assert result["step"] == "upload"
    assert result["bvid"] == "BV1new00001"
    data = read_meta(video)
    for key in ("upload_need_manual", "upload_timeout", "wait_reason",
                "next_retry_at", "public_flip_attempted"):
        assert data.get(key) is None
    assert data["public_flipped"] is True


def test_upload_step_keeps_resumable_when_not_public(tmp_path, pipeline):
    pipeline.public_flipped = False
    video = make_video(tmp_path)
    meta.update_meta(video, stage="pending", session_resumable=True)
    result = workflow.run(info_for(video), remark="测试主播",
                          config=config(public_visible=False,
                                        cover_enabled=False),
                          step="upload", log=no_log)
    assert result["skipped"] == "not_public"
    assert result["step"] == "upload"
    assert pipeline.calls == ["upload", "wait_public"]
    data = read_meta(video)
    assert data["stage"] == "uploaded"
    assert data["session_resumable"] is True
    assert "public_visible" in (data.get("wait_reason") or "")


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"stage": "pending"},
         {"skipped": "not_uploaded", "step": "publish"}),
        ({"stage": "uploaded", "public_flipped": True},
         {"skipped": "not_uploaded", "step": "publish"}),
        ({"stage": "uploaded", "bvid": "BV1old00001", "avid": 11, "cid": 22,
          "public_flipped": False, "session_resumable": True},
         {"skipped": "not_public", "step": "publish"}),
    ],
    ids=["no-bvid", "public-flag-without-bvid", "not-public"],
)
def test_publish_step_skips_missing_prerequisites(
        tmp_path, pipeline, fields, expected):
    video = make_video(tmp_path)
    prior = dict(fields)
    meta.update_meta(video, **prior)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="publish", log=no_log)
    assert result == expected
    assert pipeline.calls == []
    data = read_meta(video)
    assert data["stage"] == prior["stage"]
    if prior.get("session_resumable"):
        assert data["session_resumable"] is True


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"stage": "uploaded", "bvid": "BV1old00001", "avid": 11, "cid": 22,
          "public_flipped": True,
          "wait_reason": "publish_enabled=false：发布链关闭",
          "next_retry_at": time.time() + 30 * 86400},
         {"skipped": "hold", "stage": "uploaded", "step": "publish"}),
        ({"stage": "uploaded", "bvid": "BV1old00001", "avid": 11, "cid": 22,
          "public_flipped": True, "upload_need_manual": True,
          "upload_timeout": True,
          "wait_reason": "public_visible=false：等人工",
          "next_retry_at": time.time() + 30 * 86400},
         {"skipped": "needs_manual", "stage": "uploaded",
          "step": "publish"}),
    ],
    ids=["hold", "needs-manual"],
)
def test_publish_step_skips_gated_sessions_without_force(
        tmp_path, pipeline, fields, expected):
    video = make_video(tmp_path)
    prior = dict(fields)
    meta.update_meta(video, **prior)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="publish", log=no_log)
    assert result == expected
    assert pipeline.calls == []
    data = read_meta(video)
    assert data["stage"] == prior["stage"]
    for key in ("upload_need_manual", "upload_timeout", "wait_reason",
                "next_retry_at"):
        if key in prior:
            assert data[key] == prior[key]


def test_publish_step_with_force_clears_gates_and_publishes(
        tmp_path, pipeline):
    video = make_video(tmp_path)
    meta.update_meta(
        video, stage="uploaded", bvid="BV1old00001", avid=11, cid=22,
        public_flipped=True, upload_need_manual=True, upload_timeout=True,
        wait_reason="public_visible=false：等人工",
        next_retry_at=time.time() + 30 * 86400,
        public_flip_attempted=True,
    )
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="publish", force=True, log=no_log)
    assert pipeline.calls == ["publish"]
    assert pipeline.attachments == {
        "bvid": "BV1old00001", "avid": 11, "cid": 22,
        "is_only_self": False, "public_flipped": True,
    }
    assert result["step"] == "publish"
    data = read_meta(video)
    for key in ("upload_need_manual", "upload_timeout", "wait_reason",
                "next_retry_at", "public_flip_attempted"):
        assert data.get(key) is None
    assert data["stage"] == "done"


def test_publish_step_article_mode_calls_article(tmp_path, pipeline):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="analyzed")
    result = workflow.run(info_for(video), remark="测试主播",
                          config=config(publish_mode="article"),
                          step="publish", log=no_log)
    assert pipeline.calls == ["article"]
    assert result == {"publish": {"stage": "done"}, "step": "publish"}
    assert read_meta(video)["stage"] == "done"


def test_publish_step_respects_publish_enabled(tmp_path, pipeline):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="uploaded", bvid="BV1old00001", avid=11,
                     cid=22, public_flipped=True)
    result = workflow.run(info_for(video), remark="测试主播",
                          config=config(publish_enabled=False),
                          step="publish", log=no_log)
    assert result == {"skipped": "publish_disabled", "step": "publish"}
    assert pipeline.calls == []
    data = read_meta(video)
    assert "publish_enabled" in (data.get("wait_reason") or "")
    assert data["next_retry_at"] > time.time() + 30 * 86400


def test_analysis_step_clears_resumable_when_already_public(
        tmp_path, pipeline):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="done", public_flipped=True,
                     session_resumable=True)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="analysis", log=no_log)
    assert result["step"] == "analysis"
    data = read_meta(video)
    assert data["session_resumable"] is False
    assert data["stage"] == "done"


def test_publish_step_clears_resumable_when_public(tmp_path, pipeline):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="uploaded", bvid="BV1old00001", avid=11,
                     cid=22, public_flipped=True, session_resumable=True)
    workflow.run(info_for(video), remark="测试主播", config=config(),
                 step="publish", log=no_log)
    assert read_meta(video)["session_resumable"] is False


def test_locked_video_skips_step_without_work(tmp_path, pipeline):
    video = make_video(tmp_path)
    lock_fd, locked = meta.try_lock(video)
    assert locked
    try:
        result = workflow.run(info_for(video), remark="测试主播", config=config(),
                              step="analysis", log=no_log)
    finally:
        meta.release_lock(lock_fd)
    assert result == {"skipped": "locked", "step": "analysis"}
    assert pipeline.calls == []


def test_upload_step_still_defers_when_room_is_live(tmp_path, pipeline,
                                                    monkeypatch):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="pending")
    (tmp_path / "测试主播_10005_2026-12-17T11_00_00.flv.part").write_bytes(b"FLV")
    monkeypatch.setattr(workflow.biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 1})
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="upload", log=no_log)
    assert result == {"deferred": True, "step": "upload"}
    assert pipeline.calls == []
    assert read_meta(video)["stage"] == "pending"


def test_analysis_step_defers_resumable_live_without_touching_stage(
        tmp_path, pipeline, monkeypatch):
    video = make_video(tmp_path)
    meta.update_meta(video, session_resumable=True)
    monkeypatch.setattr(workflow.biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 1})
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="analysis", log=no_log)
    assert result == {"deferred": True, "step": "analysis"}
    assert pipeline.calls == []
    data = read_meta(video)
    assert data.get("stage") is None
    assert data["session_resumable"] is True


def test_analysis_step_cancel_keeps_resumable_and_returns_canceled(
        tmp_path, pipeline, monkeypatch):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="pending", session_resumable=True)
    cancel = threading.Event()

    def transcribe_then_cancel(video_path, cfg, cancel=None):
        pipeline.calls.append("transcribe")
        cancel.set()
        return str(video_path) + ".srt"

    monkeypatch.setattr(workflow, "run_transcribe", transcribe_then_cancel)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step="analysis", cancel=cancel, log=no_log)
    assert result == {"canceled": True, "step": "analysis"}
    assert pipeline.calls == ["transcribe"]
    data = read_meta(video)
    assert data["stage"] == "pending"
    assert data["session_resumable"] is True


@pytest.mark.parametrize("step", ["", "both", "upload ", None])
def test_invalid_step_raises_value_error(tmp_path, pipeline, step):
    video = make_video(tmp_path)
    with pytest.raises(ValueError):
        workflow.run(info_for(video), remark="测试主播", config=config(),
                     step=step, log=no_log)
    assert pipeline.calls == []


def test_invalid_step_is_rejected_before_file_check(tmp_path, pipeline):
    missing = tmp_path / "测试主播_10005_2026-12-17T10_00_00.flv"
    with pytest.raises(ValueError):
        workflow.run({"file": str(missing), "room": "10005",
                      "started": "2026-12-17T10:00:00", "duration": "120"},
                     remark="测试主播", config=config(), step="bogus",
                     log=no_log)


@pytest.mark.parametrize("step", ["all", "analysis", "publish"])
def test_cleaned_stage_is_never_rerun(tmp_path, pipeline, step):
    """cleaned 是清理中间态：scan 与手动 run 都不能把它重新带回发布链。"""
    video = make_video(tmp_path)
    meta.update_meta(video, stage="cleaned", wait_reason="toc_attempt_unknown")
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          step=step, log=no_log)
    assert result["skipped"] == "cleaned"
    assert result["stage"] == "cleaned"
    assert pipeline.calls == []
