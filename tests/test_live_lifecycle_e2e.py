"""录制生命周期与后处理全链 E2E：真 daemon + 真 zc_pipe，fault_proxy 模拟本地 B 站直播边缘。

B 站接口在 tests/_live_daemon.py 用本地状态文件替代；录制、断流重连、下播封口、
复播换场、daemon 重启续录与多房间隔离全部走真实代码。fault_proxy 用真实 TCP
FIN/RST、拒绝窗口、坏包、卡顿与限速突发模拟直播边缘故障。

后处理用例（test_post_processing_full_chain_with_mocked_external_services）开
post_enabled 与真实后处理 job，走真实 workflow/transcribe/analyze/upload/publish；
只有外部服务边界由 tests/_live_site 替身接管：B 站 HTTP、飞书 CLI、ASR 与 pi
可执行文件。不联网、不上传真实 B 站、不发真实飞书。
"""

import json
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

av = pytest.importorskip("av")

ROOT = Path(__file__).resolve().parent.parent
ZC = ROOT / "native" / "flv_probe" / "zc_pipe"
FAULT_PROXY = ROOT / "tools" / "fault_proxy.py"
DAEMON_RUNNER = ROOT / "tests" / "_live_daemon.py"


def _skip():
    if not ZC.is_file():
        pytest.skip("需要先编译 zc_pipe", allow_module_level=True)
    if shutil.which("ffmpeg") is None:
        pytest.skip("需要 ffmpeg", allow_module_level=True)


_skip()

from _live_media import make_live_flv  # noqa: E402

from bilirec import registry  # noqa: E402

SAMPLE_SECONDS = 28


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _read(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _wait_until(predicate, timeout, message, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"{message}（等待 {timeout:.1f}s）")


def _wait_log(path, needle, offset=0, timeout=20.0):
    def found():
        pos = _read(path).find(needle, offset)
        return pos if pos >= 0 else None

    return _wait_until(found, timeout, f"{Path(path).name} 没有出现日志 {needle!r}")


def _toml_string(value):
    return json.dumps(str(value), ensure_ascii=False)


def _write_config(path, record_dir, rooms, post_enabled=False, post_config=""):
    lines = [
        f"record_dir = {_toml_string(record_dir)}",
        f"post_enabled = {'true' if post_enabled else 'false'}",
        *([f"post_config = {_toml_string(post_config)}"] if post_config else []),
        "notify = false",
        "preview = false",
        "disk_min_gb = 0",
        "output_width = 1920",
        "output_height = 1080",
        "output_fps = 30",
        "",
    ]
    for room_id, remark in rooms:
        lines += [
            "[[rooms]]",
            f"room_id = {_toml_string(room_id)}",
            f"remark = {_toml_string(remark)}",
            "",
        ]
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def _room(live, live_time=0, candidates=(), flv=True):
    return {
        "live": bool(live),
        "live_time": int(live_time or 0),
        "candidates": list(candidates),
        "flv": bool(flv),
    }


def _write_state(path, rooms, api_error_until=0.0):
    payload = {"api_error_until": float(api_error_until), "rooms": rooms}
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _port_open(port, proc=None):
    if proc is not None and proc.poll() is not None:
        raise AssertionError(f"代理提前退出 rc={proc.returncode}")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def _start_proxy(workdir, name, sample, port, *args):
    log = workdir / f"{name}.log"
    with open(log, "w", encoding="utf-8") as fh:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(FAULT_PROXY),
                "--file",
                str(sample),
                "--port",
                str(port),
                "--live-edge",
                "--cut-every",
                "9999",
                *map(str, args),
            ],
            cwd=ROOT,
            stdout=fh,
            stderr=subprocess.STDOUT,
        )
    _wait_until(
        lambda: _port_open(port, proc),
        8.0,
        f"{name} 端口 {port} 没有起来",
    )
    return proc, log


def _start_reject_proxy(workdir, name, sample, port, status):
    return _start_proxy(
        workdir,
        name,
        sample,
        port,
        "--cut-every",
        "9999",
        "--reject-at",
        "0.05",
        "--reject-for",
        "3600",
        "--reject-status",
        str(status),
    )


def _start_daemon(workdir, state, config, name, env_extra=None):
    log = workdir / name
    env = dict(os.environ)
    env.pop("BILIREC_TEST_NO_PACING", None)
    env.pop("BILIREC_NATIVE_PACING", None)
    env["BILIREC_TEST_NO_DANMAKU"] = "1"
    env.update(env_extra or {})
    with open(log, "w", encoding="utf-8") as fh:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(DAEMON_RUNNER),
                "--state",
                str(state),
                "--config",
                str(config),
                "--port",
                str(_free_port()),
            ],
            cwd=ROOT,
            env=env,
            stdout=fh,
            stderr=subprocess.STDOUT,
        )
    return proc, log


