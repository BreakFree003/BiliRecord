"""CLI 运维动作：参数校验、配置错误退出码、--status/--cleanup/--archive/--reprocess。

只从 `bilirec.__main__.main()` 入口走，用真实 tmp_path 和真实 TOML 配置解析。
后处理工作流在 --reprocess 用例里用 monkeypatch 替换，不碰网络 / ASR / 投稿 /
桌面通知；autouse fixture 还拦住了 daemon 入口，运维动作一旦走到录制路径立刻变红。
"""

import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from bilirec import __main__ as cli
from bilirec import log as log_mod
from bilirec.post import meta, workflow

_OLD_STAMP = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%dT%H_%M_%S")
_NEW_STAMP = (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%dT%H_%M_%S")


@pytest.fixture(autouse=True)
def _isolated_cli(tmp_path, monkeypatch):
    """把 HOME/cwd 固定到 tmp_path，并禁止运维动作启动 daemon。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    # pytest 的捕获流没有 fileno，faulthandler.enable 必然抛；和命令行行为无关。
    monkeypatch.setattr("faulthandler.enable", lambda: None)
    # 启动日志里的 build/session 不该依赖当前仓库的 git 状态，也省掉两次 git 子进程。
    monkeypatch.setattr(cli, "build_label", lambda: "test-build")
    monkeypatch.setattr(cli, "session_id", lambda: "test-session")

    def _unexpected(*args, **kwargs):
        pytest.fail("运维动作不应抢实例锁 / 启动 daemon / 走录制路径")

    monkeypatch.setattr(cli, "acquire_instance_lock", _unexpected)
    monkeypatch.setattr(cli, "Daemon", _unexpected)
    try:
        yield
    finally:
        # setup(to_stderr=True) 改的是 log 模块全局；本测试结束恢复默认，别影响其他用例。
        log_mod._to_stderr = False


def _write_config(tmp_path, record_dir=None, **fields):
    cfg = {
        "record_dir": str(record_dir if record_dir is not None else tmp_path / "rec"),
        "post_enabled": False,
    }
    cfg.update(fields)
    lines = [f"{key} = {json.dumps(value)}" for key, value in cfg.items()]
    lines += ["", "[[rooms]]", 'room_id = "10001"', 'remark = "测试主播"']
    path = tmp_path / "bilirec.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_post_config(tmp_path, *sections):
    """写后处理配置；sections 是 (段名, {键: 值})，默认段放最前。"""
    defaults = {
        "video_retention_days": 1,
        "human_gated_retention_days": 0,
        "cleanup_enabled": True,
        "archive_enabled": True,
        "scan_enabled": True,
    }
    lines = ["[default]"]
    for key, value in defaults.items():
        lines.append(f"{key}={_conf_value(value)}")
    for section, overrides in sections:
        lines += ["", f"[{section}]"]
        for key, value in overrides.items():
            lines.append(f"{key}={_conf_value(value)}")
    path = tmp_path / "post.conf"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _conf_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _make_video(root, stage=None, stamp=None, remark="测试主播", room="10001", **fields):
    root.mkdir(parents=True, exist_ok=True)
    video = root / f"{remark}_{room}_{stamp or _NEW_STAMP}.flv"
    video.write_bytes(b"FLV" + b"\x00" * 32)
    data = dict(fields)
    if stage is not None:
        data["stage"] = stage
    if data:
        meta.save_meta(video, data)
    return video


def _assert_exit_message(excinfo, needle):
    """CLI 用 SystemExit(消息) 报人工可读错误：解释器打印消息并以 1 退出。"""
    code = excinfo.value.code
    assert isinstance(code, str), f"期望 SystemExit 带错误消息，实际 code={code!r}"
    assert needle in code, f"错误消息里没有 {needle!r}：{code!r}"


def _invoke(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["bilirec", *[str(a) for a in args]])
    return cli.main()


def _read_json(capsys, *log_needles):
    """严格读 --json 结果：stdout 整段就是一条 JSON，启动/操作日志都在 stderr。"""
    captured = capsys.readouterr()
    try:
        payload = json.loads(captured.out)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"stdout 不是单条合法 JSON：{captured.out!r}；stderr={captured.err!r}"
        ) from exc
    assert captured.out.lstrip().startswith(("[", "{")), (
        f"stdout 应直接以 JSON 开头，不能有日志行：{captured.out!r}"
    )
    for needle in ("build: test-build", *log_needles):
        assert needle in captured.err, f"stderr 缺少日志 {needle!r}：{captured.err!r}"
        assert needle not in captured.out, f"日志 {needle!r} 不应出现在 stdout"
    return payload


def _assert_plain_log(capsys, *log_needles):
    """非 --json 时日志仍走 stdout，stderr 不混日志；返回 stdout。"""
    captured = capsys.readouterr()
    for needle in ("build: test-build", *log_needles):
        assert needle in captured.out, (
            f"非 --json 日志应走 stdout，缺少 {needle!r}：{captured.out!r}"
        )
        assert needle not in captured.err, f"非 --json 日志 {needle!r} 不应走 stderr"
    return captured.out


@pytest.mark.parametrize("use_json", [False, True], ids=["plain", "json"])
def test_malformed_toml_exits_with_config_error_code(
    tmp_path, monkeypatch, capsys, use_json
):
    """坏 TOML 是配置错误：退出 2、无 traceback；--json 时错误日志走 stderr。"""
    bad = tmp_path / "bad.toml"
    bad.write_text("record_dir = [unterminated\n", encoding="utf-8")
    args = ["--config", bad, "--status"]
    if use_json:
        args.append("--json")

    assert _invoke(monkeypatch, *args) == 2

    captured = capsys.readouterr()
    log_stream, output_stream = (
        (captured.err, captured.out) if use_json else (captured.out, captured.err)
    )
    assert "配置错误" in log_stream
    assert "读取配置失败" in log_stream
    assert "build: test-build" in log_stream
    assert str(bad) in log_stream
    assert output_stream == "", "配置错误时不应输出结果或往非日志流写东西"
    assert "Traceback" not in captured.out + captured.err
    assert "TOMLDecodeError" not in captured.out + captured.err


@pytest.mark.parametrize("use_json", [False, True], ids=["plain", "json"])
def test_config_directory_exits_with_config_error_code(
    tmp_path, monkeypatch, capsys, use_json
):
    """--config 指向目录不能抛 IsADirectoryError：按配置错误退出 2。"""
    cfg_dir = tmp_path / "config-dir"
    cfg_dir.mkdir()
    args = ["--config", cfg_dir, "--status"]
    if use_json:
        args.append("--json")

    assert _invoke(monkeypatch, *args) == 2

    captured = capsys.readouterr()
    log_stream, output_stream = (
        (captured.err, captured.out) if use_json else (captured.out, captured.err)
    )
    assert "配置错误" in log_stream
    assert "读取配置失败" in log_stream
    assert str(cfg_dir) in log_stream
    assert output_stream == ""
    assert "Traceback" not in captured.out + captured.err
    assert "IsADirectoryError" not in captured.out + captured.err


def test_force_without_reprocess_is_rejected(tmp_path, monkeypatch, capsys):
    cfg = _write_config(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        _invoke(monkeypatch, "--config", cfg, "--force")
    assert excinfo.value.code == 2
    assert "--force 只能和 --reprocess 一起用" in capsys.readouterr().err


@pytest.mark.parametrize(
    "actions",
    [
        ("--status", "--cleanup"),
        ("--cleanup", "--archive"),
        ("--archive", "--reprocess"),
    ],
)
def test_multiple_actions_are_rejected(tmp_path, monkeypatch, capsys, actions):
    cfg = _write_config(tmp_path)
    args = ["--config", cfg, *actions]
    if "--reprocess" in actions:
        args.append(str(tmp_path / "x_10001_2026-01-01T00_00_00.flv"))
    with pytest.raises(SystemExit) as excinfo:
        _invoke(monkeypatch, *args)
    assert excinfo.value.code == 2
    assert "一次只能给一个" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ("--dry-run",),
        ("--dry-run", "--status"),
        ("--dry-run", "--reprocess", "x_10001_2026-01-01T00_00_00.flv"),
    ],
)
def test_dry_run_outside_cleanup_or_archive_is_rejected(
    tmp_path, monkeypatch, capsys, args
):
    cfg = _write_config(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        _invoke(monkeypatch, "--config", cfg, *args)
    assert excinfo.value.code == 2
    assert "--dry-run 只能和 --cleanup/--archive 一起用" in capsys.readouterr().err


def test_no_config_and_no_rooms_exits_with_config_error_code(
    tmp_path, monkeypatch, capsys
):
    assert _invoke(monkeypatch) == 2
    captured = capsys.readouterr()
    assert "配置错误" in captured.out
    assert "要么给 --config，要么给至少一个房间号" in captured.out
    assert captured.err == ""
    assert "Traceback" not in captured.out + captured.err


def test_missing_config_file_exits_with_config_error_code(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "missing.toml"
    assert _invoke(monkeypatch, "--config", missing) == 2
    captured = capsys.readouterr()
    assert "配置错误" in captured.out
    assert "配置文件不存在" in captured.out
    assert captured.err == ""
    assert "Traceback" not in captured.out + captured.err


def test_status_text_groups_sessions(tmp_path, monkeypatch, capsys):
    record_dir = tmp_path / "rec"
    rejected = _make_video(
        record_dir, stage="video_rejected", stamp=_OLD_STAMP, bvid="BV1reject"
    )
    pending = _make_video(record_dir, stage=None, stamp=_NEW_STAMP)
    done = _make_video(
        record_dir,
        stage="done",
        stamp=(datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H_%M_%S"),
        bvid="BV1done",
    )
    cfg = _write_config(tmp_path, record_dir=record_dir)

    assert _invoke(monkeypatch, "--config", cfg, "--status") is None

    out = _assert_plain_log(capsys)
    assert "需要人工处理" in out
    assert "会自动重试 / 待处理" in out
    assert "已完成" in out
    assert out.index("需要人工处理") < out.index("会自动重试 / 待处理") < out.index("已完成")
    for video in (rejected, pending, done):
        assert video.name in out
    assert "BV1reject" in out
    assert "BV1done" in out
    assert "video_rejected" in out


def test_status_without_config_uses_cwd_bilirec_toml(tmp_path, monkeypatch, capsys):
    """项目根目录里 `python -m bilirec --status` 不传 --config，应读 cwd 的配置。"""
    record_dir = tmp_path / "from-toml"
    done = _make_video(record_dir, stage="done", stamp=_NEW_STAMP, bvid="BV1cwd")
    _write_config(tmp_path, record_dir=record_dir)

    assert _invoke(monkeypatch, "--status", "--json") is None

    rows = _read_json(capsys)
    assert [row["file"] for row in rows] == [done.name]


def test_status_without_any_config_uses_default_record_dir(
    tmp_path, monkeypatch, capsys
):
    """既没 --config 也没 cwd 配置时，运维动作退回默认 ./recordings，而不是报错退出。"""
    done = _make_video(
        tmp_path / "recordings", stage="done", stamp=_NEW_STAMP, bvid="BV1default"
    )

    assert _invoke(monkeypatch, "--status", "--json") is None

    rows = _read_json(capsys)
    assert [row["file"] for row in rows] == [done.name]


def test_status_json_reports_stages_and_flags(tmp_path, monkeypatch, capsys):
    record_dir = tmp_path / "rec"
    rejected = _make_video(record_dir, stage="video_rejected", stamp=_OLD_STAMP)
    pending = _make_video(record_dir, stage=None, stamp=_NEW_STAMP)
    done = _make_video(
        record_dir,
        stage="done",
        stamp=(datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H_%M_%S"),
        bvid="BV1done",
    )
    cfg = _write_config(tmp_path, record_dir=record_dir)

    assert _invoke(monkeypatch, "--config", cfg, "--status", "--json") is None

    rows = _read_json(capsys)
    by_file = {row["file"]: row for row in rows}
    assert set(by_file) == {rejected.name, pending.name, done.name}
    assert by_file[rejected.name]["needs_manual"] is True
    assert by_file[done.name]["done"] is True
    assert by_file[pending.name]["stage"] is None
    assert by_file[done.name]["bvid"] == "BV1done"


def test_cleanup_dry_run_reports_results_without_deleting(
    tmp_path, monkeypatch, capsys
):
    record_dir = tmp_path / "rec"
    expired = _make_video(record_dir, stage="done", stamp=_OLD_STAMP, bvid="BV1old")
    fresh = _make_video(record_dir, stage="done", stamp=_NEW_STAMP, bvid="BV1new")
    cfg = _write_config(tmp_path, record_dir=record_dir)
    post_cfg = _write_post_config(tmp_path)

    assert (
        _invoke(
            monkeypatch,
            "--config", cfg,
            "--post-config", post_cfg,
            "--cleanup", "--dry-run",
        )
        is None
    )

    out = _assert_plain_log(capsys, "cleanup: [dry-run]")
    assert expired.exists(), "dry-run 不能真的删 flv"
    assert str(expired) in out
    assert "deleted" in out
    assert meta.load_meta(expired)["stage"] == "done", "dry-run 不能写 meta"
    assert fresh.exists()


def test_cleanup_json_deletes_expired_video_and_keeps_text_products(
    tmp_path, monkeypatch, capsys
):
    record_dir = tmp_path / "rec"
    expired = _make_video(record_dir, stage="done", stamp=_OLD_STAMP, bvid="BV1old")
    srt = Path(str(expired) + ".srt")
    srt.write_text("字幕", encoding="utf-8")
    cfg = _write_config(tmp_path, record_dir=record_dir)
    post_cfg = _write_post_config(tmp_path)

    assert (
        _invoke(
            monkeypatch,
            "--config", cfg,
            "--post-config", post_cfg,
            "--cleanup", "--json",
        )
        is None
    )

    payload = _read_json(capsys, "cleanup: 已删除文件", "保留 0 个 flv")
    assert str(expired) in payload["deleted"]
    assert not expired.exists(), "到期终态 flv 应被删除"
    assert srt.exists(), "文本产物要保留给归档"
    assert meta.load_meta(expired)["stage"] == "cleaned"


def test_archive_dry_run_then_actual_moves_sidecars(tmp_path, monkeypatch, capsys):
    record_dir = tmp_path / "rec"
    record_dir.mkdir()
    stamp = "2026-01-15T10_00_00"
    base = record_dir / f"测试主播_10001_{stamp}.flv"
    srt = Path(str(base) + ".srt")
    toc = Path(str(base) + ".toc.txt")
    srt.write_text("字幕", encoding="utf-8")
    toc.write_text("目录", encoding="utf-8")
    meta.save_meta(base, {"stage": "done", "bvid": "BV1done"})
    cfg = _write_config(tmp_path, record_dir=record_dir)
    post_cfg = _write_post_config(tmp_path)

    assert (
        _invoke(
            monkeypatch,
            "--config", cfg,
            "--post-config", post_cfg,
            "--archive", "--dry-run", "--json",
        )
        is None
    )
    payload = _read_json(capsys, "archive: [dry-run]")
    assert str(srt) in payload["moved"]
    assert str(toc) in payload["moved"]
    assert srt.exists() and toc.exists(), "dry-run 不应移动 sidecar"
    assert not (record_dir / "archive").exists()

    assert (
        _invoke(
            monkeypatch,
            "--config", cfg,
            "--post-config", post_cfg,
            "--archive",
        )
        is None
    )
    out = _assert_plain_log(capsys, "archive: 已归档", "archive: 归档 3 个文件")
    assert str(srt) in out and "moved" in out
    month_dir = record_dir / "archive" / "2026-01"
    assert (month_dir / srt.name).exists()
    assert (month_dir / toc.name).exists()
    assert not srt.exists() and not toc.exists()


def test_reprocess_rejects_name_not_matching_contract(tmp_path, monkeypatch):
    cfg = _write_config(tmp_path)
    bad = tmp_path / "not-a-contract.flv"
    bad.write_bytes(b"FLV")
    monkeypatch.setattr(
        workflow, "run", lambda *a, **k: pytest.fail("文件名不合契约不该进入后处理")
    )

    with pytest.raises(SystemExit) as excinfo:
        _invoke(monkeypatch, "--config", cfg, "--reprocess", bad)

    _assert_exit_message(excinfo, "文件名不符合约定")
    assert str(bad) in excinfo.value.code


def test_reprocess_clears_hold_and_uses_remark_config(tmp_path, monkeypatch, capsys):
    record_dir = tmp_path / "rec"
    video = _make_video(
        record_dir,
        stage="uploaded",
        stamp=_OLD_STAMP,
        bvid="BV1old",
        wait_reason="public_visible=false：等人工翻公开",
        next_retry_at=time.time() + 30 * 86400,
    )
    cfg = _write_config(tmp_path, record_dir=record_dir, notify=True)
    post_cfg = _write_post_config(
        tmp_path, ("streamer.测试主播", {"scan_enabled": False})
    )
    desktop = object()
    monkeypatch.setattr("bilirec.notify.desktop", desktop)
    calls = []

    def fake_run(info, **kwargs):
        calls.append((info, kwargs))
        kwargs["log"]("post: 重跑步骤日志")
        meta.update_meta(info["file"], stage="done", bvid="BV1new")
        return {"bvid": "BV1new", "cover": ""}

    monkeypatch.setattr(workflow, "run", fake_run)

    assert (
        _invoke(
            monkeypatch,
            "--config", cfg,
            "--post-config", post_cfg,
            "--reprocess", video,
            "--json",
        )
        is None
    )

    payload = _read_json(capsys, "post: 重跑步骤日志")
    assert payload == {"bvid": "BV1new", "cover": ""}
    assert len(calls) == 1
    info, kwargs = calls[0]
    assert info == {
        "file": str(video),
        "room": "10001",
        "started": _OLD_STAMP.replace("_", ":"),
        "duration": 0.0,
    }
    assert kwargs["remark"] == "测试主播"
    assert kwargs["force"] is False
    assert kwargs["notify"] is desktop, "默认 notify=true 时应把桌面通知传进后处理"
    assert kwargs["config"]["scan_enabled"] is False, "主播覆盖段没按 remark 生效"
    saved = meta.load_meta(video)
    assert saved["wait_reason"] is None, "--reprocess 应清掉 hold 的 wait_reason"
    assert saved["next_retry_at"] is None, "--reprocess 应清掉 hold 的远 next_retry_at"
    assert saved["stage"] == "done"


@pytest.mark.parametrize(
    ("stage", "message"),
    [
        ("done", "这一场已经完成"),
        ("video_rejected", "这一场停在人工闸门"),
    ],
)
def test_reprocess_refuses_done_or_manual_without_force(
    tmp_path, monkeypatch, stage, message
):
    record_dir = tmp_path / "rec"
    video = _make_video(record_dir, stage=stage, stamp=_OLD_STAMP, bvid="BV1old")
    cfg = _write_config(tmp_path, record_dir=record_dir)
    post_cfg = _write_post_config(tmp_path)
    monkeypatch.setattr(
        workflow, "run", lambda *a, **k: pytest.fail("没加 --force 不该跑 workflow")
    )

    with pytest.raises(SystemExit) as excinfo:
        _invoke(
            monkeypatch,
            "--config", cfg,
            "--post-config", post_cfg,
            "--reprocess", video,
        )

    _assert_exit_message(excinfo, message)
    assert "--force" in excinfo.value.code


@pytest.mark.parametrize("stage", ["done", "video_rejected"])
def test_reprocess_force_runs_even_if_done_or_manual(
    tmp_path, monkeypatch, capsys, stage
):
    record_dir = tmp_path / "rec"
    video = _make_video(record_dir, stage=stage, stamp=_OLD_STAMP, bvid="BV1old")
    cfg = _write_config(tmp_path, record_dir=record_dir)
    post_cfg = _write_post_config(tmp_path)
    calls = []

    def fake_run(info, **kwargs):
        calls.append(kwargs)
        kwargs["log"]("post: force 重跑日志")
        return {"bvid": "BV1old"}

    monkeypatch.setattr(workflow, "run", fake_run)

    assert (
        _invoke(
            monkeypatch,
            "--config", cfg,
            "--post-config", post_cfg,
            "--reprocess", video,
            "--force",
        )
        is None
    )

    out = _assert_plain_log(capsys, "post: force 重跑日志")
    assert len(calls) == 1
    assert calls[0]["force"] is True, "--force 必须原样传进 workflow.run"
    assert "BV1old" in out


@pytest.mark.parametrize(
    ("final_fields", "exc_args", "expected_code"),
    [
        ({"stage": "transcribe_failed"}, ("transcribe", "ASR 失败"), 5),
        ({"stage": "analyze_failed"}, ("analyze", "分析失败"), 2),
        ({"stage": "upload_failed"}, ("upload", "投稿失败"), 6),
        (
            {"stage": "pending", "analysis_stage": "transcribe_failed"},
            ("transcribe", "ASR 失败"),
            5,
        ),
        (
            {"stage": "uploaded", "analysis_stage": "analyze_failed"},
            ("analyze", "分析失败"),
            2,
        ),
        # stage 自己带退出码时优先于 analysis_stage。
        (
            {"stage": "upload_failed", "analysis_stage": "transcribe_failed"},
            ("transcribe", "ASR 失败"),
            6,
        ),
        # 失败但最终 meta 无对应退出码：回退通用失败码 1，不能静默返回 0。
        ({"stage": "pending"}, ("publish", "发布异常"), 1),
    ],
)
def test_reprocess_failure_maps_final_meta_to_exit_code(
    tmp_path, monkeypatch, capsys, final_fields, exc_args, expected_code
):
    record_dir = tmp_path / "rec"
    video = _make_video(record_dir, stage=None, stamp=_OLD_STAMP)
    cfg = _write_config(tmp_path, record_dir=record_dir)
    post_cfg = _write_post_config(tmp_path)

    def fake_run(info, **kwargs):
        kwargs["log"]("post: 失败前步骤日志")
        meta.update_meta(info["file"], **final_fields)
        raise workflow.WorkflowError(*exc_args)

    monkeypatch.setattr(workflow, "run", fake_run)

    with pytest.raises(SystemExit) as excinfo:
        _invoke(
            monkeypatch,
            "--config", cfg,
            "--post-config", post_cfg,
            "--reprocess", video,
            "--json",
        )

    assert excinfo.value.code == expected_code
    payload = _read_json(capsys, "post: 失败前步骤日志")
    assert payload["failed"] is True
    assert exc_args[1] in payload["error"]
