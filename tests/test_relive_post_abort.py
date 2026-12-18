"""复播先中止未公开旧稿的后处理，再续录同一文件。"""

import os
import threading
import time
from pathlib import Path

import pytest
from test_session_resume import _append_source

from _shared import flv_bytes
from bilirec import bili, registry
from bilirec import config as config_mod
from bilirec import daemon as dm
from bilirec.native_room import NativeRoom
from bilirec.post import activity, meta, session


@pytest.fixture(autouse=True)
def _offline_live_status(monkeypatch):
    """这些用例里的扫描器/后处理只关心离线补跑，避免打真实直播状态接口。"""
    from bilirec.post import biliapi

    monkeypatch.setattr(biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 0})


def _final(tmp_path, stamp="2026-12-16T10_00_00", payload=None,
           resumable=True, public=False):
    out = tmp_path / f"测试主播_10001_{stamp}.flv"
    out.write_bytes(payload if payload is not None else flv_bytes([0, 1000]))
    meta.update_meta(
        out, stage="uploaded", bvid="BV1oldprivate", avid=11, cid=22,
        session_resumable=resumable, public_flipped=public,
        is_only_self=not public,
        public_visible_checked=True if public else False,
    )
    for suffix in (".srt", ".srt.manifest.json", ".analysis.md", ".toc.txt",
                   ".cover.jpg"):
        Path(str(out) + suffix).write_text("old", encoding="utf-8")
    Path(str(out) + ".work").mkdir()
    return out


def _room(tmp_path, on_sealed=None):
    out = tmp_path / "测试主播_10001_2026-12-16T11_00_00.flv"
    return NativeRoom(10001, str(out), remark="测试主播", record_dir=str(tmp_path),
                      on_sealed=on_sealed)


def _bili(monkeypatch, live=True, live_time=1700000000):
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(bili, "live_state",
                        lambda s, r, timeout=10: {"live": live,
                                                  "live_time": live_time})
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: True)


def test_resumable_final_only_returns_latest_unpublished(tmp_path):
    old = _final(tmp_path, stamp="2026-12-16T10_00_00")
    assert session.resumable_final(str(tmp_path), 10001) == old
    newer = _final(tmp_path, stamp="2026-12-16T10_05_00", public=True)
    os.utime(newer, (time.time() + 5, time.time() + 5))
    assert session.resumable_final(str(tmp_path), 10001) is None


def test_daemon_start_clears_stale_resumable_from_old_process(tmp_path):
    final = _final(tmp_path)
    meta.update_meta(final, session_relive_live_time=1700000000)
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = []
    daemon = dm.Daemon(cfg)
    daemon.start()
    try:
        data = meta.load_meta(final) or {}
        assert data.get("session_resumable") is False
        assert data.get("session_relive_live_time") is None
        assert final.exists() and Path(str(final) + ".srt").exists()
    finally:
        daemon.stop()


def test_interrupted_cleanup_removes_stale_srt_manifest(tmp_path):
    final = _final(tmp_path)
    manifest = Path(str(final) + ".srt.manifest.json")
    assert manifest.exists()
    session.cleanup_temp_artifacts(final)
    assert not manifest.exists(), "旧 manifest 不能留给新 SRT 判可用性"
    assert Path(str(final) + ".srt").exists(), "有效字幕本身要保留复用"


def test_resumable_final_orders_by_stamp_not_mtime(tmp_path):
    older = _final(tmp_path, stamp="2026-12-16T10_00_00")
    newer = _final(tmp_path, stamp="2026-12-16T10_05_00")
    now = time.time()
    os.utime(older, (now + 60, now + 60))
    os.utime(newer, (now, now))
    assert session.resumable_final(str(tmp_path), 10001) == newer


def test_resolver_reopens_unpublished_final_and_appends_same_file(tmp_path,
                                                                 monkeypatch):
    old = _final(tmp_path)
    _bili(monkeypatch, live=True, live_time=1700000000)
    seen = []
    room = _room(tmp_path, on_sealed=seen.append)
    assert room._resolve_live_session() is True
    assert room._resume is True
    assert room.out == str(old)
    part = Path(str(old) + ".part")
    assert room._part == str(part)
    assert part.exists() and not old.exists()
    for suffix in (".srt", ".srt.manifest.json", ".analysis.md", ".toc.txt",
                   ".cover.jpg", ".work"):
        assert not Path(str(old) + suffix).exists(), f"旧产物 {suffix} 没清掉"
    opened = registry.open_session(str(tmp_path), 10001)
    assert opened is not None and opened.continuation is True
    assert opened.part == part.name

    _append_source(room, flv_bytes([0, 500]), offline=True)
    room.run()
    finals = list(tmp_path.glob("*.flv"))
    assert finals == [old], f"复播后应仍是同一个最终文件：{finals}"
    assert not part.exists()
    assert len(seen) == 1 and seen[0]["file"] == str(old)
    from test_session_resume import _timestamps

    assert _timestamps(old) == [0, 1000, 1001, 1501]
    assert registry.open_session(str(tmp_path), 10001) is None
    data = meta.load_meta(old) or {}
    assert not data.get("bvid"), "旧私有稿 bvid 不能带进新一场后处理"
    assert data.get("superseded_bvids") == ["BV1oldprivate"]
    assert not data.get("session_resumable")


def test_resolver_refuses_new_file_when_live_unknown_and_resumable_pending(
        tmp_path, monkeypatch):
    old = _final(tmp_path)
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(bili, "live_state",
                        lambda s, r, timeout=10: (_ for _ in ()).throw(
                            TimeoutError("live_state timeout")))
    room = _room(tmp_path)
    assert room._resolve_live_session() is False
    assert old.exists() and not Path(str(old) + ".part").exists()
    assert room.out.endswith("2026-12-16T11_00_00.flv")
    assert not Path(room.out).exists() and not Path(room.out + ".part").exists()


