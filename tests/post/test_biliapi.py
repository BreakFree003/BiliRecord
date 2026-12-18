import json

import pytest

from bilirec.post.biliapi import load_cookies


def test_load_cookies_ok(tmp_path):
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(
        json.dumps(
            {
                "cookie_info": {
                    "cookies": [
                        {"name": "SESSDATA", "value": "abc"},
                        {"name": "bili_jct", "value": "def"},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    cookies = load_cookies(str(cookies_file))
    assert cookies == {"SESSDATA": "abc", "bili_jct": "def"}


def test_load_cookies_missing_file(tmp_path):
    with pytest.raises(RuntimeError, match="cookies 文件格式错误"):
        load_cookies(str(tmp_path / "nope.json"))


@pytest.mark.parametrize(
    "raw", ["not json", json.dumps({"wrong_key": {}})],
    ids=["not-json", "missing-cookie-info"],
)
def test_load_cookies_bad_format(tmp_path, raw):
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(raw, encoding="utf-8")
    with pytest.raises(RuntimeError, match="cookies 文件格式错误"):
        load_cookies(str(cookies_file))


def test_load_cookies_missing_sessdata(tmp_path):
    """P1-5：cookies 缺 SESSDATA/bili_jct 应明确报错，不得推迟到首次请求。"""
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(
        json.dumps(
            {
                "cookie_info": {
                    "cookies": [
                        {"name": "buvid3", "value": "abc"},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="缺少必需的 cookie: SESSDATA"):
        load_cookies(str(cookies_file))


def test_load_cookies_missing_bili_jct(tmp_path):
    cookies_file = tmp_path / "cookies.json"
    cookies_file.write_text(
        json.dumps(
            {
                "cookie_info": {
                    "cookies": [
                        {"name": "SESSDATA", "value": "abc"},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="缺少必需的 cookie: bili_jct"):
        load_cookies(str(cookies_file))


def test_is_retryable_only_http_5xx_and_429():
    """P1-5：只对 HTTP 服务端/限流错误重试；确定性错误不重试。"""
    from urllib.error import HTTPError

    from bilirec.post.biliapi import _is_retryable

    assert _is_retryable(HTTPError("u", 500, "err", {}, None))
    assert _is_retryable(HTTPError("u", 502, "err", {}, None))
    assert _is_retryable(HTTPError("u", 503, "err", {}, None))
    assert _is_retryable(HTTPError("u", 429, "err", {}, None))
    assert not _is_retryable(HTTPError("u", 404, "err", {}, None))
    assert not _is_retryable(HTTPError("u", 403, "err", {}, None))
    # 确定性错误：不重试（避免掩盖根因）
    assert not _is_retryable(ValueError("bad json"))
    assert not _is_retryable(KeyError("csrf"))
    assert not _is_retryable(json.JSONDecodeError("x", "y", 0))
    # 网络类错误仍可重试
    import urllib.error as ue

    assert _is_retryable(ue.URLError("timeout"))


def test_get_api_retries_on_503_not_on_404(monkeypatch):
    """P1-5：503 重试至上限；404 立即失败不重试。"""

    from urllib.error import HTTPError

    from bilirec.post.biliapi import _get_api

    calls = {"n": 0}
    sleeps = []

    def fake_urlopen(req, **kw):
        calls["n"] += 1
        raise HTTPError("u", 503 if calls["n"] < 3 else 200, "err", {}, None)

    monkeypatch.setattr("bilirec.post.biliapi.urlopen", fake_urlopen)
    # 退避改假 sleep 并记录（真实 2s / 4s 拖慢默认套件）；
    # 记录后仍断言"指数退避确实发生"，删掉退避会红。
    monkeypatch.setattr("bilirec.post.biliapi.time.sleep", sleeps.append)
    with pytest.raises(HTTPError):
        _get_api("http://x", {"SESSDATA": "s"})  # 默认 attempts=3
    assert calls["n"] == 3  # 503 重试到上限
    assert sleeps == [2, 4], "退避口径 2s/4s（写死，不从常量反推）"
    assert all(s > 0 for s in sleeps), "退避必须 >0，否则退化为热重试"

    calls["n"] = 0

    def fake_404(req, **kw):
        calls["n"] += 1
        raise HTTPError("u", 404, "err", {}, None)

    monkeypatch.setattr("bilirec.post.biliapi.urlopen", fake_404)
    with pytest.raises(HTTPError):
        _get_api("http://x", {"SESSDATA": "s"})
    assert calls["n"] == 1  # 404 立即失败不重试（urlopen 只被调 1 次）
    assert sleeps == [2, 4], "确定性错误不得退避重试"


def test_create_calls_do_not_retry(monkeypatch):
    """新建评论 / 新建笔记没有幂等键，只能请求一次：503 也只有一个请求。"""
    from urllib.error import HTTPError

    from bilirec.post import biliapi

    requests = []

    def fake_urlopen(req, **kw):
        requests.append(req.full_url)
        raise HTTPError(req.full_url, 503, "err", {}, None)

    monkeypatch.setattr("bilirec.post.biliapi.urlopen", fake_urlopen)
    monkeypatch.setattr("bilirec.post.biliapi.time.sleep", lambda _s: None)

    cookies = {"SESSDATA": "s", "bili_jct": "c"}
    with pytest.raises(HTTPError):
        biliapi.reply_add(1, "hi", cookies)
    assert len(requests) == 1, f"新建评论重试了 {len(requests)} 次"

    requests.clear()
    with pytest.raises(HTTPError):
        biliapi.note_add(1, "t", "s", [], cookies)
    assert len(requests) == 1, f"新建笔记重试了 {len(requests)} 次"


@pytest.mark.parametrize(
    "data",
    [
        {},
        {
            "archive": {"aid": 1, "copyright": 1},
            "videos": [{"filename": "f", "title": "t", "desc": "d", "cid": 9}],
        },
        {
            "archive": {"aid": 1, "copyright": 1, "tid": 17, "tag": "x"},
            "videos": [{"filename": "f", "title": "t"}],
        },
    ],
    ids=["empty-data", "archive-missing-fields", "video-missing-fields"],
)
def test_edit_video_info_missing_fields_returns_none(monkeypatch, data):
    """B 站字段缺失或降级时返回 None，不能下标 KeyError。"""
    from bilirec.post.biliapi import edit_video_info

    monkeypatch.setattr(
        "bilirec.post.biliapi.get_archive_info",
        lambda bvid, cookies: {"code": 0, "data": data},
    )
    assert edit_video_info("BV1x", "t", "d", {}) is None


def test_edit_video_info_ok(monkeypatch):
    from bilirec.post.biliapi import edit_video_info

    monkeypatch.setattr(
        "bilirec.post.biliapi.get_archive_info",
        lambda bvid, cookies: {
            "code": 0,
            "data": {
                "archive": {"aid": 1, "copyright": 1, "tid": 17, "tag": "x"},
                "videos": [{"filename": "f", "title": "t", "desc": "d", "cid": 9}],
            },
        },
    )
    monkeypatch.setattr(
        "bilirec.post.biliapi._post_json_api",
        lambda url, payload, cookies: {"code": 0, "data": payload},
    )
    resp = edit_video_info("BV1x", "t", "d", {"bili_jct": "c"})
    assert resp.get("code") == 0
    assert resp["data"]["aid"] == 1
    assert resp["data"]["videos"][0]["cid"] == 9


def test_edit_video_info_cover_replaced_only_when_given(monkeypatch):
    """换封面必须显式传 cover；不传时原样保留（旧行为不能被顺手改掉）。"""

    from bilirec.post.biliapi import edit_video_info

    monkeypatch.setattr(
        "bilirec.post.biliapi.get_archive_info",
        lambda bvid, cookies: {
            "code": 0,
            "data": {
                "archive": {
                    "aid": 1,
                    "copyright": 1,
                    "tid": 17,
                    "tag": "x",
                    "cover": "http://i0.hdslb.com/bfs/archive/old.jpg",
                },
                "videos": [{"filename": "f", "title": "t", "desc": "d", "cid": 9}],
            },
        },
    )
    sent = {}
    monkeypatch.setattr(
        "bilirec.post.biliapi._post_json_api",
        lambda url, payload, cookies: sent.update(payload) or {"code": 0},
    )

    edit_video_info("BV1x", "t", "d", {"bili_jct": "c"}, cover="http://i0.hdslb.com/bfs/archive/new.jpg")
    assert sent["cover"] == "http://i0.hdslb.com/bfs/archive/new.jpg"

    edit_video_info("BV1x", "t", "d", {"bili_jct": "c"})
    assert sent["cover"] == "http://i0.hdslb.com/bfs/archive/old.jpg"


def test_cover_up_posts_jpeg_data_uri(monkeypatch, tmp_path):
    """cover_up 的线上形态照实测结果：urlencoded 表单 + `data:image/jpeg;base64,`。

    形态写错（比如改成 multipart）时 B 站返回的 data 为 null，投稿侧会当成封面上传
    失败——这里把字段名与编码固定住。返回值必须原样透出 `data.url`。
    """

    import base64
    from urllib.parse import parse_qs

    from bilirec.post.biliapi import cover_up

    raw = b"\xff\xd8\xff\xe0JPEGBYTES"
    img = tmp_path / "c.jpg"
    img.write_bytes(raw)
    captured = {}

    def fake(req, **kw):
        captured["url"] = req.full_url
        captured["ctype"] = req.get_header("Content-type")
        captured["body"] = req.data.decode("utf-8")

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(
                    {"code": 0, "data": {"url": "http://i0.hdslb.com/bfs/archive/new.jpg"}}
                ).encode("utf-8")

        return _Resp()

    monkeypatch.setattr("bilirec.post.biliapi.urlopen", fake)
    resp = cover_up(img, {"SESSDATA": "s", "bili_jct": "jct"})

    assert resp["data"]["url"] == "http://i0.hdslb.com/bfs/archive/new.jpg"
    assert captured["url"].endswith("/x/vu/web/cover/up")
    assert captured["ctype"] == "application/x-www-form-urlencoded"
    form = parse_qs(captured["body"])
    assert form["cover"] == ["data:image/jpeg;base64," + base64.b64encode(raw).decode()]
    assert form["csrf"] == ["jct"]


def _fake_urlopen(monkeypatch, code=0, data=None):
    """mock urlopen 返回 code/data；捕获 POST body 供断言。"""
    captured = {}

    def fake(req, **kw):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["body"] = kw.get("data", b"").decode("utf-8") if kw.get("data") else ""
        resp = {
            "code": code,
            "data": data or {},
        }

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(resp).encode("utf-8")

        return _Resp()

    monkeypatch.setattr("bilirec.post.biliapi.urlopen", fake)
    return captured


def test_note_add_request(monkeypatch):
    """note_add 请求：URL/方法/关键字段正确。"""
    from bilirec.post.biliapi import note_add

    captured = _fake_urlopen(monkeypatch, code=0, data={"note_id": "88"})
    resp = note_add(
        123,
        "标题",
        "摘要",
        {"delta": [{"insert": "内容"}]},
        {"SESSDATA": "s", "bili_jct": "csrf"},
        note_id="77",
        auto_comment=1,
        publish=1,
    )
    assert resp["code"] == 0
    assert captured["url"] == "https://api.bilibili.com/x/note/add"
    assert captured["method"] == "POST"
    assert "csrf=csrf" in captured["body"]
    assert "oid=123" in captured["body"]
    assert "note_id=77" in captured["body"]
    assert "publish=1" in captured["body"]
    assert "auto_comment=1" in captured["body"]


def test_subtitle_save_request(monkeypatch):
    from bilirec.post.biliapi import subtitle_save

    captured = _fake_urlopen(monkeypatch)
    resp = subtitle_save("BV1x", "cid1", '{"body": []}', {"SESSDATA": "s", "bili_jct": "csrf"})
    assert resp["code"] == 0
    assert captured["url"] == "https://api.bilibili.com/x/v2/dm/subtitle/draft/save"
    assert "bvid=BV1x" in captured["body"]
    assert "oid=cid1" in captured["body"]
    assert "submit=true" in captured["body"]


def test_reply_add_top_del_requests(monkeypatch):
    from bilirec.post.biliapi import reply_add, reply_del, reply_top

    cookies = {"SESSDATA": "s", "bili_jct": "csrf"}
    captured = _fake_urlopen(monkeypatch, code=0, data={"rpid": 9})
    resp = reply_add(123, "hello", cookies)
    assert resp["data"]["rpid"] == 9
    assert captured["url"] == "https://api.bilibili.com/x/v2/reply/add"
    assert "message=hello" in captured["body"]

    captured = _fake_urlopen(monkeypatch)
    reply_top(123, 9, cookies, action=1)
    assert captured["url"] == "https://api.bilibili.com/x/v2/reply/top"
    assert "rpid=9" in captured["body"]
    assert "root=9" in captured["body"]
    assert "action=1" in captured["body"]

    captured = _fake_urlopen(monkeypatch)
    reply_del(123, 9, cookies)
    assert captured["url"] == "https://api.bilibili.com/x/v2/reply/del"
    assert "rpid=9" in captured["body"]


def test_list_seasons_request(monkeypatch):
    from bilirec.post.biliapi import list_seasons

    captured = _fake_urlopen(monkeypatch, code=0, data={"seasons": []})
    resp = list_seasons({"SESSDATA": "s"})
    assert resp["code"] == 0
    assert captured["url"] == "https://member.bilibili.com/x2/creative/web/seasons?pn=1&ps=30"
    assert captured["method"] == "GET"


def test_add_episode_to_season_request(monkeypatch):
    from bilirec.post.biliapi import add_episode_to_season

    captured = _fake_urlopen(monkeypatch, code=0)
    resp = add_episode_to_season(
        1234567, 10000000001, 20000000002, "标题", {"SESSDATA": "s", "bili_jct": "csrf"}
    )
    assert resp["code"] == 0
    assert "season/section/episodes/add?csrf=csrf" in captured["url"]
    assert captured["method"] == "POST"
    body = json.loads(captured["body"])
    assert body["sectionId"] == 1234567
    assert body["episodes"][0]["aid"] == 10000000001
    assert body["episodes"][0]["cid"] == 20000000002
    assert body["episodes"][0]["title"] == "标题"
    assert body["episodes"][0]["charging_pay"] == 0


def test_list_all_replies_pages_and_dedupes(monkeypatch):
    """翻页取评论：`next` 要带进下一页，置顶评论每页都返回、只算一次。

    这条撑的是「某条评论还在不在」的判据（补发笔记兜底评论用）：只看首页会漏掉
    补发过的那条，重复计入置顶又会让「评论区已经有这条」的幂等判断数错。
    """
    from bilirec.post import biliapi

    pages = [
        {
            "data": {
                "top_replies": [{"rpid": 1}],
                "replies": [{"rpid": 2}, {"rpid": 3}],
                "cursor": {"is_end": False,
                           "pagination_reply": {"next_offset": "off-7"}},
            }
        },
        {
            "data": {
                "top_replies": [{"rpid": 1}],
                "replies": [{"rpid": 4}],
                "cursor": {"is_end": True,
                           "pagination_reply": {"next_offset": ""}},
            }
        },
    ]
    offsets = []

    def fake_wbi(path, params, cookies, attempts=3):
        offsets.append(json.loads(params["pagination_str"])["offset"])
        return pages[len(offsets) - 1]

    monkeypatch.setattr(biliapi, "_wbi_get", fake_wbi)
    out = biliapi.list_all_replies(123, {})
    assert [c["rpid"] for c in out] == [1, 2, 3, 4]
    assert offsets == ["", "off-7"]


def test_edit_video_info_carries_is_only_self(monkeypatch):
    """可见范围必须随 edit 发出：0=公开；不传时保持原样（旧调用方不变）。"""
    from bilirec.post.biliapi import edit_video_info

    seen = []
    monkeypatch.setattr(
        "bilirec.post.biliapi.get_archive_info",
        lambda bvid, cookies: {
            "code": 0,
            "data": {
                "archive": {"aid": 1, "copyright": 1, "tid": 17, "tag": "x"},
                "videos": [{"filename": "f", "title": "t", "desc": "d", "cid": 9}],
            },
        },
    )
    monkeypatch.setattr(
        "bilirec.post.biliapi._post_json_api",
        lambda url, payload, cookies: seen.append(payload) or {"code": 0},
    )
    edit_video_info("BV1x", "t", "d", {"bili_jct": "c"}, is_only_self=0)
    assert seen[0]["is_only_self"] == 0
    edit_video_info("BV1x", "t", "d", {"bili_jct": "c"})
    assert "is_only_self" not in seen[1]


def test_set_video_visibility_uses_current_title_and_desc(monkeypatch):
    """翻公开不改内容：标题/简介/封面原样带过去，避免触发重新审核。"""
    from bilirec.post.biliapi import set_video_visibility

    seen = []
    monkeypatch.setattr(
        "bilirec.post.biliapi.get_archive_info",
        lambda bvid, cookies: {
            "code": 0,
            "data": {
                "archive": {
                    "aid": 1,
                    "copyright": 1,
                    "tid": 17,
                    "tag": "x",
                    "title": "原标题",
                    "desc": "原简介",
                    "cover": "http://i0.hdslb.com/bfs/archive/old.jpg",
                },
                "videos": [{"filename": "f", "title": "t", "desc": "d", "cid": 9}],
            },
        },
    )
    monkeypatch.setattr(
        "bilirec.post.biliapi._post_json_api",
        lambda url, payload, cookies: seen.append(payload) or {"code": 0},
    )
    resp = set_video_visibility("BV1x", False, {"bili_jct": "c"})
    assert resp["code"] == 0
    assert seen[0]["is_only_self"] == 0
    assert seen[0]["title"] == "原标题"
    assert seen[0]["desc"] == "原简介"
    assert seen[0]["cover"] == "http://i0.hdslb.com/bfs/archive/old.jpg"


# ---------- get_live_status（ADR 0003：直播状态唯一权威） ----------


def test_get_live_status_parses_live_and_epoch(monkeypatch):
    """直播中：返回 live_status=1，live_time 按北京时间转 epoch。"""
    from datetime import UTC, datetime

    from bilirec.post.biliapi import get_live_status

    captured = _fake_urlopen(
        monkeypatch,
        code=0,
        data={
            "room_id": 123,
            "live_status": 1,
            "live_time": "2026-11-25 19:00:00",
            "title": "测试直播间",
        },
    )
    out = get_live_status(123)
    assert out["live_status"] == 1
    assert out["live_time"] == "2026-11-25 19:00:00"
    assert out["live_started_at"] == int(
        datetime(2026, 11, 25, 19, 0, 0, tzinfo=UTC).timestamp() - 8 * 3600
    )
    assert out["title"] == "测试直播间"
    assert captured["url"] == "https://api.live.bilibili.com/room/v1/Room/get_info?room_id=123"


def test_get_live_status_offline_has_no_started_at(monkeypatch):
    """未开播：live_time 是 0000-00-00，live_started_at=None；2 轮播原样返回由调用方判。"""
    from bilirec.post.biliapi import get_live_status

    _fake_urlopen(
        monkeypatch,
        code=0,
        data={"live_status": 0, "live_time": "0000-00-00 00:00:00"},
    )
    out = get_live_status(123)
    assert out["live_status"] == 0
    assert out["live_started_at"] is None


def test_get_live_status_api_error_raises(monkeypatch):
    """code != 0 必须抛异常（查不到 ≠ 未开播，调用方要 park 而不是当 0 处理）。"""
    from bilirec.post.biliapi import get_live_status

    _fake_urlopen(monkeypatch, code=-400, data={"message": "bad room"})
    with pytest.raises(RuntimeError, match="get_live_status 失败"):
        get_live_status(123)


def test_get_live_status_missing_field_raises(monkeypatch):
    """返回缺 live_status 时抛异常，不默认成 0。"""
    from bilirec.post.biliapi import get_live_status

    _fake_urlopen(monkeypatch, code=0, data={"room_id": 1})
    with pytest.raises(RuntimeError, match="缺 live_status"):
        get_live_status(123)


def test_get_live_status_rejects_bad_room_id_and_needs_no_cookie(monkeypatch):
    """房号非法在入口就报错；cookies=None 时不带 Cookie 头（公开接口）。"""
    from bilirec.post.biliapi import get_live_status

    with pytest.raises(ValueError):
        get_live_status("not-a-room")

    headers = {}

    def fake(req, **kw):
        headers["cookie"] = req.get_header("Cookie")

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(
                    {"code": 0, "data": {"live_status": 0, "live_time": "0000-00-00 00:00:00"}}
                ).encode("utf-8")

        return _Resp()

    monkeypatch.setattr("bilirec.post.biliapi.urlopen", fake)
    get_live_status(1)
    assert headers["cookie"] is None


# ---------- 上传去重：稿件列表匹配（ADR 0003 Phase 3） ----------


def _archives_payload(archives, code=0):
    return {
        "code": code,
        "message": "ok" if code == 0 else "err",
        "data": {"arc_audits": [{"Archive": archive} for archive in archives]},
    }


def _fake_pages(monkeypatch, pages):
    """按页返回 payload；记录请求的 pn。"""
    seen = []

    def fake(req, **kw):
        pn = int(req.full_url.split("pn=")[1].split("&")[0])
        seen.append(pn)
        payload = pages[pn - 1]

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(payload).encode("utf-8")

        return _Resp()

    monkeypatch.setattr("bilirec.post.biliapi.urlopen", fake)
    return seen


def _archive(bvid, title, duration, state=0, source=None):
    archive = {
        "bvid": bvid,
        "title": title,
        "duration": duration,
        "state": state,
        "is_only_self": 1 if state == -50 else 0,
    }
    if source is not None:
        archive["source"] = source
    return archive


def test_find_matching_archives_matches_private_and_public(monkeypatch):
    from bilirec.post.biliapi import find_matching_archives

    private = _archive("BV1private", "标题A", 3600, state=-50)
    other = _archive("BV1other", "标题B", 3600)
    _fake_pages(monkeypatch, [_archives_payload([private, other])])

    hits = find_matching_archives({"SESSDATA": "s"}, title="标题A", duration=3600)
    assert [a["bvid"] for a in hits] == ["BV1private"]
    assert hits[0]["state"] == -50


def test_find_matching_archives_duration_tolerance(monkeypatch):
    from bilirec.post.biliapi import find_matching_archives

    archive = _archive("BV1x", "标题A", 3600)
    _fake_pages(monkeypatch, [_archives_payload([archive])])

    assert find_matching_archives({"SESSDATA": "s"}, title="标题A", duration=3590)
    assert not find_matching_archives({"SESSDATA": "s"}, title="标题A", duration=3589)
    assert find_matching_archives(
        {"SESSDATA": "s"}, title="标题A", duration=3589, tolerance=11
    )


def test_find_matching_archives_ambiguous_returns_all(monkeypatch):
    from bilirec.post.biliapi import find_matching_archives

    _fake_pages(
        monkeypatch,
        [_archives_payload([_archive("BV1a", "标题A", 3600), _archive("BV1b", "标题A", 3601)])],
    )
    hits = find_matching_archives({"SESSDATA": "s"}, title="标题A", duration=3600)
    assert [a["bvid"] for a in hits] == ["BV1a", "BV1b"]


def test_find_matching_archives_source_filter_only_when_present(monkeypatch):
    from bilirec.post.biliapi import find_matching_archives

    _fake_pages(
        monkeypatch,
        [
            _archives_payload(
                [
                    _archive("BV1zz", "标题A", 3600, source="自制"),
                    _archive("BV1no-source", "标题A", 3600),
                ]
            )
        ],
    )
    # source 对不上 → 只命中「没 source 字段」的那条（接口降级时不误杀）
    hits = find_matching_archives({"SESSDATA": "s"}, title="标题A", duration=3600, source="转载")
    assert [a["bvid"] for a in hits] == ["BV1no-source"]


def test_find_matching_archives_paginates_until_short_page(monkeypatch):
    from bilirec.post.biliapi import ARCHIVE_PAGE_SIZE, find_matching_archives

    full_page = [_archive(f"BV{i}", f"其他{i}", 100) for i in range(ARCHIVE_PAGE_SIZE)]
    second = [_archive("BVhit", "标题A", 3600)]
    seen = _fake_pages(
        monkeypatch,
        [_archives_payload(full_page), _archives_payload(second)],
    )
    hits = find_matching_archives({"SESSDATA": "s"}, title="标题A", duration=3600)
    assert [a["bvid"] for a in hits] == ["BVhit"]
    assert seen == [1, 2]


def test_find_matching_archives_api_error_raises(monkeypatch):
    import pytest

    from bilirec.post.biliapi import ArchiveLookupError, find_matching_archives

    _fake_pages(monkeypatch, [_archives_payload([], code=-400)])
    with pytest.raises(ArchiveLookupError):
        find_matching_archives({"SESSDATA": "s"}, title="标题A", duration=3600)


def test_find_matching_archives_missing_field_raises(monkeypatch):
    import pytest

    from bilirec.post.biliapi import ArchiveLookupError, find_matching_archives

    def fake(req, **kw):
        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"code": 0, "data": {}}).encode("utf-8")

        return _Resp()

    monkeypatch.setattr("bilirec.post.biliapi.urlopen", fake)
    with pytest.raises(ArchiveLookupError):
        find_matching_archives({"SESSDATA": "s"}, title="标题A", duration=3600)


def test_wbi_get_signs_query(monkeypatch):
    from bilirec.post import biliapi

    captured = {}

    def fake_api(url, cookies, attempts=3):
        captured["url"] = url
        return {"code": 0}

    monkeypatch.setattr(biliapi, "get_wbi_mixin_key", lambda cookies: "k" * 32)
    monkeypatch.setattr(biliapi, "_get_api", fake_api)
    biliapi._wbi_get("/x/v2/reply/wbi/main", {"oid": 1, "type": 1},
                     {"SESSDATA": "s"})
    assert captured["url"].startswith(
        "https://api.bilibili.com/x/v2/reply/wbi/main?")
    assert "w_rid=" in captured["url"] and "wts=" in captured["url"]


def test_list_all_replies_counts_sub_replies_in_total(monkeypatch, capsys):
    """all_count 含子回复：顶层 2 条 + 子回复 1 条 = 3 条时不误报漏翻。"""
    from bilirec.post import biliapi

    def fake_wbi(path, params, cookies, attempts=3):
        return {"code": 0, "data": {
            "replies": [{"rpid": 1, "rcount": 1}, {"rpid": 2, "rcount": 0}],
            "cursor": {"all_count": 3, "is_end": True,
                       "pagination_reply": {"next_offset": ""}}}}

    monkeypatch.setattr(biliapi, "_wbi_get", fake_wbi)
    replies = biliapi.list_all_replies(42, {"SESSDATA": "s"})
    assert [c["rpid"] for c in replies] == [1, 2]
    assert capsys.readouterr().err == ""


def test_list_all_replies_warns_when_still_missing(monkeypatch, capsys):
    """顶层 + 子回复计数仍凑不够总数时照旧告警，并给出还缺多少。"""
    from bilirec.post import biliapi

    def fake_wbi(path, params, cookies, attempts=3):
        return {"code": 0, "data": {
            "replies": [{"rpid": 1, "rcount": 1}, {"rpid": 2}],
            "cursor": {"all_count": 6, "is_end": True,
                       "pagination_reply": {"next_offset": ""}}}}

    monkeypatch.setattr(biliapi, "_wbi_get", fake_wbi)
    replies = biliapi.list_all_replies(42, {"SESSDATA": "s"})
    assert [c["rpid"] for c in replies] == [1, 2]
    err = capsys.readouterr().err
    assert "评论共 6 条" in err
    assert "顶层 2 条 + 子回复计数 1 条" in err
    assert "还有 3 条没取到" in err


def test_add_episode_to_season_sends_csrf_in_body(monkeypatch):
    from bilirec.post import biliapi

    captured = {}

    def fake_post(url, payload, cookies):
        captured.update({"url": url, "payload": payload})
        return {"code": 0}

    monkeypatch.setattr(biliapi, "_post_json_api", fake_post)
    biliapi.add_episode_to_season(9, 1, 2, "标题", {"bili_jct": "jct"})
    assert captured["payload"]["csrf"] == "jct"
    assert captured["payload"]["sectionId"] == 9


def test_article_delete_sends_csrf_in_body(monkeypatch):
    from bilirec.post import biliapi

    captured = {}

    def fake_full(url, cookies, data=None, content_type=None, attempts=2):
        captured.update({"url": url, "body": (data or b"").decode()})
        return {"code": 0}

    monkeypatch.setattr(biliapi, "_request_full", fake_full)
    biliapi.article_delete("123", {"bili_jct": "jct"})
    assert "csrf=jct" in captured["body"]
    assert "csrf" not in captured["url"]


def test_subtitle_save_includes_aid_and_referer(monkeypatch):
    from bilirec.post import biliapi

    captured = {}

    def fake_post(url, data, cookies, attempts=2, headers=None):
        captured.update({"data": data, "headers": headers or {}})
        return {"code": 0}

    monkeypatch.setattr(biliapi, "_post_api", fake_post)
    biliapi.subtitle_save("BV1", 22, "{}", {"bili_jct": "jct"}, aid=11)
    assert captured["data"]["aid"] == 11
    assert "BV1" in captured["headers"]["Referer"]


def _capture_request_full(monkeypatch, responses):
    """拦 _request_full，记录 (url, data, content_type)，按顺序返回 responses。"""
    calls = []
    queue = list(responses)

    def fake(url, cookies, data=None, content_type=None, attempts=None):
        calls.append({"url": url, "data": data, "content_type": content_type,
                      "cookies": cookies})
        return queue.pop(0) if queue else {"code": 0}

    monkeypatch.setattr("bilirec.post.biliapi._request_full", fake)
    return calls


def test_article_publish_payload_and_signing(monkeypatch):
    """专栏发布：opus 结构、wbi 签名覆盖 csrf+gaia_source、单次调用。"""
    from bilirec.post import biliapi

    monkeypatch.setattr(biliapi, "get_wbi_mixin_key", lambda cookies: "k" * 32)
    calls = _capture_request_full(monkeypatch, [{"code": 0, "data": {"dyn_rid": "12345678"}}])
    paragraphs = [{"para_type": 1, "text": {"nodes": [{"type": 1, "text": "正文"}]}}]

    resp = biliapi.article_publish(
        "标题", paragraphs, {"bili_jct": "jct", "DedeUserID": "42"})

    assert resp["data"]["dyn_rid"] == "12345678"
    call = calls[0]
    assert call["url"].startswith("https://api.bilibili.com/x/dynamic/feed/create/opus?")
    assert "w_rid=" in call["url"] and "wts=" in call["url"]
    assert "csrf=jct" in call["url"] and "gaia_source=main_web" in call["url"]
    assert call["content_type"] == "application/json"
    body = json.loads(call["data"].decode("utf-8"))
    opus = body["opus_req"]["opus"]
    assert opus["title"] == "标题"
    assert opus["content"]["paragraphs"] == paragraphs
    assert opus["article"]["category_id"] == 15
    assert body["opus_req"]["option"]["aigc"] == 2
    assert body["opus_req"]["upload_id"].startswith("42_")


def test_dynamic_publish_puts_csrf_in_query(monkeypatch):
    """动态发布：csrf 必须在查询串里（放 body 会 -111）。"""
    from bilirec.post import biliapi

    calls = _capture_request_full(monkeypatch, [{"code": 0, "data": {"dyn_id_str": "123"}}])

    biliapi.dynamic_publish("正文第一行\n正文第二行", {"bili_jct": "jct"},
                            title="标题行")

    call = calls[0]
    assert call["url"].startswith("https://api.bilibili.com/x/dynamic/feed/create/dyn?")
    assert "csrf=jct" in call["url"] and "platform=web" in call["url"]
    body = json.loads(call["data"].decode("utf-8"))
    content = body["dyn_req"]["content"]
    assert content["title"] == "标题行"
    assert content["contents"][0]["raw_text"] == "正文第一行\n正文第二行"
    assert body["dyn_req"]["scene"] == 1


def test_article_audit_notices_picks_latest_per_article(monkeypatch):
    """同一篇可能先通过后复审退回：只保留 timestamp 最大的那条。"""
    from bilirec.post import biliapi

    session = {"code": 0, "data": {"session_list": [
        {"talker_id": int(biliapi.ARTICLE_AUDIT_TALKER_ID)}]}}
    passed = json.dumps({
        "title": "您的文章已通过审核",
        "biz_data": {"biz_data_type": 6, "biz_data_id": "12345678"},
        "jump_uri": "https://www.bilibili.com/read/cv12345678",
    }, ensure_ascii=False)
    rejected = json.dumps({
        "title": "您的文章未能通过审核",
        "biz_data": {"biz_data_type": 6, "biz_data_id": "12345678"},
        "modules": [{"title": "原因", "detail": "涉及不适宜内容"}],
    }, ensure_ascii=False)
    video_msg = json.dumps({
        "title": "您的视频已通过审核",
        "biz_data": {"biz_data_type": 1, "biz_data_id": "BV1xx411c7mD"},
    }, ensure_ascii=False)
    messages = {"code": 0, "data": {"messages": [
        {"msg_type": 10, "timestamp": 100, "content": passed},
        {"msg_type": 10, "timestamp": 200, "content": rejected},
        {"msg_type": 10, "timestamp": 300, "content": video_msg},
        {"msg_type": 1, "timestamp": 400, "content": "普通文本消息"},
    ]}}
    calls = _capture_request_full(monkeypatch, [session, messages])

    notices = biliapi.article_audit_notices({"SESSDATA": "s"})

    assert list(notices) == ["12345678"], "视频稿件的消息被当成文章了"
    assert notices["12345678"]["passed"] is False
    assert notices["12345678"]["reason"] == "涉及不适宜内容"
    assert len(calls) == 2
    assert "talker_id" in calls[1]["url"]


def test_article_audit_notices_no_session_returns_empty(monkeypatch):
    from bilirec.post import biliapi

    calls = _capture_request_full(monkeypatch, [{"code": 0, "data": {"session_list": []}}])

    assert biliapi.article_audit_notices({"SESSDATA": "s"}) == {}
    assert len(calls) == 1, "没有会话还去拉了消息列表"


def test_article_audit_message_ignores_unknown_wording():
    """未知措辞当作拿不到回执，不能误判成退回或通过。"""
    from bilirec.post import biliapi

    payload = json.dumps({
        "title": "您的文章正在审核中",
        "biz_data": {"biz_data_type": 6, "biz_data_id": "1"},
    }, ensure_ascii=False)
    assert biliapi._parse_article_audit_message(payload) is None
    assert biliapi._parse_article_audit_message("not json") is None
    assert biliapi._parse_article_audit_message("") is None


def test_find_matching_archives_paginates_when_page_has_entry_without_bvid(monkeypatch):
    """缺 bvid 的条目被过滤掉但仍是接口返回的一整页，不能提前判页结束。"""
    from bilirec.post.biliapi import ARCHIVE_PAGE_SIZE, find_matching_archives

    full_page = [_archive(f"BV{i}", f"其他{i}", 100) for i in range(ARCHIVE_PAGE_SIZE)]
    full_page[0] = {"title": "缺 bvid 的条目", "duration": 100}
    second = [_archive("BVhit", "标题A", 3600)]
    seen = _fake_pages(
        monkeypatch,
        [_archives_payload(full_page), _archives_payload(second)],
    )

    hits = find_matching_archives({"SESSDATA": "s"}, title="标题A", duration=3600)

    assert [a["bvid"] for a in hits] == ["BVhit"]
    assert seen == [1, 2], "第一页原始条目数是满页，应继续翻页"


def test_wbi_sign_matches_known_vector(monkeypatch):
    """签名算法用固定 wts 断完整 32 位 hex；换常量/漏置换/漏清洗都会红。

    2026-12-14 评审：旧用例只断 URL 里含 w_rid=，把 w_rid 换成常量仍全绿。
    """
    import hashlib

    from bilirec.post import biliapi

    monkeypatch.setattr(biliapi.time, "time", lambda: 1_700_000_000)
    got = biliapi._wbi_sign({"foo": "bar"}, "0123456789abcdef0123456789abcdef")
    expected = hashlib.md5(
        b"foo=bar&wts=1700000000" + b"0123456789abcdef0123456789abcdef"
    ).hexdigest()
    assert got["w_rid"] == expected
    assert got["wts"] == "1700000000"


def test_wbi_sign_strips_special_chars(monkeypatch):
    """签名前要剔除 !'()* 这五个字符，否则部分接口签名对不上。"""
    import hashlib

    from bilirec.post import biliapi

    monkeypatch.setattr(biliapi.time, "time", lambda: 1_700_000_000)
    got = biliapi._wbi_sign({"x": "a!b'c(d)e*f"}, "k" * 32)
    expected = hashlib.md5(
        b"wts=1700000000&x=abcdef" + b"k" * 32
    ).hexdigest()
    assert got["w_rid"] == expected


def test_wbi_mixin_key_uses_known_permutation():
    """img+sub 过置换表取前 32 字符；表或截断改错会红。"""
    from bilirec.post import biliapi

    img = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-"
    sub = "ZYXWVUTSRQPONMLKJIHGFEDCBAzyxwvutsrqponmlkjihgfedcba9876543210_-"
    derivation = "".join((img + sub)[i] for i in biliapi.MIXIN_KEY_ENC_TAB)[:32]
    assert derivation == "KLi2R8nwfOavW3JzrH5Nx9GjtseDcCFd"


def test_get_wbi_mixin_key_reads_nav(monkeypatch):
    from bilirec.post import biliapi

    nav = {
        "code": 0,
        "data": {
            "wbi_img": {
                "img_url": "https://i0.hdslb.com/bfs/wbi/"
                "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-.png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/"
                "ZYXWVUTSRQPONMLKJIHGFEDCBAzyxwvutsrqponmlkjihgfedcba9876543210_-.png",
            }
        },
    }
    monkeypatch.setattr(biliapi, "_get_api", lambda url, cookies: nav)
    assert (
        biliapi.get_wbi_mixin_key({"SESSDATA": "s"})
        == "KLi2R8nwfOavW3JzrH5Nx9GjtseDcCFd"
    )


def test_find_matching_archives_excludes_superseded_bvids(monkeypatch):
    from bilirec.post.biliapi import find_matching_archives

    old = _archive("BV1old", "标题A", 3600, state=-50)
    new = _archive("BV1new", "标题A", 3601, state=-50)
    _fake_pages(monkeypatch, [_archives_payload([old, new])])

    hits = find_matching_archives(
        {"SESSDATA": "s"}, title="标题A", duration=3600,
        exclude_bvids=["BV1old"],
    )
    assert [a["bvid"] for a in hits] == ["BV1new"]
    all_hits = find_matching_archives({"SESSDATA": "s"}, title="标题A",
                                      duration=3600)
    assert [a["bvid"] for a in all_hits] == ["BV1old", "BV1new"]
