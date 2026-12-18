"""fault_proxy 故障注入：突发攒包、FIN/RST 掐断、403/503 拒绝窗口与多断点。"""

import errno
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "fault_proxy.py"


def _tag(kind, ts, payload):
    return (
        bytes([kind])
        + len(payload).to_bytes(3, "big")
        + (ts & 0xFFFFFF).to_bytes(3, "big")
        + bytes([(ts >> 24) & 0xFF])
        + b"\x00\x00\x00"
        + payload
        + b"\x00\x00\x00\x00"
    )


def _video_tag(ts):
    return _tag(9, ts, b"\x17\x01" + b"\x00" * 20)


def _flv(times_ms):
    out = [b"FLV\x01\x01\x00\x00\x00\x09\x00\x00\x00\x00"]
    out.append(_tag(9, 0, b"\x17\x00\x00\x00\x00\x00\x00\x00"))
    for ts in times_ms:
        out.append(_video_tag(ts))
    return b"".join(out)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_proxy(tmp_path, payload, *args):
    sample = tmp_path / "sample.flv"
    sample.write_bytes(payload)
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(TOOL), "--file", str(sample), "--port", str(port),
         "--live-edge", *args],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"fault_proxy 提前退出 rc={proc.returncode}")
        try:
            socket.create_connection(("127.0.0.1", port), 0.1).close()
            return proc, port
        except OSError:
            time.sleep(0.03)
    proc.kill()
    raise AssertionError("等不到 fault_proxy 端口")


def _read_stream_outcome(port):
    """返回 ([(相对首字节到达的秒数, 本次收到的字节)], 捕获到的 ConnectionResetError)。"""
    chunks = []
    with socket.create_connection(("127.0.0.1", port), timeout=8.0) as sock:
        sock.settimeout(8.0)
        sock.sendall(
            b"GET /stream.flv HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Connection: close\r\n\r\n")
        t0 = None
        try:
            while True:
                data = sock.recv(65536)
                if not data:
                    return chunks, None
                now = time.monotonic()
                if t0 is None:
                    t0 = now
                chunks.append((now - t0, data))
        except ConnectionResetError as exc:
            return chunks, exc


def _read_stream(port):
    """返回 [(相对首字节到达的秒数, 本次收到的字节)]；被 RST 会直接抛出。"""
    chunks, reset = _read_stream_outcome(port)
    if reset is not None:
        raise reset
    return chunks


def _http_status(port):
    with socket.create_connection(("127.0.0.1", port), timeout=8.0) as sock:
        sock.settimeout(8.0)
        sock.sendall(
            b"GET /stream.flv HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Connection: close\r\n\r\n")
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
    status_line = data.split(b"\r\n", 1)[0]
    assert status_line.startswith(b"HTTP/"), f"没有收到 HTTP 响应：{data!r}"
    return int(status_line.split()[1])


def _stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _body_chunks(chunks):
    """去掉 HTTP 响应头，只留 FLV 体，保持每块到达时间。"""
    body = []
    header = b""
    done = False
    for t, data in chunks:
        if done:
            body.append((t, data))
            continue
        header += data
        if b"\r\n\r\n" in header:
            _head, _sep, rest = header.partition(b"\r\n\r\n")
            done = True
            if rest:
                body.append((t, rest))
    return body


def test_live_edge_burst_hold_emits_timed_bursts_with_gaps(tmp_path):
    # 1.2 秒一桶：0/400/800ms 一桶，1200/1600/2000ms 一桶，2400/2800/3200ms 一桶。
    payload = _flv([0, 400, 800, 1200, 1600, 2000, 2400, 2800, 3200])
    proc, port = _start_proxy(
        tmp_path, payload, "--burst-hold", "1.2", "--cut-every", "9999")
    try:
        chunks = _read_stream(port)
    finally:
        _stop(proc)

    body = _body_chunks(chunks)
    assert b"".join(data for _, data in body) == payload
    # TCP 可能把同一桶拆成多次 recv，也可能把前缀和首桶分开；按 0.5 秒合并同一桶。
    arrivals = []
    for t, _data in body:
        if not arrivals or t - arrivals[-1] >= 0.5:
            arrivals.append(t)
    assert len(arrivals) >= 3, f"应该分 3 桶突发到达，实际 {arrivals}"
    gaps = [b - a for a, b in zip(arrivals, arrivals[1:], strict=False)]
    assert min(gaps) >= 0.8, f"桶间应有接近 1.2s 的空档，实际 {gaps}"
    assert arrivals[-1] >= 2.5, f"三桶应在约 3.6s 内发完，实际最后到达 {arrivals[-1]:.2f}s"


