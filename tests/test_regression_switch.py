import json

from bilirec.post import workflow


def test_publish_note_skipped_is_terminal(tmp_path, monkeypatch):
    video = tmp_path / "测试主播_10005_2026-12-13T14_00_00.flv"
    video.write_bytes(b"FLV" + b"\x00" * 64)
    cfg = dict(workflow.post_config.DEFAULTS)
    cfg.update({"cookies": "", "cover_enabled": False, "transcribe_enabled": False,
                "upload_enabled": True, "publish_enabled": True})
    from bilirec.post import publish, upload
    monkeypatch.setattr(upload, "run_upload", lambda *a, **k: {
        "bvid": "BV1xx411c7AB", "avid": 1, "cid": 2, "is_only_self": True})
    monkeypatch.setattr(upload, "wait_until_public", lambda *a, **k: {
        "public_flipped": True, "avid": 1, "cid": 2})
    calls = []
    monkeypatch.setattr(publish, "run_publish", lambda *a, **k: calls.append(1) or {"stage": "done"})
    monkeypatch.setattr(workflow.cover, "render_cover", lambda *a, **k: None)
    workflow.run({"file": str(video), "room": "10005",
                  "started": "2026-12-13T14:00:00", "duration": "120"},
                 remark="测试主播", config=cfg, log=lambda *a, **k: None)
    assert calls == [1]

def test_publish_direct_note_skips_to_done(tmp_path, monkeypatch):
    from bilirec.post import publish
    video = tmp_path / "测试主播_10005_2026-12-13T14_00_00.flv"
    video.write_bytes(b"FLV")
    m = tmp_path / (str(video) + ".meta.json")
    m.write_text(json.dumps({"stage": "analyzed"}), encoding="utf-8")
    out = publish._publish_note(video, 1, "标题", {}, lambda *a, **k: None, lambda *a, **k: None)
    assert out["stage"] == "done", out
