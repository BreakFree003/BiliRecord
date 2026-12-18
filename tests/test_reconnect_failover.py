"""断流换地址：候选池轮换、刷新契约、总预算与空档结构化日志。"""

import time

import pytest
from test_native_room_lifecycle import (
    EncoderFactory,
    FakeContainer,
    FakeTime,
    FlakyContainer,
)

from bilirec import bili
from bilirec import native_room as nr
from bilirec.native_room import (
    OPEN_TIMEOUT_SECONDS,
    READ_TIMEOUT_SECONDS,
    URL_CANDIDATE_EXPIRY_MARGIN_SECONDS,
    URL_REFRESH_BUDGET_SECONDS,
    URL_REFRESH_MIN_INTERVAL,
    NativeRoom,
)


def _room(tmp_path, url=None):
    out = str(tmp_path / "测试主播_10001_2026-12-16T10_00_00.flv")
    room = NativeRoom(10001, out, remark="测试主播", url=url)
    room._part = out + ".part"
    return room


def _candidate(url, expires=0, qn=400):
    host = url.split("/")[2] if "://" in url else url
    return {"url": url, "host": host, "expires": expires, "qn": qn}


def _clock(monkeypatch):
    fake = FakeTime(start=1000.0)
    monkeypatch.setattr(nr, "time", fake)
    return fake


def _stub_bili(monkeypatch, candidates_fn, room_fn=None):
    calls = {"room": [], "play": []}
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())

    def fake_room(session, room, timeout=10):
        calls["room"].append((room, timeout))
        if room_fn is not None:
            return room_fn(room, timeout)
        return {"room_id": 8888}

    def fake_play(session, room_id, qn=10000, fresh=False, timeout=10):
        calls["play"].append({"room_id": room_id, "qn": qn, "fresh": fresh,
                              "timeout": timeout})
        return candidates_fn(room_id, qn, fresh, timeout)

    monkeypatch.setattr(bili, "room", fake_room)
    monkeypatch.setattr(bili, "play_url_candidates", fake_play)
    return calls


def _silent_peer():
    """本地假候选：接受 TCP 和请求后永不回包。"""
    import socket
    import threading

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    accepted = threading.Event()
    release = threading.Event()

    def serve():
        try:
            conn, _ = server.accept()
        except OSError:
            return
        try:
            conn.recv(4096)
            accepted.set()
            release.wait(3.0)
        finally:
            conn.close()

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    return server, port, accepted, release, worker


def _source_room(tmp_path, monkeypatch, clock, stub_offline=True):
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    monkeypatch.setattr(nr, "NativeEncoder", EncoderFactory())
    room = _room(tmp_path)
    room._started = clock.t
    room._started_wall = clock.t
    room._pause = lambda seconds: clock.advance(seconds)
    if stub_offline:
        monkeypatch.setattr(room, "_offline_confirmed", lambda: False)
    return room


def test_failed_candidate_rotates_without_repeating_host_or_refreshing(tmp_path,
                                                                     monkeypatch):
    clock = _clock(monkeypatch)
    room = _room(tmp_path)
    pool = [_candidate(f"http://{h}/live.flv")
            for h in ("a", "b", "c")]
    calls = _stub_bili(
        monkeypatch,
        lambda room_id, qn, fresh, timeout: pool if not fresh else [],
    )
    room._url()
    assert room.url == "http://a/live.flv"
    room._note_disconnect("源断开")
    assert room.url == "http://b/live.flv"
    assert room._reconnects == 1
    assert len(calls["play"]) == 1, "候选池里还有没试过的地址时不该刷新接口"
    room._note_disconnect("打开源失败")
    assert room.url == "http://c/live.flv"
    assert room._reconnects == 2
    assert len(calls["play"]) == 1, "同池失败 host 不应重复尝试或触发刷新"
    room._close_outage()
    assert len(room._outages) == 1, "同一轮断流只记一条 outage"
    assert clock.t == 1000.0


def test_three_unresponsive_candidates_fit_the_budget():
    """三个候选各卡住 open 超时，加两次重试间隔，总耗时不超过 12 秒。"""
    assert OPEN_TIMEOUT_SECONDS <= 3.0
    assert 3 * OPEN_TIMEOUT_SECONDS + 2 * 1.0 <= 12.0
    assert READ_TIMEOUT_SECONDS <= 8.0


