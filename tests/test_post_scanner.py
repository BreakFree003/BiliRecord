"""候选扫描：文件名契约、候选过滤、锁、失败隔离、清理归档触发。"""

import time
from pathlib import Path

import pytest

from bilirec.post import meta, scanner, workflow


@pytest.fixture(autouse=True)
def _offline_live_status(monkeypatch):
    """扫描器单测默认按已下播处理，避免最新候选预检打真实直播状态接口。"""
    from bilirec.post import biliapi

    monkeypatch.setattr(biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 0})


def make_flv(tmp_path, remark="测试主播", room="10005",
             stamp="2026-12-13T14_00_00"):
    path = tmp_path / f"{remark}_{room}_{stamp}.flv"
    path.write_bytes(b"FLV" + b"\x00" * 64)
    return path


def test_parse_contract_name():
    assert scanner.parse_contract_name("测试主播_10005_2026-12-13T14_00_00.flv") == {
        "remark": "测试主播", "room": "10005", "started": "2026-12-13T14:00:00"}
    assert scanner.parse_contract_name("10001_native_20261213T140000_19170.flv") is None
    assert scanner.parse_contract_name("随便起的名字.flv") is None


def test_candidate_filters(tmp_path, monkeypatch):
    monkeypatch.setattr(scanner, "_duration", lambda path: 10.0)
    good = make_flv(tmp_path)
    assert scanner.is_candidate(good, {})
    assert scanner.iter_candidates(tmp_path, {}) == [good]

    meta.update_meta(good, stage="done")
    assert not scanner.is_candidate(good, {})

    human = make_flv(tmp_path, stamp="2026-12-13T14_01_00")
    meta.update_meta(human, stage="video_rejected")
    assert not scanner.is_candidate(human, {})

    running = make_flv(tmp_path, stamp="2026-12-13T14_02_00")
    meta.update_meta(running, analysis_stage="analyzing")
    assert not scanner.is_candidate(running, {})


def test_cleaned_is_not_a_candidate(tmp_path):
    """cleaned 是「先落状态再 unlink」的中间态：flv 还在也只归 cleanup 补删。

    判别点：删掉 is_candidate 里的 cleaned 判据，崩在 unlink 前的场次会被
    workflow 当普通场次重跑（写图外转移、白跑发布链）。
    """
    path = make_flv(tmp_path)
    meta.update_meta(path, stage="cleaned")
    assert not scanner.is_candidate(path, {})
    assert scanner.iter_candidates(tmp_path, {}) == []


def test_old_file_without_meta_is_not_a_candidate(tmp_path, monkeypatch):
    path = make_flv(tmp_path)
    old = 10 * 24 * 3600
    monkeypatch.setattr(scanner, "_age_hours", lambda p: old)
    assert not scanner.is_candidate(path, {"candidate_recency_hours": 48})


def test_recency_default_applies_when_config_is_none(tmp_path, monkeypatch):
    """daemon 传 config=None 时也必须应用 DEFAULTS 里的 candidate_recency_hours。

    判别点：把缺省退回 0（=关闭），这条会红 —— 没有 meta 的旧 flv 会被自动
    ASR/分析（花钱）。显式传 0 才表示「用户关掉了时效过滤」。
    """
    path = make_flv(tmp_path)
    monkeypatch.setattr(scanner, "_age_hours", lambda p: 10 * 24)
    assert not scanner.is_candidate(path, None)
    assert not scanner.is_candidate(path, {})
    assert scanner.is_candidate(path, {"candidate_recency_hours": 0})


def test_run_scan_candidate_filter_reads_global_config_when_config_is_none(
        tmp_path, monkeypatch):
    """daemon 按房间读 streamer 覆盖时传 None，候选筛选仍要吃到 post.conf 的覆盖值。"""
    seen = []
    monkeypatch.setattr(
        scanner, "iter_candidates",
        lambda record_dir, config, log, allowed_pairs=None:
            seen.append(config) or [])
    monkeypatch.setattr(scanner.workflow, "load_config",
                        lambda *a, **k: {"candidate_recency_hours": 7,
                                         "cleanup_enabled": False,
                                         "archive_enabled": False})
    scanner.run_scan(tmp_path, None, lambda *a, **k: None,
                     post_config_path="/tmp/x.conf")
    assert seen == [{"candidate_recency_hours": 7,
                     "cleanup_enabled": False,
                     "archive_enabled": False}]


