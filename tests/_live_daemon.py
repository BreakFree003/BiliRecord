#!/usr/bin/env python3
"""测试用真 daemon 入口：B 站状态来自 --state JSON，配置/锁/信号/录制链路全走真实实现。

    .venv/bin/python tests/_live_daemon.py --state state.json --config cfg.toml --port 19170

state 结构：{"api_error_until": epoch 可选, "rooms": {"<room_id>": {"live": bool,
"live_time": int, "candidates": [url...], "flv": bool 可选}}}。离线时候选为空，
api_error_until 未到前该房间（或全局）的读接口抛 RuntimeError。
"""

import argparse
import json
import sys
import threading
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bilirec import __main__ as bilirec_main  # noqa: E402
from bilirec import bili, daemon  # noqa: E402

_SESSION = object()
_STATE = None


class _StateFile:
    """每次查询重读文件：测试在 daemon 运行期间改 state 就能切换在播/离线。"""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._last = self._read(required=True)

    def _read(self, required=False):
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as e:
            if required:
                raise SystemExit(f"读 state 失败: {self.path}: {e}") from e
            return None
        rooms = data.get("rooms", {}) if isinstance(data, dict) else None
        if not isinstance(rooms, dict) or any(
                not isinstance(item, dict) for item in rooms.values()):
            if required:
                raise SystemExit(f"state 顶层应为对象且 rooms 的值为对象: {self.path}")
            return None
        return data

    def current(self):
        with self._lock:
            data = self._read()
            if data is not None:
                self._last = data
            return self._last


def _api_error_until(room_state, state):
    raw = room_state.get("api_error_until", state.get("api_error_until"))
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _room_state(room_id):
    state = _STATE.current()
    room_state = state.get("rooms", {}).get(str(room_id), {})
    until = _api_error_until(room_state, state)
    if until is not None and time.time() < until:
        raise RuntimeError(f"模拟 B 站接口错误（room {room_id}）")
    return room_state


def _live_time(room_state):
    raw = room_state.get("live_time")
    if isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def shared_session(cookies_path=None, sessdata=None, *, room_id):
    return _SESSION


def live_state(session, short_id, timeout=10):
    room_state = _room_state(short_id)
    return {"live": bool(room_state.get("live")),
            "live_time": _live_time(room_state)}


def live_status(session, short_id, timeout=10):
    return live_state(session, short_id, timeout=timeout)["live"]


def flv_available(session, room_id, qns=None, timeout=3.0):
    room_state = _room_state(room_id)
    if "flv" in room_state:
        return bool(room_state["flv"])
    return bool(room_state.get("live"))


def play_url_candidates(session, room_id, qn=10000, fresh=False, timeout=10):
    room_state = _room_state(room_id)
    if not room_state.get("live"):
        return []
    rows = []
    for url in room_state.get("candidates") or []:
        rows.append({"url": str(url),
                     "host": urllib.parse.urlparse(str(url)).netloc,
                     "expires": 0,
                     "qn": qn})
    return rows


def room(session, short_id, timeout=10):
    room_state = _room_state(short_id)
    return {"room_id": int(short_id),
            "live": bool(room_state.get("live")),
            "title": "",
            "anchor": str(short_id)}


def _install(state):
    global _STATE
    _STATE = state
    bili.shared_session = shared_session
    bili.live_state = live_state
    bili.live_status = live_status
    bili.flv_available = flv_available
    bili.play_url_candidates = play_url_candidates
    bili.room = room
    daemon.OFFLINE_RETRY_SECONDS = 1.0
    daemon.POST_RELIVE_RETRY_SECONDS = 1.0
    daemon.LIVE_CACHE_SECONDS = 0.5


def main():
    parser = argparse.ArgumentParser(description="用 state JSON 代替 B 站接口的真 daemon 入口")
    parser.add_argument("--state", required=True, help="模拟 B 站状态的 JSON 文件")
    parser.add_argument("--config", required=True, help="传给 bilirec 的 TOML 配置")
    parser.add_argument("--port", type=int, required=True, help="传给 bilirec 的预览端口")
    args = parser.parse_args()
    _install(_StateFile(args.state))
    sys.argv = ["bilirec", "--config", args.config, "--port", str(args.port),
                "--no-notify"]
    raise SystemExit(bilirec_main.main())


if __name__ == "__main__":
    main()
