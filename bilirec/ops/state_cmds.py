"""ops 状态原语与场次查询：state/hold/marker/confirm/status/show。"""

import json
import math
import re
from pathlib import Path

from .. import record
from ..post import article, meta, publish, scanner, state, status
from .common import (
    OpsError,
    _active_markers,
    _artifacts,
    _blocked,
    _blocker_hints,
    _fmt,
    _job_info,
    _lock_state,
    _outcome,
    cmd_prefix,
    q,
    resolve_target,
)

_VIDEO_RE = re.compile(r"^BV[0-9A-Za-z]{8,}$")
_STAGE = "stage"
_ANALYSIS = "analysis"
_STR = "str"
_INT = "int"
_NUMBER = "number"
_BOOL = "bool"
_BVID = "bvid"
_JSON = "json"

ANALYSIS_STAGES = frozenset({
    "disabled", "transcribing", "transcribed", "analyzing", "analyzed",
    "transcribe_failed", "analyze_failed",
})

# 手工可改的 meta 字段白名单；不在这里的字段只能走对应原语/流水线。
STATE_FIELDS = {
    "stage": _STAGE,
    "analysis_stage": _ANALYSIS,
    "analysis_md_path": _STR,
    "outline": _JSON,
    "srt_path": _STR,
    "bvid": _BVID,
    "avid": _INT,
    "cid": _INT,
    "is_only_self": _BOOL,
    "public_visible_checked": _BOOL,
    "public_flipped": _BOOL,
    "public_flip_attempted": _BOOL,
    "public_flip_attempt_at": _INT,
    "public_flip_returned": _BOOL,
    "public_flip_notified": _BOOL,
    "upload_timeout": _BOOL,
    "upload_need_manual": _BOOL,
    "upload_check_attempts": _INT,
    "upload_deduped": _BOOL,
    "video_reject_state": _INT,
    "video_reject_reason": _STR,
    "note_id": _STR,
    "note_pub_status": _INT,
    "note_pub_reason": _STR,
    "note_submitting": _BOOL,
    "note_attempt_at": _INT,
    "note_fallback_url": _STR,
    "note_fallback_comment_rpid": _STR,
    "note_fallback_comment_attempted": _BOOL,
    "note_fallback_comment_attempt_at": _INT,
    "toc_rpid": _STR,
    "toc_hash": _STR,
    "toc_attempted": _BOOL,
    "toc_attempt_at": _INT,
    "season_id": _STR,
    "subtitle_submitted": _BOOL,
    "article_id": _STR,
    "article_need_manual": _BOOL,
    "article_error": _STR,
    "article_submit_attempted": _BOOL,
    "article_published_at": _STR,
    "article_fallback_url": _STR,
    "article_fallback_dyn_id": _STR,
    "article_fallback_error": _STR,
    "article_fallback_notified": _BOOL,
    "article_fallback_dyn_attempted": _BOOL,
    "article_fallback_dyn_attempt_at": _INT,
    "note_fallback_comment_notified": _BOOL,
    "completed_notified": _BOOL,
    "session_resumable": _BOOL,
    "wait_reason": _STR,
    "next_retry_at": _NUMBER,
    "manual_holds": _JSON,
    "attempts": _INT,
    "last_error": _STR,
    "failure_notified_for": _STR,
    "superseded_bvids": _JSON,
    "cover_path": _STR,
    "start_time": _INT,
    "end_time": _INT,
    "duration_sec": _INT,
}

MARKER_GROUPS = {
    "upload_timeout": ("upload_timeout", "upload_check_attempts"),
    "upload_need_manual": ("upload_need_manual",),
    "article_need_manual": ("article_need_manual", "article_submit_attempted",
                            "article_error"),
    "attempts": publish.ATTEMPT_MARKERS + article.ATTEMPT_MARKERS,
    "hold": ("wait_reason", "next_retry_at", "manual_holds"),
    "session_resumable": ("session_resumable",),
}


# ---------- 字段解析 ----------


