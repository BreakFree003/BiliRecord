"""状态查询：分组、stage 描述、人工提示、人读字段、JSON 入口。"""

import json
import time

from bilirec.post import meta, state, status


def make_flv(tmp_path, stage=None, stamp="2026-12-13T14_00_00"):
    path = tmp_path / f"测试主播_10005_{stamp}.flv"
    path.write_bytes(b"FLV")
    if stage:
        meta.update_meta(path, stage=stage)
    return path


def test_describe_video_pending(tmp_path):
    path = make_flv(tmp_path)
    row = status.describe_video(path)
    assert row["stage"] is None
    assert not row["done"] and not row["needs_manual"]
    assert "自动" in row["next_step"] or "手动" in row["next_step"]


def test_collect_groups_manual_first_then_done(tmp_path):
    done = make_flv(tmp_path, "done", "2026-12-13T14_00_00")
    failed = make_flv(tmp_path, "video_rejected", "2026-12-13T14_01_00")
    pending = make_flv(tmp_path, None, "2026-12-13T14_02_00")
    rows = status.collect(tmp_path)
    assert [r["file"] for r in rows] == [failed.name, pending.name, done.name]
    text = status.render(rows)
    assert "需要人工处理" in text and "已完成" in text


def test_status_shows_hold_reason(tmp_path):
    """hold 场次要把原因显示出来，否则人只看到「会自动重试」却永远等不到。"""
    video = make_flv(tmp_path)
    meta.update_meta(video, stage="uploaded", bvid="BV1xx",
                     next_retry_at=time.time() + 30 * 86400,
                     wait_reason="public_visible=false：等人工翻公开")
    row = status.describe_video(video)
    assert row["wait_reason"] == "public_visible=false：等人工翻公开"
    assert "public_visible" in row["next_step"]
    text = status.render([row])
    assert "public_visible" in text


def test_status_json(tmp_path, capsys):
    make_flv(tmp_path, "done")
    code = status.main(["--record-dir", str(tmp_path), "--json"])
    assert code == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["done"] is True


def test_status_exposes_retry_schedule(tmp_path):
    video = tmp_path / "主播_10001_2026-12-13T10_00_00.flv"
    video.write_bytes(b"FLV")
    meta.update_meta(video, stage="analyze_failed", attempts=3,
                     next_retry_at=time.time() + 600,
                     last_error="RuntimeError: boom")
    row = status.describe_video(video)
    assert row["attempts"] == 3
    assert "重试" in row["next_retry"]
    assert row["last_error"] == "RuntimeError: boom"
    assert row["upload_timeout"] is False
    assert row["held"] is False


def test_manual_next_step_is_used_for_gated_video(tmp_path, monkeypatch):
    """needs_manual 的已知 stage 走 manual_next_step；普通场次仍走 next_step。"""
    calls = []
    real = state.manual_next_step

    def spy(meta_data):
        calls.append(meta_data.get("stage"))
        return real(meta_data)

    monkeypatch.setattr(status.state, "manual_next_step", spy)
    gated = make_flv(tmp_path, "uploaded", "2026-12-13T14_00_00")
    meta.update_meta(gated, upload_timeout=True, bvid="BV1timeout")
    normal = make_flv(tmp_path, "analyze_failed", "2026-12-13T14_01_00")

    gated_row = status.describe_video(gated)
    assert calls == ["uploaded"]
    assert gated_row["needs_manual"] is True
    assert "ops confirm <flv> --apply" in gated_row["next_step"]

    normal_row = status.describe_video(normal)
    assert calls == ["uploaded"], "非人工场次不该调用 manual_next_step"
    assert normal_row["needs_manual"] is False
    assert normal_row["next_step"] == state.next_step("analyze_failed")


