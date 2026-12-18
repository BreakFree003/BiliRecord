"""后处理从分析接上投稿/发布的编排：成功、失败、退回、文章模式、live gate、hold。"""

import json
import time
from pathlib import Path

import pytest

from bilirec.post import article, meta, publish, upload, workflow


def make_video(tmp_path, stamp="2026-12-13T14_00_00", room="10005"):
    video = tmp_path / f"测试主播_{room}_{stamp}.flv"
    video.write_bytes(b"FLV" + b"\x00" * 64)
    return video


def info_for(video, room="10005"):
    return {"file": str(video), "room": room, "started": "2026-12-13T14:00:00",
            "duration": "120", "segments": [video.name]}


def config(**overrides):
    cfg = dict(workflow.post_config.DEFAULTS)
    cfg.update({"cookies": "", "upload_enabled": True, "publish_enabled": True,
                "transcribe_enabled": True, "cover_enabled": False})
    cfg.update(overrides)
    return cfg


@pytest.fixture
def stages(tmp_path, monkeypatch):
    def transcribe(video, cfg, cancel=None):
        return None  # workflow 不关心返回值，直接看 srt 是否存在

    def noop_transcribe(video, cfg, cancel=None):
        srt = Path(str(video) + ".srt")
        srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
        return str(srt)

    def analyze(srt, video, payload, cfg, cancel=None):
        md = Path(str(video) + ".analysis.md")
        md.write_text("# 分析\n## [00:00 - 01:00] 开场\n", encoding="utf-8")
        return str(md), [{"start": "00:00", "end": "01:00", "title": "开场"}], 0.01

    monkeypatch.setattr(workflow, "run_transcribe", noop_transcribe)
    monkeypatch.setattr(workflow, "merge_srt_file", lambda srt: 1)
    monkeypatch.setattr(workflow, "run_analyze", analyze)
    monkeypatch.setattr(workflow.biliapi, "get_live_status",
                        lambda room, cookies=None: {"title": "测试直播间"})
    return {"transcribe": noop_transcribe, "analyze": analyze}


def read_meta(video):
    return json.loads(Path(str(video) + ".meta.json").read_text(encoding="utf-8"))


def test_upload_and_publish_called(tmp_path, stages, monkeypatch):
    video = make_video(tmp_path)
    calls = {}

    def fake_upload(info, remark, cfg, log, cover_path=None, cancel=None, **kwargs):
        calls["upload"] = remark
        return {"bvid": "BV1xx411c7AB", "avid": 1, "cid": 2, "is_only_self": True,
                "deduped": False}

    def fake_wait(bvid, cfg, log, cancel=None, notify=None, **kwargs):
        calls["wait"] = bvid
        return {"public_flipped": True, "is_only_self": False, "avid": 1, "cid": 2}

    def fake_publish(info, remark, cfg, log, uploaded, notify=None, cancel=None,
                     **kwargs):
        calls["publish"] = uploaded
        return {"stage": "done"}

    monkeypatch.setattr(upload, "run_upload", fake_upload)
    monkeypatch.setattr(upload, "wait_until_public", fake_wait)
    monkeypatch.setattr(publish, "run_publish", fake_publish)
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          log=lambda *a, **k: None)
    assert calls["upload"] == "测试主播"
    assert calls["wait"] == "BV1xx411c7AB"
    assert calls["publish"]["bvid"] == "BV1xx411c7AB"
    meta = read_meta(video)
    assert meta["bvid"] == "BV1xx411c7AB"
    assert meta["public_flipped"] is True
    assert result["bvid"] == "BV1xx411c7AB"


def test_upload_failure_marks_stage(tmp_path, stages, monkeypatch):
    video = make_video(tmp_path)

    def fail(*args, **kwargs):
        raise upload.UploadError("chunk", "401")

    monkeypatch.setattr(upload, "run_upload", fail)
    with pytest.raises(workflow.WorkflowError) as exc:
        workflow.run(info_for(video), remark="测试主播", config=config(),
                     log=lambda *a, **k: None)
    assert exc.value.stage == "upload"
    assert read_meta(video)["stage"] == "upload_failed"


def test_rejected_video_marks_stage(tmp_path, stages, monkeypatch):
    video = make_video(tmp_path)
    monkeypatch.setattr(upload, "run_upload", lambda *a, **k: {
        "bvid": "BV1xx411c7AB", "avid": 1, "cid": 2, "is_only_self": True})
    monkeypatch.setattr(upload, "wait_until_public", lambda *a, **k: {
        "rejected": True, "reason": "转码失败"})
    with pytest.raises(workflow.WorkflowError):
        workflow.run(info_for(video), remark="测试主播", config=config(),
                     log=lambda *a, **k: None)
    assert read_meta(video)["stage"] == "video_rejected"


