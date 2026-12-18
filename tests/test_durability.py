"""断电语义：封口和 meta 落盘都要 fsync，否则 rename 可能指向没落盘的正文。"""

import os
from pathlib import Path

from _shared import flv_bytes
from bilirec import record
from bilirec.native_room import NativeRoom
from bilirec.post import meta as meta_mod


def test_seal_fsyncs_both_the_file_and_the_directory(tmp_path, monkeypatch):
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])

    part = tmp_path / "a.flv.part"
    part.write_bytes(b"FLV")
    final = record.seal(str(part), str(tmp_path / "a.flv"))
    assert Path(final).exists()
    assert len(synced) >= 2, f"文件内容和目录项都要刷盘：{len(synced)} 次"


def _native_room(tmp_path, packets=3, completed=True):
    out = str(tmp_path / "测试主播_10001_2026-12-14T10_00_00.flv")
    room = NativeRoom(10001, out, remark="测试主播")
    room._part = out + ".part"
    room._started = 100.0
    room._started_wall = 1_700_000_000.0
    room._packets = packets
    room._completed = completed
    room._pump_error = None
    return room, out


def test_native_success_seal_fsyncs_file_and_dir(tmp_path, monkeypatch):
    """native 成功封口必须走 record.seal，不能裸 os.replace。"""
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    monkeypatch.setattr(meta_mod, "update_meta", lambda *a, **k: {})

    room, out = _native_room(tmp_path)
    Path(room._part).write_bytes(flv_bytes([0, 1000]))
    room._seal()

    assert Path(out).exists()
    assert len(synced) >= 2, f"native 封口没有 fsync 正文和目录：{len(synced)} 次"


def test_native_salvage_seal_fsyncs_file_and_dir(tmp_path, monkeypatch):
    """抢救封口同样走 record.seal。"""
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    monkeypatch.setattr(meta_mod, "update_meta", lambda *a, **k: {})

    room, out = _native_room(tmp_path, completed=False)
    room._fatal = "native: 编码器写入视频失败（原生进程已退出）"
    Path(room._part).write_bytes(flv_bytes([0, 1000])[:-5])   # 尾部半个 tag
    room._seal()

    assert Path(out).exists(), "能救的场次没封口"
    assert len(synced) >= 2, f"抢救封口没有 fsync 正文和目录：{len(synced)} 次"


def test_save_meta_fsyncs_before_rename(tmp_path, monkeypatch):
    """bvid 是唯一防重投凭据，崩在 rename 之后丢了它就重投一篇。"""
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])

    video = tmp_path / "x.flv"
    video.write_bytes(b"FLV")
    meta_mod.update_meta(video, bvid="BV1xx")
    assert synced, "meta 没 fsync"
    assert (meta_mod.load_meta(video) or {}).get("bvid") == "BV1xx"
