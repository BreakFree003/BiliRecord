"""B 站投稿模块契约（`bilirec/post/upload.py`）。

期望值来自 B 站网页接口的外部口径，不是实现：
preupload → upos 分片 → complete（parts 带 eTag）→ web add，`filename` 取
upos_uri 的 stem，601 长退避，401 重读 cookies，查重只看标题+时长。
这里全部用假 http / 假 upos 服务，不联网。
"""

import threading
from urllib.error import HTTPError

import pytest

from bilirec.post import config as post_config
from bilirec.post import upload as upload_mod

BVID = "BV1xx411c7mD"
VIDEO_BYTES = b"0123456789"
UPOS_URI = "upos://ugcfx/bup/2026/video.mp4"
EXPECTED_TITLE = "主播A 深度解析 2026-12-13 20:00"


class _Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(upload_mod, "monotonic", c.monotonic)
    monkeypatch.setattr(upload_mod, "sleep", c.sleep)
    return c


@pytest.fixture(autouse=True)
def fake_cookies(monkeypatch):
    monkeypatch.setattr(
        upload_mod.biliapi,
        "load_cookies",
        lambda path: {"SESSDATA": "s", "bili_jct": "jct", "DedeUserID": "1"},
    )


@pytest.fixture(autouse=True)
def fake_live_title(monkeypatch):
    monkeypatch.setattr(
        upload_mod.biliapi,
        "get_live_status",
        lambda room, cookies=None: {"title": "直播间标题"},
    )


@pytest.fixture
def config():
    cfg = dict(post_config.DEFAULTS)
    cfg.update({"cookies": "/unused/cookies.json", "tag": "知识", "tid": 36,
                "copyright": 2, "public_visible": True})
    return cfg


@pytest.fixture
def info(tmp_path):
    path = tmp_path / "主播A_12345_2026-12-13T20_00_00.flv"
    path.write_bytes(VIDEO_BYTES)
    return {
        "file": str(path),
        "room": 12345,
        "started": "2026-12-13T20:00:00",
        "duration": 3600,
        "room_title": "深度解析",
    }


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("空响应体")
        return self._payload


def _archive(state=0, is_only_self=0, aid=1001, cid=2002, reject_reason="", state_desc=""):
    return {
        "code": 0,
        "data": {
            "archive": {
                "aid": aid,
                "state": state,
                "is_only_self": is_only_self,
                "reject_reason": reject_reason,
                "state_desc": state_desc,
            },
            "videos": [{"cid": cid, "filename": "video", "title": "t", "desc": ""}],
        },
    }


class FakeBili:
    """假 preupload + 假 upos 服务 + 假 web add，记录每个请求。"""

    def __init__(
        self,
        *,
        chunk_size=4,
        add_payloads=None,
        complete_payloads=None,
        get_responses=None,
        init_payload=None,
        fail_parts=(),
        fail_once_parts=(),
    ):
        self.lock = threading.Lock()
        self.chunk_size = chunk_size
        self.init_payload = init_payload
        self.add_payloads = list(
            add_payloads or [{"code": 0, "data": {"bvid": BVID}}]
        )
        self.complete_payloads = list(complete_payloads or [{"OK": 1}])
        self.get_responses = list(get_responses or [])
        self.fail_parts = set(fail_parts)
        self.fail_once_parts = set(fail_once_parts)
        self.puts = {}
        self.put_params = {}
        self.put_attempts = {}
        self.put_headers = {}
        self.put_timeouts = {}
        self.complete_parts = None
        self.complete_calls = 0
        self.add_bodies = []
        self.add_calls = 0
        self.get_timeouts = []
        self.post_timeouts = []
        self.cookies = {}
        self.upload_id = "UP-1"

    def get(self, url, params=None, headers=None, timeout=None):
        self.get_timeouts.append(timeout)
        assert url == upload_mod.PREUPLOAD_URL, url
        with self.lock:
            if self.get_responses:
                return self.get_responses.pop(0)
        return FakeResponse(
            payload={
                "OK": 1,
                "endpoint": "//upos.example.com",
                "upos_uri": UPOS_URI,
                "auth": "AUTH",
                "biz_id": 9001,
                "chunk_size": self.chunk_size,
            }
        )

    def post(self, url, params=None, data=None, json=None, headers=None, timeout=None):
        self.post_timeouts.append(timeout)
        if "/x/vu/web/add/v3" in url:
            with self.lock:
                self.add_calls += 1
                self.add_bodies.append(json)
                payload = self.add_payloads.pop(0)
            if isinstance(payload, FakeResponse):
                return payload
            return FakeResponse(payload=payload)
        assert url.startswith("https://upos.example.com/"), url
        assert headers.get("X-Upos-Auth") == "AUTH"
        if params and "uploads" in params:
            if self.init_payload is not None:
                return FakeResponse(payload=self.init_payload)
            return FakeResponse(payload={"OK": 1, "upload_id": self.upload_id})
        if params and params.get("uploadId"):
            with self.lock:
                self.complete_calls += 1
                self.complete_parts = json["parts"]
                payload = self.complete_payloads.pop(0)
            if isinstance(payload, FakeResponse):
                return payload
            return FakeResponse(payload=payload)
        raise AssertionError(f"未预期的 POST {url} {params}")

    def put(self, url, params=None, data=None, headers=None, timeout=None):
        part = params["partNumber"]
        assert headers.get("X-Upos-Auth") == "AUTH"
        with self.lock:
            self.put_timeouts[part] = timeout
            self.put_attempts[part] = self.put_attempts.get(part, 0) + 1
            if part in self.fail_parts:
                return FakeResponse(status_code=500)
            if part in self.fail_once_parts:
                self.fail_once_parts.discard(part)
                return FakeResponse(status_code=500)
            self.puts[part] = data
            self.put_params[part] = dict(params)
            self.put_headers[part] = dict(headers)
        return FakeResponse(status_code=200)


