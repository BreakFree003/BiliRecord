"""`python -m bilirec ops` 的命令行入口。

手动运维统一入口：会改状态/远端/文件的命令默认干跑，加 `--apply` 才执行；
读命令直接输出。全局选项可放在子命令前，也可放在叶子命令后。
"""

import argparse
import json
import os
import sys

from .. import config
from ..log import setup
from . import lifecycle, maintenance, remote, state_cmds
from .common import OpsError, Outcome

REMOTE_HELP = {
    "video": "稿件信息（远端动作）",
    "note": "B 站笔记（远端动作）",
    "reply": "B 站评论（远端动作）",
    "toc": "置顶目录评论（远端动作）",
    "subtitle": "字幕（远端动作）",
    "season": "B 站合集（远端动作）",
    "cover": "稿件封面（远端动作）",
    "feishu": "飞书文档（远端动作）",
}


def _add_globals(parser, *, suppress=False):
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument("--config", default=default,
                        help="bilirec.toml 路径，用来取 record_dir/post_config")
    parser.add_argument("--record-dir", default=default,
                        help="录播目录，覆盖配置")
    parser.add_argument("--post-config", default=default,
                        help="post.conf 路径，覆盖配置")
    parser.add_argument("--cookies", default=default,
                        help="cookies.json（仅远端动作）")
    parser.add_argument("--json", action="store_true",
                        default=argparse.SUPPRESS if suppress else False,
                        help="输出机器可读 JSON")
    parser.add_argument("--apply", action="store_true",
                        default=argparse.SUPPRESS if suppress else False,
                        help="真正执行写操作；默认只打印计划")
    parser.add_argument("--dry-run", action="store_true",
                        default=argparse.SUPPRESS if suppress else False,
                        help="显式声明只打印计划（默认行为）")


_COMMON = argparse.ArgumentParser(add_help=False)
_add_globals(_COMMON, suppress=True)


def _leaf(parent, name, func, help_text, **kwargs):
    parser = parent.add_parser(name, help=help_text, parents=[_COMMON], **kwargs)
    parser.set_defaults(func=func)
    return parser


