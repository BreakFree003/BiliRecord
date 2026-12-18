import pytest

from bilirec.post.srt_utils import (
    _format_ts,
    _parse_ts,
    clip_entries_to_duration,
    entries_to_anchored_text,
    entry_duration,
    entry_end,
    entry_start,
    find_repetition,
    format_mmss,
    merge_short_entries,
    merge_srt_file,
    parse_srt_text,
    snap_to_entries,
    split_long_entries,
)


def test_parse_srt_text_basic():
    raw = "1\n00:00:01,000 --> 00:00:02,000\n你好\n\n2\n00:00:02,000 --> 00:00:03,000\n世界"
    entries = parse_srt_text(raw)
    assert len(entries) == 2
    assert entries[0] == (1, "00:00:01,000 --> 00:00:02,000", "你好")
    assert entries[1] == (2, "00:00:02,000 --> 00:00:03,000", "世界")


def test_parse_srt_text_empty():
    assert parse_srt_text("") == []
    assert parse_srt_text("   ") == []


def test_parse_ts():
    assert _parse_ts("00:00:01,000") == 1.0
    assert _parse_ts("00:01:00,000") == 60.0
    assert _parse_ts("01:00:00,000") == 3600.0


def test_parse_ts_short():
    assert _parse_ts("00:00") == 0.0
    assert _parse_ts("01:30") == 90.0
    assert _parse_ts("91:01") == 5461.0
    assert _parse_ts("168:05") == 10085.0


def test_entry_start_end():
    e = (1, "00:00:05,000 --> 00:00:10,000", "test")
    assert entry_start(e) == 5.0
    assert entry_end(e) == 10.0


def test_entries_to_anchored_text():
    entries = [
        (1, "00:00:01,000 --> 00:00:02,000", "你好世界"),
        (2, "00:00:02,500 --> 00:00:04,000", "测试一下"),
        (3, "00:00:05,000 --> 00:00:06,000", "再来一句。"),
    ]
    text = entries_to_anchored_text(entries, target_chars=10)
    # 每条 ≥10 字符 → 各自成块，块间空行
    assert text.split("\n\n") == [
        "[00:01] 你好世界", "[00:02] 测试一下", "[00:05] 再来一句。"
    ]

    # 目标更长时多条合进一块，但每条都有自己的行首时间戳
    entries = [
        (1, "00:00:01,000 --> 00:00:02,000", "第一句。"),
        (2, "00:00:03,500 --> 00:00:04,000", "第二句。"),
        (3, "00:00:06,000 --> 00:00:07,000", "第三句。"),
    ]
    text = entries_to_anchored_text(entries)
    assert text.split("\n\n") == [
        "[00:01] 第一句。\n[00:03] 第二句。\n[00:06] 第三句。"
    ]


def test_snap_to_entries():
    entries = [
        (1, "00:00:01,000 --> 00:00:02,000", "a"),
        (2, "00:00:10,000 --> 00:00:11,000", "b"),
        (3, "00:00:30,000 --> 00:00:31,000", "c"),
    ]
    assert snap_to_entries("00:00:09", entries) == "00:10"  # 距 10s 差 1s → 吸附
    assert snap_to_entries("00:00:05", entries) == "00:01"  # 距 1s 差 4s 更近 → 吸附到 1s
    assert snap_to_entries("00:00:14", entries) == "00:10"  # 距 10 差 4s ≤10 → 吸附
    assert snap_to_entries("00:00:25", entries) == "00:30"  # 距 30 差 5s → 吸附
    assert snap_to_entries("00:02:00", entries) == "00:02:00"  # 偏差过大不吸附(保留原格式)


def test_snap_to_entries_edge():
    entries = [(1, "00:00:05,000 --> 00:00:06,000", "a")]
    assert snap_to_entries("00:00:04", entries) == "00:05"
    assert snap_to_entries("00:00:06", entries) == "00:05"  # 与 6s 相同距离,取首个


def test_entries_to_anchored_text_empty():
    assert entries_to_anchored_text([]) == ""


def test_format_mmss():
    assert format_mmss(0) == "00:00"
    assert format_mmss(60) == "01:00"
    assert format_mmss(90) == "01:30"
    # ≥1h 用标准 HH:MM:SS，禁止 61:01 式 MM:SS（LLM 易误读为 61 秒 1 分）
    assert format_mmss(3661) == "1:01:01"
    assert format_mmss(7200) == "2:00:00"


def test_format_mmss_invalid_inputs():
    # NaN/Inf 无法 int()，负数产生 "-1:59" 垃圾值：一律兜底 00:00
    assert format_mmss(float("nan")) == "00:00"
    assert format_mmss(float("inf")) == "00:00"
    assert format_mmss(-30) == "00:00"
    assert format_mmss(-3661) == "00:00"
    assert format_mmss("90") == "01:30"  # 兼容数字字符串
    assert format_mmss("abc") == "00:00"


