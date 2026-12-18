"""pi_agent 封装单元测试：命令构造、NDJSON 事件流解析、重试链、会话文件不清理。

重试策略：单一模型失败（任何错误）→ 全新会话重跑 1 次 → 返回 success=False
（2026-08-24 用户裁定不做错误类型枚举；2026-11-06 用户裁定删除兜底模型，不再切模型重跑）。
所有 subprocess 调用 mock（录制真实事件流回放）。
"""

import json
from pathlib import Path
from unittest.mock import patch

from bilirec.post.pi_agent import (
    _parse_ndjson_events,
    run_pi_task,
)

CONFIG = {
    "pi_bin": "pi",
    "pi_provider": "codebuddy",
    "pi_model": "deepseek-v4.1-flash",
    "pi_thinking": "high",
    "pi_timeout": 1800,
    "pi_retries": 1,
    "pi_session_dir": "",
    "pi_search": True,
}


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _agent_end_stream(text="完成", usage=None, stop="stop"):
    """构造一条 agent_end 事件流（对齐 pi --mode json 真实格式）。"""
    msg = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "usage": usage
        or {
            "input": 100,
            "output": 50,
            "cacheRead": 0,
            "totalTokens": 150,
            "cost": {"total": 0.001},
        },
        "stopReason": stop,
    }
    return (
        '{"type":"session","version":3}\n'
        '{"type":"message_start","message":{"role":"user","content":[]}}\n'
        f'{{"type":"agent_end","messages":[{json.dumps(msg, ensure_ascii=False)}],'
        ' "willRetry":false}\n'
    )


def _run_kwargs():
    """捕获 subprocess.run 的调用参数。"""
    holder = {}

    def fake_run(cmd, **kw):
        holder["cmd"] = cmd
        holder["kw"] = kw
        return _Proc()

    return fake_run, holder


def _error_stream(error_msg):
    """构造 agent_end + message(errorMessage) 事件流（对齐 pi 真实 503 场景：
    agent_end.messages 含 stopReason=error，errorMessage 挂在 message 事件内）。"""
    msg = {
        "role": "assistant",
        "content": [],
        "usage": {
            "input": 0,
            "output": 0,
            "cacheRead": 0,
            "cost": {"total": 0.0},
        },
        "stopReason": "error",
    }
    err_msg = json.dumps(
        {"role": "assistant", "content": [], "errorMessage": error_msg},
        ensure_ascii=False,
    )
    return (
        '{"type":"session","version":3}\n'
        '{"type":"message_start","message":{"role":"user","content":[]}}\n'
        f'{{"type":"message","message":{err_msg}}}\n'
        f'{{"type":"agent_end","messages":[{json.dumps(msg, ensure_ascii=False)}],'
        ' "willRetry":false}\n'
    )


def test_build_command_has_all_params():
    fake_run, holder = _run_kwargs()

    def fake_success(cmd, **kw):
        fake_run(cmd, **kw)
        return _Proc(stdout=_agent_end_stream("好"))

    with patch("bilirec.post.pi_agent.subprocess.run", side_effect=fake_success):
        run_pi_task(
            CONFIG,
            task_message="任务：分析字幕",
            session_id="bilibili",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            session_dir="/tmp/sessions",
            retries=0,
        )
    cmd = holder["cmd"]
    assert cmd[0] == CONFIG["pi_bin"], "pi 应直接启动，不套 sandbox 包装"
    assert "--session" not in cmd and "--continue" not in cmd, "只做全新分析，不再续跑"
    for flag in (
        "--print",
        "--mode",
        "json",
        "--provider",
        CONFIG["pi_provider"],
        "--model",
        CONFIG["pi_model"],
        "--thinking",
        "high",
        "--system-prompt",
        "--append-system-prompt",
        "--session-id",
        "bilibili",
        "--session-dir",
    ):
        assert flag in cmd, f"缺少参数 {flag}"
    assert cmd[cmd.index("--session-dir") + 1] == "/tmp/sessions"
    idx = cmd.index("--system-prompt")
    role_text = cmd[idx + 1]
    assert role_text == "你是直播录像内容分析专员。", "--system-prompt 应只传一句话角色"
    # 2026-08-20 起显式隔离：防扩展自动发现污染，必须白名单锁定工具；
    # 2026-11-15 起 pi_search 默认开，白名单追加两个搜索工具。
    for flag in ("--no-extensions", "--no-skills", "--no-prompt-templates", "--tools"):
        assert flag in cmd, f"缺少隔离参数 {flag}"
    idx_tools = cmd.index("--tools")
    assert cmd[idx_tools + 1] == "read,bash,edit,write,web_search_exa,web_fetch_exa", (
        "pi_search 开启时白名单 = 4 本地工具 + 2 搜索工具（保留 bash 供自检）"
    )
    exts = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--extension"]
    assert exts == ["npm:pi-exa"], f"pi_search 开启时应显式挂 pi-exa: {exts}"
    assert "--no-context-files" in cmd, "应屏蔽 AGENTS.md 上下文"
    idx2 = cmd.index("--append-system-prompt")
    rules_text = Path(cmd[idx2 + 1]).read_text(encoding="utf-8")
    assert "20000" in rules_text, "检查标准应含详细文档 20000 字限制"
    assert "1000 字" in rules_text, "检查标准应含目录评论 1000 字限制"
    assert any(f.endswith("analysis_rules.md") for f in cmd), "规则文件应经 --append 传入"
    assert "任务：分析字幕" in cmd
    assert holder["kw"]["cwd"] == "/tmp"
    assert holder["kw"]["timeout"] == 1800


