import os
import threading
import time
from pathlib import Path

import pytest

from bilirec import record, registry


def write_flv(path, tags=1, tail=b"", data_offset=9):
    """造一个结构合法的 FLV：文件头 + 若干个完整 tag + 可选尾巴。

    `tail` 用来模拟"写到一半断了"——在合法内容后面接半截 tag。
    `data_offset` 默认 9；传别的值可以造"头部比默认长"的合法文件。
    """
    with open(path, "wb") as fh:
        fh.write(b"FLV\x01\x05\x00\x00\x00\x09"[:5]
                 + data_offset.to_bytes(4, "big")
                 + b"\x00" * (data_offset - 9)
                 + b"\x00\x00\x00\x00")
        for _ in range(tags):
            # tag 头 11 字节：type(1) + data_size(3) + ts(3) + ts_ext(1) + stream_id(3)
            body = b"A" * 7
            fh.write(bytes([9]) + len(body).to_bytes(3, "big")
                     + b"\x00\x00\x00" + b"\x00" + b"\x00\x00\x00" + body)
            fh.write((11 + len(body)).to_bytes(4, "big"))
        if tail:
            fh.write(tail)


def test_session_paths_flat_with_remark():
    when = time.strptime("2026-12-08 16:30:05", "%Y-%m-%d %H:%M:%S")
    final, part = record.session_paths("/tmp/records", "测试主播", 10001, when)
    assert final == "/tmp/records/测试主播_10001_2026-12-08T16_30_05.flv"
    assert part == final + ".part"


def test_parse_part_name():
    parsed = record.parse_part_name("测试主播_10001_2026-12-08T16_30_05.flv.part")
    assert parsed == ("测试主播", "10001", "2026-12-08T16_30_05")
    assert record.parse_part_name("nope.flv") is None


