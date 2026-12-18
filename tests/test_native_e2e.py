import io
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

av = pytest.importorskip("av")
np = pytest.importorskip("numpy")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ZC = os.path.join(ROOT, "native", "flv_probe", "zc_pipe")


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _write_cli_config(tmp_path, width, height, fps):
    """测试用画布配置：默认生产画布是 1080p30，小样片用例显式指定小画布/帧率。"""
    cfg = tmp_path / f"cfg_{width}x{height}_{fps}.toml"
    cfg.write_text(
        f"output_width = {width}\noutput_height = {height}\noutput_fps = {fps}\n"
        "preview = false\n\n[[rooms]]\nroom_id = \"1\"\nremark = \"1\"\n",
        encoding="utf-8")
    return cfg


@pytest.mark.skipif(not os.path.exists(ZC), reason="需要先编译原生 zc_pipe")
def test_native_output_keeps_solid_colors(tmp_path):
    if not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0:
        pytest.skip("需要 ffmpeg")

    sample = tmp_path / "bars.flv"
    subprocess.run(
        ["ffmpeg", "-v", "error",
         "-f", "lavfi", "-i", "color=c=red:s=320x240:r=30:d=4",
         "-f", "lavfi", "-i", "color=c=green:s=320x240:r=30:d=4",
         "-f", "lavfi", "-i", "color=c=blue:s=320x240:r=30:d=4",
         "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
         "-map", "[v]", "-c:v", "libx264", "-g", "15", "-pix_fmt", "yuv420p",
         "-f", "flv", "-y", str(sample)],
        check=True)

    port = _free_port()
    proxy = subprocess.Popen(
        [sys.executable, "tools/fault_proxy.py", "--file", str(sample),
         "--port", str(port), "--cut-every", "99999"],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rec = tmp_path / "rec"
    cfg = _write_cli_config(tmp_path, 320, 240, 30)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.1).close()
                break
            except OSError:
                time.sleep(0.05)
        subprocess.run(
            [sys.executable, "-m", "bilirec", "--config", str(cfg), "--no-notify",
             "--play-url", f"http://127.0.0.1:{port}/stream.flv",
             "--port", str(_free_port()), "--record-dir", str(rec),
             "--duration", "10"],
            cwd=ROOT, env={**os.environ, "BILIREC_ENCODER": "native",
                           "BILIREC_TEST_NO_DANMAKU": "1",
                           "BILIREC_TEST_NO_PACING": "1"},
            capture_output=True, timeout=60)
    finally:
        proxy.terminate()
        proxy.wait(timeout=5)

    files = list(rec.glob("*.flv"))
    assert len(files) == 1, [f.name for f in files]

    seen = {"red": 0, "green": 0, "blue": 0}
    bad = 0
    with av.open(str(files[0])) as container:
        for frame in container.decode(video=0):
            img = frame.to_ndarray(format="rgb24")
            h, w = img.shape[:2]
            patch = img[h // 2 - 10:h // 2 + 10, w // 2 - 10:w // 2 + 10].reshape(-1, 3)
            r, g, b = patch.mean(axis=0)
            if r > 140 and g < 100 and b < 100:
                seen["red"] += 1
            elif g > 100 and r < 100 and b < 100:
                seen["green"] += 1
            elif b > 140 and r < 100 and g < 100:
                seen["blue"] += 1
            else:
                bad += 1

    assert all(n >= 5 for n in seen.values()), seen
    assert bad <= 10, f"非纯色帧过多，可能有解码花屏: {bad}"


@pytest.mark.skipif(not os.path.exists(ZC), reason="需要先编译原生 zc_pipe")
def test_native_preserves_display_order(tmp_path):
    if not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0:
        pytest.skip("需要 ffmpeg")

    sample = tmp_path / "order.flv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "testsrc2=size=320x240:rate=30", "-t", "12",
         "-c:v", "libx264", "-preset", "ultrafast", "-bf", "2", "-g", "30",
         "-pix_fmt", "yuv420p", "-f", "flv", "-y", str(sample)],
        check=True)

    port = _free_port()
    proxy = subprocess.Popen(
        [sys.executable, "tools/fault_proxy.py", "--file", str(sample),
         "--port", str(port), "--cut-every", "99999"],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rec = tmp_path / "rec"
    cfg = _write_cli_config(tmp_path, 320, 240, 30)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.1).close()
                break
            except OSError:
                time.sleep(0.05)
        subprocess.run(
            [sys.executable, "-m", "bilirec", "--config", str(cfg), "--no-notify",
             "--play-url", f"http://127.0.0.1:{port}/stream.flv",
             "--port", str(_free_port()), "--record-dir", str(rec),
             "--duration", "3"],
            cwd=ROOT, env={**os.environ, "BILIREC_ENCODER": "native",
                           "BILIREC_TEST_NO_DANMAKU": "1",
                           "BILIREC_TEST_NO_PACING": "1"},
            capture_output=True, timeout=60)
    finally:
        proxy.terminate()
        proxy.wait(timeout=5)

    src = list(av.open(str(sample)).decode(video=0))
    out = list(av.open(str(next(rec.glob("*.flv")))).decode(video=0))

    def sig(frame):
        img = frame.to_ndarray(format="gray")
        h, w = img.shape
        return img[:: max(1, h // 16), :: max(1, w // 16)].astype("float32")

    source = [sig(f) for f in src]
    indices = []
    for frame in out:
        item = sig(frame)
        indices.append(min(range(len(source)),
                           key=lambda i: abs(source[i] - item).mean()
                           if source[i].shape == item.shape else 1e9))

    assert len(indices) > 20
    assert all(b >= a for a, b in zip(indices[:15], indices[1:16], strict=True)), indices[:16]


@pytest.mark.skipif(not os.path.exists(ZC), reason="需要先编译原生 zc_pipe")
def test_native_follows_60fps_timebase(tmp_path):
    """60fps 源的时间轴必须按 1/60 秒推进。

    zc_pipe 原来写死 33ms 一帧：60fps 源每帧 33ms 会让时间轴只有实际的一半，
    音画越走越远，成片播放速度也不对。这里用按实时限速的 60fps 源验证。
    """
    if not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0:
        pytest.skip("需要 ffmpeg")

    sample = tmp_path / "f60.flv"
    subprocess.run(
        ["ffmpeg", "-v", "error",
         "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=60",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
         "-t", "4", "-c:v", "libx264", "-preset", "ultrafast",
         "-bf", "2", "-g", "60", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "64k", "-f", "flv", "-y", str(sample)],
        check=True)
    bitrate = max(50_000, os.path.getsize(sample) / 4)

    port = _free_port()
    proxy = subprocess.Popen(
        [sys.executable, "tools/fault_proxy.py", "--file", str(sample),
         "--port", str(port), "--cut-every", "99999", "--outage", "0",
         "--bitrate", str(bitrate)],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rec = tmp_path / "rec"
    # 生产默认画布是 1080p30；这条用例专门验 60fps 源的时间轴，所以显式把画布
    # 设成 60fps 再走 CLI（否则 60fps 源按 30fps 输出是默认行为）。
    cfg = tmp_path / "follow60.toml"
    cfg.write_text(
        "output_width = 320\noutput_height = 240\noutput_fps = 60\n"
        "preview = false\n\n[[rooms]]\nroom_id = \"1\"\nremark = \"1\"\n",
        encoding="utf-8")
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.1).close()
                break
            except OSError:
                time.sleep(0.05)
        subprocess.run(
            [sys.executable, "-m", "bilirec", "--config", str(cfg), "--no-notify",
             "--play-url", f"http://127.0.0.1:{port}/stream.flv",
             "--port", str(_free_port()), "--record-dir", str(rec),
             "--duration", "5"],
            cwd=ROOT, env={**os.environ, "BILIREC_ENCODER": "native",
                           "BILIREC_TEST_NO_DANMAKU": "1",
                           "BILIREC_TEST_NO_PACING": "1"},
            capture_output=True, timeout=60)
    finally:
        proxy.terminate()
        proxy.wait(timeout=5)

    path = next(rec.glob("*.flv"))
    with av.open(str(path)) as container:
        frames = [frame for frame in container.decode(video=0)]
        container_duration = (
            container.duration / 1_000_000 if container.duration else None)

    assert len(frames) >= 200, f"60fps 4 秒源只出了 {len(frames)} 帧"
    deltas = [
        (b.pts - a.pts) * float(a.time_base) for a, b in zip(frames, frames[1:], strict=False)
    ]
    mid = sorted(deltas)[len(deltas) // 2]
    assert abs(mid - 1 / 60) < 0.002, f"帧间隔 {mid:.4f}s，不是 1/60 秒"
    span = (frames[-1].pts - frames[0].pts) * float(frames[0].time_base)
    assert 3.6 <= span <= 5.2, f"4 秒源的成片时间轴是 {span:.2f}s"
    if container_duration is not None:
        assert 3.6 <= container_duration <= 5.2, f"容器时长 {container_duration:.2f}s"


def _stats_line(enc, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        lines = [line for line in enc.stderr_text().splitlines()
                 if line.startswith("frames=")]
        if lines:
            return dict(item.split("=", 1) for item in lines[-1].split())
        time.sleep(0.02)
    raise AssertionError(f"等不到收尾 stats：{enc.stderr_text()!r}")


def _gray_source(tmp_path, seconds=4):
    if not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0:
        pytest.skip("需要 ffmpeg")
    sample = tmp_path / "gray.flv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "color=c=0x808080:s=320x240:r=30", "-t", str(seconds),
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "15",
         "-pix_fmt", "yuv420p", "-f", "flv", "-y", str(sample)],
        check=True)
    packets = []
    with av.open(str(sample)) as container:
        stream = container.streams.video[0]
        vex = bytes(stream.codec_context.extradata)
        for packet in container.demux(stream):
            if packet.dts is None:
                continue
            packets.append((bytes(packet), int(packet.pts * packet.time_base * 1000),
                            packet.is_keyframe))
    return vex, packets


def _decode_frames(enc, out):
    with av.open(io.BytesIO(out.getvalue())) as container:
        return [frame.to_ndarray(format="rgb24") for frame in container.decode(video=0)]


@pytest.mark.skipif(not os.path.exists(ZC), reason="需要先编译原生 zc_pipe")
def test_native_resends_evicted_patch_and_counts_miss(tmp_path, monkeypatch):
    """淘汰后的文本再次出现：不重发 PATCH 会计 patch_miss，重发后像素回来。"""
    monkeypatch.setenv("BILIREC_PATCH_CACHE", "64")
    monkeypatch.delenv("BILIREC_UV_CACHE", raising=False)
    vex, packets = _gray_source(tmp_path, 4)
    from bilirec.native_encoder import NativeEncoder

    width, height = 320, 240
    patch_y = np.full((16, 16), 235, dtype=np.uint8)
    patch_a = np.full((16, 16), 255, dtype=np.uint8)
    noise = np.full((8, 8), 0x10, dtype=np.uint8)
    pid, y, life = 4242, 100, 300

    enc = NativeEncoder(width, height, 30, 500_000)
    enc.start()
    enc.configure(vex, b"", width, height, 30, source_fps=30)
    out = io.BytesIO()
    drain = threading.Thread(target=lambda: [out.write(chunk) for chunk in
                                             iter(lambda: enc.stdout.read(65536), b"")],
                             daemon=True)
    drain.start()

    def send_danmaku(at):
        enc.patch(pid, patch_y, patch_a)
        enc.danmaku(pid, y, 5, 16, 200, life)

    for index, (data, pts, key) in enumerate(packets[:100]):
        if index == 5:
            send_danmaku(index)
        if index == 30:
            # 旧 DANMAKU 按视频时间已过期；80 个噪声把旧 pid 从 64 项缓存里挤出去。
            for n in range(80):
                enc.patch(10_000 + n, noise, noise)
        if index == 45:
            enc.danmaku(pid, y, 5, 16, 200, life)
        if index == 70:
            send_danmaku(index)
        enc.write_video(data, pts, key)
    enc.close()
    drain.join(5)
    stats = _stats_line(enc)
    frames = _decode_frames(enc, out)

    def shown(frame):
        region = frame[y - 2:y + 18, (width - 16) // 2 - 2:(width - 16) // 2 + 18]
        return int((region.min(axis=2) > 200).sum())

    visible = [index for index, frame in enumerate(frames) if shown(frame) > 10]
    assert visible, "重发后弹幕没有出现"
    assert visible[0] < 20, "首次发送的弹幕没有出现在画面上"
    assert any(index > 65 for index in visible), f"重发后的弹幕没有重新出现：{visible}"
    assert all(index < 30 or index > 60 for index in visible), (
        f"旧弹幕在生命周期外仍被画出（缓存从未淘汰它）：{visible}")
    assert stats["patch_drop"] == "0" and stats["uv_drop"] == "0", stats
    assert stats["patch_limit"] == "64", stats
    assert int(stats["patch_miss"]) > 0, f"被淘汰后的缺图没有计数：{stats}"


@pytest.mark.skipif(not os.path.exists(ZC), reason="需要先编译原生 zc_pipe")
def test_native_offline_queue_does_not_accumulate_active_patches(tmp_path, monkeypatch):
    """断流期间不发 VIDEO：活跃集合必须有界，64 项缓存不能被冻结条目占满。"""
    monkeypatch.setenv("BILIREC_PATCH_CACHE", "64")
    vex, packets = _gray_source(tmp_path, 4)
    from bilirec.native_encoder import NativeEncoder

    width, height = 320, 240
    white_y = np.full((16, 16), 235, dtype=np.uint8)
    white_a = np.full((16, 16), 255, dtype=np.uint8)
    enc = NativeEncoder(width, height, 30, 500_000)
    enc.start()
    enc.configure(vex, b"", width, height, 30, source_fps=30)
    out = io.BytesIO()
    drain = threading.Thread(target=lambda: [out.write(chunk) for chunk in
                                             iter(lambda: enc.stdout.read(65536), b"")],
                             daemon=True)
    drain.start()

    old_y, new_y = 10, 200
    for n in range(40):
        enc.patch(n, white_y, white_a)
        enc.danmaku(n, old_y, 5, 16, 200, 1000)
    # 等墙钟超过 life(1000ms) + grace(2000ms) 再送下一批；新批 life 也给足余量。
    time.sleep(3.5)
    for n in range(40, 80):
        enc.patch(n, white_y, white_a)
        enc.danmaku(n, new_y, 5, 16, 200, 2000)
    for data, pts, key in packets[:60]:
        enc.write_video(data, pts, key)
    enc.close()
    drain.join(5)
    stats = _stats_line(enc)
    assert stats["patch_drop"] == "0", stats
    assert stats["patch_miss"] == "0", stats
    frames = _decode_frames(enc, out)
    assert frames, "没有出帧"

    def white(frame, y):
        region = frame[y - 2:y + 18, (width - 16) // 2 - 2:(width - 16) // 2 + 18]
        return int((region.min(axis=2) > 200).sum())

    assert any(white(frame, new_y) > 10 for frame in frames[10:70]), "恢复后的新弹幕没显示"
    assert all(white(frame, old_y) <= 10 for frame in frames), "过期积压弹幕恢复后被画出来了"
    # 新弹幕 life=2000ms，视频时间推进到 2 秒后必须消失：活跃集合没有被冻结。
    assert all(white(frame, new_y) <= 10 for frame in frames[65:]), (
        "新弹幕超过 life 后仍在画，墙钟/视频时间清理没生效")


@pytest.mark.skipif(not os.path.exists(ZC), reason="需要先编译原生 zc_pipe")
def test_native_scroll_danmaku_clips_at_left_edge(tmp_path, monkeypatch):
    """滚动弹幕左缘越过画面后要继续贴着左边界裁切，直到最后一个字出画才消失。"""
    monkeypatch.delenv("BILIREC_PATCH_CACHE", raising=False)
    vex, packets = _gray_source(tmp_path, 3)
    from bilirec.native_encoder import NativeEncoder

    width, height = 320, 240
    patch_w, patch_h, y, speed = 80, 16, 100, 600
    life = (patch_w + width) * 1000 // speed
    white_y = np.full((patch_h, patch_w), 235, dtype=np.uint8)
    white_a = np.full((patch_h, patch_w), 255, dtype=np.uint8)
    enc = NativeEncoder(width, height, 30, 500_000)
    enc.start()
    enc.configure(vex, b"", width, height, 30, source_fps=30)
    out = io.BytesIO()
    drain = threading.Thread(target=lambda: [out.write(chunk) for chunk in
                                             iter(lambda: enc.stdout.read(65536), b"")],
                             daemon=True)
    drain.start()
    for index, (data, pts, key) in enumerate(packets):
        if index == 3:
            enc.patch(7, white_y, white_a)
            enc.danmaku(7, y, 1, patch_w, speed, life)
        enc.write_video(data, pts, key)
    enc.close()
    drain.join(5)
    frames = _decode_frames(enc, out)

    def white_stats(frame):
        mask = frame.min(axis=2) > 180
        cols = np.where(mask.any(axis=0))[0]
        if not cols.size:
            return 0, None
        return int(mask.sum()), (int(cols.min()), int(cols.max()))

    stats = [white_stats(frame) for frame in frames]
    visible = [index for index, (count, _) in enumerate(stats) if count > 0]
    assert visible, "滚动弹幕没有进画面"
    last = visible[-1]
    count, cols = stats[last]
    assert cols[0] == 0, f"弹幕在碰到左边界前就整条消失：最后一帧可见列 {cols}"
    assert 0 < count < patch_w * patch_h, f"最后一帧没有处于左缘裁切状态：{count}"
    assert last - 1 in visible and stats[last - 1][1][0] == 0, "左缘裁切没有连续推进"
    assert stats[last - 1][0] > count, "弹幕没有逐帧向左移出"
    assert last + 1 < len(frames) and stats[last + 1][0] == 0, "最后一个字出画后仍在绘制"


@pytest.mark.skipif(not os.path.exists(ZC), reason="需要先编译原生 zc_pipe")
def test_native_uv_eviction_counts_miss_and_recovers_on_resend(tmp_path):
    """UV 缓存 64 项：卡片色度被淘汰后缺色计 uv_miss，重发 PATCH_UV 后恢复。"""
    vex, packets = _gray_source(tmp_path, 4)
    from bilirec.native_encoder import NativeEncoder
    from bilirec.render import DanmakuLayer

    width, height = 320, 240
    layer = DanmakuLayer(width, height, scale=height / 720.0)
    layer.add_sc("重生的小王", "这是一条测试 SC", 30, "#FF6699", "#FFFFFF", 60.0, 0.0)
    card = layer.live_cards(0.0)[0]
    patch = layer.sc_card_patch(card)
    assert patch["uv"] is not None

    enc = NativeEncoder(width, height, 30, 500_000)
    enc.start()
    enc.configure(vex, b"", width, height, 30, source_fps=30)
    out = io.BytesIO()
    drain = threading.Thread(target=lambda: [out.write(chunk) for chunk in
                                             iter(lambda: enc.stdout.read(65536), b"")],
                             daemon=True)
    drain.start()

    card_x, card_y = 20, height - patch["h"] - 10
    for index, (data, pts, key) in enumerate(packets[:100]):
        if index == 5:
            enc.patch(1, patch["y"], patch["a"])
            enc.patch_uv(1, patch["uv"])
            enc.card(1, card_x, card_y, 200)
        if index == 30:
            # 旧卡已过期；连续灌 80 个新 UV 把旧 id=1 挤出 UV 缓存（上限 64）。
            for noise in range(80):
                enc.patch_uv(1000 + noise, patch["uv"])
        if index == 50:
            # 只发 CARD 不发 PATCH_UV：缺色度时要计 uv_miss。
            enc.card(1, card_x, card_y, 1200)
        if index == 70:
            enc.patch_uv(1, patch["uv"])
            enc.card(1, card_x, card_y, 1200)
        enc.write_video(data, pts, key)
    enc.close()
    drain.join(5)
    stats = _stats_line(enc)
    assert stats["uv_limit"] == "64", stats
    assert stats["patch_drop"] == "0" and stats["uv_drop"] == "0", stats
    assert int(stats["uv_miss"]) > 0, f"UV 淘汰后缺色没有计数：{stats}"
    frames = _decode_frames(enc, out)

    def saturated(frame):
        region = frame[card_y:card_y + patch["h"], card_x:card_x + patch["w"]]
        high = region.max(axis=2).astype("int16")
        low = region.min(axis=2).astype("int16")
        return int(((high - low) > 40).sum())

    colored = [index for index, frame in enumerate(frames) if saturated(frame) > 200]
    assert colored, "重发 PATCH_UV 后卡片没有恢复彩色"
    assert max(colored) > 65, f"重发后的卡片没有恢复彩色：{colored}"
    # 缺 UV 期间画出来的卡片是灰的（不饱和）。
    missing = [index for index in range(52, 67) if saturated(frames[index]) <= 200]
    assert missing, "uv_miss 阶段卡片仍显示彩色，说明 UV 没真正被淘汰"
    assert int(stats["uv_miss"]) >= len(missing) // 2


@pytest.mark.skipif(not os.path.exists(ZC), reason="需要先编译原生 zc_pipe")
def test_native_pipe_draws_and_expires_sc_card(tmp_path, monkeypatch):
    """卡片协议要能在原生进程里画出来，并按自己带的寿命过期。

    进程边界上的测试：Python 送 PATCH/PATCH_UV/CARD，zc_pipe 贴图后编码，
    再从成片里读像素。到期判断也必须发生在原生进程里——Python 侧没有定时器，
    所以这里把寿命设短，验证到点之后画面自己就干净了。
    """
    monkeypatch.delenv("BILIREC_PATCH_CACHE", raising=False)
    if not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0:
        pytest.skip("需要 ffmpeg")

    sample = tmp_path / "flat.flv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "color=c=0x808080:s=320x240:r=30", "-t", "2",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "15",
         "-pix_fmt", "yuv420p", "-f", "flv", "-y", str(sample)],
        check=True)

    from bilirec.native_encoder import NativeEncoder
    from bilirec.render import DanmakuLayer

    width, height = 320, 240
    packets = []
    with av.open(str(sample)) as container:
        stream = container.streams.video[0]
        vex = bytes(stream.codec_context.extradata)
        for packet in container.demux(stream):
            if packet.dts is None:
                continue
            packets.append((bytes(packet), int(packet.pts * packet.time_base * 1000),
                            packet.is_keyframe))

    layer = DanmakuLayer(width, height, scale=height / 720.0)
    layer.add_sc("重生的小王", "这是一条测试 SC", 30, "#FF6699", "#FFFFFF", 60.0, 0.0)
    card = layer.live_cards(0.0)[0]
    patch = layer.sc_card_patch(card)
    assert patch["uv"] is not None, "彩色卡片必须有色度平面"

    life_ms = 600
    enc = NativeEncoder(width, height, 30, 500_000)
    enc.start()
    enc.configure(vex, b"", width, height, 30, source_fps=30)
    out = io.BytesIO()

    def drain():
        while True:
            data = enc.stdout.read(65536)
            if not data:
                return
            out.write(data)

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    sent_at = 20
    card_y = height - patch["h"] - 10
    for index, (data, pts, key) in enumerate(packets[:60]):
        if index == sent_at:
            enc.patch(1, patch["y"], patch["a"])
            enc.patch_uv(1, patch["uv"])
            enc.card(1, 20, card_y, life_ms)
            # 再塞 310 个无关 patch：默认 256 缓存会真正走淘汰路径，活跃卡片
            # 必须受保护不被挤掉。
            noise_y = np.full((8, 8), 0x10, dtype="uint8")
            noise_a = np.full((8, 8), 0x10, dtype="uint8")
            for noise in range(310):
                enc.patch(10_000 + noise, noise_y, noise_a)
        enc.write_video(data, pts, key)
    enc.close()
    thread.join(5)
    with av.open(io.BytesIO(out.getvalue())) as container:
        frames = [frame.to_ndarray(format="rgb24")
                  for frame in container.decode(video=0)]
    assert len(frames) >= 50, f"只出了 {len(frames)} 帧"
    stats = _stats_line(enc)
    assert stats["patch_limit"] == "256", stats
    assert stats["uv_limit"] == "64", stats
    assert stats["patch_drop"] == "0" and stats["uv_drop"] == "0", stats
    assert stats["patch_miss"] == "0" and stats["uv_miss"] == "0", stats

    def saturated(frame):
        top = card_y
        region = frame[top:top + patch["h"], 20:20 + patch["w"]]
        high = region.max(axis=2).astype("int16")
        low = region.min(axis=2).astype("int16")
        return int(((high - low) > 40).sum())

    # zc_pipe 先缓冲 8 帧再出图，卡片的生效帧比送指令的包号早几帧。
    assert saturated(frames[2]) == 0, "还没送卡片，画面就有卡片了"
    shown = [index for index, frame in enumerate(frames) if saturated(frame) > 200]
    assert shown, "SC 卡片没有进画面"
    assert len(shown) >= 5, (
        f"310 个后续 patch 把卡片纹理挤掉了，只剩 {len(shown)} 帧卡片区域饱和")
    # 寿命 600ms 远短于整段 2 秒的素材，到点必须自己消失，
    # 而且 Python 侧没有定时器会在之后补发指令。
    assert frames[-1].shape and max(shown) < len(frames) - 5, (
        f"卡片应该早就到期了，最后一次出现是第 {max(shown)}/{len(frames)} 帧")


@pytest.mark.skipif(not os.path.exists(ZC), reason="需要先编译原生 zc_pipe")
def test_native_reconfigure_rescales_into_same_canvas(tmp_path):
    """源中途换分辨率：只换解码器并缩放，输出画布保持 640x360，同一路流不中断。"""
    if not subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0:
        pytest.skip("需要 ffmpeg")
    from bilirec.native_encoder import NativeEncoder

    def load(size):
        sample = tmp_path / f"src_{size}.flv"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
             f"testsrc2=size={size}:rate=30", "-t", "1",
             "-c:v", "libx264", "-preset", "ultrafast", "-g", "30",
             "-pix_fmt", "yuv420p", "-f", "flv", "-y", str(sample)],
            check=True)
        packets = []
        with av.open(str(sample)) as container:
            stream = container.streams.video[0]
            vex = bytes(stream.codec_context.extradata)
            for packet in container.demux(stream):
                if packet.dts is None:
                    continue
                packets.append((bytes(packet),
                                int(packet.pts * packet.time_base * 1000),
                                packet.is_keyframe))
        return vex, packets

    vex1, p1 = load("320x240")
    vex2, p2 = load("480x270")
    enc = NativeEncoder(640, 360, 30, 800_000)
    enc.start()
    enc.configure(vex1, b"", 640, 360, 30, source_fps=30)
    out = io.BytesIO()
    drain = threading.Thread(target=lambda: [out.write(chunk) for chunk in
                                             iter(lambda: enc.stdout.read(65536), b"")],
                             daemon=True)
    drain.start()
    t = 0
    for data, _pts, key in p1:
        enc.write_video(data, t * 33, key)
        t += 1
    assert enc.reconfigure(vex2, 480, 270)
    for data, _pts, key in p2:
        enc.write_video(data, t * 33, key)
        t += 1
    enc.close()
    drain.join(5.0)

    stats = _stats_line(enc)
    assert stats["decode_fail"] == "0" and stats["encode_fail"] == "0", stats
    assert "reconfig source 480x270" in enc.stderr_text()
    with av.open(io.BytesIO(out.getvalue())) as container:
        vs = container.streams.video[0]
        frames = list(container.decode(video=0))
    assert (vs.codec_context.width, vs.codec_context.height) == (640, 360)
    assert len(frames) >= 55, len(frames)
    assert all((f.width, f.height) == (640, 360) for f in frames)
    stamps = [float(f.pts * f.time_base) for f in frames]
    assert all(b > a for a, b in zip(stamps, stamps[1:], strict=False))
