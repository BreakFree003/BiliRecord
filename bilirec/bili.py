import logging
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo

    _CST = ZoneInfo("Asia/Shanghai")
except Exception:
    _CST = timezone(timedelta(hours=8))

import requests

from . import wbi as wbi_mod

logger = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REFERER = "https://live.bilibili.com/"


SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
ROOM_URL = "https://api.live.bilibili.com/room/v1/Room/get_info"
ANCHOR_URL = "https://api.live.bilibili.com/live_user/v1/UserInfo/get_anchor_in_room"
PLAY_URL_V2 = "https://api.live.bilibili.com/xlive/web-room/v2/index/getRoomPlayInfo"
PLAY_URL = "https://api.live.bilibili.com/room/v1/Room/playUrl"
DANMU_INFO_URL = "https://api.live.bilibili.com/xlive/web-room/v1/index/getDanmuInfo"
PLAY_QNS = (400, 250, 10000)

# 风控/拒绝服务类返回码：需要换 wbi key 和 buvid 再重试
RISK_CODES = frozenset((-352, -412))


class BiliError(RuntimeError):
    """B 站接口错误，带上请求上下文方便定位（url/status/code/body）。"""

    def __init__(self, message, *, url="", status=None, code=None, body=""):
        super().__init__(message)
        self.url = url
        self.status = status
        self.code = code
        self.body = body


def _api_error(name, url, payload, status=None):
    code = msg = None
    if isinstance(payload, dict):
        code = payload.get("code")
        msg = payload.get("message") or payload.get("msg")
    return BiliError(f"{name}: {code} {msg}", url=url, status=status, code=code)


def _body_snippet(resp, limit=200):
    try:
        text = (resp.text or "").strip().replace("\n", " ").replace("\r", " ")
    except Exception:
        return ""
    return text[:limit]


def _try_json(resp):
    try:
        return resp.json()
    except ValueError:
        return None


def _get_json(s, url, params=None, timeout=10, what=""):
    """GET 并解析 JSON：校验 HTTP 状态与 Content-Type，异常统一成 BiliError。

    timeout 是含等 session 锁和请求本身的总上限。每个房间用自己的 Session 和锁，
    只有同一个 session 的并发请求才需要串行；等锁计入本次请求超时。
    """
    name = what or url
    wait = float(timeout) if timeout is not None else 10.0
    deadline = time.monotonic() + max(0.0, wait)
    lock = _session_lock(s)
    acquired = lock.acquire(timeout=max(0.0, wait))
    if not acquired:
        raise BiliError(f"{name}: 等请求锁超时（{wait:g}s）", url=url)
    try:
        remaining = max(0.01, deadline - time.monotonic())
        resp = s.get(url, params=params, timeout=remaining)
    except requests.RequestException as e:
        raise BiliError(f"{name}: 请求失败 {type(e).__name__}: {e}", url=url) from e
    finally:
        lock.release()
    status = resp.status_code
    ctype = resp.headers.get("Content-Type", "") or ""
    if status != 200:
        body = _body_snippet(resp)
        payload = _try_json(resp)
        code = payload.get("code") if isinstance(payload, dict) else None
        raise BiliError(
            f"{name}: HTTP {status} Content-Type={ctype!r} {body}",
            url=url, status=status, code=code, body=body,
        )
    if "json" not in ctype.lower():
        logger.warning("%s: Content-Type 不是 JSON: %r（仍尝试解析）", name, ctype)
    try:
        payload = resp.json()
    except ValueError as e:
        body = _body_snippet(resp)
        raise BiliError(
            f"{name}: 返回非 JSON（HTTP {status} Content-Type={ctype!r}）{body}",
            url=url, status=status, body=body,
        ) from e
    if not isinstance(payload, dict):
        raise BiliError(
            f"{name}: JSON 顶层不是对象（{type(payload).__name__}）", url=url, status=status
        )
    return payload


def _bili_domain(domain):
    domain = (domain or "").lstrip(".").lower()
    return domain == "bilibili.com" or domain.endswith(".bilibili.com")


