"""`python -m bilirec ops` 的手工运维契约：干跑/--apply、状态原语、按阶段执行与修复。"""

import json
from pathlib import Path

import pytest

from bilirec import __main__ as top_cli
from bilirec import log as log_mod
from bilirec.ops import main as ops_main
from bilirec.post import admin, meta, scanner, workflow

OPS = ["python", "-m", "bilirec", "ops"]


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    try:
        yield
    finally:
        log_mod._to_stderr = False


def write_config(tmp_path, *, video_retention_days=1, publish_mode="video"):
    root = tmp_path / "rec"
    root.mkdir()
    post = tmp_path / "post.conf"
    post.write_text(
        "[default]\n"
        f"video_retention_days={video_retention_days}\n"
        "human_gated_retention_days=0\n"
        "cleanup_enabled=true\n"
        "archive_enabled=true\n"
        "scan_enabled=true\n"
        "transcribe_enabled=false\n"
        f"publish_mode={publish_mode}\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "bilirec.toml"
    cfg.write_text(
        f"record_dir = {json.dumps(str(root))}\n"
        f"post_config = {json.dumps(str(post))}\n"
        "post_enabled = true\n"
        "notify = false\n"
        "[[rooms]]\n"
        'room_id = "10001"\n'
        'remark = "测试主播"\n',
        encoding="utf-8",
    )
    return root, cfg


def make_video(root, stamp="2026-12-13T10_00_00", **fields):
    root.mkdir(parents=True, exist_ok=True)
    video = root / f"测试主播_10001_{stamp}.flv"
    video.write_bytes(b"FLV" + b"\x00" * 64)
    if fields:
        meta.update_meta(video, **fields)
    return video


def run(capsys, *args):
    code = ops_main([str(a) for a in args])
    out, err = capsys.readouterr()
    return code, out, err


def json_payload(out):
    """解析 --json 文档；后台 native 重连日志偶尔会漏到 stdout，跳过前置噪声。"""
    lines = out.splitlines()
    for idx, line in enumerate(lines):
        if line.startswith(("{", "[")):
            try:
                return json.loads("\n".join(lines[idx:]))
            except json.JSONDecodeError:
                continue
    raise AssertionError(f"stdout 里没有 JSON：{out!r}")


def run_json(capsys, *args):
    code, out, err = run(capsys, *args)
    return code, json_payload(out), err


def test_state_set_defaults_to_dry_run_then_applies(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="analyzing", bvid="BV1xx411c7AB")
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "state", "set", video,
        "bvid=null", "stage=analyzed")
    assert code == 0 and payload["dry_run"] is True
    assert meta.load_meta(video)["stage"] == "analyzing"
    assert "bvid" in payload["changes"]

    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "state", "set", video,
        "bvid=null", "stage=analyzed", "--apply")
    assert code == 0 and payload["dry_run"] is False
    data = meta.load_meta(video)
    assert data["stage"] == "analyzed"
    assert data["bvid"] is None


def test_state_validation_and_fields(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="uploaded", bvid="BV1xx411c7AB")
    code, out, err = run(capsys, "--config", cfg, "state", "set", video, "nope=1")
    assert code == 2 and "未知字段" in err
    assert meta.load_meta(video)["bvid"] == "BV1xx411c7AB"

    code, out, err = run(capsys, "--config", cfg, "state", "set", video,
                         "stage=not_a_stage")
    assert code == 2 and "未知 stage" in err

    code, out, err = run(capsys, "--config", cfg, "state", "set", video, "bvid")
    assert code == 2 and "state unset" in err

    code, payload, _ = run_json(capsys, "--config", cfg, "--json", "state", "fields")
    names = {row["name"] for row in payload["fields"]}
    assert {"stage", "bvid", "article_id", "upload_timeout"} <= names


def test_global_flags_work_between_group_and_leaf(capsys):
    code, payload, _ = run_json(capsys, "state", "--json", "fields")
    assert code == 0 and payload["command"] == "state fields"
    assert any(f["name"] == "stage" for f in payload["fields"])


