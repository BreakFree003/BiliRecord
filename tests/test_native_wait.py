import os
import threading
import time
from pathlib import Path

from bilirec.native_room import NativeRoom


def test_stop_interrupts_reconnect_pause(monkeypatch):
    room = NativeRoom(1, "/tmp/native-wait.flv", url="http://127.0.0.1:1/live")
    room._started = time.monotonic()
    attempted = threading.Event()

    def fail():
        attempted.set()
        raise OSError("test source")

    monkeypatch.setattr(room, "_open_stream", fail)
    worker = threading.Thread(target=room._source, daemon=True)
    worker.start()
    assert attempted.wait(1.0), "source 没进入重试"
    started = time.monotonic()
    room.stop()
    worker.join(0.5)
    assert not worker.is_alive(), "stop 没有打断重连等待"
    assert time.monotonic() - started < 0.5


def test_url_resolves_canonical_room_for_danmaku(monkeypatch):
    from bilirec import bili

    class FakeSession:
        pass

    calls = []

    def fake_room(session, room, timeout=10):
        calls.append(("room", timeout))
        return {"room_id": 10004}

    def fake_candidates(session, room_id, qn=10000, fresh=False, timeout=10):
        calls.append(("play", qn, fresh, timeout))
        return [{"url": f"http://test/live-{qn}.flv", "host": "test",
                 "expires": 0, "qn": qn}]

    monkeypatch.setattr(bili, "shared_session", lambda *a, **k: FakeSession())
    monkeypatch.setattr(bili, "room", fake_room)
    monkeypatch.setattr(bili, "play_url_candidates", fake_candidates)
    room = NativeRoom(10001, "/tmp/native-wait.flv")
    assert room._url() == "http://test/live-400.flv"
    assert room._danmaku_room == 10004
    room._url(fresh=True)
    assert [c[0] for c in calls] == ["room", "play", "play"], (
        "真实房间号解析成功后，换地址不应再查 Room/get_info")


def test_danmaku_event_sends_patch_and_animation():
    import time

    class FakeEnc:
        def __init__(self):
            self.patches = []
            self.danmaku_calls = []

        def patch(self, *args):
            self.patches.append(args)

        def danmaku(self, *args):
            self.danmaku_calls.append(args)

    room = NativeRoom(1, "/tmp/native-wait.flv", url="http://test/live.flv")
    room._started = time.monotonic()
    room.enc = FakeEnc()
    room._on_event({"kind": "danmaku", "text": "测试弹幕", "color": 0xFFFFFF,
                    "mode": 1, "size": 25})
    assert room.enc.patches, "弹幕没有生成 patch"
    assert len(room.enc.danmaku_calls) == 1, "弹幕没有生成动画指令"
    assert len(room.layer._items) == 1
    assert room.layer._items[0]["pid"] > 0
    assert room.layer._items[0]["pa"]["w"] > 0
    pid, y, mode, width, speed, life = room.enc.danmaku_calls[0]
    assert pid > 0 and width > 0 and speed > 0 and life > 0


def test_fixed_url_still_resolves_canonical_danmaku_room(monkeypatch):
    """--play-url 固定地址时不会走 _url()，弹幕房间也得单独解析成真实房间号。

    之前这里漏了：10001 短号连弹幕拿不到消息，表现为「画面和弹幕都没有」。
    """
    from bilirec import native_room

    room = native_room.NativeRoom(10001, "/tmp/x.flv", url="http://x/stream.flv")
    monkeypatch.setattr(native_room.bili, "shared_session", lambda *a, **k: object())
    seen = []

    def fake_room(session, rid):
        seen.append(rid)
        return {"room_id": 10004}

    monkeypatch.setattr(native_room.bili, "room", fake_room)
    room._resolve_danmaku_room()
    assert seen == [10001]
    assert room._danmaku_room == 10004


class _DeadEnc:
    dead = threading.Event()

    def __init__(self):
        self.dead.set()
        self.writes = []

    def write_video(self, *args):
        self.writes.append(args)
        return False

    def write_audio(self, *args):
        return False

    def patch(self, *args):
        pass

    def danmaku(self, *args):
        pass

    def stderr_text(self):
        return ""


class _AliveEnc(_DeadEnc):
    def __init__(self):
        self.dead = threading.Event()
        self.writes = []

    def write_video(self, *args):
        self.writes.append(args)
        return True

    def write_audio(self, *args):
        return True


def test_health_reports_not_recording_after_encoder_died():
    """编码器死了 health 不能还说在录。

    daemon 的看门狗只认 health 的 recording/tick_age/frames：原来 native 这条
    路的 health 是写死的（recording=enc is not None、tick_age=0），原生进程崩掉
    之后它照样报正常，整场截断的文件最后还按成功产物封口。
    """
    room = NativeRoom(1, "/tmp/native-wait.flv", url="http://test/live.flv")
    room._started = time.monotonic()
    room.enc = _AliveEnc()
    assert room.health()["recording"] is True

    room.enc.dead.set()

    health = room.health()
    assert health["recording"] is False, "编码器已死，health 还说在录"
    assert health["tick_age"] is None


