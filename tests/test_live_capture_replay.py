"""按 CDN 突发到达节奏回放直播 FLV，复现旧 pacing 把 >1 秒到达间隔当时钟重置的故障。

有真实抓包 recordings/livecap_sample.flv 与到达轨迹时回放真实
抓包（前 16 秒里有 7 个超过 1 秒的间隔，合计约 10.2 秒）；抓包是 gitignored 的本机
素材，干净检出里用本地生成的 18 秒样片按 1.5 秒一桶攒包、桶间静默 1.5 秒的轨迹
替代。两条路径都必须跑到，不能再靠「文件不存在就 skip」把突发回归漏掉。
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

av = pytest.importorskip("av")

ROOT = Path(__file__).resolve().parent.parent
ZC = ROOT / "native" / "flv_probe" / "zc_pipe"
CAPTURE = ROOT / "recordings" / "livecap_sample.flv"
TRACE = CAPTURE.with_name(CAPTURE.name + ".arrival.jsonl")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_port(port, proc, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"回放代理提前退出：rc={proc.returncode}")
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"等不到回放代理端口 {port}")


def _video_span_and_frames(path):
    with av.open(str(path)) as container:
        frames = 0
        first = last = None
        for packet in container.demux(container.streams.video[0]):
            if packet.pts is None:
                continue
            t = float(packet.pts * packet.time_base)
            frames += 1
            if first is None:
                first = t
            last = t
    return (last - first if first is not None else 0.0), frames


def _audio_last_pts(path):
    with av.open(str(path)) as container:
        last = None
        for packet in container.demux(container.streams.audio[0]):
            if packet.pts is not None:
                last = float(packet.pts * packet.time_base)
    return last


def _synthetic_capture(tmp_path):
    """生成 18 秒样片和 1.5 秒一桶的突发到达轨迹，不依赖本机抓包。"""
    if not shutil.which("ffmpeg"):
        pytest.skip("需要 ffmpeg 生成合成突发抓包")
    raw_path = tmp_path / "synthetic.flv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "testsrc2=size=320x240:rate=30", "-f", "lavfi", "-i",
         "sine=frequency=440:sample_rate=48000", "-t", "18",
         "-c:v", "libx264", "-preset", "ultrafast", "-bf", "2", "-g", "30",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-f", "flv",
         "-y", str(raw_path)], check=True)
    raw = raw_path.read_bytes()
    tags = []
    pos = 13
    while pos + 11 <= len(raw):
        kind = raw[pos] & 0x1F
        size = int.from_bytes(raw[pos + 1:pos + 4], "big")
        ts = int.from_bytes(raw[pos + 4:pos + 7], "big") | (raw[pos + 7] << 24)
        end = pos + 11 + size + 4
        if kind not in (8, 9, 18) or end > len(raw):
            break
        tags.append((pos, end, ts))
        pos = end
    if pos != len(raw):
        raise AssertionError(f"合成样片 FLV 尾部解析不完整：{pos}/{len(raw)}")

    bucket_ms = 1500
    spans = [(0, 13, 0)] + [(start, end, ts // bucket_ms) for start, end, ts in tags]
    events = []
    cur_bucket = None
    cur_len = 0
    for start, end, bucket in spans:
        if cur_bucket is not None and bucket != cur_bucket:
            events.append((cur_bucket, cur_len))
            cur_len = 0
        cur_bucket = bucket
        cur_len += end - start
    if cur_bucket is not None:
        events.append((cur_bucket, cur_len))
    trace_path = raw_path.with_name(raw_path.name + ".arrival.jsonl")
    trace_path.write_text(
        "".join(json.dumps({"t_ms": 50 + bucket * bucket_ms, "n": n}) + "\n"
                for bucket, n in events),
        encoding="utf-8")
    return raw_path, trace_path


@pytest.mark.skipif(not ZC.exists(), reason="需要编译 zc_pipe")
def test_live_capture_replay_keeps_timeline(tmp_path):
    if CAPTURE.exists() and TRACE.exists():
        capture, trace = CAPTURE, TRACE
    else:
        capture, trace = _synthetic_capture(tmp_path)
    port = _free_port()
    proxy = subprocess.Popen(
        [sys.executable, "tools/replay_capture.py", "--file", str(capture),
         "--trace", str(trace), "--port", str(port), "--quiet"],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(
        "output_width = 320\noutput_height = 240\noutput_fps = 30\n"
        "preview = false\n\n[[rooms]]\nroom_id = \"1\"\nremark = \"1\"\n",
        encoding="utf-8")
    rec = tmp_path / "rec"
    env = {k: v for k, v in os.environ.items()
           if k not in ("BILIREC_TEST_NO_PACING", "BILIREC_NATIVE_PACING")}
    env.update({"BILIREC_ENCODER": "native", "BILIREC_TEST_NO_DANMAKU": "1"})
    try:
        _wait_port(port, proxy)
        result = subprocess.run(
            [sys.executable, "-m", "bilirec", "--config", str(cfg), "--no-notify",
             "--play-url", f"http://127.0.0.1:{port}/stream.flv",
             "--port", str(_free_port()), "--record-dir", str(rec),
             "--duration", "16"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=70)
    finally:
        proxy.terminate()
        try:
            proxy.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proxy.kill()
    assert result.returncode == 0, result.stdout + result.stderr
    files = list(rec.glob("*.flv"))
    assert len(files) == 1, [f.name for f in files]
    span, frames = _video_span_and_frames(files[0])
    last_audio = _audio_last_pts(files[0])
    assert span >= 13.0, f"16 秒真实突发回放成片只覆盖 {span:.2f}s；pacing 又丢了时间轴"
    fps = frames / span
    assert 28.5 <= fps <= 31.5, f"成片 {span:.2f}s 有 {frames} 帧，帧率 {fps:.2f}"
    assert last_audio is not None and last_audio >= span - 2.5, (
        f"音频末尾 {last_audio}s 落后视频 {span:.2f}s 太多")