def test_dry_run_does_not_mark_or_query_resumable(tmp_path, monkeypatch):
    from bilirec.post import biliapi

    path = make_flv(tmp_path)
    calls = []
    monkeypatch.setattr(biliapi, "get_live_status",
                        lambda room, cookies=None: calls.append(room) or {
                            "live_status": 1})
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})
    result = scanner.run_scan(tmp_path, {}, lambda *a, **k: None,
                              dry_run=True)
    assert result["done"] and result["done"][0]["dry_run"] is True
    assert calls == [], "dry-run 不应查直播状态"
    assert not (meta.load_meta(path) or {}).get("session_resumable")


def test_run_scan_processes_and_releases_locks(tmp_path, monkeypatch):
    path = make_flv(tmp_path)
    calls = []

    def fake_run(info, remark, log, config, cancel=None, notify=None, **kwargs):
        calls.append((Path(info["file"]).name, remark))
        return {"ok": True}

    monkeypatch.setattr(scanner.workflow, "run", fake_run)
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})
    result = scanner.run_scan(tmp_path, {}, lambda *a, **k: None)
    assert [c[0] for c in calls] == [path.name]
    assert result["done"] and not result["failed"]
    assert meta.try_lock(path)[1], "处理完锁必须释放"


def test_run_scan_one_failure_does_not_block_others(tmp_path, monkeypatch):
    first = make_flv(tmp_path, stamp="2026-12-13T14_00_00")
    make_flv(tmp_path, stamp="2026-12-13T14_01_00")
    seen = []

    def fake_run(info, remark, log, config, cancel=None, notify=None, **kwargs):
        name = Path(info["file"]).name
        seen.append(name)
        if name == first.name:
            raise RuntimeError("boom")
        return {}

    notes = []
    monkeypatch.setattr(scanner.workflow, "run", fake_run)
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})
    result = scanner.run_scan(tmp_path, {}, lambda *a, **k: None,
                              notify=lambda title, msg: notes.append(title))
    assert len(seen) == 2
    assert len(result["failed"]) == 1 and len(result["done"]) == 1
    assert notes


def test_run_scan_skips_while_locked(tmp_path, monkeypatch):
    path = make_flv(tmp_path)
    fd, ok = meta.try_lock(path)
    assert ok
    called = []
    monkeypatch.setattr(scanner.workflow, "run",
                        lambda *a, **k: called.append(1))
    scanner.run_scan(tmp_path, {}, lambda *a, **k: None)
    assert called == []
    meta.release_lock(fd)


def test_failure_backoff_and_notify_once(tmp_path, monkeypatch):
    path = make_flv(tmp_path)
    notes = []
    monkeypatch.setattr(scanner.workflow, "run",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})
    scanner.run_scan(tmp_path, {}, lambda *a, **k: None,
                     notify=lambda title, msg: notes.append(title))
    data = meta.load_meta(path)
    assert data["attempts"] == 1
    assert data["next_retry_at"] > time.time()
    assert len(notes) == 1

    # 退避期内第二次扫描不再重跑、也不再弹通知
    scanner.run_scan(tmp_path, {}, lambda *a, **k: None,
                     notify=lambda title, msg: notes.append(title))
    assert len(notes) == 1
    assert meta.load_meta(path)["attempts"] == 1


def test_success_clears_backoff(tmp_path, monkeypatch):
    path = make_flv(tmp_path)
    meta.update_meta(path, attempts=3, next_retry_at=time.time() - 1,
                     failure_notified_for="analyze_failed")
    monkeypatch.setattr(scanner, "workflow", _FakeWorkflow())
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})
    scanner.run_scan(tmp_path, {}, lambda *a, **k: None)
    data = meta.load_meta(path)
    assert not data.get("attempts") and not data.get("next_retry_at")


