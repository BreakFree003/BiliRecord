"""zc_pipe 协议的进程边界测试：畸形输入只能 exit 2，不能 SIGTRAP/负信号。

这些用例不看画面，只对着真实二进制喂字节：CONFIG 字段校验、命令长度校验、
坐标极值、退出码语义（0=正常 QUIT、2=CONFIG/协议错、3=IO/全帧解码失败）。
没有编译 zc_pipe 时整文件 skip；需要可解码视频帧的用例额外要求 ffmpeg。
"""

import os
import shlex
import shutil
import struct
import subprocess

import pytest

av = pytest.importorskip("av")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ZC = os.path.join(ROOT, "native", "flv_probe", "zc_pipe")

# 320x240 Baseline avcC，只用于 CONFIG 校验类用例（不送视频帧）。
VEX = bytes.fromhex(
    "0142c00dffe100166742c00dda0507ec0440000003004000000f03c50aa801000468ce0fc8")
WIDTH, HEIGHT, FPS, BITRATE = 320, 240, 30, 500_000
MAX_EXTRADATA = 1 << 20

CMD_CONFIG, CMD_VIDEO, CMD_AUDIO, CMD_QUIT, CMD_DANMAKU = 1, 2, 3, 6, 7
CMD_PATCH = 4
CMD_CARD = 8

pytestmark = pytest.mark.skipif(
    not os.path.exists(ZC), reason="需要先编译原生 zc_pipe（见 native/flv_probe/README.md）")


def _config(*, width=WIDTH, height=HEIGHT, fps=FPS, bitrate=BITRATE, vex=VEX,
            vlen=None, alen=0):
    vlen = len(vex) if vlen is None else vlen
    head = bytes([CMD_CONFIG]) + struct.pack(
        "<IIIIIII", width, height, fps, bitrate, vlen, alen, fps)
    return head + vex


def _video(pts, body, key=True):
    return bytes([CMD_VIDEO]) + struct.pack(
        "<qII", pts, len(body), 1 if key else 0) + body


def _audio(pts, body=b"\x11" * 100):
    return bytes([CMD_AUDIO]) + struct.pack("<qI", pts, len(body)) + body


def _danmaku(pid=1, y=0, mode=0, width=50, speed=200, life=5000):
    return bytes([CMD_DANMAKU]) + struct.pack(
        "<IiiIII", pid, y, mode, width, speed, life)


def _patch(pid, w=8, h=8, value=0x10):
    body = bytes([value]) * (w * h * 2)
    return bytes([CMD_PATCH]) + struct.pack("<III", pid, w, h) + body


def _card(cid, x=0, y=0, life=5000):
    return bytes([CMD_CARD]) + struct.pack("<Iiiq", cid, x, y, life)


QUIT = bytes([CMD_QUIT])


def _run(payload, timeout=180, env=None):
    return subprocess.run([ZC], input=payload, capture_output=True, timeout=timeout,
                          env=env)


def _stderr(proc):
    return proc.stderr.decode("utf-8", "replace").strip()


def _stats(proc):
    lines = _stderr(proc).splitlines()
    assert lines, "没有 stderr 输出"
    return dict(item.split("=", 1) for item in lines[-1].split())


def _clean_env(monkeypatch, **extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("BILIREC_PATCH_CACHE", "BILIREC_UV_CACHE")}
    env.update(extra)
    return env


def test_cache_defaults_reported_in_final_stats(monkeypatch):
    """默认缓存 256/64 且 limits 必须出现在收尾 stats（启动日志会被 40 行缓冲挤掉）。"""
    proc = _run(_config() + QUIT, env=_clean_env(monkeypatch))
    assert proc.returncode == 0
    stats = _stats(proc)
    assert stats["patch_limit"] == "256", stats
    assert stats["uv_limit"] == "64", stats
    for key in ("patch_miss", "uv_miss", "patch_drop", "uv_drop"):
        assert stats[key] == "0", stats


@pytest.mark.parametrize("raw,expected", [("64", "64"), ("512", "512"),
                                          ("10", "256"), ("abc", "256")])