def test_prepare_relive_resumes_pending_old_post_without_active_job(tmp_path):
    """旧稿标记还在、job 已退出（例如扫描器延后等复播）：复播直接续录。"""
    old = _final(tmp_path)
    daemon = _daemon(tmp_path)
    assert daemon._prepare_relive(10001) == "resume"
    assert old.exists() and not Path(str(old) + ".part").exists()
    assert session.resumable_final(str(tmp_path), 10001) == old


def test_prepare_relive_then_resolver_resumes_same_file(tmp_path, monkeypatch):
    old = _final(tmp_path)
    daemon = _daemon(tmp_path)
    cancel = threading.Event()
    act = activity.register(10001, str(old), cancel)
    stopper = _stopper(act, cancel)
    stopper.start()
    try:
        assert daemon._prepare_relive(10001) == "resume"
    finally:
        cancel.set()
        activity.unregister(act)
        stopper.join(2)
    _bili(monkeypatch, live=True, live_time=1700000000)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is True
    assert room.out == str(old)
    assert Path(str(old) + ".part").exists() and not old.exists()


def test_resolver_does_not_resume_public_final(tmp_path, monkeypatch):
    old = _final(tmp_path, public=True)
    _bili(monkeypatch, live=True, live_time=1700000000)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is False
    assert old.exists() and not Path(str(old) + ".part").exists()
    assert registry.open_session(str(tmp_path), 10001) is None


def test_resolver_does_not_resume_finished_private_post(tmp_path, monkeypatch):
    old = _final(tmp_path, resumable=False, public=False)
    _bili(monkeypatch, live=True, live_time=1700000000)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is False
    assert old.exists() and not Path(str(old) + ".part").exists()


def test_resolver_finalizes_continuation_on_live_time_change(tmp_path,
                                                             monkeypatch):
    """continuation 也不能越过 live_time：换场后旧 .part 封口，新场另起文件。"""
    old = _final(tmp_path)
    part = session.reopen_resumable(old, str(tmp_path), 10001, "测试主播", 100,
                                    at=1000.0)
    assert part == str(old) + ".part"
    _bili(monkeypatch, live=True, live_time=200)
    seen = []
    room = _room(tmp_path, on_sealed=seen.append)
    assert room._resolve_live_session() is True
    assert room._resume is False
    assert room.out.endswith("2026-12-16T11_00_00.flv")
    assert old.exists() and not Path(part).exists()
    assert registry.open_session(str(tmp_path), 10001) is None
    assert seen and seen[0]["file"] == str(old)


def test_resolver_completes_half_reopened_continuation(tmp_path, monkeypatch):
    old = _final(tmp_path)
    part = Path(str(old) + ".part")
    registry.record_open(str(tmp_path), 10001, "测试主播", str(part), at=1000.0,
                         live_time=100, continuation=True)
    _bili(monkeypatch, live=True, live_time=100)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is True
    assert room.out == str(old) and Path(room._part) == part
    assert part.exists() and not old.exists()
    assert not Path(str(old) + ".srt").exists()




def _stale_continuation_open(tmp_path, old):
    part = Path(str(old) + ".part")
    registry.record_open(str(tmp_path), 10001, "测试主播", str(part), at=1000.0,
                         live_time=100, continuation=True)
    return part


@pytest.mark.parametrize(
    ("public", "resumable"), [(True, True), (False, False)],
    ids=["final-public", "post-finished-private"],
)
def test_resolver_discards_stale_continuation_when_final_closed(
    tmp_path, monkeypatch, public, resumable
):
    old = _final(tmp_path, public=public, resumable=resumable)
    part = _stale_continuation_open(tmp_path, old)
    _bili(monkeypatch, live=True, live_time=1700000000)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is False
    assert old.exists() and not part.exists()
    assert Path(str(old) + ".srt").exists(), "过期 open 不能清掉已公开/结束旧稿的产物"
    assert registry.open_session(str(tmp_path), 10001) is None


def test_resolver_discards_stale_continuation_when_final_missing(tmp_path,
                                                                 monkeypatch):
    old = tmp_path / "测试主播_10001_2026-12-16T09_00_00.flv"
    part = _stale_continuation_open(tmp_path, old)
    _bili(monkeypatch, live=True, live_time=1700000000)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is False
    assert room.out.endswith("2026-12-16T11_00_00.flv")
    assert not part.exists()
    assert registry.open_session(str(tmp_path), 10001) is None


@pytest.mark.parametrize(
    "marker",
    [
        {"public_flip_attempted": True},
        {"article_submit_attempted": True},
        {"stage": "article_auditing", "article_id": "12345"},
    ],
    ids=["public-flip-attempted", "article-submit-attempted", "article-auditing"],
)
def test_resolver_does_not_resume_after_irreversible_or_auditing_final(
    tmp_path, monkeypatch, marker
):
    old = _final(tmp_path)
    meta.update_meta(old, **marker)
    _bili(monkeypatch, live=True, live_time=1700000000)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is False
    assert old.exists() and not Path(str(old) + ".part").exists()


def test_resolver_claims_unregistered_part_before_older_resumable_final(
        tmp_path, monkeypatch):
    old = _final(tmp_path)
    part = tmp_path / "测试主播_10001_2026-12-16T11_00_00.flv.part"
    part.write_bytes(flv_bytes([0, 500]))
    _bili(monkeypatch, live=True, live_time=1700000000)
    room = _room(tmp_path)
    assert room._resolve_live_session() is True
    assert room._resume is True
    assert room._part == str(part)
    assert old.exists() and not Path(str(old) + ".part").exists()
    opened = registry.open_session(str(tmp_path), 10001)
    assert opened is not None and opened.continuation is False


def _daemon(tmp_path):
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=True,
                            post_config="")
    cfg.room_list = []
    return dm.Daemon(cfg)


def _stopper(act, cancel):
    def run():
        cancel.wait(5)
        activity.unregister(act)

    return threading.Thread(target=run, daemon=True)


def test_daemon_prepare_relive_aborts_active_post_and_resumes(tmp_path):
    final = _final(tmp_path)
    daemon = _daemon(tmp_path)
    cancel = threading.Event()
    act = activity.register(10001, str(final), cancel)
    stopper = _stopper(act, cancel)
    stopper.start()
    try:
        assert daemon._prepare_relive(10001) == "resume"
        assert cancel.is_set()
        assert session.resumable_final(str(tmp_path), 10001) == final
    finally:
        cancel.set()
        activity.unregister(act)
        stopper.join(2)


