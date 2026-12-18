import asyncio
import json
import struct
import threading
import time
import types
import zlib

import aiohttp
import brotli

from bilirec import bili
from bilirec import danmaku as danmaku_mod
from bilirec.danmaku import (
    HEADER,
    DanmakuClient,
    DanmakuRuntime,
    _packet,
    _to_float,
    _to_int,
    _unpack,
)


def stats():
    return {"parse_errors": 0}


def test_plain_json_packet():
    body = json.dumps({"cmd": "DANMU_MSG", "info": []}).encode()
    out = list(_unpack(_packet(5, body), stats()))
    assert len(out) == 1
    op, msg = out[0]
    assert op == 5 and msg["cmd"] == "DANMU_MSG"


def test_zlib_packet_yields_subpackets():
    inner = _packet(5, json.dumps({"cmd": "A"}).encode()) + _packet(5, json.dumps({"cmd": "B"}).encode())
    outer = HEADER.pack(HEADER.size + len(zlib.compress(inner)), HEADER.size, 2, 5, 1) + zlib.compress(inner)
    out = [msg["cmd"] for _, msg in _unpack(outer, stats())]
    assert out == ["A", "B"]


def test_brotli_packet():
    inner = _packet(5, json.dumps({"cmd": "C"}).encode())
    body = brotli.compress(inner)
    outer = HEADER.pack(HEADER.size + len(body), HEADER.size, 3, 5, 1) + body
    assert [msg["cmd"] for _, msg in _unpack(outer, {})] == ["C"]


def test_auth_reply_op8():
    body = json.dumps({"code": 0}).encode()
    op, msg = next(iter(_unpack(_packet(8, body), stats())))
    assert op == 8 and msg["code"] == 0


def test_bad_packets_counted():
    st = stats()
    assert list(_unpack(b"short", st)) == []
    assert list(_unpack(HEADER.pack(20, 0, 1, 5, 1) + b"{}", st)) == []
    # plen 小于 hlen
    assert list(_unpack(HEADER.pack(4, 16, 1, 5, 1), st)) == []
    # 解压失败
    assert list(_unpack(HEADER.pack(16 + 3, 16, 2, 5, 1) + b"abc", st)) == []
    assert st["parse_errors"] == 4


def test_truncated_payload_does_not_raise():
    body = json.dumps({"cmd": "D"}).encode()
    pkt = _packet(5, body)
    truncated = pkt[: len(pkt) - 3]
    st = stats()
    assert list(_unpack(truncated, st)) == []


def test_safe_converters():
    st = stats()
    assert _to_int("42", 0, st) == 42
    assert _to_int("x", -1, st) == -1
    assert _to_float("1.5", 0.0, st) == 1.5
    assert _to_float(None, 7.0, st) == 7.0
    assert st["parse_errors"] == 2


def test_sube_packet_length_overflow_counted():
    # 子包声明长度超过外层 body
    bad_sub = struct.pack(">IHHII", 999, HEADER.size, 1, 5, 1) + b"{}"
    outer = HEADER.pack(HEADER.size + len(bad_sub), HEADER.size, 0, 5, 1) + bad_sub
    st = stats()
    assert list(_unpack(outer, st)) == []
    assert st["parse_errors"] >= 1


def _login(uid, code, monkeypatch):
    monkeypatch.setattr(bili, "my_uid_status", lambda session: (uid, code))
    infos, errors = [], []
    client = DanmakuClient(1, lambda e: None, on_error=errors.append,
                           on_info=infos.append)
    asyncio.run(client._check_login(None))
    return infos, errors


def test_logged_in_reports_info_not_error(monkeypatch):
    infos, errors = _login(10001, 0, monkeypatch)
    assert infos == ["danmaku: uid=10001（已登录）"]
    assert errors == []


def test_logged_out_still_reports_error(monkeypatch):
    infos, errors = _login(0, -101, monkeypatch)
    assert infos == []
    assert errors == ["danmaku: cookie 未登录或已过期（nav -101），弹幕会被抽样"]


def _host(url):
    return url.split("://", 1)[1].split(":", 1)[0]


