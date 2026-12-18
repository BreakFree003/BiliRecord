"""B 站投稿：preupload → upos 分块上传 → complete → web add。

分块是 upos 协议要求的传输方式（固定大小逐块 PUT，服务端拼成一个文件），
和录制侧「一场录播是一个文件」无关。

直接调用 B 站网页投稿接口。五步：

1. `GET member.bilibili.com/preupload` 取 `upos_uri / auth / endpoint / biz_id / chunk_size`；
2. `POST {endpoint}/{upos_uri}?uploads` 取 `upload_id`；
3. 分片 `PUT`；
4. `POST` complete，返回 `OK=1` 才算传完；
5. `POST x/vu/web/add/v3` 建稿。

本模块只做投稿动作，不写 meta：stage 由调用方按状态机落盘。慢提示 / 硬超时、
601 退避、401 重读 cookies 都是线上踩过的坑，别当普通 5xx 重试处理。
"""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep
from time import time as now_epoch
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests

from . import biliapi
from . import config as post_config

PREUPLOAD_URL = "https://member.bilibili.com/preupload"
WEB_ADD_URL = "https://member.bilibili.com/x/vu/web/add/v3"
UPOS_PROFILE = "ugcupos/bup"
UPOS_VERSION = "2.13.0"
UPOS_BUILD = 2130000

GET_ATTEMPTS = 3
POST_ATTEMPTS = 2
ADD_ATTEMPTS = 3
COMPLETE_ATTEMPTS = 3
CHUNK_ATTEMPTS = 3
RETRY_DELAY = 2
MAX_RETRY_DELAY = 30
REQUEST_TIMEOUT = 15
# 分片 PUT 的读超时按分片大小放大：10MiB 给 120s，封顶 300s。
CHUNK_TIMEOUT_SECONDS = 120
CHUNK_TIMEOUT_MAX = 300
CHUNK_REFERENCE_BYTES = 10 * 1024 * 1024
UPLOAD_WORKERS = 3
# 601 是「投稿过快」的业务码，不是 HTTP 5xx：原样连发只会继续被拒，
# 必须长退避（总时长受硬超时约束）。
UPLOAD_FAST_DELAYS = (60, 120, 300)

DEFAULT_SLOW_UPLOAD_SECONDS = 30 * 60
DEFAULT_UPLOAD_TIMEOUT_SECONDS = 60 * 60

BVID_RE = re.compile(r"BV[0-9A-Za-z]{10}")
_REJECT_STATES = frozenset({-2, -16})
_REJECT_DESC_MARKERS = ("退回", "未通过", "不通过", "违规", "打回")
# 重试不会改变结果的业务码：请求本身不合法（21001 参数错误、-400）、
# 稿件已被风控拒（-412/-352）、内容违规（-404）。这几个原来和其它非零码一样连打
# 三次、并且在 scanner 里每轮自动重跑，日志里只剩一行「投稿失败」。
# HTTP 200 + 这些 body code 同样按确定性处理（见 _web_add）。
_DETERMINISTIC_ADD_CODES = frozenset(
    {-400, -404, -412, -352, 21001, 21002, 21003, 21101}
)


class UploadError(RuntimeError):
    """投稿任一步失败；`stage` 说明败在哪一步（preupload/init/chunk/complete/add/...）。

    `retryable=False` 表示重跑同一份输入还会得到同一个结果（业务码拒绝、
    文件不存在、字段缺失），调用方应停止自动重试、转人工。
    """

    def __init__(self, stage, message, retryable=True):
        super().__init__(f"{stage}: {message}")
        self.stage = stage
        self.retryable = retryable


class UploadTimeout(UploadError):
    """整次上传或等待审核超过硬上限。"""


def _noop_log(msg, level="INFO"):
    return None


def _config_seconds(config, key, default):
    value = config.get(key)
    return default if value is None else int(value)


def _chunk_timeout(chunk_size):
    scaled = CHUNK_TIMEOUT_SECONDS * max(int(chunk_size), 1) / CHUNK_REFERENCE_BYTES
    return int(min(CHUNK_TIMEOUT_MAX, max(REQUEST_TIMEOUT, scaled)))


def _scrub(value):
    """第三方异常文本里可能带完整 URL，csrf 值必须打码。"""
    return re.sub(r"(csrf=)[^&\s'\"]+", r"\1***", str(value))


def _safe_request(method, url):
    """日志/异常里的请求标识：method + path，query 里的 csrf 打码。"""
    parts = urlsplit(str(url))
    query = parts.query
    if query:
        pairs = [
            (k, "***" if k.lower() == "csrf" else v)
            for k, v in parse_qsl(query, keep_blank_values=True)
        ]
        query = urlencode(pairs, safe="*")
    path = parts.path + (f"?{query}" if query else "")
    return f"{method} {path}"