def test_open_timeout_bounds_a_silent_peer(monkeypatch):
    """本地假候选接受 TCP 却永不回 HTTP：_open 必须按 OPEN_TIMEOUT 失败。"""
    import socket
    import threading
    import time as real_time

    import av

    for key in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(key, raising=False)
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    release = threading.Event()
    accepted = threading.Event()

    def serve():
        try:
            conn, _ = server.accept()
        except OSError:
            return
        try:
            conn.recv(4096)
            accepted.set()
            release.wait(2.0)
        finally:
            conn.close()

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    monkeypatch.setattr(nr, "OPEN_TIMEOUT_SECONDS", 0.25)
    monkeypatch.setattr(nr, "READ_TIMEOUT_SECONDS", 0.25)
    room = NativeRoom(10001, "/tmp/x.flv")
    started = real_time.monotonic()
    try:
        with pytest.raises(av.error.ExitError):
            room._open(f"http://127.0.0.1:{port}/live.flv")
        elapsed = real_time.monotonic() - started
    finally:
        release.set()
        server.close()
        worker.join(1.0)
    assert accepted.wait(1.0), "没有连到本地假候选"
    assert elapsed < 1.5, f"沉默候选把开流拖了 {elapsed:.2f} 秒"


def test_two_rooms_open_concurrently_without_global_open_lock(monkeypatch):
    """两个房间同时开流，各自按自己的超时失败，不串行叠成两倍等待。"""
    import threading
    import time as real_time

    import av

    for key in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(key, raising=False)
    peers = [_silent_peer(), _silent_peer()]
    monkeypatch.setattr(nr, "OPEN_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(nr, "READ_TIMEOUT_SECONDS", 0.5)
    errors = []

    def open_one(port):
        room = NativeRoom(10001, "/tmp/x.flv")
        try:
            room._open(f"http://127.0.0.1:{port}/live.flv")
        except av.error.ExitError as e:
            errors.append(e)

    workers = [threading.Thread(target=open_one, args=(peer[1],))
               for peer in peers]
    started = real_time.monotonic()
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(2.0)
        elapsed = real_time.monotonic() - started
    finally:
        for peer in peers:
            peer[3].set()
            peer[0].close()
            peer[4].join(1.0)
    assert len(errors) == 2
    assert all(peer[2].wait(1.0) for peer in peers)
    assert elapsed < 0.85, f"两个房间的开流被串行化了：{elapsed:.2f}s"


def test_candidate_expiry_skips_expired_and_treats_zero_as_unknown():
    room = NativeRoom(10001, "/tmp/x.flv")
    now = 1000.0
    assert not room._candidate_expired({"expires": 0}, now=now)
    assert not room._candidate_expired({"expires": None}, now=now)
    assert not room._candidate_expired(
        {"expires": now + URL_CANDIDATE_EXPIRY_MARGIN_SECONDS + 1}, now=now)
    assert room._candidate_expired(
        {"expires": now + URL_CANDIDATE_EXPIRY_MARGIN_SECONDS}, now=now)
    assert room._candidate_expired({"expires": now - 1}, now=now)
    assert URL_CANDIDATE_EXPIRY_MARGIN_SECONDS > 0


def test_expired_cached_candidates_trigger_a_fresh_fetch(tmp_path, monkeypatch):
    clock = _clock(monkeypatch)
    room = _room(tmp_path)
    calls = []

    def fake(room_id, qn, fresh, timeout):
        calls.append(fresh)
        if fresh:
            return [_candidate("http://fresh/live.flv", expires=0)]
        return [_candidate("http://stale/live.flv", expires=clock.t + 1)]

    _stub_bili(monkeypatch, fake)
    assert room._url() == "http://fresh/live.flv"
    assert calls == [False, True], "缓存候选全过期时应绕过缓存刷新一次"
    assert [c["url"] for c in room._candidates] == ["http://fresh/live.flv"]


def test_refresh_failure_keeps_old_pool_and_obeys_min_interval(tmp_path,
                                                               monkeypatch):
    clock = _clock(monkeypatch)
    room = _room(tmp_path)
    pool = [_candidate("http://a/live.flv"), _candidate("http://b/live.flv")]
    calls = {"fresh": 0}

    def fake(room_id, qn, fresh, timeout):
        if fresh:
            calls["fresh"] += 1
            raise RuntimeError("接口挂了")
        return pool

    _stub_bili(monkeypatch, fake)
    room._url()
    assert room._candidates == pool
    room._last_refresh_attempt = 0.0
    room._candidate_index = 0
    room.url = pool[0]["url"]
    room._failed_candidates = {pool[0]["url"], pool[1]["url"]}
    assert room._advance_candidate() is True
    first_refresh_calls = calls["fresh"]
    assert first_refresh_calls >= 1, "三档 qn 都在预算内尝试过"
    assert room._candidates == pool, "刷新失败必须保留上一轮候选"
    assert room.url == pool[1]["url"], "没有新候选时回退旧池继续试"

    room._failed_candidates = {pool[0]["url"], pool[1]["url"]}
    assert room._advance_candidate() is True
    assert calls["fresh"] == first_refresh_calls, (
        f"{URL_REFRESH_MIN_INTERVAL} 秒内不能重复刷新")
    assert room.url == pool[0]["url"]

    clock.advance(URL_REFRESH_MIN_INTERVAL + 0.1)
    room._failed_candidates = {pool[0]["url"], pool[1]["url"]}
    assert room._advance_candidate() is True
    assert calls["fresh"] > first_refresh_calls, "超过最小间隔后应允许再刷新"
    assert room._candidates == pool


def test_multi_candidate_pool_waits_to_refresh_instead_of_retrying_failed_hosts(
        tmp_path, monkeypatch):
    """两个候选都失败且刷新间隔未到：等间隔后刷新，不重复打 A/B。"""
    clock = _clock(monkeypatch)
    room = _room(tmp_path)
    pool = [_candidate("http://a/live.flv"), _candidate("http://b/live.flv")]
    calls = []

    def fake(room_id, qn, fresh, timeout):
        calls.append(fresh)
        if fresh:
            return [_candidate("http://c/live.flv")]
        return pool

    _stub_bili(monkeypatch, fake)
    waits = []
    room._pause = lambda seconds: (waits.append(seconds), clock.advance(seconds))
    room._url()
    room._advance_candidate()
    assert room.url == "http://b/live.flv"
    assert calls == [False]
    room._advance_candidate()
    assert calls == [False, True], "候选耗尽后应刷新，不应直接重试已失败的 A/B"
    assert sum(waits) >= URL_REFRESH_MIN_INTERVAL - 0.01, waits
    assert room.url == "http://c/live.flv"
    assert [c["url"] for c in room._candidates] == ["http://c/live.flv"]


def test_refresh_wait_plus_slow_refresh_stays_within_budget(tmp_path,
                                                              monkeypatch):
    """刷新间隔等待加刷新本身不能叠到约 10 秒；等完只给剩余预算。"""
    clock = _clock(monkeypatch)
    room = _room(tmp_path)
    pool = [_candidate("http://a/live.flv"), _candidate("http://b/live.flv")]
    fresh_timeouts = []

    def fake(room_id, qn, fresh, timeout):
        if not fresh:
            return pool
        fresh_timeouts.append(timeout)
        clock.advance(timeout)
        raise RuntimeError("慢接口")

    _stub_bili(monkeypatch, fake)
    room._url()
    room._last_refresh_attempt = clock.t
    room._candidate_index = 0
    room.url = pool[0]["url"]
    room._failed_candidates = {pool[0]["url"], pool[1]["url"]}
    waits = []
    room._pause = lambda seconds: (waits.append(seconds), clock.advance(seconds))
    started = clock.t
    assert room._advance_candidate() is True
    elapsed = clock.t - started
    assert elapsed <= URL_REFRESH_BUDGET_SECONDS + 0.3, elapsed
    assert sum(waits) >= URL_REFRESH_MIN_INTERVAL - 0.01, waits
    assert fresh_timeouts and all(t <= 0.25 for t in fresh_timeouts), fresh_timeouts
    assert room._candidates == pool
    assert room.url == pool[1]["url"]


def test_refresh_wait_exits_when_offline_is_confirmed(tmp_path, monkeypatch):
    """启动未开播：等刷新间隔时探活已确认下播就立刻停，不拖到 5 秒。"""
    clock = _clock(monkeypatch)
    room = _room(tmp_path)
    pool = [_candidate("http://a/live.flv"), _candidate("http://b/live.flv")]
    calls = []

    def fake(room_id, qn, fresh, timeout):
        calls.append(fresh)
        return pool

    _stub_bili(monkeypatch, fake)
    room._url()
    assert room._advance_candidate() is True
    assert room.url == "http://b/live.flv"

    def pause(seconds):
        clock.advance(seconds)
        if clock.t >= 1002.0:
            room._offline_hits = 1

    room._pause = pause
    assert room._advance_candidate() is False
    assert calls == [False], "确认下播前不该刷新或重试"
    assert clock.t - 1000.0 < URL_REFRESH_MIN_INTERVAL, clock.t
    assert room._offline_hits == 1


def test_single_candidate_retries_same_address_until_refresh_interval(tmp_path,
                                                                       monkeypatch):
    clock = _clock(monkeypatch)
    room = _room(tmp_path)
    calls = {"fresh": 0, "urls": []}

    def fake(room_id, qn, fresh, timeout):
        calls["urls"].append(fresh)
        if fresh:
            calls["fresh"] += 1
            return [_candidate("http://new/live.flv")]
        return [_candidate("http://only/live.flv")]

    _stub_bili(monkeypatch, fake)
    room._url()
    room._last_refresh_attempt = clock.t
    room._advance_candidate()
    assert room.url == "http://only/live.flv", "单候选下一轮重试同一地址"
    assert calls["fresh"] == 0, "还没到 5 秒不该刷新"
    clock.advance(URL_REFRESH_MIN_INTERVAL + 0.1)
    room._advance_candidate()
    assert calls["fresh"] == 1
    assert room.url == "http://new/live.flv"


def test_url_fetch_has_a_total_budget_and_room_uses_short_timeout(tmp_path,
                                                                   monkeypatch):
    clock = _clock(monkeypatch)
    room = _room(tmp_path)
    seen = {"room": [], "play": []}

    def fake_room(room, timeout):
        seen["room"].append(timeout)
        clock.advance(timeout)
        return {"room_id": 8888}

    def fake_play(room_id, qn, fresh, timeout):
        seen["play"].append((qn, timeout))
        clock.advance(timeout)
        raise RuntimeError("慢接口")

    _stub_bili(monkeypatch, fake_play, room_fn=fake_room)
    started = clock.t
    with pytest.raises(RuntimeError):
        room._url()
    elapsed = clock.t - started
    assert elapsed <= URL_REFRESH_BUDGET_SECONDS + 0.01, elapsed
    assert seen["room"] and seen["room"][0] <= 1.5, seen
    assert seen["play"], "房间号解析后仍应尝试取播放地址"
    assert all(timeout < 10 for _, timeout in seen["play"]), seen
    assert len(seen["play"]) >= 2, "三档 qn 回退应在剩余预算内继续尝试"


def test_room_lookup_failure_still_uses_raw_room_for_play_url(tmp_path,
                                                               monkeypatch):
    room = _room(tmp_path)
    calls = _stub_bili(
        monkeypatch,
        lambda room_id, qn, fresh, timeout: [_candidate("http://raw/live.flv")],
        room_fn=lambda r, timeout: (_ for _ in ()).throw(RuntimeError("room 挂了")),
    )
    assert room._url() == "http://raw/live.flv"
    assert calls["room"], "首次应尝试解析真实房间号"
    assert calls["play"] and calls["play"][0]["room_id"] == 10001
    assert room._danmaku_room == 10001


def test_open_failure_switches_host_and_logs_one_structured_outage(tmp_path,
                                                                    monkeypatch):
    clock = _clock(monkeypatch)
    room = _source_room(tmp_path, monkeypatch, clock)
    pool = [_candidate("http://a/live.flv"), _candidate("http://b/live.flv")]
    calls = _stub_bili(
        monkeypatch,
        lambda room_id, qn, fresh, timeout: pool if not fresh else [],
    )
    attempts = []
    logs = []

    def fake_open():
        attempts.append(room.url)
        if room.url == "http://a/live.flv":
            clock.advance(0.5)
            raise OSError("404")
        return FakeContainer(packets=1, after=room.stop), 1280, 720, 30, b"\x01\x02", b""

    monkeypatch.setattr(room, "_open_stream", fake_open)
    monkeypatch.setattr(nr, "log", lambda msg, level="INFO": logs.append((msg, level)))
    assert room._url() == "http://a/live.flv"
    room._source()

    assert attempts == ["http://a/live.flv", "http://b/live.flv"]
    assert room._reconnects == 1, "一次失败换候选成功只算一次重连"
    assert len(room._outages) == 1
    assert len(calls["play"]) == 1
    summaries = [msg for msg, _ in logs if msg.startswith("native: 断流空档结束")]
    assert len(summaries) == 1, logs
    line = summaries[0]
    for key in ("reason=open_failed", "outage_s=", "attempts=2",
                "refresh_ms=0", "open_ms=", "first_packet_ms=", "hosts="):
        assert key in line, line
    assert "http" not in line, "日志只留 host，不能带签名 URL"
    assert "hosts=a#1,b#2" in line, line
    room.stop()


def test_refresh_failure_does_not_use_expired_old_candidates(tmp_path, monkeypatch):
    clock = _clock(monkeypatch)
    room = _room(tmp_path)
    expired = _candidate("http://expired/live.flv", expires=clock.t - 1)
    calls = []

    def fake(room_id, qn, fresh, timeout):
        calls.append(fresh)
        if fresh:
            raise RuntimeError("接口挂了")
        return [expired]

    _stub_bili(monkeypatch, fake)
    room._candidates = [expired]
    room._candidate_index = 0
    room.url = expired["url"]
    room._last_refresh_attempt = 0.0
    assert room._advance_candidate() is False
    assert calls and all(calls), "应在预算内尝试刷新"
    assert room.url is None, "刷新失败时旧候选全过期，不能再拿过期地址去开流"
    assert room._candidates == [expired], "候选池仍保留，等下次刷新"


def test_startup_offline_with_real_probe_does_not_traverse_or_refresh(tmp_path,
                                                                       monkeypatch):
    """真实异步探活连续两次返回未开播：启动空场只重试当前候选，不遍历、不刷新。"""
    monkeypatch.setenv("BILIREC_TEST_NO_DANMAKU", "1")
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0.01)
    room = _room(tmp_path)
    room._started = time.monotonic()
    room._started_wall = time.time()
    room._pause = lambda seconds: time.sleep(0.03)
    pool = [_candidate(f"http://{h}/live.flv") for h in ("a", "b", "c")]
    calls = _stub_bili(
        monkeypatch,
        lambda room_id, qn, fresh, timeout: pool if not fresh else [],
    )
    monkeypatch.setattr(
        bili, "live_status",
        lambda session, room_id, timeout=10: (time.sleep(0.15), False)[1])
    attempts = []

    def fake_open():
        attempts.append(room.url)
        raise OSError("404")

    monkeypatch.setattr(room, "_open_stream", fake_open)
    logs = []
    monkeypatch.setattr(nr, "log", lambda msg, level="INFO": logs.append((msg, level)))
    assert room._url() == "http://a/live.flv"
    started = time.monotonic()
    room._source()
    elapsed = time.monotonic() - started
    for _ in range(200):
        if not room._probing:
            break
        time.sleep(0.01)

    assert room.ended_by_offline is True
    assert room._offline_hits == 1
    assert set(attempts) == {"http://a/live.flv"}, "确认下播前不该遍历候选池"
    assert len(calls["room"]) == 1 and len(calls["play"]) == 1, "空场不该重复刷新"
    assert elapsed < 2.5, f"等探活确认被拖慢到 {elapsed:.2f}s"
    warn_lines = [msg for msg, level in logs if level == "WARN"]
    assert len(warn_lines) == 1, f"重试细节不该逐条 WARN: {warn_lines}"