def _load_cookies(s, path):
    loaded = skipped = 0
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            if line.startswith("#HttpOnly_"):
                # 浏览器导出的 HttpOnly cookie 行（SESSDATA 就是这种）被加了前缀
                line = line[len("#HttpOnly_"):]
            elif line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) < 7:
                skipped += 1
                continue
            domain, _, _, _, _, name, value = fields[:7]
            if not _bili_domain(domain):
                skipped += 1
                continue
            s.cookies.set(name, value, domain=".bilibili.com")
            loaded += 1
    if skipped:
        logger.warning(
            "cookies: %s 载入 %d 条，跳过 %d 行（格式不对或域名不匹配）",
            path, loaded, skipped,
        )
    if not loaded:
        logger.warning(
            "cookies: %s 里没有 bilibili.com 的 cookie，SESSDATA 缺失会按游客跑",
            path,
        )


def refresh_buvid(s):
    """重新拉取 buvid3/buvid4（风控后换设备指纹用）。"""
    with _session_lock(s):
        spi = _get_json(s, SPI_URL, what="spi")
        if spi.get("code") != 0:
            raise _api_error("spi", SPI_URL, spi, status=200)
        data = spi.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        b3 = data.get("b_3") or data.get("buvid3")
        b4 = data.get("b_4") or data.get("buvid4")
        if not b3:
            raise BiliError(
                "spi: 响应缺少 buvid3", url=SPI_URL, status=200, code=spi.get("code")
            )
        # 浏览器 cookies 里可能已有旧 buvid3/4；换指纹前连同其他 domain 的条目
        # 一起清掉，否则请求会同时带两个 buvid，风控后重试等于没换。
        for cookie in list(s.cookies):
            if cookie.name in ("buvid3", "buvid4"):
                try:
                    s.cookies.clear(cookie.domain, cookie.path, cookie.name)
                except KeyError:
                    pass
        s.cookies.set("buvid3", b3, domain=".bilibili.com")
        if b4:
            s.cookies.set("buvid4", b4, domain=".bilibili.com")


_FALLBACK_SESSION_LOCK = threading.RLock()
_ROOM_SESSIONS = {}
_ROOM_SESSIONS_LOCK = threading.Lock()


def _session_lock(s):
    """每个 Session 自带一把锁；外部构造的旧 session 退回兜底锁。"""
    return getattr(s, "_bilirec_lock", _FALLBACK_SESSION_LOCK)


def shared_session(cookies_path=None, sessdata=None, *, room_id):
    """拿这个房间的 requests.Session：拉流、探测和弹幕复用同一个。

    按房间隔离 Session 和请求锁，一个房间接口慢不会堵住另一个房间。
    """
    key = (room_id, cookies_path, sessdata)
    with _ROOM_SESSIONS_LOCK:
        existing = _ROOM_SESSIONS.get(key)
    if existing is not None:
        return existing
    created = session(cookies_path, sessdata)
    with _ROOM_SESSIONS_LOCK:
        existing = _ROOM_SESSIONS.get(key)
        if existing is not None:
            created.close()
            return existing
        _ROOM_SESSIONS[key] = created
        return created


def reset_shared_session():
    with _ROOM_SESSIONS_LOCK:
        rooms = list(_ROOM_SESSIONS.values())
        _ROOM_SESSIONS.clear()
    for s in rooms:
        try:
            s.close()
        except Exception:
            pass


def session(cookies_path=None, sessdata=None):
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": REFERER})
    s._bilirec_lock = threading.RLock()
    # 先载入 cookies 再取新 buvid：反过来的话，cookies 里的旧 buvid 会覆盖刚
    # 取到的新指纹（或留下两个同名 cookie）。
    if cookies_path:
        _load_cookies(s, cookies_path)
    if sessdata:
        s.cookies.set("SESSDATA", sessdata, domain=".bilibili.com")
    refresh_buvid(s)
    return s


def my_uid_status(s):
    """返回 (uid, nav_code)：uid>0 已登录；nav_code=-101 表示未登录/cookie 失效。

    网络、HTTP、解析错误会抛 BiliError，调用方可以据此区分“cookie 过期”和“网络抖动”。
    """
    nav = _get_json(s, NAV_URL, what="nav")
    data = nav.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    uid = 0
    try:
        uid = int(data.get("mid") or 0)
    except (TypeError, ValueError):
        uid = 0
    return uid, nav.get("code")


def _wbi_key(url, what):
    name = (url or "").rsplit("/", 1)[-1].split(".")[0]
    if not name:
        raise BiliError(f"{what}: wbi_img 字段格式异常: {url!r}", url=NAV_URL)
    return name