def test_article_mode_calls_article(tmp_path, stages, monkeypatch):
    video = make_video(tmp_path)
    called = {}
    monkeypatch.setattr(upload, "run_upload", lambda *a, **k: {
        "bvid": "BV1xx411c7AB", "avid": 1, "cid": 2, "is_only_self": True})
    monkeypatch.setattr(upload, "wait_until_public", lambda *a, **k: {
        "public_flipped": True, "avid": 1, "cid": 2})
    monkeypatch.setattr(article, "run_article",
                        lambda *a, **k: called.setdefault("article", True) or {})
    workflow.run(info_for(video), remark="测试主播", config=config(publish_mode="article"),
                 log=lambda *a, **k: None)
    assert called == {"article": True}


def test_live_gate_defers_before_transcribe(tmp_path, stages, monkeypatch):
    room = "10005"
    video = make_video(tmp_path, room=room)
    # 产物和 .part 都平铺在 record_dir 顶层；复播时同房间会有正在写的 .part
    (tmp_path / "测试主播_10005_2026-12-08T18_00_00.flv.part").write_bytes(b"FLV")
    monkeypatch.setattr(workflow.biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 1})
    called = []
    monkeypatch.setattr(workflow, "run_transcribe",
                        lambda *a, **k: called.append("transcribe"))
    result = workflow.run(info_for(video, room=room), remark="测试主播",
                          config=config(), log=lambda *a, **k: None)
    assert result == {"deferred": True}
    assert called == []
    assert read_meta(video)["stage"] == "pending"


def test_publish_failure_marks_publish_stage_not_upload_failed(tmp_path, stages, monkeypatch):
    """发布阶段抛异常要落 publish 这一步，不能把稿件标成没上传。

    标成 upload_failed 的话下一轮会重传同一个文件，B 站上就有两篇。
    """
    video = make_video(tmp_path)
    created = {}

    def fake_upload(info, remark, cfg, log, cover_path=None, cancel=None,
                    on_created=None, **kwargs):
        result = {"bvid": "BV1xx411c7AB", "avid": 1, "cid": 2,
                  "is_only_self": True, "deduped": False}
        created["on_created"] = on_created
        if on_created:
            on_created(result)
        return result

    monkeypatch.setattr(upload, "run_upload", fake_upload)
    monkeypatch.setattr(upload, "wait_until_public", lambda *a, **k: {
        "public_flipped": True, "avid": 1, "cid": 2})
    monkeypatch.setattr(publish, "run_publish",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("note boom")))

    with pytest.raises(workflow.WorkflowError) as exc:
        workflow.run(info_for(video), remark="测试主播", config=config(),
                     log=lambda *a, **k: None)

    assert exc.value.stage == "publish"
    meta = read_meta(video)
    assert meta["bvid"] == "BV1xx411c7AB", "bvid 在投稿回调里就该落盘"
    assert meta["stage"] != "upload_failed"


def test_bvid_is_persisted_before_public_flip(tmp_path, stages, monkeypatch):
    """公开审核超时也要留下 bvid，下一轮才不会重投。"""
    video = make_video(tmp_path)

    def fake_upload(info, remark, cfg, log, cover_path=None, cancel=None,
                    on_created=None, **kwargs):
        result = {"bvid": "BV1xx411c7AB", "avid": 1, "cid": 2,
                  "is_only_self": True, "deduped": False}
        if on_created:
            on_created(result)
        return result

    def fake_wait(*a, **k):
        raise upload.UploadTimeout("wait_public", "超时")

    monkeypatch.setattr(upload, "run_upload", fake_upload)
    monkeypatch.setattr(upload, "wait_until_public", fake_wait)

    # 审核没回执不是失败：这一轮排在复查里，bvid 已经落盘，下一轮不会重投。
    result = workflow.run(info_for(video), remark="测试主播", config=config(),
                          log=lambda *a, **k: None)
    assert result.get("skipped") == "auditing"

    meta = read_meta(video)
    assert meta["bvid"] == "BV1xx411c7AB", "bvid 没落盘，下一轮就会重投"
    assert meta["stage"] != "upload_failed"
    assert meta["upload_check_attempts"] == 1


def test_non_retryable_upload_failure_becomes_manual(tmp_path, stages, monkeypatch):
    """业务码拒绝要落粘性标记，下一轮不再自动重投。"""
    from bilirec.post import state

    video = make_video(tmp_path)

    def fail(*args, **kwargs):
        raise upload.UploadError("add", "code=21001 参数错误", retryable=False)

    monkeypatch.setattr(upload, "run_upload", fail)

    with pytest.raises(workflow.WorkflowError) as exc:
        workflow.run(info_for(video), remark="测试主播", config=config(),
                     log=lambda *a, **k: None)

    assert exc.value.retryable is False
    meta = read_meta(video)
    assert meta["upload_need_manual"] is True
    assert state.needs_manual(meta) is True