def parse_field_value(name, raw):
    if name not in STATE_FIELDS:
        raise OpsError(
            f"未知字段：{name}",
            exit_code=2,
            reason="usage",
            hints=[f"{cmd_prefix()} state fields  # 查看可改字段"],
        )
    kind = STATE_FIELDS[name]
    if raw is None or raw == "null":
        return None
    if kind == _BOOL:
        if isinstance(raw, bool):
            return raw
        lowered = str(raw).strip().lower()
        if lowered in {"1", "true", "yes", "y", "on"}:
            return True
        if lowered in {"0", "false", "no", "n", "off"}:
            return False
        raise OpsError(f"{name} 应为布尔值：{raw!r}", exit_code=2, reason="usage")
    if kind in (_INT, _NUMBER):
        try:
            number = float(raw)
        except (TypeError, ValueError):
            raise OpsError(f"{name} 应为数字：{raw!r}", exit_code=2,
                           reason="usage") from None
        if not math.isfinite(number):
            raise OpsError(f"{name} 应为有限数字：{raw!r}", exit_code=2,
                           reason="usage")
        if kind == _INT:
            if not number.is_integer():
                raise OpsError(f"{name} 应为整数：{raw!r}", exit_code=2,
                               reason="usage")
            return int(number)
        return int(number) if number.is_integer() else number
    if kind == _STAGE:
        if raw not in state.STAGES:
            raise OpsError(
                f"未知 stage：{raw!r}",
                exit_code=2,
                reason="usage",
                hints=[f"可用 stage：{', '.join(sorted(state.STAGES))}"],
            )
        return raw
    if kind == _ANALYSIS:
        if raw not in ANALYSIS_STAGES:
            raise OpsError(
                f"未知 analysis_stage：{raw!r}",
                exit_code=2,
                reason="usage",
                hints=[f"可用值：{', '.join(sorted(ANALYSIS_STAGES))}"],
            )
        return raw
    if kind == _BVID:
        text = str(raw)
        if not _VIDEO_RE.match(text):
            raise OpsError(
                f"bvid 格式不对：{text!r}",
                exit_code=2,
                reason="usage",
                hints=["形如 BV1xx411c7AB；清空用 state unset bvid"],
            )
        return text
    if kind == _JSON:
        if not isinstance(raw, str):
            return raw
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise OpsError(
                f"{name} 应为 JSON：{raw!r}（{e.msg}）",
                exit_code=2,
                reason="usage",
            ) from None
    return str(raw)


def _parse_assignments(pairs):
    values = {}
    for pair in pairs:
        if "=" not in pair:
            raise OpsError(
                f"缺少等号：{pair!r}",
                exit_code=2,
                reason="usage",
                hints=[f"写值用 key=value；清空用 {cmd_prefix()} state unset <flv> {pair}"],
            )
        key, raw = pair.split("=", 1)
        if key not in STATE_FIELDS:
            parse_field_value(key, raw)
        values[key] = parse_field_value(key, raw)
    return values


def _run_hint(video, meta_data):
    """清完标记后的下一条 run 命令：终态只能补发布段，cleaned 只能收尾。"""
    stage = meta_data.get("stage")
    if stage == "cleaned":
        return f"{cmd_prefix()} dismiss {q(video)} --apply  # flv 还在时收尾"
    if stage in state.DONE_STAGES:
        return f"{cmd_prefix()} run --step publish {q(video)} --apply"
    return f"{cmd_prefix()} run {q(video)} --apply"


def _ensure_idle(video, meta_data):
    """改 meta 前确认没有活着的后处理 job / 视频锁，避免和运行中的流程互相覆盖。"""
    job = _job_info(video, meta_data)
    if job is not None and job["alive"]:
        raise OpsError(
            f"后处理 job 还在跑（pid {job['pid']}），先等它结束或 ops job kill",
            exit_code=3,
            reason="conflict",
            hints=[f"{cmd_prefix()} job list",
                   f"{cmd_prefix()} job kill {job['pid']} --apply"],
        )
    if _lock_state(video, meta.VIDEO_LOCK_SUFFIX) == "held":
        raise OpsError(
            "这一场的视频锁正被占用（后处理/清理在跑），稍后再改",
            exit_code=3,
            reason="conflict",
            hints=[f"{cmd_prefix()} show {q(video)}",
                   f"{cmd_prefix()} job list"],
        )


# ---------- 状态读写 ----------