CLOSED = aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)
AUTH_OK = aiohttp.WSMessage(
    aiohttp.WSMsgType.BINARY, _packet(8, json.dumps({"code": 0}).encode()), None
)


class _FakeWS:
    def __init__(self, events=(), on_receive=None, fail_sends_after=None):
        self._events = list(events)
        self._on_receive = on_receive
        self._fail_sends_after = fail_sends_after
        self._wake = asyncio.Event()
        self.sent = []
        self.closed = False

    async def send_bytes(self, data):
        self.sent.append(data)
        if (self._fail_sends_after is not None
                and len(self.sent) > self._fail_sends_after):
            raise ConnectionError("send failed")

    async def receive(self):
        if self._on_receive is not None:
            self._on_receive()
        while True:
            if self._events:
                event = self._events.pop(0)
                if callable(event):
                    event()
                    continue
                if isinstance(event, BaseException):
                    raise event
                return event
            if self.closed:
                return CLOSED
            await self._wake.wait()
            self._wake.clear()

    async def close(self):
        self.closed = True
        self._wake.set()


class _FakeConn:
    def __init__(self, ws):
        self._ws = ws

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, factory):
        self.cookies = []
        self._factory = factory
        self.urls = []

    def ws_connect(self, url, **kwargs):
        self.urls.append(url)
        return _FakeConn(self._factory(len(self.urls), url))


class _Clock:
    def __init__(self, now=0.0):
        self.now = now

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _run_main(monkeypatch, ws_for, hosts=("h0", "h1", "h2"), host_idx=0,
              recv_timeout=0.05, stable=60.0, clock=None):
    client = None

    def factory(index, url):
        ws = ws_for(index, url, client)
        return ws if isinstance(ws, _FakeWS) else _FakeWS(ws)

    fake = _FakeSession(factory)
    client = DanmakuClient(1, lambda event: None, on_error=lambda msg: None)
    client._host_idx = host_idx

    async def fake_session():
        return fake

    monkeypatch.setattr(danmaku_mod.DANMAKU_RUNTIME, "session", fake_session)
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: fake)
    monkeypatch.setattr(bili, "my_uid_status", lambda session: (1, 0))
    monkeypatch.setattr(
        bili,
        "danmu_conf",
        lambda session, room: (
            [{"host": h, "wss_port": 443} for h in hosts],
            "token",
        ),
    )
    monkeypatch.setattr(danmaku_mod, "BACKOFF_MIN", 0.0)
    monkeypatch.setattr(danmaku_mod, "RECV_TIMEOUT_SECONDS", recv_timeout)
    monkeypatch.setattr(danmaku_mod, "CONN_STABLE_SECONDS", stable)
    if clock is not None:
        monkeypatch.setattr(
            danmaku_mod, "time", types.SimpleNamespace(monotonic=clock.monotonic)
        )
    asyncio.run(client._main())
    return client, fake


def test_clean_close_rotates_to_next_host(monkeypatch):
    def ws_for(index, url, client):
        return _FakeWS([CLOSED],
                       on_receive=client._stopped.set if index == 2 else None)

    client, fake = _run_main(monkeypatch, ws_for)

    assert [_host(url) for url in fake.urls] == ["h0", "h1"]
    assert client._host_idx == 1
    assert client.stats["reconnects"] == 1


def test_silent_timeout_rotates_host_and_does_not_reset(monkeypatch):
    clock = _Clock()

    def ws_for(index, url, client):
        def on_receive():
            if index == 1:
                asyncio.get_running_loop().call_later(0.001, clock.advance, 120.0)
            else:
                client._stopped.set()

        return _FakeWS([], on_receive=on_receive)

    client, fake = _run_main(monkeypatch, ws_for, host_idx=1, recv_timeout=0.01,
                             clock=clock)

    assert [_host(url) for url in fake.urls] == ["h1", "h2"]
    assert client._host_idx == 2, "120s 静默超时不能当稳定连接把坏节点重置回 0"
    assert clock.now >= 120.0


