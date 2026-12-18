"""ops 远端动作：转发给 bilirec.post.admin，统一全局参数与干跑退出码。"""

import json
import sys

from ..post import admin


def cmd_remote(args, cfg=None):
    if not args.remote_args or args.remote_args in (["--help"], ["-h"]):
        return 0 if admin.main([args.command, "--help"]) == 0 else 1
    rest = list(args.remote_args)
    has_apply = "--apply" in rest or bool(args.apply)
    has_dry = "--dry-run" in rest or bool(args.dry_run)
    if has_apply and has_dry:
        print("错误：--apply 和 --dry-run 不能同时给", file=sys.stderr)
        return 2
    argv = [args.command, *[token for token in rest if token != "--dry-run"]]
    if args.config:
        argv += ["--config", args.config]
    if args.post_config:
        argv += ["--post-config", args.post_config]
    if args.record_dir:
        argv += ["--record-dir", args.record_dir]
    if args.cookies:
        argv += ["--cookies", args.cookies]
    json_requested = bool(args.json) or "--json" in rest
    if args.json:
        argv.append("--json")
    if args.apply:
        argv.append("--apply")
    code = admin.main(argv)
    if code == 2:
        if json_requested:
            print(json.dumps({"ok": True, "dry_run": True,
                              "command": args.command, "forwarded": True},
                             ensure_ascii=False))
        return 0
    return code