def test_patch_cache_env_valid_or_falls_back(monkeypatch, raw, expected):
    """env 合法且 >=64 才采用，否则静默回退默认 256（不是 clamp 到 64）。"""
    proc = _run(_config() + QUIT,
                env=_clean_env(monkeypatch, BILIREC_PATCH_CACHE=raw))
    assert proc.returncode == 0
    assert _stats(proc)["patch_limit"] == expected


def test_unknown_cache_env_does_not_override_uv(monkeypatch):
    proc = _run(_config() + QUIT,
                env=_clean_env(monkeypatch, BILIREC_UV_CACHE="8"))
    assert proc.returncode == 0
    stats = _stats(proc)
    assert stats["uv_limit"] == "64", "UV 上限不设环境变量"


def _assert_exit_2(proc):
    assert proc.returncode == 2, (
        f"期望协议错 exit 2，实际 {proc.returncode}"
        f"（负数是信号 {abs(proc.returncode)}），stderr={_stderr(proc)!r}")


@pytest.fixture(scope="module")
def decodable_source(tmp_path_factory):
    """一段真实的 30fps H.264 样片：解得出帧才能走到 processImage 的坐标逻辑。"""
    if not shutil.which("ffmpeg"):
        pytest.skip("需要 ffmpeg 生成可解码的 H.264 样片")
    tmp = tmp_path_factory.mktemp("native-protocol")
    sample = tmp / "src.flv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "testsrc2=size=320x240:rate=30", "-t", "3",
         "-c:v", "libx264", "-preset", "ultrafast", "-bf", "2", "-g", "30",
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
    return {"vex": vex, "packets": packets}


@pytest.mark.parametrize("fps", [0, 241])
def test_config_fps_out_of_range_exits_2(fps):
    _assert_exit_2(_run(_config(fps=fps) + QUIT))


@pytest.mark.parametrize("width,height", [(0, HEIGHT), (WIDTH, 0), (8193, HEIGHT)])
def test_config_picture_size_out_of_range_exits_2(width, height):
    _assert_exit_2(_run(_config(width=width, height=height) + QUIT))


@pytest.mark.parametrize("bitrate", [0, 200_000_001])
def test_config_bitrate_out_of_range_exits_2(bitrate):
    _assert_exit_2(_run(_config(bitrate=bitrate) + QUIT))


def test_config_extradata_too_long_exits_2():
    # 只发 28 字节 CONFIG 头，声明 1MiB+1 的 extradata；校验必须发生在读 body 之前。
    _assert_exit_2(_run(_config(vex=b"", vlen=MAX_EXTRADATA + 1)))


@pytest.mark.parametrize("size", [0, 1 << 24])
def test_video_declared_size_out_of_range_exits_2(size):
    payload = _config() + bytes([CMD_VIDEO]) + struct.pack("<qII", 0, size, 1)
    _assert_exit_2(_run(payload))


def test_truncated_video_body_exits_2():
    payload = (_config() + bytes([CMD_VIDEO])
               + struct.pack("<qII", 0, 1000, 1) + b"\x00" * 10)
    _assert_exit_2(_run(payload))


def test_unknown_command_exits_2():
    _assert_exit_2(_run(_config() + bytes([5])))


def test_danmaku_int32_min_y_does_not_kill_process(decodable_source):
    """y=INT32_MIN 曾经在 processImage 的 Int32(y-6) 处 SIGTRAP（rc=5）。"""
    vex = decodable_source["vex"]
    packets = decodable_source["packets"]
    chunks = [_config(vex=vex)]
    for data, pts, key in packets[:20]:
        chunks.append(_video(pts, data, key))
    chunks.append(_danmaku(y=-(2 ** 31)))
    for data, pts, key in packets[20:60]:
        chunks.append(_video(pts, data, key))
    chunks.append(QUIT)
    proc = _run(b"".join(chunks))
    assert proc.returncode == 0, (
        f"y=INT32_MIN 不应打死进程，实际 rc={proc.returncode}，stderr={_stderr(proc)!r}")
    assert proc.stdout.startswith(b"FLV"), "极值坐标后仍应正常产出 FLV"


