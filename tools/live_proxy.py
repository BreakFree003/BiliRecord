#!/usr/bin/env python3
"""真实直播流的故障代理：把 B 站直播 FLV 中继一遍，期间注入各种网络异常。

和 `tools/fault_proxy.py` 的区别：那个回放本地文件、只模拟断流；这个是**透明反向代理**，
上游是真正的直播间，所以能测编码器/解码器/弹幕/重连在真实码流下的行为。

典型用法（先起上游地址，再让 bilirec 拉代理）：

    URL=$(python -c "from bilirec import bili; print(bili.play_url(...))")
    python tools/live_proxy.py --upstream "$URL" --port 19390 \
        --cut-every 30 --outage 5 --jitter 0.08 --jitter-prob 0.1 \
        --throttle 500000 --stall-after 20 --stall-for 4

    .venv/bin/python -m bilirec 10001 --play-url http://127.0.0.1:19390/stream.flv

故障一览：
    --cut-every N      每条连接活到 N 秒就掐断（模拟换网、CDN 踢连接）
    --outage S         掐断后 S 秒内拒绝所有新连接（模拟网络真断）
    --jitter S         每个数据块额外延迟 0~S 秒，--jitter-prob 控制发生概率
    --throttle B       带宽上限（字节/秒），0 不限
    --stall-after S    每条连接吐 S 秒后卡住不发电（连接不断开）
    --stall-for S      卡住持续多久
    --corrupt-prob P   按概率篡改数据块的字节（长度不变，测解码失败回退）
    --chaos-every S    每隔 S 秒从**已配置**的故障里随机挑一个触发，用来做长跑
"""

import argparse
import json
import pathlib
import random
import socket
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Conn:
    """一条下游连接的故障状态。掐断/卡顿都必须每连接只发生一次。"""

    def __init__(self, started):
        self.started = started
        self.cut_done = False
        self.stalled = False


# 限速允许「欠账」多久。见 Faults.delay：太小会把读上游的耗时也算成落后、
# 每块重置一次累计，速率退化成「每块睡满」；太大则卡顿之后一次性补发。
THROTTLE_CREDIT = 0.5


class Faults:
    """故障判定的全部状态。纯逻辑 + 一个 rng，方便用假时钟测。"""

    def __init__(self, cut_every=0.0, outage=0.0, stall_after=0.0, stall_for=0.0,
                 throttle=0.0, jitter=0.0, jitter_prob=0.0, corrupt_prob=0.0,
                 chaos_every=0.0, seed=0):
        self.cut_every = cut_every
        self.outage = outage
        self.stall_after = stall_after
        self.stall_for = stall_for
        self.throttle = throttle
        self.jitter = jitter
        self.jitter_prob = jitter_prob
        self.corrupt_prob = corrupt_prob
        self.chaos_every = chaos_every
        self.rng = random.Random(seed)
        self._due = None        # 按带宽算出来的「下一块最早可发时刻」
        self._lock = threading.Lock()
        self._outage_until = 0.0
        self._last_chaos = 0.0
        self._counts = {"cut": 0, "outage": 0, "stall": 0, "throttle": 0,
                        "jitter": 0, "corrupt": 0}

    def note(self, kind, n=1):
        with self._lock:
            self._counts[kind] = self._counts.get(kind, 0) + n

    def snapshot(self):
        with self._lock:
            return dict(self._counts)

    def begin_outage(self, now):
        with self._lock:
            self._outage_until = now + self.outage
            self._counts["outage"] += 1

    def in_outage(self, now):
        with self._lock:
            return now < self._outage_until

    def should_cut(self, conn, now):
        """这条连接活满 cut_every 时返回 True，且只返回一次。"""
        if not self.cut_every or conn.cut_done:
            return False
        if now - conn.started < self.cut_every:
            return False
        conn.cut_done = True
        return True

    def stall_remaining(self, conn, now):
        """返回还要卡多久（秒）；0 表示不在卡顿窗口里。"""
        if not self.stall_for or not self.stall_after:
            return 0.0
        age = now - conn.started
        if age < self.stall_after:
            return 0.0
        left = self.stall_after + self.stall_for - age
        if left <= 0 or conn.stalled:
            return 0.0
        conn.stalled = True
        self.note("stall")
        return left

    def delay(self, nbytes, now):
        """这一块该等多久。

        按**截止时间**算，不是「每块睡 块大小/带宽」：块还要花时间从上游读，
        两段相加的话实际速率 = 块大小/(读耗时 + 睡眠)，必然低于配置值
        （配 200KB/s 实测只有 143KB/s，8KB 块时只有 61KB/s）。这里维护一个
        「下一块最早可以发出去的时刻」，逐块往后推 块大小/带宽，读耗时自然被
        算在里面。

        额度只许落后一点点：`_due` 落后超过 `THROTTLE_CREDIT` 就重新对齐到 now。
        完全对齐到 now 的话，每块从上游读花的几十毫秒会被当成「已经落后」而重置，
        累计又退回成每块睡满 —— 速率依旧偏低；完全不封顶的话，卡住 5 秒之后会
        一次性灌一大坨把 muxer 冲垮。
        """
        total = 0.0
        if self.throttle:
            if self._due is None or now - self._due > THROTTLE_CREDIT:
                self._due = now
            self._due += nbytes / float(self.throttle)
            total = max(0.0, self._due - now)
            if total:
                self.note("throttle")
        if self.jitter and self.jitter_prob:
            if self.rng.random() < self.jitter_prob:
                total += self.rng.uniform(0.0, self.jitter)
                self.note("jitter")
        return total

    def maybe_corrupt(self, chunk):
        if not self.corrupt_prob or self.rng.random() >= self.corrupt_prob:
            return chunk
        self.note("corrupt")
        data = bytearray(chunk)
        for _ in range(max(1, len(data) // 32)):
            data[self.rng.randrange(len(data))] ^= 0xFF
        return bytes(data)

    def chaos_tick(self, now):
        """按间隔从已配置的故障里挑一个触发，返回故障名（没触发返回 None）。"""
        if not self.chaos_every:
            return None
        if now - self._last_chaos < self.chaos_every:
            return None
        self._last_chaos = now
        choices = []
        if self.outage:
            choices.append("outage")
        if self.stall_for and self.stall_after:
            choices.append("stall")
        if not choices:
            return None
        pick = self.rng.choice(choices)
        return pick


def _open_upstream(url, timeout=8.0):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
        "Referer": "https://live.bilibili.com/",
        "Accept": "*/*",
    })
    return urllib.request.urlopen(req, timeout=timeout)