def test_state_unset_clears_listed_fields_only(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="uploaded", wait_reason="x",
                       next_retry_at=123, bvid="BV1xx411c7AB")
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "state", "unset", video,
        "wait_reason", "next_retry_at", "--apply")
    assert code == 0
    data = meta.load_meta(video)
    assert data["wait_reason"] is None and data["next_retry_at"] is None
    assert data["bvid"] == "BV1xx411c7AB"
    assert set(payload["changes"]) == {"wait_reason", "next_retry_at"}


def test_hold_clear_leaves_other_markers(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(
        root, stage="uploaded", wait_reason="public_visible=false",
        next_retry_at=9999999999, manual_holds=["public_visible"],
        upload_timeout=True, upload_need_manual=True)

    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "hold", "clear", video)
    assert code == 0 and payload["dry_run"] is True
    assert meta.load_meta(video)["wait_reason"] == "public_visible=false"

    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "hold", "clear", video, "--apply")
    assert code == 0
    data = meta.load_meta(video)
    assert data["wait_reason"] is None
    assert data["next_retry_at"] is None
    assert data["manual_holds"] is None
    assert data["upload_timeout"] is True
    assert data["upload_need_manual"] is True


def test_marker_clear_upload_need_manual(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="upload_failed", upload_need_manual=True)
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "marker", "clear", video,
        "upload_need_manual", "--apply")
    assert code == 0
    assert meta.load_meta(video)["upload_need_manual"] is None
    assert "upload_need_manual" in payload["changes"]

    code, out, err = run(capsys, "--config", cfg, "marker", "clear", video, "bogus")
    assert code == 2 and "未知标记组" in err


def test_confirm_clears_unknown_markers_but_not_upload_need_manual(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(
        root, stage="uploaded", bvid="BV1xx411c7AB",
        upload_timeout=True, upload_check_attempts=6,
        wait_reason="audit", next_retry_at=9999999999,
        manual_holds=["x"], public_flip_attempted=True,
        public_flip_returned=True, toc_attempted=True)
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "confirm", video)
    assert code == 0 and payload["dry_run"] is True
    assert meta.load_meta(video)["upload_timeout"] is True
    assert payload["remaining"] == []

    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "confirm", video, "--apply")
    assert code == 0 and payload["remaining"] == []
    data = meta.load_meta(video)
    for field in ("upload_timeout", "upload_check_attempts", "wait_reason",
                  "next_retry_at", "manual_holds", "public_flip_attempted",
                  "public_flip_returned", "toc_attempted"):
        assert data.get(field) is None, field

    other = make_video(root, stamp="2026-12-13T11_00_00",
                       stage="upload_failed", upload_need_manual=True)
    run(capsys, "--config", cfg, "--json", "confirm", other, "--apply")
    assert meta.load_meta(other)["upload_need_manual"] is True


def test_confirm_resets_article_manual_gate(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(
        root, stage="article_audit_failed", article_need_manual=True,
        article_submit_attempted=True, article_error="timeout",
        article_fallback_dyn_attempted=True)
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "confirm", video, "--apply")
    assert code == 0
    data = meta.load_meta(video)
    assert data["article_need_manual"] is None
    assert data["article_submit_attempted"] is None
    assert data["article_error"] is None
    assert data["article_fallback_dyn_attempted"] is None
    assert data["stage"] == "article_auditing"
    assert payload["remaining"] == []


def test_run_blocks_gate_without_clearing_hold(capsys, tmp_path, monkeypatch):
    root, cfg = write_config(tmp_path)
    video = make_video(
        root, stage="uploaded", bvid="BV1xx411c7AB", upload_timeout=True,
        wait_reason="audit", next_retry_at=9999999999, manual_holds=["x"])
    before = meta.load_meta(video)

    def boom(*args, **kwargs):
        raise AssertionError("被闸门拦住的场次不该跑 workflow")

    monkeypatch.setattr(workflow, "run", boom)
    code, out, err = run(capsys, "--config", cfg, "run", video, "--apply")
    assert code == 1
    assert "先要人工处置" in err
    assert "confirm" in err
    after = meta.load_meta(video)
    for field in ("upload_timeout", "wait_reason", "next_retry_at", "manual_holds"):
        assert after[field] == before[field], field

    code, out, err = run(capsys, "--config", cfg, "run", video)
    assert code == 1 and "先要人工处置" in err