def _stop(proc, timeout=20.0, expect_zero=False):
    if proc is None:
        return None
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
            raise AssertionError(
                f"进程 {Path(str(proc.args[0])).name} 未在 {timeout:.0f}s 内退出"
            ) from None
    else:
        rc = proc.returncode
    if expect_zero:
        assert rc == 0, f"进程退出码 {rc}，期望 0：{proc.args}"
    return rc


def _cleanup(*procs):
    for proc in procs:
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


def _parts(records, remark, room_id):
    return sorted(records.glob(f"{remark}_{room_id}_*.flv.part"))


def _finals(records, remark, room_id):
    return sorted(p for p in records.glob(f"{remark}_{room_id}_*.flv") if p.is_file())


def _wait_part(records, remark, room_id, timeout=20.0):
    def ready():
        found = _parts(records, remark, room_id)
        return found[0] if found else None

    return _wait_until(ready, timeout, f"{remark}/{room_id} 没有出现 .part")


def _wait_growth(path, minimum, timeout=20.0):
    def grown():
        try:
            return path.stat().st_size >= minimum
        except OSError:
            return False

    _wait_until(grown, timeout, f"{Path(path).name} 没有增长到 {minimum} 字节")


def _wait_new_final(records, remark, room_id, known, timeout=30.0):
    def sealed():
        new = sorted(set(_finals(records, remark, room_id)) - set(known))
        if not new or _parts(records, remark, room_id):
            return None
        final = new[0]
        if not Path(str(final) + ".meta.json").is_file():
            return None
        return final

    return _wait_until(sealed, timeout, f"{remark}/{room_id} 没有封口新文件")


def _meta(final):
    return json.loads(Path(str(final) + ".meta.json").read_text(encoding="utf-8"))


def _decode_facts(path):
    with av.open(str(path)) as container:
        video = container.streams.video[0]
        video_frames = 0
        video_stamps = []
        for frame in container.decode(video):
            video_frames += 1
            if frame.pts is not None:
                video_stamps.append(float(frame.pts * frame.time_base))
    with av.open(str(path)) as container:
        audio = container.streams.audio[0]
        audio_frames = 0
        audio_stamps = []
        for frame in container.decode(audio):
            audio_frames += 1
            if frame.pts is not None:
                audio_stamps.append(float(frame.pts * frame.time_base))
    assert video_frames > 0, f"{path} 没有可解码视频帧"
    assert audio_frames > 0, f"{path} 没有可解码音频帧"
    return {
        "video_frames": video_frames,
        "audio_frames": audio_frames,
        "video_span": (max(video_stamps) - min(video_stamps)) if video_stamps else 0.0,
        "audio_span": (max(audio_stamps) - min(audio_stamps)) if audio_stamps else 0.0,
    }


def _events(records):
    return registry.read_events(str(records))


def _media_duration(path):
    from bilirec import record

    return record.media_duration(str(path))


@pytest.fixture(scope="module")
def live_sample(tmp_path_factory):
    media = tmp_path_factory.mktemp("live_media")
    path = media / "bili_live.flv"
    return make_live_flv(path, SAMPLE_SECONDS)


