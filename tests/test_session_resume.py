"""一场直播一个文件：worker 重启续录同一场，下播或换场才封口。"""

import threading
import time
from pathlib import Path

from _shared import flv_bytes
from bilirec import bili, registry
from bilirec import native_room as nr
from bilirec.native_room import NativeRoom

STAMP = "2026-12-16T10_00_00"


def _old_session(tmp_path, live_time=1700000000, payload=None):
    out = tmp_path / f"测试主播_10001_{STAMP}.flv"
    part = Path(str(out) + ".part")
    part.write_bytes(payload if payload is not None else flv_bytes([0, 1000]))
    registry.record_open(str(tmp_path), 10001, "测试主播", str(part), at=1000.0,
                         live_time=live_time)
    return out, part


def _room(tmp_path, on_sealed=None):
    out = tmp_path / "测试主播_10001_2026-12-16T11_00_00.flv"
    return NativeRoom(10001, str(out), remark="测试主播", record_dir=str(tmp_path),
                      on_sealed=on_sealed)


def _bili(monkeypatch, live=True, live_time=1700000000, flv=True, answers=None):
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    if answers is not None:
        seq = list(answers)
        monkeypatch.setattr(bili, "live_state",
                            lambda s, r, timeout=10: seq.pop(0))
    else:
        monkeypatch.setattr(bili, "live_state",
                            lambda s, r, timeout=10: {"live": live,
                                                      "live_time": live_time})
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: flv)


def test_worker_resumes_open_session_of_same_live(tmp_path, monkeypatch):
    out, part = _old_session(tmp_path)
    _bili(monkeypatch)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is True
    assert room.out == str(out)
    assert room._part == str(part)
    assert room._live_time == 1700000000
    assert room._started_wall == _stamp_epoch()


def test_transient_offline_during_resume_does_not_split_live(tmp_path, monkeypatch):
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    out, part = _old_session(tmp_path)
    _bili(monkeypatch, answers=[{"live": False, "live_time": 0},
                                {"live": True, "live_time": 1700000000}])
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is True
    assert room.out == str(out)
    assert not out.exists(), "瞬时非在播不能把还在播的一场封口"


def test_confirmed_offline_seals_old_session_and_opens_no_new_file(tmp_path,
                                                                   monkeypatch):
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    out, part = _old_session(tmp_path)
    seen = []
    _bili(monkeypatch, answers=[{"live": False, "live_time": 0},
                                {"live": False, "live_time": 0}])
    room = _room(tmp_path, on_sealed=seen.append)
    assert room._resolve_live_session() is False
    assert room.ended_by_offline is True
    assert out.exists() and not part.exists()
    assert not Path(room.out).exists(), "下播后不能再开一个空文件"
    assert seen and seen[0]["file"] == str(out)
    assert registry.open_session(str(tmp_path), 10001) is None


def test_hls_only_seals_old_session_as_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    out, part = _old_session(tmp_path)
    _bili(monkeypatch, live=True, live_time=1700000000, flv=False)
    room = _room(tmp_path)
    assert room._resolve_live_session() is False
    assert room.ended_by_offline is True
    assert out.exists() and not part.exists()


def test_new_live_time_finalizes_old_and_starts_new_file(tmp_path, monkeypatch):
    out, part = _old_session(tmp_path, live_time=1700000000)
    seen = []
    _bili(monkeypatch, live=True, live_time=1700001000)
    room = _room(tmp_path, on_sealed=seen.append)
    assert room._resolve_live_session() is True
    assert room._resume is False
    assert room.out == str(tmp_path / "测试主播_10001_2026-12-16T11_00_00.flv")
    assert room._live_time == 1700001000
    assert out.exists() and not part.exists(), "旧场先封口"
    assert seen and seen[0]["file"] == str(out)
    assert seen[0]["superseded"] is True, "换场旧稿要能绕过新直播的 still-live 延迟"
    assert registry.open_session(str(tmp_path), 10001) is None


def test_live_state_failure_keeps_existing_session_together(tmp_path, monkeypatch):
    out, part = _old_session(tmp_path)
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(bili, "live_state",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("timeout")))
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is True
    assert room.out == str(out)


def test_interrupted_new_session_leaves_part_for_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(bili, "live_state",
                        lambda s, r, timeout=10: {"live": True, "live_time": 100})
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: True)
    seen = []
    room = _room(tmp_path, on_sealed=seen.append)
    room._url = lambda: "http://test/live.flv"
    payload = flv_bytes([0, 1000])

    def fake_source():
        Path(room._part).write_bytes(payload)
        room._packets = 2
        room._stop.set()

    room._source = fake_source
    room.run()
    assert not Path(room.out).exists(), "中断不能提前封口触发后处理"
    assert Path(room._part).read_bytes() == payload
    assert not seen
    session = registry.open_session(str(tmp_path), 10001)
    assert session is not None and session.live_time == 100
    assert session.path.endswith(".flv.part")


