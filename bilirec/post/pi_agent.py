"""pi agent 调用封装（LLM 分析链路）。

用 pi CLI 非交互模式（--print --mode json）执行分析任务：
- 命令构造：模型/思考强度/显式隔离（--no-extensions/--no-skills/
  --no-prompt-templates + --tools 白名单 + 显式 -e 扩展）/系统提示词文件/会话参数
- NDJSON 事件流解析：agent_end 取最终消息 text、usage、stopReason
- 重试策略：失败后不切换模型，换一个全新会话重跑 1 次，仍失败就返回失败
- 会话文件不自动清理；session_dir 仅作为 pi 的 --session-dir
"""

import json
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .proc import Canceled, run_capture

# 系统提示词拆分：--system-prompt 传角色与工作纪律（短文本），
# --append-system-prompt 传规则文件（bilirec/post/prompt_rules/*.md）。


@dataclass
class PiResult:
    success: bool
    text: str = ""
    usage: dict = field(default_factory=dict)
    stop_reason: str = ""
    duration_s: float = 0.0
    error: str = ""
    canceled: bool = False


# DeepSeek 官方价表（**谷价 / 空闲时段**），单位：元 / 百万 tokens。
# 2026-08-17 起峰谷定价；2026-09-10 起 Flash 谷价 = ¥0.02（缓存命中）/ ¥1（缓存未命中）
# / ¥4（输出），峰价翻倍（工作日 09:00-12:00、14:00-18:00，北京时间）。
# 本项目统一按谷价估：hook 在主播下播后跑，实际落在空闲时段；白天跑会低估一半，
# 看账单以 provider 后台为准。
# 不直接取 pi 报的 `usage.cost`：部分 provider 的价目表未填，pi 会恒报 0。
# 价目来源：https://api-docs.deepseek.com/quick_start/pricing
PRICE_CNY_PER_MTOK = {
    "deepseek-v4.1-flash": {"cache_hit": 0.02, "input": 1.0, "output": 4.0},
}
_FALLBACK_MODEL_PRICE = PRICE_CNY_PER_MTOK["deepseek-v4.1-flash"]


def estimate_cost_cny(usage, model=""):
    """按 DeepSeek 官方**谷价**估算一次任务花费（元）。

    `usage` 是 `_parse_ndjson_events` 累计出来的：`input` = 缓存未命中输入
    （pi 的 input 不含 cacheRead，两者相加才是总输入）、`cacheRead` = 缓存命中、
    `output` = 输出。未知 model（网关别名）按 flash 价算——宁可估错也不报 0。
    """
    price = PRICE_CNY_PER_MTOK.get(str(model or ""), _FALLBACK_MODEL_PRICE)
    cache_hit = float(usage.get("cacheRead") or 0)
    cache_miss = float(usage.get("input") or 0)
    output = float(usage.get("output") or 0)
    return (
        cache_hit * price["cache_hit"]
        + cache_miss * price["input"]
        + output * price["output"]
    ) / 1_000_000


def _rules_path(rules_file: str) -> Path:
    return Path(__file__).resolve().parent / "prompt_rules" / rules_file


ROLE_SYSTEM_PROMPT = "你是直播录像内容分析专员。"
# 其余规则（任务/契约/纪律/检查标准）都在规则文件（--append-system-prompt）


BASE_TOOLS = ("read", "bash", "edit", "write")
# 联网查证的搜索工具（pi-exa 扩展提供）：
# 直播讲的是当天/近期发生的事，单靠字幕无法判断人名、职位、事件时间线
# 与数字是否可信。
SEARCH_TOOLS = ("web_search_exa", "web_fetch_exa")
SEARCH_EXTENSION = "npm:pi-exa"


def _tools_arg(config):
    """工具白名单：固定 4 个本地工具；`pi_search` 开启时追加搜索工具。"""
    tools = list(BASE_TOOLS)
    if config.get("pi_search"):
        tools.extend(SEARCH_TOOLS)
    return ",".join(tools)


def _extension_args(config):
    """显式挂载扩展（逗号分隔可挂多个）。

    链路固定 `--no-extensions`（屏蔽扩展自动发现），但显式 `-e` 仍生效：
    只有通过扩展 `registerProvider` 注册的 provider 才需要在这里挂载；
    由 pi 配置直接声明的 provider 不需要扩展，`pi_extension` 留空即可。

    `pi_search` 开启时额外挂 pi-exa（搜索工具从它来）；它只提供工具，
    不注册 provider。pi-exa 缺失会让 pi 启动失败。
    """
    args = []
    seen = set()
    exts = [str(config.get("pi_extension") or "")]
    if config.get("pi_search"):
        exts.append(SEARCH_EXTENSION)
    for ext in exts:
        for item in ext.split(","):
            item = item.strip()
            # 去重：pi_extension 里已经写了 npm:pi-exa 时不要挂两遍
            if item and item not in seen:
                seen.add(item)
                args.extend(["--extension", item])
    return args