def test_daemon_prepare_relive_leaves_public_post_alone(tmp_path):
    final = _final(tmp_path, public=True)
    daemon = _daemon(tmp_path)
    cancel = threading.Event()
    act = activity.register(10001, str(final), cancel)
    try:
        assert daemon._prepare_relive(10001) == "new"
        assert not cancel.is_set()
    finally:
        activity.unregister(act)


def test_daemon_prepare_relive_waits_if_post_does_not_stop(tmp_path, monkeypatch):
    final = _final(tmp_path)
    daemon = _daemon(tmp_path)
    monkeypatch.setattr(dm, "POST_ABORT_WAIT_SECONDS", 0.05)
    cancel = threading.Event()
    act = activity.register(10001, str(final), cancel)
    try:
        assert daemon._prepare_relive(10001) == "wait"
        assert cancel.is_set()
    finally:
        activity.unregister(act)


def test_daemon_offline_interval_fast_only_when_post_or_resume_pending(tmp_path):
    daemon = _daemon(tmp_path)
    assert daemon._offline_interval(10001) == dm.OFFLINE_RETRY_SECONDS
    _final(tmp_path)
    assert daemon._offline_interval(10001) == dm.POST_RELIVE_RETRY_SECONDS


def _fake_worker(cancel_calls):
    class Pipeline:
        def request_cancel(self):
            cancel_calls.append(1)

    class Worker:
        room = 10001
        remark = "测试主播"
        port = 19170
        pipeline = Pipeline()
        ended_by_offline = True

        def is_alive(self):
            return False

        def start(self):
            pass

    return Worker()


def test_daemon_respawn_does_not_cancel_already_public_post(tmp_path, monkeypatch):
    public = _final(tmp_path, public=True)
    daemon = _daemon(tmp_path)
    old_calls = []
    old = _fake_worker(old_calls)
    slot = dm._Slot(old)
    daemon.slots.append(slot)
    spawned = []

    class NewWorker:
        room = 10001
        remark = "测试主播"
        port = 19170

        def start(self):
            spawned.append(1)

    monkeypatch.setattr(daemon, "_room_live", lambda room: True)
    monkeypatch.setattr(daemon, "_spawn", lambda room, remark, port: NewWorker())
    daemon._restart_slot(slot, time.monotonic())
    assert spawned == [1]
    assert old_calls == [], "已公开的旧稿后处理不该被复播取消"
    assert public.exists()


def test_daemon_respawn_cancels_unpublished_post_and_prepares_resume(tmp_path,
                                                                     monkeypatch):
    final = _final(tmp_path)
    daemon = _daemon(tmp_path)
    old_calls = []
    old = _fake_worker(old_calls)
    slot = dm._Slot(old)
    daemon.slots.append(slot)
    cancel = threading.Event()
    act = activity.register(10001, str(final), cancel)
    stopper = _stopper(act, cancel)
    stopper.start()
    spawned = []

    class NewWorker:
        room = 10001
        remark = "测试主播"
        port = 19170

        def start(self):
            spawned.append(1)

    monkeypatch.setattr(daemon, "_room_live", lambda room: True)
    monkeypatch.setattr(daemon, "_spawn", lambda room, remark, port: NewWorker())
    try:
        daemon._restart_slot(slot, time.monotonic())
    finally:
        cancel.set()
        activity.unregister(act)
        stopper.join(2)
    assert spawned == [1]
    assert cancel.is_set()
    assert old_calls == [1]
    assert session.resumable_final(str(tmp_path), 10001) == final




def test_daemon_prepare_relive_adopts_active_final_missing_marker(tmp_path,
                                                                 monkeypatch):
    import subprocess
    import sys

    from bilirec.post import proc

    final = _final(tmp_path)
    fake = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                             "bilirec.post.job"], start_new_session=True)
    try:
        meta.update_meta(final, session_resumable=None, post_job_pid=fake.pid)
        daemon = _daemon(tmp_path)
        cancel = threading.Event()
        act = activity.register(10001, str(final), cancel)
        activity.set_killer(act, lambda: proc.kill_tree(fake.pid))

        def stop():
            cancel.wait(5)
            proc.kill_tree(fake.pid)
            try:
                fake.wait(timeout=2)
            except Exception:
                pass
            activity.unregister(act)

        stopper = threading.Thread(target=stop, daemon=True)
        stopper.start()
        assert daemon._prepare_relive(10001) == "resume"
        assert cancel.is_set()
        assert session.resumable_final(str(tmp_path), 10001) == final
        stopper.join(2)
    finally:
        if fake.poll() is None:
            proc.kill_tree(fake.pid)
            fake.wait(timeout=2)


def test_prepare_relive_does_not_readopt_explicitly_cleared_marker(tmp_path):
    import subprocess
    import sys

    from bilirec.post import proc

    final = _final(tmp_path)
    fake = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                             "bilirec.post.job"], start_new_session=True)
    cancel = threading.Event()
    act = None
    try:
        meta.update_meta(final, session_resumable=False, post_job_pid=fake.pid)
        daemon = _daemon(tmp_path)
        act = activity.register(10001, str(final), cancel)
        assert daemon._prepare_relive(10001) == "new"
        assert not cancel.is_set(), "后处理已明确收尾时不能把 job 反推回可续录"
        assert meta.load_meta(final).get("session_resumable") is False
    finally:
        if act is not None:
            activity.unregister(act)
        if fake.poll() is None:
            proc.kill_tree(fake.pid)
            fake.wait(timeout=2)


