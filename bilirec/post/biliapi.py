import base64
import json
import random
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .. import wbi

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

# GET 可以安全重试；POST 默认保持原来的 2 次，创建类接口另行降到 1 次。
GET_RETRY_ATTEMPTS = 3
RETRY_ATTEMPTS = 2
RETRY_DELAY = 2
TIMEOUT = 15


def _is_retryable(e):
    # P1-5: 只对 HTTP 服务端(5xx)/限流(429)错误重试。JSONDecodeError/KeyError
    # 等确定性错误重试只会掩盖根因、浪费时间。
    if isinstance(e, HTTPError):
        return e.code >= 500 or e.code == 429
    return isinstance(e, (OSError, TimeoutError))


def _with_retry(send, attempts):
    for i in range(attempts):
        try:
            return send()
        except Exception as e:
            if i < attempts - 1 and _is_retryable(e):
                time.sleep(RETRY_DELAY * (2 ** i))
                continue
            raise


def load_cookies(cookies_path):
    try:
        data = json.loads(Path(cookies_path).read_text(encoding="utf-8"))
        cookies = {c["name"]: c["value"] for c in data["cookie_info"]["cookies"]}
    except (KeyError, json.JSONDecodeError, FileNotFoundError) as e:
        raise RuntimeError(f"cookies 文件格式错误 ({cookies_path}): {e}") from e
    missing = [k for k in ("SESSDATA", "bili_jct") if k not in cookies]
    if missing:
        # P1-5: 缺 key 立即报错，不推迟到首次请求才 KeyError（难定位）
        raise RuntimeError(f"cookies 文件缺少必需的 cookie: {', '.join(missing)} ({cookies_path})")
    return cookies


def _build_request(url, cookies, method="GET"):
    req = Request(url, method=method)
    req.add_header("Cookie", f"SESSDATA={cookies['SESSDATA']}")
    req.add_header("User-Agent", UA)
    return req


def _post_api(url, data, cookies, attempts=RETRY_ATTEMPTS, headers=None):
    body = urlencode(data).encode("utf-8")

    def send():
        req = _build_request(url, cookies, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        with urlopen(req, data=body, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))

    return _with_retry(send, attempts)


def _get_api(url, cookies, attempts=GET_RETRY_ATTEMPTS):
    def send():
        req = _build_request(url, cookies)
        with urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))

    return _with_retry(send, attempts)


def note_add(avid, title, summary, content_delta, cookies, note_id=None, auto_comment=1, publish=1):
    """保存/更新笔记。

    publish=0 仅更新草稿(不消耗"专栏"配额,不发评论);publish=1 公开发布
    (消耗 1 篇专栏配额,首次发布成功后 B 站自动发"我发布了一篇笔记"评论)。
    带 note_id 时为原地更新,不删原笔记(避免反复删建耗尽每日专栏配额)。
    """
    url = "https://api.bilibili.com/x/note/add"
    data = {
        "oid": avid,
        "oid_type": 0,
        "title": title,
        "summary": summary,
        "content": json.dumps(content_delta, ensure_ascii=False),
        "csrf": cookies["bili_jct"],
        "from": "save",
        "cls": 1,
        "publish": publish,
        "auto_comment": auto_comment,
    }
    if note_id:
        data["note_id"] = note_id
        return _post_api(url, data, cookies)
    # 新建笔记没有幂等键，重试会多出一篇重复笔记。
    return _post_api(url, data, cookies, attempts=1)


def get_note_info(avid, note_id, cookies):
    """查询笔记详情,含 pub_status(1未公开 2已公开 6被限流)与 pub_reason。"""
    url = f"https://api.bilibili.com/x/note/info?oid={avid}&oid_type=0&note_id={note_id}"
    return _get_api(url, cookies)


def get_note_list(avid, cookies):
    url = f"https://api.bilibili.com/x/note/list/archive?oid={avid}&oid_type=0"
    return _get_api(url, cookies)


def note_del(note_id, cookies):
    url = "https://api.bilibili.com/x/note/del"
    data = {"note_id": note_id, "csrf": cookies["bili_jct"]}
    return _post_api(url, data, cookies)