def test_failed_session_is_kept_as_broken_not_sealed(tmp_path):
    """泵线程报过错的场次不许按成功产物改名。

    原来只看 _completed（源循环是否走完）：编码器中途死掉、泵线程异常都算成功，
    截断的 .part 被 os.replace 成正式 .flv 并写一份看起来正常的 meta，
    下游当成完整录播拿去转录和投稿。
    """
    out = tmp_path / "1_native.flv"
    room = NativeRoom(1, str(out), url="http://test/live.flv")
    room._started = time.monotonic()
    room._started_wall = time.time()
    room._part = str(tmp_path / "1_native.flv.part")
    Path(room._part).write_bytes(b"FLV" + b"\x00" * 32)
    room._completed = True
    room._pump_error = "OSError: disk gone"

    room._seal()

    assert not out.exists(), "不可信的场次被按成功产物封口了"
    assert (tmp_path / "1_native.flv.broken").exists()
    assert not Path(room._part).exists()


def test_complete_session_is_sealed(tmp_path):
    out = tmp_path / "1_native.flv"
    room = NativeRoom(1, str(out), url="http://test/live.flv")
    room._started = time.monotonic()
    room._started_wall = time.time()
    room._part = str(tmp_path / "1_native.flv.part")
    Path(room._part).write_bytes(b"FLV" + b"\x00" * 32)
    room._completed = True
    room._packets = 1

    room._seal()

    assert out.exists()
    assert (tmp_path / "1_native.flv.meta.json").exists()


class _CardEnc:
    def __init__(self):
        self.patches = {}
        self.uvs = {}
        self.cards = {}
        self.cleared = []

    def patch(self, pid, y, a):
        self.patches[pid] = (y.shape, a.shape)

    def patch_uv(self, pid, uv):
        self.uvs[pid] = uv.shape

    def card(self, pid, x, y, life):
        self.cards[pid] = (x, y, life)

    def drop_card(self, pid):
        self.cleared.append(pid)
        self.cards.pop(pid, None)


def _sc_event(text="胡伪一度把对面逼入绝境", uname="重生的小王", duration=60.0):
    return {"kind": "sc", "uname": uname, "text": text,
            "price": 2, "duration": duration, "top": "#66CCFF", "bottom": "#FFFFFF"}


def test_sc_event_is_drawn_on_native_path():
    """SC 必须进画面。原生通道原来第一句就按 kind != danmaku 丢事件，
    直播里主播念了 SC，成片里一张卡片都没有。"""
    room = NativeRoom(1, "/tmp/native-wait.flv", url="http://test/live.flv")
    room._started = time.monotonic()
    room.enc = _CardEnc()

    room._on_event(_sc_event())

    assert room.layer.cards() == 1, "SC 没进渲染层"
    pid = room.layer._cards[0]["pid"]
    assert pid in room.enc.patches, "SC 卡片字模没发给原生进程"
    assert pid in room.enc.uvs, "彩色卡片缺色度平面，标题栏会是灰的"
    assert pid in room.enc.cards
    x, y, life = room.enc.cards[pid]
    assert x > 0 and y > 0, "卡片坐标不对"
    assert life > 0, "卡片没有寿命，过不了期"


def test_dropping_one_card_leaves_the_other_alone():
    """撤卡要按 id 撤，不能把整摞一起撤掉。

    这里连着两次 _push_card：第一条卡还在屏上时撤它，第二条必须留着。
    """
    room = NativeRoom(1, "/tmp/native-wait.flv", url="http://test/live.flv")
    room._started = time.monotonic()
    room.enc = _CardEnc()

    room._on_event(_sc_event(text="第一条", uname="甲", duration=10.0))
    first = room.layer._cards[0]["pid"]
    room._on_event(_sc_event(text="第二条", uname="乙", duration=60.0))
    second = room.layer._cards[1]["pid"]

    room.layer._cards = [c for c in room.layer._cards if c["pid"] == second]
    room._push_card(time.monotonic() - room._started)


    assert room.enc.cleared == [first], f"撤卡动作不对：{room.enc.cleared}"
    assert second in room.enc.cards, "撤老卡把新卡一起带走了"


def test_card_expiry_is_left_to_native_process():
    """到期由原生进程按帧判断，Python 侧不该再撤一次。

    卡片寿命随 CARD 指令送给 zc_pipe，和弹幕的 life 同一套机制；
    以前 Python 靠一个每秒轮询的线程去撤，那个线程已经删掉了。
    """
    room = NativeRoom(1, "/tmp/native-wait.flv", url="http://test/live.flv")
    room._started = time.monotonic()
    room.enc = _CardEnc()

    room._on_event(_sc_event(duration=10.0))

    pid = room.layer._cards[0]["pid"]
    _x, _y, life = room.enc.cards[pid]
    assert 9000 <= life <= 10000, f"送给原生进程的寿命 {life}ms 和 SC 时长对不上"
    assert not room.enc.cleared, "卡片才刚上屏就被撤了"


