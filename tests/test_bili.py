import threading
import time
import types

import pytest
import requests

from bilirec import bili


def test_bili_domain():
    assert bili._bili_domain("bilibili.com")
    assert bili._bili_domain(".bilibili.com")
    assert bili._bili_domain("api.bilibili.com")
    assert not bili._bili_domain("bilibili.com.evil.com")
    assert not bili._bili_domain("bilili.com")
    assert not bili._bili_domain("")


def test_httponly_sessdata_is_loaded(tmp_path):
    path = tmp_path / "cookies.txt"
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        "\n"
        "#HttpOnly_.bilibili.com\tTRUE\t/\tFALSE\t1893456000\tSESSDATA\tsecret-value\n"
        ".bilibili.com\tTRUE\t/\tFALSE\t1893456000\tbuvid3\tbuvid-value\n"
        "example.com\tTRUE\t/\tFALSE\t1893456000\ttracker\tnope\n"
        "# comment line\n"
        "broken line without tabs\n",
        encoding="utf-8",
    )
    s = requests.Session()
    bili._load_cookies(s, str(path))
    jar = {c.name: c.value for c in s.cookies}
    assert jar.get("SESSDATA") == "secret-value"
    assert jar.get("buvid3") == "buvid-value"
    assert "tracker" not in jar


def test_session_with_sessdata_only(monkeypatch):
    # session() 会去取 buvid，这里不该联网
    monkeypatch.setattr(bili, "refresh_buvid", lambda s: None)
    s = bili.session(None, "abc")
    jar = {c.name: c.value for c in s.cookies}
    assert jar.get("SESSDATA") == "abc"


def test_pick_flv_url_prefers_avc_and_skips_mcdn():
    info = {"stream": [
        {"format": [{"format_name": "flv", "codec": [
            {"codec_name": "hevc", "base_url": "/hevc.flv", "url_info": [
                {"host": "https://ec.example.com", "extra": "?a=1"}]},
            {"codec_name": "avc", "base_url": "/avc.flv", "url_info": [
                {"host": "https://mcdn.example.com", "extra": "?b=2"},
                {"host": "https://ec2.example.com", "extra": "?b=2"}]},
        ]}]},
    ]}
    assert bili._pick_flv_url(info) == "https://ec2.example.com/avc.flv?b=2"


def test_pick_flv_url_returns_none_without_flv():
    assert bili._pick_flv_url({"stream": [
        {"format": [{"format_name": "ts", "codec": []}]}]}) is None


def test_room_session_reuses_one_object(monkeypatch):
    monkeypatch.setattr(bili, "refresh_buvid", lambda s: None)
    bili.reset_shared_session()
    try:
        a = bili.shared_session(None, "abc", room_id=10001)
        b = bili.shared_session(None, "abc", room_id=10001)
        assert a is b
    finally:
        bili.reset_shared_session()


def test_parse_flv_candidates_keeps_all_hosts_and_orders():
    info = {"stream": [
        {"format": [{"format_name": "flv", "codec": [
            {"codec_name": "hevc", "base_url": "/hevc.flv", "url_info": [
                {"host": "https://ec.example.com", "extra": "?qn=250&expires=100"}]},
            {"codec_name": "avc", "base_url": "/avc.flv", "url_info": [
                {"host": "https://mcdn.example.com", "extra": "?qn=400&expires=200"},
                {"host": "https://ec2.example.com", "extra": "?qn=400&expires=200"},
                {"host": "https://ec2.example.com", "extra": "?qn=400&expires=200"},
                {"host": "https://ec3.example.com", "extra": "?qn=400&expires=200"}]},
        ]}]},
    ]}
    rows = bili.parse_flv_candidates(info)
    assert [row["host"] for row in rows] == [
        "ec2.example.com", "ec3.example.com", "mcdn.example.com", "ec.example.com"]
    assert rows[0]["qn"] == 400
    assert rows[0]["expires"] == 200
    assert isinstance(rows[0]["url"], str)
    assert bili._pick_flv_url(info) == rows[0]["url"]


def test_play_url_candidates_falls_back_to_v1_with_requested_qn(monkeypatch):
    calls = []

    def fake_get(s, url, params=None, what="", **kwargs):
        calls.append((url, dict(params or {})))
        if url == bili.PLAY_URL_V2:
            return {"code": -400}
        return {"code": 0, "data": {"durl": [
            {"url": "https://cdn.example.com/live.flv?qn=250&expires=123"}]}}

    monkeypatch.setattr(bili, "_get_json", fake_get)
    rows = bili.play_url_candidates(None, 9999, qn=400)
    assert rows[0]["url"].endswith("qn=250&expires=123")
    assert rows[0]["qn"] == 250
    assert rows[0]["expires"] == 123
    v1 = [params for url, params in calls if url == bili.PLAY_URL]
    assert v1 and v1[0]["qn"] == 400, "v1 兜底必须透传请求的 qn"


