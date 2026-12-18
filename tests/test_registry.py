"""登记簿：崩溃后按记录恢复，不靠扫目录猜。"""

import json

from bilirec import registry


def test_events_roundtrip(tmp_path):
    d = str(tmp_path)
    registry.record_open(d, 10001, "主播", "/x/a.flv.part")
    registry.record_seal(d, 10001, "主播", "/x/a.flv.part", "/x/a.flv")
    events = registry.read_events(d)
    assert [e["ev"] for e in events] == ["open", "seal"]
    assert events[0]["room"] == "10001"
    assert events[1]["final"] == "a.flv"
    with open(registry.index_path(d), encoding="utf-8") as fh:
        assert json.loads(fh.readline())["ev"] == "open"


def test_truncated_last_line_is_ignored(tmp_path):
    """崩在写一行的中间是预期内的，丢掉那一行就行，不能让恢复整体失败。"""
    d = str(tmp_path)
    registry.record_open(d, 10001, "主播", "/x/a.flv.part")
    with open(registry.index_path(d), "a", encoding="utf-8") as fh:
        fh.write('{"ev": "seal", "room": "77')      # 半行
    events = registry.read_events(d)
    assert [e["ev"] for e in events] == ["open"]


def test_corrupt_middle_line_does_not_lose_the_rest(tmp_path):
    d = str(tmp_path)
    registry.record_open(d, 10001, "主播", "/x/a.flv.part")
    with open(registry.index_path(d), "a", encoding="utf-8") as fh:
        fh.write("这不是 json\n")
    registry.record_seal(d, 10001, "主播", "/x/a.flv.part", "/x/a.flv")
    assert [e["ev"] for e in registry.read_events(d)] == ["open", "seal"]


def test_missing_index_returns_empty(tmp_path):
    assert registry.read_events(str(tmp_path)) == []


def test_reconcile_reports_unsealed():
    events = [
        {"ev": "open", "room": "1", "remark": "r", "part": "a.flv.part", "dir": "/d"},
        {"ev": "open", "room": "1", "remark": "r", "part": "b.flv.part", "dir": "/d"},
        {"ev": "seal", "room": "1", "remark": "r", "part": "b.flv.part",
         "final": "b.flv", "dir": "/d"},
    ]
    pending = registry.reconcile(events)
    assert [x[3] for x in pending.unsealed] == ["a.flv.part"], "崩在录制中的那一段没被认出来"



def test_truncated_utf8_does_not_crash_the_reader(tmp_path):
    """崩在写一行中文的中间：解码到半个字符，不能把调用方一起搞崩。

    事件里带中文 remark，磁盘满时的短写正好会截在 UTF-8 字符中间。而这条读取
    路径在每场开录和 daemon 启动时都会走，抛出去就是 daemon 起不来。
    """
    d = str(tmp_path)
    registry.record_open(d, 1, "中文主播", "/x/a.part")
    with open(registry.index_path(d), "ab") as fh:
        fh.write(b'{"ev": "seal", "remark": "\xe4\xb8')   # 半个汉字
    events = registry.read_events(d)
    assert [e["ev"] for e in events] == ["open"]


def test_append_survives_a_short_write(tmp_path, monkeypatch):
    """一次 write 可能短写（磁盘满时尤其），必须写完，不能留下半行。

    真实文件系统上很少短写，所以要把它按死：让 os.write 每次只返回 2 字节，
    断言整行仍然完整读回、而且确实调用了不止一次。只断言「长行能写进去」是
    测不到短写的——那本来就一次写得完。
    """
    import os as os_mod

    d = str(tmp_path)
    real_write = os_mod.write
    calls = []

    def two_bytes(fd, data):
        chunk = data[:2]
        calls.append(len(chunk))
        return real_write(fd, chunk)

    monkeypatch.setattr(os_mod, "write", two_bytes)
    try:
        assert registry.record_open(d, 1, "中文主播", "/x/a.part") is True
    finally:
        monkeypatch.undo()

    events = registry.read_events(d)
    assert len(events) == 1, f"短写把这一行写坏了：{events}"
    assert events[0]["remark"] == "中文主播"
    assert len(calls) > 1, "没有触发短写，这条用例没测到东西"


def test_failed_append_rolls_back_the_half_written_line(tmp_path, monkeypatch):
    """短写失败留下半行，下一行不能接在它后面一起变成坏行被丢掉。"""
    import os as os_mod

    d = str(tmp_path)
    registry.record_open(d, 1, "r", "/d/a.part")
    real_write = os_mod.write
    calls = []

    def half_then_fail(fd, data):
        calls.append(len(data))
        if len(calls) == 1:
            return real_write(fd, data[:5])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os_mod, "write", half_then_fail)
    try:
        assert registry.record_open(d, 2, "r", "/d/b.part") is False
    finally:
        monkeypatch.undo()
    assert registry.record_open(d, 3, "r", "/d/c.part") is True

    events = registry.read_events(d)
    assert [e["room"] for e in events] == ["1", "3"], (
        f"半行残留污染了下一条事件：{events}")


def test_concurrent_writers_do_not_interleave_lines(tmp_path):
    """多个线程同写一个索引，行不能交错。

    daemon 里每个房间一路，多进程共用 record_dir 也是可能的。靠 `O_APPEND`
    让「定位末尾 + 写入」成为一次原子操作，才有这个前提。
    """
    import threading

    d = str(tmp_path)

    def worker(tag):
        for i in range(100):
            registry.record_open(d, 1, "r", f"/x/{tag}-{i}.part")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    events = registry.read_events(d)
    assert len(events) == 400, f"并发写丢了记录：只读到 {len(events)} 条"
    assert all(e["ev"] == "open" for e in events)
    names = {e["part"] for e in events}
    assert len(names) == 400, "有重复的段名，说明行被覆盖了"


def test_abort_closes_an_open_segment(tmp_path):
    """没有产出文件的场次要写终结事件，否则孤儿 open 每次启动都被重新扫。"""
    d = str(tmp_path)
    registry.record_open(d, 10001, "主播", "/x/a.flv.part")
    registry.record_abort(d, 10001, "主播", "/x/a.flv.part", reason="0 包")
    assert registry.reconcile(registry.read_events(d)).unsealed == []


def test_open_session_carries_live_time(tmp_path):
    d = str(tmp_path)
    registry.record_open(d, 10001, "测试主播", d + "/测试主播_10001_x.flv.part",
                         live_time=1700000000)
    session = registry.open_session(d, 10001)
    assert session is not None
    assert session.live_time == 1700000000
    assert session.path == d + "/测试主播_10001_x.flv.part"
    assert session.out == d + "/测试主播_10001_x.flv"
    registry.record_seal(d, 10001, "测试主播", session.part, session.out)
    assert registry.open_session(d, 10001) is None, "封口后不该还有活跃场次"


def test_open_session_picks_latest_unclosed_and_ignores_bad_live_time(tmp_path):
    d = str(tmp_path)
    registry.record_open(d, 10001, "测试主播", d + "/a.flv.part", at=10, live_time="bad")
    registry.record_open(d, 10001, "测试主播", d + "/b.flv.part", at=20, live_time=1700000001)
    session = registry.open_session(d, 10001)
    assert session.part == "b.flv.part"
    assert session.live_time == 1700000001
    assert registry.open_session(d, 8888) is None