def reply_add(oid, message, cookies, pictures=None):
    """发表视频评论，返回含 rpid 的响应。pictures 为 [{img_src, img_width, img_height}] 列表。"""
    url = "https://api.bilibili.com/x/v2/reply/add"
    data = {"oid": oid, "type": 1, "message": message, "csrf": cookies["bili_jct"]}
    if pictures:
        data["pictures"] = json.dumps(pictures, ensure_ascii=False)
    # 新建评论没有幂等键，重试会发出两条一模一样的评论。
    return _post_api(url, data, cookies, attempts=1)


def reply_top(oid, rpid, cookies, action=1):
    """置顶(action=1)/取消置顶(action=0)一条评论。需带 root=rpid。"""
    url = "https://api.bilibili.com/x/v2/reply/top"
    data = {
        "oid": oid,
        "type": 1,
        "rpid": rpid,
        "root": rpid,
        "action": action,
        "csrf": cookies["bili_jct"],
    }
    return _post_api(url, data, cookies)


def reply_del(oid, rpid, cookies):
    url = "https://api.bilibili.com/x/v2/reply/del"
    data = {"oid": oid, "type": 1, "rpid": rpid, "csrf": cookies["bili_jct"]}
    return _post_api(url, data, cookies)


def list_replies(oid, cookies):
    """视频评论主列表(replies + top_replies)。"""
    return _wbi_get("/x/v2/reply/wbi/main",
                    {"oid": oid, "type": 1, "mode": 3, "plat": 1,
                     "web_location": 1315875}, cookies)


def list_all_replies(oid, cookies, max_pages=10):
    """按时间翻页取视频的全部顶层评论（含置顶，去重）。

    `list_replies` 只给首页热评，判「某条评论还在不在」不够用：被删的评论不会留在列表里，
    而人工补发过的评论又不会进 meta，只能整页翻一遍找。
    """
    seen, out, nxt = set(), [], ""
    total = None
    for _ in range(max_pages):
        # 老接口 `x/v2/reply/main` 已弃用，现行是 wbi 签名版 + pagination_str 翻页；
        # 旧实现靠 next 参数翻页会静默只拿到一页，评论存在性判定就不可靠了。
        params = {"oid": oid, "type": 1, "mode": 2, "plat": 1,
                  "web_location": 1315875,
                  "pagination_str": json.dumps({"offset": nxt})}
        data = _wbi_get("/x/v2/reply/wbi/main", params, cookies).get("data") or {}
        for c in list(data.get("top_replies") or []) + list(data.get("replies") or []):
            rpid = c.get("rpid")
            if rpid and rpid not in seen:
                seen.add(rpid)
                out.append(c)
        cursor = data.get("cursor") or {}
        total = cursor.get("all_count") or total
        pagination = cursor.get("pagination_reply") or {}
        nxt = pagination.get("next_offset") or ""
        if cursor.get("is_end") or nxt in (None, ""):
            break
    # `all_count` 把子回复算在内，`replies`/`top_replies` 只有顶层评论。拿顶层数直接
    # 和总评论数比会把「顶层 + 子回复」完整取回误报成漏翻（2026-12-17 实测 9 + 3 = 12
    # 却打印「共 12 条，只翻到 9 条」）；按 rcount 把子回复计数加回来再判断截断。
    child_count = sum(int(comment.get("rcount") or 0) for comment in out)
    missing = total - len(out) - child_count if total else 0
    if missing > 0:
        print(
            f"警告: 评论共 {total} 条，顶层 {len(out)} 条 + 子回复计数 {child_count} 条，"
            f"还有 {missing} 条没取到",
            file=sys.stderr,
        )
    return out


def subtitle_save(bvid, cid, bcc_json_str, cookies, lan="zh", aid=None):
    url = "https://api.bilibili.com/x/v2/dm/subtitle/draft/save"
    data = {
        "bvid": bvid,
        "oid": cid,
        "type": 1,
        "data": bcc_json_str,
        "sign": "false",
        "submit": "true",
        "lan": lan,
        "csrf": cookies["bili_jct"],
    }
    if aid:
        # 旧文档把 aid 标成必要，新实现不带也能过；有就带上，少一个拒绝理由。
        data["aid"] = aid
    return _post_api(url, data, cookies, headers={
        "Referer": f"https://account.bilibili.com/subtitle/edit/{bvid}",
    })


