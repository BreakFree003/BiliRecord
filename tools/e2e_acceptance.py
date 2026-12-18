#!/usr/bin/env python3
"""整链路验收：切片当直播流喂 daemon，真录制 + 真 ASR/分析，投稿和发布用假实现。

不会碰真 B 站账号，产物落在 --workdir，跑完打印一段 JSON 汇总。默认用
/tmp/e2e/clip15.flv（15 分钟切片）；换片段用 --clip。

    .venv/bin/python tools/e2e_acceptance.py --workdir /tmp/e2e-acc
"""

import argparse
import configparser
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_CLIP = "/tmp/e2e/clip15.flv"
CALLS = "calls.jsonl"


def _prepare(workdir, post_config, room, remark, port, real_upload=False):
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "records").mkdir(exist_ok=True)
    for stale in (workdir / CALLS,):
        if stale.exists():
            stale.unlink()

    parser = configparser.ConfigParser()
    parser.read(Path(post_config).expanduser(), encoding="utf-8")
    if not parser.has_section("default"):
        parser.add_section("default")
    section = parser["default"]
    for key in ("ai_disabled", "cover_enabled", "upload_enabled", "publish_enabled",
                "cleanup_enabled", "archive_enabled"):
        section[key] = "false" if key == "ai_disabled" else "true"
    if real_upload:
        section["upload_enabled"] = "true"
        section["publish_enabled"] = "true"
    section["scan_enabled"] = "true"
    with open(workdir / "post.conf", "w", encoding="utf-8") as fh:
        parser.write(fh)

    (workdir / "bilirec.toml").write_text(
        f'''record_dir = "{workdir / "records"}"
post_enabled = true
post_config = "{workdir / "post.conf"}"
preview = false
notify = false
width = 0
height = 0
fps = 0
poll_seconds = 30
disk_min_gb = 2

[[rooms]]
room_id = "{room}"
remark = "{remark}"
''', encoding="utf-8")


def _calls(workdir):
    path = workdir / CALLS
    if not path.exists():
        return []
    stages = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            stages.append(json.loads(line)["stage"])
        except (ValueError, KeyError):
            continue
    return stages


def _read_meta(workdir):
    files = list((workdir / "records").glob("*.meta.json"))
    if not files:
        return None
    return json.loads(max(files, key=os.path.getmtime).read_text(encoding="utf-8"))