def test_prepare_resume_truncates_partial_tail_and_offsets_timestamps(tmp_path):
    from bilirec import flv

    out, part = _old_session(tmp_path)
    raw = part.read_bytes()
    part.write_bytes(raw + b"\x09\x00\x00")
    room = _room(tmp_path)
    room.out = str(out)
    room._part = str(part)
    room._resume = True
    room._prepare_resume()
    assert room._resume is True
    assert part.read_bytes() == raw, "半截尾要截掉再接"
    assert room._append_offset == flv.last_timestamp_ms(str(part)) + 1


def _append_source(room, payload, offline):
    from test_native_room_lifecycle import FakeEncoder, FakeStdout

    def fake_source():
        enc = FakeEncoder(1280, 720, stdout=FakeStdout([payload]))
        room.enc = enc
        enc.start()
        room._pump_thread = threading.Thread(
            target=room._pump, name="native-pump", daemon=True)
        room._pump_thread.start()
        room._pump_thread.join(3.0)
        room._packets = 3
        room._last_packet_at = time.monotonic()
        if offline:
            room._ended_by_offline = True
            room._completed = True
        else:
            room._stop.set()

    room._url = lambda: "http://test/live.flv"
    room._source = fake_source


def _timestamps(path):
    from bilirec import flv

    with open(path, "rb") as fh:
        return [head.timestamp for head in flv.iter_headers(fh)]


def test_interrupted_worker_then_resume_keeps_one_file_and_one_post(tmp_path,
                                                                    monkeypatch):
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    out, part = _old_session(tmp_path)
    _bili(monkeypatch)
    seen = []

    first = _room(tmp_path, on_sealed=seen.append)
    _append_source(first, flv_bytes([0, 500, 1000]), offline=False)
    first.run()
    assert not out.exists(), "中断不能先封口"
    assert Path(part).exists()
    assert _timestamps(part) == [0, 1000, 1001, 1501, 2001]
    assert registry.open_session(str(tmp_path), 10001) is not None
    assert not seen
    with open(part, "ab") as fh:
        fh.write(b"\x09\x00\x00")

    second = _room(tmp_path, on_sealed=seen.append)
    _append_source(second, flv_bytes([0, 1000]), offline=True)
    second.run()
    finals = list(tmp_path.glob("*.flv"))
    assert finals == [out], f"一场直播只能有一个最终文件：{finals}"
    assert not Path(part).exists()
    assert _timestamps(out) == [0, 1000, 1001, 1501, 2001, 2002, 3002]
    assert len(seen) == 1, "续录场次只能触发一次后处理"
    assert seen[0]["file"] == str(out)
    assert registry.open_session(str(tmp_path), 10001) is None
    from bilirec.post import scanner

    candidates = scanner.iter_candidates(str(tmp_path),
                                         {"candidate_recency_hours": 0})
    assert [Path(c) for c in candidates] == [out], "一场直播只能有一个后处理候选"


def test_resumed_worker_offline_before_new_packet_seals_existing_file(tmp_path,
                                                                     monkeypatch):
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    out, part = _old_session(tmp_path)
    _bili(monkeypatch)
    seen = []
    room = _room(tmp_path, on_sealed=seen.append)
    room._url = lambda: "http://test/live.flv"

    def no_packet_source():
        room._ended_by_offline = True
        room._completed = True

    room._source = no_packet_source
    room.run()
    assert out.exists() and not part.exists()
    assert len(seen) == 1
    assert len(list(tmp_path.glob("*.flv"))) == 1


def test_unknown_old_live_time_uses_session_start_to_detect_new_live(tmp_path,
                                                                     monkeypatch):
    out, part = _old_session(tmp_path, live_time=None)
    _bili(monkeypatch, live=True, live_time=2000)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is False
    assert out.exists() and not part.exists(), "开播时间晚于旧场开录，应算新一场"


def test_unknown_old_live_time_still_resumes_when_live_started_before_session(
        tmp_path, monkeypatch):
    out, part = _old_session(tmp_path, live_time=None)
    _bili(monkeypatch, live=True, live_time=900)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is True
    assert room.out == str(out)


