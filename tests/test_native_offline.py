"""下播判定：连续两次未开播，或报在播但只有 HLS/无 FLV（舰长等）才收尾；源站抽风不能提前切。"""

import threading
import time

from bilirec import bili
from bilirec import native_room as nr
from bilirec.native_room import NativeRoom


def _room(tmp_path):
    return NativeRoom(10001, str(tmp_path / "a.flv"), remark="测试主播")


def _stub(monkeypatch, live, flv=True):
    calls = []
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())

    def fake_live(session, room_id):
        calls.append(room_id)
        return live

    monkeypatch.setattr(bili, "live_status", fake_live)
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: flv)
    return calls


def test_one_probe_decides_offline(tmp_path, monkeypatch):
    """断流后查一次就下判断，不等到 60 秒后。中间隔 2 秒再确认一次，防接口抽风。"""
    monkeypatch.setattr("bilirec.native_room.OFFLINE_CONFIRM_DELAY", 0)
    room = _room(tmp_path)
    calls = _stub(monkeypatch, live=False)
    room._probe_live()
    assert len(calls) == 2, "要隔 2 秒再确认一次，不能只信一次返回"
    assert room._offline_confirmed() is True, "确认后应当立刻收尾，不再等下一轮"


def test_second_probe_rescues_a_blip(tmp_path, monkeypatch):
    """接口瞬时返回 0 又恢复：不能因此把还在播的一场切开。"""
    monkeypatch.setattr("bilirec.native_room.OFFLINE_CONFIRM_DELAY", 0)
    room = _room(tmp_path)
    answers = [False, True]
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(bili, "live_status", lambda s, r: answers.pop(0))
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: True)
    room._probe_live()
    assert room._offline_confirmed() is False


def test_probe_runs_off_the_reconnect_loop(tmp_path, monkeypatch):
    """查状态要过网络：不能把它放在重连循环里，否则 stop 要等 HTTP 超时。"""
    room = _room(tmp_path)
    release = threading.Event()
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(bili, "live_status",
                        lambda s, r: (release.wait(2.0), False)[1])
    started = time.monotonic()
    assert room._offline_confirmed() is False
    assert time.monotonic() - started < 0.2, "查直播状态把重连循环卡住了"
    release.set()
    _settle(room)
    assert room._probing is False, "后台探针结束后没清标志，会留下 live-probe-10001 线程"


def _settle(room):
    for _ in range(300):
        if not room._probing:
            return
        time.sleep(0.01)


def test_checks_are_rate_limited(tmp_path, monkeypatch):
    """还在播但源站抽风时，1 秒一次的重连循环不能每次都打接口。"""
    room = _room(tmp_path)
    calls = _stub(monkeypatch, live=True)
    for _ in range(3):
        room._offline_confirmed()
        _settle(room)
    assert len(calls) == 1, f"30 秒内不该重复查，实际查了 {len(calls)} 次"


def test_live_stream_is_never_ended(tmp_path, monkeypatch):
    """源站挂了但主播还在播：live_status 仍是 1，不能收尾。"""
    room = _room(tmp_path)
    _stub(monkeypatch, live=True)
    for _ in range(5):
        room._probe_live()
        assert room._offline_confirmed() is False
        room._last_offline_check = 0.0
        room._probing = False
    assert room._ended_by_offline is False


def test_live_but_hls_only_is_treated_as_offline(tmp_path, monkeypatch):
    """报在播但只有 HLS/无 FLV（舰长等）：连续两次确认后按已下播收尾。"""
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    room = _room(tmp_path)
    calls = _stub(monkeypatch, live=True, flv=False)
    flv_calls = []
    monkeypatch.setattr(bili, "flv_available",
                        lambda *a, **k: flv_calls.append(1) or False)
    room._probe_live()
    assert len(calls) == 2 and len(flv_calls) == 2
    assert room._offline_hits == 1
    assert room._offline_confirmed() is True
    assert room._ended_by_offline is False, "等源循环看到确认结果再封口"


def test_hls_probe_then_normal_flv_does_not_end_session(tmp_path, monkeypatch):
    """一次探到 HLS、两秒后恢复 FLV：只是接口抖动，不能切场。"""
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    room = _room(tmp_path)
    _stub(monkeypatch, live=True)
    answers = [False, True]
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: answers.pop(0))
    room._probe_live()
    assert room._offline_hits == 0
    assert room._offline_confirmed() is False


def test_live_but_flv_probe_unknown_keeps_recording(tmp_path, monkeypatch):
    """FLV 可录性查不清时按未知继续重连，不能当成下播。"""
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    room = _room(tmp_path)
    _stub(monkeypatch, live=True, flv=None)
    room._probe_live()
    assert room._offline_hits == 0
    assert room._offline_confirmed() is False


def test_live_check_failure_keeps_recording(tmp_path, monkeypatch):
    """查不到状态一律当还在播：宁可多试，不能因为接口抖动把一场切了。"""
    room = _room(tmp_path)
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())

    def boom(session, room_id):
        raise RuntimeError("网络挂了")

    monkeypatch.setattr(bili, "live_status", boom)
    for _ in range(3):
        room._probe_live()
        assert room._offline_confirmed() is False
        room._last_offline_check = 0.0
        room._probing = False


def test_missing_live_status_field_is_unknown_not_offline(tmp_path, monkeypatch):
    """200 + code 0 但缺 live_status：不能当成下播，连续两次会误收这一场。"""
    room = _room(tmp_path)
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(
        bili, "_get_json",
        lambda *a, **k: {"code": 0, "data": {"room_id": 10001}})
    room._probe_live()
    assert room._offline_hits == 0
    assert room._probing is False
    room._last_offline_check = 0.0
    room._probing = False
    room._probe_live()
    assert room._offline_hits == 0
    assert room._offline_confirmed() is False