def _invalidate_wbi(s):
    """只清这个房间 Session 的 WBI key，并递增代次阻止在途 NAV 写回旧值。"""
    try:
        del s._bilirec_wbi
    except AttributeError:
        pass
    try:
        s._bilirec_wbi_gen = getattr(s, "_bilirec_wbi_gen", 0) + 1
    except Exception:
        pass


def _mixin(s):
    try:
        cached = getattr(s, "_bilirec_wbi", None)
    except Exception:
        cached = None
    if cached and time.time() - cached[0] < 1800:
        return cached[1]
    gen = getattr(s, "_bilirec_wbi_gen", 0)
    nav = _get_json(s, NAV_URL, what="nav(wbi)")
    data = nav.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    img = data.get("wbi_img") or {}
    if not isinstance(img, dict) or not img.get("img_url") or not img.get("sub_url"):
        code = nav.get("code")
        _invalidate_wbi(s)
        raise BiliError(
            f"nav(wbi): {code} {nav.get('message')}（没有 wbi_img，可能被风控或接口变更）",
            url=NAV_URL, status=200, code=code,
        )
    raw = _wbi_key(img["img_url"], "nav(wbi)") + _wbi_key(img["sub_url"], "nav(wbi)")
    mixin = wbi_mod.mixin_key(raw)
    if getattr(s, "_bilirec_wbi_gen", 0) == gen:
        try:
            s._bilirec_wbi = (time.time(), mixin)
        except Exception:
            pass
    return mixin


def _wbi_get(s, url, params, what=""):
    return _get_json(s, url, params=wbi_mod.sign_params(params, _mixin(s)), what=what)


def _live_time_epoch(raw):
    """把 B 站 room/get_info 的 live_time 归一成 Unix 秒；未知/零时间返回 None。

    真实接口给的是东八区时间串（如 2026-11-14 10:25:51），未开播是
    0000-00-00 00:00:00；旧响应/测试也兼容正整数 epoch。
    """
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw > 0 else None
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=_CST)
        except ValueError:
            continue
        return int(dt.timestamp())
    return None


def live_state(s, short_id, timeout=10):
    """问在不在播并取开播时间，开播时间是同一场直播的标识。

    只有明确的 0/1 才算在播状态；缺失、空 data 或类型不对按查询失败抛
    BiliError。live_time 解析成 Unix 秒，缺失、零时间或异常一律当未知返回
    None，不因此拖垮直播状态查询。
    """
    what = f"room {short_id}"
    r = _get_json(s, ROOM_URL, params={"room_id": short_id}, timeout=timeout,
                  what=what)
    if r.get("code") != 0:
        raise _api_error(what, ROOM_URL, r, status=200)
    d = r.get("data")
    if not isinstance(d, dict):
        raise BiliError(f"{what}: data 不是对象", url=ROOM_URL, status=200,
                        code=r.get("code"))
    raw = d.get("live_status")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw not in (0, 1):
        raise BiliError(f"{what}: live_status 缺失或类型不对: {raw!r}",
                        url=ROOM_URL, status=200, code=r.get("code"))
    return {"live": raw == 1,
            "live_time": _live_time_epoch(d.get("live_time"))}


def live_status(s, short_id, timeout=10):
    """只问在不在播，不取标题和主播。

    轮询用：`room()` 还要多打一次 anchor 才问得出名字，而判断下播只看
    live_status，多那一趟等于把轮询成本翻倍。只有明确的 0/1 才返回布尔值；
    缺失、空 data 或类型不对按查询失败抛 BiliError，调用方当未知处理。
    """
    return live_state(s, short_id, timeout=timeout)["live"]