def test_live_edge_cut_closes_with_fin_not_rst(tmp_path):
    payload = _flv([0, 300, 600, 900, 1200, 1500, 1800, 2100])
    proc, port = _start_proxy(
        tmp_path, payload, "--cut-at", "1.05", "--cut-every", "9999")
    try:
        chunks = _read_stream(port)
    finally:
        _stop(proc)

    body = _body_chunks(chunks)
    got = b"".join(data for _, data in body)
    assert 36 < len(got) < len(payload), f"应在第 1.2s 前后被掐断，收到 {len(got)} 字节"
    assert body[-1][0] < 3.0, f"掐断后应立即 EOF，实际 {body[-1][0]:.2f}s"


@pytest.mark.parametrize(
    ("extra_args", "expected"),
    [
        ((), 503),
        (("--reject-status", "403"), 403),
    ],
)
def test_reject_window_returns_configured_status(tmp_path, extra_args, expected):
    proc, port = _start_proxy(
        tmp_path, _flv([0, 300, 600]), "--reject-at", "0.000001",
        "--reject-for", "30", "--cut-every", "9999", *extra_args)
    try:
        status = _http_status(port)
    finally:
        _stop(proc)
    assert status == expected


def test_live_edge_cut_rst_resets_connection_instead_of_fin(tmp_path):
    payload = _flv([0, 300, 600, 900, 1200, 1500, 1800, 2100])
    proc, port = _start_proxy(
        tmp_path, payload, "--cut-at", "1.05", "--cut-rst", "--cut-every", "9999")
    try:
        chunks, reset = _read_stream_outcome(port)
    finally:
        _stop(proc)

    assert reset is not None, "默认掐断走 FIN；--cut-rst 应让客户端读到 RST 而不是干净 EOF"
    assert reset.errno in (errno.ECONNRESET, errno.ECONNABORTED), reset
    body = b"".join(data for _, data in _body_chunks(chunks))
    assert body.startswith(b"FLV"), f"RST 前客户端应已收到流，实际 {len(body)} 字节"
    assert len(body) < len(payload), f"应在第 1.2s 前后被 RST 掐断，收到 {len(body)} 字节"


def test_live_edge_multiple_cut_at_fires_each_boundary_once(tmp_path):
    payload = _flv([0, 500, 1000, 1500, 2000, 2500, 3000, 3500, 4000])
    proc, port = _start_proxy(
        tmp_path, payload, "--cut-at", "1.1", "--cut-at", "2.6",
        "--cut-every", "0", "--outage", "0")
    try:
        streams = [_read_stream_outcome(port) for _ in range(3)]
    finally:
        _stop(proc)

    bodies = [b"".join(data for _, data in _body_chunks(chunks))
              for chunks, _reset in streams]
    assert [reset for _chunks, reset in streams] == [None, None, None]
    first, second, third = bodies
    assert first.startswith(b"FLV") and _video_tag(1500) not in first, (
        f"第一个断点应在 1.1s 触发，实际收到 {len(first)} 字节")
    assert second.startswith(b"FLV") and _video_tag(3000) not in second, (
        f"第二个断点应在 2.6s 触发，实际收到 {len(second)} 字节")
    assert third.startswith(b"FLV") and _video_tag(4000) in third, (
        f"第三个连接不该再被掐断，实际收到 {len(third)} 字节")
