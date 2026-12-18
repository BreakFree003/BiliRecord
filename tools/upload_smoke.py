#!/usr/bin/env python3
"""真实投稿冒烟：传一个短片到 B 站（默认私有稿），打印 bvid/avid/cid。

用于上线前验证真实写链路；会产生一条真实稿件，先确认账号和内容再用。

正式入口已收进 `python -m bilirec ops upload`（默认干跑）；这里保留旧命令，
默认行为仍是直接上传，只有显式 `--dry-run` 才只看计划。
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bilirec.ops import main as ops_main  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description="真实投稿冒烟（会产生稿件）")
    parser.add_argument("--file", required=True)
    parser.add_argument("--cookies", default="", help="cookies.json，默认读 post.conf")
    parser.add_argument("--post-config", default="",
                        help="post.conf 路径，默认 ~/.config/bilirec/post.conf")
    parser.add_argument("--remark", default="测试", help="主播名，用于标题渲染")
    parser.add_argument("--title", default="", help="直接指定标题，跳过 title_format")
    parser.add_argument("--private", action="store_true",
                        help="传私有稿（is_only_self=1）；默认也是私有，加这个只是显式")
    parser.add_argument("--wait-public", action="store_true",
                        help="传完等审核并尝试翻公开（会改稿件可见性）")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要做什么")
    args = parser.parse_args(argv)
    argv = ["upload", args.file, "--remark", args.remark, "--json"]
    if args.cookies:
        argv += ["--cookies", args.cookies]
    if args.post_config:
        argv += ["--post-config", args.post_config]
    if args.title:
        argv += ["--title", args.title]
    if args.private:
        argv.append("--private")
    if args.wait_public:
        argv.append("--wait-public")
    if not args.dry_run:
        argv.append("--apply")
    return ops_main(argv)


if __name__ == "__main__":
    sys.exit(main())