def test_run_apply_passes_step_and_never_force(capsys, tmp_path, monkeypatch):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="pending", analysis_stage="analyzed")
    calls = []

    def fake_run(info, **kwargs):
        calls.append(kwargs)
        return {"step": kwargs["step"], "skipped": "upload_disabled"}

    monkeypatch.setattr(workflow, "run", fake_run)
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "run", video, "--apply")
    assert code == 0
    assert calls[-1]["step"] == "all"
    assert calls[-1]["force"] is False

    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "run", video,
        "--step", "upload", "--apply")
    assert code == 0
    assert calls[-1]["step"] == "upload"


def test_run_analysis_is_allowed_on_gated_session(capsys, tmp_path, monkeypatch):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="video_rejected")
    before = meta.load_meta(video)
    calls = []

    def fake_run(info, **kwargs):
        calls.append(kwargs)
        return {"step": kwargs["step"]}

    monkeypatch.setattr(workflow, "run", fake_run)
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "run", video,
        "--step", "analysis", "--apply")
    assert code == 0
    assert calls[-1]["step"] == "analysis"
    after = meta.load_meta(video)
    assert after.get("stage") == before.get("stage")
    assert after.get("wait_reason") == before.get("wait_reason")


def test_run_publish_precondition(capsys, tmp_path, monkeypatch):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="analyzed", bvid="BV1xx411c7AB")
    monkeypatch.setattr(workflow, "run",
                        lambda *a, **k: pytest.fail("前置不足不该跑 workflow"))
    code, out, err = run(capsys, "--config", cfg, "run", video,
                         "--step", "publish", "--apply")
    assert code == 1 and "还没翻公开" in err
    assert "--step upload" in err


def test_run_done_refuses_full_rerun(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="done", bvid="BV1xx411c7AB")
    code, out, err = run(capsys, "--config", cfg, "run", video, "--apply")
    assert code == 1 and "已完成" in err


def test_dismiss_dry_run_apply_and_lock_conflict(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="video_rejected", bvid="BV1xx411c7AB",
                       upload_need_manual=True, wait_reason="x",
                       next_retry_at=9999999999)
    Path(str(video) + ".cover.jpg").write_bytes(b"jpg")
    Path(str(video) + ".work").mkdir()
    Path(str(video) + ".srt").write_text("1\n", encoding="utf-8")
    Path(str(video) + ".analysis.md").write_text("# x\n", encoding="utf-8")
    Path(str(video) + ".toc.txt").write_text("0:00 x\n", encoding="utf-8")

    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "dismiss", video)
    assert code == 0 and payload["dry_run"] is True
    assert video.exists() and meta.load_meta(video)["stage"] == "video_rejected"

    fd, locked = meta.try_lock(video)
    assert locked
    try:
        code, payload, err = run_json(
            capsys, "--config", cfg, "--json", "dismiss", video, "--apply")
        assert code == 3
        assert video.exists()
    finally:
        meta.release_lock(fd)

    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "dismiss", video, "--apply")
    assert code == 0
    assert not video.exists()
    assert not Path(str(video) + ".cover.jpg").exists()
    assert not Path(str(video) + ".work").exists()
    assert Path(str(video) + ".srt").exists()
    assert Path(str(video) + ".analysis.md").exists()
    assert Path(str(video) + ".toc.txt").exists()
    data = meta.load_meta(video)
    assert data["stage"] == "cleaned"
    assert data["upload_need_manual"] is None and data["wait_reason"] is None
    assert data["next_retry_at"] is None
    assert payload["stage"] == "cleaned"


