"""手工运维入口：B 站 / 飞书的补操作，一条命令做一件事，不碰流水线状态。

自动链路（`publish.run_publish`）已经跑完录制→转录→分析→封面→投稿→发布；这里只补
人工动作：查状态、改笔记、重发目录评论、传字幕、加合集、换封面、发飞书文档。
约定：
- `<目标>` 可以是 bvid，也可以是录播文件路径（不带 `.flv` 也认）。meta 默认在
  `<目标>.meta.json`；归档进 `archive/YYYY-MM/` 之后按文件名去那里找。
- 写入类命令**默认只打印将做什么**，加 `--apply` 才真调接口；干跑退出码 2。
- 只有显式 `--update-meta` 才写 meta。
- 读类命令加 `--json` 输出机器可读 JSON。

退出码：0 成功 / 无需动作；1 参数或前置条件不满足、接口失败；2 干跑。
"""

import argparse
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import biliapi, feishu, publish, status
from . import config as post_config
from .bcc import srt_to_bcc
from .meta import load_meta, update_meta
from .outline_checks import MAX_TOC_CHARS
from .quill import extract_note_body, markdown_to_quill
from .srt_utils import (
    clip_entries_to_duration,
    find_repetition,
    parse_srt,
    split_long_entries,
)

_META_SUFFIX = ".meta.json"
_COMMENT_MAX_CHARS = 1000


class AdminError(RuntimeError):
    """前置条件不满足 / 参数错，main 翻译成退出码 1。"""


# ---------- 参数与输出 ----------


def _say(args, message):
    """人话输出：`--json` 时走 stderr，stdout 只留一条结果 JSON。"""
    print(message, file=sys.stderr if args.json else sys.stdout)


def _emit(args, payload):
    """`--json` 的机器可读结果；不带 --json 时什么也不打。"""
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))


def _apply(args, action):
    if args.apply:
        return True
    print(
        f"（只读；加 --apply 才{action}）",
        file=sys.stderr if args.json else sys.stdout,
    )
    return False


def _log(args):
    def log(message, level="INFO"):
        _say(args, message)

    return log


# ---------- 配置 / 目标解析 ----------


def _app_config(args):
    """读 bilirec.toml 只为了拿 record_dir / post_config；读不了不阻塞纯远端动作。"""
    path = getattr(args, "config", None)
    if not path:
        return None
    from .. import config as app_config

    try:
        return app_config.load(path)
    except app_config.ConfigError as e:
        raise AdminError(str(e)) from e


def _config(remark=None, args=None):
    path = getattr(args, "post_config", None) or ""
    if not path:
        app_cfg = _app_config(args) if args is not None else None
        path = (app_cfg.post_config if app_cfg is not None else "") or ""
    path = path or str(post_config.CONFIG_PATH)
    if Path(path).exists():
        return post_config.load_config(remark or None, path=path)
    return dict(post_config.DEFAULTS)


def _streamer_of(meta, video):
    meta = meta or {}
    name = meta.get("streamer") or meta.get("remark")
    if name:
        return str(name)
    from .scanner import parse_contract_name

    parsed = parse_contract_name(video) or {}
    return str(parsed.get("remark") or "")


def _cookies(args, remark=None):
    path = args.cookies or _config(remark, args).get("cookies") or ""
    if not path:
        raise AdminError(
            "没有配置 cookies：在 post.conf 里填 cookies，或用 --cookies 指定"
        )
    try:
        return biliapi.load_cookies(path)
    except RuntimeError as e:
        raise AdminError(str(e)) from e


def _record_dir(args):
    if args.record_dir:
        return args.record_dir
    app_cfg = _app_config(args)
    if app_cfg is not None:
        return app_cfg.record_dir
    return status._load_record_dir("")


