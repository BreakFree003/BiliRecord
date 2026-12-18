#!/usr/bin/env python3
"""断流重连量化脚本：同一场景对比改动前基线与当前实现。

    # 先用 git worktree 准备基线代码（例如 156cfac）
    git worktree add /tmp/bilirec-baseline-156cfac 156cfac
    # 交错跑 20 次并输出 JSON
    .venv/bin/python tools/reconnect_bench.py --baseline /tmp/bilirec-baseline-156cfac \
        --scenario short --runs 20 --out /tmp/short.json
    .venv/bin/python tools/reconnect_bench.py --baseline /tmp/bilirec-baseline-156cfac \
        --scenario failover --runs 20 --out /tmp/failover.json

测的是进程内 NativeRoom 的断流空档（outages 同口径）、重连次数、接口调用和实际
打开过哪些候选；打开源用假容器+真实 _pause，接口用进程内假 B 站，不访问外网。
这是慢测/证据脚本，不进默认单测。
"""

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _p95(values):
    values = sorted(values)
    if not values:
        return None
    return values[max(0, int(len(values) * 0.95) - 1)]


def _run_single(repo, scenario, runs, out_path):
    repo = str(Path(repo).resolve())
    sys.path.insert(0, repo)
    sys.path.insert(1, str(Path(repo) / "tests"))
    os.environ["BILIREC_TEST_NO_DANMAKU"] = "1"

    from test_native_room_lifecycle import (
        EncoderFactory,
        FakeContainer,
        FlakyContainer,
    )

    from bilirec import bili
    from bilirec import native_room as nr

    hosts = ["a.example.com", "b.example.com"]
    urls = {h: f"http://{h}/live.flv?expires=0" for h in hosts}

    def candidate(host):
        return {"url": urls[host], "host": host, "expires": 0, "qn": 400}

    samples = []
    for run in range(runs):
        api_calls = []
        room_calls = []
        open_calls = []
        responses = {}
        if scenario == "short":
            # 当前地址仍有效，候选池另有备选；基线每次刷新接口。
            responses[1] = [candidate("a.example.com"), candidate("b.example.com")]
            for idx in range(2, 100):
                responses[idx] = [candidate("a.example.com")]
        else:
            # 首选 host 404，下一候选可用。基线只看第一条，后续刷新依次给 A、B。
            responses[1] = [candidate("a.example.com"), candidate("b.example.com")]
            responses[2] = [candidate("a.example.com")]
            for idx in range(3, 100):
                responses[idx] = [candidate("b.example.com")]

        def fake_room(session, room_id, timeout=10, room_calls=room_calls):
            room_calls.append((room_id, timeout))
            return {"room_id": 8888}

        def fake_candidates(session, room_id, qn=10000, fresh=False, timeout=10,
                            api_calls=api_calls, responses=responses):
            idx = len(api_calls) + 1
            api_calls.append({"idx": idx, "qn": qn, "fresh": fresh,
                              "timeout": timeout})
            time.sleep(0.02)
            return responses[idx]

        bili.shared_session = lambda *a, **k: object()
        bili.room = fake_room
        bili.play_url_candidates = fake_candidates
        nr.NativeEncoder = EncoderFactory()

        output = str(Path(tempfile.gettempdir()) / f"bench-{run}.flv")
        room = nr.NativeRoom(10001, output, remark="测试主播", url=None)
        room._part = output + ".part"
        room._offline_confirmed = lambda: False

        def fake_open(room=room, open_calls=open_calls):
            host = ("a.example.com" if "a.example.com" in (room.url or "")
                    else "b.example.com")
            open_calls.append(host)
            if scenario == "short":
                time.sleep(0.02)
                if len(open_calls) == 1:
                    return (FlakyContainer(packets=1), 1280, 720, 30,
                            b"\x01\x02", b"")
                return (FakeContainer(packets=1, after=room.stop), 1280, 720,
                        30, b"\x01\x02", b"")
            if host == "a.example.com":
                time.sleep(0.02)
                raise OSError("host a 404")
            return (FakeContainer(packets=1, after=room.stop), 1280, 720, 30,
                    b"\x01\x02", b"")

        room._open_stream = fake_open
        room.url = room._url()
        room._started = time.monotonic()
        room._started_wall = time.time()
        started = time.monotonic()
        room._source()
        wall = time.monotonic() - started
        room.stop()
        samples.append({
            "run": run + 1,
            "outages": list(room._outages),
            "gap_s": room._outages[-1]["seconds"] if room._outages else None,
            "reconnects": room._reconnects,
            "api_calls": len(api_calls),
            "room_calls": len(room_calls),
            "open_calls": open_calls,
            "wall_s": round(wall, 3),
            "packets": room._packets,
        })

    gaps = [sample["gap_s"] for sample in samples
            if sample["gap_s"] is not None]
    summary = {
        "repo": repo,
        "scenario": scenario,
        "runs": runs,
        "median": statistics.median(gaps) if gaps else None,
        "p95": _p95(gaps),
        "max": max(gaps) if gaps else None,
        "reconnects": [sample["reconnects"] for sample in samples],
        "api_calls": [sample["api_calls"] for sample in samples],
        "open_calls": [sample["open_calls"] for sample in samples],
        "outage_counts": [len(sample["outages"]) for sample in samples],
    }
    payload = {"summary": summary, "samples": samples}
    Path(out_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


def _run_interleaved(args):
    result = {"runs": args.runs, "baseline": args.baseline,
              "current": str(Path(args.repo).resolve()), "scenario": args.scenario,
              "samples": {"baseline": [], "current": []}}
    for run in range(args.runs):
        pair = (("baseline", args.baseline), ("current", args.repo))
        for label, repo in pair:
            tmp = Path(tempfile.gettempdir()) / (
                f"reconnect_bench_{args.scenario}_{label}_{run}.json")
            subprocess.run(
                [sys.executable, str(Path(__file__).resolve()),
                 "--repo", str(repo), "--scenario", args.scenario,
                 "--runs", "1", "--out", str(tmp)],
                check=True, capture_output=True, text=True)
            sample = json.loads(tmp.read_text(encoding="utf-8"))["samples"][0]
            sample["run"] = run + 1
            result["samples"][label].append(sample)
    summaries = {}
    for label in ("baseline", "current"):
        samples = result["samples"][label]
        gaps = [sample["gap_s"] for sample in samples
                if sample["gap_s"] is not None]
        summaries[label] = {
            "runs": len(samples),
            "median": statistics.median(gaps) if gaps else None,
            "p95": _p95(gaps),
            "max": max(gaps) if gaps else None,
            "reconnects": [sample["reconnects"] for sample in samples],
            "api_calls": [sample["api_calls"] for sample in samples],
            "open_calls": [sample["open_calls"] for sample in samples],
            "outage_counts": [len(sample["outages"]) for sample in samples],
        }
    result["summary"] = summaries
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    print(json.dumps(summaries, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=str(ROOT), help="当前实现仓库路径")
    parser.add_argument("--baseline", help="基线 worktree 路径；给了就与 --repo 交错跑")
    parser.add_argument("--scenario", choices=["short", "failover"], required=True)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    if args.baseline:
        _run_interleaved(args)
    else:
        _run_single(args.repo, args.scenario, args.runs, args.out)


if __name__ == "__main__":
    main()