def test_cleanup_and_archive_default_to_dry_run(capsys, tmp_path):
    root, cfg = write_config(tmp_path, video_retention_days=1)
    video = make_video(root, stamp="2020-01-01T00_00_00", stage="done",
                       bvid="BV1xx411c7AB")
    Path(str(video) + ".analysis.md").write_text("# x\n", encoding="utf-8")

    code, payload, _ = run_json(capsys, "--config", cfg, "--json", "cleanup")
    assert code == 0 and payload["dry_run"] is True
    assert video.exists()

    code, payload, _ = run_json(capsys, "--config", cfg, "--json", "cleanup",
                                "--apply")
    assert code == 0 and not video.exists()
    assert Path(str(video) + ".analysis.md").exists()
    assert Path(str(video) + ".meta.json").exists()

    # archive 默认干跑：文本产物仍在原地
    text = root / "archive"
    assert not text.exists()
    code, payload, _ = run_json(capsys, "--config", cfg, "--json", "archive")
    assert code == 0 and payload["dry_run"] is True


def test_scan_pause_blocks_scan_and_resume(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="analyze_failed")
    assert not scanner.is_paused(root)

    code, payload, _ = run_json(capsys, "--config", cfg, "--json", "scan", "pause")
    assert code == 0 and payload["dry_run"] is True
    assert not scanner.is_paused(root)

    code, payload, _ = run_json(capsys, "--config", cfg, "--json", "scan", "pause",
                                "--apply")
    assert code == 0 and scanner.is_paused(root)

    result = scanner.run_scan(str(root), {}, lambda *a, **k: None)
    assert result.get("paused") is True and result["done"] == []
    assert meta.load_meta(video)["stage"] == "analyze_failed"

    code, out, err = run(capsys, "--config", cfg, "scan", "run", "--apply")
    assert code == 1 and "已暂停" in err

    code, payload, _ = run_json(capsys, "--config", cfg, "--json", "scan", "resume",
                                "--apply")
    assert code == 0 and not scanner.is_paused(root)


def test_recover_broken_and_analysis(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    nested = root / "old" / "captures"
    nested.mkdir(parents=True)
    broken = nested / "测试主播_10001_2026-12-15T20_00_00.flv.broken"
    broken.write_bytes(_flv([0, 1000, 2000]))
    target = root / "测试主播_10001_2026-12-15T20_00_00.flv"

    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "recover", "broken")
    assert code == 0 and payload["result"]["would_salvage"]
    assert broken.exists() and not target.exists()

    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "recover", "broken", "--apply")
    assert code == 0
    assert target.exists() and not broken.exists()

    video = make_video(root, stamp="2026-12-14T10_00_00", stage="uploaded")
    Path(str(video) + ".analysis.md").write_text(_GOOD, encoding="utf-8")
    Path(str(video) + ".toc.txt").write_text("00:10 第一段\n", encoding="utf-8")
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "recover", "analysis", "--apply")
    assert code == 0 and payload["result"]["fixed"] == 1
    data = meta.load_meta(video)
    assert data["analysis_stage"] == "analyzed"
    assert len(data["outline"]) == 2


def test_recover_locks_and_jobs(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    ghost = root / "测试主播_10001_2026-12-12T10_00_00.flv"
    Path(str(ghost) + ".meta.lock").write_text("", encoding="utf-8")
    Path(str(ghost) + ".meta.json.lock").write_text("", encoding="utf-8")

    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "recover", "locks")
    assert code == 0 and len(payload["orphans"]) == 2
    assert Path(str(ghost) + ".meta.lock").exists()

    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "recover", "locks", "--apply")
    assert code == 0 and not Path(str(ghost) + ".meta.lock").exists()

    video = make_video(root, stage="analyze_failed", post_job_pid=999999,
                       post_job_parent_pid=999998,
                       post_job_started_at=1.0)
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "recover", "jobs")
    assert code == 0 and payload["stale"]
    assert meta.load_meta(video)["post_job_pid"] == 999999


def test_job_list_and_refuse_foreign_pid(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="analyze_failed", post_job_pid=999999)
    code, payload, _ = run_json(capsys, "--config", cfg, "--json", "job", "list")
    assert code == 0
    assert any(item["file"] == str(video) and item["alive"] is False
               for item in payload["jobs"])

    code, out, err = run(capsys, "--config", cfg, "job", "kill", "999999", "--apply")
    assert code == 1
    assert "不在运行" in err or "不是 bilirec post job" in err