def cmd_state_set(args, cfg):
    video, meta_data = resolve_target(args.target, cfg.record_dir)
    _ensure_idle(video, meta_data)
    values = _parse_assignments(args.pairs)
    changes = {}
    for key, value in values.items():
        old = meta_data.get(key)
        if old != value or (key in meta_data) != (value is not None):
            changes[key] = {"old": old, "new": value}
    dry_run = not args.apply
    stage_before = meta_data.get("stage")
    if dry_run or not changes:
        payload = {"target": str(video), "changes": changes,
                   "stage": stage_before}
        lines = [f"{video}"]
        if changes:
            lines.append(f"dry-run：{dry_run}")
        for key, change in changes.items():
            lines.append(f"  {key}: {_fmt(change['old'])} -> {_fmt(change['new'])}")
        if not changes:
            lines.append("没有变化")
        return _outcome("state set", dry_run, payload, lines)
    try:
        updated = meta.update_meta(video, **{k: v["new"] for k, v in changes.items()})
    except state.StateViolation as e:
        raise OpsError(f"状态机校验失败：{e}", exit_code=1) from e
    payload = {"target": str(video), "changes": changes,
               "stage": updated.get("stage"),
               "needs_manual": state.needs_manual(updated)}
    lines = [f"{video}", "已写入"]
    for key, change in changes.items():
        lines.append(f"  {key}: {_fmt(change['old'])} -> {_fmt(change['new'])}")
    if payload["needs_manual"]:
        lines.append("仍需人工处理：" + state.manual_next_step(updated))
    return _outcome("state set", False, payload, lines)


def cmd_state_unset(args, cfg):
    video, meta_data = resolve_target(args.target, cfg.record_dir, need_meta=True)
    _ensure_idle(video, meta_data)
    keys = []
    for key in args.keys:
        if key not in STATE_FIELDS:
            parse_field_value(key, None)
        keys.append(key)
    changes = {}
    for key in keys:
        if key in meta_data and meta_data.get(key) is not None:
            changes[key] = {"old": meta_data.get(key), "new": None}
    dry_run = not args.apply
    if dry_run or not changes:
        payload = {"target": str(video), "changes": changes,
                   "stage": meta_data.get("stage")}
        lines = [f"{video}"]
        if changes:
            lines.append(f"dry-run：{dry_run}")
        for key, change in changes.items():
            lines.append(f"  {key}: {_fmt(change['old'])} -> null")
        if not changes:
            lines.append("没有需要清空的字段")
        return _outcome("state unset", dry_run, payload, lines)
    try:
        updated = meta.update_meta(video, **{k: None for k in changes})
    except state.StateViolation as e:
        raise OpsError(f"状态机校验失败：{e}", exit_code=1) from e
    payload = {"target": str(video), "changes": changes,
               "stage": updated.get("stage"),
               "needs_manual": state.needs_manual(updated)}
    lines = [f"{video}", "已清空"]
    for key, change in changes.items():
        lines.append(f"  {key}: {_fmt(change['old'])} -> null")
    if payload["needs_manual"]:
        lines.append("仍需人工处理：" + state.manual_next_step(updated))
    return _outcome("state unset", False, payload, lines)


def cmd_state_fields(args, cfg):
    rows = [{"name": name, "type": kind} for name, kind in sorted(STATE_FIELDS.items())]
    lines = [f"{row['name']}: {row['type']}" for row in rows]
    return _outcome("state fields", True, {"fields": rows}, lines)


def _mutate_fields(video, meta_data, fields, *, dry_run):
    changes = {}
    for key, value in fields.items():
        old = meta_data.get(key)
        if old != value or (key in meta_data) != (value is not None):
            changes[key] = {"old": old, "new": value}
    simulated = dict(meta_data)
    for key, change in changes.items():
        simulated[key] = change["new"]
    if dry_run or not changes:
        return changes, simulated
    updated = meta.update_meta(
        video, **{key: change["new"] for key, change in changes.items()})
    return changes, updated


