import hashlib
import re
import shlex
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from .outline_checks import check_artifacts, parse_outline_from_md
from .pi_agent import estimate_cost_cny, run_pi_task
from .srt_utils import (
    _parse_ts,
    entries_to_anchored_text,
    format_mmss,
    parse_srt,
)


def analysis_sealed(md_path, toc_path):
    """这份分析产物是不是完整落盘的（不是进程被杀留下的残稿）。

    收尾顺序是：md 整份重写成「头部 + 正文」→ 写 .toc.txt → 清中间产物。所以三个
    条件同时成立才算完成：md 以代码补的头部开头、toc 非空、正文至少一个话题。
    只看「md 文件存在」会把半截残稿当成品发布出去。
    """
    try:
        text = Path(md_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    head = text.splitlines()[0] if text else ""
    if not head.startswith("# ") or "深度分析" not in head:
        return None
    try:
        toc = Path(toc_path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not toc:
        return None
    return parse_outline_from_md(text) or None


def _snap_outline(outline, entries, max_snap=10):
    """把 AI 估算的话题边界吸附到最近的真实 SRT 条目时间（容差 10s，2026-08-19 用户裁定）。

    偏差 > 10s 的边界不吸附（模型估算整体漂移/静默延伸如结尾 end=视频时长，
    保留原值）；吸不到的边界不拦截不失败——校验只做覆盖/空白检查。
    """
    from .srt_utils import snap_to_entries

    for t in outline:
        if ":" not in t["start"] and ":" not in t["end"]:
            continue
        t["start"] = snap_to_entries(t["start"], entries, max_snap=max_snap)
        t["end"] = snap_to_entries(t["end"], entries, max_snap=max_snap)
        t["start_sec"] = _parse_ts(t["start"])
        t["end_sec"] = _parse_ts(t["end"])
    return outline


def _build_md_header(payload):
    """analysis.md 头部元信息（pi 只写话题正文，头部由代码补充）。

    与旧 _build_analysis_md 头部分一致：标题/录制时间（本地时区，
    凌晨场次笔记日期不差一天）/直播间链接。
    """
    lines = [f"# {payload['room_title']} 深度分析", ""]
    dt = datetime.fromtimestamp(payload["start_time"])
    lines.append(f"> 录制时间：{dt.strftime('%Y-%m-%d')}")
    lines.append(f"> 直播间：{payload['name']}（{payload['url']}）")
    lines.append("")
    return "\n".join(lines)


def build_analysis_task_message(
    anchored_path, line_count, duration, toc_path, md_path, work_dir, check_cmd, md_budget
):
    """任务消息（2026-10-20 用户裁定）：字幕落盘只给路径（agent 分段读），
    分段写 + 校验器进循环；格式/字数硬限制由规则文件与代码共同保证。

    2026-11-15：不塞主播名/房间标题/日期——这些对写分析没用；
    背景不熟时由模型自己看字幕去查（规则里是提示，不是工序）。
    """
    plan_path = Path(work_dir) / "plan.md"
    parts_dir = Path(work_dir) / "parts"
    return f"""分析直播录像字幕，产出话题分析产物。

字幕（每行 `[时间戳] 文本`，共 {line_count} 行，按时间戳区间分段读）：
{anchored_path}

视频时长：{duration}

产物（正文不要写文件头，代码会补）：
- {toc_path}（目录评论 TOC）
- {md_path}（详细分析文档）
- 正文预算 ≤{md_budget} 字（代码补头后合计 ≤20000，超了发布不了）

工作区（已建好，草稿写这里）：
- 计划：{plan_path}
- 分节草稿：{parts_dir}/NN.md（两位数序号）

交付前自检（必须跑到 0 error，改完重跑）：
{check_cmd}"""


def run_analyze(srt_path, video_path, payload, config, cancel=None):
    try:
        return _run_analyze_inner(srt_path, video_path, payload, config,
                                  cancel=cancel)
    except Exception as e:
        # pi 调用异常（进程/网络）不得穿透到 main（meta 卡 analyzing、
        # 无通知）。打印后返回 (None, None, 0.0)，调用方统一落 analyze_failed + 通知。
        print(f"  分析失败(pi 调用异常): {e}", file=sys.stderr, flush=True)
        return None, None, 0.0


def _result_cost(result, config):
    """本次分析花费（元）：按 DeepSeek 官方谷价从累计 usage 自己算。

    不取 pi 报的 `usage.cost.total`：部分 provider 的价目表未填，pi 会恒报 0。
    价表与口径见 `pi_agent.estimate_cost_cny`。
    """
    return estimate_cost_cny(result.usage or {}, (config or {}).get("pi_model", ""))


def _session_id_for(stem, size=None):
    """每个场次一个会话 id；续录后的文件尺寸变了，不能复用旧分析会话。"""
    key = f"{stem}:{size}" if size is not None else str(stem)
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    return f"bilibili-{digest}"


def _build_check_cmd(anchored_path, toc_path, md_path, duration_str, md_budget):
    """给 agent 的交付前自检命令：用当前解释器 + 仓库根（PATH 上没有安装入口，
    cwd 又是 mv_dir，裸 `python -m` 会找不到 `bilirec`）。"""
    root = Path(__file__).resolve().parents[2]
    # resolve：单视频入口允许相对路径，而 pi 的 cwd 是 mv_dir，命令里的相对
    # 路径会被二次解析到错误位置。
    anchored_path = Path(anchored_path).resolve()
    toc_path = Path(toc_path).resolve()
    md_path = Path(md_path).resolve()
    q = shlex.quote
    return (
        f"PYTHONPATH={q(str(root))} {q(sys.executable)} -m bilirec.post.check_artifacts "
        f"{q(str(anchored_path))} {q(str(toc_path))} {q(str(md_path))} "
        f"{q(duration_str)} --max-md-chars {md_budget}"
    )


def _run_analyze_inner(srt_path, video_path, payload, config, cancel=None):
    t_start = time.monotonic()
    entries = parse_srt(srt_path)
    duration_sec = int(payload["end_time"]) - int(payload["start_time"])
    duration_str = format_mmss(duration_sec)

    mv_dir = str(Path(video_path).parent)
    stem = Path(video_path).name
    toc_path = Path(str(video_path) + ".toc.txt")
    md_path = Path(str(video_path) + ".analysis.md")
    anchored_path = Path(str(video_path) + ".anchored.txt")
    work_dir = Path(str(video_path) + ".work")
    parts_dir = work_dir / "parts"
    session_dir = config.get("pi_session_dir") or str(Path(mv_dir) / ".pi-sessions")
    try:
        size = Path(video_path).stat().st_size
    except OSError:
        size = None
    session_id = _session_id_for(stem, size)

    # 2026-10-20：字幕落盘，任务消息只给路径——内联时模型可以一遍不读就动笔；
    # 落盘后至少要读一遍，配合规则里的「写前重读该时段」缓解后段注意力稀释。
    anchored_text = entries_to_anchored_text(entries)
    anchored_path.write_text(anchored_text, encoding="utf-8")
    def reset_workspace():
        """清掉 plan/parts 草稿。初始全新分析前调一次；全新重试前由
        run_pi_task 再调，避免残留草稿误导模型拼接旧稿。"""
        shutil.rmtree(parts_dir, ignore_errors=True)
        parts_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "plan.md").unlink(missing_ok=True)

    reset_workspace()

    md_header = _build_md_header(payload)
    # 发布文件 = 头部 + 正文；吸附会让时间戳变长几个字符，额外留 200 字余量
    md_budget = 20000 - len(md_header) - 200

    def validate_artifacts():
        """产物校验（与 agent 自检命令共用 check_artifacts，判据同源）。"""
        report = check_artifacts(
            toc_path=toc_path,
            md_path=md_path,
            duration_sec=duration_sec,
            max_md_chars=md_budget,
            anchored_path=anchored_path,
        )
        for w in report.warnings[:10]:
            print(f"  警告: {w}", file=sys.stderr)
        if len(report.warnings) > 10:
            print(f"  警告: 其余 {len(report.warnings) - 10} 条边界提醒略", file=sys.stderr)
        if report.errors:
            return False, "；".join(report.errors)
        return True, ""

    print("  分析: pi agent 生成提纲与要点...", file=sys.stderr, flush=True)
    task_message = build_analysis_task_message(
        anchored_path=anchored_path,
        line_count=len(entries),
        duration=duration_str,
        toc_path=toc_path,
        md_path=md_path,
        work_dir=work_dir,
        check_cmd=_build_check_cmd(anchored_path, toc_path, md_path, duration_str, md_budget),
        md_budget=md_budget,
    )
    if cancel is not None and cancel.is_set():
        print("  分析已中止（复播）", file=sys.stderr, flush=True)
        for leftover in (toc_path, md_path):
            leftover.unlink(missing_ok=True)
        return None, None, 0.0
    result = run_pi_task(
        config,
        task_message=task_message,
        session_id=session_id,
        rules_file="analysis_rules.md",
        cwd=mv_dir,
        session_dir=session_dir,
        validate=validate_artifacts,
        on_fresh_retry=reset_workspace,
        cancel=cancel,
    )
    if result.canceled or (cancel is not None and cancel.is_set()):
        print("  分析已中止（复播）", file=sys.stderr, flush=True)
        for leftover in (toc_path, md_path):
            leftover.unlink(missing_ok=True)
        return None, None, _result_cost(result, config)
    if not result.success:
        print(f"  分析失败: {result.error}", file=sys.stderr)
        # 校验失败/进程失败可能已留下 pi 写的半截/不合格产物；删除残留，
        # 防止下次运行把不合格产物当作成功发布（2026-08-18 可靠性审查 A1）
        for leftover in (toc_path, md_path):
            if leftover.is_file():
                leftover.unlink()
        return None, None, _result_cost(result, config)

    md_text = md_path.read_text(encoding="utf-8")
    outline = parse_outline_from_md(md_text)
    # 2026-08-19：吸附容差 10s（用户裁定）——pi 会取整时间戳（实测 1:01:00 vs
    # 实际 1:00:57），吸附到最近真实字幕行首；偏差 >10s 保留原值（不失败）。
    original = [dict(t) for t in outline]
    outline = _snap_outline(outline, entries)
    for orig, t in zip(original, outline, strict=False):
        md_text = re.sub(
            rf"^## \[{re.escape(orig['start'])} - {re.escape(orig['end'])}\]",
            f"## [{t['start']} - {t['end']}]",
            md_text,
            count=1,
            flags=re.MULTILINE,
        )
    outline.sort(key=lambda x: x["start_sec"])
    final_md = md_header + md_text
    final_toc = "\n".join(f"{t['start']} {t['title']}" for t in outline) + "\n"
    # 吸附会改写时间戳，TOC 又是吸附后重新生成的：校验通过不等于发布字符串
    # 仍在上限内，落盘前对最终字符串再断言一次（200 字余量只是快路径）。
    if len(final_md) > 20000 or len(final_toc) > 1000:
        print(
            f"  分析失败: 吸附后发布产物超限（md {len(final_md)}/20000，"
            f"TOC {len(final_toc)}/1000）",
            file=sys.stderr,
        )
        for leftover in (toc_path, md_path):
            leftover.unlink(missing_ok=True)
        return None, None, _result_cost(result, config)
    md_path.write_text(final_md, encoding="utf-8")
    toc_path.write_text(final_toc, encoding="utf-8")
    # 中间产物只在失败时保留排查；成功即清，避免 .work/ 与锚文本在录播目录无界累积。
    # anchored 只在分析期供 agent / 校验器读；成稿落盘后没有消费方（重跑会从 srt 重建）。
    shutil.rmtree(work_dir, ignore_errors=True)
    anchored_path.unlink(missing_ok=True)
    print(
        f"  -> {md_path.name}（{len(outline)} 话题，发布文件 {len(final_md)} 字）",
        file=sys.stderr,
    )

    outline_out = [
        {
            "start": t["start"],
            "end": t["end"],
            "title": t["title"],
            "core": t["core"],
            "cut": t["cut"],
        }
        for t in outline
    ]
    print(
        f"[{time.strftime('%H:%M:%S')}] 分析总耗时 {time.monotonic() - t_start:.1f}s",
        file=sys.stderr,
        flush=True,
    )
    return md_path, outline_out, _result_cost(result, config)