def test_remote_forwarding_and_dry_run_exit_mapping(capsys, tmp_path, monkeypatch):
    seen = []

    def fake_admin(argv):
        seen.append(list(argv))
        return 2

    monkeypatch.setattr(admin, "main", fake_admin)
    code = ops_main(["--record-dir", str(tmp_path), "--json", "--apply",
                     "reply", "add", "BV1xx411c7AB", "--text", "hi"])
    out, err = capsys.readouterr()
    assert code == 0, "远端干跑/预演在 ops 里按成功退出"
    assert seen[-1][:5] == ["reply", "add", "BV1xx411c7AB", "--text", "hi"]
    assert "--json" in seen[-1] and "--apply" in seen[-1]
    assert "--record-dir" in seen[-1]

    monkeypatch.setattr(admin, "main", lambda argv: 1)
    code = ops_main(["reply", "list", "BV1xx411c7AB"])
    assert code == 1


def test_doctor_and_show_json(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="uploaded", bvid="BV1xx411c7AB",
                       upload_timeout=True)
    code, payload, _ = run_json(capsys, "--config", cfg, "--json", "show", video)
    assert code == 0
    assert payload["target"] == str(video)
    assert payload["markers"]["upload_timeout"] is True
    assert payload["locks"]["video"] == "free"

    code, payload, _ = run_json(capsys, "--config", cfg, "--json", "doctor")
    names = {check["name"] for check in payload["checks"]}
    assert {"record_dir", "disk", "daemon", "zc_pipe", "post_config",
            "scan", "jobs", "locks"} <= names
    assert payload["record_dir"] == str(root)


def test_upload_defaults_to_dry_run_and_never_calls_api(capsys, tmp_path, monkeypatch):
    from bilirec.post import upload as upload_mod

    root, cfg = write_config(tmp_path)
    source = tmp_path / "probe.flv"
    source.write_bytes(b"FLV" + b"\x00" * 64)
    monkeypatch.setattr(upload_mod, "run_upload",
                        lambda *a, **k: pytest.fail("默认干跑不该真实投稿"))
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "upload", source,
        "--title", "测试投稿", "--remark", "测试")
    assert code == 0 and payload["dry_run"] is True
    assert payload["plan"]["title"] == "测试投稿"
    assert payload["plan"]["file"] == str(source)


def test_top_level_help_has_no_build_log(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["bilirec", "--help"])
    with pytest.raises(SystemExit) as excinfo:
        top_cli.main()
    assert excinfo.value.code == 0
    out, err = capsys.readouterr()
    assert out.startswith("usage:")
    assert "build:" not in out and "build:" not in err

    code = ops_main(["--help"])
    out, err = capsys.readouterr()
    assert code == 0 and "bilirec ops" in out


def test_cli_entry_ops_dispatch(capsys, monkeypatch, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="uploaded")
    monkeypatch.setattr("sys.argv", ["bilirec", "ops", "--config", str(cfg),
                                     "--json", "show", str(video)])
    code = top_cli.main()
    out, err = capsys.readouterr()
    assert code == 0
    assert json_payload(out)["target"] == str(video)


def test_remote_apply_plus_dry_run_is_rejected(capsys, monkeypatch):
    called = []
    monkeypatch.setattr(admin, "main", lambda argv: called.append(argv) or 0)
    for args in (
        ("reply", "add", "BV1xx411c7AB", "--text", "hi", "--apply", "--dry-run"),
        ("--apply", "reply", "add", "BV1xx411c7AB", "--text", "hi", "--dry-run"),
        ("--dry-run", "reply", "add", "BV1xx411c7AB", "--text", "hi", "--apply"),
    ):
        code = ops_main([str(a) for a in args])
        out, err = capsys.readouterr()
        assert code == 2, (args, out, err)
        assert "不能同时给" in err
    assert called == [], "冲突参数不能被转发给 admin，更不能真实写入"


