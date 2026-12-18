"""预览服务：监听地址可以指到内网，页面和 /status 走同一个端口。"""

import json
import socket
import urllib.request

import pytest

from bilirec.flvserver import FLVServer, FLVSource


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.mark.parametrize(
    ("host", "expected"),
    [(None, "127.0.0.1"), ("0.0.0.0", "0.0.0.0")],
    ids=["default-loopback", "explicit-all-interfaces"],
)
def test_server_binds_host_and_serves_page(host, expected):
    """默认只绑 127.0.0.1；显式 0.0.0.0 时内网能连，本机也能打开同一页。"""
    port = free_port()
    kwargs = {} if host is None else {"host": host}
    server = FLVServer(FLVSource(), port, room=10001, **kwargs)
    server.start()
    try:
        assert server._httpd.server_address[0] == expected
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
            html = resp.read().decode()
        assert "10001" in html
        assert "flv.min.js" in html
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=5) as resp:
            info = json.load(resp)
        assert info["clients"] == 0 and info["bytes"] == 0
    finally:
        server.stop()