def cmd_hold_clear(args, cfg):
    video, meta_data = resolve_target(args.target, cfg.record_dir, need_meta=True)
    _ensure_idle(video, meta_data)
    fields = {name: None for name in MARKER_GROUPS["hold"]}
    dry_run = not args.apply
    changes, updated = _mutate_fields(video, meta_data, fields, dry_run=dry_run)
    if dry_run or not changes:
        payload = {"target": str(video), "changes": changes,
                   "remaining": _blocked(updated)}
        lines = [f"{video}"]
        if changes:
            lines.append(f"dry-run：{dry_run}")
            for key, change in changes.items():
                lines.append(f"  {key}: {_fmt(change['old'])} -> null")
        else:
            lines.append("没有 hold 可清")
        return _outcome("hold clear", dry_run, payload, lines)
    payload = {"target": str(video), "changes": changes,
               "remaining": _blocked(updated)}
    lines = [f"{video}", "已清 hold"]
    hints = []
    if payload["remaining"]:
        lines.append("仍有阻止自动处理的状态：" + "、".join(payload["remaining"]))
        hints = _blocker_hints(video, updated)
        lines.extend(hints)
    else:
        lines.append(f"下一步：{_run_hint(video, updated)}")
    payload["hints"] = hints
    return _outcome("hold clear", False, payload, lines)


def cmd_marker_clear(args, cfg):
    video, meta_data = resolve_target(args.target, cfg.record_dir, need_meta=True)
    _ensure_idle(video, meta_data)
    fields = {}
    names = []
    for name in args.names:
        group = MARKER_GROUPS.get(name)
        if group is None:
            raise OpsError(
                f"未知标记组：{name}",
                exit_code=2,
                reason="usage",
                hints=[f"可用：{', '.join(MARKER_GROUPS)}；清结果未知类标记用 "
                       f"{cmd_prefix()} confirm {q(video)} --apply"],
            )
        names.append(name)
        for key in group:
            fields[key] = None
    dry_run = not args.apply
    changes, updated = _mutate_fields(video, meta_data, fields, dry_run=dry_run)
    if dry_run or not changes:
        payload = {"target": str(video), "markers": names, "changes": changes,
                   "remaining": _blocked(updated)}
        lines = [f"{video}"]
        if changes:
            lines.append(f"dry-run：{dry_run}")
            for key, change in changes.items():
                lines.append(f"  {key}: {_fmt(change['old'])} -> null")
        else:
            lines.append("相关标记本来就没有")
        return _outcome("marker clear", dry_run, payload, lines)
    payload = {"target": str(video), "markers": names, "changes": changes,
               "remaining": _blocked(updated)}
    hints = []
    if payload["remaining"]:
        hints = _blocker_hints(video, updated)
    lines = [f"{video}", "已清标记：" + ", ".join(names)]
    if hints:
        lines.append("仍有阻止自动处理的状态：" + "、".join(payload["remaining"]))
        lines.extend(hints)
    else:
        lines.append(f"下一步：{_run_hint(video, updated)}")
    payload["hints"] = hints
    return _outcome("marker clear", False, payload, lines)


def confirm_fields(meta_data):
    """`ops confirm` 要清的结果未知类字段；article 待人工态按语义重置。"""
    fields = {name: None for name in publish.ATTEMPT_MARKERS}
    fields.update({name: None for name in article.ATTEMPT_MARKERS})
    fields.update({
        "wait_reason": None,
        "next_retry_at": None,
        "manual_holds": None,
        "upload_timeout": None,
        "upload_check_attempts": None,
    })
    stage = meta_data.get("stage")
    article_pending = (
        meta_data.get("article_need_manual")
        or meta_data.get("article_submit_attempted")
        or meta_data.get("article_error")
        or stage == "article_audit_failed"
    )
    if article_pending:
        fields["article_need_manual"] = None
        fields["article_submit_attempted"] = None
        fields["article_error"] = None
        if not meta_data.get("article_id") and stage == "article_audit_failed":
            fields["stage"] = "article_auditing"
    return fields