def test_build_command_mounts_configured_extension():
    """pi_extension → 显式 --extension：--no-extensions 屏蔽扩展发现，但显式
    挂载仍生效，这是 clinepass 这类扩展注册 provider 的唯一可用路径
    （2026-10-21 实测：不挂载直接 Unknown provider）。"""
    fake_run, holder = _run_kwargs()

    def fake_success(cmd, **kw):
        fake_run(cmd, **kw)
        return _Proc(stdout=_agent_end_stream("好"))

    cfg = dict(CONFIG)
    cfg["pi_extension"] = "/path/one.ts, /path/two"
    with patch("bilirec.post.pi_agent.subprocess.run", side_effect=fake_success):
        run_pi_task(
            cfg,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            retries=0,
        )
    cmd = holder["cmd"]
    exts = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--extension"]
    assert exts == ["/path/one.ts", "/path/two", "npm:pi-exa"], (
        f"应逐个挂载配置的扩展 + 搜索扩展: {exts}"
    )
    assert "--no-extensions" in cmd, "显式挂载不得变成放开扩展发现"


def test_build_command_search_off_restores_isolation():
    """pi_search=false → 不挂 pi-exa、白名单回到 4 个本地工具。"""
    fake_run, holder = _run_kwargs()

    def fake_success(cmd, **kw):
        fake_run(cmd, **kw)
        return _Proc(stdout=_agent_end_stream("好"))

    cfg = dict(CONFIG)
    cfg["pi_search"] = False
    with patch("bilirec.post.pi_agent.subprocess.run", side_effect=fake_success):
        run_pi_task(
            cfg,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            retries=0,
        )
    cmd = holder["cmd"]
    assert "--extension" not in cmd
    idx_tools = cmd.index("--tools")
    assert cmd[idx_tools + 1] == "read,bash,edit,write"


def test_build_command_thinking_empty_omits_flag():
    """pi_thinking 为空 → 不传 --thinking（pi 用默认推理强度）。"""
    fake_run, holder = _run_kwargs()

    def fake_success(cmd, **kw):
        fake_run(cmd, **kw)
        return _Proc(stdout=_agent_end_stream("好"))

    cfg = dict(CONFIG)
    cfg["pi_thinking"] = ""
    with patch("bilirec.post.pi_agent.subprocess.run", side_effect=fake_success):
        run_pi_task(
            cfg,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            retries=0,
        )
    cmd = holder["cmd"]
    assert "--thinking" not in cmd, "pi_thinking 为空不应传 --thinking"


def test_parse_ndjson_events_extracts_final_message():
    stream = _agent_end_stream(text="结果文本")
    msg, total = _parse_ndjson_events(stream)
    assert msg["role"] == "assistant"
    assert msg["content"][0]["text"] == "结果文本"
    assert total["input"] == 100  # 单条消息 usage