def _post_json_api(url, data, cookies, attempts=RETRY_ATTEMPTS):
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")

    def send():
        req = _build_request(url, cookies, method="POST")
        req.add_header("Content-Type", "application/json")
        with urlopen(req, data=body, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))

    return _with_retry(send, attempts)


def get_archive_info(bvid, cookies):
    url = f"https://member.bilibili.com/x/vupre/web/archive/view?topic_grey=1&bvid={bvid}"
    return _get_api(url, cookies)


LIVE_ROOM_INFO_URL = "https://api.live.bilibili.com/room/v1/Room/get_info?room_id={room_id}"


def get_live_status(room_id, cookies=None):
    """查 B 站直播间状态（ADR 0003：UP 主是否在直播的唯一权威）。

    `live_status`：0 未开播、1 直播中、2 轮播；**2 按未开播处理**。
    `live_time`：本场开播时间（北京时间字符串），未开播时是
    `0000-00-00 00:00:00`。

    返回 `{room_id, live_status, live_time, live_started_at, title, raw}`；
    `live_started_at` 是 `live_time` 的 epoch 秒，解析不出是 None。
    房号非法 / 接口返回 `code != 0` / 网络失败**一律抛异常**——调用方必须把
    「查不到」和「没开播」区别对待，不能拿异常当 live_status=0。

    这个接口是公开的，`cookies` 只为需要登录态的直播间准备（可不传）。
    """
    room_id = int(room_id)
    if room_id <= 0:
        raise ValueError(f"room_id 非法: {room_id}")
    url = LIVE_ROOM_INFO_URL.format(room_id=room_id)

    def fetch():
        req = Request(url, method="GET")
        req.add_header("User-Agent", UA)
        if cookies is not None:
            req.add_header("Cookie", f"SESSDATA={cookies['SESSDATA']}")
        with urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))

    payload = _with_retry(fetch, GET_RETRY_ATTEMPTS)
    if payload.get("code") != 0:
        raise RuntimeError(
            f"get_live_status 失败: code={payload.get('code')} "
            f"message={payload.get('message')!r} room_id={room_id}"
        )
    data = payload.get("data") or {}
    if data.get("live_status") is None:
        raise RuntimeError(f"get_live_status 返回缺 live_status: {payload}")
    raw_live_time = str(data.get("live_time") or "")
    return {
        "room_id": int(data.get("room_id") or room_id),
        "live_status": int(data["live_status"]),
        "live_time": raw_live_time,
        "live_started_at": _parse_live_time(raw_live_time),
        "title": data.get("title") or "",
        "raw": payload,
    }


def _parse_live_time(value):
    """`live_time`（北京时间字符串）→ epoch 秒；未开播的 `0000-00-00` 返回 None。"""
    from datetime import datetime, timedelta, timezone

    if not value or value.startswith("0000-00-00"):
        return None
    try:
        dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    # B 站返回的是北京时间（UTC+8，无夏令时）
    return int(dt.replace(tzinfo=timezone(timedelta(hours=8))).timestamp())


ARCHIVES_URL = "https://member.bilibili.com/x/web/archives?pn={pn}&ps={ps}"
ARCHIVE_DURATION_TOLERANCE_SECONDS = 10
ARCHIVE_PAGE_SIZE = 30
ARCHIVE_MAX_PAGES = 3


class ArchiveLookupError(RuntimeError):
    """稿件列表查询失败（接口错误/字段缺失）——调用方应 park/重试，不能盲目重投。"""


def list_archives(cookies, pn=1, ps=ARCHIVE_PAGE_SIZE):
    """创作中心稿件列表（含私有 -50 / 退回 -2 / 公开 0），返回原始 JSON。

    单页查询；翻页与匹配见 `find_matching_archives`。
    """
    return _get_api(ARCHIVES_URL.format(pn=pn, ps=ps), cookies)