# ---------- hold：等人工 / 等开关时停止自动空转 ----------


def test_public_visible_false_holds_instead_of_spinning(tmp_path, stages, monkeypatch):
    """public_visible=false（默认）时稿件停在 uploaded，并落 hold。

    判别点：去掉 hold，扫描器会把这场当候选每 300s 重跑（查直播状态 + 重写 meta）。
    """
    video = make_video(tmp_path)
    monkeypatch.setattr(upload, "run_upload", lambda *a, **k: {
        "bvid": "BV1xx411c7AB", "avid": 1, "cid": 2, "is_only_self": True})
    monkeypatch.setattr(upload, "wait_until_public", lambda *a, **k: {
        "public_flipped": False, "is_only_self": True, "avid": 1, "cid": 2})
    result = workflow.run(info_for(video), remark="测试主播",
                          config=config(public_visible=False),
                          log=lambda *a, **k: None)
    assert result.get("skipped") == "not_public"
    data = read_meta(video)
    assert data["stage"] == "uploaded"
    assert "public_visible" in data["wait_reason"]
    assert data["next_retry_at"] > time.time() + 30 * 86400


def test_upload_disabled_holds_instead_of_spinning(tmp_path, stages, monkeypatch):
    video = make_video(tmp_path)
    workflow.run(info_for(video), remark="测试主播",
                 config=config(upload_enabled=False), log=lambda *a, **k: None)
    data = read_meta(video)
    assert data["analysis_stage"] == "analyzed"
    assert "upload_enabled" in data["wait_reason"]
    assert data["next_retry_at"] > time.time() + 30 * 86400


def test_publish_disabled_holds_instead_of_spinning(tmp_path, stages, monkeypatch):
    video = make_video(tmp_path)
    monkeypatch.setattr(upload, "run_upload", lambda *a, **k: {
        "bvid": "BV1xx411c7AB", "avid": 1, "cid": 2, "is_only_self": True})
    monkeypatch.setattr(upload, "wait_until_public", lambda *a, **k: {
        "public_flipped": True, "avid": 1, "cid": 2})
    workflow.run(info_for(video), remark="测试主播",
                 config=config(publish_enabled=False), log=lambda *a, **k: None)
    data = read_meta(video)
    assert "publish_enabled" in data["wait_reason"]
    assert data["next_retry_at"] > time.time() + 30 * 86400


def test_force_clears_hold(tmp_path, monkeypatch):
    """--force 的语义是人工确认过了：hold 的长 next_retry_at 与原因一起清掉。"""
    from bilirec.post import meta

    video = make_video(tmp_path)
    meta.update_meta(video, stage="uploaded", bvid="BV1OLD00001",
                     wait_reason="public_visible=false：等人工翻公开",
                     next_retry_at=time.time() + 30 * 86400)

    def stop(*_a, **_k):
        raise RuntimeError("stop-here")

    monkeypatch.setattr(workflow, "build_payload", stop)
    with pytest.raises(RuntimeError):
        workflow.run(info_for(video), remark="测试主播", config=config(),
                     log=lambda *a, **k: None, force=True)
    data = read_meta(video)
    assert data.get("wait_reason") is None
    assert data.get("next_retry_at") is None


# ---------- 翻公开：失败粘性标记，复查不重复 edit ----------


def test_flip_ineffective_edits_once_across_two_rounds(tmp_path, stages, monkeypatch):
    from bilirec.post import meta

    video = make_video(tmp_path)
    meta.update_meta(
        video, stage="analyzed", bvid="BV1xx411c7AB", avid=1, cid=2,
        is_only_self=True, outline=[], duration_sec=120, start_time=0,
        end_time=120, room_title="测试直播间", streamer="测试主播", video_path=str(video),
    )
    monkeypatch.setattr(upload.biliapi, "load_cookies", lambda *a, **k: {})
    monkeypatch.setattr(
        upload.biliapi, "get_archive_info",
        lambda *a, **k: {"code": 0, "data": {"archive": {
            "state": -50, "is_only_self": 1, "aid": 1}}},
    )
    flips, seen = [], {}

    def fake_visibility(*args):
        flips.append(args)
        seen["meta"] = meta.load_meta(video)
        return {"code": 0}

    monkeypatch.setattr(upload.biliapi, "set_video_visibility", fake_visibility)
    notifications = []

    def notify(title, body):
        notifications.append((title, body))

    with pytest.raises(workflow.WorkflowError) as first:
        workflow.run(info_for(video), remark="测试主播",
                     config=config(public_visible=True),
                     log=lambda *a, **k: None, notify=notify)

    assert first.value.retryable is True
    assert len(flips) == 1
    assert seen["meta"]["public_flip_attempted"] is True, "edit 前必须落粘性标记"
    data = read_meta(video)
    assert data["public_flip_attempted"] is True
    assert data.get("public_flipped") is not True
    assert [title for title, _ in notifications] == ["视频仍未公开"]

    with pytest.raises(workflow.WorkflowError) as second:
        workflow.run(info_for(video), remark="测试主播",
                     config=config(public_visible=True),
                     log=lambda *a, **k: None, notify=notify)

    assert second.value.retryable is False
    assert len(flips) == 1, "第二轮复查仍未生效不能再次 edit"
    data = read_meta(video)
    assert data["public_flip_attempted"] is True
    assert "翻公开" in (data.get("wait_reason") or "")
    assert data["next_retry_at"] > time.time() + 30 * 86400
    assert [title for title, _ in notifications] == ["视频仍未公开"], "同一原因不重复通知"


