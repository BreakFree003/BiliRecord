import subprocess

from bilirec.post import transcribe

# ASR 重试口径：docs/ 没写「失败重试几次」（2026-11-26 rg 查过 docs/，无该约定），
# 所以下面断言里的「最多尝试 2 次 / 失败前退避 1 次」记录的是当前实现现状
# （ATTEMPTS=2、RETRY_DELAY=3），非需求验证。期望值必须写字面量而不是
# transcribe.ATTEMPTS：否则把 ATTEMPTS 调大，用例照样绿，重试上界就没人守。


def _cfg():
    return {"asr_model": "m", "asr_language": "zh"}


def _result(returncode):
    return subprocess.CompletedProcess(["mlx"], returncode, stdout="", stderr="")


def _fake_backoff(monkeypatch):
    """退避改假 sleep 并记录（真实 RETRY_DELAY=3s 拖慢默认套件）。

    返回值供用例断言"重试前确实退避过"——删掉退避会红，不只是省时间。
    """
    sleeps = []
    monkeypatch.setattr("bilirec.post.transcribe.time.sleep", sleeps.append)
    return sleeps


def _assert_backoff(sleeps, expected):
    """expected 是重试前退避次数（字面量，口径见文件头注释）。"""
    assert len(sleeps) == expected
    assert all(s > 0 for s in sleeps), "退避必须 >0，否则退化为热重试"


def test_run_transcribe_success(tmp_path, monkeypatch):
    video = tmp_path / "主播2026-07-31T10_00_00.flv"
    video.write_bytes(b"x")
    (tmp_path / "主播2026-07-31T10_00_00.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n")
    monkeypatch.setattr(
        "bilirec.post.transcribe.subprocess.run",
        lambda *a, **kw: _result(0),
    )
    srt = transcribe.run_transcribe(video, _cfg())
    assert srt == tmp_path / "主播2026-07-31T10_00_00.flv.srt"
    assert not (tmp_path / "主播2026-07-31T10_00_00.srt").exists(), "临时 srt 应被 rename 消费"
    assert srt.exists()


def test_run_transcribe_retries_then_fails(tmp_path, monkeypatch):
    video = tmp_path / "主播2026-07-31T10_00_00.flv"
    video.write_bytes(b"x")
    calls = {"n": 0}
    monkeypatch.setattr(
        "bilirec.post.transcribe.subprocess.run",
        lambda *a, **kw: calls.__setitem__("n", calls["n"] + 1) or _result(1),
    )
    sleeps = _fake_backoff(monkeypatch)
    assert transcribe.run_transcribe(video, _cfg()) is None
    assert calls["n"] == 2  # 现状快照：最多尝试 2 次
    _assert_backoff(sleeps, 1)  # 现状快照：失败前退避 1 次


def test_run_transcribe_timeout_falls_to_failure(tmp_path, monkeypatch):
    """P1-1：ASR 子进程超时(>1h)必须按失败处理，不得无限挂起。"""
    video = tmp_path / "主播2026-07-31T10_00_00.flv"
    video.write_bytes(b"x")
    calls = {"n": 0}

    def hang(*a, **kw):
        calls["n"] += 1
        raise subprocess.TimeoutExpired(cmd=a[0], timeout=kw.get("timeout", 0))

    monkeypatch.setattr("bilirec.post.transcribe.subprocess.run", hang)
    sleeps = _fake_backoff(monkeypatch)
    assert transcribe.run_transcribe(video, _cfg()) is None
    assert calls["n"] == 2  # 现状快照：最多尝试 2 次
    _assert_backoff(sleeps, 1)  # 现状快照：失败前退避 1 次


def test_run_transcribe_retry_succeeds_second(tmp_path, monkeypatch):
    video = tmp_path / "主播2026-07-31T10_00_00.flv"
    video.write_bytes(b"x")
    (tmp_path / "主播2026-07-31T10_00_00.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n")
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return _result(1)
        return _result(0)

    monkeypatch.setattr("bilirec.post.transcribe.subprocess.run", flaky)
    sleeps = _fake_backoff(monkeypatch)
    srt = transcribe.run_transcribe(video, _cfg())
    assert srt is not None
    assert calls["n"] == 2
    _assert_backoff(sleeps, 1)  # 第二次成功前退避过一次


def test_run_transcribe_cancel_stops_promptly(tmp_path, monkeypatch):
    import sys
    import threading
    import time

    video = tmp_path / "主播2026-07-31T10_00_00.flv"
    video.write_bytes(b"x")
    script = tmp_path / "fake-asr"
    script.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n",
                      encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setattr(transcribe, "_resolve_asr_binary", lambda cfg: str(script))
    cancel = threading.Event()
    timer = threading.Timer(0.2, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        assert transcribe.run_transcribe(video, _cfg(), cancel=cancel) is None
    finally:
        timer.cancel()
    assert time.monotonic() - started < 3.0


def test_run_transcribe_canceled_before_start_does_not_launch(tmp_path, monkeypatch):
    import threading

    video = tmp_path / "主播2026-07-31T10_00_00.flv"
    video.write_bytes(b"x")
    monkeypatch.setattr(transcribe, "_resolve_asr_binary",
                        lambda cfg: (_ for _ in ()).throw(AssertionError("不应启动")))
    cancel = threading.Event()
    cancel.set()
    assert transcribe.run_transcribe(video, _cfg(), cancel=cancel) is None