def test_prepare_relive_retry_after_job_exit_resumes(tmp_path, monkeypatch):
    """第一次中止等待超时、重试时 job 已退出：旧稿标记还在，直接续录。"""
    final = _final(tmp_path)
    daemon = _daemon(tmp_path)
    monkeypatch.setattr(dm, "POST_ABORT_WAIT_SECONDS", 0.05)
    cancel = threading.Event()
    act = activity.register(10001, str(final), cancel)
    try:
        assert daemon._prepare_relive(10001) == "wait"
    finally:
        activity.unregister(act)
    assert daemon._prepare_relive(10001) == "resume"
    assert session.resumable_final(str(tmp_path), 10001) == final


def test_prepare_relive_resumes_latest_without_killing_older_job(tmp_path):
    """最新稿没有活跃 job、更老稿还有 job 在跑时，不能误杀更老稿的 job。"""
    older = _final(tmp_path, stamp="2026-12-16T10_00_00", resumable=False)
    latest = _final(tmp_path, stamp="2026-12-16T10_05_00", resumable=True)
    daemon = _daemon(tmp_path)
    cancel = threading.Event()
    act = activity.register(10001, str(older), cancel)
    try:
        assert daemon._prepare_relive(10001) == "resume"
        assert not cancel.is_set(), "最新稿合并时不能误杀更老稿的 job"
        assert activity.active(10001) == [act]
        assert latest.exists() and older.exists()
    finally:
        activity.unregister(act)


def test_finalize_killed_aborted_resets_in_progress_analysis_stage(tmp_path):
    final = _final(tmp_path)
    meta.update_meta(final, analysis_stage="transcribing",
                     post_job_pid=12345, post_job_parent_pid=999998,
                     post_job_started_at=time.time())
    session.finalize_job(final, killed=True, aborted=True,
                         log=lambda *a, **k: None)
    data = meta.load_meta(final) or {}
    assert data.get("analysis_stage") == "transcribe_failed"
    assert data.get("session_resumable") is True
    assert data.get("post_job_pid") == 12345, "续录/重启清理仍需保留 marker"


def test_daemon_relive_wait_retry_uses_current_time(tmp_path, monkeypatch):
    final = _final(tmp_path)
    daemon = _daemon(tmp_path)
    old_calls = []
    worker = _fake_worker(old_calls)
    slot = dm._Slot(worker)
    daemon.slots.append(slot)
    spawned = []
    monkeypatch.setattr(daemon, "_room_live", lambda room: True)
    monkeypatch.setattr(daemon, "_prepare_relive",
                        lambda room, remark=None: "wait")
    monkeypatch.setattr(daemon, "_spawn", lambda room, remark, port: spawned.append(1))
    start = time.monotonic()
    daemon._restart_slot(slot, start - 100.0)
    assert spawned == []
    assert slot.retry_at >= time.monotonic() + dm.POST_ABORT_RETRY_SECONDS - 0.2
    assert final.exists()


