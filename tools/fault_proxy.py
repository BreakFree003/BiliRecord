#!/usr/bin/env python3
"""故障注入器：把一段 FLV 当直播流吐出来，途中按需制造断流、卡顿、坏包。

    python tools/fault_proxy.py --file sample.flv --port 19390 --cut-every 3

默认（旧模式）从文件头开始按字节限速吐，吐完就 EOF，配合 --cut-every 测原地重连。

`--live-edge` 换成真直播的形态：每个新连接先给 FLV 头，再从「当前直播位置」
（按墙钟算，封顶到文件末尾）最近的视频关键帧开始，按每个 tag 自己的时间戳
到点再发。这样重连拿到的是直播边缘、不是从头重播，断流、卡顿、重连的时序
和真源一致。

    # 第 8 秒卡住 5 秒（保持连接），客户端应该 3 秒没新帧就看门狗重连
    python tools/fault_proxy.py --file s.flv --port 19390 --live-edge \
        --stall-at 8 --stall-for 5 --cut-every 9999

    # 第 6 秒和第 12 秒各把一个 tag 的载荷改坏（长度不变），模拟源站坏包
    python tools/fault_proxy.py --file s.flv --port 19390 --live-edge \
        --corrupt-at 6 --corrupt-at 12

    # 按 2 秒分桶攒包，每桶到点后一次性突发发出（桶间有 2 秒空档），
    # 模拟 CDN 攒包后突发到达；用来回归「>1 秒到达间隔不能重置输出时钟」
    python tools/fault_proxy.py --file s.flv --port 19390 --live-edge \
        --burst-hold 2 --cut-every 9999

    # 启动 0.1 秒后的 5 秒内，新连接一律返回 403（直链过期），之后恢复；
    # --reject-status 默认 503（限流）
    python tools/fault_proxy.py --file s.flv --port 19390 --live-edge \
        --reject-at 0.1 --reject-for 5 --reject-status 403

    # 第 6 秒和第 12 秒各掐断一次连接，并以 RST 结束（默认 FIN）
    python tools/fault_proxy.py --file s.flv --port 19390 --live-edge \
        --cut-at 6 --cut-at 12 --cut-rst --cut-every 9999

坏包只改 tag 载荷中间的一段字节，不动 FLV 头、tag 头和长度字段，和真实
上游丢包/花屏的形态一致。掐断默认用正常 FIN 关连接，--cut-rst 才用
SO_LINGER 0 发 RST，模拟 CDN/源站直接重置连接；--cut-at 可重复，每个断点
只掐一次。
"""

import argparse
import mmap
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FLV_HEADER_LEN = 13
REJECT_REASONS = {403: "forbidden", 503: "temporarily unavailable"}


def parse_tags(data):
    """返回 [(tag 起始偏移, 类型, 时间戳 ms, 载荷长度, 载荷起始)]，坏文件返回 []。"""
    if len(data) < FLV_HEADER_LEN or data[:3] != b"FLV":
        return []
    tags = []
    pos = FLV_HEADER_LEN
    while pos + 11 <= len(data):
        kind = data[pos] & 0x1F
        size = int.from_bytes(data[pos + 1:pos + 4], "big")
        ts = int.from_bytes(data[pos + 4:pos + 7], "big") | (data[pos + 7] << 24)
        payload = pos + 11
        end = payload + size
        if kind not in (8, 9, 18) or size > 8 * 1024 * 1024 or end + 4 > len(data):
            break
        tags.append((pos, kind, ts, size, payload))
        pos = end + 4
    return tags


def is_keyframe(data, tag):
    _off, kind, _ts, size, payload = tag
    return kind == 9 and size > 0 and (data[payload] >> 4) == 1


