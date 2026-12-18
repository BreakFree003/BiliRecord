"""状态机(bilirec/post/state.py)的契约测试。

守三件事,每件都能因为真实故障变红:
1. **词汇表不漂**:代码里写出的每个 stage 字面量都必须在状态机里登记
   (没登记 ⇒ `--status` 显示「未登记」、`_DONE_STAGES` 之类的派生集合漏掉它)。
2. **终态不被自动流程复活**:`article_rejected` 这类人工闸门状态不得被
   `_process_video` 重置成 pending —— 这是 2026-10 事故的形态,回归用例走
   `_process_video`(装配层),不是只测 `update_meta`。
3. **图覆盖真实执行**:主流程跑一遍不得产生任何非法转移记录。
"""

import ast
from pathlib import Path

import pytest

from bilirec.post import state
from bilirec.post.meta import load_meta, update_meta

REPO = Path(__file__).resolve().parents[2]


def _stage_literals():
    """扫生产代码里的 `stage="..."` 字面量:关键字实参 与 `{"stage": "..."}` 字典键。

    只扫 `bilirec/post/`(不含 tests) —— 测试要**故意**写存量里已消失的 stage
    值(如 `uploading`)来模拟老 meta,那种字面量不该被登记表约束。

    **限制**:只看字面量。`stage=_note_final_stage(x)` 这类动态值扫不到,所以
    `note_pending` / `note_rejected` 这些由函数算出来的终态**不在这条用例的守护范围里**
    (它们由 test_cli 的行为用例守)。
    """
    found = {}
    for base in ("bilirec.post",):
        for path in (REPO / base).rglob("*.py"):
            if "tests" in path.parts:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:  # pragma: no cover —— 语法错由 ruff/pytest 先报
                continue
            for node in ast.walk(tree):
                pairs = []
                if isinstance(node, ast.Call):
                    pairs = [(kw.arg, kw.value) for kw in node.keywords]
                elif isinstance(node, ast.Dict):
                    pairs = [
                        (k.value if isinstance(k, ast.Constant) else None, v)
                        for k, v in zip(node.keys, node.values, strict=False)
                    ]
                for key, value in pairs:
                    if key != "stage" or not isinstance(value, ast.Constant):
                        continue
                    if isinstance(value.value, str):
                        found.setdefault(value.value, []).append(
                            f"{path.relative_to(REPO)}:{node.lineno}"
                        )
    return found


def test_every_stage_written_by_code_is_registered():
    """新增 stage 必须登记,否则状态机对它一无所知。

    这条用例的判别点:在任意模块写一句 `update_meta(v, stage="brand_new")`,
    它必红 —— 而漏登记的后果是真实故障(状态机不知道它是不是终态,
    `--status` 只能说「未登记」,派生集合全漏)。
    """
    unregistered = {
        name: places for name, places in _stage_literals().items() if not state.is_known(name)
    }
    assert unregistered == {}, f"这些 stage 没在 bilirec/post/state.py 登记: {unregistered}"


def test_needs_manual_and_auto_retry_are_different_questions():
    """「要人工」与「会自动重试」是两个判据 —— `season_pending` 是区分点。

    它会被下一轮重试(不是人工闸门)，但不等于「已终态」。哪天有人把这两件事
    合成一个集合，这条会红。
    """
    assert "season_pending" not in state.HUMAN_GATED
    assert state.needs_manual({"stage": "season_pending"}) is False
    assert state.check_transition("season_pending", "pending") == [], "它必须还能被下一轮重试"
    for stage in ("article_rejected", "note_rejected", "video_rejected"):
        assert state.needs_manual({"stage": stage}) is True
        assert state.check_transition(stage, "pending"), f"{stage} 不得被重置"


def test_merge_pipeline_stages_are_gone():
    """合并链路已删除：这些 stage 不再登记，代码里再写它们会报「未登记」。

    判别点：把任何一个死 stage 加回 `STAGE_SPECS`，这条会红 —— 词汇表留着死值，
    `--status` 会把人叫去处理一个永远不会出现的状态。
    """
    for gone in ("segment_ready", "merged", "merge_failed", "parse_failed",
                 "multi_segment_unsupported"):
        assert state.is_known(gone) is False, gone
        assert state.check_transition("pending", gone), f"{gone} 已删除，写入必须报未登记"
    assert not hasattr(state, "ABSORB_EXCLUDED"), "absorbable/ABSORB_EXCLUDED 是合并链路的概念，已删"