def _archive_entries(payload):
    """返回 `(带 bvid 的条目, 原始条目数)`。

    原始条目数用于判页是否装满：缺 bvid 的条目会被过滤掉，但仍是接口返回的
    一整页，按过滤后的长度判结束会提前漏查后面页的重复稿。
    """
    data = payload.get("data") or {}
    audits = data.get("arc_audits")
    if not isinstance(audits, list):
        raise ArchiveLookupError(f"archives 返回缺 arc_audits: {payload}")
    out = []
    for audit in audits:
        archive = (audit or {}).get("Archive") if isinstance(audit, dict) else None
        if isinstance(archive, dict) and archive.get("bvid"):
            out.append(archive)
    return out, len(audits)


def _archive_matches(archive, *, title, duration, source, tolerance):
    if archive.get("title") != title:
        return False
    try:
        got_duration = float(archive.get("duration") or 0)
    except (TypeError, ValueError):
        return False
    if abs(got_duration - float(duration)) > tolerance:
        return False
    # source 只在双方都有时比较（存量/接口降级可能没有这个字段）
    archive_source = archive.get("source")
    if source is not None and archive_source not in (None, ""):
        return str(archive_source) == str(source)
    return True


def find_matching_archives(cookies, *, title, duration, source=None,
                           tolerance=ARCHIVE_DURATION_TOLERANCE_SECONDS,
                           max_pages=ARCHIVE_MAX_PAGES, exclude_bvids=()):
    """按「标题 + 时长（±tolerance 秒）+ source」在稿件列表里找已有稿。

    ADR 0003 上传去重的判据：私有（-50）、退回（-2）、公开（0）都要能查到。
    返回**命中列表**（调用方决定 unique/ambiguous）：
    - 空 → 没有稿：可以上传；
    - 1 个 → 复用它的 bvid（不要重投）；
    - 多个 → 歧义，park 人工。
    接口失败/字段缺失抛 `ArchiveLookupError`（park/重试，不能当「没有稿」）。
    """
    if not title:
        raise ValueError("find_matching_archives: title 不能为空")
    hits = []
    excluded = {str(v) for v in (exclude_bvids or ()) if v}
    for pn in range(1, max_pages + 1):
        payload = list_archives(cookies, pn=pn)
        if payload.get("code") != 0:
            raise ArchiveLookupError(
                f"archives 查询失败: code={payload.get('code')} "
                f"message={payload.get('message')!r}"
            )
        entries, page_size = _archive_entries(payload)
        for archive in entries:
            if excluded and str(archive.get("bvid") or "") in excluded:
                continue
            if _archive_matches(
                archive, title=title, duration=duration, source=source, tolerance=tolerance
            ):
                hits.append(archive)
        if page_size < ARCHIVE_PAGE_SIZE:
            break
    return hits


def list_seasons(cookies):
    """获取创作中心合集列表（含合集 id/标题及小节 id）。"""
    url = "https://member.bilibili.com/x2/creative/web/seasons?pn=1&ps=30"
    return _get_api(url, cookies)


def add_episode_to_season(section_id, aid, cid, title, cookies):
    """把已发布视频加入合集小节。

    返回原始 JSON；code==0 成功，code==20080 表示稿件已在该合集中（视为已添加）。
    """
    url = f"https://member.bilibili.com/x2/creative/web/season/section/episodes/add?csrf={cookies['bili_jct']}"
    payload = {
        "sectionId": section_id,
        "episodes": [{"aid": aid, "cid": cid, "title": title, "charging_pay": 0}],
        "csrf": cookies["bili_jct"],
    }
    return _post_json_api(url, payload, cookies)


