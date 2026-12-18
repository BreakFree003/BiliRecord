"""native 链路要写登记簿：崩溃恢复不能只靠扫目录。"""

import json
from pathlib import Path

from _shared import flv_bytes
from bilirec import registry
from bilirec.native_room import NativeRoom


def _room(tmp_path):
    out = str(tmp_path / "测试主播_10001_2026-12-14T10_00_00.flv")
    room = NativeRoom(10001, out, remark="测试主播")
    room._part = out + ".part"
    room._started = 100.0
    room._started_wall = 1_700_000_000.0
    Path(room._part).write_bytes(flv_bytes([0, 40, 80]))
    room._completed = True
    room._packets = 3
    room._pump_error = None
    return room, out


def test_open_and_seal_are_recorded(tmp_path):
    room, out = _room(tmp_path)
    room._record_open()
    room._record_seal()
    events = registry.read_events(str(tmp_path))
    assert [e["ev"] for e in events] == [registry.EV_OPEN, registry.EV_SEAL]
    assert registry.reconcile(events).unsealed == [], "封口之后不该再欠账"


def test_broken_seal_is_recorded_as_broken(tmp_path):
    room, out = _room(tmp_path)
    room._record_open()
    room._record_seal(broken=True)
    events = registry.read_events(str(tmp_path))
    assert events[-1].get("broken") is True


def test_outage_is_written_into_meta(tmp_path):
    """断流空档要留痕：文件时长和墙钟的差要能审计。"""
    room, out = _room(tmp_path)
    room._mark_outage()
    room._outage_started -= 12.0
    room._close_outage()
    room._seal()
    meta = json.loads(Path(out + ".meta.json").read_text(encoding="utf-8"))
    assert meta["outage_seconds"] >= 12
    assert meta["outages"] and meta["outages"][0]["seconds"] >= 12


def test_multiple_outages_are_separate_entries(tmp_path):
    """一场断两次要记成两段空档，不能并成一段（_outage_started 必须清）。"""
    room, out = _room(tmp_path)
    for _ in range(2):
        room._mark_outage()
        room._outage_started -= 12.0
        room._close_outage()
    room._seal()
    meta = json.loads(Path(out + ".meta.json").read_text(encoding="utf-8"))
    assert len(meta["outages"]) == 2, meta["outages"]
    assert meta["outage_seconds"] >= 24


def test_session_without_a_part_file_records_abort(tmp_path):
    """没产出文件的场次不能在登记簿里留一个永远欠封口的 open。"""
    room, _out = _room(tmp_path)
    Path(room._part).unlink()
    room._record_open()
    room._seal()
    events = registry.read_events(str(tmp_path))
    assert events[-1]["ev"] == registry.EV_ABORT, events
    assert registry.reconcile(events).unsealed == []