def _body_prefix(resp, limit=200):
    text = getattr(resp, "text", "") or ""
    return _scrub(str(text).strip())[:limit]


def parse_bvid(value):
    """从文本/响应字段里取 bvid（`BV[0-9A-Za-z]{10}`）。"""
    match = BVID_RE.search(str(value or ""))
    return match.group(0) if match else None


def _started_datetime(info):
    started = str(info.get("started") or "")
    try:
        return datetime.strptime(started, "%Y-%m-%dT%H:%M:%S")
    except ValueError as e:
        raise ValueError(f"info.started 不是 %Y-%m-%dT%H:%M:%S 格式: {started!r}") from e


def _room_title(room, cookies, log):
    """当前直播间标题（下播后仍在）；查不到就返回空串，标题回退主播名。"""
    if not room:
        return ""
    try:
        return str(biliapi.get_live_status(int(room), cookies).get("title") or "")
    except Exception as e:
        log(f"查询直播间标题失败 {type(e).__name__}: {e}，标题用主播名", "WARN")
        return ""


DESC_TEMPLATE = """@{name}
本视频由自动化程序录制并上传，目录与笔记内容由 AI 生成，仅供参考。
如果看不到目录或笔记，就是被审核吞了。
推荐 1.5 倍速观看。
本项目已开源到：https://github.com/BreakFree003/BiliRecord"""


def build_publish_text(info, remark, config):
    """投稿文案：标题按 title_format 渲染并截 80 字，简介固定按 DESC_TEMPLATE 渲染。

    简介正文不写直播间链接：`source` 填了直播间地址，B 站会在转载稿简介顶部自动
    展示它，正文再写一遍会重复。`room_title` 取 `info["room_title"]`（调用方查好
    传进来）；没有就回退主播名，本函数不联网。本地确定性错误（`info.started`
    非法、title_format 占位符写错）抛 `retryable=False` 的 UploadError：同一份
    输入重跑还是同一个错，不能让 workflow 兜成可重试、每轮重传整片。
    """
    try:
        started = _started_datetime(info)
    except ValueError as e:
        raise UploadError("prepare", f"info.started 不可用: {e}", retryable=False) from e
    room = str(info.get("room") or "")
    url = f"https://live.bilibili.com/{room}"
    name = remark or room
    room_title = str(info.get("room_title") or name)
    template = str(config.get("title_format") or post_config.DEFAULTS["title_format"])
    problem = post_config.title_format_problem(template)
    if problem is not None:
        raise UploadError(
            "prepare",
            f"title_format 占位符不可用（{problem}）: {template!r}",
            retryable=False,
        )
    title = template.format(
        name=name,
        room_title=room_title,
        date=started.strftime("%Y-%m-%d"),
        time=started.strftime("%H:%M"),
    )[:80]
    desc = DESC_TEMPLATE.format(name=name)
    return {
        "title": title,
        "desc": desc,
        "tag": config.get("tag", ""),
        "tid": config.get("tid"),
        "copyright": config.get("copyright"),
        "source": url,
    }


def upload_cover(image_path, config, log):
    """把本地封面传到 B 站拿 CDN 地址；失败返回空串（封面不阻断投稿）。"""
    log = log or _noop_log
    if not image_path:
        return ""
    path = Path(image_path)
    if not path.is_file():
        log(f"封面: 本地文件不存在 {path}，跳过", "WARN")
        return ""
    try:
        cookies = biliapi.load_cookies(config["cookies"])
        resp = biliapi.cover_up(str(path), cookies)
    except Exception as e:
        log(f"封面: 上传失败 {type(e).__name__}: {e}，继续投稿", "WARN")
        return ""
    url = str(((resp or {}).get("data") or {}).get("url") or "")
    if not url:
        log(f"封面: B 站未返回地址: {resp}", "WARN")
    return url


