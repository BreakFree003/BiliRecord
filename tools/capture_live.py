#!/usr/bin/env python3
"""原样抓取一段直播 FLV 与数据块到达轨迹，供 replay_capture.py 回放或离线分析。

    .venv/bin/python tools/capture_live.py --room 10001 --seconds 90 \\
        --out recordings/livecap.flv

输出：
    <out>                 原始 FLV 字节（只裁掉末尾没收完的半个 tag）
    <out>.arrival.jsonl   每行 {"t_ms": 相对开始的毫秒, "n": 本次读到的字节数}
    <out>.capture.json    字节数、块数、到达间隔统计

不做解封装/转码/限速，读到的字节按原顺序写盘，因此回放时能重现 CDN 攒包造成的
1 秒以上突发间隔。
"""

import argparse
import json
import pathlib
import sys
import time
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from bilirec import bili

FLV_HEADER_LEN = 13


def _headers_for(session):
    headers = {"User-Agent": bili.UA, "Referer": bili.REFERER,
               "Accept": "*/*", "Connection": "close"}
    cookie = "; ".join(f"{k}={v}" for k, v in session.cookies.get_dict().items())
    if cookie:
        headers["Cookie"] = cookie
    return headers


def _resolve_url(args):
    if args.url:
        return args.url
    session = bili.session(args.cookies, None)
    url = bili.play_url_candidates(session, str(args.room), qn=args.qn,
                                   fresh=True)[0]["url"]
    return url


def _trim_trailing_partial_tag(data):
    if len(data) < FLV_HEADER_LEN or data[:3] != b"FLV":
        return data
    pos = FLV_HEADER_LEN
    last_good = pos
    while pos + 11 <= len(data):
        kind = data[pos] & 0x1F
        size = int.from_bytes(data[pos + 1:pos + 4], "big")
        end = pos + 11 + size + 4
        if kind not in (8, 9, 18) or end > len(data):
            break
        last_good = end
        pos = end
    return data[:last_good]


def capture(url, out_path, seconds, chunk_size=8192, cookies=""):
    out_path = pathlib.Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    trace_path = pathlib.Path(str(out_path) + ".arrival.jsonl")
    part = pathlib.Path(str(out_path) + ".part")
    trace_part = pathlib.Path(str(trace_path) + ".part")
    session = bili.session(cookies or None, None)
    req = urllib.request.Request(url, headers=_headers_for(session))
    started = time.monotonic()
    total = 0
    chunks = 0
    gaps = []
    last = started
    with urllib.request.urlopen(req, timeout=20) as resp, open(part, "wb") as f, \
            open(trace_part, "w", encoding="utf-8") as tf:
        if resp.status != 200:
            raise SystemExit(f"上游返回 HTTP {resp.status}")
        while time.monotonic() - started < seconds:
            data = resp.read1(chunk_size)
            now = time.monotonic()
            if not data:
                break
            f.write(data)
            tf.write(json.dumps({"t_ms": round((now - started) * 1000),
                                 "n": len(data)}) + "\n")
            if chunks:
                gaps.append(now - last)
            last = now
            chunks += 1
            total += len(data)
    raw = _trim_trailing_partial_tag(part.read_bytes())
    partial_tail = total - len(raw)
    events = []
    remain = len(raw)
    for line in trace_part.read_text(encoding="utf-8").splitlines():
        item = json.loads(line)
        if remain <= 0:
            break
        n = min(int(item["n"]), remain)
        events.append({"t_ms": int(item["t_ms"]), "n": n})
        remain -= n
    part.write_bytes(raw)
    trace_part.write_text("\n".join(json.dumps(e) for e in events) + "\n",
                          encoding="utf-8")
    part.rename(out_path)
    trace_part.rename(trace_path)
    gaps_sorted = sorted(gaps)
    summary = {
        "bytes": len(raw),
        "chunks": len(events),
        "captured_s": round(last - started, 2),
        "trimmed_tail_bytes": partial_tail,
        "max_gap_ms": round(max(gaps) * 1000, 1) if gaps else 0,
        "gaps_gt_500ms": sum(1 for g in gaps if g > 0.5),
        "gaps_gt_1000ms": sum(1 for g in gaps if g > 1.0),
        "sum_gaps_gt_1000ms_s": round(sum(g for g in gaps if g > 1.0), 2),
        "p95_gap_ms": round(gaps_sorted[int(len(gaps_sorted) * 0.95)] * 1000, 1)
        if gaps else 0,
    }
    pathlib.Path(str(out_path) + ".capture.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--room", default="", help="直播间短号/真号，就地取真实地址")
    parser.add_argument("--url", default="", help="已经取好的直播原始 FLV 地址")
    parser.add_argument("--cookies", default="", help="带登录态的 cookies.txt（可选）")
    parser.add_argument("--qn", type=int, default=400, help="取流清晰度，默认 400")
    parser.add_argument("--seconds", type=float, default=90.0, help="抓多少秒")
    parser.add_argument("--out", required=True, help="输出 FLV 路径")
    args = parser.parse_args()
    if not args.room and not args.url:
        parser.error("要么给 --room，要么给 --url")
    url = _resolve_url(args)
    summary = capture(url, args.out, args.seconds, cookies=args.cookies)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