def test_all_video_frames_fail_decoding_exits_3():
    """收到视频包但一帧都没编出来：0 字节产物不能配 exit 0 冒充成功。"""
    chunks = [_config()]
    for index in range(20):
        chunks.append(_video(index * 33, os.urandom(4000), key=(index == 0)))
    chunks.append(QUIT)
    proc = _run(b"".join(chunks))
    assert proc.returncode == 3, (
        f"全帧解码失败应该 exit 3，实际 {proc.returncode}，stderr={_stderr(proc)!r}")
    assert proc.stdout == b"", "全帧失败不应写出半截 FLV"


def test_audio_queue_overflow_before_first_frame_exits_3():
    """首帧编码成功前音频排队有上限（2000 包），不许整场线性涨内存。"""
    chunks = [_config()]
    for index in range(2001):
        chunks.append(_audio(index * 21))
    proc = _run(b"".join(chunks))
    assert proc.returncode == 3, (
        f"音频队列溢出应该 exit 3，实际 {proc.returncode}，stderr={_stderr(proc)!r}")


def test_card_control_semantics_still_accepted():
    """CARD id=0（清空全部）与 life<=0（撤卡）仍按协议接受，不因墙钟清理改语义。"""
    chunks = [_config(), _patch(1), _card(1, 10, 10, 5000),
              _patch(2), _card(2, 20, 20, 5000), _card(0), _card(2, 20, 20, 0), QUIT]
    proc = _run(b"".join(chunks))
    assert proc.returncode == 0, _stderr(proc)
    stats = _stats(proc)
    assert stats["patch_limit"] == "256" and stats["uv_limit"] == "64"


def test_zero_patch_size_still_exits_2():
    proc = _run(_config() + bytes([CMD_PATCH]) + struct.pack("<III", 1, 0, 8) + QUIT)
    _assert_exit_2(proc)


def test_partial_decode_failures_after_good_frames_exit_3(decodable_source):
    """30 好帧 + 90 坏帧：不能因为前面编出过帧就 exit 0 按正常场封口。"""
    vex = decodable_source["vex"]
    packets = decodable_source["packets"]
    base = packets[0][1]
    chunks = [_config(vex=vex)]
    for data, pts, key in packets[:30]:
        chunks.append(_video(pts - base, data, key))
    for index in range(90):
        chunks.append(_video(1000 + index * 33, os.urandom(4000), key=False))
    chunks.append(QUIT)

    proc = _run(b"".join(chunks))

    assert proc.returncode == 3, (
        f"持续解码失败应 exit 3，实际 {proc.returncode}，stderr={_stderr(proc)!r}")
    assert proc.stdout.startswith(b"FLV"), "致命前已解出的帧仍应落盘供截尾抢救"
    assert "fatal: 90 consecutive frames failed to decode" in _stderr(proc)
    stats = _stats(proc)
    assert stats["encoded"] == "30" and stats["decode_fail"] == "90", stats
    assert stats["received"] == "120", stats


def test_sporadic_bad_frame_before_next_keyframe_is_not_fatal(decodable_source):
    """偶发单坏帧：下一个关键帧恢复参考链后继续录，不误杀健康场次。"""
    vex = decodable_source["vex"]
    packets = decodable_source["packets"]
    key_index = next(index for index, pkt in enumerate(packets) if pkt[2])
    chunks = [_config(vex=vex)]
    pts = 0
    for data, _src_pts, key in packets[key_index:key_index + 10]:
        chunks.append(_video(pts, data, key))
        pts += 33
    chunks.append(_video(pts, os.urandom(4000), key=False))
    pts += 33
    chunks.append(_video(pts, packets[key_index][0], key=True))
    pts += 33
    for data, _src_pts, key in packets[key_index + 10:key_index + 29]:
        chunks.append(_video(pts, data, key))
        pts += 33
    chunks.append(QUIT)

    proc = _run(b"".join(chunks))

    assert proc.returncode == 0, (
        f"单坏帧后关键帧已恢复，不该判死，实际 rc={proc.returncode}，"
        f"stderr={_stderr(proc)!r}")
    assert proc.stdout.startswith(b"FLV")
    stats = _stats(proc)
    assert stats["decode_fail"] == "1", stats
    assert int(stats["encoded"]) >= 20, stats