def test_remote_uses_cwd_config_and_reports_dry_run_json(capsys, tmp_path,
                                                         monkeypatch):
    root, cfg = write_config(tmp_path)
    seen = []

    def fake_admin(argv):
        seen.append(list(argv))
        return 2

    monkeypatch.setattr(admin, "main", fake_admin)
    code = ops_main(["--json", "reply", "list", "BV1xx411c7AB"])
    out, err = capsys.readouterr()
    assert code == 0
    assert "--post-config" in seen[-1]
    assert str(tmp_path / "post.conf") in seen[-1]
    assert str(root) in seen[-1], "cwd 配置里的 record_dir 要传给 admin"
    payload = json_payload(out)
    assert payload["dry_run"] is True and payload["ok"] is True


def test_remote_leaf_globals_are_not_overridden(capsys, tmp_path, monkeypatch):
    root, cfg = write_config(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    post2 = tmp_path / "post2.conf"
    post2.write_text("upload_enabled=false\n", encoding="utf-8")
    seen = []
    monkeypatch.setattr(admin, "main", lambda argv: seen.append(list(argv)) or 2)

    code = ops_main(["reply", "add", "BV1xx411c7AB", "--text", "hi",
                     "--record-dir", str(other), "--post-config", str(post2),
                     "--json"])
    assert code == 0
    argv = seen[-1]

    def last(flag):
        return [argv[i + 1] for i, tok in enumerate(argv) if tok == flag][-1]

    assert last("--record-dir") == str(other)
    assert last("--post-config") == str(post2)
    assert json_payload(capsys.readouterr().out)["dry_run"] is True


def test_remote_leaf_config_can_override_invalid_cwd_config(capsys, tmp_path,
                                                            monkeypatch):
    root, cfg = write_config(tmp_path)
    valid = tmp_path / "valid.toml"
    Path(cfg).rename(valid)
    Path(tmp_path / "bilirec.toml").write_text("bad = [\n", encoding="utf-8")
    seen = []
    monkeypatch.setattr(admin, "main", lambda argv: seen.append(list(argv)) or 2)
    code = ops_main(["reply", "list", "BV1xx411c7AB", "--config", str(valid)])
    assert code == 0, capsys.readouterr().err
    assert str(valid) in seen[-1]


def test_run_rejects_cleaned_stage(capsys, tmp_path, monkeypatch):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="cleaned")
    monkeypatch.setattr(workflow, "run",
                        lambda *a, **k: pytest.fail("cleaned 场次不能重跑"))
    for extra in ((), ("--step", "analysis"), ("--step", "publish")):
        code, out, err = run(capsys, "--config", cfg, "run", video, *extra,
                             "--apply")
        assert code == 1 and "cleaned" in err


def test_state_edits_conflict_with_live_lock(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="note_failed", note_pub_status=-1)
    fd, locked = meta.try_lock(video)
    assert locked
    try:
        code, out, err = run(capsys, "--config", cfg, "state", "set", video,
                             "stage=note_attached", "--apply")
        assert code == 3 and "视频锁" in err
        code, out, err = run(capsys, "--config", cfg, "confirm", video,
                             "--apply")
        assert code == 3
    finally:
        meta.release_lock(fd)


def test_corrupt_meta_is_never_overwritten(capsys, tmp_path, monkeypatch):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="uploaded", bvid="BV1xx411c7AB")
    meta_path = Path(str(video) + ".meta.json")
    meta_path.write_text("{broken", encoding="utf-8")

    code, out, err = run(capsys, "--config", cfg, "show", video)
    assert code == 1 and "读不出来" in err
    code, out, err = run(capsys, "--config", cfg, "state", "set", video,
                         "stage=analyzed", "--apply")
    assert code == 1 and "读不出来" in err
    assert meta_path.read_text(encoding="utf-8") == "{broken"

    monkeypatch.setattr(workflow, "run",
                        lambda *a, **k: pytest.fail("坏 meta 场次不能跑"))
    code, out, err = run(capsys, "--config", cfg, "run", video, "--apply")
    assert code == 1 and "读不出来" in err

    Path(str(video) + ".analysis.md").write_text("# 分析\n", encoding="utf-8")
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "recover", "analysis", "--apply")
    assert code == 0 and payload["result"]["skipped"] >= 1
    assert meta_path.read_text(encoding="utf-8") == "{broken"
    with pytest.raises(meta.MetaCorruptError):
        meta.update_meta(video, bvid="BV1new")
    assert meta_path.read_text(encoding="utf-8") == "{broken"
    assert scanner.is_candidate(video, {"candidate_recency_hours": 48}) is False

    code, rows, _ = run_json(capsys, "--config", cfg, "--json", "status")
    assert code == 0
    row = next(r for r in rows if r["file"] == video.name)
    assert row["needs_manual"] is True
    assert "meta 损坏" in row["next_step"]