def room(s, short_id, timeout=10):
    what = f"room {short_id}"
    r = _get_json(s, ROOM_URL, params={"room_id": short_id}, timeout=timeout,
                  what=what)
    if r.get("code") != 0:
        raise _api_error(what, ROOM_URL, r, status=200)
    d = r.get("data") or {}
    if not isinstance(d, dict):
        raise BiliError(f"{what}: data 不是对象", url=ROOM_URL, status=200, code=r.get("code"))
    try:
        info = {
            "room_id": d["room_id"],
            "live": d["live_status"] == 1,
            "title": d["title"],
            "anchor": str(d["uid"]),
        }
    except KeyError as e:
        raise BiliError(
            f"{what}: 响应缺少字段 {e}", url=ROOM_URL, status=200, code=r.get("code")
        ) from e
    u = _get_json(s, ANCHOR_URL, params={"roomid": d["room_id"]},
                  timeout=timeout, what="anchor")
    if u.get("code") == 0:
        udata = u.get("data") or {}
        info_data = udata.get("info") if isinstance(udata, dict) else None
        uname = (info_data or {}).get("uname") if isinstance(info_data, dict) else None
        if uname:
            info["anchor"] = uname
    return info


def _query_value(text, name):
    """从 URL/查询串里取一个参数；给 `expires`/`qn` 这种元信息用。"""
    if not isinstance(text, str) or not text:
        return None
    tail = text.split("?", 1)[1] if "?" in text else text
    try:
        values = urllib.parse.parse_qs(tail, keep_blank_values=False).get(name)
    except ValueError:
        return None
    return values[0] if values else None


def _expires_of(info, base_url=""):
    for text in (info.get("extra") or "", base_url or ""):
        raw = _query_value(text, "expires")
        if not raw:
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return 0


def parse_flv_candidates(playurl_info):
    """把 getRoomPlayInfo 的 playurl 结构拆成全部 FLV 候选。

    排序：avc 优先（我们本来就要重编码成 H.264），同 codec 内非 mcdn 优先，
    mcdn 放最后；同 host:port 只留第一条。返回项：
    {"url", "host", "expires", "qn"}，qn 是 CDN 实际给的档位（请求 400 可能给 250）。
    """
    streams = ((playurl_info or {}).get("stream") or [])
    codecs = []
    for stream in streams:
        for fmt in stream.get("format") or []:
            if fmt.get("format_name") != "flv":
                continue
            for codec in fmt.get("codec") or []:
                codecs.append(codec)
    if not codecs:
        return []
    codecs.sort(key=lambda c: 0 if c.get("codec_name") == "avc" else 1)
    out = []
    seen = set()
    for codec in codecs:
        base = codec.get("base_url") or ""
        infos = [i for i in codec.get("url_info") or [] if i.get("host") and i.get("extra")]
        infos.sort(key=lambda i: 1 if "mcdn" in (i.get("host") or "") else 0)
        for info in infos:
            url = f"{info['host']}{base}{info['extra']}"
            try:
                netloc = urllib.parse.urlparse(url).netloc
            except ValueError:
                netloc = info["host"]
            if netloc in seen:
                continue
            seen.add(netloc)
            qn = _query_value(info.get("extra") or "", "qn") or _query_value(url, "qn")
            try:
                qn = int(qn) if qn else 0
            except (TypeError, ValueError):
                qn = 0
            out.append({
                "url": url,
                "host": netloc,
                "expires": _expires_of(info, base),
                "qn": qn,
            })
    return out


def _pick_flv_url(playurl_info):
    """旧接口：只取第一个候选，保留给现有调用和测试。"""
    candidates = parse_flv_candidates(playurl_info)
    return candidates[0]["url"] if candidates else None


def _playurl_v2(s, room_id, qn, timeout=10):
    return _get_json(
        s, PLAY_URL_V2,
        params={"room_id": room_id, "qn": qn, "platform": "web",
                "protocol": "0,1", "format": "0,1,2", "codec": "0,1",
                "ptype": 8, "dolby": 5},
        timeout=timeout, what="playUrlV2",
    )


def flv_available(s, room_id, qns=PLAY_QNS, timeout=3.0):
    """这一档接口是否还有可录的 FLV。

    True=有 FLV；False=接口正常但只有 HLS/其它容器（舰长/大航海直播）；None=查不清。
    只有接口明确返回非空格式且没有 flv 才判 False，网络/解析失败一律交给调用方
    按未知继续重连，避免把源站抽风误判成下播。
    """
    saw_formats = False
    for qn in qns:
        try:
            r = _playurl_v2(s, room_id, qn, timeout=timeout)
        except Exception as e:
            logger.warning("检查 FLV 可录性失败（qn=%s）: %s", qn, e)
            return None
        if r.get("code") != 0:
            continue
        info = ((r.get("data") or {}).get("playurl_info") or {}).get("playurl") or {}
        formats = {
            fmt.get("format_name")
            for stream in (info.get("stream") or [])
            for fmt in (stream.get("format") or [])
        }
        if "flv" in formats:
            return True
        if formats:
            saw_formats = True
    return False if saw_formats else None


