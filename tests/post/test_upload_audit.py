"""审核复查：一次只查一次，不在进程里再等一个超时窗口。"""

from bilirec.post import biliapi, upload


def _config():
    cfg = dict(upload.DEFAULTS) if hasattr(upload, "DEFAULTS") else {}
    cfg.update({"cookies": "", "public_visible": False,
                "upload_timeout_seconds": 3600})
    return cfg


def test_single_probe_returns_pending_after_one_query(monkeypatch):
    calls = []

    def fake_info(bvid, cookies):
        calls.append(bvid)
        # -30 是「审核中」；-50 已经算过审，会被当成拿到回执
        return {"code": 0, "data": {"archive": {"state": -30, "is_only_self": 1},
                                    "videos": []}}

    monkeypatch.setattr(biliapi, "get_archive_info", fake_info)
    monkeypatch.setattr(biliapi, "load_cookies", lambda *a, **k: {})
    result = upload.wait_until_public("BV1xx", _config(), lambda *a, **k: None,
                                      max_probes=1)
    assert result.get("pending") is True
    assert len(calls) == 1, f"复查只该查一次，实际查了 {len(calls)} 次"


def test_single_probe_still_returns_approved(monkeypatch):
    """复查也要能正常拿到「已过审」的结果，不能一律返回 pending。"""
    def fake_info(bvid, cookies):
        return {"code": 0, "data": {"archive": {"state": 0, "is_only_self": 1},
                                    "videos": []}}

    monkeypatch.setattr(biliapi, "get_archive_info", fake_info)
    monkeypatch.setattr(biliapi, "load_cookies", lambda *a, **k: {})
    result = upload.wait_until_public("BV1xx", _config(), lambda *a, **k: None,
                                      max_probes=1)
    assert not result.get("pending")
