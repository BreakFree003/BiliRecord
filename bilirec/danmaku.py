import asyncio
import contextlib
import json
import struct
import threading
import time
import zlib

import aiohttp
import brotli

from . import bili

HEADER = struct.Struct(">IHHII")

# 连接活过这么久才算“稳定”，才把退避重置回最小值
CONN_STABLE_SECONDS = 60.0
BACKOFF_MIN = 3.0
BACKOFF_MAX = 30.0
# 风控（-352/-412）时用更长的退避，避免越重试越被风控
RISK_BACKOFF_MIN = 60.0
RISK_BACKOFF_MAX = 300.0
HEARTBEAT_SECONDS = 25.0
RECV_TIMEOUT_SECONDS = 120.0


class DanmakuError(RuntimeError):
    """弹幕连接层错误，带 B 站协议 code 方便上层判断。"""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def _to_int(value, default, stats=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        if stats is not None:
            stats["parse_errors"] += 1
        return default


def _to_float(value, default, stats=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        if stats is not None:
            stats["parse_errors"] += 1
        return default


def _packet(op, body):
    return HEADER.pack(HEADER.size + len(body), HEADER.size, 1, op, 1) + body


def _unpack(data, stats):
    """解析一帧 WS 数据，yield (op, message)。

    包头里的 op 是操作码：5=消息，8=鉴权回执，3=心跳回执；只对 5/8 解析 JSON。
    任何长度/解压/JSON 异常都计入 stats["parse_errors"]，不再静默丢数据。
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) < HEADER.size:
        stats["parse_errors"] += 1
        return
    try:
        plen, hlen, ver, op, _ = HEADER.unpack_from(data)
    except struct.error:
        stats["parse_errors"] += 1
        return
    if hlen < HEADER.size or hlen > len(data) or plen < hlen:
        stats["parse_errors"] += 1
        return
    if plen > len(data):
        stats["parse_errors"] += 1
        plen = len(data)
    body = data[hlen:plen]
    try:
        if ver == 3:
            body = brotli.decompress(body)
        elif ver == 2:
            body = zlib.decompress(body)
    except Exception:
        stats["parse_errors"] += 1
        return
    if op == 8:
        try:
            yield op, json.loads(body)
        except Exception:
            stats["parse_errors"] += 1
        return
    if op != 5:
        return
    if body[:1] in (b"{", b"["):
        try:
            yield op, json.loads(body)
        except Exception:
            stats["parse_errors"] += 1
        return
    i = 0
    while i + HEADER.size <= len(body):
        try:
            slen, shlen, sver, sop, _ = HEADER.unpack_from(body, i)
        except struct.error:
            stats["parse_errors"] += 1
            return
        if slen < HEADER.size or i + slen > len(body) or shlen < HEADER.size or shlen > slen:
            stats["parse_errors"] += 1
            return
        sub = body[i + shlen:i + slen]
        try:
            if sver == 3:
                sub = brotli.decompress(sub)
            elif sver == 2:
                sub = zlib.decompress(sub)
            message = json.loads(sub)
        except Exception:
            stats["parse_errors"] += 1
            message = None
        if message is not None:
            yield sop, message
        i += slen


def _next_backoff(backoff, risk):
    """返回 (本次等待秒数, 下次退避值)。"""
    if risk:
        wait = max(backoff, RISK_BACKOFF_MIN)
        return wait, min(wait * 2, RISK_BACKOFF_MAX)
    return backoff, min(backoff * 2, BACKOFF_MAX)


def _is_stable(started_at, now, received=False):
    """连接收到过数据且持续到“稳定”阈值才算稳定；空转超时/没连上不算。"""
    return (
        received
        and started_at is not None
        and now - started_at >= CONN_STABLE_SECONDS
    )


class DanmakuRuntime:
    """一个房间一个 asyncio 循环和一个 aiohttp ClientSession。

    每条弹幕连接有自己的 WS、心跳、退避和解析状态；一个房间的同步回调即使
    被编码器背压卡住，也只冻结本房间的循环，不影响其他房间的弹幕收发。
    """

    def __init__(self, name="danmaku-loop"):
        self._name = name
        self._lock = threading.Lock()
        self._loop = None
        self._thread = None
        self._ready = threading.Event()
        self._session = None

    def ensure_started(self):
        with self._lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                self._ready.clear()
                self._loop = None
                self._thread = threading.Thread(
                    target=self._run, name=self._name, daemon=True)
                self._thread.start()
        if not self._ready.wait(5.0) or self._loop is None:
            raise RuntimeError("danmaku loop 没起来")

    def _run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    def submit(self, coro):
        self.ensure_started()
        if self._loop is None:
            raise RuntimeError("danmaku loop 没起来")
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def stop(self, timeout=1.0):
        with self._lock:
            loop, thread, session = self._loop, self._thread, self._session
            self._loop = None
            self._thread = None
            self._session = None
            self._ready.clear()
        if loop is None:
            return True
        if not loop.is_closed():
            if session is not None and not session.closed:
                async def close_session():
                    await session.close()

                try:
                    asyncio.run_coroutine_threadsafe(
                        close_session(), loop).result(timeout=0.5)
                except Exception:
                    pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            return not thread.is_alive()
        return True

    async def session(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={
                    "User-Agent": bili.UA,
                    "Origin": "https://live.bilibili.com",
                    "Referer": "https://live.bilibili.com/",
                },
                connector=aiohttp.TCPConnector(limit=100, ttl_dns_cache=300),
            )
        return self._session


DANMAKU_RUNTIME = DanmakuRuntime()


class DanmakuClient:
    def __init__(self, room_id, on_event, on_error=None, cookies_path=None, sessdata=None,
                 on_info=None, session_key=None, runtime=None):
        self._room = room_id
        self._on_event = on_event
        self._on_error = on_error or (lambda msg: None)
        self._on_info = on_info or (lambda msg: None)
        self._cookies_path = cookies_path
        self._sessdata = sessdata
        self._session_key = room_id if session_key is None else session_key
        self._runtime = runtime if runtime is not None else DANMAKU_RUNTIME
        self.uid = 0
        self._stopped = threading.Event()
        self._loop = None
        self._task = None
        self._ws = None
        self._host_idx = 0
        self._login_checked = False
        self._future = None
        self.stats = {
            "parse_errors": 0, "reconnects": 0,
        }

    def start(self):
        self._future = self._runtime.submit(self._main())

    def stop(self):
        self._stopped.set()
        future = self._future
        if future is not None:
            future.cancel()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._abort)
            except RuntimeError:
                pass
        if self._runtime is not DANMAKU_RUNTIME:
            self._runtime.stop()

    @staticmethod
    async def _close_ws(ws):
        with contextlib.suppress(Exception):
            await ws.close()

    def _abort(self):
        """在事件循环线程里执行：关掉 ws 并取消主任务，打断阻塞的 receive/sleep。"""
        ws = self._ws
        if ws is not None and not ws.closed:
            try:
                asyncio.ensure_future(self._close_ws(ws))
            except Exception:
                pass
        task = self._task
        if task is not None and not task.done():
            task.cancel()

    async def _check_login(self, session):
        if self._login_checked:
            return
        try:
            uid, code = await asyncio.to_thread(bili.my_uid_status, session)
        except Exception as e:
            self._on_error(
                f"danmaku: 登录态检查失败（网络异常）{type(e).__name__}: {e}，本轮按游客处理"
            )
            return
        self._login_checked = True
        self.uid = uid
        if uid:
            self._on_info(f"danmaku: uid={uid}（已登录）")
        elif code == -101:
            self._on_error("danmaku: cookie 未登录或已过期（nav -101），弹幕会被抽样")
        else:
            self._on_error(f"danmaku: 未登录（nav code={code}），弹幕会被抽样")

    async def _main(self):
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        session = None
        backoff = BACKOFF_MIN
        while not self._stopped.is_set():
            started_at = None
            risk = False
            try:
                if session is None:
                    session = await asyncio.to_thread(
                        bili.shared_session, self._cookies_path,
                        self._sessdata, room_id=self._session_key
                    )
                await self._check_login(session)
                hosts, token = await asyncio.to_thread(
                    bili.danmu_conf, session, self._room
                )
                if not hosts:
                    raise bili.BiliError("getDanmuInfo: 空 host_list")
                host = hosts[self._host_idx % len(hosts)]
                cookies = {c.name: c.value for c in session.cookies}
                started_at = time.monotonic()
                outcome, received = await self._connect(host, token, cookies)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                code = getattr(e, "code", None)
                risk = code in bili.RISK_CODES
                self._host_idx += 1
                if risk:
                    self._on_error(
                        f"danmaku: 风控（code={code}），清缓存后换节点，延长退避: {e}"
                    )
                else:
                    self._on_error(f"danmaku: {type(e).__name__}: {e}")
            else:
                if outcome == "stopped" or self._stopped.is_set():
                    break
                if outcome not in ("timeout", "heartbeat") and _is_stable(
                    started_at, time.monotonic(), received
                ):
                    backoff = BACKOFF_MIN
                    self._host_idx = 0
                else:
                    self._host_idx += 1
            if self._stopped.is_set():
                break
            self.stats["reconnects"] += 1
            wait, backoff = _next_backoff(backoff, risk)
            self._on_error(f"danmaku: {wait:.0f}s 后重连（host 序号 {self._host_idx}）")
            await asyncio.sleep(wait)

    def _check_auth(self, payload):
        code = 0
        if isinstance(payload, dict):
            code = _to_int(payload.get("code"), 0, self.stats)
        if code == 0:
            return
        # 鉴权失败要计入 stats，否则统计里看不出来
        self.stats["parse_errors"] += 1
        raise DanmakuError(f"danmaku: 鉴权失败 code={code}", code=code)

    async def _connect(self, host, token, cookies):
        url = f"wss://{host['host']}:{host['wss_port']}/sub"
        headers = {
            "User-Agent": bili.UA,
            "Origin": "https://live.bilibili.com",
            "Referer": "https://live.bilibili.com/",
        }
        auth = json.dumps(
            {
                "uid": self.uid,
                "roomid": self._room,
                "protover": 3,
                "platform": "web",
                "type": 2,
                "key": token,
            }
        ).encode()
        http = await self._runtime.session()
        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        received = False
        self._hb_failed = False
        async with http.ws_connect(url, headers=headers, heartbeat=None, max_msg_size=0) as ws:
            self._ws = ws
            await ws.send_bytes(_packet(7, auth))
            hb = asyncio.create_task(self._heartbeat(ws))
            try:
                while not self._stopped.is_set():
                    try:
                        msg = await asyncio.wait_for(
                            ws.receive(), timeout=RECV_TIMEOUT_SECONDS
                        )
                    except TimeoutError:
                        self._on_error("danmaku: 120s 没有数据，重连")
                        return "timeout", received
                    if msg.type != aiohttp.WSMsgType.BINARY:
                        if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            if self._hb_failed:
                                return "heartbeat", received
                            return "closed", received
                        continue
                    received = True
                    for op, m in _unpack(msg.data, self.stats):
                        if op == 8:
                            self._check_auth(m)
                            continue
                        try:
                            self._dispatch(m)
                        except DanmakuError:
                            raise
                        except Exception:
                            self.stats["parse_errors"] += 1
            finally:
                self._ws = None
                hb.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.gather(hb, return_exceptions=True)
        if self._hb_failed:
            return "heartbeat", received
        return "stopped", received

    async def _heartbeat(self, ws):
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_SECONDS)
                await ws.send_bytes(_packet(2, b""))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # 心跳发不出去说明连接已经坏了，主动关 ws 让主循环立刻退出
            self._hb_failed = True
            self._on_error(f"danmaku: 心跳发送失败 {type(e).__name__}: {e}，主动断开重连")
            with contextlib.suppress(Exception):
                await ws.close()

    def _dispatch(self, m):
        if not isinstance(m, dict):
            return
        cmd = m.get("cmd")
        if not isinstance(cmd, str) or not cmd:
            return
        if cmd.startswith("DANMU_MSG"):
            self._danmaku(m)
        elif cmd == "SUPER_CHAT_MESSAGE":
            self._super_chat(m)

    def _danmaku(self, m):
        info = m.get("info")
        if not isinstance(info, list) or len(info) < 2 or not isinstance(info[0], list):
            self.stats["parse_errors"] += 1
            return
        text = str(info[1]).strip()
        if not text:
            return
        meta = info[0]
        uid = 0
        if len(info) > 2 and isinstance(info[2], list) and info[2]:
            uid = _to_int(info[2][0], 0, self.stats)
        self._on_event(
            {
                "kind": "danmaku",
                "text": text,
                "mode": _to_int(meta[1], 1, self.stats) if len(meta) > 1 else 1,
                "size": _to_int(meta[2], 25, self.stats) if len(meta) > 2 else 25,
                "color": _to_int(meta[3], 0xFFFFFF, self.stats) if len(meta) > 3 else 0xFFFFFF,
                "ts": _to_int(meta[4], 0, self.stats) if len(meta) > 4 else 0,  # info[0][4]，毫秒
                "uid": uid,  # info[2][0]
            }
        )

    def _super_chat(self, m):
        d = m.get("data") or {}
        if not isinstance(d, dict):
            self.stats["parse_errors"] += 1
            return
        text = str(d.get("message") or "").strip()
        if not text:
            return
        user = d.get("user_info") or {}
        if not isinstance(user, dict):
            user = {}
        self._on_event(
            {
                "kind": "sc",
                "uname": str(user.get("uname") or "观众"),
                "text": text,
                "price": _to_int(d.get("price"), 0, self.stats),
                "duration": _to_float(d.get("time"), 60.0, self.stats),
                "top": str(d.get("background_color") or ""),
                "bottom": str(d.get("background_bottom_color") or ""),
            }
        )