def test_single_room_lifecycle_with_real_network_faults(tmp_path, live_sample):
    room_id, remark = "10001", "测试主播"
    records = tmp_path / "records"
    records.mkdir()
    state = tmp_path / "state.json"
    config = tmp_path / "bilirec.toml"
    _write_config(config, records, [(room_id, remark)])
    _write_state(state, {room_id: _room(False)})

    daemon = proxy1 = reject403 = reject503 = proxy2 = None
    try:
        daemon, daemon_log = _start_daemon(
            tmp_path, state, config, "daemon-1.log"
        )
        _wait_log(daemon_log, "已下播，等复播后再开录", timeout=15)
        assert not _parts(records, remark, room_id)
        assert not _finals(records, remark, room_id)
        assert not list(records.glob("*.broken"))
        assert any(e.get("ev") == "abort" for e in _events(records))

        _write_state(
            state, {room_id: _room(False)}, api_error_until=time.time() + 5.0
        )
        _wait_log(daemon_log, "查直播状态失败", timeout=8)
        assert not _parts(records, remark, room_id), "接口抽风被误当成复播开录"
        assert not _finals(records, remark, room_id)
        _write_state(state, {room_id: _room(False)})

        proxy1_port = _free_port()
        refused_port = _free_port()
        port403 = _free_port()
        port503 = _free_port()
        proxy1, proxy1_log = _start_proxy(
            tmp_path,
            "proxy-live1",
            live_sample,
            proxy1_port,
            "--burst-hold",
            "1.5",
            "--cut-at",
            "10",
            "--outage",
            "1.2",
            "--corrupt-at",
            "14",
            "--corrupt-at",
            "14.6",
            "--stall-at",
            "16",
            "--stall-for",
            "20",
        )
        reject403, _ = _start_reject_proxy(
            tmp_path, "reject-403", live_sample, port403, 403
        )
        reject503, _ = _start_reject_proxy(
            tmp_path, "reject-503", live_sample, port503, 503
        )
        live_time1 = int(time.time()) - 180
        working = f"http://127.0.0.1:{proxy1_port}/stream.flv"
        candidates = [
            f"http://127.0.0.1:{refused_port}/stream.flv",
            f"http://127.0.0.1:{port403}/stream.flv",
            f"http://127.0.0.1:{port503}/stream.flv",
            working,
        ]
        _write_state(state, {room_id: _room(True, live_time1, candidates)})

        part = _wait_part(records, remark, room_id, timeout=20)
        _write_state(state, {room_id: _room(True, live_time1, [working])})
        _wait_growth(part, 60_000, timeout=15)
        _wait_log(proxy1_log, "开始吐流", timeout=5)
        assert _read(daemon_log).count("打开源失败") >= 3, (
            "未尝试完不可用的候选地址："
            + "\n".join(_read(daemon_log).splitlines()[-20:])
        )

        _wait_log(proxy1_log, "掐断（第 1 次", timeout=20)
        cut_mark = len(_read(daemon_log))
        _wait_log(daemon_log, "重连第", offset=cut_mark, timeout=8)
        _wait_log(daemon_log, "断流空档结束", offset=cut_mark, timeout=20)
        _wait_until(
            lambda: _read(proxy1_log).count("开始吐流") >= 2,
            10,
            "断流后没有重新建立直播连接",
        )
        assert len(_parts(records, remark, room_id)) == 1
        assert _parts(records, remark, room_id)[0] == part

        _wait_log(proxy1_log, "卡住", timeout=25)
        stall_mark = len(_read(daemon_log))
        _write_state(state, {room_id: _room(False)})
        _wait_log(daemon_log, "源断开", offset=stall_mark, timeout=20)
        _stop(proxy1, timeout=5)
        proxy1 = None
        final1 = _wait_new_final(records, remark, room_id, set(), timeout=25)
        _wait_log(daemon_log, "封口", timeout=5)
        assert not _parts(records, remark, room_id)
        meta1 = _meta(final1)
        assert meta1.get("native") is True
        assert str(meta1.get("room")) == room_id and meta1.get("remark") == remark
        assert not meta1.get("fatal_reason"), meta1.get("fatal_reason")
        assert meta1.get("reconnects", 0) >= 4, meta1.get("reconnects")
        assert meta1.get("outages"), "断流空档没有记账"
        assert meta1.get("outage_seconds", 0) >= 1.0, meta1.get("outage_seconds")
        assert meta1.get("decode_fail", 0) > 0, (
            "坏包注入没有造成任何解码失败，坏包路径未被真实覆盖"
        )
        assert meta1.get("encode_fail", 0) == 0
        assert meta1.get("write_fail", 0) == 0
        assert meta1.get("duration_sec", 0) > 5, meta1.get("duration_sec")
        facts1 = _decode_facts(final1)
        assert facts1["video_span"] > 5, facts1
        assert facts1["audio_span"] > 5, facts1
        log1 = _read(daemon_log)
        assert "源结束（EOF）" in log1 or "源断开" in log1

        proxy2_port = _free_port()
        proxy2, proxy2_log = _start_proxy(
            tmp_path,
            "proxy-live2",
            live_sample,
            proxy2_port,
            "--burst-hold",
            "1.2",
        )
        live_time2 = live_time1 + 3600
        working2 = f"http://127.0.0.1:{proxy2_port}/stream.flv"
        _write_state(state, {room_id: _room(True, live_time2, [working2])})
        _wait_log(daemon_log, "复播了，重新开录", timeout=8)
        part2 = _wait_part(records, remark, room_id, timeout=20)
        _wait_until(
            lambda: (_media_duration(part2) or 0) >= 2.5,
            15,
            "复播首段没有录到足够时长",
        )
        duration_at_restart = _media_duration(part2)
        size_at_restart = part2.stat().st_size

        _stop(daemon, timeout=20, expect_zero=True)
        daemon = None
        assert part2.is_file(), "录到一半停止 daemon 后 .part 被删除"
        assert duration_at_restart > 2, duration_at_restart
        assert len(_finals(records, remark, room_id)) == 1
        assert not list(records.glob("*.broken"))

        daemon, daemon_log2 = _start_daemon(
            tmp_path, state, config, "daemon-2.log"
        )
        _wait_log(daemon_log2, "续录同一场", timeout=15)
        _wait_log(daemon_log2, "新段从", timeout=10)
        _wait_until(
            lambda: part2.stat().st_size > size_at_restart + 120_000,
            20,
            "daemon 重启后续录没有继续追加到同一 .part",
        )
        assert len(_parts(records, remark, room_id)) == 1
        assert _parts(records, remark, room_id)[0] == part2

        _write_state(state, {room_id: _room(False)})
        _stop(proxy2, timeout=5)
        proxy2 = None
        final2 = _wait_new_final(records, remark, room_id, {final1}, timeout=25)
        _wait_log(daemon_log2, "封口", timeout=5)
        _stop(daemon, timeout=20, expect_zero=True)
        daemon = None
        assert not _parts(records, remark, room_id)
        assert not list(records.glob("*.broken"))
        assert sorted(_finals(records, remark, room_id)) == sorted([final1, final2])
        meta2 = _meta(final2)
        assert not meta2.get("fatal_reason"), meta2.get("fatal_reason")
        assert meta2.get("duration_sec", 0) > duration_at_restart + 1.0, (
            meta2.get("duration_sec"),
            duration_at_restart,
        )
        assert meta2.get("decode_fail", 0) == 0
        assert meta2.get("encode_fail", 0) == 0
        assert meta2.get("write_fail", 0) == 0
        facts2 = _decode_facts(final2)
        assert facts2["video_span"] > duration_at_restart, facts2
        assert facts2["audio_span"] > duration_at_restart, facts2
        assert final2.name == part2.name[: -len(".part")]

        events = _events(records)
        opens = [e for e in events if e.get("ev") == "open"]
        seals = [e for e in events if e.get("ev") == "seal"]
        assert sum(e.get("live_time") == live_time1 for e in opens) == 1
        assert sum(e.get("live_time") == live_time2 for e in opens) == 1
        assert sum(e.get("final") == final1.name for e in seals) == 1
        assert sum(e.get("final") == final2.name for e in seals) == 1
    finally:
        for proc in (daemon, proxy1, proxy2, reject403, reject503):
            if proc is not None and proc.poll() is None:
                _stop(proc, timeout=10)
        _cleanup(daemon, proxy1, proxy2, reject403, reject503)