class _Client:
    """带 cookies / 重试 / 401 重读 / 取消 / 超时的请求层（测试可注入 http）。"""

    def __init__(self, config, log, cancel=None, http=None, notify=None):
        self.config = config
        self.log = log or _noop_log
        self.cancel = cancel
        self.notify = notify
        try:
            self.cookies = biliapi.load_cookies(config["cookies"])
        except Exception as e:
            raise UploadError("cookies", f"读取 cookies 失败: {e}") from e
        self.http = http if http is not None else _new_session(self.cookies)
        self._reloaded = False
        self._started = monotonic()
        self._slow_notified = False
        self._slow_seconds = _config_seconds(
            config, "upload_slow_seconds", DEFAULT_SLOW_UPLOAD_SECONDS
        )
        self._timeout_seconds = _config_seconds(
            config, "upload_timeout_seconds", DEFAULT_UPLOAD_TIMEOUT_SECONDS
        )

    def check(self, stage="upload"):
        if self.cancel is not None and self.cancel.is_set():
            raise UploadError(stage, "上传被取消")
        elapsed = monotonic() - self._started
        if not self._slow_notified and elapsed >= self._slow_seconds:
            self._slow_notified = True
            message = f"上传已超过 {self._slow_seconds // 60} 分钟，请检查网络"
            self.log(message, "WARN")
            if self.notify is not None:
                self.notify("上传较慢", message)
        if elapsed >= self._timeout_seconds:
            raise UploadTimeout(
                stage, f"上传超过 {self._timeout_seconds // 60} 分钟，已停止"
            )

    def sleep(self, seconds):
        end = monotonic() + seconds
        while True:
            self.check()
            remaining = end - monotonic()
            if remaining <= 0:
                return
            sleep(min(remaining, 1.0))

    def _reload_cookies(self, stage):
        try:
            self.cookies = biliapi.load_cookies(self.config["cookies"])
        except Exception as e:
            raise UploadError(stage, f"重新读取 cookies 失败: {e}") from e
        jar = getattr(self.http, "cookies", None)
        if jar is not None:
            jar.update(self.cookies)

    def _send(self, method, url, params, data, json_body, headers, timeout):
        kwargs = {"timeout": timeout}
        if params is not None:
            kwargs["params"] = params
        if data is not None:
            kwargs["data"] = data
        if json_body is not None:
            kwargs["json"] = json_body
        if headers is not None:
            kwargs["headers"] = headers
        return getattr(self.http, method.lower())(url, **kwargs)

    def request(
        self,
        method,
        url,
        *,
        stage,
        params=None,
        data=None,
        json_body=None,
        headers=None,
        attempts=None,
        parse_json=True,
        timeout=None,
        reload_on_401=True,
    ):
        if attempts is None:
            attempts = GET_ATTEMPTS if method == "GET" else POST_ATTEMPTS
        timeout = REQUEST_TIMEOUT if timeout is None else timeout
        where = _safe_request(method, url)
        delay = RETRY_DELAY
        attempt = 0
        while attempt < attempts:
            self.check(stage)
            try:
                resp = self._send(method, url, params, data, json_body, headers, timeout)
            except UploadError:
                raise
            except Exception as e:
                if attempt < attempts - 1:
                    self.log(
                        f"{stage}: {where} 失败 {type(e).__name__}: {_scrub(e)}，"
                        f"{delay}s 后重试",
                        "WARN",
                    )
                    attempt += 1
                    self.sleep(delay)
                    delay = min(delay * 2, MAX_RETRY_DELAY)
                    continue
                raise UploadError(
                    stage,
                    f"{where} 失败（{attempts} 次）: {_scrub(e)}"
                    f"（{type(e).__name__}）",
                ) from e

            status = int(getattr(resp, "status_code", 200) or 200)
            if status == 401 and reload_on_401 and not self._reloaded:
                # 401 是登录态失效：原样重试一定再 401，先重读 cookies 再来一次。
                self._reloaded = True
                self.log(f"{stage}: 返回 401，重新读取 cookies 后重试", "WARN")
                self._reload_cookies(stage)
                continue
            if status >= 500 or status == 429:
                if attempt < attempts - 1:
                    self.log(
                        f"{stage}: {where} 返回 HTTP {status}，{delay}s 后重试",
                        "WARN",
                    )
                    attempt += 1
                    self.sleep(delay)
                    delay = min(delay * 2, MAX_RETRY_DELAY)
                    continue
                raise UploadError(
                    stage,
                    f"{where} 失败: HTTP {status} body={_body_prefix(resp)!r}",
                )
            if status >= 400:
                # 4xx 不是服务器抖动，重发同样会拒；带上 body 才知道是 csrf、
                # 风控还是字段问题（原来只有一行 HTTP 403，无从判断）。
                raise UploadError(
                    stage,
                    f"{where} 失败: HTTP {status} body={_body_prefix(resp)!r}",
                    retryable=status not in (403, 412),
                )
            if not parse_json:
                return resp
            try:
                payload = resp.json()
            except Exception as e:
                body = _body_prefix(resp)
                if attempt < attempts - 1:
                    self.log(
                        f"{stage}: {where} 返回不是 JSON（{e}），body={body!r}，"
                        f"{delay}s 后重试",
                        "WARN",
                    )
                    attempt += 1
                    self.sleep(delay)
                    delay = min(delay * 2, MAX_RETRY_DELAY)
                    continue
                raise UploadError(
                    stage,
                    f"{where} 返回不是 JSON（{attempts} 次，body={body!r}）: {e}",
                ) from e
            # B 站登录态失效也可能以 HTTP 200 + code=-101 返回（401 的另一种形态）。
            if (
                isinstance(payload, dict)
                and payload.get("code") == -101
                and reload_on_401
                and not self._reloaded
            ):
                self._reloaded = True
                self.log(
                    f"{stage}: 返回 code=-101（账号未登录），重新读取 cookies 后重试",
                    "WARN",
                )
                self._reload_cookies(stage)
                continue
            return payload
        raise UploadError(stage, f"{where} 重试耗尽")


