"""清理：到期删终态产物，保留文本产物与未到期/人工场次，连带清源段和孤儿锁。"""

import time
from datetime import datetime, timedelta
from pathlib import Path

from bilirec.post import cleanup, meta


def _stamp(hours_ago):
    return (datetime.now() - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H_%M_%S")


def _config(**overrides):
    config = {"video_retention_days": 1, "human_gated_retention_days": 0}
    config.update(overrides)
    return config


class Log:
    def __init__(self):
        self.lines = []

    def __call__(self, msg, level="INFO"):
        self.lines.append((level, msg))


def _make_video(record_dir, name, stage=None, **fields):
    video = record_dir / name
    video.write_bytes(b"FLV" + b"\x00" * 100)
    data = dict(fields)
    if stage is not None:
        data["stage"] = stage
    if data:
        meta.save_meta(video, data)
    return video


def test_retention_zero_disables_cleanup(tmp_path):
    video = _make_video(tmp_path, f"主播_10001_{_stamp(48)}.flv", stage="done")
    log = Log()

    result = cleanup.run_cleanup(tmp_path, _config(video_retention_days=0), log)

    assert video.exists()
    assert result == {
        "deleted": [],
        "kept": [str(video)],
        "bytes_freed": 0,
        "skipped": "disabled",
    }
    assert any("关闭" in msg for _, msg in log.lines)


def test_human_gated_retention_works_when_video_retention_disabled(tmp_path):
    """video_retention_days=0 只关普通产物那档，人工闸门的保留期仍要生效。"""
    gated = _make_video(
        tmp_path, f"主播_10001_{_stamp(30 * 24)}.flv", stage="video_rejected", bvid="BV1xx"
    )
    done = _make_video(tmp_path, f"主播_8888_{_stamp(30)}.flv", stage="done", bvid="BV1yy")
    log = Log()

    result = cleanup.run_cleanup(
        tmp_path,
        _config(video_retention_days=0, human_gated_retention_days=14),
        log,
    )

    assert not gated.exists(), "人工闸门到期仍要能删"
    assert done.exists(), "普通产物那档被 0 关掉了"
    assert str(done) in result["kept"]


def test_deletes_expired_done_and_keeps_text_products(tmp_path):
    video = _make_video(
        tmp_path, f"主播_10001_{_stamp(30)}.flv", stage="done", bvid="BV1xx"
    )
    texts = [Path(str(video) + suffix) for suffix in (".srt", ".analysis.md", ".toc.txt")]
    for path in texts:
        path.write_text("x", encoding="utf-8")
    cover = Path(str(video) + ".cover.jpg")
    cover.write_bytes(b"x")
    anchored = Path(str(video) + ".anchored.txt")
    anchored.write_text("x", encoding="utf-8")
    work = Path(str(video) + ".work") / "parts" / "01.md"
    work.parent.mkdir(parents=True)
    work.write_text("x", encoding="utf-8")
    sessions = tmp_path / ".pi-sessions"
    sessions.mkdir()
    (sessions / "bilibili.json").write_text("{}", encoding="utf-8")

    result = cleanup.run_cleanup(tmp_path, _config(), Log())

    assert not video.exists()
    assert not cover.exists() and not anchored.exists() and not work.exists()
    assert sessions.exists() and (sessions / "bilibili.json").exists(), "pi 会话目录不再自动清理"
    for path in [*texts, Path(str(video) + ".meta.json")]:
        assert path.exists(), f"{path.name} 是保留产物"
    assert meta.load_meta(video)["stage"] == "cleaned"
    assert str(video) in result["deleted"]
    assert result["bytes_freed"] > 0


def test_keeps_done_before_retention_expires(tmp_path):
    video = _make_video(
        tmp_path, f"主播_10001_{_stamp(2)}.flv", stage="done", bvid="BV1xx"
    )

    result = cleanup.run_cleanup(tmp_path, _config(), Log())

    assert video.exists()
    assert result["deleted"] == []
    assert str(video) in result["kept"]


def test_human_gated_kept_by_default_deleted_with_retention(tmp_path):
    video = _make_video(
        tmp_path,
        f"主播_10001_{_stamp(30 * 24)}.flv",
        stage="video_rejected",
        bvid="BV1xx",
    )

    result = cleanup.run_cleanup(tmp_path, _config(), Log())
    assert video.exists(), "人工闸门默认永不自动删"
    assert result["deleted"] == []

    result = cleanup.run_cleanup(
        tmp_path, _config(human_gated_retention_days=14), Log()
    )
    assert not video.exists()
    assert str(video) in result["deleted"]


def test_keeps_needs_manual(tmp_path):
    video = _make_video(
        tmp_path, f"主播_10001_{_stamp(48)}.flv", stage="article_audit_failed"
    )

    result = cleanup.run_cleanup(tmp_path, _config(), Log())

    assert video.exists(), "还要人工处置的场次不能删"
    assert result["deleted"] == []


def test_public_video_deleted_by_retention_only_with_bvid(tmp_path):
    public = _make_video(
        tmp_path, f"主播_10001_{_stamp(30)}.flv", stage="note_pending", bvid="BV1xx"
    )
    unpublished = _make_video(
        tmp_path, f"别家_8888_{_stamp(30)}.flv", stage="note_pending"
    )

    result = cleanup.run_cleanup(tmp_path, _config(), Log())

    assert not public.exists()
    assert unpublished.exists(), "没有 bvid 不能当已公开视频"
    assert str(unpublished) in result["kept"]
def test_cleanup_is_idempotent(tmp_path):
    video = _make_video(
        tmp_path, f"主播_10001_{_stamp(30)}.flv", stage="done", bvid="BV1xx"
    )
    srt = Path(str(video) + ".srt")
    srt.write_text("x", encoding="utf-8")

    first = cleanup.run_cleanup(tmp_path, _config(), Log())
    second = cleanup.run_cleanup(tmp_path, _config(), Log())

    assert not video.exists()
    assert str(video) in first["deleted"]
    assert second["deleted"] == []
    assert second["bytes_freed"] == 0
    assert srt.exists()
    assert meta.load_meta(video)["stage"] == "cleaned"
def test_deletes_flv_when_previous_round_crashed_before_unlink(tmp_path):
    """先写 cleaned 再 unlink：崩在两步之间时 flv 还在，下一轮必须接着删。"""
    video = _make_video(
        tmp_path, f"主播_10001_{_stamp(30)}.flv", stage="cleaned", bvid="BV1xx"
    )

    result = cleanup.run_cleanup(tmp_path, _config(), Log())

    assert not video.exists()
    assert str(video) in result["deleted"]


def test_skips_locked_video(tmp_path):
    """另一进程（--reprocess / 扫描器）正持有视频锁时，cleanup 本轮跳过。"""
    video = _make_video(
        tmp_path, f"主播_10001_{_stamp(30)}.flv", stage="done", bvid="BV1xx"
    )
    fd, locked = meta.try_lock(video)
    assert locked
    try:
        result = cleanup.run_cleanup(tmp_path, _config(), Log())
    finally:
        meta.release_lock(fd)

    assert video.exists(), "锁被占时不能删"
    assert result["deleted"] == []


def test_dry_run_deletes_nothing(tmp_path):
    video = _make_video(
        tmp_path, f"主播_10001_{_stamp(30)}.flv", stage="done", bvid="BV1xx"
    )

    result = cleanup.run_cleanup(tmp_path, _config(), Log(), dry_run=True)

    assert video.exists()
    assert str(video) in result["deleted"]
    assert meta.load_meta(video)["stage"] == "done", "dry-run 不写 meta"


def test_keeps_locks_while_flv_exists(tmp_path):
    """flv 还在时两种锁文件都不是孤儿：拿不准有没有进程在用，不能清。"""
    video = _make_video(tmp_path, f"主播_10001_{_stamp(2)}.flv", stage="pending")
    locks = [Path(str(video) + suffix)
             for suffix in (".meta.lock", ".meta.json.lock")]
    for lock in locks:
        lock.write_bytes(b"")

    result = cleanup.run_cleanup(tmp_path, _config(), Log())

    assert video.exists()
    for lock in locks:
        assert lock.exists(), f"flv 还在，{lock.name} 不能当孤儿清掉"
        assert str(lock) not in result["deleted"]


def test_cleans_orphan_locks_of_both_suffixes(tmp_path):
    """flv 已不存在的两种锁文件都是孤儿：meta.update_meta 留下的 .meta.json.lock 也要清。"""
    gone = tmp_path / f"主播_10001_{_stamp(48)}.flv"
    locks = [Path(str(gone) + suffix)
             for suffix in (".meta.lock", ".meta.json.lock")]
    for lock in locks:
        lock.write_bytes(b"")

    result = cleanup.run_cleanup(tmp_path, _config(), Log())

    for lock in locks:
        assert not lock.exists(), f"flv 不在时孤儿锁 {lock.name} 要清掉"
        assert str(lock) in result["deleted"]


def test_keeps_hold_sessions(tmp_path):
    """hold（wait_reason + 远 next_retry_at）等的是人工/开关，不按保留期删。"""
    from bilirec.post import meta as meta_mod

    held = _make_video(
        tmp_path,
        f"主播_10001_{_stamp(30 * 24)}.flv",
        stage="note_pending",
        bvid="BV1xx",
        wait_reason="public_visible=false：等人工翻公开",
        next_retry_at=time.time() + 30 * 86400,
    )
    result = cleanup.run_cleanup(tmp_path, _config(), Log())
    assert held.exists(), "hold 场次不能被当已公开视频按保留期删掉"
    assert str(held) in result["kept"]
    assert (meta_mod.load_meta(held) or {}).get("stage") == "note_pending"


def test_lock_open_failure_skips_only_that_video(tmp_path, monkeypatch):
    """一个房间的 .meta.lock 打不开只跳过它，不能中断整趟清理。"""
    from bilirec.post import meta as meta_mod

    bad = _make_video(tmp_path, f"测试主播_10001_{_stamp(48)}.flv", stage="done",
                      bvid="BV1bad")
    good = _make_video(tmp_path, f"主播_8888_{_stamp(48)}.flv", stage="done",
                       bvid="BV1good")
    real_open = meta_mod.os.open

    def fake_open(path, flags, *args, **kwargs):
        if str(path) == str(bad) + ".meta.lock":
            raise PermissionError("lock unreadable")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(meta_mod.os, "open", fake_open)
    log = Log()
    cleanup.run_cleanup(tmp_path, _config(), log)

    assert bad.exists(), "锁打不开的场次应跳过保留"
    assert not good.exists(), "后面的场次没有被清理"


def test_bad_stage_meta_does_not_abort_cleanup(tmp_path):
    bad = _make_video(tmp_path, f"测试主播_10001_{_stamp(48)}.flv")
    meta.save_meta(bad, {"stage": ["done"], "bvid": "BV1bad"})
    good = _make_video(tmp_path, f"主播_8888_{_stamp(48)}.flv", stage="done",
                       bvid="BV1good")

    cleanup.run_cleanup(tmp_path, _config(), Log())

    assert bad.exists(), "无法判断的 meta 不能删"
    assert not good.exists(), "坏 meta 不能中断后面的清理"