def test_dual_room_parallel_isolation(tmp_path, live_sample):
    room_a, remark_a = "10001", "测试主播"
    room_b, remark_b = "10002", "测试主播"
    records = tmp_path / "records"
    records.mkdir()
    state = tmp_path / "state.json"
    config = tmp_path / "bilirec.toml"
    _write_config(config, records, [(room_a, remark_a), (room_b, remark_b)])
    _write_state(
        state,
        {room_a: _room(False), room_b: _room(False)},
    )

    daemon = proxy_a = proxy_b = proxy_a2 = reject_a = None
    try:
        daemon, daemon_log = _start_daemon(
            tmp_path, state, config, "daemon.log"
        )
        _wait_log(daemon_log, "已下播，等复播后再开录", timeout=15)
        assert not _parts(records, remark_a, room_a)
        assert not _parts(records, remark_b, room_b)

        a_port = _free_port()
        b_port = _free_port()
        reject_a_port = _free_port()
        proxy_a, log_a = _start_proxy(
            tmp_path,
            "proxy-a",
            live_sample,
            a_port,
            "--burst-hold",
            "1.2",
            "--cut-at",
            "5",
            "--cut-rst",
            "--outage",
            "1.2",
        )
        proxy_b, log_b = _start_proxy(
            tmp_path,
            "proxy-b",
            live_sample,
            b_port,
            "--burst-hold",
            "1.2",
            "--corrupt-at",
            "6",
        )
        reject_a, _ = _start_reject_proxy(
            tmp_path, "reject-a", live_sample, reject_a_port, 403
        )
        live_a = int(time.time()) - 300
        live_b = int(time.time()) - 120
        url_a = f"http://127.0.0.1:{a_port}/stream.flv"
        url_b = f"http://127.0.0.1:{b_port}/stream.flv"
        _write_state(
            state,
            {
                room_a: _room(
                    True,
                    live_a,
                    [f"http://127.0.0.1:{reject_a_port}/stream.flv", url_a],
                ),
                room_b: _room(True, live_b, [url_b]),
            },
        )

        part_a = _wait_part(records, remark_a, room_a, timeout=20)
        part_b = _wait_part(records, remark_b, room_b, timeout=20)
        _wait_growth(part_a, 60_000, timeout=15)
        _wait_growth(part_b, 60_000, timeout=15)
        _wait_log(daemon_log, "打开源失败", timeout=5)
        _wait_until(
            lambda: _read(log_a).count("开始吐流") >= 1,
            10,
            "A 房间没有连上可用候选",
        )
        _wait_until(
            lambda: _read(log_b).count("开始吐流") >= 1,
            10,
            "B 房间没有开流",
        )

        _wait_log(log_a, "掐断（第 1 次", timeout=20)
        b_at_cut = part_b.stat().st_size
        _wait_until(
            lambda: _read(log_a).count("开始吐流") >= 2,
            15,
            "A 房间断流后没有重连",
        )
        b_after_reconnect = part_b.stat().st_size
        assert b_after_reconnect > b_at_cut + 30_000, (
            "A 房间断流重连期间 B 房间录制被拖住",
            b_at_cut,
            b_after_reconnect,
        )
        assert part_a in _parts(records, remark_a, room_a)
        assert part_b in _parts(records, remark_b, room_b)
        assert _read(log_b).count("开始吐流") == 1, "B 房间被 A 房间的断流带着重连了"

        _write_state(
            state,
            {
                room_a: _room(False),
                room_b: _room(True, live_b, [url_b]),
            },
        )
        _stop(proxy_a, timeout=5)
        proxy_a = None
        final_a1 = _wait_new_final(records, remark_a, room_a, set(), timeout=20)
        assert not _finals(records, remark_b, room_b), "A 下播不应让 B 封口"
        assert part_b in _parts(records, remark_b, room_b)
        b_after_a_off = part_b.stat().st_size
        assert b_after_a_off > b_after_reconnect, "A 下播后 B 房间停止录入了"

        a2_port = _free_port()
        proxy_a2, log_a2 = _start_proxy(
            tmp_path,
            "proxy-a2",
            live_sample,
            a2_port,
            "--burst-hold",
            "1.2",
        )
        live_a2 = live_a + 7200
        url_a2 = f"http://127.0.0.1:{a2_port}/stream.flv"
        _write_state(
            state,
            {
                room_a: _room(True, live_a2, [url_a2]),
                room_b: _room(True, live_b, [url_b]),
            },
        )
        _wait_until(
            lambda: len(_parts(records, remark_a, room_a)) == 1,
            20,
            "A 房间复播后没有新开 .part",
        )
        part_a2 = _parts(records, remark_a, room_a)[0]
        assert part_a2 != part_a
        _wait_growth(part_a2, 60_000, timeout=15)
        assert part_b in _parts(records, remark_b, room_b)
        b_during_a2 = part_b.stat().st_size
        assert b_during_a2 > b_after_a_off, "A 复播换场影响了仍在直播的 B 房间"

        _write_state(
            state,
            {
                room_a: _room(False),
                room_b: _room(False),
            },
        )
        _stop(proxy_b, timeout=5)
        proxy_b = None
        final_b = _wait_new_final(records, remark_b, room_b, set(), timeout=25)
        assert part_a2 in _parts(records, remark_a, room_a), (
            "B 下播不应让 A 的房间提前封口"
        )
        _stop(proxy_a2, timeout=5)
        proxy_a2 = None
        final_a2 = _wait_new_final(records, remark_a, room_a, {final_a1}, timeout=25)
        _wait_log(daemon_log, "封口", timeout=5)
        _stop(daemon, timeout=20, expect_zero=True)
        daemon = None

        assert not _parts(records, remark_a, room_a)
        assert not _parts(records, remark_b, room_b)
        assert not list(records.glob("*.broken"))
        assert sorted(_finals(records, remark_a, room_a)) == sorted(
            [final_a1, final_a2]
        )
        assert _finals(records, remark_b, room_b) == [final_b]
        assert final_a1.name != final_a2.name
        assert len({final_a1.name, final_a2.name, final_b.name}) == 3

        meta_b = _meta(final_b)
        assert meta_b.get("native") is True
        assert str(meta_b.get("room")) == room_b and meta_b.get("remark") == remark_b
        assert len(meta_b.get("outages") or []) == 1, meta_b.get("outages")
        assert not meta_b.get("fatal_reason"), meta_b.get("fatal_reason")
        assert meta_b.get("encode_fail", 0) == 0
        assert meta_b.get("write_fail", 0) == 0
        assert meta_b.get("decode_fail", 0) > 0, (
            "B 房间坏包注入没有造成任何解码失败"
        )
        assert meta_b.get("duration_sec", 0) > 8, meta_b.get("duration_sec")
        facts_b = _decode_facts(final_b)
        assert facts_b["video_span"] > 8, facts_b
        assert facts_b["audio_span"] > 8, facts_b
        fps = facts_b["video_frames"] / facts_b["video_span"]
        assert 25.0 <= fps <= 35.0, f"B 房间成片帧率 {fps:.2f} 偏离实时节奏"
        assert _read(log_b).count("开始吐流") == 1

        meta_a1 = _meta(final_a1)
        meta_a2 = _meta(final_a2)
        assert meta_a1.get("reconnects", 0) >= 2, meta_a1.get("reconnects")
        assert not meta_a1.get("fatal_reason"), meta_a1.get("fatal_reason")
        assert not meta_a2.get("fatal_reason"), meta_a2.get("fatal_reason")
        assert meta_a1.get("duration_sec", 0) > 2
        assert meta_a2.get("duration_sec", 0) > 2
        _decode_facts(final_a1)
        _decode_facts(final_a2)
        assert "源断开" in _read(daemon_log)

        events = _events(records)
        opens = [e for e in events if e.get("ev") == "open"]
        seals = [e for e in events if e.get("ev") == "seal"]
        assert sum(e.get("live_time") == live_a for e in opens) == 1
        assert sum(e.get("live_time") == live_a2 for e in opens) == 1
        assert sum(e.get("live_time") == live_b for e in opens) == 1
        for final in (final_a1, final_a2, final_b):
            assert sum(e.get("final") == final.name for e in seals) == 1
        assert all(
            e.get("room") == room_b
            for e in opens
            if e.get("live_time") == live_b
        )
    finally:
        for proc in (daemon, proxy_a, proxy_b, proxy_a2, reject_a):
            if proc is not None and proc.poll() is None:
                _stop(proc, timeout=10)
        _cleanup(daemon, proxy_a, proxy_b, proxy_a2, reject_a)