def _new_session(cookies):
    session = requests.Session()
    session.cookies.update(cookies)
    session.headers.update(
        {
            "User-Agent": biliapi.UA,
            "Referer": "https://member.bilibili.com/",
        }
    )
    return session


def _is_601(resp):
    return isinstance(resp, dict) and resp.get("code") == 601


def _retry_601(client, what, call, stage):
    """601「投稿过快」长退避；与 HTTP 失败重试分开计数。"""
    resp = call()
    for delay in UPLOAD_FAST_DELAYS:
        if not _is_601(resp):
            return resp
        client.log(f"{what}: B 站返回 601（投稿过快），{delay}s 后重试", "WARN")
        client.sleep(delay)
        resp = call()
    if _is_601(resp):
        raise UploadError(stage, f"{what}: 601 投稿过快，长退避后仍被拒")
    return resp


def _upos_url(endpoint, upos_uri):
    host = endpoint if endpoint.startswith("http") else f"https:{endpoint}"
    path = upos_uri.split("://", 1)[-1].lstrip("/")
    return f"{host.rstrip('/')}/{path}"


def _preupload(client, path):
    size = path.stat().st_size
    if size <= 0:
        raise UploadError("preupload", f"文件为空: {path}")
    params = {
        "name": path.name,
        "size": size,
        "r": "upos",
        "profile": UPOS_PROFILE,
        "ssl": 0,
        "version": UPOS_VERSION,
        "build": UPOS_BUILD,
    }
    resp = _retry_601(
        client,
        "preupload",
        lambda: client.request(
            "GET", PREUPLOAD_URL, stage="preupload", params=params
        ),
        stage="preupload",
    )
    up = resp if isinstance(resp, dict) else {}
    missing = [
        k
        for k in ("upos_uri", "auth", "endpoint", "biz_id", "chunk_size")
        if not up.get(k)
    ]
    if up.get("OK") != 1 or missing:
        # 契约漂移（字段改名/接口变更）：同一份请求重跑还是同一个结果。
        raise UploadError(
            "preupload",
            f"preupload 失败（缺 {missing or 'OK=1'}）: {resp}",
            retryable=False,
        )
    return up


def _init_upload(client, upos_url, auth):
    resp = client.request(
        "POST",
        upos_url,
        stage="init",
        params={"uploads": "", "output": "json"},
        headers={"X-Upos-Auth": auth},
    )
    upload_id = str((resp or {}).get("upload_id") or "")
    if (resp or {}).get("OK") != 1 or not upload_id:
        raise UploadError("init", f"分片初始化失败: {resp}", retryable=False)
    return upload_id


def _put_chunk(client, path, upos_url, auth, upload_id, chunk_size, total, index, count):
    with open(path, "rb") as f:
        f.seek(index * chunk_size)
        chunk = f.read(chunk_size)
    client.request(
        "PUT",
        upos_url,
        stage="chunk",
        params={
            "uploadId": upload_id,
            "chunks": count,
            "total": total,
            "chunk": index,
            "size": len(chunk),
            "partNumber": index + 1,
            "start": index * chunk_size,
            "end": index * chunk_size + len(chunk),
        },
        data=chunk,
        headers={"X-Upos-Auth": auth},
        attempts=CHUNK_ATTEMPTS,
        parse_json=False,
        timeout=_chunk_timeout(chunk_size),
        reload_on_401=False,
    )
    return index + 1


def _upload_chunks(client, path, upos_url, auth, upload_id, chunk_size, total):
    count = (total + chunk_size - 1) // chunk_size
    # B 站 upos 要求把文件切成固定大小的块逐块 PUT，全传完再让服务端拼成一个文件；
    # 这里说的是传输协议的分块，和录制侧「一场一个文件」无关。
    client.log(f"upos 分块上传: {count} 块 × {chunk_size} 字节（{UPLOAD_WORKERS} 并发）")
    with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as pool:
        futures = [
            pool.submit(
                _put_chunk,
                client,
                path,
                upos_url,
                auth,
                upload_id,
                chunk_size,
                total,
                index,
                count,
            )
            for index in range(count)
        ]
        try:
            for future in futures:
                future.result()
        except BaseException:
            for future in futures:
                future.cancel()
            raise
    # future 全部成功即 parts 连续有序：complete 直接用 range(1, count+1)。
    return count