def _e(i, s, e, t):
    return (i, f"{s} --> {e}", t)


def test_merge_short_entries_consecutive():
    entries = [
        _e(1, "00:00:01,000", "00:00:01,500", "你"),
        _e(2, "00:00:01,600", "00:00:02,000", "好"),
        _e(3, "00:00:02,100", "00:00:03,000", "世界"),
    ]
    merged = merge_short_entries(entries)
    assert len(merged) == 1
    assert merged[0][2] == "你好世界"
    assert merged[0][1].startswith("00:00:01,000 --> 00:00:03,000")


def test_merge_short_entries_keeps_long():
    entries = [
        _e(1, "00:00:01,000", "00:00:02,000", "这是一句完整的话。" * 3),
        _e(2, "00:00:02,200", "00:00:03,000", "嗯"),
    ]
    merged = merge_short_entries(entries)
    assert len(merged) == 2


def test_merge_short_entries_gap_too_large():
    entries = [
        _e(1, "00:00:01,000", "00:00:01,500", "嗯"),
        _e(2, "00:00:03,000", "00:00:03,500", "好"),
    ]
    merged = merge_short_entries(entries)
    assert len(merged) == 2


def test_merge_short_entries_ordering():
    entries = [
        _e(1, "00:00:01,000", "00:00:01,500", "啊"),
        _e(2, "00:00:01,600", "00:00:02,000", "对"),
        _e(3, "00:00:02,500", "00:00:04,000", "这是一句完整的话。" * 3),
        _e(4, "00:00:04,100", "00:00:04,500", "哦"),
    ]
    merged = merge_short_entries(entries)
    # 1+2 合并(间隔0.1s)；3 独立；4 与 3 间隔 0.1s → 无条件合并进 3
    assert len(merged) == 2
    assert [entry_start(m) for m in merged] == sorted(entry_start(m) for m in merged)


def test_merge_short_entries_empty():
    assert merge_short_entries([]) == []


def test_merge_short_entries_duration_cap():
    # 连续短条目(gap≤0.2s)会无限合并 → 超出 max_duration 后停止
    entries = []
    t = 0.0
    for i in range(1, 30):
        s = f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{t % 60:05.3f}".replace(".", ",")
        end_ts = (t + 0.5) % 60
        e = (
            f"{int((t + 0.5) // 3600):02d}:{int((t + 0.5) % 3600 // 60):02d}:{end_ts:05.3f}"
        ).replace(".", ",")
        entries.append(_e(i, s, e, "嗯"))
        t += 0.6
    merged = merge_short_entries(entries)
    # 默认 max_duration=10s：每组跨度 ≤10s，且不会出现单个条目 >10s
    assert len(merged) > 1
    for m in merged:
        assert entry_end(m) - entry_start(m) <= 10.0


def test_merge_short_entries_duration_cap_explicit():
    entries = [
        _e(1, "00:00:01,000", "00:00:01,500", "你"),
        _e(2, "00:00:01,600", "00:00:02,000", "好"),
        _e(3, "00:00:02,100", "00:00:02,500", "啊"),
        _e(4, "00:00:02,600", "00:00:03,000", "哦"),
        _e(5, "00:00:03,100", "00:00:03,500", "哎"),
    ]
    merged = merge_short_entries(entries, max_duration=2.0)
    # 前两条合并(跨度1.0s)，第三条加入后跨度 1.5s≤2s 继续，第四条 2.0s≤2s，第五条 2.5s>2s 断开
    assert len(merged) >= 2
    assert merged[0][1].startswith("00:00:01,000 --> 00:00:03,000")
    assert merged[1][1].startswith("00:00:03,100")


def test_split_long_entries_by_punct():
    entries = [_e(1, "00:00:00,000", "00:00:30,000", "第一句。第二句！第三句？第四句，第五句。")]
    split = split_long_entries(entries, max_duration=10)
    assert len(split) >= 3
    assert all(entry_duration(s) <= 10.0 for s in split)
    # 文本完整性：拼接后与原文本一致（去掉空白差异）
    assert "".join(s[2] for s in split) == entries[0][2]
    # 语义边界保留：第一段应从句子起点开始
    assert split[0][2].startswith("第一句")


def test_split_long_entries_keeps_short():
    entries = [
        _e(1, "00:00:00,000", "00:00:05,000", "短句"),
        _e(2, "00:00:05,000", "00:00:40,000", "很长的一段话" * 10),
    ]
    split = split_long_entries(entries, max_duration=10)
    assert len(split) == 5  # 1 短 + 4 段（35s/10s → 4 段）
    assert all(entry_duration(s) <= 10.0 for s in split)