def _build_command(
    config,
    task_message,
    session_id,
    session_dir,
    rules_file,
):
    return [
        config["pi_bin"],
        "--print",
        "--mode",
        "json",
        "--provider",
        config["pi_provider"],
        "--model",
        config["pi_model"],
        *(["--thinking", config["pi_thinking"]] if config.get("pi_thinking") else []),
        "--no-context-files",
        "--no-extensions",
        *_extension_args(config),
        "--no-skills",
        "--no-prompt-templates",
        "--tools",
        _tools_arg(config),
        "--system-prompt",
        ROLE_SYSTEM_PROMPT,
        "--append-system-prompt",
        str(_rules_path(rules_file)),
        "--session-dir",
        str(session_dir),
        "--session-id",
        session_id,
        task_message,
    ]


def _parse_ndjson_events(stdout):
    """解析 NDJSON 事件流。

    pi 的 agent loop 会发起多次 API 请求（思考/工具调用/最终回复），
    opencode 后台按每次请求计费；agent_end.messages 里每条 assistant 消息
    各带一次 usage。返回 (最终消息, 累计 usage)——累计所有 assistant 消息的
    input/output/cacheRead/cost，才是本次任务的真实花费（2026-08-19 用户
    发现 pi 日志只报最后一次请求的 cost，低估约 50 倍）。
    """
    last_msgs = None
    last_error_message = None
    for line in stdout.strip().splitlines():
        if not line.strip():
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if evt.get("type") == "agent_end":
            last_msgs = evt.get("messages", [])
        elif evt.get("type") == "message":
            # 真实 API 错误在 message 事件内（agent_end.messages 可能不含
            # errorMessage，2026-08-20 实测 Muse 503 场景）；收集最近的
            # errorMessage 附加到返回消息，供 stopReason=error 时保留真实错误。
            inner = evt.get("message") or {}
            if inner.get("errorMessage"):
                last_error_message = inner.get("errorMessage")
    if not last_msgs:
        return None, {}
    total = {}
    for m in last_msgs:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        u = m.get("usage") or {}
        for k in ("input", "output", "cacheRead"):
            total[k] = total.get(k, 0) + u.get(k, 0)
        # 工具调用计数（2026-10-16）：模型在分析里用过哪些工具只在日志里看得见。
        for blk in m.get("content") or []:
            if isinstance(blk, dict) and blk.get("type") == "toolCall" and blk.get("name"):
                counts = total.setdefault("toolCalls", {})
                counts[blk["name"]] = counts.get(blk["name"], 0) + 1
        c = u.get("cost") or {}
        total["cost"] = total.get("cost", {})
        if isinstance(c, dict) and c.get("total"):
            total["cost"] = {
                "total": total["cost"].get("total", 0.0) + c["total"],
                "currency": c.get("currency", "USD"),
            }
        elif isinstance(c, (int, float)):
            total["cost"] = {"total": total["cost"].get("total", 0.0) + c}
    last = last_msgs[-1]
    if isinstance(last, dict) and not last.get("errorMessage") and last_error_message:
        last = dict(last)
        last["errorMessage"] = last_error_message
    return last, total


def _extract_text(message):
    parts = []
    for c in message.get("content", []):
        if isinstance(c, dict) and c.get("type") == "text":
            parts.append(c.get("text", ""))
    return "\n".join(parts).strip()


def _run_once(
    config,
    task_message,
    session_id,
    session_dir,
    rules_file,
    cwd,
    timeout,
    validate=None,
    cancel=None,
):
    t0 = time.time()
    cmd = _build_command(
        config,
        task_message,
        session_id,
        session_dir,
        rules_file,
    )
    if cancel is not None and cancel.is_set():
        return PiResult(False, error="已中止（复播）", duration_s=0.0, canceled=True)
    try:
        if cancel is None:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        else:
            proc = run_capture(cmd, timeout=timeout, cwd=cwd, cancel=cancel)
    except Canceled:
        return PiResult(
            False, error="已中止（复播）", duration_s=time.time() - t0, canceled=True
        )
    except subprocess.TimeoutExpired:
        return PiResult(False, error=f"pi 超时（>{timeout}s）", duration_s=time.time() - t0)
    except FileNotFoundError:
        return PiResult(
            False, error=f"pi 可执行文件不存在: {config['pi_bin']}", duration_s=time.time() - t0
        )

    elapsed = time.time() - t0
    if proc.returncode != 0:
        stderr_tail = (proc.stderr or "")[-500:]
        return PiResult(
            False, error=f"pi 退出码 {proc.returncode}: {stderr_tail}", duration_s=elapsed
        )

    msg, total_usage = _parse_ndjson_events(proc.stdout)
    if msg is None:
        return PiResult(False, error="pi 事件流无 agent_end", duration_s=elapsed)

    result = PiResult(
        success=True,
        text=_extract_text(msg),
        usage=total_usage or msg.get("usage", {}),
        stop_reason=msg.get("stopReason", "") or "",
        duration_s=elapsed,
    )
    if result.stop_reason == "length":
        result.success = False
        result.error = "输出达到 token 上限（stopReason=length）"
    elif result.stop_reason == "error":
        # API 层失败（如 503 服务端不可用）：保留真实错误，跳过产物校验
        # （无产物可校验，且校验文案会覆盖真实 API 错误导致兜底不触发，
        #  2026-08-20 修复）
        result.success = False
        result.error = str(msg.get("errorMessage") or "pi 返回 stopReason=error")
    if result.success and validate is not None:
        ok, err = validate()
        if not ok:
            result.success = False
            result.error = f"产物校验失败: {err}"
    if not result.success:
        print(f"  pi 失败: {result.error}", file=sys.stderr)
    _log_summary(config, result, session_id)
    return result


