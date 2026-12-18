"""完整 E2E 用后处理外部依赖替身（仅测试用，不联网、不碰真实 B 站/飞书）。

设计边界：
- 只在 ``bilirec.post.*`` 的**外部服务边界**做假实现：
  ``biliapi.urlopen``（稿件列表/详情/编辑/合集/评论/笔记/字幕/封面/直播状态）、
  ``upload._new_session``（preupload / upos 分块 / complete / web add）、
  ``feishu.PUBLISH_SCRIPT``（指向 fake_feishu.mjs）。
- 真实 ``workflow.run``、``upload.run_upload``、``publish.run_publish``、
  ``transcribe.run_transcribe``、``analyze.run_analyze`` 全部照常执行；本文件不替换
  这些编排函数，也不改生产代码。
- 只额外包一层 ``workflow.run`` / ``workflow.load_config`` 用于记录本次 run 的
  config/info（season_id、duration），不改变调用语义。
- 不记录 cookies/csrf 原值：只记 hash 校验结果；journal 里不出现 SESSDATA /
  bili_jct / X-Upos-Auth 等凭据。

状态与日志：
- ``BILIREC_E2E_POST_JOURNAL``：每次外部请求/结果按 JSONL 追加，字段固定为
  ``{ts, source, op, ok, request, response}``。op 名称是稳定契约（见 README/报告）。
- ``BILIREC_E2E_POST_STATE``（默认 ``<journal>.state.json``）：B 站侧状态
  （稿件、笔记、评论、合集成员、字幕）跨进程持久化，重跑/--reprocess 时能命中
  查重、找回已提交笔记、不重复发评论。未设置 journal/state 时只在进程内保存。

可覆盖 env（测试/主线集成显式指定，均有默认）：
- ``BILIREC_E2E_NOTE_PUB_STATUS``：笔记 ``pub_status``，默认 4（被拒，走飞书兜底）。
- ``BILIREC_E2E_NOTE_PUB_REASON``：笔记拒因；默认使用通用的审核拒绝文案。
- ``BILIREC_E2E_ROOM_TITLE``：直播间标题，默认 ``E2E测试直播间``。
- ``BILIREC_E2E_SEASON_ID`` / ``BILIREC_E2E_SEASON_IDS``：``list_seasons`` 返回的合集 id；
  默认优先用 post.conf 里的 ``season_id``，都没有时回退 ``1234567``。
- ``BILIREC_E2E_CHUNK_SIZE``：upos 分片大小，默认 65536（短 FLV 也会多分片）。
- ``BILIREC_E2E_FEISHU_OUT``：fake_feishu.mjs 把收到的 markdown 复制到该路径。
- ``BILIREC_E2E_VIDEO_DURATION``：拿不到 workflow info.duration 时的稿件时长兜底。
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SITE_DIR = Path(__file__).resolve().parent

# 主线集成会显式用 env 覆盖；默认值与约定保持一致，方便脱离主线单独冒烟。
FEISHU_DOC_URL = "https://feishu.cn/docx/E2EDocxE2E0001"
DEFAULT_NOTE_PUB_STATUS = 4
DEFAULT_NOTE_PUB_REASON = (
    "内容不符合社区规范，审核不予通过  "
    "（不接受的投稿内容请参考http://www.bilibili.com/read/cv2）"
)
DEFAULT_ROOM_TITLE = "E2E测试直播间"
DEFAULT_SEASON_ID = "1234567"
DEFAULT_CHUNK_SIZE = 65536

# 与真实 B 站接口对齐的字段集：少字段就回 21001（upload.py 注释里 2026-12-13 实测）。
WEB_ADD_KEYS = (
    "copyright", "source", "tid", "cover", "title", "desc", "desc_format_id",
    "desc_v2", "dynamic", "subtitle", "tag", "videos", "dtime", "open_subtitle",
    "interactive", "mission_id", "dolby", "lossless_music", "no_reprint",
    "is_only_self", "charging_pay", "aid", "up_selection_reply",
    "up_close_reply", "up_close_danmu",
)
EDIT_KEYS = (
    "aid", "bvid", "title", "cover", "copyright", "source", "tid", "tag",
    "desc_format_id", "desc", "recreate", "dynamic", "interactive",
    "act_reserve_create", "no_disturbance", "no_reprint", "videos", "subtitle",
    "web_os", "csrf",
)

_INSTALLED = False
_JOURNAL_LOCK = threading.Lock()
_COOKIE_HASH_LOCK = threading.Lock()
# 内存里的 csrf 校验集合（sha256），不落盘、不进 journal。
_EXPECTED_CSRF: set[str] = set()
# workflow.run / load_config 捕获的本次 run 上下文（仅内存）。
_CONTEXT = {"config": {}, "info": {}, "infos": {}}


# ---------------------------------------------------------------------------
# journal
# ---------------------------------------------------------------------------


def _journal_path() -> str:
    return str(os.environ.get("BILIREC_E2E_POST_JOURNAL") or "")


def append_journal(record: dict) -> None:
    """把一条记录按 JSONL 追加到 ``BILIREC_E2E_POST_JOURNAL``（未设置时静默跳过）。

    fake_asr.py / fake_pi.py 也复用这个函数；单行一次 ``write`` + flock，避免与
    上传线程或并行的 ASR/pi 子进程交错半行。
    """
    path = _journal_path()
    if not path:
        return
    line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with _JOURNAL_LOCK:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, line.encode("utf-8"))
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)


def _journal(source, op, request=None, response=None, ok=True):
    append_journal(
        {
            "ts": round(time.time(), 3),
            "source": source,
            "op": op,
            "ok": bool(ok),
            "request": request or {},
            "response": response or {},
        }
    )


# ---------------------------------------------------------------------------
# 状态存储（可选跨进程持久化）
# ---------------------------------------------------------------------------


def _state_path() -> Path | None:
    explicit = os.environ.get("BILIREC_E2E_POST_STATE") or ""
    if explicit:
        return Path(explicit)
    journal = _journal_path()
    if journal:
        return Path(journal + ".state.json")
    return None


def _default_state():
    return {
        "version": 1,
        "bvid_seq": 0,
        "aid_seq": 0,
        "reply_seq": 0,
        "note_seq": 0,
        "archives": {},
        "archive_order": [],
        "replies": [],
        "notes": {},
        "note_order": [],
        "season_episodes": [],
        "subtitles": [],
    }


def _load_state(path):
    if not path.exists():
        return _default_state()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"E2E mock state 损坏（不是对象）: {path}")
    base = _default_state()
    for key, value in base.items():
        data.setdefault(key, value)
    return data


def _save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


class _Store:
    def __init__(self):
        self._lock = threading.RLock()
        self._mem = _default_state()

    def transaction(self, fn):
        path = _state_path()
        with self._lock:
            if path is None:
                return fn(self._mem)
            path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = path.with_name(path.name + ".lock")
            with open(lock_path, "a+", encoding="utf-8") as lockf:
                fcntl.flock(lockf.fileno(), fcntl.LOCK_EX)
                try:
                    state = _load_state(path)
                    result = fn(state)
                    _save_state(path, state)
                    return result
                finally:
                    fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)


_STORE = _Store()


def _next_bvid(state):
    state["bvid_seq"] = int(state.get("bvid_seq") or 0) + 1
    seq = state["bvid_seq"]
    return f"BV1E2E{seq:06d}", 117796270000000 + seq, 44507000000 + seq


def _next_rpid(state):
    state["reply_seq"] = int(state.get("reply_seq") or 0) + 1
    return 323390000000 + state["reply_seq"]


def _next_note_id(state):
    state["note_seq"] = int(state.get("note_seq") or 0) + 1
    return str(104425393318000000 + state["note_seq"])


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _flat_qs(raw):
    return {k: v[-1] for k, v in parse_qs(raw or "", keep_blank_values=True).items()}


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _remember_cookie_hash(cookies):
    try:
        jct = str((cookies or {}).get("bili_jct") or "")
    except Exception:
        return
    if not jct:
        return
    digest = hashlib.sha256(jct.encode("utf-8")).hexdigest()
    with _COOKIE_HASH_LOCK:
        _EXPECTED_CSRF.add(digest)


def _csrf_ok(token):
    token = str(token or "")
    if not token:
        return False
    with _COOKIE_HASH_LOCK:
        expected = set(_EXPECTED_CSRF)
    if not expected:
        # 没经过 load_cookies（例如单测直接调 biliapi 函数）时不做否定判断。
        return True
    return hashlib.sha256(token.encode("utf-8")).hexdigest() in expected


def _csrf_reject(op, request, token):
    ok = _csrf_ok(token)
    if ok:
        return None
    response = {"code": -111, "message": "csrf 校验失败"}
    _journal("post_mock", op, request={**request, "csrf_present": bool(token)},
             response=response, ok=False)
    return response


def _room_title():
    return os.environ.get("BILIREC_E2E_ROOM_TITLE") or DEFAULT_ROOM_TITLE


def _chunk_size():
    raw = os.environ.get("BILIREC_E2E_CHUNK_SIZE") or DEFAULT_CHUNK_SIZE
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEFAULT_CHUNK_SIZE
    return value if value > 0 else DEFAULT_CHUNK_SIZE


def _note_pub_status():
    raw = os.environ.get("BILIREC_E2E_NOTE_PUB_STATUS")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_NOTE_PUB_STATUS
    try:
        return int(str(raw).strip())
    except ValueError:
        return DEFAULT_NOTE_PUB_STATUS


def _note_pub_reason(status):
    raw = os.environ.get("BILIREC_E2E_NOTE_PUB_REASON")
    if raw is not None:
        return raw
    # 被拒（4）时的通用拒因；3/6 也是「载体没了」，沿用同一句便于断言。
    if status in (3, 4, 6):
        return DEFAULT_NOTE_PUB_REASON
    return ""


def _season_ids():
    config = _CONTEXT.get("config") or {}
    configured = str(config.get("season_id") or "").strip()
    if configured:
        return [configured]
    raw = (
        os.environ.get("BILIREC_E2E_SEASON_IDS")
        or os.environ.get("BILIREC_E2E_SEASON_ID")
        or ""
    )
    ids = [item.strip() for item in raw.split(",") if item.strip()]
    if ids:
        return ids
    return [DEFAULT_SEASON_ID]


def _duration_hint(chunks=None, upload_name=""):
    """稿件时长（整秒）：优先 workflow info.duration，其次 env / FLV 内容兜底。"""
    info = {}
    if upload_name:
        info = (_CONTEXT.get("infos") or {}).get(upload_name) or {}
    if not info:
        info = _CONTEXT.get("info") or {}
    try:
        value = float(info.get("duration") or 0)
        if value > 0:
            return int(round(value))
    except (TypeError, ValueError):
        pass
    raw = os.environ.get("BILIREC_E2E_VIDEO_DURATION")
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return int(round(value))
        except (TypeError, ValueError):
            pass
    if chunks:
        try:
            import tempfile

            from bilirec import record as record_mod

            data = b"".join(chunks)
            fd, name = tempfile.mkstemp(prefix="bilirec-e2e-", suffix=".flv")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                span = float(record_mod.media_duration(name) or 0)
            finally:
                try:
                    os.unlink(name)
                except OSError:
                    pass
            if span > 0:
                return int(round(span))
        except Exception:
            pass
    return 0


def _archive_view(archive):
    return {
        "aid": archive["aid"],
        "bvid": archive["bvid"],
        "title": archive["title"],
        "desc": archive["desc"],
        "state": archive["state"],
        "is_only_self": archive["is_only_self"],
        "reject_reason": archive.get("reject_reason", ""),
        "state_desc": archive.get("state_desc", ""),
        "duration": archive.get("duration", 0),
        "cover": archive.get("cover", ""),
        "tag": archive.get("tag", ""),
        "tid": archive.get("tid"),
        "copyright": archive.get("copyright"),
        "source": archive.get("source", ""),
        "desc_format_id": archive.get("desc_format_id", 0),
        "dynamic": archive.get("dynamic", ""),
        "no_reprint": archive.get("no_reprint", 0),
    }


def _archive_videos(archive):
    return [
        {
            "cid": archive["cid"],
            "filename": archive["filename"],
            "title": archive["title"],
            "desc": "",
        }
    ]


def _archive_info_payload(archive):
    return {
        "code": 0,
        "data": {
            "archive": _archive_view(archive),
            "videos": _archive_videos(archive),
        },
    }


# ---------------------------------------------------------------------------
# biliapi.urlopen 假实现
# ---------------------------------------------------------------------------


class _UrlResponse:
    def __init__(self, payload, status=200):
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.status = status
        self.code = status

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _UnhandledEndpoint(RuntimeError):
    pass


def _handle_live_status(ctx):
    room_raw = ctx["query"].get("room_id") or "0"
    request = {"room_id": _safe_int(room_raw)}
    title = _room_title()
    live_status = _safe_int(os.environ.get("BILIREC_E2E_ROOM_LIVE_STATUS"), 0)
    payload = {
        "code": 0,
        "data": {
            "room_id": _safe_int(room_raw),
            "live_status": live_status,
            "live_time": "0000-00-00 00:00:00",
            "title": title,
            "uid": 10001,
        },
    }
    _journal("post_mock", "live_status", request=request,
             response={"code": 0, "live_status": live_status, "title": title})
    return payload


def _handle_cover_up(ctx):
    form = ctx["form"]
    csrf = form.get("csrf")
    raw = form.get("cover", "")
    prefix = "data:image/jpeg;base64,"
    request = {"image_prefix_ok": raw.startswith(prefix), "csrf_present": bool(csrf)}
    rejected = _csrf_reject("cover_up", request, csrf)
    if rejected:
        return rejected
    if not raw.startswith(prefix):
        response = {"code": -400, "message": "封面不是 data:image/jpeg;base64"}
        _journal("post_mock", "cover_up", request=request, response=response, ok=False)
        return response
    try:
        image = base64.b64decode(raw[len(prefix):], validate=True)
    except Exception as exc:
        response = {"code": -400, "message": f"封面 base64 解码失败: {exc}"}
        _journal("post_mock", "cover_up", request=request, response=response, ok=False)
        return response
    if not image.startswith(b"\xff\xd8"):
        response = {"code": -400, "message": "封面不是 JPEG"}
        _journal("post_mock", "cover_up", request=request, response=response, ok=False)
        return response
    digest = hashlib.sha256(image).hexdigest()
    url = f"https://i0.hdslb.com/bfs/archive/e2e-cover-{digest[:12]}.jpg"
    response = {"code": 0, "data": {"url": url}}
    _journal(
        "post_mock",
        "cover_up",
        request={"bytes": len(image), "sha256": digest, "image_prefix_ok": True},
        response={"code": 0, "url": url},
    )
    return response


def _handle_archives_list(ctx):
    pn = _safe_int(ctx["query"].get("pn"), 1)
    ps = _safe_int(ctx["query"].get("ps"), 30)

    def read(state):
        if pn > 1:
            return []
        order = list(reversed(state.get("archive_order") or []))
        return [state["archives"][bvid] for bvid in order if bvid in state["archives"]]

    archives = _STORE.transaction(read)
    audits = [{"Archive": _archive_view(arc)} for arc in archives]
    response = {"code": 0, "data": {"arc_audits": audits}}
    _journal(
        "post_mock",
        "archives_list",
        request={"pn": pn, "ps": ps},
        response={"code": 0, "count": len(audits),
                  "bvids": [arc["bvid"] for arc in archives]},
    )
    return response


def _handle_archive_view(ctx):
    bvid = ctx["query"].get("bvid") or ""
    request = {"bvid": bvid}

    def read(state):
        archive = state["archives"].get(bvid)
        return dict(archive) if archive else None

    archive = _STORE.transaction(read)
    if not archive:
        response = {"code": -404, "message": "稿件不存在"}
        _journal("post_mock", "archive_view", request=request, response=response, ok=False)
        return response
    response = _archive_info_payload(archive)
    _journal(
        "post_mock",
        "archive_view",
        request=request,
        response={
            "code": 0,
            "bvid": archive["bvid"],
            "aid": archive["aid"],
            "cid": archive["cid"],
            "state": archive["state"],
            "is_only_self": archive["is_only_self"],
            "title": archive["title"],
            "duration": archive.get("duration", 0),
        },
    )
    return response


def _handle_edit(ctx):
    body = ctx["json"] or {}
    csrf = body.get("csrf") or ctx["query"].get("csrf")
    request = {
        "bvid": body.get("bvid") or "",
        "aid": body.get("aid"),
        "title": body.get("title"),
        "desc": body.get("desc"),
        "cover": body.get("cover"),
        "is_only_self": body.get("is_only_self"),
        "tag": body.get("tag"),
        "tid": body.get("tid"),
        "copyright": body.get("copyright"),
        "source": body.get("source"),
        "videos": body.get("videos"),
        "payload_keys": sorted(body.keys()),
    }
    rejected = _csrf_reject("video_edit", request, csrf)
    if rejected:
        return rejected
    missing = [key for key in EDIT_KEYS if key not in body]
    if missing:
        response = {"code": 21001, "message": f"参数错误: 缺少 {missing}"}
        _journal("post_mock", "video_edit", request={**request, "missing": missing},
                 response=response, ok=False)
        return response
    bvid = str(body.get("bvid") or "")

    def apply(state):
        archive = state["archives"].get(bvid)
        if not archive:
            return None
        archive["title"] = body.get("title") or archive["title"]
        archive["desc"] = body.get("desc") if body.get("desc") is not None else archive["desc"]
        if body.get("cover"):
            archive["cover"] = body["cover"]
        for key in ("tag", "tid", "copyright", "source"):
            if key in body and body[key] is not None:
                archive[key] = body[key]
        if "is_only_self" in body and body["is_only_self"] is not None:
            private = _safe_int(body["is_only_self"], 1)
            archive["is_only_self"] = 1 if private else 0
            # 仅自己可见的稿件过审后是 state=-50；翻公开（is_only_self=0）后是 state=0。
            archive["state"] = -50 if private else 0
        return dict(archive)

    archive = _STORE.transaction(apply)
    if not archive:
        response = {"code": -404, "message": "稿件不存在"}
        _journal("post_mock", "video_edit", request=request, response=response, ok=False)
        return response
    response = {"code": 0, "data": {"bvid": bvid}}
    _journal(
        "post_mock",
        "video_edit",
        request=request,
        response={
            "code": 0,
            "bvid": bvid,
            "state": archive["state"],
            "is_only_self": archive["is_only_self"],
            "title": archive["title"],
        },
    )
    return response


def _handle_seasons_list(ctx):
    ids = _season_ids()
    seasons = []
    for index, season_id in enumerate(ids):
        numeric = _safe_int(season_id, -1)
        seasons.append(
            {
                "season": {
                    "id": numeric if numeric >= 0 else season_id,
                    "title": f"E2E合集 {season_id}",
                },
                "sections": {
                    "sections": [
                        {"id": 8801 + index, "title": "E2E小节"}
                    ]
                },
            }
        )
    response = {"code": 0, "data": {"seasons": seasons}}
    _journal(
        "post_mock",
        "seasons_list",
        request={},
        response={"code": 0, "season_ids": ids,
                  "section_ids": [8801 + i for i in range(len(ids))]},
    )
    return response


def _handle_episode_add(ctx):
    body = ctx["json"] or {}
    csrf = body.get("csrf") or ctx["query"].get("csrf")
    episodes = body.get("episodes") or []
    first = episodes[0] if episodes else {}
    request = {
        "section_id": body.get("sectionId"),
        "aid": first.get("aid"),
        "cid": first.get("cid"),
        "title": first.get("title"),
        "episode_count": len(episodes),
    }
    rejected = _csrf_reject("season_episode_add", request, csrf)
    if rejected:
        return rejected
    if body.get("sectionId") in (None, "") or not episodes:
        response = {"code": 21001, "message": "参数错误: sectionId/episodes"}
        _journal("post_mock", "season_episode_add", request=request,
                 response=response, ok=False)
        return response

    def apply(state):
        item = {
            "section_id": body.get("sectionId"),
            "aid": first.get("aid"),
            "cid": first.get("cid"),
            "title": first.get("title"),
            "added_at": int(time.time()),
        }
        for existing in state.get("season_episodes") or []:
            if (str(existing.get("section_id")) == str(item["section_id"])
                    and str(existing.get("aid")) == str(item["aid"])):
                return "already"
        state.setdefault("season_episodes", []).append(item)
        return "added"

    outcome = _STORE.transaction(apply)
    if outcome == "already":
        response = {"code": 20080, "message": "稿件已在合集中"}
        _journal("post_mock", "season_episode_add", request=request,
                 response={"code": 20080, "already": True})
        return response
    response = {"code": 0, "data": {}}
    _journal("post_mock", "season_episode_add", request=request,
             response={"code": 0, "already": False})
    return response


def _handle_reply_add(ctx):
    form = ctx["form"]
    csrf = form.get("csrf")
    oid = form.get("oid")
    message = form.get("message") or ""
    request = {"oid": oid, "message": message}
    rejected = _csrf_reject("reply_add", request, csrf)
    if rejected:
        return rejected
    if oid in (None, "") or not message:
        response = {"code": 21001, "message": "参数错误: oid/message"}
        _journal("post_mock", "reply_add", request=request, response=response, ok=False)
        return response

    def apply(state):
        rpid = _next_rpid(state)
        state.setdefault("replies", []).append(
            {
                "rpid": rpid,
                "oid": str(oid),
                "message": message,
                "pinned": False,
                "deleted": False,
                "created_at": int(time.time()),
            }
        )
        return rpid

    rpid = _STORE.transaction(apply)
    response = {"code": 0, "data": {"rpid": rpid, "rpid_str": str(rpid)}}
    _journal("post_mock", "reply_add", request=request,
             response={"code": 0, "rpid": rpid})
    return response


def _handle_reply_top(ctx):
    form = ctx["form"]
    csrf = form.get("csrf")
    oid = form.get("oid")
    rpid = _safe_int(form.get("rpid"))
    request = {
        "oid": oid,
        "rpid": rpid,
        "root": _safe_int(form.get("root")),
        "action": _safe_int(form.get("action"), 1),
    }
    rejected = _csrf_reject("reply_top", request, csrf)
    if rejected:
        return rejected

    def apply(state):
        found = None
        for reply in state.get("replies") or []:
            if _safe_int(reply.get("rpid")) == rpid and str(reply.get("oid")) == str(oid):
                found = reply
                break
        if found is None or found.get("deleted"):
            return None
        if request["action"] == 0:
            found["pinned"] = False
        else:
            for reply in state.get("replies") or []:
                if str(reply.get("oid")) == str(oid):
                    reply["pinned"] = _safe_int(reply.get("rpid")) == rpid
        return found

    reply = _STORE.transaction(apply)
    if reply is None:
        response = {"code": -404, "message": "评论不存在"}
        _journal("post_mock", "reply_top", request=request, response=response, ok=False)
        return response
    response = {"code": 0, "data": {}}
    _journal("post_mock", "reply_top", request=request,
             response={"code": 0, "rpid": rpid, "pinned": bool(reply.get("pinned"))})
    return response


def _handle_reply_del(ctx):
    form = ctx["form"]
    csrf = form.get("csrf")
    oid = form.get("oid")
    rpid = _safe_int(form.get("rpid"))
    request = {"oid": oid, "rpid": rpid}
    rejected = _csrf_reject("reply_del", request, csrf)
    if rejected:
        return rejected

    def apply(state):
        for reply in state.get("replies") or []:
            if _safe_int(reply.get("rpid")) == rpid and str(reply.get("oid")) == str(oid):
                reply["deleted"] = True
                reply["pinned"] = False
                return True
        return False

    found = _STORE.transaction(apply)
    response = {"code": 0, "data": {}} if found else {"code": -404, "message": "评论不存在"}
    _journal("post_mock", "reply_del", request=request,
             response={"code": response["code"], "found": bool(found)}, ok=bool(found))
    return response


def _note_public_state():
    return _note_pub_status(), _note_pub_reason(_note_pub_status())


def _handle_note_add(ctx):
    form = ctx["form"]
    csrf = form.get("csrf")
    oid = form.get("oid")
    title = form.get("title") or ""
    summary = form.get("summary") or ""
    content_raw = form.get("content") or ""
    request = {
        "avid": oid,
        "oid_type": form.get("oid_type"),
        "title": title,
        "summary": summary,
        "publish": _safe_int(form.get("publish"), 1),
        "auto_comment": _safe_int(form.get("auto_comment"), 1),
        "from": form.get("from"),
        "cls": form.get("cls"),
        "note_id": form.get("note_id"),
    }
    rejected = _csrf_reject("note_add", request, csrf)
    if rejected:
        return rejected
    try:
        delta = json.loads(content_raw)
    except (TypeError, ValueError) as exc:
        response = {"code": -400, "message": f"笔记 content 不是合法 JSON: {exc}"}
        _journal("post_mock", "note_add", request=request, response=response, ok=False)
        return response
    text = "".join(
        str(item.get("insert") or "")
        for item in (delta if isinstance(delta, list) else [])
        if isinstance(item, dict)
    )
    request["content_chars"] = len(text)
    request["content_excerpt"] = text[:400]
    if oid in (None, "") or not title or not content_raw:
        response = {"code": 21001, "message": "参数错误: oid/title/content"}
        _journal("post_mock", "note_add", request=request, response=response, ok=False)
        return response

    existing_id = form.get("note_id")

    def apply(state):
        notes = state.setdefault("notes", {})
        if existing_id:
            note = notes.get(str(existing_id))
            if note is None:
                return None
            note.update(
                {
                    "title": title,
                    "summary": summary,
                    "content_chars": len(text),
                    "content_excerpt": text[:400],
                    "updated_at": int(time.time()),
                }
            )
            return str(note["note_id"])
        note_id = _next_note_id(state)
        notes[note_id] = {
            "note_id": note_id,
            "avid": str(oid),
            "title": title,
            "summary": summary,
            "content_chars": len(text),
            "content_excerpt": text[:400],
            "created_at": int(time.time()),
        }
        state.setdefault("note_order", []).append(note_id)
        return note_id

    note_id = _STORE.transaction(apply)
    if note_id is None:
        response = {"code": -404, "message": "笔记不存在"}
        _journal("post_mock", "note_add", request=request, response=response, ok=False)
        return response
    status, reason = _note_public_state()
    response = {"code": 0, "data": {"note_id": note_id}}
    _journal(
        "post_mock",
        "note_add",
        request=request,
        response={"code": 0, "note_id": note_id,
                  "configured_pub_status": status, "configured_pub_reason": reason},
    )
    return response


def _handle_note_info(ctx):
    oid = ctx["query"].get("oid")
    note_id = str(ctx["query"].get("note_id") or "")
    request = {"avid": oid, "oid_type": ctx["query"].get("oid_type"),
               "note_id": note_id}

    def read(state):
        note = (state.get("notes") or {}).get(note_id)
        if not note or str(note.get("avid")) != str(oid):
            return None
        return dict(note)

    note = _STORE.transaction(read)
    if note is None:
        response = {"code": -404, "message": "笔记不存在"}
        _journal("post_mock", "note_info", request=request, response=response, ok=False)
        return response
    status, reason = _note_public_state()
    response = {
        "code": 0,
        "data": {
            "note_id": note_id,
            "oid": _safe_int(oid),
            "title": note["title"],
            "summary": note.get("summary", ""),
            "pub_status": status,
            "pub_reason": reason,
            "audit_status": 2 if status == 2 else (1 if status in (3, 4, 6) else 0),
        },
    }
    _journal(
        "post_mock",
        "note_info",
        request=request,
        response={"code": 0, "note_id": note_id, "title": note["title"],
                  "pub_status": status, "pub_reason": reason},
    )
    return response


def _handle_note_list(ctx):
    oid = ctx["query"].get("oid")
    request = {"avid": oid, "oid_type": ctx["query"].get("oid_type")}

    def read(state):
        notes = state.get("notes") or {}
        ids = [
            nid for nid in (state.get("note_order") or [])
            if nid in notes and str(notes[nid].get("avid")) == str(oid)
        ]
        return ids

    ids = _STORE.transaction(read)
    response = {"code": 0, "data": {"noteIds": list(ids)}}
    _journal("post_mock", "note_list", request=request,
             response={"code": 0, "note_ids": list(ids)})
    return response


def _handle_note_del(ctx):
    form = ctx["form"]
    csrf = form.get("csrf")
    note_id = str(form.get("note_id") or "")
    request = {"note_id": note_id}
    rejected = _csrf_reject("note_del", request, csrf)
    if rejected:
        return rejected

    def apply(state):
        notes = state.setdefault("notes", {})
        if note_id in notes:
            notes.pop(note_id, None)
            state["note_order"] = [n for n in state.get("note_order") or [] if n != note_id]
            return True
        return False

    found = _STORE.transaction(apply)
    response = {"code": 0, "data": {}} if found else {"code": -404, "message": "笔记不存在"}
    _journal("post_mock", "note_del", request=request,
             response={"code": response["code"], "found": bool(found)}, ok=bool(found))
    return response


def _handle_subtitle_save(ctx):
    form = ctx["form"]
    csrf = form.get("csrf")
    bvid = form.get("bvid") or ""
    cid = form.get("oid")
    aid = form.get("aid")
    lan = form.get("lan") or "zh"
    data_raw = form.get("data") or ""
    request = {
        "bvid": bvid,
        "cid": cid,
        "aid": aid,
        "lan": lan,
        "sign": form.get("sign"),
        "submit": form.get("submit"),
        "type": form.get("type"),
    }
    rejected = _csrf_reject("subtitle_save", request, csrf)
    if rejected:
        return rejected
    try:
        bcc = json.loads(data_raw)
    except (TypeError, ValueError) as exc:
        response = {"code": -400, "message": f"字幕 data 不是合法 JSON: {exc}"}
        _journal("post_mock", "subtitle_save", request=request, response=response, ok=False)
        return response
    body = bcc.get("body") if isinstance(bcc, dict) else None
    if not isinstance(body, list) or not body:
        response = {"code": 21001, "message": "字幕 body 为空"}
        _journal("post_mock", "subtitle_save", request=request, response=response, ok=False)
        return response
    texts = [str(item.get("content") or "") for item in body if isinstance(item, dict)]
    froms = [float(item.get("from") or 0) for item in body if isinstance(item, dict)]
    tos = [float(item.get("to") or 0) for item in body if isinstance(item, dict)]
    request.update(
        {
            "cue_count": len(body),
            "first_from": min(froms) if froms else None,
            "last_to": max(tos) if tos else None,
            "text_chars": sum(len(t) for t in texts),
            "text_sha256": hashlib.sha256("\n".join(texts).encode("utf-8")).hexdigest(),
            "text_excerpt": "\n".join(texts)[:300],
        }
    )

    def read(state):
        return dict(state["archives"].get(bvid) or {})

    archive = _STORE.transaction(read)
    if not archive:
        response = {"code": -404, "message": "稿件不存在"}
        _journal("post_mock", "subtitle_save", request=request, response=response, ok=False)
        return response
    duration = float(archive.get("duration") or 0)
    if duration > 0 and tos and max(tos) > duration + 0.05:
        response = {
            "code": 79014,
            "message": "字幕超过限制",
            "data": [{"message": "字幕时间点超过视频时间长度"}],
        }
        _journal("post_mock", "subtitle_save",
                 request={**request, "archive_duration": duration},
                 response=response, ok=False)
        return response

    def apply(state):
        state.setdefault("subtitles", []).append(
            {
                "bvid": bvid,
                "cid": cid,
                "aid": aid,
                "lan": lan,
                "cue_count": len(body),
                "last_to": max(tos) if tos else 0,
                "saved_at": int(time.time()),
            }
        )

    _STORE.transaction(apply)
    response = {"code": 0, "data": {"subtitle_id": "e2e-" + bvid}}
    _journal("post_mock", "subtitle_save",
             request={**request, "archive_duration": duration},
             response={"code": 0})
    return response


def _dispatch_biliapi(ctx):
    path = ctx["path"]
    if path.endswith("/room/v1/Room/get_info"):
        return _handle_live_status(ctx)
    if path.endswith("/x/vu/web/cover/up"):
        return _handle_cover_up(ctx)
    if path.endswith("/x/web/archives"):
        return _handle_archives_list(ctx)
    if path.endswith("/x/vupre/web/archive/view"):
        return _handle_archive_view(ctx)
    if path.endswith("/x/vu/web/edit"):
        return _handle_edit(ctx)
    if path.endswith("/x2/creative/web/seasons"):
        return _handle_seasons_list(ctx)
    if path.endswith("/x2/creative/web/season/section/episodes/add"):
        return _handle_episode_add(ctx)
    if path.endswith("/x/note/add"):
        return _handle_note_add(ctx)
    if path.endswith("/x/note/info"):
        return _handle_note_info(ctx)
    if path.endswith("/x/note/list/archive"):
        return _handle_note_list(ctx)
    if path.endswith("/x/note/del"):
        return _handle_note_del(ctx)
    if path.endswith("/x/v2/reply/add"):
        return _handle_reply_add(ctx)
    if path.endswith("/x/v2/reply/top"):
        return _handle_reply_top(ctx)
    if path.endswith("/x/v2/reply/del"):
        return _handle_reply_del(ctx)
    if path.endswith("/x/v2/dm/subtitle/draft/save"):
        return _handle_subtitle_save(ctx)
    raise _UnhandledEndpoint(f"{ctx['method']} {path}")


def _fake_urlopen(req, data=None, timeout=None):
    url = getattr(req, "full_url", None) or str(req)
    method = "GET"
    try:
        method = req.get_method()
    except Exception:
        pass
    parts = urlsplit(url)
    path = parts.path
    query = _flat_qs(parts.query)
    raw_body = data if data is not None else getattr(req, "data", None)
    headers = {}
    try:
        headers = {str(k).lower(): v for k, v in (req.header_items() or [])}
    except Exception:
        pass
    ctype = str(headers.get("content-type") or "").lower()
    form, js = {}, None
    if raw_body:
        try:
            text = raw_body.decode("utf-8") if isinstance(raw_body, (bytes, bytearray)) else str(raw_body)
        except UnicodeDecodeError:
            text = ""
        if "json" in ctype:
            try:
                js = json.loads(text)
            except ValueError:
                js = None
        else:
            form = _flat_qs(text)
    ctx = {
        "method": method,
        "path": path,
        "query": query,
        "form": form,
        "json": js,
        "headers": headers,
        "has_cookie": bool(headers.get("cookie")),
    }
    try:
        payload = _dispatch_biliapi(ctx)
    except _UnhandledEndpoint as exc:
        _journal(
            "post_mock",
            "unhandled",
            request={"method": method, "path": path},
            response={"error": str(exc)},
            ok=False,
        )
        raise
    except Exception as exc:  # 解析/处理异常：落 journal 再抛，避免静默错误
        _journal(
            "post_mock",
            "error",
            request={"method": method, "path": path},
            response={"error": f"{type(exc).__name__}: {exc}"},
            ok=False,
        )
        raise
    return _UrlResponse(payload)


# ---------------------------------------------------------------------------
# upload._new_session 假实现：preupload → upos 分块 → complete → web add
# ---------------------------------------------------------------------------


class _SessionResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (
            json.dumps(payload, ensure_ascii=False) if payload is not None else ""
        )

    def json(self):
        if self._payload is None:
            raise ValueError("空响应体")
        return self._payload


class _FakeSession:
    """替换 ``upload._new_session`` 返回的 requests.Session（只在内存里收分片）。"""

    def __init__(self, cookies):
        self.cookies = dict(cookies or {})
        self.headers = {}
        _remember_cookie_hash(self.cookies)
        self._pre = None
        self._uploads = {}
        self._upload_seq = 0
        self._completed = {}
        self._chunk_size = _chunk_size()

    # requests.Session 接口 -------------------------------------------------
    def get(self, url, params=None, headers=None, timeout=None, **kwargs):
        return _session_request(self, "GET", url, params=params, headers=headers)

    def post(self, url, params=None, data=None, json=None, headers=None,
             timeout=None, **kwargs):
        return _session_request(
            self, "POST", url, params=params, data=data, json_body=json,
            headers=headers,
        )

    def put(self, url, params=None, data=None, headers=None, timeout=None,
            **kwargs):
        return _session_request(
            self, "PUT", url, params=params, data=data, headers=headers
        )


def _session_request(session, method, url, *, params=None, data=None,
                     json_body=None, headers=None):
    pieces = urlsplit(str(url))
    path = pieces.path
    hdrs = {str(k).lower(): v for k, v in (headers or {}).items()}
    params = params or {}
    try:
        if method == "GET" and path.endswith("/preupload"):
            return _session_preupload(session, params)
        if method == "POST" and path.endswith("/x/vu/web/add/v3"):
            query = _flat_qs(pieces.query)
            return _session_web_add(session, query, json_body or {})
        if method == "POST" and "uploads" in params:
            return _session_upos_init(session, params, hdrs)
        if method == "PUT":
            return _session_upos_put(session, params, data, hdrs)
        if method == "POST" and params.get("uploadId"):
            return _session_upos_complete(session, params, json_body or {}, hdrs)
    except Exception as exc:
        _journal(
            "post_mock",
            "error",
            request={"method": method, "path": path},
            response={"error": f"{type(exc).__name__}: {exc}"},
            ok=False,
        )
        raise
    raise _UnhandledEndpoint(f"{method} {path}")


def _session_preupload(session, params):
    name = str(params.get("name") or "")
    size = _safe_int(params.get("size"))
    request = {
        "name": name,
        "size": size,
        "r": params.get("r"),
        "profile": params.get("profile"),
        "ssl": params.get("ssl"),
        "version": params.get("version"),
        "build": params.get("build"),
    }
    if not name or size <= 0:
        response = {"OK": 0, "message": "preupload 参数错误"}
        _journal("post_mock", "preupload", request=request, response=response, ok=False)
        return _SessionResponse(payload=response)
    # 与真实 B 站一样按请求里的 name 生成 upos_uri；filename 取 stem（唯一、可读）。
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    stem = f"e2e_{digest}_{int(time.time() * 1000) % 10**8}"
    chunk_size = _chunk_size()
    if session is not None:
        session._pre = {
            "name": name,
            "filename": stem,
            "size": size,
            "chunk_size": chunk_size,
        }
    response = {
        "OK": 1,
        "endpoint": "//upos.e2e.invalid",
        "upos_uri": f"upos://ugcfx/bup/2026/{stem}.mp4",
        "auth": "e2e-upos-auth",
        "biz_id": 9001,
        "chunk_size": chunk_size,
        "file_size": size,
    }
    # endpoint/upos_uri 属于假服务，journal 里保留便于断言。
    _journal(
        "post_mock",
        "preupload",
        request=request,
        response={
            "OK": 1,
            "endpoint": response["endpoint"],
            "upos_uri": response["upos_uri"],
            "filename": stem,
            "biz_id": 9001,
            "chunk_size": response["chunk_size"],
        },
    )
    return _SessionResponse(payload=response)


def _session_upos_init(session, params, hdrs):
    # upload.py 把 auth 放在 X-Upos-Auth，params 里的 uploads 置空表示「初始化分片」。
    request = {"uploads": params.get("uploads"), "output": params.get("output"),
               "has_auth": "x-upos-auth" in hdrs}
    if session is None:
        response = {"OK": 0, "message": "未初始化上传会话"}
        _journal("post_mock", "upos_init", request=request, response=response, ok=False)
        return _SessionResponse(payload=response)
    session._upload_seq += 1
    upload_id = f"UP-E2E-{os.getpid()}-{session._upload_seq}"
    pre = session._pre or {}
    session._uploads[upload_id] = {
        "upload_id": upload_id,
        "total": _safe_int(pre.get("size")),
        "name": pre.get("name", ""),
        "filename": pre.get("filename", ""),
        "chunk_size": _safe_int(pre.get("chunk_size"), session._chunk_size),
        "chunks": {},
    }
    response = {"OK": 1, "upload_id": upload_id}
    _journal("post_mock", "upos_init", request=request,
             response={"OK": 1, "upload_id": upload_id})
    return _SessionResponse(payload=response)


def _session_upos_put(session, params, data, hdrs):
    upload_id = str(params.get("uploadId") or "")
    part = _safe_int(params.get("partNumber"))
    chunk_index = _safe_int(params.get("chunk"))
    declared = _safe_int(params.get("size"))
    payload = data if isinstance(data, (bytes, bytearray)) else b""
    upload = _find_upload(session, upload_id)
    request = {
        "upload_id": upload_id,
        "part_number": part,
        "chunk_index": chunk_index,
        "chunks": _safe_int(params.get("chunks")),
        "size": declared,
        "start": _safe_int(params.get("start")),
        "end": _safe_int(params.get("end")),
        "total": _safe_int(params.get("total")),
        "auth_ok": hdrs.get("x-upos-auth") == "e2e-upos-auth",
    }
    if upload is None or not request["auth_ok"] or len(payload) != declared:
        response = {"error": "upos put 校验失败"}
        _journal("post_mock", "upos_put", request=request,
                 response={**response, "received": len(payload)}, ok=False)
        return _SessionResponse(status_code=400, payload=response)
    upload["chunks"][part] = bytes(payload)
    _journal("post_mock", "upos_put", request=request,
             response={"status": 200, "received": len(payload)})
    return _SessionResponse(status_code=200, text="")


def _session_upos_complete(session, params, json_body, hdrs):
    upload_id = str(params.get("uploadId") or "")
    upload = _find_upload(session, upload_id)
    parts = json_body.get("parts") if isinstance(json_body, dict) else None
    request = {
        "upload_id": upload_id,
        "name": params.get("name"),
        "biz_id": params.get("biz_id"),
        "profile": params.get("profile"),
        "output": params.get("output"),
        "parts": parts,
        "auth_ok": hdrs.get("x-upos-auth") == "e2e-upos-auth",
    }
    if upload is None or not request["auth_ok"]:
        response = {"OK": 0, "message": "complete 校验失败"}
        _journal("post_mock", "upos_complete", request=request, response=response, ok=False)
        return _SessionResponse(payload=response)
    expected_parts = {
        part_no for part_no in range(1, _safe_int(params.get("chunks"), 0) + 1)
    } if params.get("chunks") else set(upload["chunks"].keys())
    declared_numbers = [
        _safe_int(item.get("partNumber")) for item in (parts or [])
        if isinstance(item, dict)
    ]
    received = sum(len(chunk) for chunk in upload["chunks"].values())
    if (
        not parts
        or sorted(declared_numbers) != sorted(expected_parts)
        or not upload["chunks"]
        or received != upload["total"]
    ):
        response = {
            "OK": 0,
            "message": "分片不完整",
            "received": received,
            "total": upload["total"],
        }
        _journal("post_mock", "upos_complete", request=request, response=response, ok=False)
        return _SessionResponse(payload=response)
    if session is not None:
        session._completed[upload_id] = upload
    response = {"OK": 1}
    _journal(
        "post_mock",
        "upos_complete",
        request=request,
        response={"OK": 1, "chunks_received": len(upload["chunks"]),
                  "bytes_received": received},
    )
    return _SessionResponse(payload=response)


def _session_web_add(session, query, payload):
    csrf = query.get("csrf")
    request = {
        "payload_keys": sorted(payload.keys()),
        "title": payload.get("title"),
        "desc": payload.get("desc"),
        "tag": payload.get("tag"),
        "tid": payload.get("tid"),
        "copyright": payload.get("copyright"),
        "source": payload.get("source"),
        "cover": payload.get("cover"),
        "is_only_self": payload.get("is_only_self"),
        "videos": payload.get("videos"),
        "subtitle": payload.get("subtitle"),
        "desc_format_id": payload.get("desc_format_id"),
        "dynamic": payload.get("dynamic"),
        "no_reprint": payload.get("no_reprint"),
    }
    rejected = _csrf_reject("web_add", request, csrf)
    if rejected:
        return _SessionResponse(payload=rejected)
    missing = [key for key in WEB_ADD_KEYS if key not in payload]
    if missing:
        response = {"code": 21001, "message": f"参数错误: 缺少 {missing}"}
        _journal("post_mock", "web_add", request={**request, "missing": missing},
                 response=response, ok=False)
        return _SessionResponse(payload=response)
    videos = payload.get("videos") or []
    filename = str((videos[0] or {}).get("filename") or "") if videos else ""
    upload = None
    if session is not None:
        for item in session._completed.values():
            if item.get("filename") == filename:
                upload = item
                break
    if upload is None:
        response = {"code": 21001, "message": "参数错误: 视频文件不存在"}
        _journal("post_mock", "web_add", request={**request, "filename": filename},
                 response=response, ok=False)
        return _SessionResponse(payload=response)
    chunks = [upload["chunks"][part] for part in sorted(upload["chunks"])]
    duration = _duration_hint(chunks, upload.get("name", ""))

    def apply(state):
        bvid, aid, cid = _next_bvid(state)
        archive = {
            "bvid": bvid,
            "aid": aid,
            "cid": cid,
            "title": payload.get("title") or "",
            "desc": payload.get("desc") or "",
            "tag": payload.get("tag") or "",
            "tid": payload.get("tid"),
            "copyright": payload.get("copyright"),
            "source": payload.get("source") or "",
            "duration": duration,
            "cover": payload.get("cover") or "",
            "filename": filename,
            "upload_name": upload.get("name", ""),
            "state": -50,
            "is_only_self": 1,
            "reject_reason": "",
            "state_desc": "",
            "desc_format_id": payload.get("desc_format_id", 0),
            "dynamic": payload.get("dynamic", ""),
            "no_reprint": payload.get("no_reprint", 0),
            "created_at": int(time.time()),
        }
        state.setdefault("archives", {})[bvid] = archive
        state.setdefault("archive_order", []).append(bvid)
        return bvid, aid, cid

    bvid, aid, cid = _STORE.transaction(apply)
    response = {"code": 0, "data": {"bvid": bvid, "aid": aid, "avid": aid}}
    # 故意不回 cid（真实 web add 未必带），让 upload._archive_ids 走 archive/view 补齐。
    _journal(
        "post_mock",
        "web_add",
        request={**request, "filename": filename},
        response={"code": 0, "bvid": bvid, "aid": aid, "duration": duration,
                  "state": -50, "is_only_self": 1},
    )
    return _SessionResponse(payload=response)


def _find_upload(session, upload_id):
    if session is None:
        return None
    return session._uploads.get(upload_id)


def _new_session(cookies):
    return _FakeSession(cookies)


# ---------------------------------------------------------------------------
# install / uninstall
# ---------------------------------------------------------------------------


def install():
    """在 bilirec.post.* 的边界安装替身；重复调用幂等。"""
    global _INSTALLED
    if _INSTALLED:
        return
    import bilirec.post.biliapi as biliapi
    import bilirec.post.feishu as feishu
    import bilirec.post.upload as upload
    import bilirec.post.workflow as workflow

    original_load_cookies = biliapi.load_cookies

    def load_cookies(path):
        cookies = original_load_cookies(path)
        _remember_cookie_hash(cookies)
        return cookies

    biliapi.load_cookies = load_cookies
    biliapi.urlopen = _fake_urlopen
    upload._new_session = _new_session
    feishu.PUBLISH_SCRIPT = SITE_DIR / "fake_feishu.mjs"

    original_run = workflow.run

    def run(info, remark="", log=None, config=None, cancel=None, notify=None,
            lock_held=False, force=False):
        snapshot = dict(info or {})
        _CONTEXT["info"] = snapshot
        if snapshot.get("file"):
            _CONTEXT.setdefault("infos", {})[Path(str(snapshot["file"])).name] = snapshot
        if config is not None:
            _CONTEXT["config"] = dict(config)
        return original_run(
            info, remark=remark, log=log, config=config, cancel=cancel,
            notify=notify, lock_held=lock_held, force=force,
        )

    original_load_config = workflow.load_config

    def load_config(*args, **kwargs):
        config = original_load_config(*args, **kwargs)
        if isinstance(config, dict):
            _CONTEXT["config"] = dict(config)
        return config

    workflow.run = run
    workflow.load_config = load_config
    _INSTALLED = True


def installed():
    return _INSTALLED