def test_parse_srt_text_skips_bad_index():
    """块首行非数字（脏块）→ ValueError 跳过该块，不中断其余正常块。"""
    raw = "abc\n00:00:01,000 --> 00:00:02,000\n脏数据\n\n1\n00:00:02,000 --> 00:00:03,000\n正常"
    entries = parse_srt_text(raw)
    assert len(entries) == 1
    assert entries[0][2] == "正常"


def test_format_ts_carry():
    """SRT 时间戳进位：毫秒进秒、秒进分、分进时。"""
    assert _format_ts(59.9997) == "00:01:00,000"  # ms 1000 → 秒进位 → 分进位
    assert _format_ts(59.5) == "00:00:59,500"
    assert _format_ts(3599.9997) == "01:00:00,000"  # 秒→分→时连锁进位
    assert _format_ts(3600.0) == "01:00:00,000"


def test_merge_short_entries_short_pair_within_max_gap():
    """间隔 > time_merge_gap(0.2s) 但 ≤ max_gap(0.5s) 且两条都短 → 合并。"""
    entries = [
        _e(1, "00:00:01,000", "00:00:01,500", "嗯"),
        _e(2, "00:00:01,900", "00:00:02,300", "好"),
    ]
    merged = merge_short_entries(entries)  # gap = 0.4s
    assert len(merged) == 1
    assert merged[0][2] == "嗯好"


def test_split_long_entries_no_punct():
    """无标点长文本 → 按字符比例强制切分，每段时长不超限。"""
    text = "字" * 100
    entries = [_e(1, "00:00:00,000", "00:00:50,000", text)]
    split = split_long_entries(entries, max_duration=10)
    assert len(split) >= 5
    assert all(entry_duration(s) <= 10.0 for s in split)
    assert "".join(s[2] for s in split) == text


def test_merge_srt_file_empty_returns_zero(tmp_path):
    """空/无条目 SRT 文件 → merge_srt_file 返回 0（幂等，不写坏文件）。"""
    p = tmp_path / "empty.srt"
    p.write_text("", encoding="utf-8")
    assert merge_srt_file(str(p)) == 0
    p.write_text("  \n\n", encoding="utf-8")
    assert merge_srt_file(str(p)) == 0


def test_merge_srt_file_repairs_zero_length_entries(tmp_path):
    """零长条目（外部 ASR 原始输出就有）必须补成可显示条目：文字不丢、顺序不乱、幂等。

    模拟线上曾出现的零长条目形态（本地条目数多于线上，B 站会丢掉 0 秒条目）：
    - 单字 '续，' 后一条隔 1.12s ⇒ 空档够 ⇒ 补成 0.5s
    - 单字 '尾' 后一条隔 0.30s ⇒ 空档不够 ⇒ 文本并入下一条开头（不占时间、不改顺序）
    判别力：去掉 `pad_zero_length_entries` 后仍有 0 秒条目 ⇒ 本用例断言失败。
    """
    raw = (
        "1\n00:00:04,560 --> 00:00:09,120\n第一段测试字幕内容\n\n"
        "2\n00:00:11,040 --> 00:00:11,040\n续，\n\n"
        "3\n00:00:12,160 --> 00:00:15,040\n第二段测试字幕内容，\n\n"
        "4\n00:00:20,000 --> 00:00:20,000\n尾\n\n"
        "5\n00:00:20,300 --> 00:00:21,000\n尾字开头的下一句\n"
    )
    p = tmp_path / "a.srt"
    p.write_text(raw, encoding="utf-8")
    text_before = "".join(e[2] for e in parse_srt_text(raw))

    assert merge_srt_file(str(p)) == 4, "5 条里 1 条被并入下一条 ⇒ 应为 4 条"
    entries = parse_srt_text(p.read_text(encoding="utf-8"))

    assert all(entry_end(e) > entry_start(e) for e in entries), "仍有零长条目"
    assert "".join(e[2] for e in entries) == text_before, "文字丢失或顺序被打乱"
    for a, b in zip(entries, entries[1:], strict=False):
        assert entry_end(a) <= entry_start(b), f"补时长后与下一条重叠：{a} / {b}"

    assert entries[1][2] == "续，"
    assert entry_duration(entries[1]) == 0.5
    assert entries[3][2].startswith("尾"), entries[3][2]

    once = p.read_text(encoding="utf-8")
    assert merge_srt_file(str(p)) == 4
    assert p.read_text(encoding="utf-8") == once, "补零长后必须幂等"