def test_first_packet_metric_excludes_pause_and_open_time(tmp_path, monkeypatch):
    """first_packet_ms 只算开流成功到首包；空档里还含重试间隔和开流耗时。"""
    clock = _clock(monkeypatch)
    room = _source_room(tmp_path, monkeypatch, clock)
    pool = [_candidate("http://a/live.flv"), _candidate("http://b/live.flv")]
    _stub_bili(
        monkeypatch,
        lambda room_id, qn, fresh, timeout: pool if not fresh else [],
    )

    class DelayingContainer(FakeContainer):
        def demux(self):
            clock.advance(0.7)
            yield from super().demux()

    attempts = []

    def fake_open():
        attempts.append(room.url)
        if room.url == "http://a/live.flv":
            clock.advance(0.5)
            raise OSError("404")
        return (DelayingContainer(packets=1, after=room.stop), 1280, 720, 30,
                b"\x01\x02", b"")

    logs = []
    monkeypatch.setattr(nr, "log", lambda msg, level="INFO": logs.append((msg, level)))
    monkeypatch.setattr(room, "_open_stream", fake_open)
    assert room._url() == "http://a/live.flv"
    room._source()
    summary = [msg for msg, _ in logs if msg.startswith("native: 断流空档结束")]
    assert len(summary) == 1, logs
    line = summary[0]
    assert "outage_s=1.7" in line, line
    assert "open_ms=500" in line, line
    assert "first_packet_ms=700" in line, line
    assert "attempts=2" in line, line
    room.stop()


