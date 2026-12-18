"""ops 公共类型与只读探测：错误、输出、目标解析、锁/job/标记。"""

import fcntl
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from ..post import admin, meta, session, state


class OpsError(RuntimeError):
    def __init__(self, message, *, exit_code=1, reason="rejected", hints=()):
        super().__init__(message)
        self.exit_code = exit_code
        self.reason = reason
        self.hints = list(hints)


@dataclass
class Outcome:
    payload: dict
    lines: list[str] = field(default_factory=list)
    code: int = 0


def q(value):
    text = str(value)
    if not text or any(ch.isspace() for ch in text) or "'" in text:
        return "'" + text.replace("'", "'\\''") + "'"
    return text


def cmd_prefix():
    return "python -m bilirec ops"


def _outcome(command, dry_run, payload, lines, code=0):
    payload = {"ok": code == 0, "command": command, "dry_run": bool(dry_run),
               **payload}
    return Outcome(payload=payload, lines=lines, code=code)


def _fmt(value):
    if value is None:
        return "null"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _lock_state(video, suffix):
    """只读探测锁状态；没锁文件返回 free，拿不到锁返回 held。"""
    path = Path(str(video) + suffix)
    if not path.exists():
        return "free"
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError as e:
        return f"unknown: {e}"
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            return "held"
        fcntl.flock(fd, fcntl.LOCK_UN)
        return "free"
    finally:
        os.close(fd)


def _job_alive(meta_data, pid):
    try:
        return bool(pid) and session._marker_job_alive(meta_data, int(pid))
    except (TypeError, ValueError):
        return False


def _job_info(video, meta_data):
    pid = meta_data.get("post_job_pid")
    if not pid:
        return None
    alive = _job_alive(meta_data, pid)
    try:
        stale = session._stale_job_marker(video, os.getpid()) is not None
    except Exception:
        stale = False
    return {
        "pid": pid,
        "parent_pid": meta_data.get("post_job_parent_pid"),
        "started_at": meta_data.get("post_job_started_at"),
        "alive": alive,
        "stale": stale,
    }


def _active_markers(meta_data):
    out = {}
    names = (
        "upload_timeout", "upload_need_manual", "article_need_manual",
        "article_submit_attempted", "wait_reason", "manual_holds",
        "session_resumable", "public_flip_attempted", "public_flip_returned",
        "note_submitting", "toc_attempted", "note_fallback_comment_attempted",
        "article_fallback_dyn_attempted", "upload_check_attempts",
    )
    for name in names:
        value = meta_data.get(name)
        if value not in (None, False, "", [], 0):
            out[name] = value
    return out


def _artifacts(video):
    found = []
    for suffix in (".meta.json", ".srt", ".analysis.md", ".toc.txt", ".cover.jpg",
                   ".anchored.txt"):
        if Path(str(video) + suffix).exists():
            found.append(suffix)
    if Path(str(video) + ".work").is_dir():
        found.append(".work/")
    if Path(str(video) + ".broken").exists():
        found.append(".broken")
    return found


def _candidates(raw, root):
    given = Path(raw).expanduser()
    bases = [given]
    if not given.is_absolute():
        bases.append(Path(root) / given)
    out = []
    for base in bases:
        out.append(base)
        if base.suffix != ".flv":
            out.append(Path(str(base) + ".flv"))
    return out


def _reject_corrupt_meta(video):
    """meta 文件在但解析失败：拒绝把它当“无 meta”覆盖，否则会丢 bvid 导致重投。"""
    path = Path(str(video) + ".meta.json")
    if meta.is_corrupt(video):
        raise OpsError(
            f"meta 文件存在但读不出来：{path}；拒绝覆盖（可能丢失 bvid/状态）",
            exit_code=1,
            hints=[
                f"先备份：cp {q(path)} {q(str(path) + '.bak')}",
                "修复 JSON 或保留 .bak 后删除原文件，再重跑本命令",
            ],
        )


def resolve_target(raw, root, *, need_meta=False):
    """bvid / 文件路径 / 归档文件名 → (video 路径, meta 或 {})。"""
    raw = str(raw)
    root = str(Path(root).expanduser())
    if raw.startswith("BV"):
        try:
            video, _bvid, data = admin._resolve(raw, root)
        except admin.AdminError as e:
            raise OpsError(str(e), exit_code=1) from e
        _reject_corrupt_meta(video)
        return Path(video), data or {}
    try:
        video, _bvid, data = admin._resolve(raw, root)
        if need_meta and data is None:
            raise admin.AdminError("没有 meta")
        _reject_corrupt_meta(video)
        return Path(video), data or {}
    except admin.AdminError as e:
        candidate = None
        for path in _candidates(raw, root):
            if path.is_file():
                candidate = path
                break
        if candidate is not None:
            _reject_corrupt_meta(candidate)
            data = meta.load_meta(candidate)
            if not need_meta or data is not None:
                return candidate, data or {}
        if need_meta:
            raise OpsError(f"找不到这一场的 meta：{raw}", exit_code=1,
                           hints=[f"{cmd_prefix()} show <flv|bvid>"]) from e
        raise OpsError(
            f"找不到录播文件或 meta：{raw}",
            exit_code=1,
            hints=[f"用 {cmd_prefix()} status 查看 record_dir 里的场次"],
        ) from e


def _blocked(meta_data):
    """当前阻止 run（upload/publish/all）的状态，返回原因列表。"""
    reasons = []
    if state.needs_manual(meta_data):
        reasons.append("needs_manual")
    if meta_data.get("wait_reason"):
        reasons.append("hold")
    return reasons


def _blocker_hints(video, meta_data):
    hints = []
    stage = meta_data.get("stage")
    if state.needs_manual(meta_data):
        step = state.manual_next_step(meta_data)
        if step:
            hints.append(step)
    if meta_data.get("upload_timeout"):
        hints.append(f"{cmd_prefix()} confirm {q(video)} --apply")
    if meta_data.get("upload_need_manual"):
        hints.append(f"{cmd_prefix()} marker clear {q(video)} upload_need_manual --apply")
    if not meta_data.get("article_id") and (
            meta_data.get("article_need_manual") or stage == "article_audit_failed"):
        hints.append(f"已发出：{cmd_prefix()} state set {q(video)} article_id=<id> --apply")
        hints.append(f"没发出：{cmd_prefix()} confirm {q(video)} --apply")
    wait_reason = meta_data.get("wait_reason")
    if wait_reason:
        step = state.hold_next_step(wait_reason)
        if step:
            # 已知结果未知类 hold：只清 hold 不够，必须带 confirm/state set 等处置。
            hints.append(step)
        elif not state.needs_manual(meta_data):
            hints.append(f"{cmd_prefix()} hold clear {q(video)} --apply")
    hints.append(f"{cmd_prefix()} show {q(video)}")
    if not any("ops dismiss" in hint for hint in hints):
        hints.append(f"{cmd_prefix()} dismiss {q(video)} --apply  # 决定不再重投时收尾")
    return list(dict.fromkeys(hints))


def _root_of(args, cfg):
    root = Path(args.path).expanduser() if getattr(args, "path", None) else \
        Path(cfg.record_dir).expanduser()
    if not root.is_dir():
        raise OpsError(f"录播目录不存在：{root}", exit_code=1)
    return root