class _FakeWorkflow:
    def run(self, info, **kwargs):
        return {"skipped": True}


def test_stuck_analyzing_is_recovered_from_analysis_stage(tmp_path, monkeypatch):
    """卡在「进行中」的判据读 analysis_stage：stage 从来不是 transcribing/analyzing。

    判别点：把 `_recover_stuck` 改回读 stage，这条会红 —— 真崩溃只留
    analysis_stage，场次会永远卡在进行中。
    """
    path = make_flv(tmp_path)
    meta.update_meta(path, analysis_stage="transcribing")
    data = meta.load_meta(path)
    data["updated_at"] = "2000-01-01T00:00:00+00:00"
    meta.save_meta(path, data)
    calls = []
    monkeypatch.setattr(scanner.workflow, "run",
                        lambda *a, **k: calls.append(1) or {})
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})
    scanner.run_scan(tmp_path, {}, lambda *a, **k: None)
    assert calls, "超过 2 小时的分析中应该被重排并重新处理"
    after = meta.load_meta(path)
    assert after["analysis_stage"] == "transcribe_failed"
    assert after.get("stage") is None, "分析轨不得写 stage（两轨抢写会互相覆盖）"


def test_recover_stuck_does_not_write_stage(tmp_path):
    """存量 stage=analyzing 不是真实进度：_recover_stuck 不能拿它开刀。"""
    path = make_flv(tmp_path)
    meta.update_meta(path, stage="analyzing")
    data = meta.load_meta(path)
    data["updated_at"] = "2000-01-01T00:00:00+00:00"
    meta.save_meta(path, data)
    scanner._recover_stuck(path, meta.load_meta(path), lambda *a, **k: None)
    after = meta.load_meta(path)
    assert after["stage"] == "analyzing", "分析轨不写 stage"
    assert after.get("analysis_stage") is None


def test_non_retryable_failure_is_held_not_rescheduled(tmp_path, monkeypatch):
    """业务码拒绝这类失败不许再排下一轮。

    workflow 把 21001/-412 这类确定性失败包成 retryable=False。扫描器原来一律
    调 _record_failure，把 next_retry_at 往后推、下一轮再撞一次同一面墙；
    现在落长 hold（远 next_retry_at + wait_reason），等人工 --reprocess。
    """
    path = make_flv(tmp_path)
    notified = []

    def boom(info, **kwargs):
        raise workflow.WorkflowError("upload", "add: code=21001 参数错误",
                                     retryable=False)

    monkeypatch.setattr(scanner.workflow, "run", boom)
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})

    result = scanner.run_scan(tmp_path, {}, lambda *a, **k: None,
                              notify=lambda title, message: notified.append(title))

    assert result["failed"], "失败仍然要出现在这一轮的失败列表里"
    data = meta.load_meta(path)
    assert data.get("next_retry_at") > time.time() + 30 * 86400, \
        "不可重试的失败要落长 hold，而不是立刻可跑"
    assert "21001" in (data.get("wait_reason") or ""), "hold 原因要写给人看"
    assert not scanner.is_candidate(path, {}), "hold 场次不能再被自动拾起"
    assert "21001" in (data.get("last_error") or "")
    assert notified, "不可重试的失败要通知一次人"


def test_retryable_failure_still_backs_off(tmp_path, monkeypatch):
    path = make_flv(tmp_path)

    def boom(info, **kwargs):
        raise workflow.WorkflowError("upload", "网络抖动")

    monkeypatch.setattr(scanner.workflow, "run", boom)
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})

    scanner.run_scan(tmp_path, {}, lambda *a, **k: None)

    data = meta.load_meta(path)
    assert data.get("next_retry_at") and data.get("attempts") == 1