def cmd_confirm(args, cfg):
    video, meta_data = resolve_target(args.target, cfg.record_dir, need_meta=True)
    _ensure_idle(video, meta_data)
    fields = confirm_fields(meta_data)
    dry_run = not args.apply
    changes, updated = _mutate_fields(video, meta_data, fields, dry_run=dry_run)
    if dry_run or not changes:
        payload = {"target": str(video), "changes": changes,
                   "remaining": _blocked(updated)}
        lines = [f"{video}"]
        if changes:
            lines.append(f"dry-run：{dry_run}")
            for key, change in changes.items():
                lines.append(f"  {key}: {_fmt(change['old'])} -> {_fmt(change['new'])}")
        else:
            lines.append("没有结果未知类标记或 hold 可清")
        return _outcome("confirm", dry_run, payload, lines)
    payload = {"target": str(video), "changes": changes,
               "remaining": _blocked(updated)}
    hints = []
    if payload["remaining"]:
        hints = _blocker_hints(video, updated)
    lines = [f"{video}", "已确认并清理结果未知类标记"]
    for key, change in changes.items():
        lines.append(f"  {key}: {_fmt(change['old'])} -> {_fmt(change['new'])}")
    if hints:
        lines.append("仍有阻止自动处理的状态：" + "、".join(payload["remaining"]))
        lines.extend(hints)
    else:
        lines.append(f"下一步：{_run_hint(video, updated)}")
    payload["hints"] = hints
    return _outcome("confirm", False, payload, lines)


# ---------- status / show / doctor ----------


def cmd_status(args, cfg):
    from ..post import status as post_status

    argv = list(args.paths)
    argv += ["--record-dir", str(cfg.record_dir)]
    if args.json:
        argv.append("--json")
    if getattr(args, "recency_hours", None) is not None:
        argv += ["--recency-hours", str(args.recency_hours)]
    return post_status.main(argv)


def cmd_show(args, cfg):
    video, meta_data = resolve_target(args.target, cfg.record_dir, need_meta=True)
    row = status.describe_video(video)
    parsed = scanner.parse_contract_name(video) or {}
    parts = []
    if parsed.get("room"):
        parts = [str(Path(p)) for p in record.room_part_paths(
            Path(video).parent, parsed["room"])]
    data = {
        "target": str(video),
        "exists": video.is_file(),
        "bvid": row.get("bvid"),
        "stage": row.get("stage"),
        "label": row.get("label"),
        "analysis_stage": row.get("analysis_stage"),
        "needs_manual": row.get("needs_manual"),
        "done": row.get("done"),
        "hold": row.get("held"),
        "next_step": row.get("next_step"),
        "wait_reason": row.get("wait_reason"),
        "next_retry_at": meta_data.get("next_retry_at"),
        "next_retry": row.get("next_retry"),
        "attempts": row.get("attempts"),
        "last_error": row.get("last_error"),
        "upload_timeout": row.get("upload_timeout"),
        "artifacts": _artifacts(video),
        "markers": _active_markers(meta_data),
        "locks": {
            "video": _lock_state(video, meta.VIDEO_LOCK_SUFFIX),
            "meta": _lock_state(video, meta.UPDATE_LOCK_SUFFIX),
        },
        "job": _job_info(video, meta_data),
        "parts": parts,
        "meta": meta_data,
    }
    lines = [
        f"{video}",
        f"stage={data['stage'] or '无 meta'}（{data['label']}）"
        f"  analysis_stage={data['analysis_stage'] or '-'}"
        f"  bvid={data['bvid'] or '-'}",
        f"下一步：{data['next_step']}",
    ]
    if data["hold"]:
        lines.append(f"已暂停自动处理：{data['wait_reason']}")
    if data["attempts"]:
        lines.append(f"尝试次数：{data['attempts']}")
    if data["last_error"]:
        lines.append(f"最近错误：{data['last_error']}")
    if data["markers"]:
        lines.append("标记：" + ", ".join(
            f"{key}={_fmt(value)}" for key, value in data["markers"].items()))
    lines.append("产物：" + (", ".join(data["artifacts"]) or "无"))
    lines.append(f"锁：video={data['locks']['video']} meta={data['locks']['meta']}")
    if data["job"]:
        job = data["job"]
        lines.append(
            f"后处理 job：pid={job['pid']} alive={job['alive']} stale={job['stale']}")
    else:
        lines.append("后处理 job：无")
    if data["parts"]:
        lines.append("正在录制：" + ", ".join(data["parts"]))
    return _outcome("show", True, data, lines)