# ---------- 后处理全链：真实 workflow/upload/publish，只替外部 B 站/飞书/ASR/pi ----------

LIVE_SITE = ROOT / "tests" / "_live_site"
FEISHU_URL = "https://feishu.cn/docx/E2EDocxE2E0001"
POST_SEASON_ID = "1234567"
POST_CHUNK_SIZE = 65536


def _write_post_config(path, *, asr_bin, pi_bin, cookies):
    lines = [
        "[default]",
        "transcribe_enabled = true",
        f"asr_bin = {asr_bin}",
        "asr_model = e2e",
        "asr_language = Chinese",
        f"cookies = {cookies}",
        "public_visible = true",
        "tid = 36",
        "tag = 知识",
        "copyright = 2",
        "title_format = {name} {room_title} {date} {time}",
        "video_retention_days = 0",
        "human_gated_retention_days = 0",
        "publish_mode = video",
        f"season_id = {POST_SEASON_ID}",
        "cover_enabled = true",
        "upload_enabled = true",
        "publish_enabled = true",
        "cleanup_enabled = false",
        "archive_enabled = false",
        "scan_enabled = false",
        "scan_interval_seconds = 300",
        f"pi_bin = {pi_bin}",
        "pi_provider = codebuddy",
        "pi_model = deepseek-v4.1-flash",
        "pi_thinking =",
        "pi_search = false",
        "pi_extension =",
        "pi_timeout = 120",
        "pi_retries = 1",
        "pi_session_dir =",
        "",
    ]
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def _write_fake_cookies(path):
    payload = {
        "cookie_info": {
            "cookies": [
                {"name": "SESSDATA", "value": "e2e-invalid-sessdata"},
                {"name": "bili_jct", "value": "e2e-invalid-csrf"},
                {"name": "DedeUserID", "value": "10001"},
            ]
        }
    }
    Path(path).write_text(json.dumps(payload), encoding="utf-8")