def test_parse_ndjson_events_no_agent_end_returns_none():
    msg, total = _parse_ndjson_events('{"type":"session"}\n')
    assert msg is None
    assert total == {}


def test_parse_ndjson_events_sums_all_assistant_usage():
    """agent loop 多次请求：累计所有 assistant 消息 usage（2026-08-19 用户发现
    只报最后一次会低估约 50 倍）。"""
    msg = {
        "role": "assistant",
        "content": [{"type": "text", "text": "最终"}],
        "usage": {
            "input": 100,
            "output": 50,
            "cacheRead": 1000,
            "cost": {"total": 0.002},
        },
        "stopReason": "stop",
    }
    extra = {
        "role": "assistant",
        "content": [{"type": "text", "text": "中间"}],
        "usage": {
            "input": 80,
            "output": 20,
            "cacheRead": 0,
            "cost": {"total": 0.0005},
        },
    }
    stream = (
        '{"type":"agent_end","messages":['
        + json.dumps(extra)
        + ","
        + json.dumps(msg)
        + '],"willRetry":false}\n'
    )
    _, total = _parse_ndjson_events(stream)
    assert total["input"] == 180
    assert total["output"] == 70
    assert total["cacheRead"] == 1000
    assert total["cost"]["total"] == 0.0025


def test_success_returns_text_usage_stop():
    fake_run, _ = _run_kwargs()
    with patch(
        "bilirec.post.pi_agent.subprocess.run",
        side_effect=lambda cmd, **kw: _Proc(stdout=_agent_end_stream("好")),
    ):
        result = run_pi_task(
            CONFIG,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            retries=0,
        )
    assert result.success
    assert result.text == "好"
    assert result.stop_reason == "stop"
    assert result.usage["input"] == 100


def test_stop_reason_length_is_failure():
    with patch(
        "bilirec.post.pi_agent.subprocess.run",
        side_effect=lambda cmd, **kw: _Proc(stdout=_agent_end_stream("截断", stop="length")),
    ):
        result = run_pi_task(
            CONFIG,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            retries=0,
        )
    assert not result.success
    assert "length" in result.error


def test_nonzero_exit_is_failure():
    with patch(
        "bilirec.post.pi_agent.subprocess.run",
        side_effect=lambda cmd, **kw: _Proc(returncode=1, stderr="boom"),
    ):
        result = run_pi_task(
            CONFIG,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            retries=0,
        )
    assert not result.success
    assert "boom" in result.error


def test_timeout_is_failure():
    import subprocess

    def boom(*a, **kw):
        raise subprocess.TimeoutExpired("pi", 10)

    with patch("bilirec.post.pi_agent.subprocess.run", side_effect=boom):
        result = run_pi_task(
            CONFIG,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            retries=0,
            timeout=10,
        )
    assert not result.success
    assert "超时" in result.error


def test_no_agent_end_is_failure():
    with patch(
        "bilirec.post.pi_agent.subprocess.run",
        side_effect=lambda cmd, **kw: _Proc(stdout='{"type":"session"}\n'),
    ):
        result = run_pi_task(
            CONFIG,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            retries=0,
        )
    assert not result.success
    assert "无 agent_end" in result.error


def test_validate_failure_triggers_fresh_retry():
    """产物校验不过 → 全新会话重跑 1 次（复用同一 session id，不续跑）。"""
    calls = []
    events = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        events.append(("run", len(calls)))
        if len(calls) == 1:
            return _Proc(stdout=_agent_end_stream("第一次"))
        return _Proc(stdout=_agent_end_stream("重跑成功"))

    results = [False, True]
    resets = []

    def validate():
        return results.pop(0), "产物缺失"

    def on_fresh_retry():
        resets.append(1)
        events.append(("reset", len(calls)))

    with patch("bilirec.post.pi_agent.subprocess.run", side_effect=fake_run):
        result = run_pi_task(
            CONFIG,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            validate=validate,
            on_fresh_retry=on_fresh_retry,
        )
    assert result.success
    assert len(calls) == 2, "首次失败后只重试一次"
    assert events == [("run", 1), ("reset", 1), ("run", 2)], (
        "全新重试前必须先调 on_fresh_retry 再启动 pi"
    )
    assert resets == [1], "全新重试前必须重置工作区"
    assert "--continue" not in calls[1] and "--session" not in calls[1], "不再续跑"
    sid2 = calls[1][calls[1].index("--session-id") + 1]
    assert sid2 == "s1", "全新重试复用同一 session id"
    # 2026-10-20：重试必须带上具体失败原因（旧文案只让模型"逐条核对"=盲改）
    assert "上次尝试未通过" in calls[1][-1]
    assert "产物缺失" in calls[1][-1]
    assert "全新会话" in calls[1][-1]
    assert calls[1][-1].startswith("t\n\n"), "重试仍带原始任务消息"