def test_successful_flip_clears_attempt_marker(tmp_path, stages, monkeypatch):
    from bilirec.post import meta

    video = make_video(tmp_path)
    meta.update_meta(
        video, stage="analyzed", bvid="BV1xx411c7AB", avid=1, cid=2,
        is_only_self=True, outline=[], duration_sec=120, start_time=0,
        end_time=120, room_title="测试直播间", streamer="测试主播", video_path=str(video),
    )
    monkeypatch.setattr(upload.biliapi, "load_cookies", lambda *a, **k: {})
    flipped = {"on": False}

    def fake_info(*a, **k):
        return {"code": 0, "data": {"archive": {
            "state": 0 if flipped["on"] else -50,
            "is_only_self": 0 if flipped["on"] else 1, "aid": 1}}}

    def fake_visibility(*a, **k):
        flipped["on"] = True
        return {"code": 0}

    monkeypatch.setattr(upload.biliapi, "get_archive_info", fake_info)
    monkeypatch.setattr(upload.biliapi, "set_video_visibility", fake_visibility)
    monkeypatch.setattr(
        publish, "run_publish",
        lambda *a, **k: meta.update_meta(video, stage="done") or {"stage": "done"},
    )

    workflow.run(info_for(video), remark="测试主播",
                 config=config(public_visible=True),
                 log=lambda *a, **k: None)

    data = read_meta(video)
    assert data["public_flipped"] is True
    assert data.get("public_flip_attempted") is None
    assert data.get("public_flip_attempt_at") is None


def test_superseded_old_session_is_not_deferred_by_new_live(tmp_path, monkeypatch):
    room = "10005"
    video = make_video(tmp_path, room=room)
    (tmp_path / "测试主播_10005_2026-12-08T18_00_00.flv.part").write_bytes(b"FLV")
    monkeypatch.setattr(workflow.biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 1})
    same_room = info_for(video, room=room)
    assert workflow._still_live(same_room, lambda *a, **k: None) is True
    assert workflow._still_live({**same_room, "superseded": True},
                                lambda *a, **k: None) is False
    assert workflow._still_live({**same_room, "superseded": False},
                                lambda *a, **k: None) is True


def test_public_flip_clears_session_resumable(tmp_path, stages, monkeypatch):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="pending", session_resumable=True)
    monkeypatch.setattr(upload, "run_upload", lambda *a, **k: {
        "bvid": "BV1xx411c7AB", "avid": 1, "cid": 2, "is_only_self": True})
    monkeypatch.setattr(upload, "wait_until_public", lambda *a, **k: {
        "public_flipped": True, "is_only_self": False, "avid": 1, "cid": 2})
    monkeypatch.setattr(publish, "run_publish", lambda *a, **k: {"stage": "done"})
    workflow.run(info_for(video), remark="测试主播", config=config(),
                 log=lambda *a, **k: None)
    assert meta.load_meta(video).get("session_resumable") is False


def test_upload_passes_superseded_bvids_to_dedupe(tmp_path, stages, monkeypatch):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="pending",
                     superseded_bvids=["BV1oldprivate", "BV1older"])
    seen = {}

    def fake_upload(info, *args, **kwargs):
        seen.update(info)
        return {"bvid": "BV1new", "avid": 1, "cid": 2, "is_only_self": True}

    monkeypatch.setattr(upload, "run_upload", fake_upload)
    monkeypatch.setattr(upload, "wait_until_public", lambda *a, **k: {
        "public_flipped": True, "is_only_self": False, "avid": 1, "cid": 2})
    monkeypatch.setattr(publish, "run_publish", lambda *a, **k: {"stage": "done"})
    workflow.run(info_for(video), remark="测试主播", config=config(),
                 log=lambda *a, **k: None)
    assert seen.get("exclude_bvids") == ["BV1oldprivate", "BV1older"]