def _group(parent, name, help_text):
    parser = parent.add_parser(name, help=help_text, parents=[_COMMON])
    sub = parser.add_subparsers(dest=f"{name}_cmd", required=True)
    return sub


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m bilirec ops",
        description="BiliRecord 手动运维：状态原语、按阶段重跑、维护与远端动作",
        epilog=(
            "会改状态的命令默认只打印计划，加 --apply 才执行；"
            "远端动作（video/note/reply/toc/subtitle/season/cover/feishu）"
            "转发给 bilirec.post.admin，写操作同样默认干跑。"
        ),
    )
    _add_globals(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    p = _leaf(sub, "status", state_cmds.cmd_status, "场次状态（只读）")
    p.add_argument("paths", nargs="*", help="只看指定录播文件，默认扫 record_dir")
    p.add_argument("--recency-hours", type=float, default=None,
                   help="无 meta 的旧文件超过多少小时算失效候选")

    p = _leaf(sub, "show", state_cmds.cmd_show, "单场详情：产物、hold、标记、锁、job")
    p.add_argument("target", help="录播文件、归档文件名或 bvid")

    _leaf(sub, "doctor", lifecycle.cmd_doctor, "环境体检：配置、daemon、磁盘、job、锁")

    p = _group(sub, "state", "读改写 meta 字段（默认干跑）")
    node = _leaf(p, "set", state_cmds.cmd_state_set,
                 "设置字段：key=value，可一次多个")
    node.add_argument("target")
    node.add_argument("pairs", nargs="+", metavar="key=value")
    node = _leaf(p, "unset", state_cmds.cmd_state_unset,
                 "清空字段：key [key...]")
    node.add_argument("target")
    node.add_argument("keys", nargs="+")
    _leaf(p, "fields", state_cmds.cmd_state_fields, "列出可改字段与类型")

    p = _group(sub, "hold", "暂停自动处理（wait_reason/next_retry_at/manual_holds）")
    node = _leaf(p, "clear", state_cmds.cmd_hold_clear, "清掉一场的 hold")
    node.add_argument("target")

    p = _group(sub, "marker", "人工标记")
    node = _leaf(p, "clear", state_cmds.cmd_marker_clear, "清掉指定标记组")
    node.add_argument("target")
    node.add_argument("names", nargs="+", metavar="marker",
                      help="upload_timeout / upload_need_manual / article_need_manual / "
                           "attempts / hold / session_resumable")

    p = _leaf(sub, "confirm", state_cmds.cmd_confirm,
              "确认结果未知类标记与 hold 已处置（不清 upload_need_manual/人工闸门）")
    p.add_argument("target")

    p = _leaf(sub, "dismiss", lifecycle.cmd_dismiss,
              "人工闸门收尾：标 cleaned 并删 flv/封面/锚文本/.work，保留文本产物")
    p.add_argument("target")

    p = _leaf(sub, "run", lifecycle.cmd_run, "按阶段执行后处理（不清闸门）")
    p.add_argument("target")
    p.add_argument("--step", choices=("all", "analysis", "upload", "publish"),
                   default="all", help="只跑其中一段，默认 all")

    p = _leaf(sub, "upload", maintenance.cmd_upload,
              "真实投稿冒烟：把一个文件传到 B 站（默认干跑，--apply 才传）")
    p.add_argument("file")
    p.add_argument("--remark", default="测试", help="主播名，用于标题渲染")
    p.add_argument("--title", default="", help="直接指定标题，跳过 title_format")
    p.add_argument("--room", default="", help="直播间号，用于标题里的 room_title")
    p.add_argument("--private", action="store_true",
                   help="显式声明私有稿（默认就是私有）")
    p.add_argument("--wait-public", action="store_true",
                   help="传完等审核并尝试翻公开（会改稿件可见性）")

    p = _leaf(sub, "cleanup", maintenance.cmd_cleanup, "清理过期产物（默认干跑）")
    p.add_argument("path", nargs="?", help="录播目录，默认取配置")

    p = _leaf(sub, "archive", maintenance.cmd_archive, "归档文本产物（默认干跑）")
    p.add_argument("path", nargs="?", help="录播目录，默认取配置")

    p = _group(sub, "recover", "手工修复")
    for kind, help_text in (
        ("broken", ".flv.broken 抢救回 .flv"),
        ("analysis", "老场次补记 analysis_stage/outline"),
        ("jobs", "清理中断的后处理 job 残留"),
        ("locks", "清理孤儿锁文件"),
    ):
        node = _leaf(p, kind, maintenance.cmd_recover, help_text)
        node.set_defaults(kind=kind)
        node.add_argument("path", nargs="?", help="录播目录，默认取配置")

    p = _group(sub, "scan", "自动扫描控制")
    _leaf(p, "pause", lifecycle.cmd_scan_pause, "暂停自动扫描与维护")
    _leaf(p, "resume", lifecycle.cmd_scan_resume, "恢复自动扫描")
    _leaf(p, "run", lifecycle.cmd_scan_run, "立刻手动扫一轮（含清理/归档维护，同步执行）")

    p = _group(sub, "job", "后处理 job")
    _leaf(p, "list", lifecycle.cmd_job_list, "列出活动/陈旧 job marker")
    node = _leaf(p, "kill", lifecycle.cmd_job_kill, "结束一个 post job 进程树")
    node.add_argument("job", help="pid 或录播文件")

    for name, help_text in REMOTE_HELP.items():
        node = sub.add_parser(name, help=help_text)
        node.add_argument("remote_args", nargs=argparse.REMAINDER,
                          help="转发给 bilirec.post.admin 的参数；"
                               "子命令帮助用 `ops reply add --help` 这类形式")
        node.set_defaults(func=remote.cmd_remote)
    return parser


def load_config(args):
    overrides = {}
    if getattr(args, "record_dir", None):
        overrides["record_dir"] = args.record_dir
    if getattr(args, "post_config", None):
        overrides["post_config"] = args.post_config
    if getattr(args, "config", None):
        cfg = config.load(args.config)
    elif os.path.exists("bilirec.toml"):
        cfg = config.load("bilirec.toml")
    else:
        cfg = config.Config()
    return config.apply_overrides(cfg, overrides)


def _fail(args, message, code=1, reason="rejected", hints=()):
    command = getattr(args, "command", "")
    payload = {
        "ok": False,
        "command": command,
        "error": {"code": reason, "message": message, "hints": list(hints)},
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"错误：{message}", file=sys.stderr)
        for hint in hints:
            print(f"  {hint}", file=sys.stderr)
    return code


_REMOTE_VALUE_FLAGS = {
    "--config": "config",
    "--record-dir": "record_dir",
    "--post-config": "post_config",
    "--cookies": "cookies",
}


def _remote_overrides(rest):
    """从远端子命令余参里提取 ops 全局选项；叶子位置的同名选项优先于根选项。"""
    values = {}
    i = 0
    while i < len(rest):
        tok = rest[i]
        name, value = tok, None
        if tok.startswith("--") and "=" in tok:
            name, value = tok.split("=", 1)
        elif tok in _REMOTE_VALUE_FLAGS:
            if i + 1 < len(rest):
                value = rest[i + 1]
                i += 1
        if name in _REMOTE_VALUE_FLAGS and value is not None:
            values[_REMOTE_VALUE_FLAGS[name]] = value
        elif tok == "--json":
            values["json"] = True
        i += 1
    return values


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    if not argv:
        parser.print_help()
        return 0
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        if isinstance(e.code, int):
            return e.code
        return 0 if e.code is None else 2
    rest = list(getattr(args, "remote_args", None) or [])
    if args.command in REMOTE_HELP and "--json" in rest:
        args.json = True
    want_apply = bool(getattr(args, "apply", False)) or "--apply" in rest
    want_dry = bool(getattr(args, "dry_run", False)) or "--dry-run" in rest
    if want_apply and want_dry:
        return _fail(args, "--apply 和 --dry-run 不能同时给", 2, "usage")
    setup(to_stderr=True)
    if args.command in REMOTE_HELP and any(tok in ("--help", "-h") for tok in rest):
        return remote.cmd_remote(args)
    if args.command in REMOTE_HELP:
        overrides = _remote_overrides(rest)
        for key in ("config", "record_dir", "post_config", "cookies"):
            if overrides.get(key):
                setattr(args, key, overrides[key])
        if overrides.get("json"):
            args.json = True
    try:
        cfg = load_config(args)
    except config.ConfigError as e:
        return _fail(args, f"配置错误：{e}", 2, "config")
    if args.command in REMOTE_HELP:
        args.record_dir = cfg.record_dir
        args.post_config = cfg.post_config
        return remote.cmd_remote(args)
    try:
        result = args.func(args, cfg)
    except OpsError as e:
        return _fail(args, str(e), e.exit_code, e.reason, e.hints)
    if isinstance(result, Outcome):
        if getattr(args, "json", False):
            print(json.dumps(result.payload, ensure_ascii=False, default=str))
        elif result.lines:
            print("\n".join(result.lines))
        return result.code
    return int(result or 0)
