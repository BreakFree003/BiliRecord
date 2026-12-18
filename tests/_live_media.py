"""用 ffmpeg lavfi 生成贴近 B 站直播的短 FLV 样片。

对照真实抓包 recordings/livecap_sample.flv 的实测值：
H.264 High@L5.0、1920x1080@30、固定 2 秒 GOP、深 B 帧金字塔（每 GOP 为
I B15 P B15 P B15 P B10 P，重排延迟约 0.6 秒）、AAC LC 48 kHz 立体声；
FLV 头带 onMetaData 与 AVC/AAC sequence header，视频/音频 tag 时间戳步进
33/34 ms 与 21/22 ms，整体约 1.3 Mbps。

ffprobe 会报 has_b_frames=2：x264 在 SPS 里把 max_num_reorder_frames 封顶
为 2，真实抓包的硬件编码器写 4；实际生效的 B 帧结构以解码结果为准。
"""

import subprocess
from pathlib import Path

DEFAULT_SECONDS = 6.0


def make_live_flv(path, seconds=DEFAULT_SECONDS):
    """生成 `seconds` 秒直播样片到 `path` 并返回 Path；缺 ffmpeg 时抛 FileNotFoundError。"""
    seconds = float(seconds)
    if seconds <= 0:
        raise ValueError("seconds 必须大于 0")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(_ffmpeg_command(path, seconds), check=True, capture_output=True)
    return path


def _ffmpeg_command(path, seconds):
    duration = f"{seconds:g}"
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i",
        f"testsrc2=size=1920x1080:rate=30:duration={duration}",
        "-f", "lavfi", "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration}",
        "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high",
        "-level:v", "5.0", "-pix_fmt", "yuv420p",
        "-b:v", "1000k", "-maxrate", "1600k", "-bufsize", "3200k", "-refs", "8",
        "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
        # b_strategy=0 关闭 b-adapt，让 15 个 B 帧固定生效；默认的 2 按率失真
        # 最多只留 4 个连续 B 帧，与真实抓包每 GOP 55 个 B 帧的结构不符。
        "-bf", "15", "-b_strategy", "0",
        "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "256k", "-ac", "2",
        "-ar", "48000",
        "-f", "flv", str(path),
    ]
