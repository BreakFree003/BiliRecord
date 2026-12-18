#!/usr/bin/env python3
"""按真实抓包节奏回放一段直播原始 FLV，供 e2e 复现 CDN 突发到达。

先抓原始流与到达轨迹：

    .venv/bin/python tools/capture_live.py --room 10001 --seconds 90 \\
        --out recordings/livecap.flv

再回放：

    .venv/bin/python tools/replay_capture.py --file recordings/livecap.flv \\
        --trace recordings/livecap.flv.arrival.jsonl --port 19390

轨迹每行是 {"t_ms": 相对连接建立的毫秒, "n": 该次读到的字节数}；数据按原字节
原节奏发给客户端，不按媒体时间戳重新平滑，因此会保留真实直播里 1 秒以上的
突发间隔。每个新连接都从轨迹开头重放。
"""

import argparse
import json
import pathlib
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def load_trace(path):
    events = []
    for line in pathlib.Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            item = json.loads(line)
            events.append((int(item["t_ms"]), int(item["n"])))
    if not events:
        raise SystemExit(f"空轨迹：{path}")
    return events


def make_handler(raw, events, log):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            self.close_connection = True
            if self.path not in ("/stream.flv", "/"):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/x-flv")
            self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            started = time.monotonic()
            pos = 0
            sent = 0
            for t_ms, n in events:
                if pos >= len(raw):
                    break
                target = started + t_ms / 1000.0
                delay = target - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                end = min(pos + n, len(raw))
                try:
                    self.connection.sendall(raw[pos:end])
                except OSError:
                    log(f"客户端断开，已发 {sent} 字节")
                    return
                sent += end - pos
                pos = end
            log(f"回放结束，已发 {sent} 字节")

    return Handler


def serve(file_path, trace_path, port, quiet=False):
    def log(msg):
        if not quiet:
            print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)

    events = load_trace(trace_path)
    raw = pathlib.Path(file_path).read_bytes()
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(raw, events, log))
    server.daemon_threads = True
    if not quiet:
        log(f"抓包回放 http://127.0.0.1:{port}/stream.flv（{len(events)} 块，"
            f"{len(raw)} 字节，{events[-1][0]}ms）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--file", required=True, help="原始抓包 FLV 文件")
    parser.add_argument("--trace", required=True, help="到达轨迹 JSONL（.arrival.jsonl）")
    parser.add_argument("--port", type=int, default=19390)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()
    serve(args.file, args.trace, args.port, quiet=args.quiet)


if __name__ == "__main__":
    main()
