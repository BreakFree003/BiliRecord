"""分析稿完整不完整要看产物结构，不能只看文件在不在。"""

from pathlib import Path

from bilirec.post import meta as meta_mod
from bilirec.post import workflow
from bilirec.post.analyze import analysis_sealed

GOOD = """# 标题 深度分析

> 录制时间：2026-12-14
> 直播间：测试主播（https://live.bilibili.com/10001）

## [00:10 - 02:30] 第一段

内容。

## [02:30 - 05:00] 第二段

内容。
"""


def _video(tmp_path):
    v = tmp_path / "测试主播_10001_2026-12-14T10_00_00.flv"
    v.write_bytes(b"FLV" + b"\x00" * 64)
    return v


def _write(tmp_path, video, md_text, toc="00:10 第一段\n"):
    md = Path(str(video) + ".analysis.md")
    md.write_text(md_text, encoding="utf-8")
    if toc is not None:
        Path(str(video) + ".toc.txt").write_text(toc, encoding="utf-8")
    return md


def test_sealed_requires_header_toc_and_topics(tmp_path):
    video = _video(tmp_path)
    md = _write(tmp_path, video, GOOD)
    assert analysis_sealed(md, Path(str(video) + ".toc.txt"))

    md.write_text("## [00:10 - 02:30] 第一段\n", encoding="utf-8")
    assert analysis_sealed(md, Path(str(video) + ".toc.txt")) is None, "缺头部的是残稿"

    md.write_text(GOOD, encoding="utf-8")
    Path(str(video) + ".toc.txt").unlink()
    assert analysis_sealed(md, Path(str(video) + ".toc.txt")) is None, "缺 toc 说明没走完收尾"

    _write(tmp_path, video, GOOD, toc="")
    assert analysis_sealed(md, Path(str(video) + ".toc.txt")) is None

    _write(tmp_path, video, "# 标题 深度分析\n\n> 录制时间：x\n")
    assert analysis_sealed(md, Path(str(video) + ".toc.txt")) is None, "一个话题都没有"


def _analysis(video):
    return workflow._Analysis(
        video, None,
        {"transcribe_enabled": True, "pi_timeout": 10},
        True,
        {"room_title": "t", "name": "测试主播", "url": "u", "start_time": 1_700_000_000},
        log=lambda *a, **k: None)


def test_complete_md_is_reused_and_state_backfilled(tmp_path, monkeypatch):
    """老场次只有 md、没有 analysis_stage：不能重跑 pi，要补记状态。"""
    video = _video(tmp_path)
    _write(tmp_path, video, GOOD)
    Path(str(video) + ".srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n",
                                         encoding="utf-8")

    def boom(*a, **k):
        raise AssertionError("已经有完整分析稿，不该再跑一遍 pi")

    monkeypatch.setattr(workflow, "run_analyze", boom)
    a = _analysis(video)
    a._run()
    assert a.error is None
    assert a.outline and len(a.outline) == 2
    assert (meta_mod.load_meta(video) or {}).get("analysis_stage") == "analyzed"


def test_half_written_md_is_not_treated_as_done(tmp_path, monkeypatch):
    """被杀留下的半截 md 不能被当成品发布。"""
    video = _video(tmp_path)
    _write(tmp_path, video, "## [00:10 - 02:30] 第一段\n\n写了一半", toc=None)
    Path(str(video) + ".srt").write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n",
                                         encoding="utf-8")
    called = []

    def fake(*a, **k):
        called.append(True)
        return None, None, 0.0

    monkeypatch.setattr(workflow, "run_analyze", fake)
    a = _analysis(video)
    a.run()
    assert called, "残稿必须触发重跑"
    assert a.error is not None, "重跑失败要留下失败态，不能假装成功"


def test_backfill_writes_state_for_old_scenes(tmp_path):
    """老场次按产物反推状态，避免第一轮扫描把它们全部重跑一遍 pi。"""
    import importlib.util

    video = _video(tmp_path)
    _write(tmp_path, video, GOOD)
    meta_mod.update_meta(video, stage="uploaded")   # 只有 stage，没有 analysis_stage
    spec = importlib.util.spec_from_file_location(
        "backfill_analysis", Path(__file__).resolve().parents[2] / "tools" / "backfill_analysis.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fixed, skipped = mod.backfill(tmp_path, dry_run=False, log=lambda *a, **k: None)
    assert (fixed, skipped) == (1, 0)
    data = meta_mod.load_meta(video) or {}
    assert data.get("analysis_stage") == "analyzed"
    assert len(data.get("outline") or []) == 2


def test_backfill_leaves_broken_artifacts_alone(tmp_path):
    import importlib.util

    video = _video(tmp_path)
    _write(tmp_path, video, "## 半截", toc=None)
    meta_mod.update_meta(video, stage="uploaded")
    spec = importlib.util.spec_from_file_location(
        "backfill_analysis", Path(__file__).resolve().parents[2] / "tools" / "backfill_analysis.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fixed, skipped = mod.backfill(tmp_path, dry_run=False, log=lambda *a, **k: None)
    assert (fixed, skipped) == (0, 1)
    assert (meta_mod.load_meta(video) or {}).get("analysis_stage") is None


def test_failure_notification_keys_on_both_tracks(tmp_path):
    """分析失败时 stage 不变：只按 stage 去重的话第二次起完全静默。"""
    from bilirec.post import scanner

    video = _video(tmp_path)
    notes = []
    notify = lambda title, body: notes.append(body)  # noqa: E731

    meta_mod.update_meta(video, stage="pending", analysis_stage="transcribe_failed")
    scanner._record_failure(video, RuntimeError("asr 挂了"), notify, lambda *a, **k: None)
    meta_mod.update_meta(video, analysis_stage="analyze_failed")
    scanner._record_failure(video, RuntimeError("pi 挂了"), notify, lambda *a, **k: None)
    scanner._record_failure(video, RuntimeError("pi 又挂了"), notify, lambda *a, **k: None)

    assert len(notes) == 2, f"同一个失败态只该提醒一次：{notes}"


def test_next_wake_follows_the_scheduled_retry(tmp_path):
    """固定 300 秒一轮会把「一分钟就能好」的失败拖成五分钟。"""
    import time as time_mod

    from bilirec.post import scanner

    video = _video(tmp_path)
    meta_mod.update_meta(video, stage="uploaded",
                         next_retry_at=time_mod.time() + 20)
    wake = scanner.next_wake(tmp_path, 300)
    assert 5.0 <= wake <= 21, wake


def test_next_wake_falls_back_to_the_scan_interval(tmp_path):
    from bilirec.post import scanner

    _video(tmp_path)
    assert scanner.next_wake(tmp_path, 300) == 300


def test_local_failures_retry_sooner_than_uploads(tmp_path):
    from bilirec.post import scanner

    local = _video(tmp_path)
    meta_mod.update_meta(local, stage="uploaded", analysis_stage="analyze_failed")
    scanner._record_failure(local, RuntimeError("pi 挂了"), None, lambda *a, **k: None)
    delay = (meta_mod.load_meta(local) or {})["next_retry_at"] - __import__("time").time()
    assert 50 <= delay <= 61, delay

    other = tmp_path / "别人_8888_2026-12-14T10_00_00.flv"
    other.write_bytes(b"FLV")
    meta_mod.update_meta(other, stage="upload_failed")
    scanner._record_failure(other, RuntimeError("上传挂了"), None, lambda *a, **k: None)
    delay = (meta_mod.load_meta(other) or {})["next_retry_at"] - __import__("time").time()
    assert 290 <= delay <= 301, delay