def test_daemon_waits_for_relive_instead_of_reopening(tmp_path, monkeypatch):
    """下播后 worker 退出不是崩溃：没复播就别重开，否则一场接一场开空录音。"""
    from bilirec import config as config_mod
    from bilirec import daemon as dm

    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = []
    daemon = dm.Daemon(cfg)

    class DeadWorker:
        room = 10001
        remark = "测试主播"
        port = 19170
        ended_by_offline = True

        def is_alive(self):
            return False

    daemon.slots.append(dm._Slot(DeadWorker()))
    monkeypatch.setattr(daemon, "_room_live", lambda room_id: False)
    daemon._restart_dead(time.monotonic())
    slot = daemon.slots[0]
    assert slot.worker.ended_by_offline is True, "没复播就重开了 worker"
    assert slot.retry_at > time.monotonic(), "要留出再查一次的间隔"


def test_daemon_restarts_as_soon_as_streamer_is_back(tmp_path, monkeypatch):
    from bilirec import config as config_mod
    from bilirec import daemon as dm

    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = []
    daemon = dm.Daemon(cfg)

    class DeadWorker:
        room = 10001
        remark = "测试主播"
        port = 19170
        ended_by_offline = True

        def is_alive(self):
            return False

    dead = DeadWorker()
    daemon.slots.append(dm._Slot(dead))
    monkeypatch.setattr(daemon, "_room_live", lambda room_id: True)
    # 只验证「复播后立刻拉起新 worker」的判定；不让真实 NativeWorker 线程去连 10001，
    # 否则这条单测会真开录并留下一个持续到 pytest 进程退出的 room-10001 线程。
    started = []
    monkeypatch.setattr(dm.NativeWorker, "start", lambda self: started.append(self))
    now = time.monotonic()
    daemon._restart_dead(now)
    slot = daemon.slots[0]
    assert slot.worker is not dead, "复播了要换一个新的 worker"
    assert isinstance(slot.worker, dm.NativeWorker)
    assert started == [slot.worker], "复播后新 worker 没有启动"
    assert slot.retry_at <= now, "复播了应当立刻开录，不要退避"


def _offline_daemon(tmp_path):
    from bilirec import config as config_mod
    from bilirec import daemon as dm

    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = []
    daemon = dm.Daemon(cfg)

    class DeadWorker:
        room = 10001
        remark = "测试主播"
        port = 19170
        ended_by_offline = True

        def is_alive(self):
            return False

    daemon.slots.append(dm._Slot(DeadWorker()))
    return daemon, dm


def test_idle_room_polls_once_a_minute(tmp_path, monkeypatch):
    """空闲未开播只有一种节奏：每 60 秒探一次，不再有下播后的 5 秒快探窗口。"""
    daemon, dm = _offline_daemon(tmp_path)
    logs = []
    monkeypatch.setattr(dm, "log", lambda msg, level="INFO": logs.append((msg, level)))
    monkeypatch.setattr(daemon, "_room_live", lambda room_id: False)
    now = time.monotonic()
    daemon._restart_dead(now)
    slot = daemon.slots[0]
    assert slot.retry_at - now == dm.OFFLINE_RETRY_SECONDS
    assert slot.retry_at - now == 60.0
    later = slot.retry_at + 0.01
    daemon._restart_dead(later)
    assert abs(slot.retry_at - later - 60.0) < 1e-6
    assert sum("已下播" in msg for msg, _ in logs) == 1, "空闲轮询每秒都刷同一条下播日志"


def test_stale_probe_after_reconnect_is_ignored_and_keeps_new_probe_state(
        tmp_path, monkeypatch):
    """重连作废旧 probe：迟到的未开播不能写 hits，也不能清掉新一轮 probe 标志。"""
    monkeypatch.setattr(nr, "OFFLINE_CONFIRM_DELAY", 0)
    room = _room(tmp_path)
    old_started = threading.Event()
    old_release = threading.Event()
    old_done = threading.Event()
    new_started = threading.Event()
    new_release = threading.Event()
    new_done = threading.Event()
    calls = []

    def fake_query():
        calls.append(1)
        count = len(calls)
        if count == 1:
            old_started.set()
            old_release.wait(5.0)
            return False
        if count == 2:
            new_started.set()
            new_release.wait(5.0)
            return True
        return False

    monkeypatch.setattr(room, "_query_live", fake_query)
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: True)
    orig_probe = room._probe_live

    def tracked(generation=None):
        try:
            orig_probe(generation)
        finally:
            if generation == 0:
                old_done.set()
            else:
                new_done.set()

    monkeypatch.setattr(room, "_probe_live", tracked)

    assert room._offline_confirmed() is False
    assert old_started.wait(2.0), "旧 probe 没启动"
    room._reset_offline_probe()
    room._last_offline_check = 0.0
    assert room._offline_confirmed() is False
    assert new_started.wait(2.0), "重连后的新 probe 没启动"

    old_release.set()
    assert old_done.wait(2.0), "旧 probe 没结束"
    assert room._offline_hits == 0, "重连后旧 probe 的未开播结果覆盖了新状态"
    assert room._probing is True, "旧 probe 收尾把新一轮 probe 的标志清掉了"

    new_release.set()
    assert new_done.wait(2.0), "新 probe 没结束"
    assert room._probing is False
    assert room._offline_hits == 0
