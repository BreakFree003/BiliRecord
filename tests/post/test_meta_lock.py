"""update_meta 的跨进程互斥：daemon 的后处理线程和独立 --reprocess 进程同时写
同一份 meta 时，read-modify-write 会互相覆盖；丢掉 bvid 的后果是下一轮重复投稿。
"""

import os
import subprocess
import sys
from pathlib import Path

from bilirec.post import meta

ROOT = Path(__file__).resolve().parents[2]

_WORKER = """
import sys
from bilirec.post import meta
path, key = sys.argv[1], sys.argv[2]
for i in range(80):
    meta.update_meta(path, **{key: i})
"""


def test_update_meta_survives_concurrent_processes(tmp_path):
    video = tmp_path / "主播_10001_2026-12-13T19_30_00.flv"
    video.write_bytes(b"")
    meta.save_meta(video, {"stage": "analyzed"})

    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    procs = [
        subprocess.Popen([sys.executable, "-c", _WORKER, str(video), f"worker_{i}"],
                          env=env, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL)
        for i in range(4)
    ]
    for proc in procs:
        assert proc.wait(timeout=60) == 0

    m = meta.load_meta(video)
    for i in range(4):
        assert m[f"worker_{i}"] == 79, f"并发写丢了 worker_{i}"
    assert Path(str(video) + ".meta.json.lock").exists()