def test_room_and_live_status_share_the_timeout_parameter(monkeypatch):
    """两个函数都打 Room/get_info，都带 timeout 形参。

    之前只给 live_status 加形参、room 里跟着写 timeout=timeout，room 直接
    NameError，worker 一开录就崩。
    """
    from bilirec import bili

    seen = []

    def fake_json(s, url, params=None, timeout=10, what=""):
        seen.append((url, timeout))
        if url == bili.ROOM_URL:
            return {"code": 0, "data": {"room_id": 10001, "live_status": 1,
                                        "title": "t", "uid": 1}}
        return {"code": 0, "data": {"info": {"uname": "主播"}}}

    monkeypatch.setattr(bili, "_get_json", fake_json)
    info = bili.room(object(), 10001, timeout=4)
    assert info["live"] is True and info["anchor"] == "主播"
    assert bili.live_status(object(), 10001, timeout=3) is True
    # room 的两次请求（主查询 + 补主播名），live_status 一次；anchor 也要用同一个超时
    assert [t for _, t in seen] == [4, 4, 3], seen


def test_live_status_missing_or_invalid_field_is_unknown(monkeypatch):
    """HTTP 200、code 0 但缺字段/类型不对不算未开播，必须按查询失败抛错。"""
    payloads = [
        {"code": 0},
        {"code": 0, "data": {}},
        {"code": 0, "data": None},
        {"code": 0, "data": []},
        {"code": 0, "data": {"live_status": None}},
        {"code": 0, "data": {"live_status": "1"}},
        {"code": 0, "data": {"live_status": True}},
        {"code": 0, "data": {"live_status": 1.0}},
        {"code": 0, "data": {"live_status": 0.0}},
    ]
    for payload in payloads:
        monkeypatch.setattr(bili, "_get_json", lambda *a, _p=payload, **k: _p)
        with pytest.raises(bili.BiliError):
            bili.live_status(object(), 10001)


def test_live_status_accepts_only_explicit_zero_or_one(monkeypatch):
    for raw, expected in ((0, False), (1, True)):
        monkeypatch.setattr(
            bili, "_get_json",
            lambda *a, _raw=raw, **k: {"code": 0,
                                       "data": {"live_status": _raw}})
        assert bili.live_status(object(), 10001) is expected


class _Resp:
    def __init__(self, status, payload, text="", ctype="application/json"):
        self.status_code = status
        self._payload = payload
        self.headers = {"Content-Type": ctype}
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def test_live_status_http_error_and_timeout_are_unknown(monkeypatch):
    class Session:
        def __init__(self, action):
            self.action = action

        def get(self, *a, **k):
            if isinstance(self.action, Exception):
                raise self.action
            return self.action

    with pytest.raises(bili.BiliError) as info:
        bili.live_status(Session(requests.Timeout("timed out")), 10001)
    assert "请求失败" in str(info.value)
    with pytest.raises(bili.BiliError) as info:
        bili.live_status(Session(_Resp(503, {"code": -500}, "busy")), 10001)
    assert info.value.status == 503
    with pytest.raises(bili.BiliError) as info:
        bili.live_status(
            Session(_Resp(200, {"code": -400, "message": "bad"})), 10001)
    assert info.value.code == -400


def test_room_sessions_have_independent_locks(monkeypatch):
    """不同房间用各自的 Session 和锁：一个房间等锁/慢请求不阻塞另一个房间。"""
    import threading

    bili.reset_shared_session()
    monkeypatch.setattr(bili, "refresh_buvid", lambda s: None)
    try:
        a = bili.shared_session(None, None, room_id=10001)
        b = bili.shared_session(None, None, room_id=8888)
        assert a is not b
        assert a is bili.shared_session(None, None, room_id=10001)
        assert a._bilirec_lock is not b._bilirec_lock
        b.get = lambda *args, **kwargs: _Resp(200, {"code": 0, "data": {}})

        held = threading.Event()
        release = threading.Event()

        def hold_a():
            with a._bilirec_lock:
                held.set()
                release.wait(2.0)

        holder = threading.Thread(target=hold_a, daemon=True)
        holder.start()
        assert held.wait(1.0)
        try:
            started = time.monotonic()
            assert bili._get_json(b, bili.ROOM_URL, timeout=0.5)["code"] == 0
            assert time.monotonic() - started < 0.3, "房间 B 被房间 A 的锁堵住了"
            started = time.monotonic()
            with pytest.raises(bili.BiliError) as info:
                bili._get_json(a, bili.ROOM_URL, timeout=0.1)
            assert time.monotonic() - started < 0.5
            assert "等请求锁超时" in str(info.value)
        finally:
            release.set()
            holder.join(1.0)
    finally:
        bili.reset_shared_session()