def test_upload_timeout_hint_points_to_confirm_and_state_set(tmp_path):
    video = make_flv(tmp_path, "uploaded")
    meta.update_meta(video, upload_timeout=True, bvid="BV1timeout")
    row = status.describe_video(video)
    text = row["next_step"]
    assert row["needs_manual"] is True
    assert "upload_timeout" in text
    assert "python -m bilirec ops confirm <flv> --apply" in text
    assert "python -m bilirec ops state set <flv> bvid=... avid=... cid=... --apply" in text
    assert "python -m bilirec ops run <flv> --apply" in text
    assert "python -m bilirec ops run --step publish <flv> --apply" in text
    assert "python -m bilirec ops run --step upload <flv> --apply" in text
    assert "--reprocess" not in text and "--force" not in text


def test_upload_need_manual_hint_points_to_marker_clear(tmp_path):
    video = make_flv(tmp_path, "upload_failed")
    meta.update_meta(video, upload_need_manual=True)
    row = status.describe_video(video)
    text = row["next_step"]
    assert row["needs_manual"] is True
    assert "python -m bilirec ops marker clear <flv> upload_need_manual --apply" in text
    assert "python -m bilirec ops run <flv> --apply" in text
    assert "--reprocess" not in text and "--force" not in text


def test_article_need_manual_hint_points_to_article_id_and_confirm(tmp_path):
    video = make_flv(tmp_path, "article_audit_failed")
    meta.update_meta(video, article_need_manual=True)
    row = status.describe_video(video)
    text = row["next_step"]
    assert row["needs_manual"] is True
    assert "article_id=12345" in text
    assert "python -m bilirec ops state set <flv> article_id=12345 --apply" in text
    assert "python -m bilirec ops confirm <flv> --apply" in text
    assert "python -m bilirec ops run <flv> --apply" in text
    assert "手填" not in text and "meta" not in text
    assert "--reprocess" not in text and "--force" not in text


def test_article_audit_failed_without_marker_still_uses_article_hint(tmp_path):
    """存量 meta 没写 article_need_manual 时也要靠 stage 认出文章待人工。"""
    video = make_flv(tmp_path, "article_audit_failed")
    row = status.describe_video(video)
    assert row["needs_manual"] is True
    assert "article_id=12345" in row["next_step"]


def test_unknown_stage_stays_manual(tmp_path):
    video = make_flv(tmp_path, "brand_new")
    row = status.describe_video(video)
    assert row["needs_manual"] is True
    assert "未知 stage" in row["next_step"]


def test_video_rejected_hints_point_to_ops(tmp_path):
    plain = make_flv(tmp_path, "video_rejected", "2026-12-13T14_00_00")
    plain_row = status.describe_video(plain)
    plain_text = plain_row["next_step"]
    assert "python -m bilirec ops state unset <flv> bvid avid cid --apply" in plain_text
    assert "python -m bilirec ops state set <flv> stage=analyzed --apply" in plain_text
    assert "python -m bilirec ops run <flv> --apply" in plain_text
    assert "python -m bilirec ops dismiss <flv> --apply" in plain_text

    transcode = make_flv(tmp_path, "video_rejected", "2026-12-13T14_01_00")
    meta.update_meta(transcode, video_reject_state=-16)
    text = status.describe_video(transcode)["next_step"]
    assert "python -m bilirec ops state unset <flv> bvid avid cid --apply" in text
    assert "python -m bilirec ops state set <flv> stage=analyzed --apply" in text
    assert "python -m bilirec ops run <flv> --apply" in text
    assert "python -m bilirec ops dismiss <flv> --apply" in text
    assert "手改" not in text and "清 meta" not in text
    assert "--reprocess" not in text and "--force" not in text


def test_legacy_gate_hints_point_to_ops_without_legacy_flags(tmp_path):
    note = make_flv(tmp_path, "note_rejected", "2026-12-13T14_00_00")
    note_text = status.describe_video(note)["next_step"]
    assert "python -m bilirec.post.admin note publish <flv> --apply --update-meta" in note_text
    assert "python -m bilirec ops state unset <flv> note_id --apply" in note_text
    assert "python -m bilirec ops state set <flv> stage=note_attached --apply" in note_text
    assert "python -m bilirec ops run --step publish <flv> --apply" in note_text
    assert "python -m bilirec ops dismiss <flv> --apply" in note_text
    assert "--reprocess" not in note_text and "--force" not in note_text

    article = make_flv(tmp_path, "article_rejected", "2026-12-13T14_01_00")
    article_text = status.describe_video(article)["next_step"]
    assert "python -m bilirec ops state set <flv> stage=article_auditing --apply" in article_text
    assert "python -m bilirec ops state unset <flv> article_id --apply" in article_text
    assert "python -m bilirec ops run --step publish <flv> --apply" in article_text
    assert "python -m bilirec ops dismiss <flv> --apply" in article_text
    assert "--reprocess" not in article_text and "--force" not in article_text