def test_article_auditing_in_publish_result_is_not_a_failure(tmp_path, monkeypatch):
    """article 结果嵌在 result["publish"] 里：等审核不能记失败、不能改退避。

    判别点：hold 判据只看顶层键时，这个结果会走 _record_failure：attempts+1、
    发「后处理失败」通知、并把 workflow 排好的复查时间覆盖成失败退避。
    """
    path = make_flv(tmp_path)
    scheduled = time.time() + 1234
    notes = []

    def fake_run(info, **kwargs):
        meta.update_meta(path, stage="article_auditing", next_retry_at=scheduled)
        return {"publish": {"auditing": True, "stage": "article_auditing"}}

    monkeypatch.setattr(scanner.workflow, "run", fake_run)
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})

    scanner.run_scan(tmp_path, {}, lambda *a, **k: None,
                     notify=lambda title, message: notes.append(title))

    data = meta.load_meta(path)
    assert not data.get("attempts"), "等审核不是失败"
    assert data.get("next_retry_at") == scheduled, "workflow 排的复查时间不能被退避覆盖"
    assert notes == [], "等审核不该发失败通知"


def test_hold_meta_is_not_a_candidate(tmp_path):
    """hold（远 next_retry_at + wait_reason）的场次不进候选，不再每 300s 空转。"""
    path = make_flv(tmp_path)
    meta.update_meta(path, stage="uploaded", bvid="BV1xx",
                     next_retry_at=time.time() + 30 * 86400,
                     wait_reason="public_visible=false：等人工翻公开")
    assert not scanner.is_candidate(path, {})
    assert scanner.iter_candidates(tmp_path, {}) == []


def test_candidate_deleted_before_processing_is_skipped(tmp_path, monkeypatch):
    """候选生成后 flv 被 cleanup 删掉：返回 skipped，不进 workflow、不重建 meta。"""
    ghost = tmp_path / "测试主播_10005_2026-12-13T15_00_00.flv"
    monkeypatch.setattr(scanner, "iter_candidates", lambda *a, **k: [ghost])
    called = []
    monkeypatch.setattr(scanner.workflow, "run",
                        lambda *a, **k: called.append(1) or {})
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})

    result = scanner.run_scan(tmp_path, {}, lambda *a, **k: None)

    assert called == [], "文件已经不在，不能进 workflow（会抛文件不存在或被重建 meta）"
    assert result["skipped"], "被删的候选要记为 skipped"
    assert not Path(str(ghost) + ".meta.json").exists(), "不能给已删文件重建 meta"


@pytest.mark.parametrize(
    "result, stage_after, expect_failure",
    [
        ({"failed": True, "error": "boom"}, "upload_failed", True),
        ({"pending": True}, "article_pending", False),
        ({"pending": True, "next_retry_at": 1797177600.0}, "article_pending", False),
        ({"deferred": True}, "pending", False),
        ({"auditing": True}, "article_auditing", False),
        ({"canceled": True}, "analyzing", False),
        ({"skipped": "needs_manual"}, "video_rejected", False),
        ({"skipped": True}, "done", False),
    ],
)
def test_result_bookkeeping_branches(tmp_path, monkeypatch, result, stage_after,
                                    expect_failure):
    """扫描器对 workflow 结果的分支判定：只有真失败才记退避。

    fake 原来只返回 {"ok": True}，failed/pending/deferred/auditing/canceled
    五条分支没有任何断言；判错的话「等审核中的场次」会被记成失败、每轮退避，
    或者真的失败被当成功、attempts 清零后无限快重试。
    """
    path = make_flv(tmp_path)

    def fake_run(info, **kwargs):
        fields = {"stage": stage_after}
        if "next_retry_at" in result:
            fields["next_retry_at"] = result["next_retry_at"]
        meta.update_meta(path, **fields)
        return dict(result)

    monkeypatch.setattr(scanner.workflow, "run", fake_run)
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})

    scanner.run_scan(tmp_path, {}, lambda *a, **k: None)

    data = meta.load_meta(path)
    if expect_failure:
        assert data.get("attempts") == 1, "真失败没有记退避"
        assert data.get("next_retry_at")
    elif "next_retry_at" in result:
        # 配额受限：workflow 排好的时间点必须原样保留，不被扫描器的退避覆盖
        assert data.get("next_retry_at") == result["next_retry_at"]
        assert not data.get("attempts")
    elif result.get("skipped") is True:
        assert not data.get("attempts"), "完成的场次不该留退避"
    else:
        assert not data.get("attempts"), "非失败的结果被记成了失败"
        assert not data.get("next_retry_at")


