"""归档：flv 已不存在的文本产物按开播月移进 archive/YYYY-MM/，重复跑不再动。"""

from datetime import datetime, timedelta
from pathlib import Path

from bilirec.post import archive, meta


def _stamp(hours_ago):
    return (datetime.now() - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H_%M_%S")


class Log:
    def __init__(self):
        self.lines = []

    def __call__(self, msg, level="INFO"):
        self.lines.append((level, msg))


def _make_product(record_dir, stamp, suffixes=(".srt", ".analysis.md", ".toc.txt", ".anchored.txt")):
    video = record_dir / f"主播_10001_{stamp}.flv"
    video.write_bytes(b"FLV" + b"\x00" * 100)
    meta.save_meta(video, {"stage": "done"})
    for suffix in suffixes:
        Path(str(video) + suffix).write_text("x", encoding="utf-8")
    return video


def test_moves_sidecars_by_month_and_is_idempotent(tmp_path):
    stamp = _stamp(48)
    video = _make_product(tmp_path, stamp)
    video.unlink()
    log = Log()

    first = archive.run_archive(tmp_path, {}, log)

    month_dir = tmp_path / "archive" / stamp[:7]
    expected = [
        f"主播_10001_{stamp}.flv{suffix}"
        for suffix in (".srt", ".analysis.md", ".toc.txt", ".anchored.txt", ".meta.json")
    ]
    for name in expected:
        assert (month_dir / name).exists(), f"{name} 没归档"
        assert not (tmp_path / name).exists()
    assert len(first["moved"]) == len(expected)
    assert any("archive/" in msg for _, msg in log.lines)

    second = archive.run_archive(tmp_path, {}, Log())
    assert second["moved"] == []
    for name in expected:
        assert (month_dir / name).exists()


def test_keeps_sidecars_while_flv_exists(tmp_path):
    video = _make_product(tmp_path, _stamp(10))

    result = archive.run_archive(tmp_path, {}, Log())

    assert video.exists()
    assert (tmp_path / f"{video.name}.srt").exists()
    assert result["moved"] == []
    assert not (tmp_path / "archive").exists()


def test_root_flv_not_archived(tmp_path):
    video = tmp_path / f"主播_10001_{_stamp(48)}.flv"
    video.write_bytes(b"FLV")

    result = archive.run_archive(tmp_path, {}, Log())

    assert video.exists()
    assert result["moved"] == []


def test_gathers_flat_archive_segments_by_month(tmp_path):
    stamp = _stamp(30 * 24)
    archive_root = tmp_path / "archive"
    archive_root.mkdir()
    source = archive_root / f"测试主播_10001_{stamp}.flv"
    source.write_bytes(b"FLV")
    sidecar = Path(str(source) + ".meta.json")
    sidecar.write_text("{}", encoding="utf-8")

    result = archive.run_archive(tmp_path, {}, Log())

    month_dir = archive_root / stamp[:7]
    assert (month_dir / source.name).exists()
    assert (month_dir / sidecar.name).exists()
    assert not source.exists()
    assert len(result["moved"]) == 2


def test_dry_run_moves_nothing(tmp_path):
    stamp = _stamp(48)
    video = _make_product(tmp_path, stamp)
    video.unlink()

    result = archive.run_archive(tmp_path, {}, Log(), dry_run=True)

    assert len(result["moved"]) == 5
    assert (tmp_path / f"主播_10001_{stamp}.flv.srt").exists()
    assert not (tmp_path / "archive").exists()


def test_skips_unsealed_part_files(tmp_path):
    """录制中的 `.flv.part` 没有对应的 flv，但绝不能当收尾产物归档走。"""
    part = tmp_path / f"主播_10001_{_stamp(1)}.flv.part"
    part.write_bytes(b"FLV")

    result = archive.run_archive(tmp_path, {}, Log())

    assert part.exists()
    assert result["moved"] == []


def test_skips_names_without_stamp(tmp_path):
    no_date = tmp_path / "readme.txt"
    no_date.write_text("x", encoding="utf-8")
    weird = tmp_path / "主播_无日期.flv.srt"
    weird.write_text("x", encoding="utf-8")

    result = archive.run_archive(tmp_path, {}, Log())

    assert no_date.exists() and weird.exists()
    assert result["moved"] == []


def test_meta_lock_file_not_archived(tmp_path):
    stamp = _stamp(48)
    video = _make_product(tmp_path, stamp)
    lock = Path(str(video) + ".meta.lock")
    lock.write_bytes(b"")
    video.unlink()

    result = archive.run_archive(tmp_path, {}, Log())

    month_dir = tmp_path / "archive" / stamp[:7]
    assert not (month_dir / lock.name).exists(), "锁文件不是产物，不归档"
    assert lock.exists(), "锁文件留在根目录，由 cleanup 的孤儿锁清理"
    assert str(lock) not in result["moved"]


def test_keeps_sidecars_when_stage_not_terminal(tmp_path):
    """flv 异常消失（误删 / 崩溃窗口）时不能把 meta 搬走，否则现场就没了。"""
    stamp = _stamp(48)
    video = tmp_path / f"主播_10001_{stamp}.flv"
    video.write_bytes(b"FLV")
    meta.save_meta(video, {"stage": "transcribing"})
    srt = Path(str(video) + ".srt")
    srt.write_text("x", encoding="utf-8")
    video.unlink()
    log = Log()

    result = archive.run_archive(tmp_path, {}, log)

    assert result["moved"] == []
    assert srt.exists() and Path(str(video) + ".meta.json").exists()
    assert any("不是终态" in msg for _, msg in log.lines)


def test_existing_target_renamed_instead_of_left_behind(tmp_path):
    stamp = _stamp(48)
    video = _make_product(tmp_path, stamp)
    month_dir = tmp_path / "archive" / stamp[:7]
    month_dir.mkdir(parents=True)
    name = f"主播_10001_{stamp}.flv.srt"
    (month_dir / name).write_text("旧的那份", encoding="utf-8")
    video.unlink()

    archive.run_archive(tmp_path, {}, Log())

    assert (month_dir / name).read_text(encoding="utf-8") == "旧的那份"
    assert (month_dir / f"{name}.1").exists(), "同名目标已存在时改名归档，不留在原地"
    assert not (tmp_path / name).exists()


def test_skips_locked_flat_archive_segment(tmp_path):
    archive_root = tmp_path / "archive"
    archive_root.mkdir()
    source = archive_root / f"测试主播_10001_{_stamp(30 * 24)}.flv"
    source.write_bytes(b"FLV")
    fd, locked = meta.try_lock(source)
    assert locked
    try:
        result = archive.run_archive(tmp_path, {}, Log())
    finally:
        meta.release_lock(fd)

    assert source.exists(), "锁被占时不能移走对方还在处理的历史源段"
    assert result["moved"] == []


def test_meta_json_lock_file_not_archived(tmp_path):
    """meta.update_meta 每场都会留 <flv>.meta.json.lock；它不是产物。"""
    stamp = _stamp(48)
    video = _make_product(tmp_path, stamp)
    lock = Path(str(video) + ".meta.json.lock")
    lock.write_bytes(b"")
    video.unlink()

    result = archive.run_archive(tmp_path, {}, Log())

    month_dir = tmp_path / "archive" / stamp[:7]
    assert lock.exists(), "锁文件留在根目录"
    assert not (month_dir / lock.name).exists(), "跨进程更新锁不是产物，不归档"
    assert str(lock) not in result["moved"]


def test_flat_archive_gather_keeps_both_lock_files(tmp_path):
    """archive/ 根下平铺的历史源段收拢时，两种锁文件同样不搬。"""
    stamp = _stamp(30 * 24)
    archive_root = tmp_path / "archive"
    archive_root.mkdir()
    source = archive_root / f"测试主播_10001_{stamp}.flv"
    source.write_bytes(b"FLV")
    locks = [Path(str(source) + suffix)
             for suffix in (".meta.lock", ".meta.json.lock")]
    for lock in locks:
        lock.write_bytes(b"")

    result = archive.run_archive(tmp_path, {}, Log())

    month_dir = archive_root / stamp[:7]
    assert (month_dir / source.name).exists()
    for lock in locks:
        assert lock.exists(), "archive 根下的锁文件不是产物，留在原地"
        assert not (month_dir / lock.name).exists()
        assert str(lock) not in result["moved"]


def test_non_contract_sidecar_is_warned_and_left(tmp_path):
    """native 原始段之类不合契约名的 sidecar 反推不出 flv，不能瞎搬（容忍告警噪声）。"""
    stamp = _stamp(48)
    weird = tmp_path / f"777_native_{stamp}_8080.flv.meta.json"
    weird.write_text("{}", encoding="utf-8")
    log = Log()

    result = archive.run_archive(tmp_path, {}, log)

    assert weird.exists(), "反推不出契约 flv 的 sidecar 留在原地"
    assert result["moved"] == []
    assert any(level == "WARN" and "契约名" in msg for level, msg in log.lines)


def test_group_rename_keeps_flv_and_sidecars_on_same_stem(tmp_path):
    """整组重名时 flv 与 sidecar 要一起加同一个 .N，别把配对拆散。"""
    stamp = _stamp(48)
    video = _make_product(tmp_path, stamp)
    month_dir = tmp_path / "archive" / stamp[:7]
    month_dir.mkdir(parents=True)
    # 归档目录里已有一份旧场的 srt，触发整组顺延
    (month_dir / f"{video.name}.srt").write_text("旧的那份", encoding="utf-8")
    video.unlink()

    archive.run_archive(tmp_path, {}, Log())

    assert (month_dir / f"{video.name}.srt.1").exists()
    assert (month_dir / f"{video.name}.meta.json.1").exists(), \
        "sidecar 必须跟 srt 用同一个 .1 后缀，不能有的加有的不加"
    assert not (month_dir / f"{video.name}.meta.json").exists()


def test_flat_archive_group_rename_keeps_pairing(tmp_path):
    """archive/ 根下平铺的旧源段重名时，flv 与 sidecar 同样整组顺延。"""
    stamp = _stamp(30 * 24)
    archive_root = tmp_path / "archive"
    month_dir = archive_root / stamp[:7]
    month_dir.mkdir(parents=True)
    source = archive_root / f"测试主播_10001_{stamp}.flv"
    source.write_bytes(b"FLV")
    meta_path = Path(str(source) + ".meta.json")
    meta_path.write_text("{}", encoding="utf-8")
    (month_dir / source.name).write_bytes(b"old")

    archive.run_archive(tmp_path, {}, Log())

    assert (month_dir / f"{source.name}.1").exists()
    assert (month_dir / f"{source.name}.meta.json.1").exists(), \
        "flv 与 meta 必须用同一个 .1 后缀"
    assert not source.exists()


def test_no_stage_sidecar_is_warned_and_kept(tmp_path):
    """meta 还在但没有 stage（人工清过）：明确告警并留在原地，不静默搬走。"""
    stamp = _stamp(48)
    video = tmp_path / f"主播_10001_{stamp}.flv"
    video.write_bytes(b"FLV")
    meta.save_meta(video, {"streamer": "主播", "room": "10001"})
    for suffix in (".srt", ".analysis.md"):
        Path(str(video) + suffix).write_text("x", encoding="utf-8")
    video.unlink()
    log = Log()

    result = archive.run_archive(tmp_path, {}, log)

    assert result["moved"] == []
    assert Path(str(video) + ".srt").exists()
    assert Path(str(video) + ".meta.json").exists()
    warnings = [msg for level, msg in log.lines if level == "WARN" and "stage" in msg]
    assert len(warnings) == 1, "同一场只告警一次，别给每个 sidecar 刷一条"
    assert "无 stage" in warnings[0] or "没有 stage" in warnings[0]


def test_lock_open_failure_skips_only_that_archive_group(tmp_path, monkeypatch):
    """archive/ 根下一个历史段的锁打不开，只跳过这一组，不能中断整趟归档。"""
    from bilirec.post import meta as meta_mod

    stamp = _stamp(30 * 24)
    archive_root = tmp_path / "archive"
    archive_root.mkdir()
    bad = archive_root / f"坏_10001_{stamp}.flv"
    bad.write_bytes(b"FLV")
    Path(str(bad) + ".meta.json").write_text("{}", encoding="utf-8")
    good = archive_root / f"好_8888_{stamp}.flv"
    good.write_bytes(b"FLV")
    Path(str(good) + ".meta.json").write_text("{}", encoding="utf-8")
    Path(str(bad) + ".meta.lock").mkdir()
    real_open = meta_mod.os.open

    def fake_open(path, flags, *args, **kwargs):
        if str(path) == str(bad) + ".meta.lock":
            raise PermissionError("lock unreadable")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(meta_mod.os, "open", fake_open)
    archive.run_archive(tmp_path, {}, Log())

    month_dir = archive_root / stamp[:7]
    assert bad.exists(), "锁打不开的组应跳过"
    assert (month_dir / good.name).exists(), "后面的组仍应归档"
    assert (month_dir / (good.name + ".meta.json")).exists()