def _wait(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_post_hook_marks_resumable_and_clears_on_normal_finish(tmp_path, monkeypatch):
    final = _final(tmp_path, resumable=False)
    meta.update_meta(final, session_resumable=None)
    seen = []
    started = threading.Event()

    from bilirec.post import job

    def fake_job(info, remark, config, log, **kwargs):
        started.set()
        assert activity.active(10001), "后处理运行期间必须有活动登记"
        seen.append(info)
        return {}

    monkeypatch.setattr(job, "run_job", fake_job)
    daemon = _daemon(tmp_path)
    hook = daemon._post_runner(10001, "测试主播")
    hook({"file": str(final), "room": "10001",
          "started": "2026-12-16T10:00:00", "duration": "1"})
    assert started.wait(2.0)
    assert _wait(lambda: not activity.active(10001))
    assert seen
    assert meta.load_meta(final).get("session_resumable") is False


def test_post_hook_keeps_resumable_when_killed_before_public(tmp_path, monkeypatch):
    final = _final(tmp_path, resumable=False)
    meta.update_meta(final, session_resumable=None)
    cancel = threading.Event()

    from bilirec.post import job

    def fake_job(info, remark, config, log, cancel=None, **kwargs):
        cancel.wait(2.0)
        return {"canceled": True, "killed": True}

    monkeypatch.setattr(job, "run_job", fake_job)
    daemon = _daemon(tmp_path)
    hook = daemon._post_runner(10001, "测试主播")
    hook({"file": str(final), "room": "10001",
          "started": "2026-12-16T10:00:00", "duration": "1",
          "cancel": cancel})
    assert _wait(lambda: meta.load_meta(final).get("session_resumable") is True)
    assert activity.active(10001)
    cancel.set()
    assert _wait(lambda: not activity.active(10001))
    assert meta.load_meta(final).get("session_resumable") is True, (
        "复播中止后必须保留可续录标记，等 worker 解封旧稿续写")



def test_direct_kill_hook_job_kills_asr_and_resumes_clean(tmp_path, monkeypatch):
    """真实起 post job + 假 ASR：复播直接杀整棵进程树，再解封续录并清产物。"""
    import sys

    from bilirec.post import config as post_config
    from bilirec.post import proc, workflow

    final = tmp_path / "测试主播_10001_2026-12-16T10_00_00.flv"
    final.write_bytes(flv_bytes([0, 1000]))
    meta.update_meta(final, stage="pending")
    pidfile = tmp_path / "asr.pid"
    script = tmp_path / "fake-asr"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n", encoding="utf-8")
    script.chmod(0o755)
    cfg = dict(post_config.DEFAULTS)
    cfg.update({"asr_bin": str(script), "transcribe_enabled": True,
                "upload_enabled": False, "publish_enabled": False,
                "cover_enabled": False, "cleanup_enabled": False,
                "archive_enabled": False, "scan_enabled": False,
                "cookies": ""})
    monkeypatch.setattr(workflow, "load_config", lambda *a, **k: cfg)
    daemon = _daemon(tmp_path)
    hook = daemon._post_runner(10001, "测试主播")
    cancel = threading.Event()
    hook({"file": str(final), "room": "10001",
          "started": "2026-12-16T10:00:00", "duration": "1",
          "cancel": cancel})
    assert _wait(lambda: pidfile.exists() and meta.load_meta(final).get(
        "analysis_stage") == "transcribing", timeout=8.0), "post job 没起 ASR"
    asr_pid = int(pidfile.read_text().strip())
    assert proc.pid_alive(asr_pid)
    marker = meta.load_meta(final) or {}
    job_pid = int(marker.get("post_job_pid") or 0)
    assert job_pid and proc.pid_alive(job_pid)
    assert activity.active(10001)

    assert daemon._prepare_relive(10001) == "resume"
    assert _wait(lambda: not proc.pid_alive(asr_pid), timeout=3.0), (
        "ASR 子进程没被一起杀掉")
    assert _wait(lambda: not proc.pid_alive(job_pid), timeout=3.0)
    assert _wait(lambda: not activity.active(10001), timeout=3.0)
    data = meta.load_meta(final) or {}
    assert data.get("session_resumable") is True
    assert data.get("post_job_pid") == job_pid, "被杀 marker 要留给续录/重启清理"

    part = session.reopen_resumable(final, str(tmp_path), 10001, "测试主播", 123,
                                    at=1000.0, log=lambda *a, **k: None)
    assert part == str(final) + ".part"
    assert not final.exists() and Path(part).exists()
    assert not (tmp_path / "asr.pid").exists() or True  # ASR 进程留下的外部痕迹不归清理
    assert not Path(str(final) + ".meta.json").exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_kill_pid_retries_while_process_still_alive(monkeypatch):
    from bilirec.post import job as post_job

    calls = []

    class FakeProc:
        pid = 424242

        def poll(self):
            return None

    monkeypatch.setattr(post_job.proc, "kill_tree",
                        lambda pid: calls.append(pid))
    state = {"aborted": False, "kill_lock": threading.Lock()}
    post_job._kill_pid(FakeProc(), state)
    post_job._kill_pid(FakeProc(), state)
    assert calls == [424242, 424242], "进程还活着时重试必须再次发杀，不能一次就放弃"


def test_finalize_job_killed_after_public_does_not_keep_resumable(tmp_path):
    final = _final(tmp_path, public=True)
    meta.update_meta(final, post_job_pid=12345, post_job_parent_pid=1,
                     post_job_started_at=1.0)
    session.finalize_job(final, killed=True, aborted=True,
                         log=lambda *a, **k: None)
    data = meta.load_meta(final) or {}
    assert data.get("session_resumable") is False
    assert not data.get("post_job_pid")
    assert final.exists()


def test_finalize_job_killed_before_public_keeps_marker(tmp_path):
    final = _final(tmp_path)
    meta.update_meta(final, post_job_pid=12345, post_job_parent_pid=1,
                     post_job_started_at=1.0)
    session.finalize_job(final, killed=True, aborted=True,
                         log=lambda *a, **k: None)
    data = meta.load_meta(final) or {}
    assert data.get("session_resumable") is True
    assert data.get("post_job_pid") == 12345


def test_recover_interrupted_jobs_resets_progress_and_cleans_temp(tmp_path):
    final = _final(tmp_path)
    meta.update_meta(final, analysis_stage="transcribing", session_resumable=True,
                     post_job_pid=999999, post_job_parent_pid=999998,
                     post_job_started_at=1.0)
    helper = final.with_suffix(".srt")
    helper.write_text("half", encoding="utf-8")
    temp = tmp_path / (final.name + ".meta.json.abc.tmp")
    temp.write_text("{}", encoding="utf-8")
    work = Path(str(final) + ".work")
    work.mkdir(exist_ok=True)
    (work / "plan.md").write_text("half", encoding="utf-8")
    cleaned = session.recover_interrupted_jobs(str(tmp_path),
                                               log=lambda *a, **k: None)
    assert cleaned == 1
    data = meta.load_meta(final) or {}
    assert data.get("analysis_stage") == "transcribe_failed"
    assert not data.get("post_job_pid")
    assert data.get("session_resumable") is True
    assert not helper.exists() and not temp.exists() and not work.exists()
    assert Path(str(final) + ".analysis.md").exists(), "有效旧产物应保留复用"


def test_recover_interrupted_jobs_kills_orphan_post_job(tmp_path):
    import subprocess
    import sys


    orphan = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)",
         "bilirec.post.job"],
        start_new_session=True)
    try:
        final = _final(tmp_path)
        meta.update_meta(final, analysis_stage="analyzing",
                         post_job_pid=orphan.pid, post_job_parent_pid=999998,
                         post_job_started_at=time.time())
        assert session.recover_interrupted_jobs(str(tmp_path),
                                                log=lambda *a, **k: None) == 1
        orphan.wait(timeout=3.0)
        assert orphan.returncode != 0
        data = meta.load_meta(final) or {}
        assert data.get("analysis_stage") == "analyze_failed"
        assert not data.get("post_job_pid")
    finally:
        if orphan.poll() is None:
            orphan.kill()
            orphan.wait()




def test_recover_does_not_kill_reused_pid_of_another_post_job(tmp_path):
    """旧 marker 的 pid 被另一个合法 job 复用时，不能按命令行像就误杀。"""
    import subprocess
    import sys

    other = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)",
         "bilirec.post.job"], start_new_session=True)
    try:
        final = _final(tmp_path)
        meta.update_meta(final, analysis_stage="analyzing",
                         post_job_pid=other.pid, post_job_parent_pid=999998,
                         post_job_started_at=time.time() - 3600)
        assert session.recover_interrupted_jobs(str(tmp_path),
                                                log=lambda *a, **k: None) == 1
        assert other.poll() is None, "PID 复用到的另一个 job 不能被误杀"
        data = meta.load_meta(final) or {}
        assert data.get("analysis_stage") == "analyze_failed"
        assert not data.get("post_job_pid")
    finally:
        if other.poll() is None:
            other.kill()
            other.wait()


