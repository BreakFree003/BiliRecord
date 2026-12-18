"""DanmakuLayer 的纯数据行为：名额、生命周期、字模缓存、SC 卡片补丁。"""

from bilirec.render import SAFETY_MAX_ACTIVE, DanmakuLayer


def test_max_active_is_enforced():
    layer = DanmakuLayer(1280, 720, max_active=5)
    for i in range(40):
        layer.add(f"弹幕第{i}条", 0xFFFFFF, 1, 25, 0.0)
    assert layer.count() == 5
    assert layer.dropped == 35
    assert (layer.dropped_lane, layer.dropped_cap, layer.dropped_fixed) == (0, 35, 0)


def test_zero_max_active_uses_safety_cap():
    layer = DanmakuLayer(1280, 720)
    assert layer.max_active == SAFETY_MAX_ACTIVE == 200
    assert layer.max_active != 40


def test_scroll_uses_lane_capacity_instead_of_count_cap():
    """去掉全局条数上限后，短弹只要轨道塞得下就继续放，不再卡在 40 条。"""
    layer = DanmakuLayer(1920, 1080, scale=1.5)
    now = 0.0
    shown = 0
    for _ in range(160):
        now += 0.08
        layer.prune(now)
        if layer.add("短", 0xFFFFFF, 1, 25, now) is not None:
            shown += 1
    assert layer.dropped_cap == 0
    assert shown > 60, f"轨道容量下只放出了 {shown} 条，仍受旧 40 条上限影响"
    assert layer.count() > 40


def test_lane_full_drops_immediately_without_backlog():
    """实时性优先：轨道满时当场丢，不排队等空位补播。"""
    layer = DanmakuLayer(1280, 720)
    for i in range(layer.scroll_rows):
        layer.add(f"占轨{i}", 0xFFFFFF, 1, 25, 0.0)
    assert layer.add("迟到弹幕", 0xFFFFFF, 1, 25, 0.0) is None
    assert layer.dropped_lane == 1
    layer.prune(20.0)
    assert layer.add("新弹幕", 0xFFFFFF, 1, 25, 20.0) is not None
    assert layer.count() == 1, "被丢的弹幕不能在空出轨道后补播"


def test_drop_reasons_are_counted_separately():
    layer = DanmakuLayer(1280, 720)
    for i in range(layer.scroll_rows):
        assert layer.add(f"轨道{i}", 0xFFFFFF, 1, 25, 0.0) is not None
    assert layer.add("轨道已满", 0xFFFFFF, 1, 25, 0.0) is None
    assert (layer.dropped, layer.dropped_lane, layer.dropped_cap,
            layer.dropped_fixed) == (1, 1, 0, 0)
    assert layer.add("顶部一", 0xFFFFFF, 5, 25, 0.0) is not None
    assert layer.add("顶部二", 0xFFFFFF, 5, 25, 0.0) is None
    assert (layer.dropped, layer.dropped_lane, layer.dropped_cap,
            layer.dropped_fixed) == (2, 1, 0, 1)


def test_expired_comments_recycled():
    layer = DanmakuLayer(1280, 720)
    layer.add("很快就会滚出去", 0xFFFFFF, 1, 25, 0.0)
    layer.prune(20.0)
    assert layer.count() == 0


def test_top_and_bottom_modes():
    layer = DanmakuLayer(1280, 720)
    assert layer.add("顶部弹幕", 0xFFFFFF, 5, 25, 0.0) is not None
    assert layer.add("底部弹幕", 0xFFFFFF, 4, 25, 0.0) is not None
    assert layer.count() == 2
    assert layer.prune(10.0) is None
    assert layer.count() == 0


def test_sc_card_builds_patch_and_expires():
    layer = DanmakuLayer(1280, 720)
    layer.add_sc("用户A", "这是一条 super chat 的正文", 30, 16711680, 0xFFFFFF, 30.0, 0.0)
    assert layer.cards() == 1
    live = layer.live_cards(1.0)
    assert len(live) == 1
    patch = layer.sc_card_patch(live[0])
    assert patch["h"] > 0 and patch["w"] > 0
    assert patch["uv"] is not None
    assert patch["y"].max() > 100
    assert layer.live_cards(31.0) == []


def test_1080p_scales_font_and_speed():
    """同一套弹幕参数在 1080p 下字号/行高/滚动速度都要按 1.25~1.5 倍放大。"""
    hd = DanmakuLayer(1920, 1080, scale=1.5)
    sd = DanmakuLayer(1280, 720, scale=1.0)
    assert hd.font.size > sd.font.size
    assert hd.line > sd.line
    assert hd.speed > sd.speed


def test_explicit_font_size_wins_over_scale():
    layer = DanmakuLayer(1920, 1080, font_size=28, scale=1.5)
    assert layer.font.size == 28


def test_glyph_cache_shared_across_layers():
    from bilirec import render

    render.GLYPH_CACHE.clear()
    try:
        a = DanmakuLayer(1280, 720)
        b = DanmakuLayer(1280, 720)
        a.add("共享字模", 0xFFFFFF, 1, 25, 0.0)
        b.add("共享字模", 0xFFFFFF, 1, 25, 0.0)
        assert len(render.GLYPH_CACHE) == 1

        c = DanmakuLayer(1920, 1080, scale=1.5)
        c.add("共享字模", 0xFFFFFF, 1, 25, 0.0)
        assert len(render.GLYPH_CACHE) == 2
    finally:
        render.GLYPH_CACHE.clear()


def test_prune_frees_slots_without_rendering():
    """原生直出不画帧，也要能腾出弹幕名额。

    只 add 不 prune 时 _items 会停在 max_active，之后 add 全部返回 None，
    直播预览表现为「前几十条之后就再没弹幕」。
    """
    layer = DanmakuLayer(1280, 720, max_active=20)
    now = 0.0
    added = 0
    for i in range(100):
        now += 1.0
        layer.prune(now)
        if layer.add(f"第 {i} 条弹幕", 0xFFFFFF, 1, 30, now) is not None:
            added += 1
    assert layer.dropped == 0, layer.dropped
    assert added == 100
    assert layer.count() <= 20, layer.count()