def play_url_candidates(s, room_id, qn=10000, fresh=False, timeout=10):
    """拿一档画质的全部 FLV 候选，返回列表副本。

    候选缓存、过期过滤与 host 轮换唯一归 NativeRoom 的候选池；这里每次直接请求
    接口。`fresh` 仅为兼容旧调用保留。
    """
    candidates = []
    try:
        r = _playurl_v2(s, room_id, qn, timeout=timeout)
        if r.get("code") == 0:
            info = ((r.get("data") or {}).get("playurl_info") or {}).get("playurl") or {}
            candidates = parse_flv_candidates(info)
    except Exception as e:
        logger.warning("getRoomPlayInfo 失败（%s），退回 v1 playUrl", e)

    if not candidates:
        # v1 兜底：qn 必须透传请求值（原来写死 250，会静默降画质还不记账）
        r = _get_json(
            s, PLAY_URL,
            params={"cid": room_id, "qn": qn, "platform": "web"},
            timeout=timeout, what="playUrl",
        )
        if r.get("code") != 0:
            raise _api_error("playUrl", PLAY_URL, r, status=200)
        d = r.get("data") or {}
        durl = d.get("durl") if isinstance(d, dict) else None
        if not durl or not isinstance(durl, list) or not isinstance(durl[0], dict):
            raise BiliError("playUrl: 响应缺少 durl", url=PLAY_URL, status=200,
                            code=r.get("code"))
        url = durl[0].get("url")
        if not url:
            raise BiliError("playUrl: durl[0] 没有 url", url=PLAY_URL,
                            status=200, code=r.get("code"))
        served_qn = _query_value(url, "qn")
        try:
            served_qn = int(served_qn) if served_qn else 0
        except (TypeError, ValueError):
            served_qn = 0
        candidates = [{
            "url": url,
            "host": urllib.parse.urlparse(url).netloc,
            "expires": _expires_of({"extra": url}, ""),
            "qn": served_qn,
        }]

    return [dict(item) for item in candidates]


def play_url(s, room_id, qn=10000, fresh=False, timeout=10):
    """拿直播 FLV 地址（单条）：优先 v2 getRoomPlayInfo，失败再退回 v1 playUrl。

    qn 是画质档位：10000 原画、400 蓝光(1080p30)、250 超清(720p30)。
    需要全部 CDN 候选时用 play_url_candidates。
    """
    candidates = play_url_candidates(s, room_id, qn=qn, fresh=fresh,
                                     timeout=timeout)
    return candidates[0]["url"]


def _risk_retry(s, code):
    """风控：清本房间 wbi 缓存、重取 buvid，让调用方重试一次。"""
    logger.warning("getDanmuInfo 风控(%s)，清 wbi 缓存并重取 buvid 后重试", code)
    _invalidate_wbi(s)
    try:
        refresh_buvid(s)
    except BiliError as e:
        logger.warning("风控后刷新 buvid 失败: %s", e)


def danmu_conf(s, room_id):
    """取弹幕服务器和 token；-352/-412 时换 wbi key、重取 buvid 后重试一次。"""
    url = DANMU_INFO_URL
    params = {"id": room_id, "type": 0}
    last = None
    for attempt in range(2):
        try:
            r = _wbi_get(s, url, params, what="getDanmuInfo")
        except BiliError as e:
            if e.code not in RISK_CODES or attempt:
                raise
            last = e
            _risk_retry(s, e.code)
            continue
        code = r.get("code")
        if code == 0:
            d = r.get("data") or {}
            hosts = d.get("host_list") if isinstance(d, dict) else None
            token = d.get("token") if isinstance(d, dict) else None
            if not hosts or not token:
                raise BiliError(
                    "getDanmuInfo: 响应缺少 host_list/token",
                    url=url, status=200, code=code,
                )
            return hosts, token
        if code in RISK_CODES and attempt == 0:
            _risk_retry(s, code)
            continue
        raise _api_error("getDanmuInfo", url, r, status=200)
    raise last if last is not None else BiliError(
        "getDanmuInfo: 风控重试后仍失败", url=url
    )