def make_handler(faults, upstream, chunk_size, log):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            self.close_connection = True
            if self.path not in ("/stream.flv", "/"):
                self.send_error(404)
                return
            now = time.monotonic()
            if faults.in_outage(now):
                log("拒绝新连接（断网中）")
                self.close_connection = True
                try:
                    self.connection.close()
                except OSError:
                    pass
                return
            try:
                up = _open_upstream(upstream)
            except Exception as e:
                log(f"上游打不开：{type(e).__name__}: {e}")
                self.send_error(502)
                return
            # 先读一块再回 200：真直播的 CDN 常有几百毫秒～几秒的握手延迟，
            # 直接回 200 会让客户端（ffmpeg）以为连上了却没有数据，表现成
            # 「已恢复但没有新帧」，比断流更难排查。
            try:
                # 只读一小块就回 200，**不要**再补齐到 chunk_size 再回：CDN 的首块
                # 常常远小于 64KB，补读会把握手拖住（实测上游发 4096 字节后停 1.5 秒，
                # 第二个 read 就等了 1585 毫秒，ffmpeg 的 av.open 也一起卡这么久）。
                # 首块剩下的部分交给下面的中继循环，按 pending 先发出去。
                first = up.read(4096)
            except Exception as e:
                log(f"上游首包失败：{type(e).__name__}: {e}")
                self.send_error(502)
                return
            if not first:
                log("上游首包为空")
                self.send_error(502)
                return
            log("开始中继")
            self.send_response(200)
            self.send_header("Content-Type", "video/x-flv")
            # 用 Connection: close 的「读到 EOF 为止」语义透传，不用 chunked：
            # chunked 每块都要写长度前缀，掐断那一刻缓冲区里可能留着半截
            # `长度\r\n 数据`，刷出去就是本代理自己造出的坏包
            # （ffmpeg 会报 Packet corrupt / Track size mismatch）。
            # 现实中直播 CDN 也多用 close 语义。
            self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            conn = Conn(time.monotonic())

            def abort(reason):
                """模拟真实网络的断连：正常关闭 TCP，不发 RST。

                用 SO_LINGER=0 发 RST 会把握手/分块写到一半的数据直接撕掉，
                客户端里的解复用器会读到半截 chunk 并当成有效数据，报出
                `Packet corrupt` / `Track size mismatch`，然后卡在解码里
                表现为「连上了但没有新帧」——那是测试工具的 bug，不是被测代码
                的缺陷。真实断网是数据不再到达，连接由超时/EOF 结束。
                """
                faults.note("cut")
                # 直接关连接，不补 chunked 终止块：补了终止块等于告诉客户端
                # 「这是一个完整的响应」，ffmpeg 会把断开当成正常流结束；
                # 真实断网是数据戛然而止，客户端读到的是传输层 EOF。
                try:
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                log(f"掐断（{reason}）")

            try:
                pending = first
                while True:
                    now = time.monotonic()
                    if faults.should_cut(conn, now):
                        abort(f"活满 {faults.cut_every:.0f}s")
                        return
                    left = faults.stall_remaining(conn, now)
                    if left:
                        log(f"卡住 {left:.1f}s（连接不断开）")
                        time.sleep(left)
                        continue
                    if pending:
                        data, pending = pending, b""
                    else:
                        data = up.read(chunk_size)
                    if not data:
                        log("上游结束")
                        break
                    wait = faults.delay(len(data), now)
                    if wait:
                        time.sleep(wait)
                    data = faults.maybe_corrupt(data)
                    # 直接写底层 socket：BaseHTTPRequestHandler 的 wfile 是
                    # BufferedReader，掐断时缓冲区里的残留会以错误顺序刷出，
                    # ffmpeg 报 `Stream ends prematurely at 2097152`（正好 2MB）。
                    self.connection.sendall(data)
            except (BrokenPipeError, ConnectionResetError):
                log("客户端断开")
            except Exception as e:
                log(f"中继异常 {type(e).__name__}: {e}")
            finally:
                try:
                    up.close()
                except Exception:
                    pass
                if faults.outage:
                    faults.begin_outage(time.monotonic())

    return Handler