def test_note_locked_hint_points_to_ops_dismiss_once(tmp_path):
    video = make_flv(tmp_path, "note_rejected")
    meta.update_meta(video, note_pub_status=4)
    text = status.describe_video(video)["next_step"]
    assert "笔记已锁定" in text
    assert text.count("python -m bilirec ops dismiss <flv> --apply") == 1
    assert "--reprocess" not in text and "--force" not in text


def test_render_shows_retry_error_timeout_and_artifacts(tmp_path):
    video = make_flv(tmp_path, "analyze_failed")
    (tmp_path / f"{video.name}.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n",
                                                encoding="utf-8")
    meta.update_meta(video, attempts=3, next_retry_at=time.time() + 600,
                     last_error="RuntimeError: boom", upload_timeout=True)
    row = status.describe_video(video)
    text = status.render([row])
    assert "attempts=3" in text
    assert "next_retry=" in text and "分钟后重试" in text
    assert "last_error=RuntimeError: boom" in text
    assert "upload_timeout=true" in text
    assert "artifacts=" in text
    assert ".meta.json" in text and ".srt" in text


def test_render_default_row_keeps_fields_visible(tmp_path):
    video = make_flv(tmp_path, "analyze_failed")
    text = status.render([status.describe_video(video)])
    assert "attempts=0" in text
    assert "next_retry=无" in text
    assert "upload_timeout=false" in text
    assert "last_error=无" in text
    assert "artifacts=.meta.json" in text


def test_uploaded_has_actionable_next_step_after_gate_cleared(tmp_path):
    video = make_flv(tmp_path, "uploaded")
    row = status.describe_video(video)
    assert row["needs_manual"] is False
    text = row["next_step"]
    assert "自动复查审核/翻公开" in text
    assert "python -m bilirec ops run <flv> --apply" in text
    assert "python -m bilirec ops run --step publish <flv> --apply" in text


def test_transition_stages_do_not_render_empty_next_step(tmp_path):
    for idx, stage in enumerate(("transcribing", "analyzing")):
        video = make_flv(tmp_path, stage, f"2026-12-13T14_0{idx}_00")
        row = status.describe_video(video)
        assert row["next_step"] == "等自动推进"
        assert "下一步：等自动推进" in status.render([row])