def test_clip_entries_to_duration_clamps_and_drops():
    """上传前按视频时长裁尾：跨界条目收 end，起点越界的整条丢弃。

    2026-10-17 线上：9188.18s 视频的 SRT 尾条到 9192.0s，B 站 79014
    「字幕时间点超过视频时间长度」整份退回（见 docs/post-pipeline.md 的字幕一节）。
    """
    entries = [
        _e(1, "02:33:03,629", "02:33:07,789", "正常"),
        _e(2, "02:33:07,229", "02:33:08,789", "跨界"),
        _e(3, "02:33:09,069", "02:33:10,509", "越界"),
        _e(4, "02:33:10,749", "02:33:12,029", "更晚"),
    ]
    clipped = clip_entries_to_duration(entries, duration=9188.0)
    assert [e[2] for e in clipped] == ["正常", "跨界"]
    assert [e[0] for e in clipped] == [1, 2], "序号要重排"
    assert entry_end(clipped[1]) == 9187.9, "跨界条目 end 应收到 duration - margin"
    assert entry_start(clipped[1]) == 9187.229, "裁剪不得移动 start"


def test_clip_entries_to_duration_noop_without_known_duration():
    """时长未知（0/None）时不裁剪——宁可照旧上传，也不能把字幕整份丢掉。"""
    entries = [_e(1, "00:00:01,000", "00:00:02,000", "保留")]
    assert clip_entries_to_duration(entries, 0) == entries
    assert clip_entries_to_duration(entries, None) == entries


def test_merge_srt_file_is_idempotent_across_split_boundary(tmp_path):
    """split 造出的新邻居必须再合并到不动点，否则每重跑一次就再少几条。

    2026-10-17 线上实测 2203 → 2201：长条目 22.8–47.8s 先拆成三段，尾段 'abc'
    与下一组 '。啊'（间隔 0.5s、都 ≤3 字、合计 ≤10s）在第一遍 split 后才变成
    可合并邻居。判别力：去掉 split 后的 merge 后，第二次调用会 4 → 3 条。
    """
    p = tmp_path / "a.srt"
    p.write_text(
        "1\n00:00:22,800 --> 00:00:47,800\n"
        "abcdefghij，abcdefghij，abcdefghij，abcdefghij，abc\n\n"
        "2\n00:00:48,300 --> 00:00:48,600\n。\n\n"
        "3\n00:00:48,800 --> 00:00:54,800\n啊\n",
        encoding="utf-8",
    )
    first = merge_srt_file(str(p))
    once = p.read_text(encoding="utf-8")
    assert "abc。啊" in once, "split 后新出现的可合并邻居必须合并"
    assert merge_srt_file(str(p)) == first
    assert p.read_text(encoding="utf-8") == once, "第二次调用必须稳定"


def _cue(idx, text, start="00:00:01,000", end="00:00:01,500"):
    return (idx, f"{start} --> {end}", text)


def test_find_repetition_catches_asr_loop():
    """存量坏条目形态：0.5 秒 975 字，同一句英文在一条内重复约 20 遍。

    判别点：把 `find_repetition` 的 `min_repeats` 调到 51（或返回 None），这条红。
    模拟历史字幕样本中单条重复约 20 遍的现象（B 站 79014 的触发点）。
    """
    text = "seenhowdecisionsmadeinWashington" * 20
    hit = find_repetition([_cue(1226, text)])

    assert hit is not None
    assert hit[0] == 1226
    assert hit[1] in "seenhowdecisionsmadeinWashington"


def test_find_repetition_allows_normal_and_short_cues():
    """正常字幕（同一短语出现两次、短句）不能误判 —— 误判会静默跳过字幕上传。"""
    assert find_repetition([_cue(1, "我们 今天 聊 三件 事。")]) is None
    twice = "这个 观点 很 重要，" * 2
    assert find_repetition([_cue(2, twice)]) is None


def test_merge_srt_file_is_atomic_when_replace_fails(tmp_path, monkeypatch):
    """写回失败必须抛 SrtWriteError 且原文件逐字节不变（不能留半份）。"""
    import os

    from bilirec.post import srt_utils

    srt = tmp_path / "a.srt"
    original = "1\n00:00:00,000 --> 00:00:01,000\n你好\n"
    srt.write_text(original, encoding="utf-8")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(srt_utils.SrtWriteError):
        merge_srt_file(str(srt))
    assert srt.read_text(encoding="utf-8") == original
    assert not list(tmp_path.glob("*.tmp")), "失败的临时文件没有清掉"


def test_srt_is_usable_detects_manifested_truncation(tmp_path):
    from bilirec.post import srt_utils

    srt = tmp_path / "a.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
    (tmp_path / "a.srt.manifest.json").write_text(
        '{"entries": 2, "last_end": 20.0}', encoding="utf-8")
    assert srt_utils.srt_is_usable(srt, expected_seconds=300) is False
    assert srt_utils.srt_is_usable(srt, expected_seconds=21) is True


def test_srt_is_usable_without_manifest_accepts_legacy(tmp_path):
    from bilirec.post import srt_utils

    srt = tmp_path / "a.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
    assert srt_utils.srt_is_usable(srt, expected_seconds=300) is True
    assert srt_utils.srt_is_usable(tmp_path / "missing.srt") is False