def test_slow_refresh_budget_exhausted_still_opens_old_candidate(tmp_path,
                                                                  monkeypatch):
    """刷新接口拖满 5 秒预算后失败：保留旧池并继续用旧候选开流。"""
    clock = _clock(monkeypatch)
    room = _source_room(tmp_path, monkeypatch, clock)
    pool = [_candidate("http://a/live.flv"), _candidate("http://b/live.flv")]
    calls = []

    def candidates(room_id, qn, fresh, timeout):
        calls.append((fresh, qn, timeout))
        if not fresh:
            return pool
        clock.advance(timeout)
        raise RuntimeError("接口慢")

    _stub_bili(monkeypatch, candidates)
    attempts = []

    def fake_open():
        attempts.append(room.url)
        if room.url == "http://a/live.flv" and len(attempts) == 1:
            return FlakyContainer(packets=1), 1280, 720, 30, b"\x01\x02", b""
        if room.url == "http://b/live.flv":
            clock.advance(6.0)
            raise OSError("host down")
        return FakeContainer(packets=1, after=room.stop), 1280, 720, 30, b"\x01\x02", b""

    logs = []
    monkeypatch.setattr(nr, "log", lambda msg, level="INFO": logs.append((msg, level)))
    monkeypatch.setattr(room, "_open_stream", fake_open)
    assert room._url() == "http://a/live.flv"
    room._source()

    assert attempts == [
        "http://a/live.flv", "http://b/live.flv", "http://a/live.flv"]
    assert room._reconnects == 2, "源断开 1 次 + B 失败 1 次；刷新失败不额外计重连"
    assert len(room._outages) == 1
    assert room._packets == 2
    fresh_calls = [c for c in calls if c[0]]
    assert fresh_calls, "预算内应尝试刷新"
    assert all(t < 10 for _, _, t in fresh_calls), fresh_calls
    summary = [msg for msg, _ in logs if msg.startswith("native: 断流空档结束")]
    assert len(summary) == 1, logs
    assert "refresh_ms=" in summary[0]
    refresh_ms = int(summary[0].split("refresh_ms=")[1].split()[0])
    assert 3500 <= refresh_ms <= 5200, summary[0]
    assert "hosts=a#1,b#2" in summary[0], summary[0]
    room.stop()