def test_two_sc_cards_stack_without_evicting_each_other():
    """两张卡同时在屏：老卡到期不能把新卡一起带走。

    整摞卡片合成一张补丁的时候，原生侧只有「撤掉」一个动作，老卡到期会把
    新卡一起抹掉；改成每张卡独立补丁 + 独立寿命之后才对。
    """
    room = NativeRoom(1, "/tmp/native-wait.flv", url="http://test/live.flv")
    room._started = time.monotonic()
    room.enc = _CardEnc()

    room._on_event(_sc_event(text="第一条", uname="甲", duration=10.0))
    first = room.layer._cards[0]["pid"]
    first_y = room.enc.cards[first][1]

    room._on_event(_sc_event(text="第二条", uname="乙", duration=60.0))
    second = room.layer._cards[1]["pid"]

    assert first in room.enc.cards and second in room.enc.cards
    assert room.enc.cards[first][1] < first_y, "新卡进来后老卡没有上移"
    assert room.enc.cards[first][1] < room.enc.cards[second][1], "老卡应该排在新卡上面"
    assert room.enc.cards[first][2] < room.enc.cards[second][2], "两张卡的寿命应该不同"
    assert first != second


def test_native_output_name_matches_post_contract():
    """零拷贝产物必须能被后处理扫到。

    文件名原来带 `_native_` 和端口，`post.scanner.parse_contract_name` 认不出，
    这一场的转录和投稿永远不会跑；崩溃恢复的 `record.parse_part_name` 同样认不出。
    """
    from bilirec import record
    from bilirec.post.scanner import parse_contract_name

    final, part = record.session_paths("/tmp/rec", "测试主播", 10003)

    contract = parse_contract_name(final)
    assert contract is not None, f"后处理认不出 {final}"
    assert contract["room"] == "10003"
    parsed = record.parse_part_name(os.path.basename(part))
    assert parsed is not None, f"崩溃恢复认不出 {part}"
    assert parsed[:2] == ("测试主播", "10003")


def test_disk_write_failure_is_reported_to_daemon(tmp_path):
    """写盘失败要能被 daemon 看到，否则磁盘满时这一路还在"正常录"。

    配额用尽、inode 用尽、挂载点变只读都可能让写失败而剩余空间没变小，
    光靠 daemon 那条剩余空间阈值会漏。原来 `disk_full()` 写死返回 False。
    """
    from bilirec import native_room as nr

    class _BrokenStdout:
        def read(self, _n):
            return b"x" * 64

    class _Enc:
        dead = threading.Event()
        stdout = _BrokenStdout()

        def stderr_text(self):
            return ""

    out = tmp_path / "1_native.flv"
    room = NativeRoom(1, str(out), url="http://test/live.flv")
    room._started = time.monotonic()
    room._part = str(tmp_path / "1_native.flv.part")
    room.enc = _Enc()
    room._fail_session = lambda reason: room._stop.set()

    real_open = open

    def broken_open(path, mode="r", *a, **kw):
        if "wb" in mode:
            raise OSError(28, "No space left on device")
        return real_open(path, mode, *a, **kw)

    nr.open = broken_open
    try:
        room._pump()
    finally:
        nr.open = real_open

    assert room.disk_full() is True, "写盘失败没有报给 daemon"
    room.clear_disk_full()
    assert room.disk_full() is False, "信号没有被消费掉，磁盘恢复了也解不开"


def test_blocked_session_does_not_start_recording(tmp_path):
    """磁盘满被 daemon 挡掉之后，重新拉起的 worker 不能再开录。

    不调 run()：旧实现会在这一步真的去连网，验证要能快速变红。
    """
    room = NativeRoom(1, str(tmp_path / "x.flv"), url="http://test/live.flv")
    room._started = time.monotonic()
    room.block_sessions()

    assert room._is_blocked() is True, "block_sessions 没有挡住新的录制"

    room.unblock_sessions()
    assert room._is_blocked() is False, "解除之后还是挡着的"


def test_daemon_passes_preview_to_native(monkeypatch, tmp_path):
    """daemon 起零拷贝 worker 时要把预览开关传下去。

    这个开关只在单房间分支接过，daemon 分支漏了：配置里写了 preview=true，
    零拷贝常驻跑起来预览端口根本没开，日志里也没有任何提示。
    """
    from bilirec import daemon as daemon_mod

    seen = {}

    class _FakeRoom:
        def __init__(self, room, out, duration, **kwargs):
            seen["out"] = out
            seen.update(kwargs)

    monkeypatch.setattr(daemon_mod, "NativeRoom", _FakeRoom, raising=False)
    monkeypatch.setenv("BILIREC_ENCODER", "native")

    import bilirec.native_room as nr

    monkeypatch.setattr(nr, "NativeRoom", _FakeRoom)

    from bilirec import config as config_mod

    cfg = config_mod.Config()
    cfg.record_dir = str(tmp_path)
    cfg.room_list = [config_mod.Room(10001, "10001")]
    cfg.preview = True

    d = daemon_mod.Daemon(cfg)

    assert seen["preview"] is True, "预览开关没有传进零拷贝 worker"
    assert "10001_10001_" in seen["out"], f"产物名不符合契约：{seen['out']}"
    assert hasattr(d, "slots")
