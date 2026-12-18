"""编码器挂了也要把已经录下来的内容救回来，不能整场变 .broken。"""

import json
import time
from pathlib import Path

import pytest

from bilirec import registry
from bilirec.native_room import NativeRoom


def _flv(timestamps):
    body = b"V" * 7
    out = bytearray(b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00")
    for ts in timestamps:
        out += (bytes([9]) + len(body).to_bytes(3, "big")
                + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts >> 24) & 0xFF])
                + b"\x00\x00\x00" + body
                + (11 + len(body)).to_bytes(4, "big"))
    return bytes(out)


def _room(tmp_path, seen=None):
    out = str(tmp_path / "测试主播_10001_2026-12-14T10_00_00.flv")
    room = NativeRoom(10001, out, remark="测试主播")
    room._part = out + ".part"
    room._started = time.monotonic() - 60
    room._started_wall = 1_700_000_000.0
    room._packets = 3
    room._reconnects = 0
    room._pump_thread = None
    if seen is not None:
        room.on_sealed = seen.append
    return room


def test_fatal_session_is_sealed_not_broken(tmp_path):
    seen = []
    room = _room(tmp_path, seen)
    Path(room._part).write_bytes(_flv([0, 1_000, 2_000]))
    room._completed = False
    room._fatal = "native: 编码器写入视频失败（原生进程已退出）"
    room._pump_error = None
    room._seal()
    assert Path(room.out).exists(), "能救回来的场次不该整个丢掉"
    assert not Path(room.out + ".broken").exists()
    assert seen, "救回来要触发后处理，否则还是没人管"
    assert seen[0]["duration"] == "2"


def test_salvaged_seal_records_the_reason(tmp_path):
    room = _room(tmp_path)
    Path(room._part).write_bytes(_flv([0, 1_000]))
    room._completed = False
    room._fatal = "native: 编码器写入视频失败（原生进程已退出）"
    room._seal()
    meta = json.loads(Path(room.out + ".meta.json").read_text(encoding="utf-8"))
    assert meta["fatal_reason"], "要留下异常原因，事后才知道这场为什么短"
    assert meta.get("salvaged") is True


def test_half_written_tail_is_trimmed_before_sealing(tmp_path):
    room = _room(tmp_path)
    data = _flv([0, 1_000, 2_000])
    Path(room._part).write_bytes(data[:-5])
    room._completed = False
    room._fatal = "boom"
    room._seal()
    from bilirec import record

    out = Path(room.out)
    assert out.exists()
    assert out.stat().st_size < len(data), "尾部半个 tag 要截掉"
    assert record.scan_tags(out)[0] is True, "截完必须正好停在完整 tag 上"


def test_disk_full_session_stays_broken(tmp_path):
    """写盘本身坏了，内容不可信，不许抢救。"""
    room = _room(tmp_path)
    Path(room._part).write_bytes(_flv([0, 1_000, 2_000]))
    room._completed = False
    room._fatal = "boom"
    room._pump_error = "No space left on device"
    room._seal()
    assert Path(room.out + ".broken").exists()
    assert not Path(room.out).exists()


def test_empty_session_stays_broken(tmp_path):
    room = _room(tmp_path)
    room._part_path = Path(room._part)
    room._part_path.write_bytes(_flv([0]))
    room._packets = 0
    room._completed = False
    room._fatal = "boom"
    room._seal()
    assert Path(room.out + ".broken").exists()


def test_empty_session_does_not_log_untrusted_error(tmp_path, monkeypatch):
    """未开播房间启动试录的 0 包空场只记 WARN；ERR 只留给有内容但不可信的场次。"""
    msgs = []
    monkeypatch.setattr("bilirec.native_room.log",
                        lambda msg, level="INFO": msgs.append((level, msg)))
    room = _room(tmp_path)
    Path(room._part).write_bytes(
        b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00")
    room._packets = 0
    room._completed = False
    room._fatal = "native: 录制没有正常结束"
    room._seal()
    assert not [(lvl, msg) for lvl, msg in msgs if lvl == "ERR"], msgs
    assert any("没有可播内容" in msg for _, msg in msgs)


EMPTY_PAYLOADS = [
    b"",
    # 只有 13 字节 FLV 文件头 + PreviousTagSize0，一个完整 tag 都没有
    b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00",
]


@pytest.mark.parametrize("payload", EMPTY_PAYLOADS)
def test_zero_packet_completed_session_is_aborted_not_sealed(tmp_path, payload):
    """0 包 + _completed=True 也不能按成功封口，更不能留 0 字节 .broken。"""
    seen = []
    room = _room(tmp_path, seen)
    Path(room._part).write_bytes(payload)
    room._packets = 0
    room._completed = True
    room._record_open()

    room._seal()

    assert not Path(room.out).exists(), "0 包场次被封成正式产物"
    assert not Path(room.out + ".broken").exists(), "0 字节空段不该留 .broken 占位"
    assert not Path(room.out + ".meta.json").exists()
    assert seen == [], "空场次不该触发后处理"
    assert not Path(room._part).exists(), "空 .part 要清掉"
    events = registry.read_events(str(tmp_path))
    assert any(e["ev"] == registry.EV_ABORT for e in events), events
    assert registry.reconcile(events).unsealed == []


def test_packets_without_bytes_are_not_sealed(tmp_path):
    """有包计数但一个字节都没落盘：同样不算有内容。"""
    seen = []
    room = _room(tmp_path, seen)
    Path(room._part).write_bytes(b"")
    room._packets = 5
    room._completed = True
    room._record_open()

    room._seal()

    assert not Path(room.out).exists()
    assert not Path(room.out + ".broken").exists()
    assert seen == []
    events = registry.read_events(str(tmp_path))
    assert any(e["ev"] == registry.EV_ABORT for e in events), events


def test_short_but_real_segment_still_seals(tmp_path):
    """一两秒的真段里有可播画面，必须按成功产物封口，不能当空段删掉。"""
    seen = []
    room = _room(tmp_path, seen)
    Path(room._part).write_bytes(_flv([0, 1_000]))
    room._packets = 2
    room._completed = True

    room._seal()

    assert Path(room.out).exists(), "短但真实的段被当成空段丢了"
    assert not Path(room.out + ".broken").exists()
    assert seen and seen[0]["duration"] == "1"
    meta = json.loads(Path(room.out + ".meta.json").read_text(encoding="utf-8"))
    assert meta["duration_source"] == "file"