def test_source_drop_then_three_failed_candidates_is_one_plus_n(tmp_path,
                                                                  monkeypatch):
    clock = _clock(monkeypatch)
    room = _source_room(tmp_path, monkeypatch, clock)
    hosts = ["a", "b", "c", "d", "e"]
    initial_pool = [_candidate(f"http://{h}/live.flv") for h in hosts[:4]]
    fresh_pool = [_candidate("http://e/live.flv")]
    play_calls = []

    def candidates(room_id, qn, fresh, timeout):
        play_calls.append((fresh, qn))
        return fresh_pool if fresh else initial_pool

    _stub_bili(monkeypatch, candidates)
    attempts = []

    def fake_open():
        attempts.append(room.url)
        if room.url == "http://a/live.flv":
            return FlakyContainer(packets=1), 1280, 720, 30, b"\x01\x02", b""
        if room.url in {"http://b/live.flv", "http://c/live.flv",
                        "http://d/live.flv"}:
            clock.advance(2.0)
            raise OSError("host down")
        return FakeContainer(packets=1, after=room.stop), 1280, 720, 30, b"\x01\x02", b""

    monkeypatch.setattr(room, "_open_stream", fake_open)
    assert room._url() == "http://a/live.flv"
    room._source()

    assert attempts == [f"http://{h}/live.flv" for h in hosts], attempts
    assert room._reconnects == 4, "源断开 1 次 + 三个候选失败 3 次"
    assert len(room._outages) == 1, "换地址过程中仍是一条 outage"
    assert room._outages[0]["seconds"] >= 8.0, room._outages
    assert room.ended_by_offline is False
    assert play_calls == [(False, 400), (True, 400)], play_calls
    assert room._packets == 2, "断流前后写进同一个文件"
    room.stop()


