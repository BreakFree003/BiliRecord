import shutil
import subprocess
import sys
import time
from pathlib import Path

from .meta import acquire_asr_lock, release_asr_lock
from .proc import Canceled, run_capture

ATTEMPTS = 2
RETRY_DELAY = 3


def _resolve_asr_binary(config=None):
    # 配置里给了绝对路径就用它（本机 recorder 用 venv 跑，PATH 上没有 mise 的 console script）
    configured = (config or {}).get("asr_bin") or ""
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.exists():
            return str(candidate)
    # launchd 的 PATH 不含 mise bin 目录；mlx-qwen3-asr 与当前解释器同目录，需解析绝对路径
    exe = shutil.which("mlx-qwen3-asr")
    if exe:
        return exe
    candidate = Path(sys.executable).parent / "mlx-qwen3-asr"
    if candidate.exists():
        return str(candidate)
    return "mlx-qwen3-asr"


def run_transcribe(video_path, config, cancel=None):
    if cancel is not None and cancel.is_set():
        return None
    video = Path(video_path)
    output_dir = video.parent

    asr_lock = acquire_asr_lock()
    try:
        return _run_transcribe_inner(video, output_dir, config, cancel=cancel)
    finally:
        release_asr_lock(asr_lock)


def _run_transcribe_inner(video, output_dir, config, cancel=None):
    print("  转录中...", file=sys.stderr, flush=True)

    cmd = [
        _resolve_asr_binary(config),
        str(video),
        "--model",
        config["asr_model"],
        "--language",
        config["asr_language"],
        "--output-format",
        "srt",
        "--output-dir",
        str(output_dir),
        "--quiet",
    ]

    result = None
    for attempt in range(ATTEMPTS):
        if cancel is not None and cancel.is_set():
            return None
        try:
            if cancel is None:
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
            else:
                result = run_capture(cmd, timeout=3600, cancel=cancel)
        except Canceled:
            print("  转录已中止（复播）", file=sys.stderr, flush=True)
            return None
        except (subprocess.TimeoutExpired, OSError) as e:
            # 损坏视频可能卡死 ASR 数小时；超时/启动失败按失败处理走重试
            print(f"  ASR 超时/启动失败({e})", file=sys.stderr, flush=True)
            result = None
        if cancel is not None and cancel.is_set():
            return None
        if result is not None and result.returncode == 0:
            break
        if attempt < ATTEMPTS - 1:
            exit_code = result.returncode if result else "N/A"
            print(
                f"  ASR 失败 (exit {exit_code})，重试 ({attempt + 2}/{ATTEMPTS})...",
                file=sys.stderr,
                flush=True,
            )
            if cancel is not None:
                if cancel.wait(RETRY_DELAY):
                    return None
            else:
                time.sleep(RETRY_DELAY)

    if result is None or result.returncode != 0:
        print(f"  ASR 失败 (exit code {result.returncode if result else 'N/A'})", file=sys.stderr)
        return None

    tmp_srt = output_dir / f"{video.stem}.srt"
    target_srt = Path(str(video) + ".srt")

    if tmp_srt.exists():
        tmp_srt.rename(target_srt)
        print(f"  -> {target_srt.name}", file=sys.stderr)
        return target_srt

    print("  ASR 失败: 未生成 SRT 文件", file=sys.stderr)
    return None