def test_known_hold_codes_map_to_actionable_ops(tmp_path):
    """hold_manual 写的机器码 wait_reason 要能直接看出原因并照着命令处置。"""
    cases = [
        (
            "toc_attempt_unknown",
            "uploaded",
            [
                "python -m bilirec ops confirm <flv> --apply",
                "python -m bilirec ops run --step publish <flv> --apply",
                "python -m bilirec ops state set <flv> toc_rpid=<rpid> toc_hash=<md5> --apply",
                "python -m bilirec.post.admin reply top <flv> <rpid> --apply",
            ],
        ),
        (
            "public_flip_ineffective",
            "uploaded",
            [
                "python -m bilirec ops confirm <flv> --apply",
                "python -m bilirec ops run --step publish <flv> --apply",
                "python -m bilirec ops run --step upload <flv> --apply",
            ],
        ),
        (
            "note_missing_id",
            "note_failed",
            [
                "python -m bilirec ops state set <flv> note_id=<note_id> --apply",
                "python -m bilirec ops confirm <flv> --apply",
                "python -m bilirec ops run --step publish <flv> --apply",
            ],
        ),
        (
            "note_ambiguous",
            "note_failed",
            [
                "python -m bilirec ops state set <flv> note_id=<note_id> --apply",
                "python -m bilirec.post.admin note delete <flv> <note_id> --apply",
                "python -m bilirec ops confirm <flv> --apply",
                "python -m bilirec ops run --step publish <flv> --apply",
            ],
        ),
        (
            "fallback_comment_attempt_unknown",
            "note_attached",
            [
                "python -m bilirec ops state set <flv> note_fallback_comment_rpid=<rpid> --apply",
                "python -m bilirec ops confirm <flv> --apply",
                "python -m bilirec ops run --step publish <flv> --apply",
            ],
        ),
        (
            "article_fallback_dyn_attempt_unknown",
            "article_fallback_pending",
            [
                "python -m bilirec ops confirm <flv> --apply",
                "python -m bilirec ops run --step publish <flv> --apply",
                "python -m bilirec ops state set <flv> stage=article_fallback_published --apply",
            ],
        ),
    ]
    for idx, (code, stage, snippets) in enumerate(cases):
        case_dir = tmp_path / code
        case_dir.mkdir()
        video = make_flv(case_dir, stage, f"2026-12-13T14_{idx:02d}_00")
        meta.update_meta(video, wait_reason=code,
                         next_retry_at=time.time() + 30 * 86400)
        row = status.describe_video(video)
        assert row["wait_reason"] == code
        assert row["held"] is True
        assert row["needs_manual"] is False, code
        assert row["next_step"] == state.HOLD_NEXT_STEP[code]
        for snippet in snippets:
            assert snippet in row["next_step"], (code, snippet)
        text = status.render([row])
        assert code in text, f"render 要显示原因码 {code}"
        for snippet in snippets:
            assert snippet in text, (code, snippet)
        assert "会自动重试" not in text


def test_hold_only_row_gets_its_own_group(tmp_path):
    held = make_flv(tmp_path, "uploaded", "2026-12-13T14_00_00")
    meta.update_meta(held, bvid="BV1hold",
                     wait_reason="public_visible=false：等人工翻公开",
                     next_retry_at=time.time() + 30 * 86400)
    manual = make_flv(tmp_path, "video_rejected", "2026-12-13T14_01_00")
    normal = make_flv(tmp_path, "analyze_failed", "2026-12-13T14_02_00")
    done = make_flv(tmp_path, "done", "2026-12-13T14_03_00")

    rows = status.collect(tmp_path)
    assert [r["file"] for r in rows] == [manual.name, held.name, normal.name, done.name]
    assert [r["held"] for r in rows] == [False, True, False, False]
    held_row = rows[1]
    assert held_row["needs_manual"] is False
    assert "public_visible" in held_row["next_step"]
    assert "会自动重试" not in held_row["next_step"]
    assert "python -m bilirec ops hold clear <flv> --apply" in held_row["next_step"]
    assert "python -m bilirec ops run <flv> --apply" in held_row["next_step"]

    text = status.render(rows)
    hold_start = text.index("== 已暂停自动处理")
    hold_end = text.index("== 会自动重试 / 待处理")
    hold_section = text[hold_start:hold_end]
    assert held.name in hold_section
    assert manual.name not in hold_section
    assert normal.name not in hold_section
    assert "会自动重试" not in hold_section
    assert "public_visible" in hold_section
    assert "next_retry=已暂停（hold）" in hold_section
    assert "python -m bilirec ops hold clear <flv> --apply" in hold_section
    assert "python -m bilirec ops run <flv> --apply" in hold_section


def test_terminal_hold_is_paused_not_done_and_uses_publish_step(tmp_path):
    """终态残留 wait_reason 时不能归进“已完成”：自动扫描仍被 hold 挡住，补发只跑发布段。"""
    video = make_flv(tmp_path, "done", "2026-12-13T14_00_00")
    meta.update_meta(video, wait_reason="toc_attempt_unknown",
                     next_retry_at=time.time() + 30 * 86400)
    row = status.describe_video(video)
    assert row["done"] is True
    assert row["held"] is True
    assert row["needs_manual"] is False
    assert "ops run --step publish <flv> --apply" in row["next_step"]
    text = status.render([row])
    assert "已暂停自动处理" in text
    assert "已完成" not in text