def test_exception_disconnect_rotates_host(monkeypatch):
    def ws_for(index, url, client):
        if index == 1:
            raise ConnectionError("refused")
        return _FakeWS([CLOSED], on_receive=client._stopped.set)

    client, fake = _run_main(monkeypatch, ws_for)

    assert [_host(url) for url in fake.urls] == ["h0", "h1"]
    assert client._host_idx == 1
    assert client.stats["reconnects"] == 1


def test_clean_close_with_data_after_healthy_duration_resets_host(monkeypatch):
    clock = _Clock(100.0)

    def ws_for(index, url, client):
        if index == 1:
            return _FakeWS([AUTH_OK, lambda: clock.advance(61.0), CLOSED])
        return _FakeWS([CLOSED], on_receive=client._stopped.set)

    client, fake = _run_main(monkeypatch, ws_for, host_idx=1, clock=clock)

    assert [_host(url) for url in fake.urls] == ["h1", "h0"]
    assert client._host_idx == 0


def test_clean_close_after_idle_duration_without_data_rotates_host(monkeypatch):
    clock = _Clock(100.0)

    def ws_for(index, url, client):
        if index == 1:
            return _FakeWS([lambda: clock.advance(61.0), CLOSED])
        return _FakeWS([CLOSED], on_receive=client._stopped.set)

    client, fake = _run_main(monkeypatch, ws_for, host_idx=1, clock=clock)

    assert [_host(url) for url in fake.urls] == ["h1", "h2"]
    assert client._host_idx == 2


def test_heartbeat_failure_rotates_host_even_after_long_connection(monkeypatch):
    clock = _Clock(100.0)
    monkeypatch.setattr(danmaku_mod, "HEARTBEAT_SECONDS", 0.01)
    scheduled = {"done": False}

    def ws_for(index, url, client):
        if index == 1:
            def on_receive():
                if not scheduled["done"]:
                    scheduled["done"] = True
                    asyncio.get_running_loop().call_later(
                        0.001, clock.advance, 61.0
                    )
            return _FakeWS([AUTH_OK], on_receive=on_receive, fail_sends_after=1)
        return _FakeWS([CLOSED], on_receive=client._stopped.set)

    client, fake = _run_main(monkeypatch, ws_for, recv_timeout=0.5, clock=clock)

    assert [_host(url) for url in fake.urls] == ["h0", "h1"]
    assert client._host_idx == 1, "心跳失败是异常断开，即使连接超过 60s 也必须换节点"
    assert clock.now >= 160.0


def test_room_danmaku_runtimes_do_not_block_each_other():
    a = DanmakuRuntime(name="danmaku-a")
    b = DanmakuRuntime(name="danmaku-b")
    held = threading.Event()
    release = threading.Event()
    ran = threading.Event()

    async def block_a():
        held.set()
        release.wait(1.0)

    async def mark_b():
        ran.set()

    try:
        future_a = a.submit(block_a())
        assert held.wait(1.0)
        future_b = b.submit(mark_b())
        assert ran.wait(0.5), "A 房间的弹幕回调阻塞了 B 房间的弹幕循环"
        release.set()
        future_a.result(1.0)
        future_b.result(1.0)
    finally:
        release.set()
        a.stop()
        b.stop()


def test_danmaku_runtime_concurrent_start_waits_for_loop(monkeypatch):
    runtime = DanmakuRuntime(name="danmaku-race")
    started = threading.Event()
    release = threading.Event()
    orig_run = runtime._run

    def slow_run():
        started.set()
        release.wait(1.0)
        orig_run()

    runtime._run = slow_run
    results = []

    def worker():
        try:
            results.append(runtime.submit(asyncio.sleep(0)))
        except Exception as e:
            results.append(e)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    try:
        t1.start()
        assert started.wait(1.0)
        t2.start()
        time.sleep(0.05)
        release.set()
        t1.join(2.0)
        t2.join(2.0)
        assert len(results) == 2
        assert all(not isinstance(item, Exception) for item in results), (
            "并发启动时后一个房间拿到 RuntimeError，弹幕没起来"
        )
        for future in results:
            future.result(1.0)
    finally:
        release.set()
        runtime.stop()
