"""每场一个 pi 会话 id：固定 id 会让并发分析串上下文。"""

from bilirec.post import analyze


def test_session_id_is_unique_per_recording():
    a = analyze._session_id_for("测试主播_10001_2026-12-14T10_00_00.flv")
    b = analyze._session_id_for("测试主播_10001_2026-12-14T11_00_00.flv")
    assert a != b, "两场要用不同的会话，否则串上下文"
    assert a == analyze._session_id_for("测试主播_10001_2026-12-14T10_00_00.flv")
    assert a.startswith("bilibili-")
    assert len(a) > len("bilibili-")