class _State:
    def __init__(self, raw, cut_every, outage, bitrate, stall_after, stall_for,
                 stall_at=0.0, corrupt_ats=(), live_edge=False,
                 reject_at=0.0, reject_for=0.0, reject_status=503,
                 cut_ats=(), cut_rst=False, burst_hold=0.0):
        self.data = bytearray(raw)
        self.tags = parse_tags(self.data)
        self.end_ts = max((t[2] for t in self.tags), default=0)
        self.cut_every = cut_every
        self.outage = outage
        self.bitrate = bitrate
        self.stall_after = stall_after
        self.stall_for = stall_for
        self.stall_at = stall_at
        self.live_edge = live_edge
        self.reject_at = reject_at
        self.reject_for = reject_for
        self.reject_status = reject_status
        self.stall_fired = False
        self.cut_ats = list(cut_ats)
        self.cut_fired = [False] * len(self.cut_ats)
        self.cut_rst = cut_rst
        self.outage_until = 0.0
        self.burst_hold = burst_hold
        self.cuts = 0
        self.lock = threading.Lock()
        self.t0 = time.monotonic()
        for at in corrupt_ats:
            self.corrupt(at)

    def enter_outage(self):
        with self.lock:
            self.outage_until = time.monotonic() + self.outage

    def in_outage(self):
        with self.lock:
            return time.monotonic() < self.outage_until

    def rejecting(self):
        """CDN 拒绝窗口：模拟直链过期/限流时新连接拿到 403/503 的那几秒。"""
        elapsed = time.monotonic() - self.t0
        return bool(self.reject_at) and self.reject_at <= elapsed < self.reject_at + self.reject_for

    def take_due_cut(self, ts_ms):
        """认领媒体时间已到点的断点，每个断点只触发一次。"""
        with self.lock:
            due = [i for i, at in enumerate(self.cut_ats)
                   if not self.cut_fired[i] and ts_ms >= at * 1000]
            for i in due:
                self.cut_fired[i] = True
            return bool(due)

    def corrupt(self, at_seconds):
        """把 at_seconds 之后第一个 tag 的载荷中段改成脏字节，长度不变。"""
        target_at = at_seconds * 1000
        tag = next((t for t in self.tags if t[2] >= target_at and t[3] >= 64), None)
        if tag is None:
            print(f"{time.strftime('%H:%M:%S')} 坏包注入跳过：{at_seconds}s 之后没有可改的 tag",
                  flush=True)
            return
        _off, _kind, ts, size, payload = tag
        start = payload + max(8, size // 3)
        stop = min(payload + size, start + 48)
        for i in range(start, stop):
            self.data[i] ^= 0xFF
        print(f"{time.strftime('%H:%M:%S')} 坏包注入：ts={ts}ms 的 tag 改了 {stop - start} 字节",
              flush=True)

    def live_playhead_ms(self):
        elapsed_ms = (time.monotonic() - self.t0) * 1000
        return min(elapsed_ms, self.end_ts)


def _start_offset(state):
    """直播边缘：从播放头之前最近的关键帧起（CDN 就是这么给的），返回 (偏移, ts)。"""
    playhead = state.live_playhead_ms()
    tags = state.tags
    before = None
    for tag in tags:
        if tag[2] > playhead:
            break
        if is_keyframe(state.data, tag):
            before = tag
    if before is not None:
        return before[0], before[2]
    for tag in tags:
        if is_keyframe(state.data, tag):
            return tag[0], tag[2]
    for tag in tags:
        if tag[2] >= playhead:
            return tag[0], tag[2]
    return len(state.data), state.end_ts


def _prefix_end(state):
    """新连接必须带的前缀：FLV 头 + 元数据 + AVC/AAC 序列头。

    直播 CDN 每次连接都会重发这几样，缺了序列头 ffmpeg 建不出解码器，
    直接从关键帧开始会报 Invalid data。
    """
    end = FLV_HEADER_LEN
    data = state.data
    for tag in state.tags:
        off, kind, _ts, size, payload = tag
        if off != end:
            break
        first = data[payload] if size else 0
        is_meta = kind == 18
        is_video_cfg = kind == 9 and size >= 2 and (first & 0x0F) == 7 and data[payload + 1] == 0
        is_audio_cfg = kind == 8 and size >= 2 and first == 0xAF and data[payload + 1] == 0
        if not (is_meta or is_video_cfg or is_audio_cfg):
            break
        end = payload + size + 4
    return end


def _cut_connection(state, handler):
    """默认用正常 FIN 关连接；--cut-rst 时用 SO_LINGER 0 让掐断以 RST 结束。

    FIN 和 live_proxy 同一口径：RST 会把写到一半的 HTTP/FLV 直接撕掉，客户端
    读到半截数据后报 corrupt，那是注入工具自己造出来的故障，不是被测录制器
    的缺陷。--cut-rst 是显式选择模拟 CDN/源站直接重置连接。
    """
    state.cuts += 1
    state.enter_outage()
    how = "RST" if state.cut_rst else "FIN"
    try:
        handler.close_connection = True
        handler.wfile.flush()
        if state.cut_rst:
            handler.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            handler.connection.close()
        else:
            handler.connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    print(f"{time.strftime('%H:%M:%S')} 掐断（第 {state.cuts} 次，{how}）", flush=True)


def _handle_live(state, handler):
    started = time.monotonic()
    offset, _ts = _start_offset(state)
    prefix = _prefix_end(state)
    offset = max(offset, prefix)
    body_len = prefix + max(0, len(state.data) - offset)
    handler.send_response(200)
    handler.send_header("Content-Type", "video/x-flv")
    handler.send_header("Content-Length", str(body_len))
    handler.send_header("Connection", "close")
    handler.end_headers()
    print(f"{time.strftime('%H:%M:%S')} 开始吐流（直播边缘 offset={offset}）", flush=True)
    try:
        handler.wfile.write(bytes(state.data[:prefix]))
        handler.wfile.flush()
    except OSError:
        print(f"{time.strftime('%H:%M:%S')} 客户端断开")
        return
    hold_ms = int(round(state.burst_hold * 1000)) if state.burst_hold > 0 else 0
    held = []
    held_bucket = None

    def flush_held(until=None):
        nonlocal held, held_bucket
        if until is not None:
            delay = until - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        burst = b"".join(bytes(state.data[tag[0]:tag[4] + tag[3] + 4])
                         for tag in held)
        if burst:
            handler.wfile.write(burst)
            handler.wfile.flush()
        held = []
        held_bucket = None

    try:
        for tag in state.tags:
            off, _kind, ts, _size, _payload = tag
            if off < offset:
                continue
            # 卡顿是「源站这一刻抖了一下」，全局只发生一次；每个新连接都卡就等于
            # 每次重连都被踹一脚，录不完还会被看门狗连续重连。
            if (state.stall_at and not state.stall_fired and ts >= state.stall_at * 1000):
                state.stall_fired = True
                print(f"{time.strftime('%H:%M:%S')} 卡住 {state.stall_for}s（ts={ts}ms，不关连接）",
                      flush=True)
                time.sleep(state.stall_for)
            one_shot_cut = state.take_due_cut(ts)
            if one_shot_cut or (state.cut_every and time.monotonic() - started > state.cut_every):
                _cut_connection(state, handler)
                return
            if hold_ms:
                bucket = int(ts // hold_ms)
                if held and bucket != held_bucket:
                    flush_held(state.t0 + (held_bucket + 1) * hold_ms / 1000.0)
                if not held:
                    held_bucket = bucket
                held.append(tag)
                continue
            due = state.t0 + ts / 1000.0
            now = time.monotonic()
            if due > now:
                time.sleep(min(due - now, 0.5))
            end = tag[4] + tag[3] + 4
            handler.wfile.write(bytes(state.data[off:end]))
            handler.wfile.flush()
        if held:
            flush_held(state.t0 + (held_bucket + 1) * hold_ms / 1000.0)
    except OSError:
        print(f"{time.strftime('%H:%M:%S')} 客户端断开")


def _handle_legacy(state, handler):
    handler.send_response(200)
    handler.send_header("Content-Type", "video/x-flv")
    handler.send_header("Content-Length", str(len(state.data)))
    handler.end_headers()
    started = time.monotonic()
    pos = 0
    stalled = False
    chunk = max(8192, int(state.bitrate * 0.05))
    while pos < len(state.data):
        if state.stall_after and not stalled and time.monotonic() - started > state.stall_after:
            stalled = True
            print(f"{time.strftime('%H:%M:%S')} 卡住 {state.stall_for}s（不关连接）", flush=True)
            time.sleep(state.stall_for)
        if time.monotonic() - started > state.cut_every:
            _cut_connection(state, handler)
            return
        try:
            handler.wfile.write(state.data[pos:pos + chunk])
            handler.wfile.flush()
        except OSError:
            print(f"{time.strftime('%H:%M:%S')} 客户端断开")
            return
        pos += chunk
        # 按「已发字节 / 目标码率」对齐，而不是每块睡固定 0.1 秒：写 socket 的
        # 系统调用本身有开销（小包在 macOS 上还能被延迟 ACK 拖慢），固定 sleep
        # 会让实际吐流速率只有目标的一半，复现装置把实时源变成慢动作，覆盖报告
        # 就会误报「无法归因」缺失。
        due = started + pos / max(1.0, state.bitrate)
        now = time.monotonic()
        if due > now:
            time.sleep(min(due - now, 0.5))


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            if self.path != "/stream.flv":
                self.send_error(404)
                return
            if state.in_outage():
                print(f"{time.strftime('%H:%M:%S')} 拒绝（断网中）", flush=True)
                self.close_connection = True
                return
            if state.rejecting():
                print(f"{time.strftime('%H:%M:%S')} 拒绝（{state.reject_status}，直链不可用窗口）",
                      flush=True)
                self.send_error(state.reject_status, REJECT_REASONS[state.reject_status])
                return
            if state.live_edge:
                _handle_live(state, self)
            else:
                _handle_legacy(state, self)

    return Handler


def serve(file_path, port, cut_every, outage, bitrate, stall_after=0.0, stall_for=0.0,
          stall_at=0.0, corrupt_at=(), live_edge=False, reject_at=0.0, reject_for=0.0,
          reject_status=503, cut_ats=(), cut_rst=False, burst_hold=0.0):
    # 用 mmap 而不是读进内存：长跑要喂几小时的 1080p，全读进来就是几个 GB。
    # ACCESS_COPY 让 --corrupt-at 的改写只留在映射里，不动磁盘上的样片。
    fh = open(file_path, "rb")
    data = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_COPY)
    state = _State(data, cut_every, outage, bitrate, stall_after, stall_for,
                   stall_at=stall_at, corrupt_ats=corrupt_at, live_edge=live_edge,
                   reject_at=reject_at, reject_for=reject_for,
                   reject_status=reject_status, cut_ats=cut_ats, cut_rst=cut_rst,
                   burst_hold=burst_hold)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state))
    server.daemon_threads = True
    mode = "直播边缘" if live_edge else "从头吐"
    print(f"fault proxy on http://127.0.0.1:{port}/stream.flv "
          f"（{mode}，每 {cut_every}s 断一次，断后 {outage}s 拒绝连接，"
          f"{len(state.tags)} 个 tag，{state.end_ts}ms）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", required=True, help="用来模拟直播的 FLV 文件")
    parser.add_argument("--port", type=int, default=19390)
    parser.add_argument("--cut-every", type=float, default=3.0, help="几秒掐一次连接")
    parser.add_argument("--outage", type=float, default=0.5, help="掐断后拒绝连接多久")
    parser.add_argument("--bitrate", type=float, default=1_000_000.0,
                        help="旧模式的吐流字节/秒（--live-edge 下按时间戳发，不看这个）")
    parser.add_argument("--stall-after", type=float, default=0.0,
                        help="旧模式：吐流多少秒后假装卡住（保持连接但不发数据）")
    parser.add_argument("--stall-at", type=float, default=0.0,
                        help="直播边缘模式：播到第几秒时卡住（保持连接不关）")
    parser.add_argument("--stall-for", type=float, default=0.0, help="卡住多少秒")
    parser.add_argument("--corrupt-at", type=float, action="append", default=[],
                        help="在这个媒体时间（秒）之后把一个 tag 的载荷改坏，可重复")
    parser.add_argument("--live-edge", action="store_true",
                        help="每个连接从当前直播位置最近的关键帧开始，按时间戳发")
    parser.add_argument("--reject-at", type=float, default=0.0,
                        help="代理启动后第几秒开始拒绝新连接（状态码见 --reject-status）")
    parser.add_argument("--reject-for", type=float, default=0.0, help="拒绝窗口持续多少秒")
    parser.add_argument("--reject-status", type=int, choices=sorted(REJECT_REASONS),
                        default=503,
                        help="拒绝窗口返回的 HTTP 状态码：403 模拟直链过期，"
                             "503 模拟限流（默认 503）")
    parser.add_argument("--cut-at", type=float, action="append", default=[],
                        help="直播边缘模式：播到第几秒时掐断一次连接（每个断点只掐一次，可重复）")
    parser.add_argument("--cut-rst", action="store_true",
                        help="掐断时用 TCP RST（SO_LINGER 0）代替默认 FIN，模拟对端重置连接")
    parser.add_argument("--burst-hold", type=float, default=0.0,
                        help="直播边缘模式：按 N 秒分桶攒包后一次性突发发送，桶间空档 N 秒")
    args = parser.parse_args()
    serve(args.file, args.port, args.cut_every, args.outage, args.bitrate,
          args.stall_after, args.stall_for, args.stall_at, args.corrupt_at,
          args.live_edge, args.reject_at, args.reject_for, args.reject_status,
          args.cut_at, args.cut_rst, args.burst_hold)


if __name__ == "__main__":
    main()