def _complete_upload(client, path, upos_url, auth, upload_id, biz_id, count):
    params = {
        "name": path.name,
        "uploadId": upload_id,
        "biz_id": biz_id,
        "output": "json",
        "profile": UPOS_PROFILE,
    }
    parts = [{"partNumber": n, "eTag": "etag"} for n in range(1, count + 1)]
    delay = RETRY_DELAY
    resp = None
    for attempt in range(1, COMPLETE_ATTEMPTS + 1):
        resp = _retry_601(
            client,
            "complete",
            lambda: client.request(
                "POST",
                upos_url,
                stage="complete",
                params=params,
                json_body={"parts": parts},
                headers={"X-Upos-Auth": auth},
                attempts=COMPLETE_ATTEMPTS,
            ),
            stage="complete",
        )
        if (resp or {}).get("OK") == 1:
            return
        if attempt < COMPLETE_ATTEMPTS:
            client.log(
                f"complete: 分片合并失败（OK={(resp or {}).get('OK')}，"
                f"body={str(resp)[:200]!r}），{delay}s 后重试",
                "WARN",
            )
            client.sleep(delay)
            delay = min(delay * 2, MAX_RETRY_DELAY)
    # 同一份 parts 重发 N 次仍是同样的 OK：这是端点契约问题，不是抖动。
    raise UploadError("complete", f"分片合并失败: {resp}", retryable=False)


def _archive_ids(client, bvid):
    """上传后取 avid/cid；稿件信息可能还没就绪，取不到就返回空 dict 不阻断。"""
    try:
        resp = biliapi.get_archive_info(bvid, client.cookies)
    except Exception as e:
        client.log(f"稿件信息查询失败 {type(e).__name__}: {e}，avid/cid 留空", "WARN")
        return {}
    data = (resp or {}).get("data") or {}
    archive = data.get("archive") or {}
    videos = data.get("videos") or []
    if (resp or {}).get("code") == 0 and archive.get("aid") and videos:
        return {
            "avid": archive.get("aid"),
            "cid": (videos[0] or {}).get("cid"),
            "archive": archive,
        }
    client.log(f"稿件信息未就绪，avid/cid 留空: code={(resp or {}).get('code')}", "WARN")
    return {}


def _web_add(client, filename, text, cover_url):
    def call():
        csrf = client.cookies["bili_jct"]
        # 字段集与 B 站 Studio 的序列化结果对齐（2026-12-13 真账号实测）：
        # 少字段或多发 no_disturbance / desc_format_id=9999 会被 web add/v3 回
        # 21001「参数错误」，而且错误信息不告诉你差哪个字段。
        payload = {
            "copyright": int(text["copyright"]),
            "source": text["source"],
            "tid": int(text["tid"]),
            "cover": cover_url or "",
            "title": text["title"],
            "desc": text["desc"],
            "desc_format_id": 0,
            "desc_v2": None,
            "dynamic": "",
            "subtitle": {"open": 0, "lan": ""},
            "tag": text["tag"],
            "videos": [{"title": None, "filename": filename, "desc": ""}],
            "dtime": None,
            "open_subtitle": False,
            "interactive": 0,
            "mission_id": None,
            "dolby": 0,
            "lossless_music": 0,
            "no_reprint": 0,
            "is_only_self": 1,
            "charging_pay": 0,
            "aid": None,
            "up_selection_reply": False,
            "up_close_reply": False,
            "up_close_danmu": False,
        }
        return client.request(
            "POST",
            f"{WEB_ADD_URL}?t={int(now_epoch() * 1000)}&csrf={csrf}",
            stage="add",
            json_body=payload,
            headers={"Referer": "https://member.bilibili.com/"},
            attempts=1,
        )

    delay = RETRY_DELAY
    resp = None
    for attempt in range(1, ADD_ATTEMPTS + 1):
        resp = _retry_601(client, "web add", call, stage="add")
        code = (resp or {}).get("code")
        if code == 0:
            break
        detail = (f"投稿失败: code={code} message={(resp or {}).get('message')!r} "
                  f"body={str(resp)[:500]!r}")
        if code == -101:
            raise UploadError("add", detail)
        if code in _DETERMINISTIC_ADD_CODES:
            # 参数/风控/违规类业务码：同一份 payload 再发一次结果不变。
            # 不论 HTTP 状态是 200 还是 4xx，body code 都按这里判。
            raise UploadError("add", detail, retryable=False)
        if attempt >= ADD_ATTEMPTS:
            raise UploadError("add", detail)
        client.log(f"web add: {detail}，{delay}s 后重试", "WARN")
        client.sleep(delay)
        delay = min(delay * 2, MAX_RETRY_DELAY)
    data = (resp or {}).get("data") or {}
    bvid = parse_bvid(data.get("bvid"))
    if not bvid:
        # code=0 但没有 bvid 是契约漂移；重跑会再投一篇，不能当可重试。
        raise UploadError("add", f"投稿响应缺 bvid: {resp}", retryable=False)
    return bvid, data


