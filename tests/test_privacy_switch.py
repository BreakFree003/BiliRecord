"""public_visible=false：过审也不翻公开，附属段跳过，落 uploaded。"""

import json
from pathlib import Path

from bilirec.post import publish, upload, workflow


def _video(tmp_path):
    video = tmp_path / "测试主播_10001_2026-12-14T10_00_00.flv"
    video.write_bytes(b"FLV" + b"\x00" * 64)
    return video


def _info(video):
    return {"file": str(video), "room": "10001",
            "started": "2026-12-14T10:00:00", "duration": "120"}


def _config(**overrides):
    cfg = dict(workflow.post_config.DEFAULTS)
    cfg.update({"cookies": "/unused/cookies.json", "cover_enabled": False,
                "transcribe_enabled": False,
                "upload_enabled": True, "publish_enabled": True,
                "public_visible": False})
    cfg.update(overrides)
    return cfg


def _meta(video):
    return json.loads(Path(str(video) + ".meta.json").read_text(encoding="utf-8"))


def test_private_after_audit_does_not_flip(tmp_path, monkeypatch):
    video = _video(tmp_path)
    flips = []
    monkeypatch.setattr(upload.biliapi, "load_cookies", lambda *a, **k: {})
    monkeypatch.setattr(upload, "run_upload", lambda *a, **k: {
        "bvid": "BV1xx411c7AB", "avid": 1, "cid": 2, "is_only_self": True})
    monkeypatch.setattr(upload.biliapi, "get_archive_info", lambda *a, **k: {
        "code": 0, "data": {"archive": {"state": 0, "is_only_self": 1, "aid": 1}}})
    monkeypatch.setattr(upload.biliapi, "set_video_visibility",
                        lambda *a, **k: flips.append(a) or {"code": 0})
    published = []
    monkeypatch.setattr(publish, "run_publish",
                        lambda *a, **k: published.append(1) or {"stage": "done"})

    result = workflow.run(_info(video), remark="测试主播", config=_config(),
                          log=lambda *a, **k: None)

    assert flips == [], "public_visible=false 时不该翻公开"
    assert published == [], "私有稿件不该跑附属段"
    assert _meta(video)["stage"] == "uploaded"
    assert _meta(video)["is_only_self"] is True
    assert result["skipped"] == "not_public"


def test_public_visible_true_still_flips(tmp_path, monkeypatch):
    video = _video(tmp_path)
    flips = []
    monkeypatch.setattr(upload.biliapi, "load_cookies", lambda *a, **k: {})
    monkeypatch.setattr(upload, "run_upload", lambda *a, **k: {
        "bvid": "BV1xx411c7AB", "avid": 1, "cid": 2, "is_only_self": True})
    seen = {"flipped": False}
    def fake_info(*a, **k):
        state = 0 if seen["flipped"] else -50
        self_only = 0 if seen["flipped"] else 1
        return {"code": 0, "data": {"archive": {"state": state,
                                                "is_only_self": self_only,
                                                "aid": 1}}}
    def fake_flip(*a, **k):
        flips.append(a)
        seen["flipped"] = True
        return {"code": 0}

    monkeypatch.setattr(upload.biliapi, "get_archive_info", fake_info)
    monkeypatch.setattr(upload.biliapi, "set_video_visibility", fake_flip)
    monkeypatch.setattr(publish, "run_publish", lambda *a, **k: {"stage": "done"})

    workflow.run(_info(video), remark="测试主播",
                 config=_config(public_visible=True),
                 log=lambda *a, **k: None)
    assert len(flips) == 1, "public_visible=true 时仍要翻公开"
    assert _meta(video)["public_flipped"] is True


def test_publish_does_not_flip_when_private(tmp_path, monkeypatch):
    video = _video(tmp_path)
    Path(str(video) + ".meta.json").write_text(
        json.dumps({"stage": "analyzed", "bvid": "BV1x", "avid": 1}), encoding="utf-8")
    flips = []
    monkeypatch.setattr(publish.biliapi, "get_archive_info", lambda *a, **k: {
        "code": 0, "data": {"archive": {"state": -50, "is_only_self": 1}}})
    monkeypatch.setattr(publish.biliapi, "set_video_visibility",
                        lambda *a, **k: flips.append(a) or {"code": 0})
    assert publish._ensure_public(video, "BV1x", _config(), {}, lambda *a: None,
                                 lambda *a: None, None) is None
    assert flips == []
