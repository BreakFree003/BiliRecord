import threading

from bilirec.post.meta import load_meta, save_meta, update_meta


def test_load_meta_missing(tmp_path):
    assert load_meta(tmp_path / "nope.flv") is None


def test_save_and_load_meta(tmp_path):
    video = tmp_path / "test.flv"
    save_meta(video, {"stage": "pending"})
    meta = load_meta(video)
    assert meta == {"stage": "pending"}


def test_update_meta_merges(tmp_path):
    video = tmp_path / "test.flv"
    save_meta(video, {"stage": "pending", "streamer": "test"})
    update_meta(video, stage="transcribed", bvid="BV1xxx")
    meta = load_meta(video)
    assert meta is not None
    assert meta["stage"] == "transcribed"
    assert meta["streamer"] == "test"
    assert meta["bvid"] == "BV1xxx"
    assert "updated_at" in meta


def test_update_meta_creates_if_missing(tmp_path):
    video = tmp_path / "new.flv"
    update_meta(video, stage="pending")
    meta = load_meta(video)
    assert meta is not None
    assert meta["stage"] == "pending"
    assert "updated_at" in meta


def test_update_meta_serializes_concurrent_writers(tmp_path, monkeypatch):
    """同进程两个线程写同一份 meta 不得互相覆盖（后台上传线程 + 主线程分析进度）。

    判别点：去掉 `update_meta` 的按视频进程内锁，这条必红——各线程在 `save_meta`
    的停顿（真实文件 IO 同样会释放 GIL）之后回写**读到的旧快照**，把别人刚落的
    字段抹掉。后台上传的 bvid 就这么丢过一次。
    """
    import time

    from bilirec.post import meta as meta_mod

    real_save = meta_mod.save_meta

    def slow_save(video, m):
        time.sleep(0.005)  # 放大 read-modify-write 的窗口，让竞争必现
        real_save(video, m)

    monkeypatch.setattr("bilirec.post.meta.save_meta", slow_save)

    video = tmp_path / "race.flv"
    update_meta(video, stage="pending")
    n = 8
    barrier = threading.Barrier(n, timeout=10)

    def writer(i):
        for _ in range(5):
            barrier.wait()
            update_meta(video, **{f"k{i}": i})

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    meta = load_meta(video) or {}
    missing = [f"k{i}" for i in range(n) if meta.get(f"k{i}") != i]
    assert missing == [], f"并发写入丢字段: {missing}"