def test_get_json_session_lock_wait_is_bounded_by_timeout():
    """同一 session 请求锁：等锁时间也算进本次请求超时，不能等完再打满。"""
    import threading

    held = threading.Event()
    release = threading.Event()

    def hold_lock():
        with bili._FALLBACK_SESSION_LOCK:
            held.set()
            release.wait(2.0)

    holder = threading.Thread(target=hold_lock, daemon=True)
    holder.start()
    assert held.wait(1.0)
    try:
        class Session:
            def get(self, *a, **k):
                raise AssertionError("等锁已经超时，不该再发请求")

        started = time.monotonic()
        with pytest.raises(bili.BiliError) as info:
            bili._get_json(Session(), bili.ROOM_URL, timeout=0.15)
        assert time.monotonic() - started < 0.6
        assert "等请求锁超时" in str(info.value)
    finally:
        release.set()
        holder.join(1.0)


def test_play_url_candidates_passes_timeout_to_v2_and_v1(monkeypatch):
    seen = []

    def fake_json(s, url, params=None, timeout=10, what=""):
        seen.append(timeout)
        if url == bili.PLAY_URL_V2:
            return {"code": -400}
        return {"code": 0, "data": {"durl": [
            {"url": "https://cdn.example.com/live.flv?qn=250"}]}}

    monkeypatch.setattr(bili, "_get_json", fake_json)
    bili.play_url_candidates(object(), 9999, qn=400, timeout=3)
    assert seen == [3, 3], seen


def test_wbi_cache_is_per_session(monkeypatch):
    nav = {"code": 0, "data": {"wbi_img": {
        "img_url": "https://i0.hdslb.com/bfs/wbi/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.png",
        "sub_url": "https://i0.hdslb.com/bfs/wbi/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.png",
    }}}
    calls = []

    def fake_get_json(s, url, **kwargs):
        calls.append(id(s))
        return nav

    monkeypatch.setattr(bili, "_get_json", fake_get_json)
    a = types.SimpleNamespace()
    b = types.SimpleNamespace()
    mixin_a = bili._mixin(a)
    assert calls == [id(a)]
    mixin_b = bili._mixin(b)
    assert calls == [id(a), id(b)]
    assert bili._mixin(b) == mixin_b and len(calls) == 2

    bili._invalidate_wbi(a)
    assert bili._mixin(a) == mixin_a and len(calls) == 3
    assert bili._mixin(b) == mixin_b and len(calls) == 3, "A 房间风控清空了 B 房间的 WBI 缓存"


def test_wbi_invalidation_discards_inflight_nav(monkeypatch):
    nav = {"code": 0, "data": {"wbi_img": {
        "img_url": "https://i0.hdslb.com/bfs/wbi/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.png",
        "sub_url": "https://i0.hdslb.com/bfs/wbi/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.png",
    }}}
    a = types.SimpleNamespace()
    started = threading.Event()
    release = threading.Event()

    def fake_get_json(s, url, **kwargs):
        started.set()
        release.wait(1.0)
        return nav

    monkeypatch.setattr(bili, "_get_json", fake_get_json)
    worker = threading.Thread(target=lambda: bili._mixin(a))
    worker.start()
    assert started.wait(1.0)
    bili._invalidate_wbi(a)
    release.set()
    worker.join(1.0)
    assert getattr(a, "_bilirec_wbi", None) is None, "旧 NAV 结果在清空后写回了缓存"


def test_session_replaces_browser_buvid_without_duplicates(tmp_path, monkeypatch):
    path = tmp_path / "cookies.txt"
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        ".bilibili.com\tTRUE\t/\tFALSE\t1893456000\tSESSDATA\tsecret\n"
        ".bilibili.com\tTRUE\t/\tFALSE\t1893456000\tbuvid3\told3\n"
        ".bilibili.com\tTRUE\t/\tFALSE\t1893456000\tbuvid4\told4\n",
        encoding="utf-8",
    )

    def fake_get_json(s, url, **kwargs):
        assert url == bili.SPI_URL
        return {"code": 0, "data": {"b_3": "new3", "b_4": "new4"}}

    monkeypatch.setattr(bili, "_get_json", fake_get_json)
    s = bili.session(str(path))
    prepared = s.prepare_request(
        requests.Request("GET", "https://api.bilibili.com/x/player"))
    cookie = prepared.headers.get("Cookie", "")
    assert "SESSDATA=secret" in cookie
    assert cookie.count("buvid3=") == 1 and "buvid3=new3" in cookie
    assert cookie.count("buvid4=") == 1 and "buvid4=new4" in cookie
    assert "old3" not in cookie and "old4" not in cookie