def cover_up(image_path, cookies):
    """上传一张本地 JPEG 当稿件封面，返回封面在 B 站 CDN 上的地址。

    走 member 侧 `x/vu/web/cover/up`。实测接口形态（2026-10-07）：urlencoded 表单，
    `cover` 字段是 `data:image/jpeg;base64,<图片字节>`，**不是 multipart 文件上传**。

    返回的地址要原样交给 `edit_video_info(..., cover=url)`——B 站只认它自己 CDN
    上的图，本地路径或别处的图片地址都不行。
    """
    img = Path(image_path).read_bytes()
    url = "https://member.bilibili.com/x/vu/web/cover/up"
    body = urlencode(
        {
            "cover": "data:image/jpeg;base64," + base64.b64encode(img).decode(),
            "csrf": cookies["bili_jct"],
        }
    ).encode("utf-8")
    return _request_full(
        url, cookies, data=body, content_type="application/x-www-form-urlencoded"
    )


def edit_video_info(bvid, title, desc, cookies, cover=None, is_only_self=None):
    """编辑稿件标题/简介/封面/可见范围（x/vu/web/edit）。

    2026-08-13 起主流程不再用改标题/简介（上传即最终版）；现在只用于
    `set_video_visibility` 翻可见范围：`is_only_self=0` 公开、`1` 私有。
    官方口径（2026-11 实测 + 帮助页）：仅自己可见的稿件审核通过后，
    **不改标题/简介/封面**直接翻公开不需要重新审核；改内容才重新进审。

    `cover` 为 `cover_up` 返回的地址时替换稿件封面，None 表示原样保留
    （默认行为不变）。**注意：编辑已公开稿件的内容会触发 B 站重新审核。**
    """
    info = get_archive_info(bvid, cookies)
    if info.get("code") != 0:
        return info
    data = info.get("data") or {}
    archive = data.get("archive") or {}
    videos = data.get("videos") or []
    # 下标的每个键都必须先确认存在：接口降级/字段改名时 KeyError 崩在
    # wait_until_public 里，表现成「审核已通过、稿件还是私有」。
    missing = [
        key for key in ("aid", "copyright", "tid", "tag") if archive.get(key) in (None, "")
    ]
    if not archive or not videos:
        missing = missing or ["archive", "videos"]
    for index, v in enumerate(videos):
        gap = [k for k in ("filename", "title", "desc", "cid") if v.get(k) is None]
        if gap:
            missing.append(f"videos[{index}].{'/'.join(gap)}")
    if missing:
        # P1-5: B 站字段缺失（接口降级/变更）时返回 None 让调用方走失败路径，
        # 不在这里下标访问崩溃（崩在 try 外会中断目录评论之后的全部步骤）
        print(f"  edit_video_info: 稿件信息字段缺失（{', '.join(missing)}）: {info}")
        return None
    videos = [
        {
            "filename": v["filename"],
            "title": v["title"],
            "desc": v["desc"],
            "cid": v["cid"],
        }
        for v in videos
    ]
    payload = {
        "aid": archive["aid"],
        "bvid": bvid,
        "title": title,
        "cover": cover if cover else archive.get("cover", ""),
        "copyright": archive["copyright"],
        "source": archive.get("source", ""),
        "tid": archive["tid"],
        "tag": archive["tag"],
        "desc_format_id": archive.get("desc_format_id", 9999),
        "desc": desc,
        "recreate": -1,
        "dynamic": archive.get("dynamic", ""),
        "interactive": 0,
        "act_reserve_create": 0,
        "no_disturbance": 0,
        "no_reprint": archive.get("no_reprint", 1),
        "videos": videos,
        "subtitle": {"open": 0, "lan": ""},
        "web_os": 1,
        "csrf": cookies["bili_jct"],
    }
    if is_only_self is not None:
        payload["is_only_self"] = 1 if is_only_self else 0
    url = f"https://member.bilibili.com/x/vu/web/edit?csrf={cookies['bili_jct']}"
    return _post_json_api(url, payload, cookies)


def set_video_visibility(bvid, is_only_self, cookies):
    """把稿件设为公开（0）或仅自己可见（1），标题/简介/封面原样保留。

    返回 x/vu/web/edit 的原始响应；字段缺失时返回 None。调用方负责校验
    `code == 0` 并复查 `get_archive_info` 的 `is_only_self`/`state`。
    """
    info = get_archive_info(bvid, cookies)
    if info.get("code") != 0:
        return info
    archive = (info.get("data") or {}).get("archive") or {}
    if not archive:
        return None
    return edit_video_info(
        bvid,
        archive.get("title", ""),
        archive.get("desc", ""),
        cookies,
        is_only_self=is_only_self,
    )