@pytest.mark.parametrize(
    ("remark", "room_id", "probe_seconds", "manual_tag"),
    [
        ("测试主播", 10001, 123.0, False),
        ("别的", 10002, 1.0, False),
        ("测试主播", 10005, 42.0, False),
        ("已经删掉的主播", 5555, 12.0, False),
        ("主播", 10001, 5.0, True),
    ],
    ids=["readable", "room-not-configured", "long-room-id", "removed-room",
         "last-tag-complete"],
)
def test_recover_seals_readable_part(tmp_path, remark, room_id, probe_seconds,
                                     manual_tag):
    """目录里的完整 .part 都要封口，不依赖当前配置；最后一个 tag 完整也照封。"""
    final, part = record.session_paths(tmp_path, remark, room_id)
    if manual_tag:
        with open(part, "wb") as fh:
            fh.write(b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00")
            tag = (bytes([9]) + (7).to_bytes(3, "big") + b"\x00\x00\x00"
                   + b"\x00" + b"\x00\x00\x00" + b"A" * 7)
            fh.write(tag + (18).to_bytes(4, "big"))
    else:
        write_flv(part)
    lines = []
    done = record.recover(tmp_path, lambda m, level="INFO": lines.append(m),
                          probe=lambda path: probe_seconds)
    assert done == [("sealed", final)]
    assert os.path.exists(final) and not os.path.exists(part)
    assert any("封口" in line for line in lines)


def test_recover_defaults_to_internal_duration_without_ffprobe(tmp_path, monkeypatch):
    """崩溃恢复用内置 FLV 时间戳，不再隐式依赖 PATH 里的 ffprobe。"""
    monkeypatch.setenv("PATH", "")
    final, part = record.session_paths(tmp_path, "测试主播", 10001)
    body = b"V" * 7
    out = bytearray(b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00")
    for ts in (0, 1000, 2000):
        out += (bytes([9]) + len(body).to_bytes(3, "big")
                + ts.to_bytes(4, "big") + b"\x00\x00\x00" + body
                + (11 + len(body)).to_bytes(4, "big"))
    part = Path(part)
    part.write_bytes(bytes(out))
    done = record.recover(tmp_path, lambda *a, **k: None)
    assert done == [("sealed", final)]
    assert Path(final).exists() and not part.exists()


def test_recover_marks_broken_part(tmp_path):
    _, part = record.session_paths(tmp_path, "测试主播", 10001)
    with open(part, "wb") as fh:
        fh.write(b"not a flv")
    lines = []
    done = record.recover(tmp_path, lambda m, level="INFO": lines.append(m),
                          probe=lambda path: None)
    assert done and done[0][0] == "broken"
    assert not os.path.exists(part)
    assert os.path.exists(str(part)[:-len(".part")].replace(".flv", ".flv.broken"))
    assert any("没有完整的 tag" in line or "读不出时长" in line for line in lines)



def test_session_paths_sanitizes_remark(tmp_path):
    final, part = record.session_paths(str(tmp_path), "a/b:c*?", 10001,
                                       when=(2026, 12, 8, 19, 0, 0, 0, 0, 0))
    assert "/" not in os.path.basename(final)
    assert final.endswith(".flv")
    assert part == final + ".part"
    assert "a_b_c" in os.path.basename(final)


def test_safe_remark_keeps_normal_names():
    assert record.safe_remark("测试主播") == "测试主播"
    assert record.safe_remark("") == "room"
    assert record.safe_remark("..hidden") == "hidden"



def test_recover_truncates_half_written_tail_and_seals(tmp_path):
    """崩溃时最后一条 tag 写了一半：截掉尾巴封口，别把整场录像判死。

    以前的判据是「最后一个 tag 不完整 = 整个文件坏了」，于是 kill -9 之后
    几小时的录像被改名为 .broken 交给人工。半个 tag 之后的数据本来就是丢的，
    前面的帧全完整，截到最后一个完整 tag 就能正常播。
    """
    final, part = record.session_paths(str(tmp_path), "主播", 10001)
    with open(part, "wb") as fh:
        # 一个完整的 tag：11 字节头 + 7 字节数据 + 4 字节 PreviousTagSize
        fh.write(b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00")
        # tag 头 11 字节：type(1) + data_size(3) + ts(3) + ts_ext(1) + stream_id(3)
        tag = bytes([9]) + (7).to_bytes(3, "big") + b"\x00\x00\x00" + b"\x00" + b"\x00\x00\x00" + b"A" * 7
        fh.write(tag + (18).to_bytes(4, "big"))
        complete_end = fh.tell()
        # 再写半个 tag 头：文件就坏在 tag 边界上
        fh.write(bytes([9]) + (100).to_bytes(3, "big"))
    done = record.recover(str(tmp_path), log=lambda *a, **k: None,
                          probe=lambda p: 30.0)
    assert done and done[0][0] == "sealed", f"半截尾巴没有截掉封口：{done}"
    assert os.path.getsize(final) == complete_end, "尾巴没截干净"
    assert not os.path.exists(final + record.BROKEN_SUFFIX)
    assert not os.path.exists(part)



def test_has_content_and_last_tag_complete_on_edge_cases(tmp_path):
    """两个判据在边界上各自答对，别互相矛盾到不可用。

    has_content 决定「删不删」——判错方向代价不对等，宁可保留；
    scan_tags 的尾部完整位决定「能不能交给下游」——不是 FLV 就没法交。
    所以非 FLV 上两者故意不同：保留，但标坏。
    """
    cases = {
        "empty.flv": (b"", False, False),
        "header_only.flv": (b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00", False, False),
        "not_flv.flv": (b"just some text that is not flv", True, False),
    }
    for name, (blob, want_content, want_complete) in cases.items():
        path = tmp_path / name
        path.write_bytes(blob)
        assert record.has_content(str(path)) is want_content, f"{name} has_content"
        assert record.scan_tags(str(path))[0] is want_complete, f"{name} complete"


def test_last_tag_complete_accepts_nonstandard_header_length(tmp_path):
    """FLV 头的 dataOffset 可以不等于 9，别写死 13。

    Adobe 规范里 dataOffset 是可变字段，默认 9。写死 13 会在头部更长的文件上
    把第一个 tag 的头读歪，整份文件被判成坏的——那是真丢录像。
    """
    path = tmp_path / "long_header.flv"
    write_flv(path, data_offset=20)
    assert record.scan_tags(str(path))[0], "头部更长的合法 FLV 被判成坏了"
    assert record.has_content(str(path))


def test_registry_finds_parts_in_directories_scan_would_skip(tmp_path):
    """启动恢复能找回扫描覆盖不到的段。

    典型场景：目录位置变了，半截录像不在常规扫描会看的位置。登记簿里记着开段
    时的完整路径，照着办就行。

    这种全库恢复只在 daemon 启动时做（不传 `room`）。每开一场时的那次恢复必须
    限定房间，否则会去动别的房间正在写的文件——见
    `test_recover_scoped_to_one_room_never_touches_another`。
    """
    d = str(tmp_path)
    old_dir = os.path.join(d, "old-location")
    os.makedirs(old_dir, exist_ok=True)
    final, part = record.session_paths(old_dir, "主播", 9999)
    write_flv(part)
    registry.record_open(d, 9999, "主播", part)

    done = record.recover(d, log=lambda *a, **k: None, probe=lambda p: 30.0)
    assert done == [("sealed", final)], f"登记簿里的旧目录段没被找回：{done}"


def test_salvage_broken_restores_complete_file(tmp_path, monkeypatch):
    from bilirec import record

    src = tmp_path / "x.flv.broken"
    src.write_bytes(b"FLV" + b"\x00" * 64)
    monkeypatch.setattr(record, "scan_tags", lambda _p: (True, 64, 64, 64))
    monkeypatch.setattr(record, "media_duration", lambda _p: 42.0)
    monkeypatch.setattr(record, "seal", lambda part, final: os.replace(part, final))

    result = record.salvage_broken(str(src), out_dir=str(tmp_path))
    assert result is not None
    final, duration = result
    assert duration == 42.0
    assert final.endswith("x.flv")
    assert os.path.exists(final)
    assert not os.path.exists(src)


def test_salvage_broken_gives_up_without_duration(tmp_path, monkeypatch):
    from bilirec import record

    src = tmp_path / "y.flv.broken"
    src.write_bytes(b"FLV" + b"\x00" * 64)
    monkeypatch.setattr(record, "scan_tags", lambda _p: (True, 64, 64, 64))
    monkeypatch.setattr(record, "media_duration", lambda _p: 0)
    assert record.salvage_broken(str(src), out_dir=str(tmp_path)) is None
    assert src.exists()


def test_media_duration_is_the_content_span(tmp_path):
    """时长取全轨内容跨度（末点 − 各轨首个内容 tag），与 flv.content_span_ms 同一口径。"""
    path = tmp_path / "a.flv"
    body = b"A" * 7
    out = bytearray(b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00")

    def tag(kind, ts):
        return (bytes([kind]) + len(body).to_bytes(3, "big")
                + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts >> 24) & 0xFF])
                + b"\x00\x00\x00" + body
                + (11 + len(body)).to_bytes(4, "big"))

    out += tag(9, 0) + tag(9, 2000) + tag(8, 2900)
    path.write_bytes(bytes(out))
    assert record.media_duration(path) == 2.9, record.media_duration(path)


def test_media_duration_ignores_codec_config_tags(tmp_path):
    """AVC/AAC sequence header 不是帧：起点落在真首帧上，不落到 ts=0 的 config。"""
    path = tmp_path / "cfg.flv"
    body = b"A" * 7
    out = bytearray(b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00")

    def tag(kind, ts, payload):
        return (bytes([kind]) + len(payload).to_bytes(3, "big")
                + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts >> 24) & 0xFF])
                + b"\x00\x00\x00" + payload
                + (11 + len(payload)).to_bytes(4, "big"))

    out += tag(9, 0, b"\x17\x00" + body) + tag(8, 0, b"\xaf\x00" + body)
    out += tag(9, 1_234_500, b"\x27\x01" + body) + tag(8, 1_234_510, b"\xaf\x01" + body)
    out += tag(9, 1_801_500, b"\x27\x01" + body) + tag(8, 1_801_500, b"\xaf\x01" + body)
    path.write_bytes(bytes(out))
    assert record.media_duration(path) == 567.0


