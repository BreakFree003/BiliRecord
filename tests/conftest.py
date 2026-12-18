"""全局测试隔离：把进程间锁与缓存固定到临时目录。

`meta.CACHE_DIR` 下是每主播扫描锁（scan-{remark}.lock）和 ASR 锁，默认在
`~/.cache/bilirec`。测试并行跑（多进程/多个 agent）时会互相抢同一把锁，表现成
随机失败；这里统一切到 pytest 的临时目录，测试之间、套件之间都不再共享锁文件。
"""

import pytest


@pytest.fixture(autouse=True)
def _isolate_bilirec_cache(tmp_path_factory, monkeypatch):
    from bilirec.post import meta

    cache = tmp_path_factory.mktemp("bilirec-cache")
    monkeypatch.setattr(meta, "CACHE_DIR", cache)
    monkeypatch.setattr(meta, "_ASR_LOCK_PATH", cache / "asr.lock")
    yield