# ---------- 独立专栏文章接口（2026-08-10 实测，新编辑器 eva3 链路） ----------

# 兼容旧调用名；置换表与算法唯一实现在 bilirec/wbi.py
MIXIN_KEY_ENC_TAB = wbi.MIXIN_TAB

_ARTICLE_HEADERS = {
    "User-Agent": UA,
    "Origin": "https://member.bilibili.com",
    "Referer": "https://member.bilibili.com/",
}


def _full_cookie_header(cookies):
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def get_wbi_mixin_key(cookies):
    """wbi 签名 mixin key：nav 的 wbi_img img_url/sub_url 文件名置换取前 32 字符。

    算法对照前端 encode$3（2026-08-10 用 4 个真实请求复算全部匹配）。
    """
    nav = _get_api("https://api.bilibili.com/x/web-interface/nav", cookies)
    wbi_img = ((nav.get("data") or {}).get("wbi_img")) or {}
    img = (wbi_img.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
    sub = (wbi_img.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
    if not img or not sub:
        raise RuntimeError(f"nav 无 wbi_img 密钥: code={nav.get('code')} {nav.get('message')}")
    return wbi.mixin_key(img, sub)


def _wbi_sign(params, mixin_key):
    return wbi.sign_params(params, mixin_key)


def _wbi_get(path, params, cookies, attempts=GET_RETRY_ATTEMPTS):
    """签名后 GET：`path` 不含域名（如 /x/v2/reply/wbi/main）。"""
    signed = _wbi_sign(params, get_wbi_mixin_key(cookies))
    url = f"https://api.bilibili.com{path}?{urlencode(signed)}"
    return _get_api(url, cookies, attempts=attempts)


def _request_full(url, cookies, data=None, content_type=None, attempts=RETRY_ATTEMPTS):
    """完整 cookie 串 + Origin/Referer 的请求（文章系列接口必需，实测）。

    data 为 bytes（None=GET）；content_type 指定请求体类型。
    """
    def send():
        req = Request(url, data=data, method="POST" if data is not None else "GET")
        req.add_header("Cookie", _full_cookie_header(cookies))
        for k, v in _ARTICLE_HEADERS.items():
            req.add_header(k, v)
        if content_type:
            req.add_header("Content-Type", content_type)
        with urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))

    return _with_retry(send, attempts)


def article_init_check(cookies):
    """专栏配额预检：data.top_tips.text 非空 = 当日已达投稿上限。"""
    url = (
        "https://api.bilibili.com/x/dynamic/feed/create/opus_init_check"
        "?editor_version=eva3-4.0.0&web_location=333.40225"
    )
    return _request_full(url, cookies)


def article_publish(title, paragraphs, cookies):
    """发布独立专栏文章（POST x/dynamic/feed/create/opus）。

    upload_id 客户端生成 {mid}_{unix秒}_{4位随机}（实测无接口签发）。
    成功返回 code=0 + data.dyn_rid（文章 ID，删除接口的 aid）。
    """
    mid = cookies.get("DedeUserID") or "0"
    upload_id = f"{mid}_{int(time.time())}_{random.randint(0, 9999):04d}"
    payload = {
        "raw_content": "",
        "opus_req": {
            "upload_id": upload_id,
            "opus": {
                "opus_source": 2,
                "title": title,
                "content": {"paragraphs": paragraphs},
                "article": {"category_id": 15, "list_id": 0, "originality": 0, "reproduced": 1},
                "pub_info": {"editor_version": "eva3-4.0.0"},
            },
            "scene": 12,
            "meta": {"app_meta": {"from": "create.creative.h5", "mobi_app": "web"}},
            "option": {"aigc": 2, "close_comment": 0, "up_choose_comment": 0, "private_pub": 2},
        },
    }
    mixin_key = get_wbi_mixin_key(cookies)
    signed = _wbi_sign({"csrf": cookies["bili_jct"], "gaia_source": "main_web"}, mixin_key)
    url = "https://api.bilibili.com/x/dynamic/feed/create/opus?" + urlencode(signed)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    # 建文章没有幂等键：超时后重试可能发两篇，只允许调用方重试一次。
    return _request_full(url, cookies, data=body,
                         content_type="application/json", attempts=1)