def _journal(path):
    records = []
    path = Path(path)
    if not path.exists():
        return records
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


@pytest.mark.skipif(shutil.which("node") is None, reason="假飞书脚本需要 node")
def test_post_processing_full_chain_with_mocked_external_services(
    tmp_path, live_sample
):
    for name in ("sitecustomize.py", "_live_post_mock.py", "fake_feishu.mjs",
                 "fake_asr.py", "fake_pi.py"):
        assert (LIVE_SITE / name).is_file(), f"缺少后处理测试替身 {LIVE_SITE / name}"

    room_id, remark = "10001", "测试主播"
    records = tmp_path / "records"
    records.mkdir()
    state = tmp_path / "state.json"
    config = tmp_path / "bilirec.toml"
    post_config = tmp_path / "post.conf"
    cookies = tmp_path / "cookies.json"
    journal = tmp_path / "post-journal.jsonl"
    backend_state = tmp_path / "post-backend-state.json"
    feishu_out = tmp_path / "feishu-received.md"
    _write_fake_cookies(cookies)
    _write_post_config(
        post_config,
        asr_bin=LIVE_SITE / "fake_asr.py",
        pi_bin=LIVE_SITE / "fake_pi.py",
        cookies=cookies,
    )
    _write_config(
        config,
        records,
        [(room_id, remark)],
        post_enabled=True,
        post_config=post_config,
    )

    proxy = daemon = None
    try:
        port = _free_port()
        proxy, proxy_log = _start_proxy(
            tmp_path, "proxy-post", live_sample, port, "--burst-hold", "1.0"
        )
        url = f"http://127.0.0.1:{port}/stream.flv"
        live_time = int(time.time()) - 60
        _write_state(state, {room_id: _room(True, live_time, [url])})
        pythonpath = os.pathsep.join(
            p for p in (str(LIVE_SITE), str(ROOT), os.environ.get("PYTHONPATH", ""))
            if p
        )
        env = {
            "PYTHONPATH": pythonpath,
            "BILIREC_E2E_POST_MOCK": "1",
            "BILIREC_E2E_POST_JOURNAL": str(journal),
            "BILIREC_E2E_POST_STATE": str(backend_state),
            "BILIREC_E2E_FEISHU_OUT": str(feishu_out),
            "BILIREC_E2E_FEISHU_URL": FEISHU_URL,
            "BILIREC_E2E_ROOM_TITLE": "E2E测试直播间",
            "BILIREC_E2E_NOTE_PUB_STATUS": "4",
            "BILIREC_E2E_NOTE_PUB_REASON": "内容不符合社区规范，审核不予通过",
            "BILIREC_E2E_CHUNK_SIZE": str(POST_CHUNK_SIZE),
        }
        daemon, daemon_log = _start_daemon(
            tmp_path, state, config, "daemon.log", env_extra=env
        )
        part = _wait_part(records, remark, room_id, timeout=20)
        _wait_until(
            lambda: (_media_duration(part) or 0) >= 5.0,
            20,
            "开播后没有录到后处理需要的 5 秒",
        )

        _write_state(state, {room_id: _room(False)})
        _stop(proxy, timeout=5)
        proxy = None
        final = _wait_new_final(records, remark, room_id, set(), timeout=25)

        fail_stages = {
            "transcribe_failed", "analyze_failed", "upload_failed", "video_rejected",
            "note_failed", "note_pending", "publish_failed", "failed",
        }
        deadline = time.monotonic() + 45
        meta = {}
        while time.monotonic() < deadline:
            try:
                meta = _meta(final)
            except (OSError, ValueError):
                meta = {}
            if meta.get("stage") == "note_fallback_published" or meta.get("stage") in fail_stages:
                break
            time.sleep(0.1)
        assert meta.get("stage") == "note_fallback_published", (
            meta.get("stage"),
            meta,
            _read(daemon_log)[-4000:],
        )
        _wait_log(daemon_log, "publish: 完成", timeout=10)
        _stop(daemon, timeout=20, expect_zero=True)
        daemon = None

        assert not _parts(records, remark, room_id)
        assert not list(records.glob("*.broken"))
        assert _finals(records, remark, room_id) == [final]
        facts = _decode_facts(final)
        assert facts["video_span"] > 4.0, facts
        assert facts["audio_span"] > 4.0, facts

        assert meta.get("native") is True
        assert str(meta.get("room")) == room_id and meta.get("remark") == remark
        assert not meta.get("fatal_reason"), meta.get("fatal_reason")
        assert meta.get("analysis_stage") == "analyzed", meta.get("analysis_stage")
        assert meta.get("public_flipped") is True
        assert meta.get("is_only_self") is False
        assert meta.get("season_id") == POST_SEASON_ID
        assert meta.get("toc_rpid")
        assert meta.get("note_id")
        assert meta.get("note_pub_status") == 4
        assert "审核不予通过" in str(meta.get("note_pub_reason") or "")
        assert meta.get("note_fallback_url") == FEISHU_URL
        assert meta.get("note_fallback_comment_rpid")
        assert meta.get("subtitle_submitted") is True
        assert meta.get("completed_notified") is True
        assert str(meta.get("bvid") or "").startswith("BV")
        assert isinstance(meta.get("avid"), int) and meta.get("avid") > 0
        assert meta.get("duration_sec", 0) > 4.0, meta.get("duration_sec")
        assert meta.get("room_title") == "E2E测试直播间"
        assert meta.get("upload_deduped") is False
        assert meta.get("url") == f"https://live.bilibili.com/{room_id}"

        srt = final.with_name(final.name + ".srt")
        manifest_path = srt.with_name(srt.name + ".manifest.json")
        analysis_md = final.with_name(final.name + ".analysis.md")
        toc = final.with_name(final.name + ".toc.txt")
        cover = final.with_name(final.name + ".cover.jpg")
        for artifact in (srt, manifest_path, analysis_md, toc, cover):
            assert artifact.is_file(), f"缺少后处理产物 {artifact.name}"
        from bilirec.post.srt_utils import parse_srt

        entries = parse_srt(srt)
        assert len(entries) >= 2, f"字幕条目过少：{len(entries)}"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest.get("entries") == len(entries)
        assert manifest.get("last_end", 0) > 4.0, manifest
        md_text = analysis_md.read_text(encoding="utf-8")
        assert "## 本期核心判断" in md_text
        assert md_text.count("## ") >= 2, "分析稿没有话题段"
        toc_lines = [line for line in toc.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(toc_lines) >= 1, "toc.txt 为空"
        assert cover.stat().st_size > 1000, "封面图是空文件"
        assert feishu_out.is_file(), "飞书假脚本没有收到 markdown"
        received = feishu_out.read_text(encoding="utf-8")
        assert "本期核心判断" in received and "## " in received

        records_journal = _journal(journal)
        assert records_journal, "后处理外部调用 journal 为空"
        assert not [
            r for r in records_journal if r.get("op") in ("unhandled", "error")
        ], [r for r in records_journal if r.get("op") in ("unhandled", "error")]
        ops = [r.get("op") for r in records_journal]
        for required in (
            "live_status", "cover_up", "preupload", "upos_init", "upos_put",
            "upos_complete", "web_add", "archives_list", "archive_view",
            "video_edit", "seasons_list", "season_episode_add", "reply_add",
            "reply_top", "note_add", "note_info", "subtitle_save",
            "asr", "pi", "feishu_publish",
        ):
            assert required in ops, f"journal 缺少 {required}；实际 {sorted(set(ops))}"
        expected_chunks = math.ceil(meta["bytes"] / POST_CHUNK_SIZE)
        puts = [r for r in records_journal if r.get("op") == "upos_put"]
        assert len(puts) == expected_chunks >= 3, (
            f"分片 {POST_CHUNK_SIZE} 字节下应当出现 {expected_chunks} 个 upos_put，"
            f"实际 {len(puts)}"
        )
        assert all(r.get("ok") and r.get("request", {}).get("auth_ok") for r in puts)
        assert sum(r["request"]["size"] for r in puts) == meta["bytes"]
        assert sorted(r["request"]["chunk_index"] for r in puts) == list(
            range(expected_chunks)
        )
        edit = next(r for r in records_journal if r.get("op") == "video_edit")
        assert edit["request"]["is_only_self"] == 0, "翻公开请求没有带 is_only_self=0"
        assert edit["request"]["bvid"] == meta["bvid"]
        add = next(r for r in records_journal if r.get("op") == "web_add")
        assert add["request"]["is_only_self"] == 1, "建稿应默认仅自己可见"
        assert "E2E测试直播间" in add["request"]["title"]
        note = next(r for r in records_journal if r.get("op") == "note_add")
        assert "本期核心判断" in note["request"]["content_excerpt"]
        replies = [r for r in records_journal if r.get("op") == "reply_add"]
        assert len(replies) == 2, f"应只有目录评论和飞书链接评论，实际 {len(replies)}"
        assert any("00:00" in r["request"]["message"] for r in replies)
        assert any(FEISHU_URL in r["request"]["message"] for r in replies)
        top = next(r for r in records_journal if r.get("op") == "reply_top")
        assert top["request"]["rpid"] == meta["toc_rpid"]
        subtitle = next(r for r in records_journal if r.get("op") == "subtitle_save")
        assert subtitle["request"]["cue_count"] == len(entries)
        assert subtitle["request"]["submit"] == "true"
        assert abs(subtitle["request"]["archive_duration"] - meta["duration_sec"]) < 0.5
        fake_counts = {
            (r.get("source"), r.get("op"))
            for r in records_journal
            if r.get("source") in ("fake_asr", "fake_pi", "fake_feishu")
        }
        assert fake_counts == {
            ("fake_asr", "asr"), ("fake_pi", "pi"), ("fake_feishu", "feishu_publish")
        }, fake_counts
    finally:
        for proc in (daemon, proxy):
            if proc is not None and proc.poll() is None:
                _stop(proc, timeout=10)
        _cleanup(daemon, proxy)