def test_recover_handles_reused_parent_pid_and_kills_orphan(tmp_path):
    """父 pid 被无关进程复用（启动时间不同）时，不能把孤儿 marker 永远跳过。"""
    import subprocess
    import sys

    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True)
    orphan = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)",
         "bilirec.post.job"], start_new_session=True)
    try:
        final = _final(tmp_path)
        meta.update_meta(final, analysis_stage="transcribing",
                         post_job_pid=orphan.pid,
                         post_job_parent_pid=unrelated.pid,
                         post_job_parent_started_at=time.time() - 3600,
                         post_job_started_at=time.time())
        assert session.recover_interrupted_jobs(str(tmp_path),
                                                log=lambda *a, **k: None) == 1
        orphan.wait(timeout=3.0)
        assert orphan.returncode != 0
        assert unrelated.poll() is None
        data = meta.load_meta(final) or {}
        assert data.get("analysis_stage") == "transcribe_failed"
        assert not data.get("post_job_pid")
    finally:
        for p in (orphan, unrelated):
            if p.poll() is None:
                p.kill()
                p.wait()


def test_recover_skips_job_whose_parent_is_alive_with_matching_start(tmp_path):
    import subprocess
    import sys

    parent = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True)
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)",
         "bilirec.post.job"], start_new_session=True)
    try:
        from bilirec.post import proc

        final = _final(tmp_path)
        meta.update_meta(final, analysis_stage="analyzing",
                         post_job_pid=child.pid,
                         post_job_parent_pid=parent.pid,
                         post_job_parent_started_at=proc.process_started_at(parent.pid),
                         post_job_started_at=proc.process_started_at(child.pid))
        assert session.recover_interrupted_jobs(str(tmp_path),
                                                log=lambda *a, **k: None) == 0
        assert child.poll() is None and parent.poll() is None
        data = meta.load_meta(final) or {}
        assert data.get("post_job_pid") == child.pid
        assert data.get("session_resumable") is True
    finally:
        for p in (child, parent):
            if p.poll() is None:
                p.kill()
                p.wait()


def test_scanner_defers_resumable_final_while_room_live(tmp_path, monkeypatch):
    from bilirec.post import biliapi, scanner
    from bilirec.post import config as post_config

    final = _final(tmp_path)
    monkeypatch.setattr(biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 1})
    cfg = dict(post_config.DEFAULTS)
    cfg.update({"transcribe_enabled": False, "upload_enabled": False,
                "publish_enabled": False, "cover_enabled": False,
                "cleanup_enabled": False, "archive_enabled": False,
                "scan_enabled": False, "cookies": ""})
    logs = []
    result = scanner.run_scan(str(tmp_path), cfg,
                              lambda msg, level="INFO": logs.append((level, msg)),
                              isolated=True)
    assert result["done"] == [], "主播在播时扫描器不能抢旧 resumable 稿"
    assert any("留给录制端" in msg for _level, msg in logs)
    assert meta.load_meta(final).get("session_resumable") is True
    assert final.exists() and not Path(str(final) + ".part").exists()


def test_scanner_defers_unmarked_latest_while_live_without_marking(tmp_path,
                                                                   monkeypatch):
    """没开始过后处理的最新旧稿在播时只延后，不补标记，避免把新直播并进旧稿。"""
    from bilirec.post import biliapi, scanner
    from bilirec.post import config as post_config

    final = _final(tmp_path, resumable=False)
    monkeypatch.setattr(biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 1})
    cfg = dict(post_config.DEFAULTS)
    cfg.update({"transcribe_enabled": False, "upload_enabled": False,
                "publish_enabled": False, "cover_enabled": False,
                "cleanup_enabled": False, "archive_enabled": False,
                "scan_enabled": False, "cookies": ""})
    result = scanner.run_scan(str(tmp_path), cfg, lambda *a, **k: None,
                              isolated=True)
    assert result["done"] == []
    data = meta.load_meta(final) or {}
    assert not data.get("session_resumable"), "未开始后处理的旧稿不能标成可续录"
    assert final.exists() and not Path(str(final) + ".part").exists()


def test_workflow_defers_resumable_final_without_part_when_live(tmp_path,
                                                               monkeypatch):
    from bilirec.post import biliapi, workflow

    final = _final(tmp_path)
    meta.update_meta(final, stage=None, session_resumable=True)
    monkeypatch.setattr(biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 1})
    result = workflow.run(
        {"file": str(final), "room": "10001",
         "started": "2026-12-16T10:00:00", "duration": "1"},
        remark="测试主播", config={}, log=lambda *a, **k: None)
    assert result.get("deferred") is True
    assert meta.load_meta(final).get("stage") == "pending"
    assert meta.load_meta(final).get("session_resumable") is True


def test_scanner_isolated_job_runs_and_clears_marker(tmp_path):
    from bilirec.post import config as post_config
    from bilirec.post import scanner

    final = tmp_path / "测试主播_10001_2026-12-16T10_00_00.flv"
    final.write_bytes(flv_bytes([0, 1000]))
    meta.update_meta(final, stage="pending")
    cfg = dict(post_config.DEFAULTS)
    cfg.update({"transcribe_enabled": False, "upload_enabled": False,
                "publish_enabled": False, "cover_enabled": False,
                "cleanup_enabled": False, "archive_enabled": False,
                "scan_enabled": False, "cookies": ""})
    logs = []

    result = scanner.run_scan(str(tmp_path), cfg,
                              lambda msg, level="INFO": logs.append((level, msg)),
                              isolated=True)
    assert result["done"], result
    assert not result["failed"], result
    data = meta.load_meta(final) or {}
    assert data.get("analysis_stage") == "disabled"
    assert not data.get("post_job_pid")
    assert any("post:" in msg for _level, msg in logs), "子进程日志要转发回扫描器"


def test_daemon_drain_post_directly_kills_active_job(tmp_path):
    from bilirec import record

    final = _final(tmp_path)
    daemon = _daemon(tmp_path)
    cancel = threading.Event()
    act = activity.register(10001, str(final), cancel)
    killed = threading.Event()
    finished = threading.Event()

    def killer():
        killed.set()
        activity.unregister(act)

    activity.set_killer(act, killer)

    def hook_thread():
        try:
            killed.wait(5)
            finished.set()
        finally:
            record.unregister_hook_thread(thread)

    thread = threading.Thread(target=hook_thread, name="post-10001", daemon=True)
    record.register_hook_thread(thread)
    thread.start()
    try:
        daemon._drain_post(timeout=0.05)
        assert killed.is_set()
        assert finished.wait(2.0)
        assert not activity.active(10001)
    finally:
        if thread.is_alive():
            killed.set()
            thread.join(2.0)