def article_delete(aid, cookies):
    """删除已发布专栏（aid=article_publish 响应的 dyn_rid）。审核中返回 37105。"""
    url = (
        "https://member.bilibili.com/x/web/article/delete?"
        + "x-bili-device-req-json="
        + "%7B%22platform%22:%22web%22,%22device%22:%22pc%22,%22spmid%22:%22333.1374%22%7D"
    )
    body = urlencode({"aid": aid, "csrf": cookies["bili_jct"]}).encode("utf-8")
    return _request_full(url, cookies, data=body, content_type="application/x-www-form-urlencoded")


def dynamic_publish(text, cookies, title=None):
    """发布纯文字动态（POST x/dynamic/feed/create/dyn，2026-11-13 实测）。

    **csrf 必须在 URL 查询参数里**（放 body 报 -111，见
    [docs/post-pipeline.md](../../docs/post-pipeline.md) 的文章模式一节）。
    `raw_text` 整段原样发、换行保留，URL 由服务端拆成独立富文本节点（实测可点）。
    不需要 buvid3（不带时响应多一段 `share_window`，不影响发布）。

    `title` 非空时走 `dyn_req.content.title`，B 站会把它渲染成 `MODULE_TYPE_TITLE`
    （24px、字重 700）——动态里那行「自动加粗」的标题就是这么来的，不是在正文里
    放 `**` 或粗体节点（2026-11-15 实测：带 title 建的动态读回有 MODULE_TYPE_TITLE，
    正文段落只有链接）。传了 title 就把标题从 `text` 里拿掉，别让同一行出现两次。

    成功返回 code=0 + `data.dyn_id_str`（19 位动态 ID，opus 链接用它）。
    别拿 `dyn_rid` 当动态 ID：那套 8 位 ID 是文章 / 评论体系的，两者不能互换。
    """
    mid = cookies.get("DedeUserID") or "0"
    upload_id = f"{mid}_{int(time.time())}_{random.randint(0, 9999):04d}"
    content = {"contents": [{"raw_text": text, "type": 1, "biz_id": ""}]}
    if title:
        content["title"] = title
    payload = {
        "dyn_req": {
            "content": content,
            "scene": 1,
            "meta": {"app_meta": {"from": "create.dynamic.web", "mobi_app": "web"}},
            "upload_id": upload_id,
        }
    }
    url = "https://api.bilibili.com/x/dynamic/feed/create/dyn?" + urlencode(
        {"csrf": cookies["bili_jct"], "platform": "web"}
    )
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    # **不重试**：动态发布不是幂等操作。服务端已建成功、响应超时被 `_request_full`
    # 当可重试错误时，重试就是第二条一模一样的公开动态。失败留给兜底的下一轮重试
    # （`article_fallback_pending`）。
    return _request_full(url, cookies, data=body, content_type="application/json", attempts=1)


# ---------- 站内消息：文章审核结果（2026-10-11 实测复现） ----------

# 创作中心「系统号」会话 talker_id（站内消息里发审核结果的那个账号）。
ARTICLE_AUDIT_TALKER_ID = "844424930131966"
# biz_data.biz_data_type：6=文章、1=视频稿件（只有 6 才当文章审核消息）。
_ARTICLE_AUDIT_BIZ_TYPE = 6

_SESSIONS_URL = (
    "https://api.vc.bilibili.com/session_svr/v1/session_svr/get_sessions"
    "?session_type=1&group_fold=1&unfollow_fold=0&sort_rule=2&build=0&mobi_app=web"
)