def _playinfo_formats(*formats):
    return {"code": 0, "data": {"playurl_info": {"playurl": {"stream": [
        {"protocol_name": "http_hls" if "flv" not in formats else "http_stream",
         "format": [{"format_name": name} for name in formats]}]}}}}


def test_flv_available_distinguishes_hls_only_from_flv(monkeypatch):
    """报 live 但接口只给 HLS（舰长/大航海）→ False；有 FLV → True。"""
    calls = []

    def fake_get(s, url, params=None, **kwargs):
        calls.append(params["qn"])
        if params["qn"] == 400:
            return _playinfo_formats("ts", "fmp4")
        return _playinfo_formats("flv")

    monkeypatch.setattr(bili, "_get_json", fake_get)
    assert bili.flv_available(object(), 10001) is True
    assert calls == [400, 250], "400 没 FLV 时继续查低档位，250 有就停，不能直接判死"

    calls.clear()

    def only_hls(s, url, params=None, **kwargs):
        calls.append(params["qn"])
        return _playinfo_formats("ts", "fmp4")

    monkeypatch.setattr(bili, "_get_json", only_hls)
    assert bili.flv_available(object(), 10001) is False
    assert calls == [400, 250, 10000]


def test_flv_available_unknown_on_api_failure(monkeypatch):
    """接口异常/失败码不能判成无 FLV，否则源站抽风会被误当作下播。"""
    monkeypatch.setattr(
        bili, "_get_json",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("timeout")))
    assert bili.flv_available(object(), 10001) is None
    monkeypatch.setattr(bili, "_get_json", lambda *a, **k: {"code": -400})
    assert bili.flv_available(object(), 10001) is None


def test_live_state_returns_live_and_start_time(monkeypatch):
    calls = []

    def fake_json(s, url, params=None, timeout=10, what=""):
        calls.append((url, dict(params or {}), timeout))
        return {"code": 0, "data": {"live_status": 1, "live_time": 1700000000}}

    monkeypatch.setattr(bili, "_get_json", fake_json)
    state = bili.live_state(object(), 10001, timeout=6)
    assert state == {"live": True, "live_time": 1700000000}
    assert calls == [(bili.ROOM_URL, {"room_id": 10001}, 6)]


def test_live_state_offline_has_no_live_time(monkeypatch):
    for raw in (0, "0000-00-00 00:00:00"):
        monkeypatch.setattr(
            bili, "_get_json",
            lambda *a, _r=raw, **k: {"code": 0,
                                     "data": {"live_status": 0, "live_time": _r}})
        assert bili.live_state(object(), 10001) == {"live": False, "live_time": None}


def test_live_state_parses_real_datetime_string(monkeypatch):
    for raw, expected in (
        ("2026-11-14 10:25:51", 1794623151),
        ("2026-11-14T10:25:51", 1794623151),
    ):
        monkeypatch.setattr(
            bili, "_get_json",
            lambda *a, _r=raw, **k: {"code": 0,
                                     "data": {"live_status": 1, "live_time": _r}})
        assert bili.live_state(object(), 10001) == {
            "live": True, "live_time": expected}


def test_live_state_keeps_live_when_live_time_missing_or_invalid(monkeypatch):
    for data in (
        {"live_status": 1},
        {"live_status": 1, "live_time": None},
        {"live_status": 1, "live_time": "1700000000"},
        {"live_status": 1, "live_time": "2026-13-40 99:99:99"},
        {"live_status": 1, "live_time": 1700000000.0},
        {"live_status": 1, "live_time": True},
        {"live_status": 1, "live_time": -1},
    ):
        monkeypatch.setattr(bili, "_get_json",
                            lambda *a, _d=data, **k: {"code": 0, "data": _d})
        assert bili.live_state(object(), 10001) == {
            "live": True, "live_time": None}


def test_live_state_rejects_invalid_live_status(monkeypatch):
    for payload in (
        {"code": -400, "message": "bad"},
        {"code": 0, "data": None},
        {"code": 0, "data": {"live_status": 2}},
        {"code": 0, "data": {"live_status": True, "live_time": 1700000000}},
        {"code": 0, "data": {"live_status": "1"}},
    ):
        monkeypatch.setattr(bili, "_get_json",
                            lambda *a, _p=payload, **k: _p)
        with pytest.raises(bili.BiliError):
            bili.live_state(object(), 10001)


def test_live_status_returns_bool_and_ignores_live_time(monkeypatch):
    payload = {"code": 0, "data": {"live_status": 1, "live_time": 1700000000}}
    monkeypatch.setattr(bili, "_get_json", lambda *a, **k: payload)
    assert bili.live_status(object(), 10001) is True
    payload = {"code": 0, "data": {"live_status": 0, "live_time": "bad"}}
    monkeypatch.setattr(bili, "_get_json", lambda *a, **k: payload)
    assert bili.live_status(object(), 10001) is False