def _read_meta(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _video_of(meta_path):
    return Path(str(meta_path)[: -len(_META_SUFFIX)])


def _find_meta_by_bvid(record_dir, bvid):
    root = Path(record_dir)
    paths = list(root.glob(f"*{_META_SUFFIX}")) + list(
        root.glob(f"archive/*/*{_META_SUFFIX}")
    )
    for path in sorted(paths):
        meta = _read_meta(path)
        if meta and meta.get("bvid") == bvid:
            return path
    return None


def _find_meta_by_name(record_dir, name):
    """归档后 flv 可能已经删了：按文件名去 archive/YYYY-MM/ 找。"""
    root = Path(record_dir)
    base = name if name.endswith(".flv") else f"{name}.flv"
    candidates = [root / f"{base}{_META_SUFFIX}"]
    candidates += sorted(root.glob(f"archive/*/{base}{_META_SUFFIX}"))
    for path in candidates:
        if path.is_file():
            return path
    return None


def _video_candidates(given, record_dir):
    root = Path(record_dir)
    bases = [given]
    if not given.is_absolute():
        bases.append(root / given)
    out = []
    for base in bases:
        out.append(base)
        if not base.name.endswith(".flv"):
            out.append(Path(f"{base}.flv"))
    return out


def _resolve(raw, record_dir):
    """`<目标>` → (录播路径, bvid, meta)。"""
    if raw.startswith("BV"):
        meta_path = _find_meta_by_bvid(record_dir, raw)
        if meta_path is None:
            raise AdminError(
                f"反查不到这场（{record_dir} 及其 archive/ 里都没有 bvid {raw} 的 meta）"
            )
        return _video_of(meta_path), raw, _read_meta(meta_path) or {}
    given = Path(raw)
    for video in _video_candidates(given, record_dir):
        meta = load_meta(video)
        if meta is not None:
            return video, meta.get("bvid") or "", meta
    meta_path = _find_meta_by_name(record_dir, given.name)
    if meta_path is None:
        raise AdminError(
            f"找不到 meta：{given}{_META_SUFFIX}（{record_dir}/archive/ 里也没有）"
        )
    meta = _read_meta(meta_path) or {}
    return _video_of(meta_path), meta.get("bvid") or "", meta


def _artifact(video, suffix, record_dir):
    """产物跟随 flv，可能和 meta 不在同一个目录（产物在根目录、meta 已归档）。"""
    beside = Path(f"{video}{suffix}")
    if beside.is_file():
        return beside
    root = Path(record_dir)
    candidates = [root / f"{video.name}{suffix}"]
    candidates += sorted(root.glob(f"archive/*/{video.name}{suffix}"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return beside


def _need_bvid(bvid):
    if not bvid:
        raise AdminError("meta 里没有 bvid（这一场还没上传？）")
    return bvid


def _archive(bvid, cookies):
    data = biliapi.get_archive_info(bvid, cookies).get("data") or {}
    return data, data.get("archive") or {}, data.get("videos") or []


def _need_avid(meta, data, bvid):
    aid = meta.get("avid") or (data.get("archive") or {}).get("aid")
    if not aid:
        raise AdminError(f"拿不到 avid：{bvid}")
    return aid


def _need_cid(meta, videos):
    cid = meta.get("cid") or (videos[0].get("cid") if videos else None)
    if not cid:
        raise AdminError("拿不到 cid（稿件还没转码完？）")
    return cid


# ---------- status ----------


def cmd_status(args):
    argv = list(args.paths)
    if args.record_dir:
        argv += ["--record-dir", args.record_dir]
    if args.json:
        argv.append("--json")
    return status.main(argv)


# ---------- video ----------


def cmd_video_info(args):
    video, bvid, meta = _resolve(args.target, _record_dir(args))
    cookies = _cookies(args, _streamer_of(meta, video))
    info = biliapi.get_archive_info(_need_bvid(bvid), cookies)
    if args.json:
        print(
            json.dumps(
                {"video": str(video), "archive": info, "meta": meta},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    archive = (info.get("data") or {}).get("archive") or {}
    print(f"{archive.get('title') or '(无标题)'}  {bvid}")
    print(
        f"state={archive.get('state')}（{archive.get('state_desc') or '?'}）  时长 {archive.get('duration')}s"
    )
    if archive.get("reject_reason"):
        print(f"拒因：{archive['reject_reason']}")
    print(
        f"meta：stage={meta.get('stage')}  note_id={meta.get('note_id') or '-'}"
        f"  toc_rpid={meta.get('toc_rpid') or '-'}"
    )
    if meta.get("note_fallback_url"):
        rpid = meta.get("note_fallback_comment_rpid") or "-"
        print(f"飞书文档：{meta['note_fallback_url']}（评论 rpid {rpid}）")
    return 0


# ---------- note ----------


def cmd_note_info(args):
    _video, bvid, meta = _resolve(args.target, _record_dir(args))
    cookies = _cookies(args, _streamer_of(meta, _video))
    avid = _need_avid(meta, _archive(_need_bvid(bvid), cookies)[0], bvid)
    note_id = meta.get("note_id")
    if args.json:
        resp = (
            biliapi.get_note_info(avid, note_id, cookies)
            if note_id
            else biliapi.get_note_list(avid, cookies)
        )
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0
    if not note_id:
        print("meta 里没有 note_id，空间里的笔记：")
        return cmd_note_list(args)
    data = biliapi.get_note_info(avid, note_id, cookies).get("data") or {}
    print(f"note_id {note_id}  pub_status={data.get('pub_status')}")
    if data.get("pub_reason"):
        print(f"拒因：{data['pub_reason']}")
    print(f"标题：{data.get('title')}  摘要：{data.get('summary')}")
    return 0


def cmd_note_list(args):
    _video, bvid, meta = _resolve(args.target, _record_dir(args))
    cookies = _cookies(args, _streamer_of(meta, _video))
    avid = _need_avid(meta, _archive(_need_bvid(bvid), cookies)[0], bvid)
    resp = biliapi.get_note_list(avid, cookies)
    if args.json:
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0
    # 接口只给 id 列表，标题与状态得逐篇查（笔记数量是个位数）
    for note_id in (resp.get("data") or {}).get("noteIds") or []:
        data = biliapi.get_note_info(avid, note_id, cookies).get("data") or {}
        print(f"{note_id}  pub_status={data.get('pub_status')}  {data.get('title')}")
    return 0


def cmd_note_publish(args):
    record_dir = _record_dir(args)
    video, bvid, meta = _resolve(args.target, record_dir)
    md_path = (
        Path(meta["analysis_md_path"])
        if meta.get("analysis_md_path")
        else _artifact(video, ".analysis.md", record_dir)
    )
    if not md_path.is_file():
        raise AdminError(f"没有分析产物：{md_path}")
    if meta.get("note_id") and not args.force:
        raise AdminError(
            f"meta 已有 note_id {meta['note_id']}：流水线契约是永不自重发"
            "（会重新审核、耗配额），要另建加 --force"
        )
    cookies = _cookies(args, _streamer_of(meta, video))
    data, archive, _ = _archive(_need_bvid(bvid), cookies)
    title = args.title or archive.get("title")
    if not title:
        raise AdminError("拿不到投稿标题（稿件不可见？），用 --title 指定")
    outline = meta.get("outline") or []
    summary = (
        args.summary
        if args.summary is not None
        else (f"{len(outline)} 个话题深度梳理" if outline else "")
    )
    md = publish._fit_note_body(md_path.read_text(encoding="utf-8"))
    delta = markdown_to_quill(extract_note_body(md))
    _say(args, f"标题：{title}")
    _say(args, f"摘要：{summary or '(空)'}")
    card = "" if args.no_card else "，B 站会发笔记卡片评论"
    _say(args, f"正文：{len(md)} 字（上限 20000）{card}")
    if not _apply(args, "发布（会过审、并可能消耗当日专栏配额）"):
        return 2
    resp = biliapi.note_add(
        _need_avid(meta, data, bvid),
        title,
        summary,
        delta,
        cookies,
        auto_comment=0 if args.no_card else 1,
        publish=1,
    )
    code = resp.get("code")
    note_id = (resp.get("data") or {}).get("note_id")
    _say(args, f"code={code} {resp.get('message') or ''}")
    if code != 0 or not note_id:
        _emit(args, {"code": code, "note_id": None, "title": title})
        return 1
    _say(args, f"note_id {note_id}（发布要过审，用 note info 复查）")
    if args.update_meta:
        update_meta(video, note_id=note_id)
        _say(args, f"已写回 {video}{_META_SUFFIX}")
    _emit(args, {"code": code, "note_id": note_id, "title": title})
    return 0


def cmd_note_delete(args):
    video, bvid, meta = _resolve(args.target, _record_dir(args))
    cookies = _cookies(args, _streamer_of(meta, video))
    avid = _need_avid(meta, _archive(_need_bvid(bvid), cookies)[0], bvid)
    data = biliapi.get_note_info(avid, args.note_id, cookies).get("data") or {}
    _say(
        args,
        f"要删的笔记：{args.note_id}  pub_status={data.get('pub_status')}  {data.get('title')}",
    )
    if not _apply(args, "删除（不可恢复）"):
        return 2
    resp = biliapi.note_del(args.note_id, cookies)
    code = resp.get("code")
    _say(args, f"code={code} {resp.get('message') or ''}")
    cleared = False
    if code == 0 and args.update_meta and str(meta.get("note_id")) == str(args.note_id):
        # 删的是流程自己的那篇：留着 note_id 会让下一轮查到 79503，把「没笔记」
        # 当成「查询抖动」。清掉后重跑会新建。
        update_meta(video, note_id=None, note_pub_status=None, note_pub_reason=None)
        cleared = True
        _say(args, f"已清空 {video}{_META_SUFFIX} 里的 note_id / note_pub_status")
    _emit(args, {"code": code, "note_id": args.note_id, "cleared_meta": cleared})
    return 0 if code == 0 else 1


# ---------- reply ----------


def cmd_reply_list(args):
    video, bvid, meta = _resolve(args.target, _record_dir(args))
    cookies = _cookies(args, _streamer_of(meta, video))
    avid = _need_avid(meta, _archive(_need_bvid(bvid), cookies)[0], bvid)
    hot = biliapi.list_replies(avid, cookies).get("data") or {}
    pinned = {c.get("rpid") for c in hot.get("top_replies") or []}
    toc = publish._toc_text(video, meta).strip()
    own_url = meta.get("note_fallback_url") or ""
    own_rpid = meta.get("note_fallback_comment_rpid")
    rows = []
    for comment in biliapi.list_all_replies(avid, cookies):
        message = ((comment.get("content") or {}).get("message") or "").strip()
        tags = []
        if comment.get("rpid") in pinned:
            tags.append("置顶")
        if toc and message == toc:
            tags.append("目录")
        if (own_rpid is not None and str(comment.get("rpid")) == str(own_rpid)) or (
            own_url and message == own_url
        ):
            tags.append("飞书链接")
        rows.append(
            {
                "rpid": comment.get("rpid"),
                "author": (comment.get("member") or {}).get("uname"),
                "tags": tags,
                "message": message,
            }
        )
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for row in rows:
        tag = f"[{'/'.join(row['tags'])}] " if row["tags"] else ""
        text = row["message"].replace("\n", " / ")
        print(f"{row['rpid']}  {row['author']}  {tag}{text[:60]}")
    return 0


def cmd_reply_add(args):
    _video, bvid, meta = _resolve(args.target, _record_dir(args))
    cookies = _cookies(args, _streamer_of(meta, _video))
    avid = _need_avid(meta, _archive(_need_bvid(bvid), cookies)[0], bvid)
    if args.file:
        text = (
            sys.stdin.read()
            if args.file == "-"
            else Path(args.file).read_text(encoding="utf-8")
        )
    else:
        text = args.text or ""
    text = text.strip()
    if not text:
        raise AdminError("空的评论内容（--text 或 --file）")
    if len(text) > _COMMENT_MAX_CHARS:
        raise AdminError(f"评论 {len(text)} 字，超过 B 站上限 {_COMMENT_MAX_CHARS}")
    _say(args, f"将发（{len(text)} 字）：{text[:80]}{'…' if len(text) > 80 else ''}")
    if not _apply(args, "发评论"):
        return 2
    resp = biliapi.reply_add(avid, text, cookies)
    code = resp.get("code")
    rpid = (resp.get("data") or {}).get("rpid")
    _say(args, f"code={code} rpid={rpid}")
    if code != 0 or not rpid:
        _emit(args, {"code": code, "rpid": None, "pinned": False})
        return 1
    pinned = False
    if args.pin:
        top = biliapi.reply_top(avid, rpid, cookies)
        pinned = top.get("code") == 0
        hint = "" if pinned else "（-404 多为评论还没生效，过几秒再 top 一次）"
        _say(
            args,
            f"置顶：code={top.get('code')}{hint}；置顶位原本归目录评论，抢了要自己确认",
        )
    _emit(args, {"code": code, "rpid": rpid, "pinned": pinned})
    return 0


def cmd_reply_del(args):
    video, bvid, meta = _resolve(args.target, _record_dir(args))
    cookies = _cookies(args, _streamer_of(meta, video))
    avid = _need_avid(meta, _archive(_need_bvid(bvid), cookies)[0], bvid)
    if not _apply(args, "删评论（不可恢复）"):
        return 2
    resp = biliapi.reply_del(avid, args.rpid, cookies)
    code = resp.get("code")
    _say(args, f"code={code} {resp.get('message') or ''}")
    cleared = []
    if code == 0 and args.update_meta:
        # 只清指向这条评论的指针：删的是别人的评论时 meta 不动。
        if str(meta.get("toc_rpid")) == str(args.rpid):
            update_meta(video, toc_rpid=None, toc_hash=None)
            cleared.append("toc_rpid")
        if str(meta.get("note_fallback_comment_rpid")) == str(args.rpid):
            update_meta(video, note_fallback_comment_rpid=None)
            cleared.append("note_fallback_comment_rpid")
        if cleared:
            _say(args, f"已清空 {video}{_META_SUFFIX} 里的 {' / '.join(cleared)}")
    _emit(args, {"code": code, "rpid": args.rpid, "cleared_meta": cleared})
    return 0 if code == 0 else 1


def cmd_reply_top(args):
    _video, bvid, meta = _resolve(args.target, _record_dir(args))
    cookies = _cookies(args, _streamer_of(meta, _video))
    avid = _need_avid(meta, _archive(_need_bvid(bvid), cookies)[0], bvid)
    if not _apply(args, "取消置顶" if args.off else "置顶"):
        return 2
    resp = biliapi.reply_top(avid, args.rpid, cookies, action=0 if args.off else 1)
    code = resp.get("code")
    _say(args, f"code={code} {resp.get('message') or ''}")
    _emit(args, {"code": code, "rpid": args.rpid, "pinned": not args.off})
    return 0 if code == 0 else 1


def cmd_reply_fallback(args):
    """把笔记兜底的飞书链接补发到评论区。"""
    video, bvid, meta = _resolve(args.target, _record_dir(args))
    url = (args.url or meta.get("note_fallback_url") or "").strip()
    if not url:
        raise AdminError("没有飞书链接：传 --url，或先让笔记兜底写过 meta.note_fallback_url")
    if meta.get("note_fallback_comment_rpid") and not args.force:
        _say(args, f"评论区已有兜底链接（rpid {meta['note_fallback_comment_rpid']}），"
                   f"要重发加 --force")
        _emit(args, {"skipped": "already", "rpid": meta.get("note_fallback_comment_rpid")})
        return 0
    cookies = _cookies(args, _streamer_of(meta, video))
    avid = _need_avid(meta, _archive(_need_bvid(bvid), cookies)[0], bvid)
    text = f"全文见飞书文档：{url}"[:_COMMENT_MAX_CHARS]
    _say(args, f"将发兜底链接：{text}")
    if not _apply(args, "发兜底评论"):
        return 2
    resp = biliapi.reply_add(avid, text, cookies)
    code = resp.get("code")
    rpid = (resp.get("data") or {}).get("rpid")
    _say(args, f"code={code} rpid={rpid}")
    if code == 0 and rpid and args.update_meta:
        update_meta(video, note_fallback_url=url, note_fallback_comment_rpid=rpid)
        _say(args, f"已写回 {video}{_META_SUFFIX}")
    _emit(args, {"code": code, "rpid": rpid})
    return 0 if code == 0 and rpid else 1


# ---------- toc ----------


def cmd_toc_post(args):
    video, bvid, meta = _resolve(args.target, _record_dir(args))
    if args.file:
        path = Path(args.file)
        if not path.is_file():
            raise AdminError(f"--file 指向的文件不存在：{path}")
        toc = path.read_text(encoding="utf-8").rstrip("\n")
    else:
        toc = publish._toc_text(video, meta)
    if not toc.strip():
        raise AdminError("没有目录内容（toc.txt 不存在，meta 也没有 outline）")
    if len(toc) > MAX_TOC_CHARS:
        raise AdminError(f"目录 {len(toc)} 字，超过 B 站评论上限 {MAX_TOC_CHARS}")
    toc_hash = hashlib.md5(toc.encode("utf-8")).hexdigest()
    old = meta.get("toc_rpid")
    if old is not None and meta.get("toc_hash") == toc_hash:
        _say(args, f"目录评论已在（rpid {old}），内容没变，无需重发")
        _emit(
            args,
            {
                "code": 0,
                "rpid": old,
                "pinned": None,
                "replaced_rpid": None,
                "already": True,
            },
        )
        return 0
    cookies = _cookies(args, _streamer_of(meta, video))
    data, _, _ = _archive(_need_bvid(bvid), cookies)
    avid = _need_avid(meta, data, bvid)
    pin = "" if args.no_pin else "，置顶"
    _say(args, f"目录 {len(toc)} 字，{toc.count(chr(10)) + 1} 行{pin}")
    if old:
        state = "重发前先删" if args.replace else "不动，加 --replace 才删"
        _say(args, f"旧目录评论：rpid {old}（{state}）")
    if not _apply(args, "发目录评论"):
        return 2
    replaced = None
    if args.replace and old:
        resp = biliapi.reply_del(avid, old, cookies)
        _say(args, f"删除旧目录评论：code={resp.get('code')}")
        if resp.get("code") == 0:
            replaced = old
    resp = biliapi.reply_add(avid, toc, cookies)
    rpid = (resp.get("data") or {}).get("rpid")
    if resp.get("code") != 0 or not rpid:
        print(
            f"目录评论失败：{resp.get('code')} {resp.get('message')}", file=sys.stderr
        )
        _emit(
            args,
            {
                "code": resp.get("code"),
                "rpid": None,
                "pinned": False,
                "replaced_rpid": replaced,
            },
        )
        return 1
    _say(args, f"已发：rpid {rpid}")
    pinned = False
    if not args.no_pin:
        pinned = publish._pin_toc(avid, rpid, cookies, _log(args))
        if pinned:
            _say(args, "已置顶")
    if args.update_meta:
        update_meta(video, toc_rpid=rpid, toc_hash=toc_hash)
        _say(args, f"已写回 {video}{_META_SUFFIX}")
    _emit(
        args,
        {
            "code": 0,
            "rpid": rpid,
            "pinned": pinned,
            "replaced_rpid": replaced,
            "already": False,
        },
    )
    if not args.no_pin and not pinned:
        print("目录评论已发但没置顶，需人工置顶（reply top）", file=sys.stderr)
        return 1
    return 0


# ---------- subtitle ----------


def cmd_subtitle_upload(args):
    record_dir = _record_dir(args)
    video, bvid, meta = _resolve(args.target, record_dir)
    path = Path(args.file) if args.file else _artifact(video, ".srt", record_dir)
    if not path.is_file():
        raise AdminError(f"没有字幕文件：{path}")
    cookies = _cookies(args, _streamer_of(meta, video))
    _data, archive, videos = _archive(_need_bvid(bvid), cookies)
    cid = _need_cid(meta, videos)
    caps = []
    for value in (archive.get("duration"), meta.get("duration_sec")):
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            caps.append(seconds)
    entries = clip_entries_to_duration(parse_srt(path), min(caps) if caps else None)
    entries = split_long_entries(entries, 15)
    bad = find_repetition(entries)
    if bad is not None:
        idx, sample = bad
        raise AdminError(
            f"字幕疑似 ASR 重复循环（第 {idx} 条）：{sample[:60]}，跳过上传"
        )
    if not entries:
        # 空字幕/全被裁掉的 SRT 不能提交：subtitle_save 空 body 会成功，还会把
        # subtitle_submitted 写成 True，之后附件流程以为字幕已传。
        raise AdminError("字幕为空（没有落在视频时长内的有效条目），跳过上传")
    _say(
        args,
        f"字幕：{path.name}  {len(entries)} 条  cid={cid}  avid={meta.get('avid') or '-'}",
    )
    if not _apply(args, "上传字幕"):
        return 2
    resp = biliapi.subtitle_save(
        bvid, cid, json.dumps(srt_to_bcc(entries), ensure_ascii=False), cookies
    )
    code = resp.get("code")
    _say(args, f"code={code} {resp.get('message') or ''}")
    if code == 79014:
        print("79014：字幕超限（时长/条数），看 data[] 里的真实原因", file=sys.stderr)
    if args.update_meta:
        update_meta(video, subtitle_submitted=code == 0)
    _emit(args, {"code": code, "entries": len(entries), "cid": cid})
    return 0 if code == 0 else 1


# ---------- season ----------


def cmd_season_list(args):
    cookies = _cookies(args)
    resp = biliapi.list_seasons(cookies)
    if args.json:
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0
    for entry in (resp.get("data") or {}).get("seasons") or []:
        season = entry.get("season") or {}
        print(f"合集 {season.get('id')}  {season.get('title')}")
        for section in (entry.get("sections") or {}).get("sections") or []:
            sid, stitle, count = (
                section.get("id"),
                section.get("title"),
                section.get("epCount"),
            )
            print(f"  小节 {sid}  {stitle}  {count} 集")
    return 0


def cmd_season_add(args):
    _video, bvid, meta = _resolve(args.target, _record_dir(args))
    cookies = _cookies(args, _streamer_of(meta, _video))
    _data, archive, videos = _archive(_need_bvid(bvid), cookies)
    aid = meta.get("avid") or archive.get("aid")
    cid = _need_cid(meta, videos)
    if not aid:
        raise AdminError("拿不到 aid（稿件还没转码完？）")
    title = archive.get("title") or ""
    _say(args, f"加入小节 {args.section_id}：{title}（aid {aid} cid {cid}）")
    if not _apply(args, "加入合集"):
        return 2
    resp = biliapi.add_episode_to_season(args.section_id, aid, cid, title, cookies)
    code = resp.get("code")
    _say(args, f"code={code} {resp.get('message') or ''}")
    _emit(args, {"code": code, "section_id": args.section_id})
    return 0 if code in (0, 20080) else 1


# ---------- cover ----------


def cmd_cover_set(args):
    _video, bvid, _meta = _resolve(args.target, _record_dir(args))
    image = Path(args.image)
    if not image.is_file():
        raise AdminError(f"没有这张图：{image}")
    cookies = _cookies(args, _streamer_of(_meta, _video))
    _data, archive, videos = _archive(_need_bvid(bvid), cookies)
    if not archive or not videos:
        raise AdminError("稿件信息字段缺失，放弃")
    _say(
        args,
        f"换封面：{archive.get('title')}（编辑已公开稿件会触发重新审核，标题与简介也一并重交）",
    )
    if not _apply(args, "换封面"):
        return 2
    temp_path = None
    try:
        if image.suffix.lower() not in (".jpg", ".jpeg"):
            from PIL import Image

            fd, name = tempfile.mkstemp(suffix=".jpg")
            os.close(fd)
            temp_path = Path(name)
            try:
                with Image.open(image) as im:
                    im.convert("RGB").save(temp_path, "JPEG", quality=92)
            except (OSError, ValueError) as e:
                raise AdminError(
                    f"图片无法识别或转换失败：{image}（{type(e).__name__}: {e}）"
                ) from e
            _say(args, f"已转成 JPEG：{temp_path}")
            image = temp_path
        up = biliapi.cover_up(image, cookies)
        url = (up.get("data") or {}).get("url")
        if not url:
            print(
                f"封面上传失败：{up.get('code')} {up.get('message')}", file=sys.stderr
            )
            _emit(args, {"code": up.get("code"), "cover_url": None})
            return 1
        # 简介优先用稿件级字段：biliapi.edit_video_info 在字段缺失时会 print 到
        # stdout（--json 时会把结果 JSON 冲掉），调用处把它的输出改道 stderr。
        desc = archive.get("desc") or videos[0].get("desc") or ""
        with contextlib.redirect_stdout(sys.stderr):
            resp = biliapi.edit_video_info(
                bvid, archive.get("title"), desc, cookies, cover=url
            )
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    code = (resp or {}).get("code")
    _say(args, f"编辑稿件：code={code}  新封面 {url}")
    _emit(args, {"code": code, "cover_url": url})
    return 0 if code == 0 else 1


# ---------- feishu ----------


def cmd_feishu_list(args):
    node = shutil.which("node")
    if node is None:
        raise AdminError("PATH 里没有 node，无法调用 feishu-publish.mjs")
    script = feishu.PUBLISH_SCRIPT
    if not script.is_file():
        raise AdminError(f"找不到发布脚本：{script}")
    return subprocess.call([node, str(script), "--list"])


def cmd_feishu_publish(args):
    """把一个 markdown 文件发成飞书文档。只做这一件事：不碰 B 站、不写 meta。

    stdout 只打印文档链接（人话都走 stderr），方便和 reply add 组合：
    `url=$(python -m bilirec.post.admin feishu publish ... --apply)`。
    """
    md = Path(args.file)
    if not md.is_file():
        raise AdminError(f"没有这个文件：{md}")
    text = md.read_text(encoding="utf-8", errors="replace")
    # 这个子命令的 stdout 契约是「只有链接/JSON」，方便 url=$(... --apply)；
    # 进度和人话一律 stderr（包括 --json 之外的情况）。
    print(f"文件：{md}", file=sys.stderr)
    print(f"正文：{len(text)} 字", file=sys.stderr)
    print(f"标题：{args.title or '(脚本默认)'}", file=sys.stderr)
    print(f"剥头部：{'是' if args.trim_header else '否'}", file=sys.stderr)
    if not args.apply:
        print("（只读；加 --apply 才发布到飞书）", file=sys.stderr)
        return 2
    result = feishu.publish_markdown(md, title=args.title, trim_header=args.trim_header)
    if result.warning:
        print(result.warning, file=sys.stderr)
    if result.public is False:
        print("文档没设成公开链接，外人点开无权访问：去飞书分享设置里打开外部分享",
              file=sys.stderr)
    if not result.ok:
        print(f"发布失败：{result.error}", file=sys.stderr)
        return 1
    if args.json:
        _emit(
            args,
            {"url": result.url, "public": result.public, "warning": result.warning},
        )
    else:
        print(result.url)
    return 0


# ---------- 命令行 ----------


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m bilirec.post.admin",
        description="B 站 / 飞书手工运维（写入默认干跑，加 --apply 才执行）",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--cookies", default=None, help="cookies.json 路径，覆盖配置")
    common.add_argument(
        "--record-dir", default="", help="录播目录，默认读 bilirec.toml"
    )
    common.add_argument("--config", default=None,
                        help="bilirec.toml 路径，用来取 record_dir/post_config")
    common.add_argument("--post-config", default=None,
                        help="post.conf 路径，覆盖 bilirec.toml 与默认配置")
    common.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("status", help="场次处理状态")
    p.add_argument("paths", nargs="*", help="只看指定录播文件（默认扫 record_dir）")
    p.add_argument("--record-dir", default="", help="录播目录，默认读 bilirec.toml")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_status)

    def leaf(parent, name, func, help_text, *, target=False):
        node = parent.add_parser(name, help=help_text, parents=[common])
        if target:
            node.add_argument("target", help="bvid 或录播文件路径")
        node.set_defaults(func=func)
        return node

    p = sub.add_parser("video", help="稿件信息")
    sp = p.add_subparsers(dest="sub", required=True)
    leaf(sp, "info", cmd_video_info, "状态/时长/拒因 + 本场 meta", target=True)

    p = sub.add_parser("note", help="B 站笔记")
    sp = p.add_subparsers(dest="sub", required=True)
    leaf(sp, "info", cmd_note_info, "pub_status/拒因", target=True)
    leaf(sp, "list", cmd_note_list, "空间里的笔记", target=True)
    node = leaf(
        sp,
        "publish",
        cmd_note_publish,
        "从 analysis.md 新建并发布（耗配额、要过审）",
        target=True,
    )
    node.add_argument("--title", default=None)
    node.add_argument("--summary", default=None)
    node.add_argument("--no-card", action="store_true", help="不生成卡片评论")
    node.add_argument("--force", action="store_true", help="meta 已有 note_id 也另建")
    node.add_argument("--update-meta", action="store_true")
    node.add_argument("--apply", action="store_true")
    node = leaf(sp, "delete", cmd_note_delete, "删除笔记（不可恢复）", target=True)
    node.add_argument("note_id")
    node.add_argument(
        "--update-meta", action="store_true", help="删的是 meta.note_id 时清空该字段"
    )
    node.add_argument("--apply", action="store_true")

    p = sub.add_parser("reply", help="视频评论")
    sp = p.add_subparsers(dest="sub", required=True)
    leaf(sp, "list", cmd_reply_list, "全部评论（标出置顶/目录/飞书链接）", target=True)
    node = leaf(sp, "add", cmd_reply_add, "发评论", target=True)
    node.add_argument("--text", default=None)
    node.add_argument("--file", default=None, help="从文件读，- 为 stdin")
    node.add_argument("--pin", action="store_true")
    node.add_argument("--apply", action="store_true")
    node = leaf(sp, "del", cmd_reply_del, "删评论（不可恢复）", target=True)
    node.add_argument("rpid")
    node.add_argument(
        "--update-meta",
        action="store_true",
        help="删的评论是目录/飞书链接时清空对应 meta 指针",
    )
    node.add_argument("--apply", action="store_true")
    node = leaf(sp, "top", cmd_reply_top, "置顶/取消置顶", target=True)
    node.add_argument("rpid")
    node.add_argument("--off", action="store_true")
    node.add_argument("--apply", action="store_true")
    node = leaf(sp, "fallback", cmd_reply_fallback,
                "把飞书兜底链接补发到评论区", target=True)
    node.add_argument("--url", default=None, help="飞书链接，默认取 meta.note_fallback_url")
    node.add_argument("--force", action="store_true", help="已有兜底评论也重发")
    node.add_argument("--update-meta", action="store_true")
    node.add_argument("--apply", action="store_true")

    p = sub.add_parser("toc", help="置顶目录评论")
    sp = p.add_subparsers(dest="sub", required=True)
    node = leaf(sp, "post", cmd_toc_post, "按 toc.txt 发并置顶", target=True)
    node.add_argument("--file", default=None)
    node.add_argument(
        "--replace", action="store_true", help="删掉 meta.toc_rpid 指向的旧评论"
    )
    node.add_argument("--no-pin", action="store_true")
    node.add_argument("--update-meta", action="store_true")
    node.add_argument("--apply", action="store_true")

    p = sub.add_parser("subtitle", help="字幕")
    sp = p.add_subparsers(dest="sub", required=True)
    node = leaf(sp, "upload", cmd_subtitle_upload, "按 srt 上传字幕", target=True)
    node.add_argument("--file", default=None)
    node.add_argument("--update-meta", action="store_true")
    node.add_argument("--apply", action="store_true")

    p = sub.add_parser("season", help="B 站合集")
    sp = p.add_subparsers(dest="sub", required=True)
    leaf(sp, "list", cmd_season_list, "合集与小节 id")
    node = leaf(sp, "add", cmd_season_add, "把稿件加进小节", target=True)
    node.add_argument("--section-id", type=int, required=True)
    node.add_argument("--apply", action="store_true")

    p = sub.add_parser("cover", help="稿件封面")
    sp = p.add_subparsers(dest="sub", required=True)
    node = leaf(sp, "set", cmd_cover_set, "换封面（会触发重新审核）", target=True)
    node.add_argument("image")
    node.add_argument("--apply", action="store_true")

    p = sub.add_parser("feishu", help="飞书文档")
    sp = p.add_subparsers(dest="sub", required=True)
    leaf(sp, "list", cmd_feishu_list, "应用建过的文档（标题 + 时间）")
    node = leaf(
        sp,
        "publish",
        cmd_feishu_publish,
        "把 markdown 发成飞书文档（stdout 只打印链接）",
    )
    node.add_argument("file", help="要发的 markdown 文件（显式指定，不按视频猜）")
    node.add_argument("--title", default=None, help="文档标题（默认用脚本的）")
    node.add_argument(
        "--trim-header",
        action="store_true",
        help="剥掉 analysis.md 开头的标题/时间/直播间",
    )
    node.add_argument("--apply", action="store_true")
    return parser


def main(argv=None):
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as e:
        # argparse 参数错默认退 2；本命令的 2 专门留给干跑。
        return 0 if e.code in (0, None) else 1
    try:
        return args.func(args)
    except AdminError as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