def _result(text, **fields):
    out = {
        "bvid": "",
        "avid": None,
        "cid": None,
        "deduped": False,
        "is_only_self": False,
        "cover_url": "",
        "title": text["title"],
        "desc": text["desc"],
        "source": text["source"],
        "tag": text["tag"],
        "tid": text["tid"],
        "copyright": text["copyright"],
    }
    out.update(fields)
    return out



def run_upload(info, remark, config, log, cover_path=None, cancel=None, http=None,
               notify=None, on_created=None):
    """上传一场录播并建稿；返回 bvid/avid/cid 等，不写 meta。

    `on_created(result)` 在稿件已经建出来之后立刻回调（查重命中也算），调用方用它
    把 bvid 落进 meta：web add 成功到 bvid 持久化之间崩溃，重跑会再投一篇，所以要
    把这个窗口压到一次回调。

    `http` 是测试注入缝（带 `.get/.post/.put`），默认用带 cookies 的 requests.Session。
    已存在的同标题同时长稿件直接复用（`deduped=True`），不重复投稿；查重不看
    source（B 站会规范化转载地址），标题用 build_publish_text 的结果。复播续录
    作废的旧私有稿 bvid 放在 info["exclude_bvids"]，去重时跳过，避免复用旧内容。
    稿件以 `is_only_self=1` 提交，过审后由 `wait_until_public` 翻公开。
    bvid 建稿成功就返回，avid/cid 查不到留 None，不阻断。
    """
    log = log or _noop_log
    if cancel is not None and cancel.is_set():
        raise UploadError("prepare", "上传被取消")
    duration = int(float(info.get("duration") or 0))
    if duration <= 0:
        # 查重键是「标题 + 时长」；时长未知时标题可能也查不到（直播已改标题），
        # 跳过查重直接传会在 web add 响应丢失后重跑时再建一篇。落人工比重复投安全。
        raise UploadError(
            "dedupe",
            f"时长为 {duration}（duration_unknown），无法复现「标题+时长」"
            "查重键，拒绝自动投稿，请人工确认",
            retryable=False,
        )

    client = _Client(config, log, cancel=cancel, http=http, notify=notify)
    client.check("dedupe")
    info = dict(info)
    if not info.get("room_title"):
        # 调用方只保证 file/room/started/duration；标题里的 {room_title} 现查现用。
        info["room_title"] = _room_title(info.get("room"), client.cookies, log)
    text = build_publish_text(info, remark, config)
    excluded = [str(v) for v in (info.get("exclude_bvids") or []) if v]
    if excluded:
        log(f"投稿去重跳过已作废旧稿: {'、'.join(excluded)}")
    hits = []
    try:
        hits = biliapi.find_matching_archives(
            client.cookies,
            title=text["title"],
            duration=duration,
            exclude_bvids=excluded,
        )
    except biliapi.ArchiveLookupError as e:
        raise UploadError("dedupe", f"B 站稿件列表查询失败，未重投: {e}") from e

    if len(hits) > 1:
        bvids = "、".join(str((a or {}).get("bvid")) for a in hits)
        raise UploadError(
            "dedupe", f"B 站有 {len(hits)} 条同名同时长稿件（{bvids}），人工确认后再传"
        )
    if hits:
        archive = hits[0] or {}
        bvid = parse_bvid(archive.get("bvid"))
        if not bvid:
            raise UploadError("dedupe", f"去重命中但响应缺 bvid: {archive}")
        ids = _archive_ids(client, bvid)
        state = archive.get("state")
        log(f"投稿去重命中 {bvid}（state={state}），复用不重投")
        result = _result(
            text,
            bvid=bvid,
            avid=ids.get("avid"),
            cid=ids.get("cid"),
            deduped=True,
            is_only_self=state != 0,
            state=state,
        )
        if on_created is not None:
            on_created(result)
        return result

    path = Path(str(info.get("file") or ""))
    if not path.is_file():
        raise UploadError("prepare", f"视频文件不存在: {path}")
    client.check("cover")
    cover_url = upload_cover(cover_path, config, log) if cover_path else ""

    up = _preupload(client, path)
    upos_url = _upos_url(str(up["endpoint"]), str(up["upos_uri"]))
    # filename 是 upos_uri 的 file stem（B 站稿件里视频文件的标识），不是本地文件名；
    # 标题另放 videos[].title。写错 B 站会回「文件不存在」。
    filename = Path(str(up["upos_uri"])).stem
    chunk_size = int(up["chunk_size"])
    total = path.stat().st_size
    client.log(f"preupload 完成: {filename}（{total} 字节，{chunk_size} 一片）")

    upload_id = _init_upload(client, upos_url, str(up["auth"]))
    count = _upload_chunks(
        client,
        path,
        upos_url,
        str(up["auth"]),
        upload_id,
        chunk_size,
        total,
    )
    client.log(f"upos 分块传完: {count} 块")
    _complete_upload(
        client, path, upos_url, str(up["auth"]), upload_id,
        str(up["biz_id"]), count
    )
    client.log("upos 服务端拼成完整文件")

    bvid, data = _web_add(client, filename, text, cover_url)
    avid = data.get("aid") or data.get("avid")
    cid = data.get("cid")
    # 稿件已经在 B 站上了。补 avid/cid 还要再请求接口，先把 bvid 交给调用方落盘：
    # 这两次请求之间崩溃的话，下一轮会把它当没投过，再投一篇。
    result = _result(
        text,
        bvid=bvid,
        avid=avid,
        cid=cid,
        deduped=False,
        is_only_self=True,
        cover_url=cover_url,
    )
    if on_created is not None:
        on_created(result)
    if not avid or not cid:
        ids = _archive_ids(client, bvid)
        avid = avid or ids.get("avid")
        cid = cid or ids.get("cid")
        result["avid"] = avid
        result["cid"] = cid
    log(f"投稿成功: {bvid}（avid={avid} cid={cid}，仅自己可见）")
    return result