def _log_summary(config, result, session_id):
    usage = result.usage
    total_cost = estimate_cost_cny(usage, config.get("pi_model", ""))
    tools = usage.get("toolCalls") or {}
    tools_txt = (
        " 工具 " + " ".join(f"{name}×{n}" for name, n in sorted(tools.items())) if tools else ""
    )
    print(
        f"  pi [{session_id}] "
        f"耗时 {result.duration_s:.1f}s "
        f"input {usage.get('input', '?')} output {usage.get('output', '?')} "
        f"cacheRead {usage.get('cacheRead', '?')} cost ¥{total_cost:.4f} "
        f"model {config['pi_model']} stop {result.stop_reason or '?'}{tools_txt}",
        file=sys.stderr,
    )


def _run_with_retries(
    config,
    task_message,
    session_id,
    session_dir,
    rules_file,
    cwd,
    timeout,
    retries,
    validate,
    on_fresh_retry=None,
    cancel=None,
):
    """内层：固定模型，首次全新分析 + 至多一次全新重试，返回最终 PiResult。

    on_fresh_retry: 全新重试前调用（清工作区草稿等）。
    """
    result = _run_once(
        config,
        task_message,
        session_id,
        session_dir,
        rules_file,
        cwd,
        timeout,
        validate=validate,
        cancel=cancel,
    )
    if result.canceled or (cancel is not None and cancel.is_set()):
        return result
    if result.success or retries <= 0:
        return result
    # 2026-10-20：重试把上次失败原因带给模型（校验器已能定位到
    # 缺口/格式/字数），否则「逐条核对」等于盲改。
    reason = (result.error or "").strip()
    hint = f"上次尝试未通过：{reason[:800]}\n" if reason else ""
    # 全新会话 = 从零重跑：残留的 plan/parts 会误导模型拼接旧稿，
    # 由调用方提供的回调先清掉（不能只靠提示词）。
    if on_fresh_retry is not None:
        on_fresh_retry()
    fresh = task_message + (
        f"\n\n{hint}这是全新会话：工作区草稿已重置，请从零生成，"
        "不要复用旧的 plan/parts 内容。"
    )
    return _run_once(
        config,
        fresh,
        session_id,
        session_dir,
        rules_file,
        cwd,
        timeout,
        validate=validate,
    )


def run_pi_task(
    config,
    *,
    task_message,
    session_id,
    rules_file,
    cwd,
    session_dir=None,
    retries=None,
    timeout=None,
    validate=None,
    on_fresh_retry=None,
    cancel=None,
):
    """执行一次 pi 分析任务：单一模型，首次全新分析 + 至多一次全新重试。

    失败（任何错误：非 0 退出/超时/无 agent_end/stopReason=length/
    stopReason=error/validate 不过等，不做错误类型判定）→ 全新会话重跑 1 次；
    仍失败返回 success=False（由调用方通知 + 挂起）。**不切模型重跑**
    （2026-11-06 用户裁定删除兜底模型：同 provider 的备用 id 在账户级故障下
    必然一起失败，跨 provider 又得换 provider，收益不抵复杂度）。
    validate: 可选回调，产物文件校验，返回 (ok: bool, error: str)；不通过视为失败。
    on_fresh_retry: 可选回调，全新会话重跑前调用（清工作区草稿）。
    """
    retries = retries if retries is not None else config.get("pi_retries", 1)
    timeout = timeout if timeout is not None else config.get("pi_timeout", 1800)
    session_dir = session_dir or config.get("pi_session_dir") or str(Path.cwd() / ".pi-sessions")
    return _run_with_retries(
        config,
        task_message,
        session_id,
        session_dir,
        rules_file,
        cwd,
        timeout,
        retries,
        validate,
        on_fresh_retry,
        cancel=cancel,
    )
