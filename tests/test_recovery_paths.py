"""断流后的自救路径：换地址、重连标记、画面参数变化。"""

import time

import pytest

from bilirec import bili
from bilirec import config as config_mod
from bilirec import daemon as dm
from bilirec.native_room import NativeRoom


def _room(tmp_path):
    return NativeRoom(10001, str(tmp_path / "a.flv"), remark="测试主播")


def test_refresh_bypasses_the_remembered_url(tmp_path, monkeypatch):
    """断流换地址时 fresh 必须真的重新问接口，而不是把旧 URL 赋回自己。"""
    room = _room(tmp_path)
    room.url = "http://old/stream.flv"
    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: object())
    monkeypatch.setattr(bili, "room",
                        lambda s, r, timeout=10: {"room_id": 10001})
    seen = []

    def fake_candidates(session, room_id, qn=10000, fresh=False, timeout=10):
        seen.append(fresh)
        return [{"url": "http://new/stream.flv", "host": "new",
                 "expires": 0, "qn": qn}]

    monkeypatch.setattr(bili, "play_url_candidates", fake_candidates)
    assert room._url() == "http://old/stream.flv"
    assert room._url(fresh=True) == "http://new/stream.flv"
    assert seen == [True], "只有 fresh 那次该打接口"


def test_health_exposes_reconnecting(tmp_path):
    room = _room(tmp_path)
    room._reconnecting = True
    assert room.health()["reconnecting"] is True


def test_source_params_change_is_detected(tmp_path):
    room = _room(tmp_path)
    assert room._accept_source_params(1920, 1080, b"avc1") is True
    assert room._accept_source_params(1920, 1080, b"avc1") is True
    assert room._accept_source_params(1280, 720, b"avc1") is False, (
        "分辨率变了，编码器按旧的建的就一帧都写不出去")
    assert room._accept_source_params(1920, 1080, b"avc2") is False


@pytest.mark.parametrize("age,stuck", [
    (899.9, False), (900.0, False), (900.1, True), (930.0, True)])
def test_watchdog_reconnecting_900_second_boundary(tmp_path, age, stuck):
    """900 秒边界保持严格大于才切：900.0 不切，900.1/930 切。"""
    cfg = config_mod.Config(record_dir=str(tmp_path), post_enabled=False)
    cfg.room_list = []
    daemon = dm.Daemon(cfg)

    class Pipe:
        def __init__(self):
            self.stopped = False

        def health(self):
            return {"recording": True, "tick_age": age, "frames": 0,
                    "source_ok": True, "reconnecting": True}

        def stop(self):
            self.stopped = True

    class Worker:
        room = 10001
        ended_by_offline = False

        def __init__(self):
            self.pipeline = Pipe()

        def is_alive(self):
            return True

        def stop(self):
            self.pipeline.stopped = True

    worker = Worker()
    daemon.slots.append(dm._Slot(worker))
    daemon._check_workers(time.monotonic())
    assert worker.pipeline.stopped is stuck