def test_confirm_on_done_hold_points_to_publish_step(capsys, tmp_path):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="done", wait_reason="toc_attempt_unknown",
                       next_retry_at=9999999999)
    code, out, _ = run(capsys, "--config", cfg, "confirm", video, "--apply")
    assert code == 0
    assert "ops run --step publish" in out
    assert f"ops run {video} --apply" not in out


@pytest.mark.parametrize("code, snippets", [
    ("public_flip_ineffective", ["ops confirm", "ops run --step publish"]),
    ("toc_attempt_unknown", ["ops confirm", "toc_rpid", "ops run --step publish"]),
])
def test_run_reports_new_runtime_hold_as_failure(capsys, tmp_path, monkeypatch,
                                                  code, snippets):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="uploaded", bvid="BV1xx411c7AB",
                       public_flipped=True)

    def fake_run(info, **kwargs):
        meta.update_meta(video, wait_reason=code, next_retry_at=9999999999)
        return {"step": kwargs["step"],
                "publish": {"public": False, "stage": "uploaded"}}

    monkeypatch.setattr(workflow, "run", fake_run)
    res = run_json(
        capsys, "--config", cfg, "--json", "run", video,
        "--step", "publish", "--apply")
    code_, payload, _ = res
    assert code_ == 1 and payload["ok"] is False
    assert "未公开" in payload["error"]
    assert code in payload["error"]
    assert payload["wait_reason"] == code
    hints = "\n".join(payload["hints"])
    for snippet in snippets:
        assert snippet in hints, (code, snippet, hints)


def test_run_reports_publish_failure_as_nonzero(capsys, tmp_path, monkeypatch):
    root, cfg = write_config(tmp_path)
    video = make_video(root, stage="uploaded", bvid="BV1xx411c7AB",
                       public_flipped=True)
    monkeypatch.setattr(workflow, "run", lambda info, **kwargs: {
        "step": kwargs["step"],
        "publish": {"failed": True, "stage": "article_failed", "error": "boom"},
    })
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "run", video,
        "--step", "publish", "--apply")
    assert code == 1 and payload["ok"] is False
    assert "发布失败" in payload["error"]

    monkeypatch.setattr(workflow, "run", lambda info, **kwargs: {
        "step": kwargs["step"],
        "publish": {"retryable": True, "stage": "note_failed"},
    })
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "run", video,
        "--step", "publish", "--apply")
    assert code == 1 and "可重试失败" in payload["error"]


def test_article_publish_step_uses_post_config_mode(capsys, tmp_path, monkeypatch):
    root, cfg = write_config(tmp_path, publish_mode="article")
    video = make_video(root, stage="article_fallback_pending")
    seen = []

    def fake_run(info, **kwargs):
        seen.append(kwargs)
        return {"step": kwargs["step"],
                "publish": {"fallback": True, "stage": "article_fallback_published"}}

    monkeypatch.setattr(workflow, "run", fake_run)
    code, payload, _ = run_json(
        capsys, "--config", cfg, "--json", "run", video,
        "--step", "publish", "--apply")
    assert code == 0 and seen[-1]["step"] == "publish"


def _flv(timestamps):
    body = b"V" * 7
    out = bytearray(b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00")
    for ts in timestamps:
        out += (bytes([9]) + len(body).to_bytes(3, "big")
                + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([(ts >> 24) & 0xFF])
                + b"\x00\x00\x00" + body
                + (11 + len(body)).to_bytes(4, "big"))
    return bytes(out)


_GOOD = """# 标题 深度分析

> 录制时间：2026-12-14
> 直播间：测试主播（https://live.bilibili.com/10001）

## [00:10 - 02:30] 第一段

内容。

## [02:30 - 05:00] 第二段

内容。
"""