def test_all_retries_exhausted_returns_failure():
    calls = []
    resets = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _Proc(returncode=1, stderr="x")

    with patch("bilirec.post.pi_agent.subprocess.run", side_effect=fake_run):
        result = run_pi_task(
            CONFIG,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            on_fresh_retry=lambda: resets.append(1),
        )
    assert not result.success
    assert len(calls) == 2, "初始 1 次 + 全新重试 1 次"
    assert resets == [1], "重试耗尽前只重置一次工作区"
    assert all("--session-id" in c and "--continue" not in c for c in calls)


def test_retries_zero_runs_once():
    calls = []
    resets = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _Proc(returncode=1)

    with patch("bilirec.post.pi_agent.subprocess.run", side_effect=fake_run):
        result = run_pi_task(
            CONFIG,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            retries=0,
            on_fresh_retry=lambda: resets.append(1),
        )
    assert not result.success
    assert len(calls) == 1
    assert resets == [], "不重试就不清工作区"


def test_sessions_are_not_cleaned_up(tmp_path):
    """session_dir 只传给 pi；成功/失败都不删会话文件，也不收走目录。"""
    session_dir = tmp_path / ".pi-sessions"
    session_dir.mkdir()
    fresh = session_dir / "2026-12-16T00-00-00Z_s1.jsonl"
    stale = session_dir / "2026-01-01T00-00-00Z_old.jsonl"
    fresh.write_text("keep me", encoding="utf-8")
    stale.write_text("keep old", encoding="utf-8")

    def make_fake_run(outcome):
        def fake_run(cmd, **kw):
            if outcome == "failure":
                return _Proc(returncode=1, stderr="boom")
            return _Proc(stdout=_agent_end_stream("好"))

        return fake_run

    for outcome in ("success", "failure"):
        with patch(
            "bilirec.post.pi_agent.subprocess.run",
            side_effect=make_fake_run(outcome),
        ):
            result = run_pi_task(
                CONFIG,
                task_message="t",
                session_id="s1",
                rules_file="analysis_rules.md",
                cwd="/tmp",
                session_dir=str(session_dir),
            )
        assert result.success == (outcome == "success")
        assert fresh.exists() and fresh.read_text(encoding="utf-8") == "keep me", (
            f"{outcome} 后不得删除本场会话文件"
        )
        assert stale.exists(), f"{outcome} 后不得清理旧会话文件"
        assert session_dir.is_dir(), f"{outcome} 后不得收走 session 目录"


def test_stop_reason_error_is_failure_and_keeps_error():
    """stopReason=error（API 层失败，如 Muse 503）→ 判失败，且 error 保留
    真实 API 错误，不被"产物校验失败"覆盖（2026-08-20 修复）。"""
    err = (
        'OpenAI API error (503): {"type":"server_error",'
        '"message":"Upstream request failed: Endpoint is unavailable."}'
    )
    with patch(
        "bilirec.post.pi_agent.subprocess.run",
        side_effect=lambda cmd, **kw: _Proc(stdout=_error_stream(err)),
    ):
        result = run_pi_task(
            CONFIG,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
            retries=0,
        )
    assert not result.success
    assert "503" in result.error, f"应保留真实 API 错误: {result.error}"
    assert "Endpoint is unavailable" in result.error
    assert "产物校验失败" not in result.error, "API 失败不得被校验文案覆盖"