def _run_daemon(workdir, port, real_upload=False):
    """子进程入口：fake 模式替换投稿/发布；real_upload 模式只投真实私有稿。

    real_upload 模式不会翻公开：把 wait_until_public 换成抛 UploadTimeout，workflow
    会落 `uploaded` + upload_timeout 人工闸门，稿件留在 B 站私有态。
    """
    from bilirec import config
    from bilirec.daemon import Daemon
    from bilirec.log import setup
    from bilirec.post import article, meta, publish, upload

    calls = workdir / CALLS

    def record(stage, **fields):
        line = json.dumps({"stage": stage, **fields}, ensure_ascii=False)
        with open(calls, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def fake_upload(info, remark, cfg, log, cover_path=None, cancel=None, **kwargs):
        record("upload", file=info["file"], remark=remark)
        return {"bvid": "BV1E2E00001", "avid": 1001, "cid": 2002,
                "is_only_self": True, "deduped": False}

    def real_upload_wrapper(info, remark, cfg, log, **kwargs):
        result = real_run_upload(info, remark, cfg, log, **kwargs)
        record("upload", file=info["file"], bvid=result.get("bvid"),
               private=bool(result.get("is_only_self")))
        return result

    def fake_wait(bvid, cfg, log, cancel=None, notify=None, **kwargs):
        record("wait_public", bvid=bvid)
        return {"public_flipped": True, "is_only_self": False, "avid": 1001,
                "cid": 2002}

    def fake_publish(info, remark, cfg, log, uploaded, notify=None, cancel=None,
                     **kwargs):
        record("publish", bvid=uploaded.get("bvid"))
        meta.update_meta(info["file"], stage="done", note_id="test-note")
        return {"stage": "done"}

    if real_upload:
        real_run_upload = upload.run_upload

        def stop_before_public(bvid, cfg, log, cancel=None, notify=None, **kwargs):
            record("wait_public_blocked", bvid=bvid)
            raise upload.UploadTimeout("wait_public", "验收模式不翻公开")

        upload.run_upload = real_upload_wrapper
        upload.wait_until_public = stop_before_public
        record("mode", mode="real_upload_private_only")
    else:
        upload.run_upload = fake_upload
        upload.wait_until_public = fake_wait
    publish.run_publish = fake_publish
    article.run_article = lambda *a, **k: {"pending": True}

    setup()
    cfg = config.load(str(workdir / "bilirec.toml"))
    daemon = Daemon(cfg, duration=0, play_url=f"http://127.0.0.1:{port}/stream.flv",
                    stream_idle_seconds=20, notify=None)
    signal.signal(signal.SIGTERM, lambda *_: daemon.stop())
    daemon.run()


def _main(args):
    workdir = Path(args.workdir).expanduser()
    clip = Path(args.clip).expanduser()
    if not clip.is_file():
        raise SystemExit(f"切片不存在：{clip}")
    _prepare(workdir, args.post_config, args.room, args.remark, args.port,
             real_upload=args.real_upload)

    proxy = subprocess.Popen(
        [sys.executable, str(ROOT / "tools/fault_proxy.py"), "--file", str(clip),
         "--port", str(args.port), "--live-edge", "--cut-every", "0"],
        cwd=ROOT, stdout=open(workdir / "proxy.log", "w"),
        stderr=subprocess.STDOUT)
    time.sleep(2)
    daemon = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--daemon", str(workdir),
         "--port", str(args.port)]
        + (["--real-upload"] if args.real_upload else []),
        cwd=ROOT, stdout=open(workdir / "daemon.log", "w"),
        stderr=subprocess.STDOUT)

    started = time.time()
    deadline = started + args.timeout
    result, stage = "timeout", None
    proxy_done = False
    while time.time() < deadline:
        time.sleep(10)
        data = _read_meta(workdir)
        stage = (data or {}).get("stage")
        if data and stage == "done":
            result = "ok"
            break
        if args.real_upload and data and stage == "uploaded" and data.get("bvid"):
            result = "ok"
            break
        if stage in {"upload_failed", "video_rejected"}:
            result = f"failed:{stage}"
            break
        if proxy.poll() is not None and not proxy_done:
            proxy_done = True
            print(f"[{time.strftime('%H:%M:%S')}] 切片放完，等收尾", flush=True)

    for proc in (daemon, proxy):
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()

    data = _read_meta(workdir) or {}
    video = Path(data.get("video_path") or "")
    artifacts = {
        suffix: bool(video.name and Path(str(video) + suffix).is_file())
        for suffix in (".srt", ".analysis.md", ".cover.jpg")
    }
    summary = {
        "result": result,
        "stage": data.get("stage"),
        "bvid": data.get("bvid"),
        "public_flipped": data.get("public_flipped"),
        "note_id": data.get("note_id"),
        "calls": _calls(workdir),
        "artifacts": artifacts,
        "flv": bool(video.is_file()),
        "topics": len(data.get("outline") or []),
        "upload_timeout": bool(data.get("upload_timeout")),
        "real_upload": args.real_upload,
        "elapsed_seconds": round(time.time() - started),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if result == "ok" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="整链路验收（不碰真账号）")
    parser.add_argument("--clip", default=DEFAULT_CLIP)
    parser.add_argument("--workdir", default="/tmp/bilirec-e2e")
    parser.add_argument("--post-config",
                        default=str(Path.home() / ".config/bilirec/post.conf"))
    parser.add_argument("--room", default="10001")
    parser.add_argument("--remark", default="测试主播")
    parser.add_argument("--port", type=int, default=19430)
    parser.add_argument("--timeout", type=int, default=2400)
    parser.add_argument("--real-upload", action="store_true",
                        help="用真账号投一条私有稿，绝不翻公开（会产生真实私有稿）")
    parser.add_argument("--daemon", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.daemon:
        _run_daemon(Path(args.daemon), args.port, real_upload=args.real_upload)
        return 0
    return _main(args)


if __name__ == "__main__":
    sys.exit(main())
