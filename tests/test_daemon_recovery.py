"""daemon 的恢复节奏：worker 退出要立刻叫醒主循环，不能干等 30 秒那一拍。"""

import threading
import time

from bilirec import bili
from bilirec import config as config_mod
from bilirec import daemon as dm


def _daemon(tmp_path):
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = []
    return dm.Daemon(cfg)


def test_worker_exit_wakes_the_loop(tmp_path):
    daemon = _daemon(tmp_path)

    class Done:
        def run(self):
            return

        def stop(self):
            pass

    worker = dm.NativeWorker(10001, "测试主播", 19170, Done(), on_exit=daemon._wake.set)
    worker.start()
    worker.join(2)
    assert daemon._wake.is_set(), "worker 退出了，主循环还在睡兜底 30 秒"


def test_spawn_wires_the_wake(tmp_path):
    daemon = _daemon(tmp_path)
    worker = daemon._spawn(10001, "测试主播", 19170)
    assert worker.on_exit == daemon._wake.set, "新拉的 worker 没接上唤醒，重启会晚 30 秒"
    assert worker.pipeline._session_mode is True, "daemon worker 没接上场次续录"


def _wait_probe(daemon, room_id, limit=2.0):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        with daemon._live_lock:
            if room_id not in daemon._live_pending:
                return
        time.sleep(0.01)


def test_live_check_uses_a_short_timeout(tmp_path, monkeypatch):
    """探复播走后台线程，接口慢不能拖住主循环。"""
    daemon = _daemon(tmp_path)
    seen = {}

    def fake(session, room_id, timeout=10):
        seen["timeout"] = timeout
        return False

    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(bili, "live_status", fake)
    daemon._kick_live_probe(10001)
    _wait_probe(daemon, 10001)
    assert seen["timeout"] == dm.LIVE_CHECK_TIMEOUT
    assert daemon._room_live(10001) is False, "探测完要能读到结果"


def test_unknown_live_status_returns_unknown_and_retries_later(tmp_path,
                                                                monkeypatch):
    """接口 200 但缺 live_status：返回未知缓存，后台稍后再探，不能当已下播或复播。"""
    daemon = _daemon(tmp_path)
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(
        bili, "_get_json",
        lambda *a, **k: {"code": 0, "data": {"room_id": 10001}})
    daemon._kick_live_probe(10001)
    _wait_probe(daemon, 10001)
    assert daemon._room_live(10001) is None, "未知不能写回 False 或 True"
    with daemon._live_lock:
        assert daemon._live_cache[10001][0] is None

    class OfflineWorker:
        room = 10001
        remark = "测试主播"
        port = 19170
        ended_by_offline = True

        def is_alive(self):
            return False

    daemon.slots.append(dm._Slot(OfflineWorker()))
    spawned = []
    monkeypatch.setattr(daemon, "_spawn", lambda *a, **k: spawned.append(a))
    now = time.monotonic()
    daemon._restart_dead(now)
    assert spawned == [], "未知状态不能当成复播立刻开空录"
    assert daemon.slots[0].retry_at > now, "未知缓存期间先等缓存过期再探"


def test_live_probe_uses_room_scoped_session(tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    seen = []
    monkeypatch.setattr(
        bili, "shared_session",
        lambda *a, **k: seen.append(k.get("room_id")) or object())
    monkeypatch.setattr(bili, "live_status", lambda s, r: True)
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: True)
    daemon._kick_live_probe(10001)
    _wait_probe(daemon, 10001)
    assert seen == [10001]


def test_live_probe_treats_hls_only_room_as_offline(tmp_path, monkeypatch):
    """daemon 探复播也要看 FLV：报 live 但只有 HLS → 按已下播，别立刻开空场。"""
    daemon = _daemon(tmp_path)
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(bili, "live_status", lambda s, r, timeout=10: True)
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: False)
    daemon._kick_live_probe(10001)
    _wait_probe(daemon, 10001)
    assert daemon._room_live(10001) is False


def test_live_probe_flv_unknown_stays_unknown(tmp_path, monkeypatch):
    """FLV 可录性查不清时不能写回真/假，保持未知稍后再探。"""
    daemon = _daemon(tmp_path)
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(bili, "live_status", lambda s, r, timeout=10: True)
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: None)
    daemon._kick_live_probe(10001)
    _wait_probe(daemon, 10001)
    assert daemon._room_live(10001) is None


def test_live_check_does_not_block_the_main_loop(tmp_path, monkeypatch):
    """接口 2 秒不回，_room_live 也必须立刻返回（未知=先别开录）。"""
    daemon = _daemon(tmp_path)
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    release = threading.Event()
    monkeypatch.setattr(
        bili, "live_status",
        lambda s, r, timeout=10: (release.wait(2.0), False)[1])
    started = time.monotonic()
    assert daemon._room_live(10001) is None
    assert time.monotonic() - started < 0.2, "主循环被一次状态查询卡住了"
    release.set()
    _wait_probe(daemon, 10001)
    assert daemon._room_live(10001) is False, "放行后探针要正常写回结果"


class _OfflineDeadWorker:
    room = 10001
    remark = "测试主播"
    port = 19170
    ended_by_offline = True

    def is_alive(self):
        return False


