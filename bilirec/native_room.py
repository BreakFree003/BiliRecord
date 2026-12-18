"""单房间原生录制：Python 解封装/弹幕，原生进程解码、合成、编码、封装。"""

import argparse
import errno
import os
import re
import resource
import subprocess
import sys
import threading
import time
import urllib.parse

from . import bili, config
from .log import log, setup
from .native_encoder import NativeEncoder

# 断流后立刻查一次直播状态，不是 live 就当场收尾，不等。
# 查一次接口就能定：网页版的「未开播」用的就是这个 live_status。隔 2 秒再确认一次
# 只是防接口瞬时抽风，不是拖着不下判断。两次都非 live 才收。
# OFFLINE_CHECK_INTERVAL 只在「查到了还在播」时起作用：那时候没必要每个重试都打接口。
OFFLINE_CHECK_INTERVAL = 15.0

# 录制泵的刷盘间隔：只在泵线程里做，封口主路径不做大文件同步。
FSYNC_INTERVAL = 5.0
OFFLINE_CONFIRM_DELAY = 2.0

# 换地址是重连关键路径：总预算含房间号解析、v2/v1 和三档 qn 回退，不能在每档
# 各等满默认超时。刷新失败保留旧候选，且至少间隔这么久才再打一次接口。
URL_REFRESH_BUDGET_SECONDS = 5.0
URL_REFRESH_MIN_INTERVAL = 5.0
URL_CANDIDATE_EXPIRY_MARGIN_SECONDS = 30.0

# 实验确认 rw_timeout 不约束 TCP 连接建立；PyAV 19 的 timeout=(open, read) 通过
# interrupt callback 同时约束建连/握手/find_stream_info 和后续 demux 读取。
# 3 个无响应候选各 3 秒，加两次失败后的 1 秒重试间隔，总计约 11 秒。
OPEN_TIMEOUT_SECONDS = 3.0
READ_TIMEOUT_SECONDS = 8.0

# 只有共享磁盘写不进去（写满、配额、只读挂载）才让 daemon 暂停所有房间；
# EMFILE/EACCES/ENAMETOOLONG 等单文件错误只收掉本房间，不能牵连其他房间。
_GLOBAL_DISK_ERRNOS = frozenset(
    n for n in (getattr(errno, "ENOSPC", None),
                getattr(errno, "EDQUOT", None),
                getattr(errno, "EROFS", None))
    if n is not None
)

# 直播 CDN 常把一两秒的数据攒成突发再发，包到达间隔超过 1 秒是正常现象。
# 这种突发间隔必须继续推进输出时钟；只有远超突发的停顿（长断流/系统休眠）
# 才重定音频时钟。原生侧的 pacingResyncGapMs 用同一口径。
MEDIA_CLOCK_RESYNC_GAP_MS = 10_000.0

# zc_pipe 连续失败阈值同口径：连续 90 帧解不出（约 3 秒，高于 60 帧 GOP 的
# 参考链恢复窗口）或连续 30 帧编不出/写不出即按 fatal 处理。收尾 stats 再兜底
# 一次：旧二进制或未及 exit 3 的场次，失败帧占多数也不能按正常场封口。
ENC_DECODE_FAIL_LIMIT = 90
ENC_ENCODE_FAIL_LIMIT = 30


def _parse_encoder_stats(text):
    """从 zc_pipe stderr 取最后一行收尾 stats；没有或格式不认识就返回空。"""
    for line in reversed(text.splitlines()):
        if not line.startswith("frames="):
            continue
        stats = {}
        for item in line.split():
            key, sep, value = item.partition("=")
            if not sep:
                continue
            try:
                stats[key] = int(value)
            except ValueError:
                continue
        return stats
    return {}