def test_run_scan_room_config_failure_releases_locks(tmp_path, monkeypatch):
    """单个房间的后处理配置坏了，不能泄漏视频锁/主播锁拖死后续扫描。"""
    path = make_flv(tmp_path)
    calls = {"n": 0}
    base = {"candidate_recency_hours": 48, "cleanup_enabled": False,
            "archive_enabled": False}

    def fake_load(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            return dict(base)
        raise FileNotFoundError("room post config missing")

    monkeypatch.setattr(scanner.workflow, "load_config", fake_load)
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})
    result = scanner.run_scan(tmp_path, None, lambda *a, **k: None,
                              post_config_path="/tmp/x.conf")
    assert len(result["failed"]) == 1
    fd, ok = meta.try_lock(path)
    assert ok, "配置加载失败后视频锁没释放"
    meta.release_lock(fd)
    remark_lock = meta.try_remark_lock("测试主播")
    assert remark_lock is not None, "配置加载失败后主播锁没释放"
    meta.release_remark_lock(remark_lock)


def test_run_scan_allowed_pairs_skips_removed_and_renamed_rooms(tmp_path,
                                                               monkeypatch):
    keep = make_flv(tmp_path, remark="测试主播", room="10001",
                    stamp="2026-12-13T14_00_00")
    removed = make_flv(tmp_path, remark="测试主播", room="8888",
                       stamp="2026-12-13T14_01_00")
    renamed = make_flv(tmp_path, remark="旧名", room="10001",
                       stamp="2026-12-13T14_02_00")
    called = []
    monkeypatch.setattr(scanner.workflow, "run",
                        lambda info, **kwargs: called.append(info["file"]) or {})
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})

    scanner.run_scan(tmp_path, {}, lambda *a, **k: None,
                     allowed_pairs={("10001", "测试主播")})

    assert called == [str(keep)], "删除房间或改 remark 的旧稿不能被自动后处理"
    assert removed.exists() and renamed.exists()


def test_run_scan_locked_file_failure_does_not_skip_other_rooms(tmp_path,
                                                                 monkeypatch):
    """一间房的 .meta.lock 打不开（被目录占位等）只跳过它，不能拖垮全局扫描。"""
    bad = make_flv(tmp_path, remark="测试主播", room="10001",
                   stamp="2026-12-13T14_00_00")
    good = make_flv(tmp_path, remark="主播", room="8888",
                    stamp="2026-12-13T14_01_00")
    Path(str(bad) + ".meta.lock").mkdir()
    called = []
    monkeypatch.setattr(scanner.workflow, "run",
                        lambda info, **kwargs: called.append(info["file"]) or {})
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})

    scanner.run_scan(tmp_path, {}, lambda *a, **k: None)

    assert called == [str(good)], "第一个房间锁打不开后，后面的房间没被处理"


def test_run_scan_bad_stage_meta_does_not_skip_other_rooms(tmp_path,
                                                           monkeypatch):
    """一个房间 meta 的 stage 是数组：只跳过它自己，不能中断整轮。"""
    bad = make_flv(tmp_path, remark="测试主播", room="10001",
                   stamp="2026-12-13T14_00_00")
    good = make_flv(tmp_path, remark="主播", room="8888",
                    stamp="2026-12-13T14_01_00")
    meta.save_meta(bad, {"stage": ["done"]})
    called = []
    monkeypatch.setattr(scanner.workflow, "run",
                        lambda info, **kwargs: called.append(info["file"]) or {})
    monkeypatch.setattr(scanner, "_maintenance", lambda *a, **k: {})

    scanner.run_scan(tmp_path, {}, lambda *a, **k: None)

    assert called == [str(good)], "坏 meta 不能饿死其它房间的候选"
    assert bad.exists()