def _no_dedupe(monkeypatch):
    monkeypatch.setattr(
        upload_mod.biliapi, "find_matching_archives", lambda cookies, **kwargs: []
    )


def _archive_info(monkeypatch, payload):
    monkeypatch.setattr(
        upload_mod.biliapi, "get_archive_info", lambda bvid, cookies: payload
    )


def _run(info, config, log, **kwargs):
    return upload_mod.run_upload(info, "主播A", config, log, **kwargs)


def _noop(msg, level="INFO"):
    return None


def test_build_publish_text_uses_title_format_and_fixed_desc(config, info):
    text = upload_mod.build_publish_text(info, "主播A", config)

    assert text["title"] == EXPECTED_TITLE
    assert text["desc"] == (
        "@主播A\n"
        "本视频由自动化程序录制并上传，目录与笔记内容由 AI 生成，仅供参考。\n"
        "如果看不到目录或笔记，就是被审核吞了。\n"
        "推荐 1.5 倍速观看。\n"
        "本项目已开源到：https://github.com/BreakFree003/BiliRecord"
    )
    assert "https://live.bilibili.com/12345" not in text["desc"]
    assert text["tag"] == "知识"
    assert text["tid"] == 36
    assert text["copyright"] == 2
    assert text["source"] == "https://live.bilibili.com/12345"


def test_build_publish_text_truncates_title_to_80_chars(config, info):
    title = upload_mod.build_publish_text(info, "主" * 100, config)["title"]
    assert len(title) == 80


def test_build_publish_text_room_title_falls_back_to_name(config, info):
    info = dict(info)
    info.pop("room_title")
    title = upload_mod.build_publish_text(info, "主播A", config)["title"]
    assert title == "主播A 主播A 2026-12-13 20:00"


def test_parse_bvid_regex():
    assert upload_mod.parse_bvid("x BV1xx411c7mD y") == BVID
    assert upload_mod.parse_bvid("BV123") is None
    assert upload_mod.parse_bvid(None) is None


def test_run_upload_normal_parts_contiguous_and_filename_from_upos_stem(
    monkeypatch, config, info
):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili()

    result = _run(info, config, _noop, http=fake)

    assert result["bvid"] == BVID
    assert result["avid"] == 1001
    assert result["cid"] == 2002
    assert result["deduped"] is False
    assert result["is_only_self"] is True
    assert result["title"] == EXPECTED_TITLE

    assert sorted(fake.puts) == [1, 2, 3]
    assert b"".join(fake.puts[i] for i in sorted(fake.puts)) == VIDEO_BYTES
    for part, params in fake.put_params.items():
        assert params["chunks"] == 3
        assert params["total"] == len(VIDEO_BYTES)
        assert params["uploadId"] == fake.upload_id
        assert params["start"] == (part - 1) * 4

    assert fake.complete_parts == [
        {"partNumber": 1, "eTag": "etag"},
        {"partNumber": 2, "eTag": "etag"},
        {"partNumber": 3, "eTag": "etag"},
    ]

    body = fake.add_bodies[0]
    assert body["title"] == EXPECTED_TITLE
    assert body["desc"] == upload_mod.DESC_TEMPLATE.format(name="主播A")
    assert body["tag"] == "知识"
    assert body["tid"] == 36
    assert body["copyright"] == 2
    assert body["source"] == "https://live.bilibili.com/12345"
    # 字段集必须和 B 站 Studio 的序列化结果一致：真账号实测少字段或
    # 多 no_disturbance/desc_format_id=9999 都会 21001 参数错误。
    assert body["up_selection_reply"] is False
    assert body["dolby"] == 0
    assert body["lossless_music"] == 0
    assert body["desc_format_id"] == 0
    assert body["charging_pay"] == 0
    assert body["desc_v2"] is None
    assert "no_disturbance" not in body
    assert body["videos"] == [{"title": None, "filename": "video", "desc": ""}]
    assert body["is_only_self"] == 1
    assert body["up_close_danmu"] is False
    assert "up_close_danmaku" not in body