def test_sixty_second_outage_keeps_same_file_with_live_status_true(tmp_path,
                                                                    monkeypatch):
    """假接口一直报 live=1：60 秒断网也不收尾，恢复后写回同一文件。"""
    clock = _clock(monkeypatch)
    room = _source_room(tmp_path, monkeypatch, clock, stub_offline=False)
    initial_pool = [_candidate("http://a/live.flv"), _candidate("http://b/live.flv")]
    fresh_pools = [[_candidate("http://c/live.flv")],
                   [_candidate("http://d/live.flv")]]
    calls = []

    def candidates(room_id, qn, fresh, timeout):
        calls.append(fresh)
        if not fresh:
            return initial_pool
        return fresh_pools.pop(0)

    _stub_bili(monkeypatch, candidates)
    monkeypatch.setattr(
        bili, "live_status", lambda session, room_id, timeout=10: True)
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: True)
    attempts = []

    def fake_open():
        attempts.append(room.url)
        if room.url == "http://a/live.flv":
            return FlakyContainer(packets=1), 1280, 720, 30, b"\x01\x02", b""
        if room.url == "http://b/live.flv":
            clock.advance(30.0)
            raise OSError("断网")
        if room.url == "http://c/live.flv":
            clock.advance(29.0)
            raise OSError("断网")
        return FakeContainer(packets=1, after=room.stop), 1280, 720, 30, b"\x01\x02", b""

    monkeypatch.setattr(room, "_open_stream", fake_open)
    assert room._url() == "http://a/live.flv"
    room._source()
    for _ in range(200):
        if not room._probing:
            break
        time.sleep(0.01)

    assert attempts == [
        "http://a/live.flv", "http://b/live.flv",
        "http://c/live.flv", "http://d/live.flv",
    ], attempts
    assert calls == [False, True, True], calls
    assert room._reconnects == 3, "源断开 + 两次失败"
    assert room._offline_hits == 0
    assert room.ended_by_offline is False, "live=1 时不能误判下播"
    assert len(room._outages) == 1
    assert room._outages[0]["seconds"] >= 60.0, room._outages
    assert room._packets == 2, "断流前后写进同一个文件"
    room.stop()


def test_startup_offline_aborts_after_one_open_without_traversing_pool(tmp_path,
                                                                        monkeypatch):
    clock = _clock(monkeypatch)
    room = _source_room(tmp_path, monkeypatch, clock)
    pool = [_candidate(f"http://{h}/live.flv") for h in ("a", "b", "c")]
    calls = _stub_bili(
        monkeypatch,
        lambda room_id, qn, fresh, timeout: pool if not fresh else [],
    )
    attempts = []

    def fake_open():
        attempts.append(room.url)
        raise OSError("404")

    monkeypatch.setattr(room, "_open_stream", fake_open)
    monkeypatch.setattr(room, "_offline_confirmed", lambda: True)
    room._url()
    room._source()

    assert attempts == ["http://a/live.flv"], "确认下播前不应遍历整个候选池"
    assert len(calls["play"]) == 1, "启动空场不应重复刷播放接口"
    assert room.ended_by_offline is True
    assert room.enc is None, "未开播不应启动编码器/产出文件"
    assert room._reconnects == 1
    assert not (tmp_path / "测试主播_10001_2026-12-16T10_00_00.flv").exists()
    assert not (tmp_path / "测试主播_10001_2026-12-16T10_00_00.flv.part").exists()