def test_offline_empty_old_session_is_aborted_not_left_as_broken(tmp_path,
                                                                 monkeypatch):
    out, part = _old_session(tmp_path, payload=b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00")
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    _bili(monkeypatch, answers=[{"live": False, "live_time": 0},
                                {"live": False, "live_time": 0}])
    room = _room(tmp_path)
    assert room._resolve_live_session() is False
    assert not out.exists()
    assert not Path(str(out) + ".broken").exists()
    assert not part.exists()
    assert registry.open_session(str(tmp_path), 10001) is None
    events = registry.read_events(str(tmp_path))
    assert events[-1]["ev"] == registry.EV_ABORT


def test_resume_pump_primes_preview_with_flv_header(tmp_path):
    from test_native_room_lifecycle import FakeEncoder, FakeStdout

    from bilirec.flvserver import FLVSource

    out, part = _old_session(tmp_path)
    room = _room(tmp_path)
    room.out = str(out)
    room._part = str(part)
    room._resume = True
    room._append_offset = 1001
    room.source = FLVSource()
    room.enc = FakeEncoder(1280, 720,
                           stdout=FakeStdout([flv_bytes([0, 1000])]))
    room._pump()
    assert room.source.resyncs == 0, "续录预览没先收到 FLV 头，解析错位"
    assert room.source.tags_in == 2
    assert room._pump_error is None


def test_daemon_start_finalizes_old_session_once_for_configured_room(tmp_path,
                                                                    monkeypatch):
    from bilirec import config as config_mod
    from bilirec import daemon as dm

    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    out, part = _old_session(tmp_path)
    _bili(monkeypatch, answers=[{"live": False, "live_time": 0},
                                {"live": False, "live_time": 0}])
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = [config_mod.Room(10001, "测试主播")]
    daemon = dm.Daemon(cfg)
    try:
        daemon.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and daemon.workers[0].is_alive():
            time.sleep(0.02)
        assert not daemon.workers[0].is_alive()
    finally:
        daemon.stop()
    assert out.exists() and not part.exists()
    assert list(tmp_path.glob("*.flv")) == [out], "启动恢复不能把旧场拆成两个文件"
    assert registry.open_session(str(tmp_path), 10001) is None


def test_session_interruption_after_url_failure_still_keeps_part(tmp_path,
                                                                 monkeypatch):
    """取流接口失败时 worker 仍算直播模式：停止后要保留 .part，不能封口再开新场。"""
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    out, part = _old_session(tmp_path)
    _bili(monkeypatch)
    seen = []
    room = _room(tmp_path, on_sealed=seen.append)
    room._url = lambda: (_ for _ in ()).throw(RuntimeError("playurl down"))
    room._source = lambda: room._stop.set()
    room.run()
    assert not out.exists(), "取地址失败后停止不能提前封口"
    assert part.exists()
    assert not seen
    assert registry.open_session(str(tmp_path), 10001) is not None


def test_running_worker_detects_live_time_change_and_ends_old_session(tmp_path,
                                                                     monkeypatch):
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    _old_session(tmp_path)
    _bili(monkeypatch, answers=[{"live": True, "live_time": 200},
                                {"live": True, "live_time": 200}])
    room = _room(tmp_path)
    room._live_time = 100
    room._started_wall = 1000.0
    room._probe_live()
    assert room._offline_hits == 1
    assert room._session_switched is True
    room._end_offline()
    assert room.ended_by_offline is True


def test_transient_live_time_change_does_not_split_running_session(tmp_path,
                                                                    monkeypatch):
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    _old_session(tmp_path)
    _bili(monkeypatch, answers=[{"live": True, "live_time": 200},
                                {"live": True, "live_time": 100}])
    room = _room(tmp_path)
    room._live_time = 100
    room._started_wall = 1000.0
    room._probe_live()
    assert room._offline_hits == 0
    assert room._session_switched is False
    assert room.ended_by_offline is False


def _part_only(tmp_path, payload=None, stamp=STAMP):
    out = tmp_path / f"测试主播_10001_{stamp}.flv"
    part = Path(str(out) + ".part")
    part.write_bytes(payload if payload is not None else flv_bytes([0, 1000]))
    return out, part


def _stamp_epoch(stamp=STAMP):
    return int(time.mktime(time.strptime(stamp.replace("_", ":"),
                                         "%Y-%m-%dT%H:%M:%S")))


def test_unregistered_part_is_adopted_when_live_matches(tmp_path, monkeypatch):
    out, part = _part_only(tmp_path)
    start = _stamp_epoch()
    _bili(monkeypatch, live=True, live_time=start + 30)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is True
    assert room.out == str(out)
    assert room._part == str(part)
    session = registry.open_session(str(tmp_path), 10001)
    assert session is not None and session.live_time == start + 30


def test_unregistered_old_part_is_sealed_before_new_live_and_notifies(tmp_path,
                                                                     monkeypatch):
    out, part = _part_only(tmp_path)
    start = _stamp_epoch()
    seen = []
    _bili(monkeypatch, live=True, live_time=start + 3600)
    room = _room(tmp_path, on_sealed=seen.append)
    assert room._resolve_live_session() is True
    assert room._resume is False, "旧 part 属于上一场，不能被新场续录"
    room._recover_previous()
    assert out.exists() and not part.exists()
    assert [item["file"] for item in seen] == [str(out)], "恢复出来的旧场要触发后处理"
    assert registry.open_session(str(tmp_path), 10001) is None


def test_script_only_old_part_is_aborted_not_broken(tmp_path, monkeypatch):
    script_only = flv_bytes([0], kind=18, body=b"\x02\x00\x0aonMetaData")
    out, part = _old_session(tmp_path, payload=script_only)
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    _bili(monkeypatch, answers=[{"live": False, "live_time": 0},
                                {"live": False, "live_time": 0}])
    room = _room(tmp_path)
    assert room._resolve_live_session() is False
    assert not out.exists()
    assert not Path(str(out) + ".broken").exists()
    assert not part.exists()
    assert registry.open_session(str(tmp_path), 10001) is None