def serve(faults, upstream, port, chunk_size, stats_path=""):
    def stamp(msg):
        print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(
        faults, upstream, chunk_size, stamp))
    server.daemon_threads = True
    stamp(f"故障代理 http://127.0.0.1:{port}/stream.flv -> 上游已就绪")
    stamp(f"配置：{json.dumps({k: v for k, v in vars(faults).items() if not k.startswith('_') and k != 'rng'})}")

    def dump_stats():
        while True:
            time.sleep(5.0)
            stats = faults.snapshot()
            if stats_path:
                try:
                    with open(stats_path, "w", encoding="utf-8") as fh:
                        json.dump(stats, fh)
                except OSError:
                    pass

    threading.Thread(target=dump_stats, daemon=True, name="stats").start()
    chaos_thread = None
    if faults.chaos_every:
        def chaos_loop():
            while True:
                time.sleep(1.0)
                action = faults.chaos_tick(time.monotonic())
                if action == "outage":
                    faults.begin_outage(time.monotonic())
                    stamp("chaos: 进入断网")
                elif action == "stall":
                    stamp("chaos: 触发卡顿（下一条连接生效）")

        chaos_thread = threading.Thread(target=chaos_loop, daemon=True, name="chaos")
        chaos_thread.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def build_parser():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--upstream", default="", help="上游直播 FLV 地址（留空则用 --room 现取）")
    p.add_argument("--room", default="", help="直播间短号/真号，就地取一次真实地址")
    p.add_argument("--cookies", default="", help="带登录态的 cookies.txt（可选）")
    p.add_argument("--port", type=int, default=19390)
    p.add_argument("--chunk", type=int, default=65536, help="一次读多少字节")
    p.add_argument("--cut-every", type=float, default=0.0, help="每条连接活多少秒后掐断")
    p.add_argument("--outage", type=float, default=0.0, help="掐断后拒绝连接多少秒")
    p.add_argument("--jitter", type=float, default=0.0, help="单块最大额外延迟（秒）")
    p.add_argument("--jitter-prob", type=float, default=0.0, help="抖动的发生概率 0~1")
    p.add_argument("--throttle", type=float, default=0.0, help="带宽上限，字节/秒")
    p.add_argument("--stall-after", type=float, default=0.0, help="每条连接吐多少秒后卡住")
    p.add_argument("--stall-for", type=float, default=0.0, help="卡住多少秒")
    p.add_argument("--corrupt-prob", type=float, default=0.0, help="篡改数据块的概率")
    p.add_argument("--chaos-every", type=float, default=0.0, help="每隔多少秒随机触发一次")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--stats", default="", help="把故障计数定期写到这个文件")
    return p


def resolve_upstream(args):
    """没给 --upstream 时，按 --room 现场取一次真实直播地址（签名会过期，不能复用）。"""
    if args.upstream:
        return args.upstream
    if not args.room:
        raise SystemExit("要么给 --upstream，要么给 --room")
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
    from bilirec import bili

    cookies_path = args.cookies or ""
    sess = bili.session(cookies_path) if cookies_path else bili.session()
    info = bili.room(sess, args.room)
    return bili.play_url(sess, str(info["room_id"]))


def main():
    args = build_parser().parse_args()
    faults = Faults(
        cut_every=args.cut_every, outage=args.outage,
        stall_after=args.stall_after, stall_for=args.stall_for,
        throttle=args.throttle, jitter=args.jitter, jitter_prob=args.jitter_prob,
        corrupt_prob=args.corrupt_prob, chaos_every=args.chaos_every, seed=args.seed)
    upstream = resolve_upstream(args)
    serve(faults, upstream, args.port, args.chunk, args.stats)


if __name__ == "__main__":
    main()