class NativeRoom:
    def __init__(self, room, out, duration=0.0, url=None, cookies=None, sessdata=None,
                 max_danmaku=0, preview=False, port=19170, preview_host="127.0.0.1",
                 bitrate=None, remark=None,
                 notify=None, on_sealed=None, cancel=None,
                 output_width=None, output_height=None, output_fps=None,
                 record_dir=None):
        self.room = room
        self._danmaku_room = room
        self.out = out
        self.duration = duration
        self.url = url
        self._fixed_url = url is not None
        self.cookies = cookies
        self.sessdata = sessdata
        self.enc = None
        self.remark = remark or str(room)
        self.notify = notify
        # 封口成功后回调，由 daemon 接上后处理。参数是一个 info 字典，字段和
        # 下游 workflow 要的一致（file/room/started/duration）。
        self.on_sealed = on_sealed
        # 复播时 daemon 用这个事件让上一场的后处理尽快收手（接口先加，接线见
        # daemon；传进 workflow 的 cancel 检查点）。
        self.cancel = cancel
        # 预览：把原生进程吐出的 FLV 字节同时喂给预览服务，手机/浏览器能直接看
        # 零拷贝这条链路的真实画面，排查花屏/残影时不用先录完再拷出来。
        self.preview = preview
        self.port = port
        self.preview_host = preview_host or "127.0.0.1"
        self.bitrate = bitrate
        # 输出画布固定尺寸；None 表示跟随第一路源的尺寸（测试/本地回放用）。
        # daemon/CLI 默认传 1920x1080@30，源中途变分辨率/帧率也不切文件。
        self._out_width = int(output_width) if output_width else None
        self._out_height = int(output_height) if output_height else None
        self._out_fps = int(output_fps) if output_fps else None
        self._canvas = None
        self.source = None
        self.server = None
        self.max_danmaku = int(max_danmaku)
        # 渲染层依赖 numpy/PIL，首次访问或真正开播时才创建；空闲 daemon 不加载。
        self._layer = None
        self.dm = None
        self._stop = threading.Event()
        self._packets = 0
        self._reconnects = 0
        self._offline_hits = 0
        self._reconnecting = False
        self._started = 0.0
        self._started_wall = 0.0
        self._salvaged = False
        self._outage_started = None
        self._outage_metrics = None
        self._last_open = None
        self._outage_lock = threading.Lock()
        self._outages = []
        self._candidates = []
        self._candidate_index = -1
        self._failed_candidates = set()
        self._last_refresh_attempt = 0.0
        self._refresh_failed = False
        self._room_resolved = False
        self._pump_thread = None
        self._params = None
        self._last_offline_check = 0.0
        self._probing = False
        self._probe_lock = threading.Lock()
        self._probe_generation = 0
        self._ended_by_offline = False
        self._enc_stats = {}
        self._bytes = 0
        self._danmaku_events = 0
        # 进入发送流程的弹幕条数（含重复文本）；PATCH 次数与字节另计。
        self._danmaku_patches = 0
        self._patch_sends = 0
        self._patch_bytes = 0
        self._sc_events = 0
        self._cards_on = set()
        self._card_patches = {}
        self._card_sent = {}
        self._source_fps = 30
        self._fps = 30
        self._global_base = None
        self._conn_base = None
        self._conn_ready = False
        self._video_out_ms = 0
        self._video_sent = 0
        self._media_clock = 0.0
        self._media_last = None

        # 直播源按墙钟限帧率；本地文件（测试、样片）没有实时节奏，按源 pts 放行
        self._paced = True
        self._audio_clock = None
        self._audio_step_ms_value = 1024.0 * 1000 / 48000.0
        self._completed = False
        # 编码器/泵线程死掉时记原因：这一场不能再按成功产物封口。
        self._fatal = ""
        # 同一个房间用 live_time 把 worker 重启前后的录制接成同一场、同一个文件。
        self._record_dir = record_dir
        self._session_mode = bool(record_dir)
        self._resume = False
        self._append_offset = 0
        self._live_time = None
        self._duration_ended = False
        self._interrupted = False
        self._session_switched = False
        # 时长口径：能按文件算出来就是 "file"，读不出就是 "unknown"（不拿墙钟顶替）。
        self._duration_source = "unknown"
        # 泵线程写盘失败时置位，daemon 靠它判断「不能继续写」，剩余空间未必变。
        self._disk_full = threading.Event()
        self._blocked = threading.Event()
        self._pump_error = None
        self._last_packet_at = 0.0
        self._last_packet_wall = 0.0
        self._container = None
        self._state_cond = threading.Condition()
        self._frame_cond = threading.Condition()

    @property
    def layer(self):
        if self._layer is None:
            self._layer = self._new_layer(1920, 1080, 1.5)
        return self._layer

    @layer.setter
    def layer(self, value):
        self._layer = value

    def _new_layer(self, width, height, scale):
        # 只在真正开播时加载 numpy/PIL；空闲 daemon 不占这份常驻内存。
        from .render import DanmakuLayer

        return DanmakuLayer(width, height,
                             max_active=self.max_danmaku, scale=scale)

    def _start_danmaku(self):
        """开播时按需加载 aiohttp/brotli 等弹幕依赖；失败只关弹幕，不挡录制。"""
        if os.environ.get("BILIREC_TEST_NO_DANMAKU") == "1":
            return
        dm = None
        try:
            from .danmaku import DanmakuClient, DanmakuRuntime

            dm = DanmakuClient(
                self._danmaku_room, self._on_event,
                on_error=lambda m: log(m, "WARN"),
                on_info=lambda m: log(m, "INFO"),
                cookies_path=self.cookies,
                sessdata=self.sessdata,
                session_key=self.room,
                runtime=DanmakuRuntime(name=f"danmaku-{self.room}"))
        except Exception as e:
            log(f"native: 弹幕没起来（{type(e).__name__}: {e}），"
                "这一场不开弹幕", "WARN")
            return
        try:
            dm.start()
        except Exception as e:
            log(f"native: 弹幕没起来（{type(e).__name__}: {e}），"
                "这一场不开弹幕", "WARN")
            try:
                dm.stop()
            except Exception:
                pass
        else:
            self.dm = dm

    def _session(self):
        return bili.shared_session(self.cookies, self.sessdata,
                                   room_id=self.room)

    @staticmethod
    def _host_of(url):
        if not url:
            return "-"
        try:
            return urllib.parse.urlparse(str(url)).netloc or "-"
        except ValueError:
            return "-"

    @staticmethod
    def _reason_code(reason):
        if reason.startswith("打开源失败"):
            return "open_failed"
        if reason.startswith("源结束"):
            return "eof"
        if reason.startswith("源断开"):
            return "source_error"
        return "disconnect"

    def _candidate_label(self):
        if 0 <= self._candidate_index < len(self._candidates):
            index = self._candidate_index + 1
        else:
            index = 0
        return f"{self._host_of(self.url)}#{index}"

    @staticmethod
    def _candidate_expired(candidate, now=None):
        """expires=0 视为未知而不是立即过期；其余按自身过期时间留出余量。"""
        try:
            expires = float(candidate.get("expires") or 0)
        except (TypeError, ValueError):
            expires = 0.0
        if expires <= 0:
            return False
        now = time.time() if now is None else now
        return now + URL_CANDIDATE_EXPIRY_MARGIN_SECONDS >= expires

    def _resolve_room(self, session, deadline):
        if self._room_resolved:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0.1:
            return
        try:
            info = bili.room(session, self.room,
                             timeout=min(remaining / 2.0, 1.5))
        except Exception as e:
            level = "WARN"
            with self._outage_lock:
                metrics = self._outage_metrics
                if metrics is not None:
                    metrics["room_failures"] += 1
                    if metrics["room_failures"] > 1:
                        level = "INFO"
            log(f"native: 解析真实房间号失败 {type(e).__name__}: {e}，"
                f"继续用房间号 {self.room}", level)
            return
        real = int(info.get("room_id") or 0) if isinstance(info, dict) else 0
        if real:
            self._danmaku_room = real
            self._room_resolved = True

    def _fetch_urls(self, fresh=False, budget=URL_REFRESH_BUDGET_SECONDS,
                    track_refresh=True):
        """在总预算内取一档可用的全部候选，按 qn 400→250→10000 回退。"""
        started = time.monotonic()
        if track_refresh:
            self._last_refresh_attempt = started
        deadline = started + budget
        session = self._session()
        self._resolve_room(session, deadline)
        last_error = None
        for qn in bili.PLAY_QNS:
            remaining = deadline - time.monotonic()
            if remaining <= 0.1:
                break
            try:
                rows = bili.play_url_candidates(
                    session, self.room, qn=qn, fresh=fresh,
                    timeout=max(0.05, remaining / 2.0))
            except Exception as e:
                last_error = e
                continue
            valid = [dict(c) for c in rows if not self._candidate_expired(c)]
            if valid:
                return valid, qn
            if rows and not fresh:
                remaining = deadline - time.monotonic()
                if remaining <= 0.1:
                    continue
                try:
                    rows = bili.play_url_candidates(
                        session, self.room, qn=qn, fresh=True,
                        timeout=max(0.05, remaining / 2.0))
                except Exception as e:
                    last_error = e
                    continue
                valid = [dict(c) for c in rows if not self._candidate_expired(c)]
                if valid:
                    return valid, qn
        detail = (f"：{type(last_error).__name__}: {last_error}"
                  if last_error is not None else "")
        raise RuntimeError(f"拿不到可用播放地址{detail}")

    def _install_pool(self, candidates, qn=None):
        self._candidates = list(candidates)
        self._candidate_index = 0
        self._failed_candidates = set()
        self._refresh_failed = False
        self.url = self._candidates[0]["url"]

    def _refresh_pool(self, force=False, budget=URL_REFRESH_BUDGET_SECONDS):
        now = time.monotonic()
        if not force and now - self._last_refresh_attempt < URL_REFRESH_MIN_INTERVAL:
            return False
        started = time.monotonic()
        try:
            candidates, qn = self._fetch_urls(fresh=True, budget=budget)
        except Exception as e:
            self._refresh_failed = True
            level = "WARN"
            with self._outage_lock:
                metrics = self._outage_metrics
                if metrics is not None:
                    metrics["refresh_ms"] += (
                        time.monotonic() - started) * 1000
                    metrics["refresh_failures"] += 1
                    if metrics["refresh_failures"] > 1:
                        level = "INFO"
            log(f"native: 刷新播放地址失败 {type(e).__name__}: {e}", level)
            return False
        with self._outage_lock:
            if self._outage_metrics is not None:
                self._outage_metrics["refresh_ms"] += (
                    time.monotonic() - started) * 1000
        self._install_pool(candidates, qn)
        log(f"native: 已刷新播放地址（候选 {len(candidates)} 个）")
        return True

    def _fallback_old_pool(self):
        """刷新失败后回退旧池；过期候选不选，全过期时宁可没有地址等下次刷新。"""
        self._failed_candidates.clear()
        n = len(self._candidates)
        if not n:
            self.url = None
            return False
        for step in range(1, n + 1):
            idx = (self._candidate_index + step) % n
            if not self._candidate_expired(self._candidates[idx]):
                self._candidate_index = idx
                self.url = self._candidates[idx]["url"]
                return True
        self.url = None
        return False

    def _advance_candidate(self):
        """当前地址失败后换候选；候选耗尽/过期才刷新，刷新失败回退旧候选。

        多候选池耗尽时若还没到刷新间隔，先等到允许刷新再请求接口，不在同一池里
        重复打已失败的 host；只有单候选/回退旧池时才允许下一轮重试同一地址。
        """
        if self._fixed_url:
            return False
        if not self._candidates:
            return self._refresh_pool()
        if self.url:
            self._failed_candidates.add(self.url)
        n = len(self._candidates)
        for step in range(1, n + 1):
            idx = (self._candidate_index + step) % n
            candidate = self._candidates[idx]
            if candidate["url"] in self._failed_candidates:
                continue
            if self._candidate_expired(candidate):
                continue
            self._candidate_index = idx
            self.url = candidate["url"]
            return True
        if n == 1:
            if self._refresh_pool():
                return True
            return self._fallback_old_pool()
        before = self._last_refresh_attempt
        if self._refresh_pool():
            return True
        if self._last_refresh_attempt == before and not self._refresh_failed:
            # 等刷新间隔，但别把下播探测/停止堵住：探测一旦确认下播就退出等待，
            # 交给调用方收尾；等够间隔后刷新，刷新预算扣掉等待时间，别让一次
            # 换地址被最小间隔加慢接口叠成 10 秒。
            deadline = before + URL_REFRESH_MIN_INTERVAL
            wait_started = time.monotonic()
            while (time.monotonic() < deadline and not self._stop.is_set()
                   and not self._offline_hits):
                self._pause(min(0.25, deadline - time.monotonic()))
            if self._stop.is_set() or self._offline_hits:
                return False
            remaining_budget = max(
                0.2, URL_REFRESH_BUDGET_SECONDS
                - (time.monotonic() - wait_started))
            if self._refresh_pool(budget=remaining_budget):
                return True
        return self._fallback_old_pool()

    def _url(self, fresh=False):
        """拿当前播放地址。fresh=True 时强制刷新并按新候选池重置。"""
        if self._fixed_url:
            return self.url
        if self.url and not fresh:
            return self.url
        if fresh:
            if self._refresh_pool(force=True):
                return self.url
            raise RuntimeError("拿不到播放地址")
        candidates, qn = self._fetch_urls(fresh=False)
        self._install_pool(candidates, qn)
        return self.url

    def _open(self, url):
        # PyAV/FFmpeg 只在第一次真正拉流时加载；空闲时不必常驻几十 MB 共享库。
        try:
            import av
        except ImportError as e:
            raise RuntimeError(f"缺少 PyAV，无法打开直播源：{e}") from e
        headers = f"Referer: {bili.REFERER}\r\nUser-Agent: {bili.UA}\r\n"
        # PyAV 19.0.2 已修 #2010 的失败路径越界释放；各房间独立打开，不互相等。
        return av.open(
            url,
            options={"f": "flv", "rw_timeout": "8000000", "headers": headers},
            timeout=(OPEN_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS),
        )

    def _pause(self, seconds):
        if seconds <= 0:
            return
        with self._state_cond:
            if not self._stop.is_set():
                self._state_cond.wait(seconds)

    def _resolve_danmaku_room(self):
        """弹幕必须连真实房间号：短号（如 10001）进 getDanmuInfo 拿不到消息。

        `--play-url` 固定地址时不会走 `_url()`，之前就漏掉了这一步，表现为
        「画面正常、一条弹幕都没有」。
        """
        try:
            s = self._session()
            info = bili.room(s, self.room)
            real = int(info.get("room_id") or 0)
            if real:
                self._danmaku_room = real
                log(f"native: 弹幕房间 {self.room} -> {real}")
        except Exception as e:
            log(f"native: 解析真实房间号失败 {type(e).__name__}: {e}", "WARN")

    def _on_event(self, event):
        if self.enc is None:
            return
        now = time.monotonic() - self._started
        if event["kind"] == "sc":
            self._sc_events += 1
            log(f"native: SC ¥{event['price']} {event['uname']}: {event['text'][:24]}")
            self.layer.add_sc(
                event["uname"], event["text"], event["price"],
                event["top"], event["bottom"], event["duration"], now,
            )
            self._push_card(now)
            return
        if event["kind"] != "danmaku":
            return
        self._danmaku_events += 1
        if self._danmaku_events == 1:
            log(f"native: 首条弹幕 {event.get('text', '')[:20]!r}")
        # 原生通道不自己画帧，得手动推进生命周期；不然 active 只增不减，
        # 超过 max_active（安全上限）之后所有新弹幕都会被 add 丢掉。
        self.layer.prune(now)
        item = self.layer.add(event["text"], event["color"], event["mode"], event["size"], now)
        if item is None:
            return
        self._danmaku_patches += 1
        pid, pa = item["pid"], item["pa"]
        # 每次出现都重发字模：原生小缓存会淘汰旧纹理，只发一次会让再次出现的
        # 文本静默缺图。计数量的是尝试入队的量，不看 enc.patch 返回值。
        self.enc.patch(pid, pa["y"], pa["a"])
        self._patch_sends += 1
        self._patch_bytes += pa["y"].size + pa["a"].size
        life = (int(self.layer.fixed_seconds * 1000) if item["mode"] in (4, 5)
                else int((pa["w"] + self.layer.width) * 1000 / self.layer.speed))
        self.enc.danmaku(pid, item["y"], item["mode"], pa["w"],
                         self.layer.speed, life)

    def _push_card(self, now):
        """SC 卡片进原生通道：每张卡自己一张补丁、自己一个寿命。

        到期由原生进程按帧判断，和 `07 DANMAKU` 的 life 同一套机制；Python 侧
        不需要任何定时器。卡片位置按「越新越靠下」排版，所以新卡进来时已上屏
        的卡要跟着上移，这里只给发生变化的卡重发位置。
        """
        if self.enc is None:
            return
        cards = self.layer.live_cards(now)
        placed = {}
        y = self.layer.height - self.layer._px(16)
        for card in reversed(cards):
            height = self.layer._sc_height(card)
            top = y - height
            placed[card["pid"]] = (top, int((card["expires"] - now) * 1000))
            y = top - self.layer._px(8)
        live = set(placed)
        # 先按当前存活 pid 清掉离屏条目，再进入发送循环：旧卡条目（哪怕 pid 与
        # 新卡相同）都不能挡住新卡首次 PATCH/PATCH_UV。
        for pid in self._cards_on - live:
            self.enc.drop_card(pid)
        self._cards_on = live
        for pid in list(self._card_patches):
            if pid not in live:
                del self._card_patches[pid]
                self._card_sent.pop(pid, None)
        for card in cards:
            pid = card["pid"]
            top, life = placed[pid]
            if pid not in self._card_patches:
                patch = self.layer.sc_card_patch(card)
                self.enc.patch(pid, patch["y"], patch["a"])
                if patch["uv"] is not None:
                    self.enc.patch_uv(pid, patch["uv"])
                self._card_patches[pid] = patch
            if self._card_sent.get(pid) != (top, life):
                self._card_sent[pid] = (top, life)
                self.enc.card(pid, self.layer._px(16), top, life)

    def _pump(self):
        from . import flv, record

        # 线程启动时就把编码器引用抓在本地：收尾会先 close（有界）再 join 本线程，
        # 最后才把 self.enc 置空；循环里再读 self.enc 会在那个窗口里拿到 None，
        # 把一句 AttributeError 误判成写盘失败，好场次被封成 .broken。
        enc = self.enc
        streaming = None
        if self._resume:
            try:
                streaming = flv.FLVAppendFilter(self._append_offset)
            except ValueError as e:
                self._pump_error = f"{type(e).__name__}: {e}"
                self._fail_session(f"native: 续录过滤器初始化失败（{self._pump_error}）")
                return
        try:
            with open(self._part, "ab" if self._resume else "wb") as fh:
                # 持锁到这一场结束：崩溃恢复靠它判断「这个 .part 还有人在写」。
                if not record.lock_part(fh):
                    if self._resume:
                        self._pump_error = "产物文件被别的进程锁着"
                        self._fail_session("native: 续录文件被别的进程锁着，不能同时追写")
                        return
                    log("native: 产物文件被别的进程锁着，这一场可能撞名", "WARN")
                if streaming is not None and self.source is not None:
                    self.source.feed(b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00")
                last_sync = time.monotonic()
                while True:
                    data = enc.stdout.read(65536)
                    if not data:
                        break
                    enc.note_output(len(data))
                    if streaming is not None:
                        data = streaming.feed(data)
                        if not data:
                            continue
                    # 预览从「已经写进文件的字节」这里分流：看到的就是落盘的内容，
                    # 和文件逐字节一致，不是另算一份。
                    fh.write(data)
                    # 每 5 秒把内容刷进盘：断电最多丢最后几秒，而不是整段。
                    if time.monotonic() - last_sync >= FSYNC_INTERVAL:
                        try:
                            os.fsync(fh.fileno())
                        except OSError:
                            pass
                        last_sync = time.monotonic()
                    self._bytes += len(data)
                    if self.source is not None:
                        # 预览是可选旁路：它解析失败只该让预览停掉，不能把整场录制
                        # 拖成 .broken。
                        try:
                            self.source.feed(data)
                        except Exception as e:
                            self.source = None
                            log(f"native: 预览喂流失败，这一场关掉预览 "
                                f"{type(e).__name__}: {e}", "WARN")
                if streaming is not None:
                    tail = streaming.finish()
                    if tail:
                        fh.write(tail)
                        self._bytes += len(tail)
        except OSError as e:
            # 写满/配额/只读挂载会让共享盘都写不了，交给 daemon 暂停所有房间；
            # 其余 OSError（文件名过长、权限、FD 耗尽等）只让这一场失败，不全局停录。
            if e.errno in _GLOBAL_DISK_ERRNOS:
                self._disk_full.set()
            self._pump_error = f"{type(e).__name__}: {e}"
            self._fail_session(f"native: 写盘线程退出（{self._pump_error}）")
        except Exception as e:
            # 泵线程是唯一把字节落盘的人：它死了以后录制就停了，但主循环还在
            # 读源、还在数包，health 也照样报正常。这里必须让整场失效。
            self._pump_error = f"{type(e).__name__}: {e}"
            self._fail_session(f"native: 写盘线程退出（{self._pump_error}）")

    def _open_stream(self):
        if not self.url:
            raise RuntimeError("没有可用播放地址")
        c = self._open(self.url)
        vs = c.streams.video[0]
        as_ = c.streams.audio[0] if c.streams.audio else None
        width = int(vs.codec_context.width)
        height = int(vs.codec_context.height)
        rate = vs.average_rate or vs.guessed_rate
        try:
            source_fps = int(round(float(rate))) if rate else 30
        except (TypeError, ValueError):
            source_fps = int(round(rate.to_float())) if rate else 30
        self._source_fps = max(1, source_fps)
        fps = self._source_fps
        self._fps = fps
        vex = bytes(vs.codec_context.extradata)
        aex = bytes(as_.codec_context.extradata) if as_ else b""
        if as_:
            rate = int(as_.codec_context.sample_rate or 0)
            samples = int(as_.codec_context.frame_size or 1024)
            if rate > 0:
                self._audio_step_ms_value = samples * 1000.0 / rate
        return c, width, height, fps, vex, aex

    def _status(self):
        prev = None
        while not self._stop.wait(10):
            if self.enc is None or self.enc.proc is None:
                continue
            out = subprocess.run(["ps", "-o", "rss=,time=", "-p", str(self.enc.proc.pid)],
                                 capture_output=True, text=True).stdout.split()
            if len(out) < 2:
                continue
            rss, t = int(out[0]), out[1]
            parts = t.split(":")
            if len(parts) == 3:
                secs = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
            else:
                secs = int(parts[0]) * 60 + float(parts[1])
            core = 0.0 if prev is None else (secs - prev) / 10.0
            prev = secs
            py = subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())],
                                capture_output=True, text=True).stdout.strip()
            ru = resource.getrusage(resource.RUSAGE_SELF)
            log(f"[{self.room}] native: status rss={rss // 1024}MB cpu={core:.2f} "
                f"packets={self._packets} bytes={self._bytes} "
                f"py_rss={int(py) // 1024 if py else 0}MB "
                f"py_cpu={ru.ru_utime + ru.ru_stime:.1f}s")

    def _tick_media_clock(self):
        now = time.monotonic()
        if self._media_last is not None:
            gap_ms = (now - self._media_last) * 1000
            if gap_ms > MEDIA_CLOCK_RESYNC_GAP_MS:
                self._audio_clock = None
            elif gap_ms > 0:
                self._media_clock += gap_ms
        self._media_last = now

    def _source(self):
        try:
            self._source_loop()
        finally:
            self._close_outage()

    def _record_open_metric(self, label, elapsed_ms):
        with self._outage_lock:
            metrics = self._outage_metrics
            if metrics is None:
                return
            metrics["open_ms"] += elapsed_ms
            if label not in metrics["hosts"]:
                metrics["hosts"].append(label)

    def _open_attempt(self):
        label = self._candidate_label()
        started = time.monotonic()
        try:
            result = self._open_stream()
        except BaseException:
            self._last_open = ((time.monotonic() - started) * 1000, label)
            if self._outage_started is not None:
                self._record_open_metric(label, self._last_open[0])
            raise
        self._last_open = ((time.monotonic() - started) * 1000, label)
        if self._outage_started is not None:
            self._record_open_metric(label, self._last_open[0])
            with self._outage_lock:
                metrics = self._outage_metrics
                if metrics is not None:
                    metrics["attempts"] += 1
                    metrics["last_open_ok"] = time.monotonic()
        return result

    def _note_first_packet(self):
        with self._outage_lock:
            metrics = self._outage_metrics
            if metrics is not None and metrics["first_packet_mono"] is None:
                metrics["first_packet_mono"] = time.monotonic()

    def _source_loop(self):
        need_key = True
        first = True
        while not self._stop.is_set():
            if self.duration and time.monotonic() - self._started >= self.duration:
                self._completed = True
                return
            try:
                c, width, height, fps, vex, aex = self._open_attempt()
            except Exception as e:
                if self._stop.is_set():
                    return
                self._note_disconnect(
                    f"打开源失败 {type(e).__name__}: {e}", advance=False)
                if self._stop.is_set():
                    return
                if self._offline_confirmed():
                    self._end_offline()
                    return
                if not (self._packets == 0 and self._probing):
                    # 启动尚未出包且探活还在进行中：先重试当前地址，等探活有
                    # 结论（在播/未知）再换候选，别在确认下播前遍历候选池。
                    self._advance_candidate()
                self._pause(1.0)
                continue
            self._container = c
            self._reconnecting = False
            self._conn_base = None
            self._conn_ready = False
            self._audio_clock = None
            if self._canvas is not None:
                self._fps = self._canvas[2]
            before = self._params
            if not self._accept_source_params(width, height, vex):
                # 源换了分辨率/SPS：只换解码器，输出画布和编码器不动，原生进程把
                # 新尺寸的帧缩放到画布，所以这一场继续写同一个文件。
                if not self.enc.reconfigure(vex, width, height):
                    self._fail_session("native: 切换源画面参数失败（原生进程已退出）")
                    return
                self._params = (width, height, vex)
                canvas = self._canvas or (self._out_width or before[0],
                                          self._out_height or before[1],
                                          self._out_fps or fps)
                log(f"native: 源的画面参数变了（{before[0]}x{before[1]} → "
                    f"{width}x{height}），沿用输出画布 {canvas[0]}x{canvas[1]}，"
                    "继续写同一文件", "WARN")
            graceful_eof = False
            media_seen = False
            with c:
                if first:
                    first = False
                    self._canvas = (self._out_width or width,
                                    self._out_height or height,
                                    self._out_fps or fps)
                    out_w, out_h, out_fps = self._canvas
                    self._fps = out_fps
                    self.layer = self._new_layer(out_w, out_h, out_h / 720.0)
                    # 码率口径：按输出画布推算（1080p30 约 1200k），配置写了码率就听配置。
                    self.enc = NativeEncoder(
                        out_w, out_h, out_fps,
                        config.parse_bitrate(self.bitrate)
                        or config.reference_bitrate_bps(out_w, out_h, out_fps))
                    self.enc.start(pacing=self._paced)
                    self.enc.configure(vex, aex, out_w, out_h, out_fps, source_fps=fps)
                    self._pump_thread = threading.Thread(target=self._pump, name="native-pump", daemon=True)
                    self._pump_thread.start()
                    # 画面回归测试要逐帧比对原始画面，弹幕会盖住画面导致误判
                    if os.environ.get("BILIREC_TEST_NO_DANMAKU") != "1":
                        self._start_danmaku()
                    try:
                        threading.Thread(target=self._status, name="native-status",
                                         daemon=True).start()
                    except Exception as e:
                        log(f"native: 状态线程没起来（{type(e).__name__}: {e}）",
                            "WARN")
                try:
                    for packet in c.demux():
                        if self._stop.is_set():
                            return
                        if packet.dts is None or packet.pts is None:
                            continue
                        src_pts = int(packet.pts * packet.time_base * 1000)
                        if packet.stream.type not in ("video", "audio"):
                            continue
                        if packet.stream.type == "video":
                            if need_key and not packet.is_keyframe:
                                continue
                            need_key = False
                            if self._paced:
                                self._tick_media_clock()
                            if self._conn_base is None:
                                self._conn_base = src_pts
                                if self._global_base is None:
                                    self._global_base = src_pts
                                self._conn_ready = True
                            if not self._paced:
                                self._video_out_ms = int(round(
                                    self._video_sent * 1000.0 / max(1, self._fps)))
                                self._video_sent += 1
                            # 给原生进程的是源 pts：它按 pts 排显示顺序（B 帧解码顺序
                            # 不等于显示顺序），输出时间戳另按帧率发牌。
                            if not self.enc.write_video(bytes(packet), src_pts,
                                                        packet.is_keyframe):
                                self._fail_session(
                                    "native: 编码器写入视频失败（原生进程已退出）")
                                return
                            self._note_first_packet()
                            self._close_outage()
                        elif packet.stream.type == "audio":
                            if not self._conn_ready:
                                continue
                            if self._paced:
                                self._tick_media_clock()
                                video_ms = self._media_clock
                                lead_ms = 500
                            else:
                                video_ms = self._video_out_ms
                                lead_ms = 1000
                            if self._audio_clock is None:
                                self._audio_clock = video_ms
                            # 丢包/断流后音频时间戳会跳到直播边缘，不能直接跟；
                            # 用视频输出时钟推进音频，重置时贴回当前视频位置。
                            if self._audio_clock > video_ms + lead_ms:
                                continue
                            pts = self._global_base + self._audio_clock
                            if not self.enc.write_audio(bytes(packet), pts):
                                self._fail_session(
                                    "native: 编码器写入音频失败（原生进程已退出）")
                                return
                            self._note_first_packet()
                            self._close_outage()
                            self._audio_clock += self._audio_step_ms_value
                        self._packets += 1
                        if not media_seen:
                            # 源只回 FLV 前缀就 EOF 时 open 成功不算重连，否则每轮
                            # 都作废在飞的下播探活，源停了也永远确认不了。
                            media_seen = True
                            self._reset_offline_probe()
                        self._last_packet_at = time.monotonic()
                        self._last_packet_wall = time.time()
                        if self.duration and time.monotonic() - self._started >= self.duration:
                            self._duration_ended = True
                            self._completed = True
                            return
                except Exception as e:
                    if self._stop.is_set():
                        return
                    self._note_disconnect(f"源断开 {type(e).__name__}: {e}")
                    need_key = True
                    if self._stop.is_set():
                        return
                    if self._offline_confirmed():
                        self._end_offline()
                        return
                else:
                    graceful_eof = True
            self._container = None
            if graceful_eof:
                if self._stop.is_set():
                    return
                # 本地回放（测试样片、--play-url 指向文件）走完 EOF 就是正常结束，
                # 不能拿直播状态去判下播。
                if not self._paced:
                    self._completed = True
                    return
                # CDN 优雅关连接和异常断开是同一件事：这一路没了。不记重连、不刷新
                # 地址的话，重开还会命中废地址、首包也可能不是关键帧。
                self._note_disconnect("源结束（EOF）")
                need_key = True
                if self._stop.is_set():
                    return
                if self._offline_confirmed():
                    self._end_offline()
                    return
            self._pause(0.5)

    def _offline_confirmed(self):
        """断流期间连续两次确认「未开播」或「报在播但只有 HLS/无 FLV」：这一场结束。

        只认接口事实，不认重试次数：源站抽风（Errno 5 之类）时 live_status 仍然是 1
        且 FLV 仍可录，按次数收尾会把还在播的一场提前切掉。舰长/大航海等会员直播
        只有 HLS（本链路不落 TS，改查 playurl 是否还有 FLV）。状态或 FLV 可录性查不清时一律当未知，继续重连。
        """
        with self._probe_lock:
            if self._offline_hits:
                return True
            now = time.monotonic()
            if now - self._last_offline_check < OFFLINE_CHECK_INTERVAL or self._probing:
                return False
            self._last_offline_check = now
            self._probing = True
            generation = self._probe_generation
        # 查状态要过网络（10 秒超时），放后台线程：重连循环里的 _pause 必须能被
        # stop 立刻打断，不能卡在一个 HTTP 请求上。
        threading.Thread(target=self._probe_live, args=(generation,),
                         name=f"live-probe-{self.room}", daemon=True).start()
        return False

    def _reset_offline_probe(self):
        """源重新连上：清掉上一轮断流留下的下播判定，作废仍在飞的旧 probe。

        不清的话，重连成功后旧 probe 迟到的「未开播」会让下一次短暂断流直接收场；
        旧 probe 的结果按 generation 丢弃，不能覆盖新一轮探测。
        """
        with self._probe_lock:
            self._offline_hits = 0
            self._session_switched = False
            self._probe_generation += 1
            self._probing = False

    def _query_live(self):
        """True 在播 / False 未开播 / None 查不到（按在播处理）。"""
        try:
            session = bili.shared_session(self.cookies, self.sessdata,
                                          room_id=self.room)
            return bili.live_status(session, self._danmaku_room)
        except Exception as e:
            log(f"native: 查直播间状态失败 {type(e).__name__}: {e}，继续重连", "WARN")
            return None

    def _query_flv_available(self):
        try:
            session = bili.shared_session(self.cookies, self.sessdata,
                                          room_id=self.room)
            return bili.flv_available(session, self._danmaku_room)
        except Exception as e:
            log(f"native: 查可录 FLV 失败 {type(e).__name__}: {e}，继续重连", "WARN")
            return None

    def _query_live_state(self):
        try:
            session = bili.shared_session(self.cookies, self.sessdata,
                                          room_id=self.room)
            state = bili.live_state(session, self._danmaku_room)
            return bool(state.get("live")), state.get("live_time")
        except Exception as e:
            log(f"native: 查直播间状态失败 {type(e).__name__}: {e}，继续重连", "WARN")
            return None, None

    def _live_state(self):
        """True=在播且有 FLV；False=未开播；"unrecordable"=仅 HLS；"switched"=已换场；None=未知。"""
        if self._session_mode:
            live, live_time = self._query_live_state()
            if live is True and live_time is not None:
                if self._live_time is not None:
                    if live_time != self._live_time:
                        return "switched"
                elif self._started_wall and live_time > self._started_wall + 60:
                    return "switched"
            if live is True and self._query_flv_available() is False:
                return "unrecordable"
            return live
        live = self._query_live()
        if live is True and self._query_flv_available() is False:
            return "unrecordable"
        return live

    def _probe_live(self, generation=None):
        if generation is None:
            with self._probe_lock:
                generation = self._probe_generation
        state = self._live_state()
        if state in (False, "unrecordable", "switched"):
            # 隔两秒再确认：接口偶尔会瞬时返回 0，一次就收会把还在播的一场切成两段。
            time.sleep(OFFLINE_CONFIRM_DELAY)
            state = self._live_state()
        with self._probe_lock:
            if generation != self._probe_generation:
                return
            if state in (False, "unrecordable", "switched"):
                self._offline_hits = 1
                if state == "switched":
                    self._session_switched = True
                    log("native: 直播间已换场（live_time 变了），收尾这一场")
                elif state == "unrecordable":
                    log("native: 直播间报在播但只有 HLS/无 FLV（舰长等），按已下播处理")
                else:
                    log("native: 直播间未开播，这一场结束")
            elif state:
                self._offline_hits = 0
            self._probing = False

    @property
    def ended_by_offline(self):
        return self._ended_by_offline

    def _end_offline(self):
        """确认下播：按正常结束封口，进而触发后处理。"""
        self._close_outage()
        self._ended_by_offline = True
        self._completed = True
        if self._session_switched:
            log("native: 直播间已换场，收尾这一场")
        else:
            log("native: 直播间已下播，收尾这一场")

    def _fail_session(self, reason):
        """编码器或泵线程没了：记原因并收掉这一场，不能再按成功产物封口。"""
        if self._fatal:
            return
        self._close_outage()
        self._fatal = reason
        log(f"{reason}，收掉这一场", "ERR")
        self._stop.set()
        with self._state_cond:
            self._state_cond.notify_all()

    def stop(self):
        # 只置位，不跨线程 close()：PyAV 的 demux 正在跑时从别的线程关容器
        # 会直接把进程打崩。源是直播，下一包到达就会看到 _stop 退出。
        self._close_outage()
        self._stop.set()
        with self._state_cond:
            self._state_cond.notify_all()
        with self._frame_cond:
            self._frame_cond.notify_all()

    def _danmaku_drops(self):
        layer = self._layer
        if layer is None:
            return {"dropped": 0, "lane": 0, "cap": 0, "fixed": 0}
        return {"dropped": layer.dropped, "lane": layer.dropped_lane,
                "cap": layer.dropped_cap, "fixed": layer.dropped_fixed}

    def status_extra(self):
        drops = self._danmaku_drops()
        return {
            "room": self.room,
            "native": True,
            "preview": bool(self.preview),
            "packets": self._packets,
            "bytes": self._bytes,
            "reconnects": self._reconnects,
            "encoded": self._enc_stats.get("encoded", 0),
            "received": self._enc_stats.get("received", 0),
            "decode_fail": self._enc_stats.get("decode_fail", 0),
            "encode_fail": self._enc_stats.get("encode_fail", 0),
            "write_fail": self._enc_stats.get("write_fail", 0),
            "source_fps": self._source_fps,
            "danmaku_events": self._danmaku_events,
            "danmaku_dropped": drops["dropped"],
            "danmaku_dropped_lane": drops["lane"],
            "danmaku_dropped_cap": drops["cap"],
            "danmaku_dropped_fixed": drops["fixed"],
            "danmaku_patches": self._danmaku_patches,
            "patch_sends": self._patch_sends,
            "patch_bytes": self._patch_bytes,
            "patch_mb": round(self._patch_bytes / 1024 ** 2, 1),
            "native_stderr": (self.enc.stderr_text()[-400:] if self.enc is not None else ""),
        }

    def _start_preview(self):
        from .flvserver import FLVServer, FLVSource

        self.source = FLVSource()
        self.server = FLVServer(self.source, self.port, self.room,
                                host=self.preview_host,
                                status=self.status_extra)
        self.server.start()
        log(f"native preview: http://{self.preview_host}:{self.port}/")
        log(f"native preview: http://{self.preview_host}:{self.port}/live/{self.room}.flv")

    def _stop_preview(self):
        if self.server is not None:
            self.server.stop()
            self.server = None
        self.source = None

    def _mark_outage(self):
        with self._outage_lock:
            if self._outage_started is None:
                now = time.time()
                last = self._last_packet_wall
                self._outage_started = min(now, last) if last else now
                self._outage_metrics = {
                    "reason": "",
                    "attempts": 0,
                    "refresh_ms": 0.0,
                    "open_ms": 0.0,
                    "hosts": [],
                    "last_open_ok": None,
                    "first_packet_mono": None,
                    "room_failures": 0,
                    "refresh_failures": 0,
                }

    def _close_outage(self):
        """断流结束：把这段空档记下来，让「文件时长 vs 墙钟」的差可审计。

        空档从最后一个真正写进编码器的媒体包起，到重连后首个媒体包（或收尾）
        为止：读超时往往比源停包晚几秒，从断开异常才算会把这段空白漏掉；不论
        长短、包括不到 1 秒的抖动都保留，按 0.1 秒取整，保证 reconnects 与
        outages 对得上。
        """
        with self._outage_lock:
            started = self._outage_started
            if started is None:
                return
            self._outage_started = None
            metrics = self._outage_metrics
            self._outage_metrics = None
        seconds = round(max(0.0, time.time() - started), 1)
        first_packet_ms = 0.0
        if metrics is not None and metrics["first_packet_mono"] is not None:
            if metrics["last_open_ok"] is not None:
                first_packet_ms = max(
                    0.0, metrics["first_packet_mono"]
                    - metrics["last_open_ok"]) * 1000
        self._outages.append({"from": round(started, 1), "seconds": seconds})
        if metrics is not None:
            log(f"native: 断流空档结束 reason={metrics['reason'] or 'unknown'} "
                f"outage_s={seconds:.1f} "
                f"attempts={metrics['attempts']} "
                f"refresh_ms={metrics['refresh_ms']:.0f} "
                f"open_ms={metrics['open_ms']:.0f} "
                f"first_packet_ms={first_packet_ms:.0f} "
                f"hosts={','.join(metrics['hosts']) or '-'}", "INFO")

    def _note_disconnect(self, reason, advance=True):
        """一次断流：记重连、开断流空档，通常换到下一个候选地址。

        异常断开和 CDN 优雅 EOF 都走这里：对录制来说两者都是「这一路没了」。
        启动时打开失败由调用方等探活结论后再决定是否换候选，避免未开播空场
        在确认下播前遍历候选池。
        """
        outage_was_active = self._outage_started is not None
        self._reconnects += 1
        self._reconnecting = True
        self._mark_outage()
        first_open = None
        if (reason.startswith("打开源失败") and not outage_was_active
                and self._last_open is not None):
            # 首次失败才开始计空档：这次失败尝试的耗时也要算进去。
            first_open = self._last_open
        if first_open is not None:
            self._record_open_metric(first_open[1], first_open[0])
        with self._outage_lock:
            metrics = self._outage_metrics
            if metrics is not None:
                if not metrics["reason"]:
                    metrics["reason"] = self._reason_code(reason)
                label = self._candidate_label()
                if label not in metrics["hosts"]:
                    metrics["hosts"].append(label)
                if reason.startswith("打开源失败"):
                    metrics["attempts"] += 1
        level = "WARN" if not outage_was_active else "INFO"
        log(f"native: {reason}，重连第 {self._reconnects} 次", level)
        if advance:
            self._advance_candidate()

    def _accept_source_params(self, width, height, vex):
        """源的画面参数是否仍是当前解码器那一份；第一次见到就记成基准。

        分辨率或 SPS 变了返回 False，由 `_source` 发 RECONFIG 换解码器并缩放，
        输出画布不变、继续写同一个文件；不能直接喂旧解码器，否则解不出的帧
        被丢掉，但管道连着、包计数正常，看门狗也看不出来。
        """
        if self._params is None:
            self._params = (width, height, vex)
            return True
        return (width, height, vex) == self._params

    def health(self):
        """给 daemon 的看门狗：编码器活着才算在录，包里不动也算卡住。"""
        enc_alive = self.enc is not None and not self.enc.dead.is_set()
        last = self._last_packet_at or self._started or time.monotonic()
        return {
            "recording": enc_alive and not self._fatal and not self._stop.is_set(),
            "tick_age": time.monotonic() - last if enc_alive else None,
            "frames": self._packets,
            "source_ok": not self._stop.is_set(),
            "reconnecting": self._reconnecting,
            "fatal": self._fatal,
            "decode_fail": self._enc_stats.get("decode_fail", 0),
            "encode_fail": self._enc_stats.get("encode_fail", 0),
        }

    def _is_blocked(self):
        return self._blocked.is_set() or self._disk_full.is_set()

    def disk_full(self):
        """这一路是否报告过写盘失败。daemon 用它决定暂停开新场。"""
        return self._disk_full.is_set()

    def request_cancel(self):
        """让这一场（含它触发的后处理）尽快收手。"""
        if self.cancel is not None:
            self.cancel.set()

    def clear_disk_full(self):
        """消费掉写盘失败信号：它是一次性的，留着不清就永远解不开。"""
        self._disk_full.clear()

    def finish_session(self, reason="ended"):
        self.stop()

    def block_sessions(self):
        self._blocked.set()

    def unblock_sessions(self):
        self._blocked.clear()

    def run(self):
        self._started = time.monotonic()
        self._started_wall = time.time()
        self._part = self.out if self.out.endswith(".part") else self.out + ".part"
        if self._is_blocked():
            log("native: 磁盘问题未解除，这一场不开录", "WARN")
            return
        if self._session_mode:
            try:
                if not self._resolve_live_session() or self._stop.is_set():
                    return
                if self._resume:
                    self._prepare_resume()
                    self._recover_previous(exclude={self._part})
                else:
                    self._recover_previous()
            except Exception as e:
                log(f"native: 场次解析/续录准备失败 {type(e).__name__}: {e}，"
                    "保留现场等重试", "ERR")
                return
        else:
            self._recover_previous()
        try:
            url = self._url()
        except Exception as e:
            # 取地址失败不该让 worker 直接死掉：源可能一会儿就回来，交给重连循环
            # 按「还在播」的节奏继续试。
            log(f"native: 取播放地址失败 {type(e).__name__}: {e}，进重连循环", "WARN")
            url = None
        self.url = url
        self._paced = bool(url) and not str(url).startswith("/")
        if self._session_mode and url is None:
            self._paced = True
        if os.environ.get("BILIREC_TEST_NO_PACING") == "1":
            self._paced = False
        if self._fixed_url:
            self._resolve_danmaku_room()
        if self.preview:
            try:
                self._start_preview()
            except Exception as e:
                # 预览是可选旁路：端口被占之类的问题只该关掉预览，不能把主录打掉。
                log(f"native: preview 没起来（{type(e).__name__}: {e}），这一场不开预览",
                    "WARN")
                try:
                    self._stop_preview()
                except Exception:
                    pass
                self.preview = False
        if self._resume:
            log(f"native: 续录 {self.room} -> {self._part}")
        else:
            self._record_open()
            log(f"native: 开录 {self.room} -> {self._part}")
        try:
            self._source()
            # 源循环因编码器/泵线程死亡、看门狗或 daemon 停止而被叫停时，这一场
            # 还没结束：session 模式保留 .part 给下一个 worker 续录，不能封口。
            if (self._session_mode and not self._ended_by_offline
                    and not self._duration_ended
                    and (self._stop.is_set() or self._fatal)):
                self._interrupted = True
            self._completed = not self._fatal and not self._interrupted
            # 下播是这一场真的结束了，不必陪着 --duration 空等到点。
            if self.duration and not self._ended_by_offline:
                self._stop.wait(max(0.0, self.duration - (time.monotonic() - self._started)))
        finally:
            self._close_outage()
            self._stop.set()
            if self.dm is not None:
                try:
                    self.dm.stop()
                except Exception as e:
                    log(f"native: 停止弹幕失败 {type(e).__name__}: {e}", "WARN")
                self.dm = None
            enc = self.enc
            if enc is not None:
                if enc.dead.is_set() and not self._fatal:
                    self._fatal = "native: 原生编码器已退出（写管道断开）"
                try:
                    enc.close()
                except Exception as e:
                    log(f"native: 关闭编码器失败 {type(e).__name__}: {e}", "ERR")
                # 收尾 stats 是 stderr 最后一行；必须在 close 之后再读，启动前的
                # stderr_text() 只拿得到当时已排空的内容（实际为空）。
                text = enc.stderr_text()
                self._note_enc_exit(enc)
                self._ingest_enc_stats(text)
                log(f"[{self.room}] native: stderr " + text[-800:])
            # 先让编码器有界收尾，再等泵线程把管道里剩下的字节写完，最后才放开
            # 引用：泵线程在 close 期间还要 note_output，提前置空会被当写盘失败。
            pump = getattr(self, "_pump_thread", None)
            if pump is not None and pump.is_alive():
                pump.join(5.0)
            self.enc = None
            try:
                self._stop_preview()
            except Exception as e:
                log(f"native: 停止预览失败 {type(e).__name__}: {e}", "WARN")
            ru = resource.getrusage(resource.RUSAGE_SELF)
            # macOS 的 ru_maxrss 单位是字节，Linux 是 KB；统一换算成 MB 再打印
            maxrss_kb = ru.ru_maxrss // 1024 if sys.platform == "darwin" else ru.ru_maxrss
            drops = self._danmaku_drops()
            log(f"[{self.room}] native: 结束 packets={self._packets} "
                f"bytes={self._bytes} reconnects={self._reconnects} "
                f"patch_sends={self._patch_sends} "
                f"patch_mb={self._patch_bytes / 1024 ** 2:.1f} "
                f"dm_dropped={drops['dropped']} "
                f"dm_drop_lane={drops['lane']} dm_drop_cap={drops['cap']} "
                f"dm_drop_fixed={drops['fixed']} "
                f"py_maxrss={maxrss_kb // 1024}MB "
                f"py_cpu={ru.ru_utime + ru.ru_stime:.1f}s")
            self._seal()

    def _note_enc_exit(self, enc):
        """编码器非 0 退出 = 这一场不完整：记 fatal，别按成功产物封口。

        zc_pipe 的退出码语义（T7）：0 正常 QUIT、2 协议/CONFIG 错、3 IO 或全帧解码
        失败；终止信号（-15）同样算异常。内容够多时仍走 `_salvage_fatal` 截尾抢救。
        """
        code = getattr(enc, "exit_code", None)
        if code not in (None, 0) and not self._fatal:
            self._mark_fatal(f"native: 编码器异常退出（exit={code}）")

    def _mark_fatal(self, reason):
        if self._fatal:
            return
        self._fatal = reason
        log(reason, "ERR")

    def _ingest_enc_stats(self, text):
        """收尾 stats 落盘并兜底判定：失败计数不能只停在 stderr 里。

        偶发单个坏帧只告警、照常封口；失败帧占多数且达到连续阈值口径才把这一场
        标成 fatal（新二进制已在连续失败时 exit 3，这里防旧二进制/漏网路径）。
        """
        stats = _parse_encoder_stats(text)
        if not stats:
            return
        self._enc_stats = stats
        decode_fail = stats.get("decode_fail", 0)
        encode_fail = stats.get("encode_fail", 0)
        write_fail = stats.get("write_fail", 0)
        received = stats.get("received", 0)
        encoded = stats.get("encoded", 0)
        if decode_fail or encode_fail or write_fail:
            log(f"native: 编码器失败计数 decode_fail={decode_fail} "
                f"encode_fail={encode_fail} write_fail={write_fail} "
                f"encoded={encoded} received={received}", "WARN")
        if (decode_fail >= ENC_DECODE_FAIL_LIMIT and received
                and decode_fail * 2 >= received):
            self._mark_fatal(
                f"native: 持续解码失败（decode_fail={decode_fail}/{received}）")
        output_fail = encode_fail + write_fail
        attempted = encoded + output_fail
        if (output_fail >= ENC_ENCODE_FAIL_LIMIT and attempted
                and output_fail * 2 >= attempted):
            self._mark_fatal(
                f"native: 持续编码/写出失败（encode_fail={encode_fail} "
                f"write_fail={write_fail}/{attempted}）")

    def _recover_previous(self, exclude=()):
        """开录前把本房间崩溃残留的 `.part` 收掉，封口出来的旧场逐个通知后处理。

        worker 崩溃重拉后旧 `.part` 要等下一次 daemon 重启才封口，中间下游完全
        看不到这段录像。只看本房间，失败只告警。
        """
        from . import record

        try:
            if exclude:
                done = record.recover(self._out_dir(), log, room=self.room,
                                      exclude=exclude)
            else:
                done = record.recover(self._out_dir(), log, room=self.room)
        except Exception as e:
            log(f"native: 开录前恢复残留失败 {type(e).__name__}: {e}", "WARN")
            return
        for kind, path in done or []:
            if kind != "sealed":
                continue
            parsed = record.parse_part_name(os.path.basename(str(path)) + ".part")
            if parsed is None or parsed[1] != str(self.room):
                continue
            if parsed[0] != self.remark:
                # 旧 remark 的残留由扫描器按旧 remark 的后处理配置处理；
                # 新主播 worker 只封口，不替它触发后处理。
                log(f"native: 旧 remark 产物已封口 {os.path.basename(str(path))}，"
                    "留给扫描器处理", "WARN")
                continue
            self._notify_file_sealed(path, self._started_wall_from_path(path))

    @staticmethod
    def _started_wall_from_path(path):
        match = re.search(r"_(\d{4}-\d{2}-\d{2}T\d{2}_\d{2}_\d{2})\.flv$",
                          os.path.basename(str(path)))
        if match:
            try:
                stamp = match.group(1).replace("_", ":")
                return time.mktime(time.strptime(stamp, "%Y-%m-%dT%H:%M:%S"))
            except (ValueError, OverflowError):
                pass
        try:
            return os.path.getmtime(path)
        except OSError:
            return time.time()

    def _has_media(self, path):
        from . import flv, record

        if not record.has_content(path):
            return False
        try:
            with open(path, "rb") as fh:
                if flv.first_tag_offset(fh) is None:
                    return True
        except OSError:
            return False
        return flv.last_timestamp_ms(path) is not None

    def _unregistered_open(self, live, live_time):
        """登记簿没有 open 时，按目录里最新的同房间 .part 兜底认领。"""
        from . import record, registry

        found = []
        try:
            entries = list(os.scandir(self._record_dir))
        except OSError:
            return None
        for entry in entries:
            if not entry.is_file() or not entry.name.endswith(".flv.part"):
                continue
            parsed = record.parse_part_name(entry.name)
            if parsed is None or parsed[1] != str(self.room):
                continue
            if parsed[0] != self.remark:
                continue
            remark, room, stamp = parsed
            try:
                at = time.mktime(time.strptime(stamp.replace("_", ":"),
                                               "%Y-%m-%dT%H:%M:%S"))
            except (ValueError, OverflowError):
                at = entry.stat().st_mtime
            found.append((at, entry.path, entry.name, remark))
        if not found:
            return None
        found.sort(key=lambda row: (row[0], row[1]))
        at, path, name, remark = found[-1]
        if record.part_is_active(path):
            log(f"native: 未登记的 {name} 还有写者，暂不认领", "WARN")
            return "busy"
        if live is False:
            return None
        if live is True and live_time is not None and at and live_time > at + 60:
            return None
        if len(found) > 1:
            log(f"native: 发现 {len(found)} 个未登记 .part，认领最新 {name}", "WARN")
        session = registry.OpenSession(str(self.room), str(remark),
                                       os.path.dirname(path), name, at,
                                       live_time if live is True else None)
        ok = registry.record_open(self._record_dir, self.room, remark, path,
                                  at=at,
                                  live_time=live_time if live is True else None)
        if not ok:
            log(f"native: 未登记场次补记录失败 {name}，先按路径续录", "WARN")
        log(f"native: 认领未登记的场次 {name}")
        return session

    def _finalize_old_session(self, open_s, superseded=False):
        """旧 live 已结束（或已经换成另一场）：只收尾它，绝不再开第二个文件。"""
        from . import record, registry

        path = open_s.path
        if not os.path.isfile(path):
            try:
                registry.record_abort(self._record_dir, open_s.room,
                                      open_s.remark, path, "part missing")
            except Exception as e:
                log(f"native: 旧场次缺文件登记失败 {type(e).__name__}: {e}", "WARN")
            log(f"native: 旧场次文件已不在 {os.path.basename(path)}，不补新文件")
            return "missing", None
        if not self._has_media(path):
            try:
                os.unlink(path)
            except OSError as e:
                log(f"native: 清理空旧场次失败 {e}", "WARN")
                return "failed", None
            try:
                registry.record_abort(self._record_dir, open_s.room,
                                      open_s.remark, path, "没有可播内容")
            except Exception as e:
                log(f"native: 旧场次作废登记失败 {type(e).__name__}: {e}", "WARN")
            log(f"native: 旧场次没有可播内容，作废 {os.path.basename(path)}")
            return "aborted", None
        kind, result = record.finalize_part(self._record_dir, path, log)
        if kind in ("sealed", "broken"):
            level = "INFO" if kind == "sealed" else "WARN"
            log(f"native: 旧场次已收尾 {os.path.basename(result)}（{kind}）", level)
            if kind == "sealed":
                self._notify_file_sealed(result,
                                         self._started_wall_from_path(result),
                                         superseded=superseded)
            return kind, result
        log(f"native: 旧场次收尾未完成（{kind}）{os.path.basename(path)}，"
            "不另开新文件", "WARN")
        return kind, None

    def _resolve_live_session(self):
        """开录前决定：接入未封口的同一场、收尾旧场，还是新开一场。

        worker 崩溃/daemon 重启时，未封口的 `.part` 视为上一场还活着的录制；
        只有直播间已下播或 `live_time` 已变成另一场开播，才给旧场封口。
        """
        from . import bili, record, registry

        def _query(check_flv):
            try:
                session = bili.shared_session(self.cookies, self.sessdata,
                                              room_id=self.room)
                state = bili.live_state(session, self.room)
                live = bool(state.get("live"))
                live_time = state.get("live_time")
                if (check_flv and live
                        and bili.flv_available(session, self.room) is False):
                    live = False
                return live, live_time
            except Exception as e:
                log(f"native: 查开播状态失败 {type(e).__name__}: {e}，按未知处理", "WARN")
                return None, None

        open_s = registry.open_session(self._record_dir, self.room,
                                       remark=self.remark)
        live, live_time = _query(open_s is not None)
        if open_s is None:
            open_s = self._unregistered_open(live, live_time)
            if open_s == "busy":
                return False
        if open_s is None and live is True:
            resumed = self._resume_resumable_final(live_time)
            if resumed == "busy":
                return False
            if resumed:
                return True
        if open_s is None:
            if live is None:
                from .post import session as post_session

                try:
                    resumable = post_session.resumable_final(
                        self._record_dir, self.room, remark=self.remark) is not None
                except Exception:
                    resumable = False
                if resumable:
                    # 直播状态查不到时不能把可续录旧稿放过去新开一场，否则旧稿
                    # 留着 resumable、新场又封出一个文件，后续两边都可能被发布。
                    log("native: 直播状态未知，但存在可续录旧稿，先不新开文件", "WARN")
                    return False
            self._live_time = live_time if live is True else None
            return True
        if live is False:
            # 和断流探活同一口径：一次非在播/仅 HLS 不能把还在播的一场切两半。
            time.sleep(OFFLINE_CONFIRM_DELAY)
            live, live_time = _query(True)
            if live is None:
                live, live_time = True, open_s.live_time

        old_path = open_s.path
        if open_s.continuation:
            from .post import session as post_session

            status = post_session.prepare_continuation(open_s, log)
            if status == "busy":
                log("native: 续录旧稿的 .part 还没准备好，暂不开新场", "WARN")
                return False
            if status in ("ineligible", "missing"):
                try:
                    registry.record_abort(self._record_dir, open_s.room,
                                          open_s.remark, old_path,
                                          f"continuation {status}")
                except Exception as e:
                    log(f"native: 清理过期续录登记失败 {type(e).__name__}: {e}",
                        "WARN")
                log(f"native: 旧续录场次已失效（{status}），清理后按当前状态判定",
                    "WARN")
                open_s = None
                if live is True:
                    resumed = self._resume_resumable_final(live_time)
                    if resumed == "busy":
                        return False
                    if resumed:
                        return True
                    open_s = self._unregistered_open(live, live_time)
                    if open_s == "busy":
                        return False
                if open_s is None:
                    if live is False:
                        self._ended_by_offline = True
                        log("native: 直播间未开播，旧续录已失效，不补新文件")
                        return False
                    self._live_time = live_time if live is True else None
                    return True
                old_path = open_s.path
        if live is None:
            same = True
        elif live:
            if live_time is not None and open_s.live_time is not None:
                same = live_time == open_s.live_time
            elif live_time is not None and open_s.live_time is None:
                same = not (open_s.at and live_time > open_s.at + 60)
            else:
                same = True
        else:
            same = False

        if same and os.path.isfile(old_path):
            if record.part_is_active(old_path):
                log("native: 旧场次的 .part 还有写者，暂不接入也不开新场", "WARN")
                return False
            self.out = open_s.out
            self._part = old_path
            self._resume = True
            if open_s.continuation and live is True and live_time is not None:
                self._live_time = live_time
            else:
                self._live_time = open_s.live_time or live_time
            self._started_wall = self._started_wall_from_path(open_s.out)
            if open_s.continuation:
                log(f"native: 续录同一场（复播续录）{self.room} -> {self._part}")
            else:
                log(f"native: 续录同一场 {self.room} -> {self._part}")
            return True

        kind, _result = self._finalize_old_session(open_s,
                                                   superseded=live is True)
        if kind in ("busy", "failed"):
            return False
        if live is False:
            self._ended_by_offline = True
            log("native: 直播间未开播，旧场次已收尾")
            return False
        self._live_time = live_time
        return True

    def _resume_resumable_final(self, live_time):
        from .post import session

        final = session.resumable_final(self._record_dir, self.room,
                                        remark=self.remark)
        if final is None:
            return None
        at = self._started_wall_from_path(final)
        log(f"native: 发现未公开旧稿 {final.name}，复播后接着录同一场")
        part = session.reopen_resumable(final, self._record_dir, self.room,
                                        self.remark, live_time, at, log=log)
        if part == "busy":
            log("native: 旧稿后处理或文件锁还没释放，暂不续录也不开新场", "WARN")
            return "busy"
        if not part:
            return None
        self.out = str(final)
        self._part = part
        self._resume = True
        self._live_time = live_time
        self._started_wall = at
        log(f"native: 续录同一场（杀掉旧后处理后续录）{self.room} -> {part}")
        return True

    def _prepare_resume(self):
        """截掉上个 worker 留下的半截尾，并算出续写时间戳的起点。"""
        from . import flv, record

        path = self._part
        try:
            complete, end, _video_end, _size = record.scan_tags(path)
        except Exception:
            complete, end = False, None
        if end is None:
            log("native: 续录文件没有完整 tag，按同一路径重录", "WARN")
            try:
                os.unlink(path)
            except OSError as e:
                log(f"native: 清理不可续录文件失败 {e}", "WARN")
            self._resume = False
            return
        if not complete:
            removed = record.truncate_at(path, end)
            try:
                now_size = os.path.getsize(path)
            except OSError:
                now_size = -1
            if now_size != end:
                log(f"native: 续录截尾失败（剩 {now_size} 字节，应为 {end}，"
                    f"截掉 {removed}），按同一路径重录", "WARN")
                try:
                    os.unlink(path)
                except OSError as e:
                    log(f"native: 清理不可续录文件失败 {e}", "WARN")
                self._resume = False
                return
            log(f"native: 续录前截掉不完整尾（保留到 {end} 字节）", "WARN")
        offset = flv.last_timestamp_ms(path)
        if offset is None:
            log("native: 续录文件读不出时间戳，按同一路径重录", "WARN")
            try:
                os.unlink(path)
            except OSError as e:
                log(f"native: 清理不可续录文件失败 {e}", "WARN")
            self._resume = False
            return
        self._append_offset = offset + 1
        if self._append_offset > flv.FLV_TS_MAX_MS:
            raise RuntimeError("续录时间戳超出 FLV 上限")
        log(f"native: 续录 {os.path.basename(path)}，"
            f"新段从 {self._append_offset}ms 接上")

    def _seal(self):
        """按这一场有没有可播内容、是否完整落盘决定封口成 .flv 还是留档 .broken。"""
        from . import record

        # 泵线程还在往文件里追加时封口，封的是个还在变的文件，后处理会边读边写。
        pump = self._pump_thread
        if pump is not None and pump.is_alive():
            pump.join(timeout=5.0)
            if pump.is_alive():
                self._fatal = self._fatal or "写盘线程没有退出"
        has_product = os.path.exists(self._part)
        has_content = has_product and record.has_content(self._part)
        if self._interrupted and not self._ended_by_offline and not self._duration_ended:
            if has_content:
                log(f"native: 收到停止，保留 {os.path.basename(self._part)} 待续录",
                    "WARN")
                return
            if has_product:
                try:
                    os.unlink(self._part)
                except OSError as e:
                    log(f"native: 清理空产物失败 {e}", "WARN")
            self._record_abort("中断时没有产物")
            log("native: 中断时没有可播内容，不留产物（登记簿已记作废）", "WARN")
            return
        ok = (self._completed and not self._fatal and self._pump_error is None
              and has_content
              and (self._packets > 0 or (self._resume and has_content)))
        if not ok and not self._fatal:
            self._fatal = "native: 录制没有正常结束"
        if not has_content:
            # 0 字节 / 只有 FLV 头 / 一个包都没解出来：没有可播内容。连 0 字节的
            # .broken 都不留：留着只会让下游和人工对着一份空文件再查一遍。
            # 未开播房间启动试录、404 空场都会走到这里，属于正常等待，不打 ERR。
            if has_product:
                try:
                    os.unlink(self._part)
                except OSError as e:
                    log(f"native: 清理空产物失败 {e}", "WARN")
            self._record_abort(self._fatal or "没有可播内容")
            log("native: 这一场没有可播内容，不留产物（登记簿已记作废）", "WARN")
            return
        if not ok:
            log(f"native: 这一场不可信（{self._fatal}），不按成功产物封口", "ERR")
        if not ok and self._salvage_fatal():
            return
        if not ok:
            # 救不回来才改名 .broken：下游和人工都能看到它、能 salvage。
            try:
                os.replace(self._part, self.out + ".broken")
            except OSError as e:
                log(f"native: 标记坏段失败 {e}", "ERR")
            self._record_seal(broken=True)
            if self.notify is not None:
                self._notify_failure()
            return
        try:
            record.seal(self._part, self.out)
        except OSError as e:
            log(f"native: 封口失败 {e}", "ERR")
            return
        self._record_seal()
        size = os.path.getsize(self.out)
        duration = self._duration()
        log(f"native: 封口 {self.out}（{size / 1024 ** 2:.1f}MB，{duration:.0f}s）")
        self._write_meta(duration)
        self._notify_sealed(duration)

    def _record_open(self):
        """把「这一段开过、还没封口」记进登记簿。

        原来只有目录扫描一条恢复路径，登记簿里永远是空的：产物换个目录、或者
        文件名不合约定，崩溃恢复就彻底捞不到。
        """
        from . import record, registry

        if record.parse_part_name(os.path.basename(self._part)) is None:
            return
        try:
            ok = registry.record_open(self._out_dir(), self.room,
                                      self.remark, self._part,
                                      live_time=self._live_time)
            if not ok:
                log("native: 登记开段失败，续录只能靠目录兜底", "WARN")
        except Exception as e:
            log(f"native: 登记开段失败 {type(e).__name__}: {e}", "WARN")

    def _record_seal(self, broken=False):
        from . import record, registry

        if record.parse_part_name(os.path.basename(self._part)) is None:
            return
        try:
            registry.record_seal(self._out_dir(), self.room,
                                 self.remark, self._part, self.out, broken=broken)
        except Exception as e:
            log(f"native: 登记封口失败 {type(e).__name__}: {e}", "WARN")

    def _record_abort(self, reason=""):
        """这一场没有可用产物：把登记簿里那条 open 终结掉，别留孤儿账。"""
        from . import record, registry

        if record.parse_part_name(os.path.basename(self._part)) is None:
            return
        try:
            registry.record_abort(self._out_dir(), self.room,
                                  self.remark, self._part, reason=reason)
        except Exception as e:
            log(f"native: 登记作废失败 {type(e).__name__}: {e}", "WARN")

    def _out_dir(self):
        return os.path.dirname(os.path.abspath(self.out))

    def _salvage_fatal(self):
        """编码器或管道挂了也尽量把这一场救回来：截到最后一个完整 tag 再封口。

        实测被 kill 的 zc_pipe 产物尾部完整、能完整播放，仍然整场改名 .broken，
        而扫描器和归档都不看 .broken，几小时录像就此没人碰。几小时的录像因为最后
        几百字节的半个 tag 整场丢掉不值得。
        """
        from . import record

        if self._pump_error is not None:
            # 写盘本身出错（磁盘满）：内容不可信，也不该继续往这个分区写。
            return False
        if self._pump_thread is not None and self._pump_thread.is_alive():
            # 泵线程还在追加，这时候封口等于封一个还在变的文件。
            return False
        if not self._packets:
            return False
        if not os.path.exists(self._part):
            return False
        complete, end, _video_end, _size = record.scan_tags(self._part)
        if not complete and end is None:
            return False
        measured = record.media_duration(self._part)
        if not measured:
            return False
        if not complete:
            record.truncate_at(self._part, end)
            if record.scan_tags(self._part)[0] is not True:
                return False
        try:
            record.seal(self._part, self.out)
        except OSError as e:
            log(f"native: 抢救封口失败 {e}", "ERR")
            return False
        self._completed = True
        self._salvaged = True
        self._record_seal()
        duration = self._duration()
        log(f"native: 这一场异常结束（{self._fatal}），已截尾抢救封口 "
            f"{self.out}（{duration:.0f}s）", "WARN")
        self._write_meta(duration)
        self._notify_sealed(duration)
        return True

    def _duration(self):
        """这一场到底录了多久，只按产物文件算。

        墙钟会把断流空档算进去：实测一场墙钟 394 秒、文件只有 242 秒，而这个数会
        进 meta、投稿的起止时间和查重时长。文件读不出时长就返回 0 并记
        `duration_source="unknown"`（下游按未知时长处理），墙钟只进日志。
        """
        from . import record

        measured = record.media_duration(self.out)
        if measured:
            self._duration_source = "file"
            return measured
        self._duration_source = "unknown"
        wall = round(time.monotonic() - self._started, 3)
        log(f"native: 产物文件测不出时长，meta 记 0（墙钟 {wall:.0f}s 仅供参考）", "WARN")
        return 0

    def _notify_file_sealed(self, path, started_wall, superseded=False):
        if self.on_sealed is None:
            return
        from . import record

        try:
            duration = record.media_duration(path) or 0.0
        except Exception:
            duration = 0.0
        info = {
            "file": os.path.abspath(path),
            "room": str(self.room),
            "started": time.strftime("%Y-%m-%dT%H:%M:%S",
                                     time.localtime(started_wall)),
            "duration": f"{duration:.0f}",
            "cancel": self.cancel,
        }
        if superseded:
            info["superseded"] = True
        try:
            self.on_sealed(info)
        except Exception as e:
            log(f"native: 封口回调失败 {type(e).__name__}: {e}", "ERR")

    def _notify_sealed(self, duration):
        if self.on_sealed is None:
            return
        info = {
            "file": os.path.abspath(self.out),
            "room": str(self.room),
            "started": time.strftime("%Y-%m-%dT%H:%M:%S",
                                     time.localtime(self._started_wall)),
            "duration": f"{duration:.0f}",
            "cancel": self.cancel,
        }
        try:
            self.on_sealed(info)
        except Exception as e:
            log(f"native: 封口回调失败 {type(e).__name__}: {e}", "ERR")

    def _write_meta(self, duration):
        """按后处理契约写 meta：下游靠它判断这一段是哪条链路录的、录了多少。

        走 `post.meta.update_meta` 而不是直接 json.dump：它带跨进程锁，也负责
        状态机留痕。native 只作字段标在 meta 里，不进文件名。
        """
        from .post import meta as post_meta

        encoder_stats = {
            key: self._enc_stats[key]
            for key in ("encoded", "received", "decode_fail", "encode_fail", "write_fail")
            if key in self._enc_stats
        }
        try:
            post_meta.update_meta(
                self.out,
                native=True,
                room=self.room,
                remark=self.remark,
                started=time.strftime("%Y-%m-%dT%H:%M:%S",
                                      time.localtime(self._started_wall)),
                duration_sec=duration,
                duration_source=self._duration_source,
                frames=self._packets,
                reconnects=self._reconnects,
                bytes=os.path.getsize(self.out),
                salvaged=self._salvaged or None,
                outages=self._outages or None,
                outage_seconds=(
                    round(sum(o["seconds"] for o in self._outages), 1)
                    if self._outages else None),
                fatal_reason=self._fatal or None,
                **encoder_stats,
            )
        except Exception as e:
            log(f"native: meta 写入失败 {type(e).__name__}: {e}", "WARN")

    def _notify_failure(self):
        try:
            self.notify(f"{self.remark} 这一场没录成", self._fatal or "录制异常结束")
        except Exception as e:
            log(f"native: 通知失败 {type(e).__name__}: {e}", "WARN")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("room", type=int)
    parser.add_argument("--out", required=True)
    parser.add_argument("--duration", type=float, default=0.0)
    parser.add_argument("--url")
    parser.add_argument("--preview", action="store_true", help="把原生输出同时当直播流推出去")
    parser.add_argument("--preview-host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=19170)
    args = parser.parse_args()
    setup()
    NativeRoom(args.room, args.out, args.duration, args.url,
               preview=args.preview, port=args.port,
               preview_host=args.preview_host).run()


if __name__ == "__main__":
    main()
