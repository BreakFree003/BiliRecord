"""崩溃恢复：封口出来的产物按 meta 判断要不要补跑后处理。"""

from bilirec import daemon as daemon_mod


def make_daemon(tmp_path):
    d = object.__new__(daemon_mod.Daemon)
    d.cfg = type("Cfg", (), {
        "post_enabled": True,
        "post_config": "",
        "record_dir": str(tmp_path),
        "rooms": [],
        "notify": False,
    })()
    return d


def test_recovered_product_already_analyzed_is_skipped(tmp_path, monkeypatch):
    from bilirec.post import workflow

    product = tmp_path / "主播_10001_2026-12-08T10_00_00.flv"
    product.write_bytes(b"FLV")
    monkeypatch.setattr(workflow.meta, "load_meta",
                        lambda path: {"stage": "analyzed"})
    called = []
    monkeypatch.setattr(daemon_mod.Daemon, "_post_runner",
                        lambda self, room, remark: called.append)
    make_daemon(tmp_path)._process_recovered(10001, "主播", str(product))
    assert called == []


def test_recovered_product_never_processed_is_postprocessed(tmp_path, monkeypatch):
    from bilirec import record
    from bilirec.post import workflow

    product = tmp_path / "主播_10001_2026-12-08T10_00_00.flv"
    product.write_bytes(b"FLV")
    monkeypatch.setattr(workflow.meta, "load_meta", lambda path: {})
    monkeypatch.setattr(record, "media_duration", lambda path: 65.0)
    got = []

    def fake_runner(self, room, remark):
        assert (room, remark) == (10001, "主播")
        return got.append

    monkeypatch.setattr(daemon_mod.Daemon, "_post_runner", fake_runner)
    make_daemon(tmp_path)._process_recovered(10001, "主播", str(product))
    assert got and got[0]["room"] == "10001"
    assert got[0]["duration"] == "65"
    assert got[0]["file"].endswith(".flv")


def test_unreadable_recovered_product_is_left_for_human(tmp_path, monkeypatch):
    from bilirec import record
    from bilirec.post import workflow

    product = tmp_path / "主播_10001_2026-12-08T10_00_00.flv"
    product.write_bytes(b"FLV")
    monkeypatch.setattr(workflow.meta, "load_meta", lambda path: {})
    monkeypatch.setattr(record, "media_duration",
                        lambda path: (_ for _ in ()).throw(ValueError("bad")))
    called = []
    monkeypatch.setattr(daemon_mod.Daemon, "_post_runner",
                        lambda self, room, remark: called.append)
    make_daemon(tmp_path)._process_recovered(10001, "主播", str(product))
    assert called == []


def test_removed_room_product_is_kept_but_not_processed(tmp_path, monkeypatch):
    """已删除房间的产物只留档，不自动跑后处理。

    封口是保数据，跑 ASR 是花钱。为一个已经删掉的房间花 ASR 的钱，
    得有人明确要求，不能由恢复流程替人决定。反过来，还在配置里的房间必须照跑，
    否则等于把恢复功能关掉了。
    """
    d = make_daemon(tmp_path)
    called = []
    monkeypatch.setattr(d, "_process_recovered",
                        lambda room_id, remark, path: called.append(remark))
    d._dispatch_recovered(
        [(1111, "已删掉的", "/x/a.flv"), (2222, "还在的", "/x/b.flv")],
        {(2222, "还在的")},
    )
    assert called == ["还在的"], f"派发错了：{called}"


def test_recover_all_leaves_configured_rooms_to_their_workers(tmp_path, monkeypatch):
    """配置里的房间由 worker 按 live_time 决定续录或封口，启动恢复不能先切一刀。"""
    from bilirec import daemon as dm

    d = make_daemon(tmp_path)
    d.cfg.rooms = [type("Room", (), {"room_id": 10001, "remark": "测试主播"})()]
    seen = {}

    def fake_recover(record_dir, log, **kwargs):
        seen.update(kwargs)
        return []

    monkeypatch.setattr(dm.record, "recover", fake_recover)
    d._recover_all()
    assert seen["skip_rooms"] == {10001}


def test_recovered_product_runs_as_activity_and_marks_resumable(tmp_path, monkeypatch):
    import threading

    from bilirec.post import activity, job, workflow

    product = tmp_path / "主播_10001_2026-12-08T10_00_00.flv"
    product.write_bytes(b"FLV")
    monkeypatch.setattr(workflow, "load_config", lambda *a, **k: {})
    from bilirec import record

    monkeypatch.setattr(record, "media_duration", lambda path: 65.0)
    started = threading.Event()
    observed = threading.Event()
    release = threading.Event()
    seen = {}

    def fake_job(info, remark, config, log, **kwargs):
        started.set()
        active = activity.active(10001)
        seen["video"] = active[0].video if active else None
        seen["resumable"] = bool(
            (workflow.meta.load_meta(product) or {}).get("session_resumable"))
        seen["notify"] = kwargs.get("notify")
        observed.set()
        release.wait(5)
        return {}

    monkeypatch.setattr(job, "run_job", fake_job)
    make_daemon(tmp_path)._process_recovered(10001, "主播", str(product))
    assert started.wait(2.0), "恢复产物没有进入后处理 job"
    assert observed.wait(2.0), "恢复产物后处理没有进入 job 主体"
    try:
        assert seen["video"] == str(product)
        assert seen["resumable"] is True, "恢复产物也要写续录标记"
        assert seen["notify"] in (None, False)
        assert activity.active(10001)
    finally:
        release.set()
    deadline = __import__("time").monotonic() + 2.0
    while activity.active(10001) and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.01)
    assert not activity.active(10001)


def test_removed_room_with_same_remark_as_kept_room_is_not_processed(
        tmp_path, monkeypatch):
    """删掉 9999 但新房间 1234 也叫「主播」：恢复派发必须按 (room_id, remark)。"""
    d = make_daemon(tmp_path)
    called = []
    monkeypatch.setattr(d, "_process_recovered",
                        lambda room_id, remark, path: called.append(room_id))
    d._dispatch_recovered(
        [("9999", "主播", "/x/a.flv"), ("1234", "主播", "/x/b.flv")],
        {(1234, "主播")},
    )
    assert called == ["1234"]