def test_failure_never_switches_model():
    """失败时不切模型：整条重试链（初始 + 全新重试）只用 config.pi_model
    （2026-11-06 用户裁定删除兜底模型——同 provider 的备用 id 在账户级故障下
    必然一起失败，跨 provider 又得换 provider）。"""
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _Proc(returncode=1, stderr="x")

    cfg = dict(CONFIG)
    with patch("bilirec.post.pi_agent.subprocess.run", side_effect=fake_run):
        result = run_pi_task(
            cfg,
            task_message="t",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd="/tmp",
        )
    assert not result.success
    assert len(calls) == 2, "初始 1 次 + 全新重试 1 次"
    assert all(c[c.index("--model") + 1] == cfg["pi_model"] for c in calls), "不得出现其它模型"
    assert all(c[c.index("--session-id") + 1] == "s1" for c in calls), "重试复用同一 session id"
    assert "回退" not in result.error, "已无兜底模型，错误里不得出现回退文案"


def test_parse_ndjson_counts_tool_calls():
    """2026-10-16：工具调用计数进 usage（模型用过哪些工具只在日志可查）。"""
    msg = {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "查完了"},
            {"type": "toolCall", "name": "bash", "args": {"command": "wc -l a.md"}},
            {"type": "toolCall", "name": "bash", "args": {"command": "wc -l b.md"}},
            {"type": "toolCall", "name": "write", "args": {}},
        ],
        "usage": {"input": 10, "output": 5, "cacheRead": 0},
        "stopReason": "stop",
    }
    stream = (
        '{"type":"session","version":3}\n'
        f'{{"type":"agent_end","messages":[{json.dumps(msg, ensure_ascii=False)}],'
        ' "willRetry":false}\n'
    )
    _, total = _parse_ndjson_events(stream)
    assert total["toolCalls"] == {"bash": 2, "write": 1}


def test_estimate_cost_cny_uses_deepseek_valley_prices():
    """花费按 DeepSeek 官方谷价算：¥0.02（缓存命中）/ ¥1（未命中）/ ¥4（输出）每百万。

    判别点：用峰价（翻倍）或继续读 pi 报的 `usage.cost`（codebuddy 恒 0）都会变。
    """
    from bilirec.post.pi_agent import estimate_cost_cny

    usage = {"input": 1_000_000, "cacheRead": 1_000_000, "output": 1_000_000}
    assert round(estimate_cost_cny(usage, "deepseek-v4.1-flash"), 6) == 5.02
    assert round(estimate_cost_cny(usage), 6) == 5.02, "不传 model 按 flash 价"


def test_estimate_cost_cny_unknown_model_falls_back_to_flash():
    """网关别名（未知 model id）按 flash 谷价估，不许直接报 0。"""
    from bilirec.post.pi_agent import estimate_cost_cny

    usage = {"input": 100_000, "cacheRead": 200_000, "output": 10_000}
    # 200000×0.02 + 100000×1 + 10000×4 = 144000，除以 1e6
    assert round(estimate_cost_cny(usage, "some-gateway-alias"), 6) == 0.144
    assert estimate_cost_cny({}, "deepseek-v4.1-flash") == 0.0



def test_run_pi_task_canceled_before_start_does_not_retry(monkeypatch):
    import threading

    from bilirec.post import pi_agent

    cancel = threading.Event()
    cancel.set()
    calls = []
    monkeypatch.setattr(pi_agent.subprocess, "run",
                        lambda *a, **k: calls.append(1))
    result = run_pi_task(
        CONFIG,
        task_message="任务",
        session_id="s1",
        rules_file="analysis_rules.md",
        cwd=".",
        cancel=cancel,
    )
    assert result.canceled is True and not result.success
    assert calls == []


def test_run_pi_task_cancel_kills_pi_process(tmp_path):
    import sys
    import threading
    import time

    script = tmp_path / "fake-pi"
    script.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n",
                      encoding="utf-8")
    script.chmod(0o755)
    config = dict(CONFIG, pi_bin=str(script), pi_session_dir=str(tmp_path))
    cancel = threading.Event()
    timer = threading.Timer(0.2, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        result = run_pi_task(
            config,
            task_message="任务",
            session_id="s1",
            rules_file="analysis_rules.md",
            cwd=str(tmp_path),
            cancel=cancel,
        )
    finally:
        timer.cancel()
    assert result.canceled is True
    assert time.monotonic() - started < 3.0