def _wait(seconds, cancel, stage):
    """可取消的等待：cancel 置位时不必等满整个轮询间隔。"""
    end = monotonic() + seconds
    while True:
        if cancel is not None and cancel.is_set():
            raise UploadError(stage, "等待审核被取消")
        remaining = end - monotonic()
        if remaining <= 0:
            return
        sleep(min(remaining, 1.0))


def _is_rejected(archive):
    archive = archive or {}
    if archive.get("state") in _REJECT_STATES:
        return True
    if str(archive.get("reject_reason") or "").strip():
        return True
    desc = str(archive.get("state_desc") or "")
    return any(marker in desc for marker in _REJECT_DESC_MARKERS)


def wait_until_public(bvid, config, log, cancel=None, notify=None, interval=30,
                      timeout=None, own_private=True, max_probes=None,
                      flip_attempted=False, on_flip_attempt=None,
                      flip_returned=None, on_flip_returned=None):
    """等稿件过审。`public_visible=false` 时过审就停，不翻公开。

    `own_private=True` 且允许公开时，把本流水线提交的私有稿翻公开：翻公开只发一次
    请求，随后立即复查；未生效就 notify 并抛错，不再每轮重复 edit。
    `flip_attempted=True` 表示上一轮已发过 edit；`flip_returned=True` 表示请求
    拿到了响应（或明确返回失败），仍未公开就转人工。只写了 attempted、没有
    returned 说明上次在请求返回前被杀/取消，请求可能没发出，本轮允许重试一次；
    旧调用方只传 flip_attempted 时仍按已返回处理（`flip_returned=None`）。
    退回/转码失败立即返回 `{"rejected": True, "reason": ...}`；超时抛 UploadTimeout。
    """
    log = log or _noop_log
    public_visible = bool(config.get("public_visible", False))
    if timeout is None:
        timeout = _config_seconds(
            config, "upload_timeout_seconds", DEFAULT_UPLOAD_TIMEOUT_SECONDS
        )
    try:
        cookies = biliapi.load_cookies(config["cookies"])
    except Exception as e:
        raise UploadError("wait_public", f"读取 cookies 失败: {e}") from e
    deadline = monotonic() + timeout
    reloaded = False

    def refresh_cookies():
        nonlocal cookies, reloaded
        if reloaded:
            raise UploadError(
                "wait_public", f"稿件 {bvid} 状态查询登录态失效，重读 cookies 后仍未恢复"
            )
        reloaded = True
        log(f"稿件 {bvid} 状态查询登录态失效，重新读取 cookies", "WARN")
        try:
            cookies = biliapi.load_cookies(config["cookies"])
        except Exception as e:
            raise UploadError("wait_public", f"重新读取 cookies 失败: {e}") from e

    def public_result(archive, videos):
        return {
            "public_flipped": True,
            "is_only_self": False,
            "rejected": False,
            "bvid": bvid,
            "avid": archive.get("aid"),
            "cid": (videos[0] or {}).get("cid") if videos else None,
            "state": archive.get("state"),
        }

    def private_result(archive, videos):
        return {
            "public_flipped": False,
            "is_only_self": True,
            "rejected": False,
            "bvid": bvid,
            "avid": archive.get("aid"),
            "cid": (videos[0] or {}).get("cid") if videos else None,
            "state": archive.get("state"),
        }

    def rejected_result(archive, videos):
        reason = str(archive.get("reject_reason") or "").strip() or str(
            archive.get("state_desc") or ""
        ).strip()
        log(f"稿件 {bvid} 审核退回（state={archive.get('state')}）：{reason}", "WARN")
        return {
            "rejected": True,
            "reason": reason,
            "state": archive.get("state"),
            "bvid": bvid,
            "avid": archive.get("aid"),
            "cid": (videos[0] or {}).get("cid") if videos else None,
        }

    probes = 0
    while True:
        if cancel is not None and cancel.is_set():
            raise UploadError("wait_public", "等待审核被取消")

        resp = None
        try:
            resp = biliapi.get_archive_info(bvid, cookies)
        except HTTPError as e:
            if e.code == 401:
                refresh_cookies()
                continue
            log(f"稿件 {bvid} 状态查询失败 HTTP {e.code}", "WARN")
        except Exception as e:
            log(f"稿件 {bvid} 状态查询失败 {type(e).__name__}: {e}", "WARN")
        if isinstance(resp, dict) and resp.get("code") == -101:
            refresh_cookies()
            continue
        data = (resp or {}).get("data") or {}
        archive = data.get("archive") or {}
        videos = data.get("videos") or []
        state = archive.get("state")

        if _is_rejected(archive):
            return rejected_result(archive, videos)

        if state == 0 and int(archive.get("is_only_self") or 0) == 0:
            log(f"稿件 {bvid} 已公开")
            return public_result(archive, videos)

        if state in (0, -50) and not public_visible:
            log(f"稿件 {bvid} 已过审，按配置保持仅自己可见（public_visible=false）")
            return private_result(archive, videos)

        if state in (0, -50) and own_private and public_visible:
            known_returned = True if flip_returned is None else bool(flip_returned)
            if flip_attempted and known_returned:
                log(
                    f"稿件 {bvid} 上次翻公开未生效（state={state}），"
                    "本轮只复查，不再重复 edit",
                    "WARN",
                )
                raise UploadError(
                    "wait_public",
                    f"稿件 {bvid} 翻公开未生效（state={state}），需人工确认可见范围",
                    retryable=False,
                )
            if flip_attempted:
                log(
                    f"稿件 {bvid} 上次翻公开请求中断、未拿到结果（state={state}），"
                    "本轮重试一次",
                    "WARN",
                )
            if cancel is not None and cancel.is_set():
                raise UploadError("wait_public", "翻公开被取消")
            log(f"稿件 {bvid} 已过审但仍私有（state={state}），翻公开")
            if on_flip_attempt is not None:
                on_flip_attempt()
            flip = None
            try:
                flip = biliapi.set_video_visibility(bvid, False, cookies)
            except Exception as e:
                log(f"稿件 {bvid} 翻公开请求失败 {type(e).__name__}: {e}", "WARN")
            else:
                if on_flip_returned is not None:
                    on_flip_returned()
            if (flip or {}).get("code") == 0:
                check = None
                try:
                    check = biliapi.get_archive_info(bvid, cookies)
                except Exception as e:
                    log(
                        f"稿件 {bvid} 翻公开后复查失败 {type(e).__name__}: {e}", "WARN"
                    )
                check_data = (check or {}).get("data") or {}
                check_archive = check_data.get("archive") or {}
                check_videos = check_data.get("videos") or []
                if _is_rejected(check_archive):
                    return rejected_result(check_archive, check_videos)
                if (
                    check_archive.get("state") == 0
                    and int(check_archive.get("is_only_self") or 0) == 0
                ):
                    log(f"稿件 {bvid} 已公开")
                    return public_result(check_archive, check_videos)
            log(f"稿件 {bvid} 翻公开未生效，不再重复 edit", "WARN")
            if notify is not None:
                notify(
                    "视频仍未公开",
                    f"{bvid}\n审核已通过但翻公开未生效，请到创作中心确认可见范围",
                )
            raise UploadError("wait_public", f"稿件 {bvid} 翻公开未生效（state={state}）")

        probes += 1
        if max_probes is not None and probes >= max_probes:
            # 复查专用：查一次就交回去，不再在这里等满一个超时窗口。
            return {"pending": True, "bvid": bvid, "state": state}

        if monotonic() >= deadline:
            raise UploadTimeout(
                "wait_public",
                f"等待稿件 {bvid} 公开超时（{timeout // 60} 分钟）",
            )
        log(f"稿件审核中（state={state}），{interval}s 后重试")
        _wait(interval, cancel, "wait_public")