def test_run_upload_single_chunk_and_etag(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili(chunk_size=len(VIDEO_BYTES) + 1)

    result = _run(info, config, _noop, http=fake)

    assert result["bvid"] == BVID
    assert sorted(fake.puts) == [1]
    assert fake.puts[1] == VIDEO_BYTES
    assert fake.complete_parts == [{"partNumber": 1, "eTag": "etag"}]


def test_run_upload_exact_chunk_division(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili(chunk_size=5)

    _run(info, config, _noop, http=fake)

    assert sorted(fake.puts) == [1, 2]
    assert fake.complete_parts == [
        {"partNumber": 1, "eTag": "etag"},
        {"partNumber": 2, "eTag": "etag"},
    ]


def test_run_upload_scales_chunk_timeout_but_not_other_requests(
    monkeypatch, config, info
):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili(chunk_size=10 * 1024 * 1024)

    _run(info, config, _noop, http=fake)

    assert fake.put_timeouts[1] == 120
    assert fake.get_timeouts == [upload_mod.REQUEST_TIMEOUT]
    assert set(fake.post_timeouts) == {upload_mod.REQUEST_TIMEOUT}


def test_run_upload_fetches_room_title_when_info_lacks_it(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    info = dict(info)
    info.pop("room_title")
    fake = FakeBili()

    _run(info, config, _noop, http=fake)

    assert fake.add_bodies[0]["title"] == "主播A 直播间标题 2026-12-13 20:00"


def test_run_upload_deduped_hit_reuses_archive_without_uploading(
    monkeypatch, config, info
):
    monkeypatch.setattr(
        upload_mod.biliapi,
        "find_matching_archives",
        lambda cookies, **kwargs: [{"bvid": BVID, "state": -50}],
    )
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili()

    result = _run(info, config, _noop, http=fake)

    assert result["deduped"] is True
    assert result["bvid"] == BVID
    assert result["avid"] == 1001
    assert result["cid"] == 2002
    assert result["is_only_self"] is True
    assert fake.puts == {}
    assert fake.add_calls == 0


def test_run_upload_dedupes_by_title_and_duration_not_source(
    monkeypatch, config, info
):
    monkeypatch.setattr(
        upload_mod.biliapi,
        "list_archives",
        lambda cookies, pn=1, ps=None: {
            "code": 0,
            "data": {
                "arc_audits": [
                    {
                        "Archive": {
                            "bvid": BVID,
                            "title": EXPECTED_TITLE,
                            "duration": 3600,
                            "state": -50,
                            "source": "https://live.bilibili.com/12345?spm=normalized",
                        }
                    }
                ]
            },
        },
    )
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili()

    result = _run(info, config, _noop, http=fake)

    assert result["deduped"] is True
    assert fake.puts == {}
    assert fake.add_calls == 0


def test_run_upload_deduped_hit_returns_bvid_even_if_archive_info_fails(
    monkeypatch, config, info
):
    monkeypatch.setattr(
        upload_mod.biliapi,
        "find_matching_archives",
        lambda cookies, **kwargs: [{"bvid": BVID, "state": -50}],
    )
    monkeypatch.setattr(
        upload_mod.biliapi,
        "get_archive_info",
        lambda bvid, cookies: (_ for _ in ()).throw(RuntimeError("未就绪")),
    )

    result = _run(info, config, _noop, http=FakeBili())

    assert result["bvid"] == BVID
    assert result["avid"] is None
    assert result["cid"] is None


def test_run_upload_dedupe_ambiguous_raises(monkeypatch, config, info):
    monkeypatch.setattr(
        upload_mod.biliapi,
        "find_matching_archives",
        lambda cookies, **kwargs: [{"bvid": BVID}, {"bvid": "BV1xx411c7mE"}],
    )
    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, http=FakeBili())
    assert excinfo.value.stage == "dedupe"


def test_run_upload_without_duration_is_deterministic_error(monkeypatch, config, info):
    """时长未知时不能「跳过查重直接上传」：重跑无法复现查重键，会重复建稿。"""

    def boom(*args, **kwargs):
        raise AssertionError("时长未知时应直接拒传，不应尝试查重")

    monkeypatch.setattr(upload_mod.biliapi, "find_matching_archives", boom)
    info = dict(info)
    info["duration"] = 0
    fake = FakeBili()

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, http=fake)

    assert excinfo.value.stage == "dedupe"
    assert excinfo.value.retryable is False
    assert "duration_unknown" in str(excinfo.value)
    assert fake.add_calls == 0, "时长未知仍发了投稿请求"
    assert fake.puts == {}, "时长未知仍上传了分片"


def test_run_upload_retries_601_with_long_backoff(monkeypatch, clock, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili(
        add_payloads=[
            {"code": 601, "message": "投稿过快"},
            {"code": 0, "data": {"bvid": BVID}},
        ]
    )

    result = _run(info, config, _noop, http=fake)

    assert result["bvid"] == BVID
    assert fake.add_calls == 2
    assert clock.now >= upload_mod.UPLOAD_FAST_DELAYS[0]


def test_run_upload_chunk_retries_then_succeeds(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili(fail_once_parts=[2])

    _run(info, config, _noop, http=fake)

    assert fake.put_attempts[2] == 2
    assert sorted(fake.puts) == [1, 2, 3]


def test_run_upload_missing_chunk_never_completes(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili(fail_parts=[2])

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, http=fake)

    assert excinfo.value.stage == "chunk"
    assert fake.complete_parts is None


def test_run_upload_401_reloads_cookies_once(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    loads = []

    def fake_load(path):
        loads.append(path)
        return {"SESSDATA": f"s{len(loads)}", "bili_jct": f"j{len(loads)}"}

    monkeypatch.setattr(upload_mod.biliapi, "load_cookies", fake_load)
    fake = FakeBili(get_responses=[FakeResponse(status_code=401)])

    result = _run(info, config, _noop, http=fake)

    assert result["bvid"] == BVID
    assert len(loads) == 2
    assert fake.cookies["SESSDATA"] == "s2"
    assert len(fake.get_timeouts) == 2


def test_run_upload_json_minus_101_reloads_cookies_once(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    loads = []

    def fake_load(path):
        loads.append(path)
        return {"SESSDATA": f"s{len(loads)}", "bili_jct": f"j{len(loads)}"}

    monkeypatch.setattr(upload_mod.biliapi, "load_cookies", fake_load)
    fake = FakeBili(
        add_payloads=[
            {"code": -101, "message": "账号未登录"},
            {"code": 0, "data": {"bvid": BVID}},
        ]
    )

    result = _run(info, config, _noop, http=fake)

    assert result["bvid"] == BVID
    assert len(loads) == 2


def test_run_upload_retries_complete_business_failure(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili(complete_payloads=[{"OK": 0}, {"OK": 1}])

    result = _run(info, config, _noop, http=fake)

    assert result["bvid"] == BVID
    assert fake.complete_calls == 2


@pytest.mark.parametrize(
    ("code", "message"),
    [(21070, "系统升级中"), (-500, "系统繁忙")],
    ids=["21070", "-500"],
)
def test_run_upload_retries_transient_add_business_code(
    monkeypatch, config, info, code, message
):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili(
        add_payloads=[
            {"code": code, "message": message},
            {"code": 0, "data": {"bvid": BVID}},
        ]
    )

    result = _run(info, config, _noop, http=fake)

    assert result["bvid"] == BVID
    assert fake.add_calls == 2


def test_run_upload_does_not_retry_non_json_add_response(monkeypatch, config, info):
    """投稿没有幂等键：200 但响应不是 JSON 时服务端可能已经建稿，不能重试。"""
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    logs = []

    def log(msg, level="INFO"):
        logs.append(msg)

    fake = FakeBili(
        add_payloads=[
            FakeResponse(payload=None, text="<html>bad gateway</html>"),
            {"code": 0, "data": {"bvid": BVID}},
        ]
    )

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, log, http=fake)

    assert fake.add_calls == 1, "不能重投，否则可能出两篇"
    assert "bad gateway" in str(excinfo.value), "异常里要带响应体前缀，方便定位"


def test_run_upload_csrf_masked_in_logs_and_exception(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    logs = []

    def log(msg, level="INFO"):
        logs.append(msg)

    fake = FakeBili(
        add_payloads=[
            FakeResponse(payload=None, text="<html>err</html>"),
            FakeResponse(payload=None, text="<html>err</html>"),
            FakeResponse(payload=None, text="<html>err</html>"),
        ]
    )

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, log, http=fake)

    joined = "\n".join(logs) + "\n" + str(excinfo.value)
    assert "jct" not in joined, "csrf 不能进日志或异常"


def test_run_upload_csrf_masked_in_transport_error(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    logs = []

    def log(msg, level="INFO"):
        logs.append(msg)

    fake = FakeBili()
    real_post = fake.post

    def post_with_leaky_error(url, **kwargs):
        if "/x/vu/web/add/v3" in url:
            raise RuntimeError(f"connection failed: {url}")
        return real_post(url, **kwargs)

    fake.post = post_with_leaky_error

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, log, http=fake)

    assert "jct" not in "\n".join(logs)
    assert "jct" not in str(excinfo.value)


def test_run_upload_returns_bvid_when_archive_info_fails(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    monkeypatch.setattr(
        upload_mod.biliapi,
        "get_archive_info",
        lambda bvid, cookies: (_ for _ in ()).throw(RuntimeError("未就绪")),
    )
    fake = FakeBili(add_payloads=[{"code": 0, "data": {"bvid": BVID}}])

    result = _run(info, config, _noop, http=fake)

    assert result["bvid"] == BVID
    assert result["avid"] is None
    assert result["cid"] is None


def test_run_upload_hard_timeout_from_config(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    config["upload_timeout_seconds"] = -1
    config["upload_slow_seconds"] = 3600

    with pytest.raises(upload_mod.UploadTimeout):
        _run(info, config, _noop, http=FakeBili())


def test_run_upload_slow_notify(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    config["upload_slow_seconds"] = 0
    notes = []

    result = _run(
        info, config, _noop, http=FakeBili(),
        notify=lambda title, body: notes.append((title, body)),
    )

    assert result["bvid"] == BVID
    assert notes and notes[0][0] == "上传较慢"


def test_run_upload_cancel_before_start(config, info):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, cancel=cancel)
    assert excinfo.value.stage == "prepare"


def test_run_upload_cancel_mid_flight(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    cancel = threading.Event()
    fake = FakeBili()
    real_get = fake.get

    def get_then_cancel(*args, **kwargs):
        cancel.set()
        return real_get(*args, **kwargs)

    fake.get = get_then_cancel

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, cancel=cancel, http=fake)

    assert excinfo.value.stage == "init"
    assert fake.puts == {}


@pytest.mark.parametrize(
    "bvid", ["BV123", None], ids=["invalid-regex", "missing"]
)
def test_run_upload_invalid_or_missing_bvid_is_not_retryable(
    monkeypatch, config, info, bvid
):
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili(add_payloads=[{"code": 0, "data": {"bvid": bvid}}])
    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, http=fake)
    assert excinfo.value.stage == "add"
    assert excinfo.value.retryable is False
    assert fake.add_calls == 1
    assert "bvid" in str(excinfo.value)


def test_upload_cover_returns_cdn_url(monkeypatch, config, tmp_path):
    image = tmp_path / "cover.jpg"
    image.write_bytes(b"\xff\xd8\xff\xe0JPEG")
    monkeypatch.setattr(
        upload_mod.biliapi,
        "cover_up",
        lambda path, cookies: {"code": 0, "data": {"url": "http://i0.hdslb.com/x.jpg"}},
    )
    assert upload_mod.upload_cover(image, config, None) == "http://i0.hdslb.com/x.jpg"


def test_upload_cover_failure_returns_empty(monkeypatch, config, tmp_path):
    image = tmp_path / "cover.jpg"
    image.write_bytes(b"jpeg")
    logs = []
    monkeypatch.setattr(
        upload_mod.biliapi,
        "cover_up",
        lambda path, cookies: (_ for _ in ()).throw(RuntimeError("b 站 500")),
    )
    assert upload_mod.upload_cover(image, config, lambda m, level="INFO": logs.append(level)) == ""
    assert logs == ["WARN"]


def test_upload_cover_missing_file_returns_empty(config, tmp_path):
    assert upload_mod.upload_cover(tmp_path / "nope.jpg", config, None) == ""


def test_wait_until_public_flips_private_archive(monkeypatch, config, clock):
    responses = [_archive(state=-50, is_only_self=1), _archive(state=0, is_only_self=0)]
    monkeypatch.setattr(
        upload_mod.biliapi, "get_archive_info", lambda bvid, cookies: responses.pop(0)
    )
    flips = []

    def fake_visibility(bvid, is_only_self, cookies):
        flips.append((bvid, is_only_self))
        return {"code": 0}

    monkeypatch.setattr(upload_mod.biliapi, "set_video_visibility", fake_visibility)

    result = upload_mod.wait_until_public(BVID, config, None)

    assert result["public_flipped"] is True
    assert result["is_only_self"] is False
    assert result["avid"] == 1001
    assert result["cid"] == 2002
    assert flips == [(BVID, False)]
    assert clock.sleeps == []


def test_wait_until_public_flip_not_effective_notifies_and_raises(
    monkeypatch, config, clock
):
    responses = [_archive(state=-50, is_only_self=1), _archive(state=-50, is_only_self=1)]
    monkeypatch.setattr(
        upload_mod.biliapi, "get_archive_info", lambda bvid, cookies: responses.pop(0)
    )
    flips = []
    notes = []

    def fake_visibility(bvid, is_only_self, cookies):
        flips.append((bvid, is_only_self))
        return {"code": 0}

    monkeypatch.setattr(upload_mod.biliapi, "set_video_visibility", fake_visibility)

    with pytest.raises(upload_mod.UploadError) as excinfo:
        upload_mod.wait_until_public(
            BVID, config, None, notify=lambda t, b: notes.append((t, b))
        )

    assert excinfo.value.stage == "wait_public"
    assert flips == [(BVID, False)]
    assert notes and notes[0][0] == "视频仍未公开"
    assert clock.sleeps == []


def test_wait_until_public_flip_attempted_rechecks_without_editing(monkeypatch, config):
    responses = [_archive(state=-50, is_only_self=1)]
    monkeypatch.setattr(
        upload_mod.biliapi, "get_archive_info", lambda bvid, cookies: responses.pop(0)
    )
    flips = []
    monkeypatch.setattr(
        upload_mod.biliapi,
        "set_video_visibility",
        lambda *args: flips.append(args) or {"code": 0},
    )

    with pytest.raises(upload_mod.UploadError) as excinfo:
        upload_mod.wait_until_public(BVID, config, None, flip_attempted=True)

    assert excinfo.value.stage == "wait_public"
    assert excinfo.value.retryable is False
    assert flips == []


def test_wait_until_public_flip_attempted_succeeds_when_now_public(monkeypatch, config):
    _archive_info(monkeypatch, _archive(state=0, is_only_self=0))
    flips = []
    monkeypatch.setattr(
        upload_mod.biliapi,
        "set_video_visibility",
        lambda *args: flips.append(args) or {"code": 0},
    )

    result = upload_mod.wait_until_public(BVID, config, None, flip_attempted=True)

    assert result["public_flipped"] is True
    assert flips == []


def test_wait_until_public_marks_attempt_before_edit(monkeypatch, config):
    responses = [_archive(state=-50, is_only_self=1), _archive(state=0, is_only_self=0)]
    monkeypatch.setattr(
        upload_mod.biliapi, "get_archive_info", lambda bvid, cookies: responses.pop(0)
    )
    events = []
    monkeypatch.setattr(
        upload_mod.biliapi,
        "set_video_visibility",
        lambda *args: events.append("edit") or {"code": 0},
    )

    result = upload_mod.wait_until_public(
        BVID, config, None, on_flip_attempt=lambda: events.append("attempt")
    )

    assert result["public_flipped"] is True
    assert events == ["attempt", "edit"]


def test_wait_until_public_unreturned_flip_attempt_retries_edit(monkeypatch,
                                                                config):
    """上一轮只落了 attempt、没拿到请求返回：本轮要重试，不能直接卡人工。"""
    responses = [_archive(state=-50, is_only_self=1), _archive(state=0, is_only_self=0)]
    monkeypatch.setattr(
        upload_mod.biliapi, "get_archive_info", lambda bvid, cookies: responses.pop(0)
    )
    events = []
    monkeypatch.setattr(
        upload_mod.biliapi, "set_video_visibility",
        lambda *args: events.append("edit") or {"code": 0},
    )

    result = upload_mod.wait_until_public(
        BVID, config, None, flip_attempted=True, flip_returned=False,
        on_flip_attempt=lambda: events.append("attempt"),
        on_flip_returned=lambda: events.append("returned"),
    )

    assert result["public_flipped"] is True
    assert events == ["attempt", "edit", "returned"]


def test_wait_until_public_cancel_before_flip_skips_attempt_mark(monkeypatch,
                                                                 config):
    cancel = threading.Event()
    responses = [_archive(state=-50, is_only_self=1)]
    monkeypatch.setattr(
        upload_mod.biliapi, "get_archive_info",
        lambda bvid, cookies: cancel.set() or responses.pop(0),
    )
    events = []
    monkeypatch.setattr(
        upload_mod.biliapi, "set_video_visibility",
        lambda *args: events.append("edit") or {"code": 0},
    )
    with pytest.raises(upload_mod.UploadError) as excinfo:
        upload_mod.wait_until_public(
            BVID, config, None, cancel=cancel,
            on_flip_attempt=lambda: events.append("attempt"),
        )
    assert excinfo.value.stage == "wait_public"
    assert events == [], "已经取消就不该落 attempt 标记，也不该发 edit"


def test_wait_until_public_flip_recheck_rejected(monkeypatch, config):
    responses = [
        _archive(state=-50, is_only_self=1),
        _archive(state=-2, reject_reason="涉及违规"),
    ]
    monkeypatch.setattr(
        upload_mod.biliapi, "get_archive_info", lambda bvid, cookies: responses.pop(0)
    )
    monkeypatch.setattr(
        upload_mod.biliapi, "set_video_visibility", lambda *args: {"code": 0}
    )

    result = upload_mod.wait_until_public(BVID, config, None)

    assert result["rejected"] is True
    assert result["reason"] == "涉及违规"


def test_wait_until_public_own_private_false_does_not_flip(monkeypatch, config, clock):
    responses = [_archive(state=-50, is_only_self=1), _archive(state=0, is_only_self=0)]
    monkeypatch.setattr(
        upload_mod.biliapi, "get_archive_info", lambda bvid, cookies: responses.pop(0)
    )
    flips = []
    monkeypatch.setattr(
        upload_mod.biliapi,
        "set_video_visibility",
        lambda bvid, is_only_self, cookies: flips.append((bvid, is_only_self)),
    )

    result = upload_mod.wait_until_public(BVID, config, None, own_private=False)

    assert result["public_flipped"] is True
    assert flips == []
    assert clock.now == 30


def test_wait_until_public_401_reloads_once_then_fails(monkeypatch, config, clock):
    loads = []

    def fake_load(path):
        loads.append(path)
        return {"SESSDATA": f"s{len(loads)}", "bili_jct": f"j{len(loads)}"}

    monkeypatch.setattr(upload_mod.biliapi, "load_cookies", fake_load)

    def always_401(bvid, cookies):
        raise HTTPError("https://member.bilibili.com/x", 401, "Unauthorized", {}, None)

    monkeypatch.setattr(upload_mod.biliapi, "get_archive_info", always_401)

    with pytest.raises(upload_mod.UploadError) as excinfo:
        upload_mod.wait_until_public(BVID, config, None)

    assert excinfo.value.stage == "wait_public"
    assert len(loads) == 2
    assert clock.sleeps == []


def test_wait_until_public_401_then_recovers(monkeypatch, config):
    responses = [
        HTTPError("https://member.bilibili.com/x", 401, "Unauthorized", {}, None),
        _archive(state=0, is_only_self=0),
    ]

    def fake_info(bvid, cookies):
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(upload_mod.biliapi, "get_archive_info", fake_info)

    result = upload_mod.wait_until_public(BVID, config, None)

    assert result["public_flipped"] is True


def test_wait_until_public_rejected(monkeypatch, config):
    _archive_info(
        monkeypatch,
        _archive(state=-2, reject_reason="涉及不适宜内容", state_desc="审核退回"),
    )
    result = upload_mod.wait_until_public(BVID, config, None)
    assert result["rejected"] is True
    assert result["reason"] == "涉及不适宜内容"


def test_wait_until_public_transcode_failure_is_rejected(monkeypatch, config):
    _archive_info(monkeypatch, _archive(state=-16, state_desc="转码失败"))
    result = upload_mod.wait_until_public(BVID, config, None)
    assert result["rejected"] is True
    assert result["reason"] == "转码失败"


@pytest.mark.parametrize("via", ["argument", "config"])
def test_wait_until_public_timeout(monkeypatch, config, clock, via):
    _archive_info(monkeypatch, _archive(state=-30, state_desc="审核中"))
    kwargs = {}
    if via == "argument":
        kwargs["timeout"] = 0
    else:
        config["upload_timeout_seconds"] = 0
    with pytest.raises(upload_mod.UploadTimeout) as excinfo:
        upload_mod.wait_until_public(BVID, config, None, **kwargs)
    assert excinfo.value.stage == "wait_public"
    assert clock.sleeps == [], "超时为 0 不该进入轮询等待，配置项也可能被忽略"


def test_wait_until_public_cancel_before_poll(config):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(upload_mod.UploadError) as excinfo:
        upload_mod.wait_until_public(BVID, config, None, cancel=cancel)
    assert excinfo.value.stage == "wait_public"


def test_run_upload_calls_on_created_with_bvid(monkeypatch, config, info):
    """web add 成功立刻回调落 bvid：这段窗口里崩了，下一轮会重投一篇。"""
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili()
    seen = []

    result = _run(info, config, _noop, http=fake, on_created=seen.append)

    assert [item["bvid"] for item in seen] == [BVID]
    assert seen[0]["is_only_self"] is True
    assert seen[0]["deduped"] is False
    assert result["bvid"] == BVID


def test_run_upload_calls_on_created_before_lookup_requests(monkeypatch, config, info):
    """回调必须在补 avid/cid 的查稿请求之前：查稿失败/进程被杀都不该丢 bvid。"""
    _no_dedupe(monkeypatch)
    fake = FakeBili()
    seen = []

    def boom(bvid, cookies):
        raise AssertionError("回调之前就发了查稿请求")

    monkeypatch.setattr(upload_mod, "_archive_ids", boom)
    with pytest.raises(AssertionError):
        _run(info, config, _noop, http=fake, on_created=seen.append)

    assert [item["bvid"] for item in seen] == [BVID]


def test_run_upload_dedupe_hit_calls_on_created_too(monkeypatch, config, info):
    monkeypatch.setattr(
        upload_mod.biliapi,
        "find_matching_archives",
        lambda cookies, **kwargs: [{"bvid": BVID, "state": -50}],
    )
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    seen = []

    _run(info, config, _noop, http=FakeBili(), on_created=seen.append)

    assert [item["bvid"] for item in seen] == [BVID]
    assert seen[0]["deduped"] is True


def test_web_add_does_not_retry_deterministic_business_code(monkeypatch, config, info):
    """21001 参数错误重发三次还是 21001，只该发一次并把 body 带出来。"""
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili(add_payloads=[{"code": 21001, "message": "参数错误",
                                   "data": {"field": "videos"}}])

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, http=fake)

    assert fake.add_calls == 1, f"确定性业务码重试了 {fake.add_calls} 次"
    assert excinfo.value.retryable is False
    assert "21001" in str(excinfo.value)
    assert "videos" in str(excinfo.value), "错误里没带响应体，无从判断差哪个字段"




def test_http_403_carries_body_and_is_marked_non_retryable(monkeypatch, config, info):
    """4xx 的 body 要带出来；403/412 是风控，标成不可重试。"""
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili()
    fake.get = lambda url, params=None, headers=None, timeout=None: FakeResponse(
        status_code=403, payload={"code": -412, "message": "拒绝访问"},
        text='{"code":-412,"message":"拒绝访问"}')

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, http=fake)

    assert excinfo.value.retryable is False
    message = str(excinfo.value)
    assert "403" in message and "-412" in message


@pytest.mark.parametrize("code", [-412, -352])
def test_web_add_http_200_risk_control_code_is_not_retryable(
    monkeypatch, config, info, code
):
    """B 站可能用 HTTP 200 + 风控业务码拒绝（现有用例只覆盖 HTTP 403 路径）。

    风控码换一份同样的 payload 再发还是被拒，必须只发一次并转人工，
    否则扫描器每轮从 preupload 起重传整片。
    """
    _no_dedupe(monkeypatch)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    payload = {"code": code, "message": "风控拒绝", "data": {"field": "videos"}}
    fake = FakeBili(add_payloads=[dict(payload) for _ in range(3)])

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, http=fake)

    assert fake.add_calls == 1, f"风控业务码 {code} 重试了 {fake.add_calls} 次"
    assert excinfo.value.retryable is False
    message = str(excinfo.value)
    assert str(code) in message and "风控拒绝" in message, message




def test_build_publish_text_bad_title_format_is_not_retryable(config, info):
    """占位符写错是本地确定性错误：不能让 workflow 兜成可重试、每轮重传整片。"""
    bad = dict(config)
    bad["title_format"] = "{name} {no_such_placeholder}"

    with pytest.raises(upload_mod.UploadError) as excinfo:
        upload_mod.build_publish_text(info, "主播A", bad)

    assert excinfo.value.retryable is False
    assert "title_format" in str(excinfo.value)


def test_build_publish_text_bad_started_is_not_retryable(config, info):
    bad = dict(info)
    bad["started"] = "不是时间"
    with pytest.raises(upload_mod.UploadError) as excinfo:
        upload_mod.build_publish_text(bad, "主播A", config)
    assert excinfo.value.retryable is False
    assert "started" in str(excinfo.value)


def test_run_upload_bad_title_format_stops_before_any_upload(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    bad = dict(config)
    bad["title_format"] = "{name} {typo}"
    fake = FakeBili()

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, bad, _noop, http=fake)

    assert excinfo.value.retryable is False
    assert fake.add_calls == 0
    assert fake.puts == {}


def test_preupload_missing_fields_is_not_retryable(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    fake = FakeBili(get_responses=[FakeResponse(payload={"OK": 0})])

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, http=fake)

    assert excinfo.value.stage == "preupload"
    assert excinfo.value.retryable is False
    assert fake.add_calls == 0


def test_init_missing_upload_id_is_not_retryable(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    fake = FakeBili(init_payload={"OK": 0})

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, http=fake)

    assert excinfo.value.stage == "init"
    assert excinfo.value.retryable is False
    assert fake.add_calls == 0


def test_complete_merge_failure_is_not_retryable(monkeypatch, config, info):
    _no_dedupe(monkeypatch)
    fake = FakeBili(complete_payloads=[{"OK": 0} for _ in range(3)])

    with pytest.raises(upload_mod.UploadError) as excinfo:
        _run(info, config, _noop, http=fake)

    assert excinfo.value.stage == "complete"
    assert excinfo.value.retryable is False
    assert fake.add_calls == 0


def test_run_upload_excludes_superseded_bvids_from_dedupe(monkeypatch, config, info):
    captured = {}

    def fake_find(cookies, **kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(upload_mod.biliapi, "find_matching_archives", fake_find)
    _archive_info(monkeypatch, _archive(state=-50, is_only_self=1))
    fake = FakeBili()
    result = _run({**info, "exclude_bvids": ["BV1old"]}, config, _noop, http=fake)
    assert captured["exclude_bvids"] == ["BV1old"]
    assert result["deduped"] is False
    assert fake.add_calls == 1
