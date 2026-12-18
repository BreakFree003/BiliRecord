import argparse
import os
import signal
import sys

from . import config
from .build import build_label, session_id
from .daemon import Daemon, InstanceLockError, acquire_instance_lock


def _sessdata(explicit):
    if explicit:
        return explicit.strip()
    if explicit is not None:
        return None
    path = os.path.expanduser("~/.bili-sessdata")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        text = fh.read().strip()
    if text.lower().startswith("sessdata="):
        text = text.split("=", 1)[1]
    return text.strip() or None


def _arg_overrides(args):
    """只有命令行明确传了的才覆盖配置文件。"""
    return {
        "record_dir": args.record_dir,
        "video_bitrate": args.video_bitrate,
        "cookies": args.cookies,
        "sessdata": _sessdata(args.sessdata),
        "port": args.port,
        "max_danmaku": args.max_danmaku,
        "preview": True if args.preview else None,
        "notify": False if args.no_notify else None,
        "disk_min_gb": args.disk_min_gb,
        "preview_host": args.preview_host,
    }


def _post_config_for(remark, cfg, log):
    from .post import workflow

    return workflow.load_config(remark, cfg.post_config, log=log)


def _run_post_action(args, cfg, log):
    """后处理相关的独立动作：状态、清理、归档、显式重跑。都不启动录制。"""
    import json

    from .notify import desktop
    from .post import scanner

    if args.status:
        from .post import status as post_status

        argv = ["--record-dir", cfg.record_dir]
        if args.json:
            argv.append("--json")
        post_status.main(argv)
        return
    if args.cleanup:
        from .post import cleanup

        config = _post_config_for("", cfg, log)
        result = cleanup.run_cleanup(cfg.record_dir, config, log, dry_run=args.dry_run)
        print(json.dumps(result, ensure_ascii=False, default=str)
              if args.json else result)
        return
    if args.archive:
        from .post import archive

        config = _post_config_for("", cfg, log)
        result = archive.run_archive(cfg.record_dir, config, log, dry_run=args.dry_run)
        print(json.dumps(result, ensure_ascii=False, default=str)
              if args.json else result)
        return
    if args.reprocess:
        from .post import meta as post_meta
        from .post import state, workflow

        info = scanner.build_info(args.reprocess)
        if info is None:
            raise SystemExit(f"文件名不符合约定：{args.reprocess}")
        prev = post_meta.load_meta(info["file"]) or {}
        if not args.force:
            if prev.get("stage") in state.DONE_STAGES:
                raise SystemExit(f"这一场已经完成（{prev.get('stage')}），"
                                 f"要重跑加 --force")
            if state.needs_manual(prev):
                raise SystemExit(f"这一场停在人工闸门（{prev.get('stage')}），"
                                 f"先按 --status 的提示处理，或加 --force")
        remark = scanner.parse_contract_name(args.reprocess)["remark"]
        config = _post_config_for(remark, cfg, log)
        # --reprocess 是人工显式触发：清掉 hold（长 next_retry_at + wait_reason），
        # 让这次真的跑起来；否则改完配置后场次会一直卡在 hold 里等自动扫描。
        workflow.clear_hold(info["file"])
        error = None
        try:
            result = workflow.run(info, remark=remark, config=config, log=log,
                                  notify=desktop if cfg.notify else None,
                                  force=args.force)
        except workflow.WorkflowError as exc:
            # 失败态已经由 workflow 落进 meta（transcribe_failed/analyze_failed 等），
            # 这里只负责按最终状态给退出码，别让 hook 只看到 1。
            error = exc
            result = {"failed": True, "error": str(exc)}
        print(json.dumps(result, ensure_ascii=False, default=str)
              if args.json else result)
        final_meta = post_meta.load_meta(info["file"]) or {}
        # 退出码：先看最终 stage；分析轨的失败只写 analysis_stage（stage 仍停在
        # pending/uploaded），stage 没有对应码时回退看 analysis_stage，恢复 5/2。
        code = state.EXIT_CODES.get(final_meta.get("stage"))
        if code is None:
            code = state.EXIT_CODES.get(final_meta.get("analysis_stage"))
        if code is not None:
            raise SystemExit(code)
        if error is not None:
            raise SystemExit(1)