_FLV_IO_HARNESS = r"""
#include "flv_io.h"
#include <stdio.h>
#include <stdint.h>

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    static const uint8_t vex[] = {0x01,0x42,0xc0,0x0d,0xff,0xe1,0x00,0x16,
        0x67,0x42,0xc0,0x0d,0xda,0x05,0x07,0xec,0x04,0x40,0x00,0x00,0x03,
        0x00,0x40,0x00,0x00,0x0f,0x03,0xc5,0x0a,0xa8,0x01,0x00,0x04,0x68,
        0xce,0x0f,0xc8};
    static const uint8_t aex[] = {0x12,0x10};
    static const uint8_t audio[] = {0x21,0x10,0x04,0x60,0x8c,0x1c};
    static const uint8_t video[] = {0x00,0x00,0x00,0x02,0x65,0x88};
    ZCOutput *out = zc_output_open(argv[1], 320, 240, 30, vex, sizeof(vex),
                                   aex, sizeof(aex), 48000, 2);
    if (!out) { fprintf(stderr, "open failed: %s\n", zc_error()); return 1; }
    int bad = 0;
    if (zc_output_audio(out, audio, sizeof(audio), 100, 100) < 0) bad = 1;
    if (zc_output_video(out, video, sizeof(video), 0, 0, 1) < 0) bad = 1;
    if (zc_output_audio(out, audio, sizeof(audio), 90, 90) < 0) {
        bad = 1;
        printf("audio2 err=%s\n", zc_error());
    }
    if (zc_output_audio(out, audio, sizeof(audio), 50, 500) < 0) {
        bad = 1;
        printf("audio3 err=%s\n", zc_error());
    }
    if (zc_output_audio(out, audio, sizeof(audio), 600, 600) < 0) {
        bad = 1;
        printf("audio4 err=%s\n", zc_error());
    }
    int rc = zc_output_close(out);
    if (rc < 0) bad = 1;
    printf("close=%d\n", rc);
    return bad;
}
"""


def test_flv_io_audio_clamps_pts_after_raising_dts(tmp_path):
    """音频乱序抬高 dts 时 pts 必须同步夹到 >=dts，否则 muxer 报 Invalid argument。"""
    if not shutil.which("cc") or not shutil.which("pkg-config"):
        pytest.skip("需要 cc 与 pkg-config 编译 flv_io 契约测试")
    probe = subprocess.run(
        ["pkg-config", "--exists", "libavformat", "libavcodec", "libavutil"])
    if probe.returncode != 0:
        pytest.skip("pkg-config 找不到 libavformat/libavcodec/libavutil")
    flags = subprocess.run(
        ["pkg-config", "--cflags", "--libs", "libavformat", "libavcodec", "libavutil"],
        capture_output=True, text=True, check=True).stdout
    source = tmp_path / "flv_io_harness.c"
    source.write_text(_FLV_IO_HARNESS, encoding="utf-8")
    binary = tmp_path / "flv_io_harness"
    build = subprocess.run(
        ["cc", "-O1", "-I", os.path.join(ROOT, "native", "flv_probe"),
         str(source), os.path.join(ROOT, "native", "flv_probe", "flv_io.c"),
         *shlex.split(flags), "-o", str(binary)],
        capture_output=True, text=True)
    assert build.returncode == 0, build.stderr
    out = tmp_path / "audio.flv"
    run = subprocess.run([str(binary), str(out)], capture_output=True, text=True,
                         timeout=30)
    assert run.returncode == 0, run.stdout + run.stderr

    with av.open(str(out)) as container:
        packets = [pkt for pkt in container.demux(container.streams.audio[0])
                   if pkt.pts is not None]
        stamps = [int(round(pkt.pts * pkt.time_base * 1000)) for pkt in packets]
    assert stamps == [100, 101, 500, 600], stamps