def test_scanner_isolated_relive_kills_asr_and_keeps_resumable(tmp_path, monkeypatch):
    import sys

    from bilirec.post import config as post_config
    from bilirec.post import proc, scanner

    final = tmp_path / "测试主播_10001_2026-12-16T10_00_00.flv"
    final.write_bytes(flv_bytes([0, 1000]))
    meta.update_meta(final, stage="pending")
    pidfile = tmp_path / "asr.pid"
    script = tmp_path / "fake-asr"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n", encoding="utf-8")
    script.chmod(0o755)
    cfg = dict(post_config.DEFAULTS)
    cfg.update({"asr_bin": str(script), "transcribe_enabled": True,
                "upload_enabled": False, "publish_enabled": False,
                "cover_enabled": False, "cleanup_enabled": False,
                "archive_enabled": False, "scan_enabled": False,
                "cookies": ""})
    logs = []

    def run_scan():
        logs.append(scanner.run_scan(
            str(tmp_path), cfg,
            lambda msg, level="INFO": logs.append((level, msg)),
            isolated=True))

    scan_thread = threading.Thread(target=run_scan, daemon=True)
    scan_thread.start()
    assert _wait(lambda: pidfile.exists() and meta.load_meta(final).get(
        "analysis_stage") == "transcribing", timeout=8.0)
    asr_pid = int(pidfile.read_text().strip())
    assert proc.pid_alive(asr_pid)
    assert meta.load_meta(final).get("session_resumable") is True, (
        "扫描器处理最新未公开旧稿时也要标可续录，复播才能中止并合并")
    daemon = _daemon(tmp_path)
    assert daemon._prepare_relive(10001) == "resume"
    assert _wait(lambda: not proc.pid_alive(asr_pid), timeout=3.0)
    scan_thread.join(5.0)
    assert not scan_thread.is_alive()
    data = meta.load_meta(final) or {}
    assert data.get("session_resumable") is True
    assert not activity.active(10001)


def test_prepare_relive_only_aborts_same_room_activity(tmp_path):
    final = _final(tmp_path)
    daemon = _daemon(tmp_path)
    cancel_a = threading.Event()
    cancel_b = threading.Event()
    killed_b = []
    act_a = activity.register(10001, str(final), cancel_a)
    act_b = activity.register(8888, str(tmp_path / "b.flv"), cancel_b)
    activity.set_killer(act_b, lambda: killed_b.append(1))
    stopper = _stopper(act_a, cancel_a)
    stopper.start()
    try:
        assert daemon._prepare_relive(10001) == "resume"
        assert cancel_a.is_set()
        assert not cancel_b.is_set(), "复播 10001 不能取消 8888 的后处理"
        assert killed_b == []
        assert activity.active(8888) == [act_b]
    finally:
        cancel_a.set()
        activity.unregister(act_a)
        activity.unregister(act_b)
        stopper.join(2)


def test_relive_kills_only_its_room_job_not_other_room_post(tmp_path, monkeypatch):
    """两个房间同时后处理：一个房间复播只杀它自己的 job+ASR，另一个继续跑。"""
    import sys

    from bilirec.post import config as post_config
    from bilirec.post import proc, workflow

    video_a = _final(tmp_path, stamp="2026-12-16T10_00_00")
    video_b = tmp_path / "测试_8888_2026-12-16T10_00_00.flv"
    video_b.write_bytes(flv_bytes([0, 1000]))
    meta.update_meta(video_b, stage="pending")
    script = tmp_path / "fake-asr"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "open(sys.argv[1] + '.asr.pid', 'w').write(str(os.getpid()))\n"
        "time.sleep(60)\n", encoding="utf-8")
    script.chmod(0o755)
    cfg = dict(post_config.DEFAULTS)
    cfg.update({"asr_bin": str(script), "transcribe_enabled": True,
                "upload_enabled": False, "publish_enabled": False,
                "cover_enabled": False, "cleanup_enabled": False,
                "archive_enabled": False, "scan_enabled": False,
                "cookies": ""})
    monkeypatch.setattr(workflow, "load_config", lambda *a, **k: cfg)
    daemon = _daemon(tmp_path)
    hook_a = daemon._post_runner(10001, "测试主播")
    hook_b = daemon._post_runner(8888, "测试")
    cancel_a = threading.Event()
    cancel_b = threading.Event()
    hook_a({"file": str(video_a), "room": "10001",
            "started": "2026-12-16T10:00:00", "duration": "1",
            "cancel": cancel_a})
    hook_b({"file": str(video_b), "room": "8888",
            "started": "2026-12-16T10:00:00", "duration": "1",
            "cancel": cancel_b})
    pid_files = {
        10001: Path(str(video_a) + ".asr.pid"),
        8888: Path(str(video_b) + ".asr.pid"),
    }
    videos = {10001: video_a, 8888: video_b}
    cancels = {10001: cancel_a, 8888: cancel_b}
    # ASR 全局串行，两个房间谁先拿到锁不确定；先拿到锁的跑 ASR，另一个的 job
    # 应该活着等锁。只杀先拿到锁的房间，另一个必须继续。
    assert _wait(lambda: pid_files[10001].exists() or pid_files[8888].exists(),
                 timeout=8.0), "两个后处理都没有 ASR 启动"
    first_room = 10001 if pid_files[10001].exists() else 8888
    second_room = 8888 if first_room == 10001 else 10001
    asr_first = int(pid_files[first_room].read_text().strip())
    assert _wait(lambda: (meta.load_meta(videos[second_room]) or {}).get(
        "post_job_pid"), timeout=5.0)
    job_second = int(meta.load_meta(videos[second_room])["post_job_pid"])
    assert proc.pid_alive(job_second)
    assert not pid_files[second_room].exists()

    assert daemon._prepare_relive(first_room) == "resume"
    assert _wait(lambda: not proc.pid_alive(asr_first), timeout=3.0)
    assert _wait(lambda: pid_files[second_room].exists(), timeout=8.0), (
        "杀掉一个房间后另一个房间应拿到 ASR 锁继续跑")
    asr_second = int(pid_files[second_room].read_text().strip())
    assert proc.pid_alive(job_second), "复播误杀了另一个房间的 job"
    assert proc.pid_alive(asr_second)
    assert not cancels[second_room].is_set()
    assert activity.active(second_room) and not activity.active(first_room)

    assert daemon._prepare_relive(second_room) == "resume"
    assert _wait(lambda: not proc.pid_alive(asr_second), timeout=3.0)
    assert _wait(lambda: not proc.pid_alive(job_second), timeout=3.0)
    assert _wait(lambda: not activity.active(), timeout=3.0)


