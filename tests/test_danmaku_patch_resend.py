import time

import pytest

from bilirec.native_room import NativeRoom


class RecordingEnc:
    def __init__(self):
        self.calls = []
        self.patches = {}
        self.uvs = {}
        self.cards = {}
        self.card_cache_at_patch = {}

    def patch(self, pid, y, a):
        self.calls.append(("patch", pid))
        self.patches[pid] = self.patches.get(pid, 0) + 1

    def patch_uv(self, pid, uv):
        self.calls.append(("patch_uv", pid))
        self.uvs[pid] = self.uvs.get(pid, 0) + 1

    def danmaku(self, pid, *args):
        self.calls.append(("danmaku", pid))

    def card(self, pid, x, y, life):
        self.calls.append(("card", pid))
        self.cards[pid] = (x, y, life)

    def drop_card(self, pid):
        self.calls.append(("drop_card", pid))
        self.cards.pop(pid, None)

    def stderr_text(self):
        return ""


def _room():
    room = NativeRoom(1, "/tmp/native-resend.flv", url="http://test/live.flv")
    room._started = time.monotonic()
    room.enc = RecordingEnc()
    return room


def _dm(text, mode=1):
    return {"kind": "danmaku", "text": text, "color": 0xFFFFFF,
            "mode": mode, "size": 25}


def _sc(text="同文", uname="甲", duration=60.0):
    return {"kind": "sc", "uname": uname, "text": text, "price": 2,
            "duration": duration, "top": "#66CCFF", "bottom": "#FFFFFF"}


def test_scroll_and_fixed_modes_resend():
    for mode in (1, 4, 5):
        room = _room()
        room._on_event(_dm("固定", mode))
        room._started -= room.layer.fixed_seconds + 20.0
        room._on_event(_dm("固定", mode))
        kinds = [kind for kind, _pid in room.enc.calls]
        assert kinds.count("patch") == 2, (mode, kinds)
        assert kinds.count("danmaku") == 2, (mode, kinds)


def test_patch_is_queued_before_danmaku_each_time():
    room = _room()
    room._on_event(_dm("顺序"))
    room._on_event(_dm("顺序"))
    kinds = [kind for kind, _pid in room.enc.calls]
    assert kinds == ["patch", "danmaku", "patch", "danmaku"], kinds


def test_patch_counters_do_not_depend_on_encoder_return_value():
    room = _room()  # RecordingEnc.patch 返回 None，和 test_native_wait 的 FakeEnc 一致
    room._on_event(_dm("计数"))
    room._on_event(_dm("计数"))
    extra = room.status_extra()
    assert extra["patch_sends"] == 2
    assert extra["patch_bytes"] > 0
    assert extra["patch_mb"] == round(extra["patch_bytes"] / 1024 ** 2, 1)
    item = room.layer._items[0]
    expect = item["pa"]["y"].size + item["pa"]["a"].size
    assert extra["patch_bytes"] == 2 * expect


def test_sc_same_person_text_gets_unique_pid_and_resends():
    room = _room()
    room._on_event(_sc())
    first = list(room.enc.cards)[0]
    room.layer.live_cards(100.0)
    room._on_event(_sc())
    second = [pid for pid in room.enc.cards if pid != first]
    assert len(second) == 1, room.enc.cards
    assert room.enc.patches[second[0]] == 1
    assert room.enc.uvs[second[0]] == 1
    # 同屏两张同人同文卡也必须落在不同 pid 上。
    room2 = _room()
    room2._on_event(_sc())
    room2._on_event(_sc())
    pids = [c["pid"] for c in room2.layer._cards]
    assert len(set(pids)) == 2, pids


@pytest.mark.parametrize("delta", [0.0, 5.0])
def test_sc_cleanup_happens_before_sending_new_card(delta):
    room = _room()
    room._on_event(_sc(duration=10.0))
    old_card = room.layer._cards[0]
    old = old_card["pid"]
    new_now = old_card["expires"] + delta
    new_card = dict(old_card, pid=old ^ 0x1234, born=new_now,
                    expires=new_now + 60.0)
    room.layer._cards = [new_card]
    seen = {}
    real_patch = room.enc.patch

    def spy_patch(pid, y, a):
        seen[pid] = set(room._card_patches)
        return real_patch(pid, y, a)

    room.enc.patch = spy_patch
    room._push_card(new_now)
    # 新卡 PATCH 入队时，旧卡条目必须已经从 _card_patches 清掉（清理先于发送）。
    assert old not in seen[new_card["pid"]]
    assert old not in room._card_patches
    assert room.enc.patches[new_card["pid"]] == 1
    assert room.enc.uvs[new_card["pid"]] == 1


def test_sc_in_screen_not_resent():
    room = _room()
    room._on_event(_sc())
    pid = room.layer._cards[0]["pid"]
    before = room.enc.patches[pid]
    room._push_card(room._started + 1.0)
    assert room.enc.patches[pid] == before