class _LiveWorker:
    def __init__(self, room, remark, port):
        self.room = room
        self.remark = remark
        self.port = port
        self.ended_by_offline = False
        self.started = False

    def is_alive(self):
        return True

    def start(self):
        self.started = True


def test_expired_live_cache_is_unknown_until_a_fresh_probe_returns(
    tmp_path, monkeypatch
):
    """过期的 live 缓存不能当结论（尤其旧 True）：等新探测，再决定等复播还是开录。

    原来过期后把旧值原样返回：下播 worker 退出前缓存里恰好是 True（比如上一轮
    还在播），过期重查时直接被当「复播了」，开出一场空录音。现在过期返回未知，
    后台重探；False 进离线等待，真复播才 spawn。
    """
    daemon = _daemon(tmp_path)
    dead = _OfflineDeadWorker()
    daemon.slots.append(dm._Slot(dead))
    monkeypatch.setattr(dm, "OFFLINE_RETRY_SECONDS", 0.05)
    answers = {"live": False}
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(bili, "live_status",
                        lambda session, room_id, timeout=10: answers["live"])
    monkeypatch.setattr(bili, "flv_available", lambda *a, **k: True)
    logs = []
    monkeypatch.setattr(dm, "log",
                        lambda msg, level="INFO": logs.append((msg, level)))
    spawned = []
    monkeypatch.setattr(
        daemon, "_spawn",
        lambda room, remark, port: (spawned.append((room, remark, port))
                                    or _LiveWorker(room, remark, port)))

    with daemon._live_lock:
        daemon._live_cache[10001] = (
            True, time.monotonic() - dm.LIVE_CACHE_SECONDS - 1)
    daemon._restart_dead(time.monotonic())
    assert spawned == [], "过期缓存里的旧 True 被当成复播，开了空场"
    assert daemon.slots[0].worker is dead
    _wait_probe(daemon, 10001)
    assert daemon._live_cache[10001][0] is False

    offline_at = time.monotonic()
    daemon._restart_dead(offline_at)
    assert spawned == [], "新探测结果是未开播，却又开了一场空录"
    assert daemon.slots[0].worker is dead
    wait = daemon.slots[0].retry_at - offline_at
    assert abs(wait - dm.OFFLINE_RETRY_SECONDS) <= 0.1
    assert any("已下播" in msg for msg, _ in logs)

    answers["live"] = True
    with daemon._live_lock:
        daemon._live_cache[10001] = (
            False, time.monotonic() - dm.LIVE_CACHE_SECONDS - 1)
    relive_at = offline_at + dm.OFFLINE_RETRY_SECONDS + 0.01
    daemon._restart_dead(relive_at)
    assert spawned == [], "复播结果还没探测回来就开了新场"
    _wait_probe(daemon, 10001)
    relaunch_at = max(relive_at, time.monotonic())
    daemon._restart_dead(relaunch_at)
    assert spawned == [(10001, "测试主播", 19170)]
    assert daemon.slots[0].worker.started
    assert daemon.slots[0].retry_at <= relaunch_at
    assert any("复播了，重新开录" in msg for msg, _ in logs)


def test_workers_start_before_startup_recovery(tmp_path, monkeypatch):
    """恢复要扫残留 .part，慢的时候不能让首帧等着。"""
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = []
    daemon = dm.Daemon(cfg)
    order = []

    class FakePipe:
        def disk_full(self):
            return False

        def __getattr__(self, _name):
            return lambda *a, **k: None

    class FakeWorker:
        room = 10001
        remark = "测试主播"
        port = 19170
        ended_by_offline = False
        pipeline = FakePipe()

        def is_alive(self):
            return True

        def start(self):
            order.append("worker")

    daemon.slots = [dm._Slot(FakeWorker())]
    monkeypatch.setattr(daemon, "_recover_all", lambda: (order.append("recover") or ([], [])))
    daemon.start()
    assert order[0] == "worker", f"恢复挡在开录前面了：{order}"


def test_stop_is_idempotent(tmp_path, monkeypatch):
    """信号路径会调两次 stop：重复收尾会把关机拖成两倍预算。"""
    daemon = _daemon(tmp_path)
    calls = []
    monkeypatch.setattr(daemon, "_drain_post", lambda *a, **k: calls.append(1))
    daemon.stop()
    daemon.stop()
    assert calls == [1], f"收尾跑了 {len(calls)} 遍"


def test_shutdown_respects_the_launchd_budget(tmp_path, monkeypatch):
    """整个收尾要落在 ExitTimeOut 之内，否则正在传的稿必被 SIGKILL。"""
    daemon = _daemon(tmp_path)
    monkeypatch.setattr(dm, "SHUTDOWN_BUDGET", 0.4)
    monkeypatch.setattr(dm, "SHUTDOWN_JOIN_SECONDS", 0.2)

    class SlowWorker:
        room = 10001
        remark = "测试主播"
        port = 19170
        ended_by_offline = False

        def is_alive(self):
            return True

        def start(self):
            pass

        def stop(self):
            pass

        def join(self, timeout=None):
            time.sleep(min(0.3, timeout or 0.3))

    daemon.slots = [dm._Slot(SlowWorker())]
    started = time.monotonic()
    daemon.stop()
    assert time.monotonic() - started < 1.0, "收尾超了预算"