def test_terminal_stage_cannot_be_reset_to_pending():
    """硬规则:人工闸门状态不得被自动流程重置为 pending(会抹掉终态并重跑整条链路)。"""
    for stage in sorted(state.HUMAN_GATED):
        assert state.check_transition(stage, "pending"), f"{stage} → pending 必须非法"
    # 可自动重试的 stage 允许回 pending(每轮运行的重入点)
    assert state.check_transition("note_pending", "pending") == []
    assert state.check_transition("upload_failed", "pending") == []


def test_done_leaves_only_for_known_reasons():
    """`done` 的出边只有四条:退回终态(存量)/ 清理 / 合集兜底(存量)/ 人工原地重发笔记。

    写死「terminal ⇒ 无出边」会把人工脚本这条真实路径判成违规,下一个人就会把校验删掉。
    文章事后退回不再自动兜底，所以 `done → article_fallback_*` 必须保持非法。
    """
    for dst in (
        "article_rejected",
        "cleaned",
        "season_pending",
        "note_attached",
    ):
        assert state.check_transition("done", dst) == [], dst
    for dst in (
        "pending",
        "transcribing",
        "analyzing",
        "article_auditing",
        "article_fallback_pending",
        "article_fallback_published",
    ):
        assert state.check_transition("done", dst), dst


def test_article_fallback_published_is_terminal_but_not_a_human_gate():
    """文章没过审但兜底成了：终态、无需人工；三条写入路径都要在状态机图里。

    漏登记 / 漏在 `_EDGES` 里的后果不是报错，而是 `--status` 说「未登记」并把
    这场排进「需要人工处理」——正好把人叫回来看一件已经做完的事。
    """
    assert "article_fallback_published" in state.DONE_STAGES
    assert not state.is_human_gated("article_fallback_published")
    assert state.needs_manual({"stage": "article_fallback_published"}) is False
    for src in ("article_auditing", "analyzed", "article_rejected"):
        assert state.check_transition(src, "article_fallback_published") == [], src
    assert state.check_transition("article_fallback_published", "pending"), "终态不得被重置"

    # 兜底没发成是可自动重试态(与 note_pending 同语义),不是人工闸门
    assert "article_fallback_pending" in state.AUTO_RETRY
    assert state.needs_manual({"stage": "article_fallback_pending"}) is False
    assert state.check_transition("article_fallback_pending", "pending") == [], "下轮重入点"
    assert state.check_transition("article_fallback_pending", "article_fallback_published") == []
    assert state.check_transition("analyzed", "article_fallback_pending") == []
    # 兜底终态的两条真实出边：cleanup 删 flv、人工工具重投
    assert state.check_transition("article_fallback_published", "cleaned") == []
    assert state.check_transition("article_fallback_published", "article_auditing") == []


def test_success_path_edges_are_registered():
    """翻公开成功后先写 uploaded、publish 再从这里写 done/附件段。

    判别点：删掉 `_EDGES` 里 pending→uploaded 或 uploaded→done，严格模式下的
    成功主流程会抛 StateViolation（tests/test_scan_e2e.py 的 e2e 用例守这条）。
    """
    assert state.check_transition("pending", "uploaded") == []
    assert state.check_transition("uploaded", "done") == []
    for dst in ("note_attached", "note_pending", "note_failed",
                "note_fallback_published", "subtitle_failed", "season_pending"):
        assert state.check_transition("uploaded", dst) == [], dst
    # 不许直接从 pending 落 done：必须先经过 uploaded（上传轨的进度要可读）
    assert state.check_transition("pending", "done"), "pending→done 不该被放行"


def test_unregistered_stage_value_is_reported():
    assert state.check_transition("pending", "brand_new")
    assert state.check_transition(None, "brand_new")
    # 首次写入(无 meta)不校验边,只校验词汇表
    assert state.check_transition(None, "pending") == []


def test_removed_stage_value_still_works():
    """存量 meta 可能带历史 stage 值(如已废弃的 `uploading`)，读侧必须照常放行。"""
    assert state.check_transition("uploading", "pending") == []
    assert state.check_transition("uploading", "transcribed") == []
    # 已从词汇表删除的旧 stage 同理：存量 src 放行，写成 dst 则报未登记
    assert state.check_transition("merged", "done") == []
    assert state.check_transition("pending", "merged")