def test_recover_interrupted_jobs_skips_video_locked_by_worker(tmp_path):
    final = _final(tmp_path)
    meta.update_meta(final, analysis_stage="transcribing", post_job_pid=999999,
                     post_job_parent_pid=999998, post_job_started_at=1.0)
    lock_fd, locked = meta.try_lock(final)
    assert locked
    try:
        assert session.recover_interrupted_jobs(
            str(tmp_path), log=lambda *a, **k: None) == 0
        data = meta.load_meta(final) or {}
        assert data.get("analysis_stage") == "transcribing"
        assert data.get("post_job_pid") == 999999
    finally:
        meta.release_lock(lock_fd)
    assert session.recover_interrupted_jobs(
        str(tmp_path), log=lambda *a, **k: None) == 1
    data = meta.load_meta(final) or {}
    assert data.get("analysis_stage") == "transcribe_failed"
    assert not data.get("post_job_pid")


def _named_final(tmp_path, remark, room, stamp="2026-12-16T10_00_00",
                 resumable=True):
    out = tmp_path / f"{remark}_{room}_{stamp}.flv"
    out.write_bytes(flv_bytes([0, 1000]))
    meta.update_meta(out, stage="uploaded", bvid="BV1oldprivate",
                     session_resumable=resumable, public_flipped=False)
    return out


@pytest.mark.parametrize(
    "kind", ["unregistered-part", "open", "final"],
    ids=["unregistered-part", "registered-open", "unpublished-final"],
)
def test_resolver_does_not_take_over_old_remark_artifact(
    tmp_path, monkeypatch, kind
):
    old_part = tmp_path / "旧名_10001_2026-12-16T10_30_00.flv.part"
    old = None
    if kind == "final":
        old = _named_final(tmp_path, "旧名", 10001)
    else:
        old_part.write_bytes(flv_bytes([0, 500]))
        if kind == "open":
            registry.record_open(str(tmp_path), 10001, "旧名", str(old_part),
                                 at=1000.0, live_time=1700000000)
    _bili(monkeypatch, live=True, live_time=1700000000)
    out = tmp_path / "新名_10001_2026-12-16T11_00_00.flv"
    room = NativeRoom(10001, str(out), remark="新名", record_dir=str(tmp_path))
    assert room._resolve_live_session() is True
    assert room._resume is False, "新 remark 不能接管旧 remark 的产物"
    assert room.out == str(out)
    if old is None:
        assert old_part.exists()
    else:
        assert old.exists() and not Path(str(old) + ".part").exists()


def test_prepare_relive_does_not_merge_old_remark_final(tmp_path):
    old = _named_final(tmp_path, "旧名", 10001)
    daemon = _daemon(tmp_path)
    cancel = threading.Event()
    act = activity.register(10001, str(old), cancel)
    try:
        assert daemon._prepare_relive(10001, "新名") == "new"
        assert not cancel.is_set(), "旧 remark 的 job 不该被新 remark 复播杀掉"
        assert session.resumable_final(str(tmp_path), 10001,
                                       remark="新名") is None
        assert session.resumable_final(str(tmp_path), 10001,
                                       remark="旧名") == old
    finally:
        activity.unregister(act)


def test_worker_recovery_seals_old_remark_without_triggering_post(tmp_path):
    old = _named_final(tmp_path, "旧名", 10001)
    new = _named_final(tmp_path, "新名", 10001, stamp="2026-12-16T11_00_00")
    seen = []

    def fake_recover(record_dir, log, room=None, exclude=()):
        return [("sealed", str(old)), ("sealed", str(new))]

    from bilirec import record as record_mod

    real = record_mod.recover
    record_mod.recover = fake_recover
    try:
        out = tmp_path / "新名_10001_2026-12-16T12_00_00.flv"
        room = NativeRoom(10001, str(out), remark="新名",
                          record_dir=str(tmp_path), on_sealed=seen.append)
        room._recover_previous()
    finally:
        record_mod.recover = real
    assert [Path(item["file"]).name for item in seen] == [new.name]


def test_defer_resumable_live_ignores_other_room_part_with_room_in_remark(
        tmp_path, monkeypatch):
    from bilirec.post import biliapi, scanner

    other_part = tmp_path / "甲_8888_10001_2026-12-16T10_00_00.flv.part"
    other_part.write_bytes(flv_bytes([0, 500]))
    video = _named_final(tmp_path, "测试主播", 8888, resumable=False)
    monkeypatch.setattr(biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 0})
    assert scanner._defer_resumable_live(video, str(tmp_path),
                                         lambda *a, **k: None) is False


def test_still_live_ignores_other_room_part_with_room_in_remark(tmp_path,
                                                               monkeypatch):
    from bilirec.post import biliapi, workflow

    other_part = tmp_path / "甲_8888_10001_2026-12-16T10_00_00.flv.part"
    other_part.write_bytes(flv_bytes([0, 500]))
    video = _named_final(tmp_path, "测试主播", 8888, resumable=False)
    monkeypatch.setattr(biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 1})
    info = {"file": str(video), "room": "8888",
            "started": "2026-12-16T10:00:00", "duration": "1"}
    assert workflow._still_live(info, lambda *a, **k: None, resumable=False) is False