def _parse_article_audit_message(content):
    """纯函数：解析站内消息 `msg_type==10` 的 content（JSON 字符串）→ 文章审核条目。

    content 实测字段：`title`（如"您的文章未能通过审核"/"您的文章已通过审核"）、
    `text`、`jump_uri`、`modules`（**仅未通过时有**：
    `[{"title":"文章","detail":"《…》（cvid:12345678）"},
    {"title":"原因","detail":"…为不适宜内容，建议删除或修改"}]`）、
    `biz_data`（`{"biz_data_type":6,"biz_data_id":"53377172"}`；6=文章、1=视频稿件，
    `biz_data_id` 就是 8 位 cvid = `meta.article_id`）。

    只收 `biz_data_type==6` 且标题带「已通过 / 未通过」结论措辞的消息；非文章类
    （稿件 `biz_data_type=1`、贴标提醒等）、未知措辞、非法 JSON 一律返回 None
    （跳过该条，不抛异常）。**不要求标题里出现「文章」二字**（2026-10-11 放宽）：
    非文章消息已被 `biz_data_type` 挡住，多这一重只会在平台改措辞（如「专栏」）时
    **整类漏报** —— 漏报的后果是用户收不到通知，比误报重。
    返回 {"aid","passed","reason","title","jump_uri"}；`reason` 取 modules 里
    title=="原因" 的 detail（未通过但无该模块时为 ""）。
    """
    if not content:
        return None
    try:
        obj = json.loads(content)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    title = str(obj.get("title") or "")
    biz = obj.get("biz_data")
    if not isinstance(biz, dict):
        return None
    try:
        biz_type = int(biz.get("biz_data_type"))
    except (TypeError, ValueError):
        return None
    if biz_type != _ARTICLE_AUDIT_BIZ_TYPE:
        return None
    aid = str(biz.get("biz_data_id") or "")
    if not aid:
        return None
    if "未通过" in title or "未能通过" in title:
        passed = False
    elif "已通过" in title:
        passed = True
    else:
        return None  # 未知措辞：宁可当作「拿不到消息」，不误判成退回
    reason = ""
    if not passed:
        for module in obj.get("modules") or []:
            if isinstance(module, dict) and module.get("title") == "原因":
                reason = str(module.get("detail") or "").strip()
                break
    return {
        "aid": aid,
        "passed": passed,
        "reason": reason,
        "title": title,
        "jump_uri": str(obj.get("jump_uri") or ""),
    }


def article_audit_notices(cookies, size=50):
    """拉创作中心系统号的站内消息 → {aid_str: {aid,passed,reason,title,ts,jump_uri}}。

    两步（都用 `_request_full` 发 GET）：
    1. `get_sessions` 找 `talker_id == ARTICLE_AUDIT_TALKER_ID` 的会话
       （找不到直接返回 {}）；
    2. `fetch_session_msgs` 取该会话 `size` 条消息，逐条 `_parse_article_audit_message`。

    同一 aid 只保留 `ts` 最大的一条（文章可能先"已通过"后被复审"未通过"，
    最新一条才代表当前状态）。解析失败的条目跳过而非抛异常；网络异常照常抛出，
    由调用方决定跳过本轮 / 只打日志。
    """
    sessions = _request_full(_SESSIONS_URL, cookies)
    found = False
    for session in (sessions.get("data") or {}).get("session_list") or []:
        if isinstance(session, dict) and str(session.get("talker_id")) == ARTICLE_AUDIT_TALKER_ID:
            found = True
            break
    if not found:
        return {}
    url = (
        "https://api.vc.bilibili.com/svr_sync/v1/svr_sync/fetch_session_msgs"
        f"?talker_id={ARTICLE_AUDIT_TALKER_ID}&session_type=1&size={int(size)}"
        "&build=0&mobi_app=web"
    )
    data = _request_full(url, cookies)
    notices = {}
    for msg in (data.get("data") or {}).get("messages") or []:
        if not isinstance(msg, dict) or msg.get("msg_type") != 10:
            continue
        parsed = _parse_article_audit_message(msg.get("content") or "")
        if not parsed:
            continue
        try:
            ts = int(msg.get("timestamp") or 0)
        except (TypeError, ValueError):
            ts = 0
        record = {**parsed, "ts": ts}
        prev = notices.get(record["aid"])
        if prev is None or record["ts"] >= prev["ts"]:
            notices[record["aid"]] = record
    return notices