def test_illegal_transition_is_recorded_not_raised(tmp_path, capsys, monkeypatch):
    """默认只记不抛(判定不得成为新的停机原因),记录落在 meta 供 triage 读。"""
    monkeypatch.delenv(state.STRICT_ENV, raising=False)  # 本用例测的就是非严格模式
    video = tmp_path / "主播2026-11-01T20_00_00.flv"
    update_meta(video, stage="article_rejected", article_id=1)
    update_meta(video, stage="pending")
    meta = load_meta(video)
    assert meta["stage"] == "pending"
    assert meta["stage_violations"], "非法转移必须留痕"
    assert "article_rejected" in capsys.readouterr().err


def test_strict_mode_raises(tmp_path, monkeypatch):
    video = tmp_path / "主播2026-11-01T20_00_00.flv"
    update_meta(video, stage="article_rejected")
    monkeypatch.setenv(state.STRICT_ENV, "1")
    with pytest.raises(state.StateViolation):
        update_meta(video, stage="pending")


def test_stage_history_is_bounded_and_ordered(tmp_path):
    video = tmp_path / "主播2026-11-01T20_00_00.flv"
    for stage in ("pending", "transcribing", "transcribed", "analyzing", "analyzed"):
        update_meta(video, stage=stage)
    assert load_meta(video)["stage_history"] == [
        "pending",
        "transcribing",
        "transcribed",
        "analyzing",
        "analyzed",
    ]
    update_meta(video, stage="analyzed", outline=[])  # 同值不重复记
    assert len(load_meta(video)["stage_history"]) == 5
    # 反复重试(pending 重入 + 再前进)也只留最后 10 条
    for _ in range(10):
        update_meta(video, stage="pending")
        update_meta(video, stage="transcribing")
    history = load_meta(video)["stage_history"]
    assert len(history) == 10, "历史必须封顶,否则 meta 无界增长"
    assert history[-2:] == ["pending", "transcribing"]


# ---------- 装配级:被杀掉的终态不得被自动流程复活 ----------


def test_video_rejection_is_a_human_gate_with_a_manual_way_back():
    """退回是人工闸门：不自动重试、不被吸收、也不能被重置成 pending。

    判别点：把 `video_rejected` 的 `needs_human` 改成 False，或删掉
    `_EDGES["video_rejected"]`，这条会红。它是 2026-11-11 那次「退回 3 次、
    stage 一直停在 analyzed」的直接对治。
    """
    assert state.is_human_gated("video_rejected")
    assert "video_rejected" not in state.DONE_STAGES, "改后重投是常见路径，删 flv 另说"
    assert state.needs_manual({"stage": "video_rejected"}) is True
    assert state.check_transition("analyzed", "video_rejected") == []
    assert state.check_transition("uploaded", "video_rejected") == [], "人工薄壳也要能写"
    for src in ("note_attached", "note_pending", "subtitle_failed", "season_pending"):
        assert state.check_transition(src, "video_rejected") == [], src
    assert state.check_transition("video_rejected", "analyzed") == [], "人工清闸续跑"
    assert state.check_transition("video_rejected", "cleaned") == []
    assert state.check_transition("video_rejected", "pending"), "硬规则：闸门不得回 pending"


def test_legacy_subtitle_bad_manual_no_longer_gates():
    """2026-11-15 起字幕失败不再转人工：存量 `subtitle_bad_manual` 必须失效。

    判别点：恢复 `needs_manual` 里的 `subtitle_bad_manual` 分支，这条红。
    """
    meta = {"stage": "subtitle_failed", "subtitle_bad_manual": True}
    assert state.needs_manual(meta) is False


def test_cleanup_is_a_universal_sink():
    """`cleaned` 只表示「flv 已不存在」，任何 stage 都可能被清理收到这里。

    2026-11-13 起 cleanup 会删「已发布且冻结」的可重试 stage（subtitle_failed /
    note_pending / analyzed）。不给它们开 `→ cleaned` 的话，严格模式下清理会在
    update_meta 处报图外转移，而故障点只是「文件被删了」这件事实。
    """
    for src in (
        "subtitle_failed",
        "note_pending",
        "analyzed",
        "article_rejected",
        "video_rejected",
    ):
        assert state.check_transition(src, "cleaned") == [], src