def _load_config(args, overrides):
    if args.config:
        return config.apply_overrides(config.load(args.config), overrides)
    if args.rooms:
        return config.adhoc(args.rooms, **overrides)
    if args.status or args.cleanup or args.archive or args.reprocess:
        if os.path.exists("bilirec.toml") and not args.config:
            return config.apply_overrides(config.load("bilirec.toml"), overrides)
        return config.apply_overrides(config.Config(), overrides)
    raise config.ConfigError("要么给 --config，要么给至少一个房间号")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "ops":
        from .ops import main as ops_main

        return ops_main(sys.argv[2:])

    import faulthandler

    from .log import log, setup

    parser = argparse.ArgumentParser(
        prog="bilirec",
        epilog="手动运维统一入口：python -m bilirec ops --help",
    )
    parser.add_argument("rooms", type=int, nargs="*",
                        help="不写配置文件时的直播间号，例如 10001 10002")
    parser.add_argument("--config", help="TOML 配置文件路径；不给就按位置参数临时跑")
    parser.add_argument("--record-dir", help="录播目录，覆盖配置")
    parser.add_argument("--port", type=int, help="第一个房间的预览端口，后面的房间依次 +2")
    parser.add_argument("--video-bitrate", help="视频码率，默认按分辨率/帧率推算")
    parser.add_argument("--max-danmaku", type=int,
                        help="同屏滚动弹幕条数上限；0（默认）=不按条数限流，按轨道容量显示")
    parser.add_argument("--preview", action="store_true", help="打开 HTTP-FLV 预览（调试用）")
    parser.add_argument("--no-notify", action="store_true",
                        help="后处理失败时不弹桌面通知")
    parser.add_argument("--disk-min-gb", type=float, help="磁盘余量阈值，默认 2GB")
    parser.add_argument("--preview-host", default=None,
                        help="预览页监听地址，默认 127.0.0.1；手机上看得用 0.0.0.0")
    parser.add_argument("--cookies", help="Netscape 格式的 cookies.txt，用来带登录态")
    parser.add_argument("--sessdata", help="B 站 SESSDATA")
    parser.add_argument("--duration", type=float, default=0, help="秒，0 表示一直跑（调试用）")
    parser.add_argument("--play-url",
                        help="调试/测试用：直接拉这个地址，不解析播放地址；仍会解析真实房间号并连弹幕")
    parser.add_argument("--post", action="store_true",
                        help="打开后处理（等同配置里 post_enabled=true）")
    parser.add_argument("--post-config", help="后处理配置文件路径，覆盖配置里的 post_config")
    parser.add_argument("--status", action="store_true",
                        help="查看场次状态后退出（兼容别名，推荐 bilirec ops status）")
    parser.add_argument("--cleanup", action="store_true",
                        help="清理过期产物后退出（兼容别名，推荐 bilirec ops cleanup）")
    parser.add_argument("--archive", action="store_true",
                        help="归档文本产物后退出（兼容别名，推荐 bilirec ops archive）")
    parser.add_argument("--reprocess", metavar="FLV",
                        help="显式重跑一个录播文件的后处理后退出（兼容别名，推荐 bilirec ops run）")
    parser.add_argument("--json", action="store_true",
                        help="--status/--cleanup/--archive/--reprocess 输出 JSON")
    parser.add_argument("--dry-run", action="store_true", help="--cleanup/--archive 只打印不执行")
    parser.add_argument("--force", action="store_true",
                        help="--reprocess 对已完成/人工闸门的场次也强制重跑")
    args = parser.parse_args()

    # --json 时 stdout 只留结果 JSON，启动/清理/状态日志一律走 stderr。
    # 放在 parse_args 之后：--help 不该先打一行启动日志。
    setup(to_stderr=args.json)
    # 启动日志必须能回答「跑的是哪份代码、哪一次进程」：生产跑的不是 HEAD
    # 这种事，靠 pid 和启动时间去翻 ps 已经发生过一次。
    log(f"build: {build_label()} session: {session_id()}")
    # 原生层（PyAV / PIL / ffmpeg 库）崩了也要有栈，不然只有一句 killed
    faulthandler.enable()

    overrides = _arg_overrides(args)
    try:
        cfg = _load_config(args, overrides)
    except config.ConfigError as e:
        # 配置错就是终止条件：退回退出码 2 让 launchd 按 ThrottleInterval 重试，
        # 而不是抛栈被当成崩溃（崩溃会被反复拉起，还把真正的错因埋在 traceback 里）。
        log(f"配置错误: {e}", "ERR")
        return 2

    if args.post:
        cfg.post_enabled = True
    if args.post_config:
        cfg.post_config = args.post_config

    actions = [bool(args.status), bool(args.cleanup), bool(args.archive),
               bool(args.reprocess)]
    if sum(actions) > 1:
        parser.error("--status/--cleanup/--archive/--reprocess 一次只能给一个")
    if args.dry_run and not (args.cleanup or args.archive):
        parser.error("--dry-run 只能和 --cleanup/--archive 一起用")
    if args.force and not args.reprocess:
        parser.error("--force 只能和 --reprocess 一起用")
    if any(actions):
        _run_post_action(args, cfg, log)
        return

    from .notify import desktop

    if args.play_url:
        from . import record
        from .native_room import NativeRoom

        room = cfg.rooms[0]
        os.makedirs(cfg.record_dir, exist_ok=True)
        final, _part = record.session_paths(cfg.record_dir, room.remark, room.room_id)
        NativeRoom(room.room_id, final, args.duration, args.play_url,
                   remark=room.remark,
                   cookies=cfg.cookies, sessdata=cfg.sessdata,
                   max_danmaku=cfg.max_danmaku,
                   preview=cfg.preview, port=cfg.port,
                   preview_host=cfg.preview_host,
                   output_width=cfg.output_width,
                   output_height=cfg.output_height,
                   output_fps=cfg.output_fps,
                   bitrate=cfg.video_bitrate or None,
                   notify=desktop if cfg.notify else None).run()
        return

    try:
        lock_fd = acquire_instance_lock(cfg.record_dir)
    except InstanceLockError as e:
        log(f"daemon: {e}", "ERR")
        return 2
    if lock_fd is None:
        log(f"daemon: {cfg.record_dir} 已有实例在跑（锁文件被占用），退出", "ERR")
        return 1
    daemon = Daemon(cfg, duration=args.duration)
    signal.signal(signal.SIGINT, lambda *_: daemon.stop())
    signal.signal(signal.SIGTERM, lambda *_: daemon.stop())
    try:
        daemon.run()
    except KeyboardInterrupt:
        daemon.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