def test_media_duration_without_video_falls_back_to_audio(tmp_path):
    path = tmp_path / "b.flv"
    body = b"A" * 7
    out = bytearray(b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00")
    for ts in (0, 1000):
        out += (bytes([8]) + len(body).to_bytes(3, "big")
                + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts >> 24) & 0xFF])
                + b"\x00\x00\x00" + body
                + (11 + len(body)).to_bytes(4, "big"))
    path.write_bytes(bytes(out))
    assert record.media_duration(path) == 1.0


def test_media_duration_of_empty_file_is_none(tmp_path):
    path = tmp_path / "c.flv"
    path.write_bytes(b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00")
    assert record.media_duration(path) is None


def test_salvage_broken_never_overwrites_an_existing_recording(tmp_path, monkeypatch):
    """同名 .flv 已经存在时不能覆盖，那份可能是完整的一场。"""
    from bilirec import record

    src = tmp_path / "x.flv.broken"
    src.write_bytes(b"FLV" + b"\x00" * 64)
    (tmp_path / "x.flv").write_bytes(b"keep me")
    monkeypatch.setattr(record, "scan_tags", lambda _p: (True, 64, 64, 64))
    monkeypatch.setattr(record, "media_duration", lambda _p: 42.0)
    assert record.salvage_broken(str(src), out_dir=str(tmp_path)) is None
    assert (tmp_path / "x.flv").read_bytes() == b"keep me"
    assert src.exists(), "救不回来就保持原样，别把 .broken 也弄丢"


def test_salvage_broken_does_not_truncate_when_it_gives_up(tmp_path, monkeypatch):
    """读不出时长就直接放弃，这时唯一副本必须原封不动。"""
    from bilirec import record

    src = tmp_path / "y.flv.broken"
    body = b"FLV" + b"\x00" * 64
    src.write_bytes(body)
    monkeypatch.setattr(record, "scan_tags", lambda _p: (False, 30, 30, len(body)))
    monkeypatch.setattr(record, "media_duration", lambda _p: None)
    assert record.salvage_broken(str(src), out_dir=str(tmp_path)) is None
    assert src.read_bytes() == body, "校验没过就把文件截了，原始数据再也找不回来"


def test_session_paths_bumps_when_the_name_is_taken(tmp_path):
    """同房间同一秒重开：不能算出同名文件，开录的 open("wb") 会截断前一场。"""
    from bilirec import record

    when = time.localtime()
    final, part = record.session_paths(str(tmp_path), "测试主播", 10001, when)
    Path(final).write_bytes(b"x")
    final2, part2 = record.session_paths(str(tmp_path), "测试主播", 10001, when)
    assert final2 != final, "名字撞了要顺延，否则会覆盖已经封口的那一场"
    assert part2 == final2 + record.PART_SUFFIX


def test_part_is_active_while_a_writer_holds_it(tmp_path):
    from bilirec import record

    path = str(tmp_path / "a.flv.part")
    Path(path).write_bytes(b"FLV")
    assert record.part_is_active(path) is False
    with open(path, "wb") as holder:
        assert record.lock_part(holder), "写者要能拿到 .part 的独占锁"
        assert record.part_is_active(path) is True, "别的进程正在写的 .part 必须能认出来"
    assert record.part_is_active(path) is False


def test_recover_skips_a_part_that_is_being_written(tmp_path):
    """恢复去截别的进程正在写的 .part，会把人家的录像弄坏。"""
    from bilirec import record

    _final, part = record.session_paths(str(tmp_path), "测试主播", 10001)
    with open(part, "wb") as holder:
        holder.write(b"FLV\x01\x05" + b"\x00" * 64)
        assert record.lock_part(holder)
        done = record.recover(str(tmp_path), log=lambda *a, **k: None,
                              probe=lambda p: 30.0)
    assert done == [], "正在写的段被恢复了"
    assert Path(part).exists()


def test_recover_room_filter_keeps_other_rooms_alone(tmp_path):
    from bilirec import record

    mine, my_part = record.session_paths(str(tmp_path), "测试主播", 10001)
    other, other_part = record.session_paths(str(tmp_path), "别人", 8888)
    write_flv(my_part)
    write_flv(other_part)
    done = record.recover(str(tmp_path), log=lambda *a, **k: None,
                          probe=lambda p: 30.0, room=10001)
    assert [d[0] for d in done] == ["sealed"], done
    assert Path(other_part).exists(), "只恢复本房间时动了别的房间的 .part"


def test_concurrent_recover_processes_each_part_once(tmp_path):
    """daemon 全库恢复和 worker 按房间恢复会同时扫到同一个 .part。

    原来没有互斥：两路都判「没人写」→ 都 ffprobe → 都 seal；一路成功，另一路
    os.replace 抛 FileNotFoundError 记 ERR，登记簿也可能写重。现在按 .part 认领，
    后到的一路直接跳过。
    """
    final, part = record.session_paths(str(tmp_path), "测试主播", 10001)
    write_flv(part)
    registry.record_open(str(tmp_path), 10001, "测试主播", part)
    probes = []
    errs = []

    def probe(path):
        probes.append(path)
        deadline = time.monotonic() + 0.5
        while len(probes) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        return 30.0

    def log(msg, level="INFO"):
        if level == "ERR":
            errs.append(msg)

    results = []

    def run(room):
        results.append(record.recover(str(tmp_path), log, probe=probe, room=room))

    threads = [threading.Thread(target=run, args=(room,))
               for room in (None, 10001)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5.0)
    assert all(not thread.is_alive() for thread in threads), "并发恢复没退出"
    assert len(probes) == 1, f"同一个 .part 被探测了 {len(probes)} 次"
    assert errs == [], f"并发恢复产生 ERR：{errs}"
    sealed = [item for done in results for item in done]
    assert sealed == [("sealed", final)], f"封口结果不对：{sealed}"
    assert not os.path.exists(part) and os.path.exists(final)
    events = registry.read_events(str(tmp_path))
    assert [e["ev"] for e in events] == ["open", "seal"], f"登记簿事件不对：{events}"


def test_unregister_hook_thread_removes_it():
    """后处理线程跑完要自摘，否则钩子表随场次线性增长。"""
    thread = threading.Thread(target=lambda: None)
    record.register_hook_thread(thread)
    try:
        assert thread in record._hooks
    finally:
        record.unregister_hook_thread(thread)
    assert thread not in record._hooks
    record.unregister_hook_thread(thread)  # 重复注销不抛


def test_recover_skip_rooms_leaves_configured_room_for_worker(tmp_path):
    mine, my_part = record.session_paths(str(tmp_path), "测试主播", 10001)
    other, other_part = record.session_paths(str(tmp_path), "别人", 8888)
    write_flv(my_part)
    write_flv(other_part)
    done = record.recover(str(tmp_path), log=lambda *a, **k: None,
                          probe=lambda p: 30.0, skip_rooms={10001})
    assert done == [("sealed", other)], done
    assert Path(my_part).exists(), "配置里的房间必须留给 worker 续录或封口"
    assert Path(other).exists() and not Path(other_part).exists()


def test_recover_only_and_exclude_filter_paths(tmp_path):
    a, a_part = record.session_paths(str(tmp_path), "A", 1111)
    b, b_part = record.session_paths(str(tmp_path), "B", 2222)
    write_flv(a_part)
    write_flv(b_part)
    done = record.recover(str(tmp_path), log=lambda *a, **k: None,
                          probe=lambda p: 30.0, only={a_part})
    assert done == [("sealed", a)]
    assert Path(b_part).exists()
    done = record.recover(str(tmp_path), log=lambda *a, **k: None,
                          probe=lambda p: 30.0, exclude={b_part})
    assert done == [], "被排除的 part 不能封口"
    assert Path(b_part).exists()


def test_finalize_part_seals_only_that_part(tmp_path):
    _, part = record.session_paths(str(tmp_path), "测试主播", 10001)
    write_flv(part)

    def log(*a, **k):
        return None

    assert record.finalize_part(str(tmp_path), part, log,
                                probe=lambda p: 30.0)[0] == "sealed"
    assert not Path(part).exists()
    assert record.finalize_part(str(tmp_path), part, log,
                                probe=lambda p: 30.0)[0] == "missing"
