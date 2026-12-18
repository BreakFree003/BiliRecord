"""把留档的 `.flv.broken` 救回成正常 `.flv`。

用法：python tools/salvage.py [record_dir]
默认递归处理 ./recordings 下所有 `.broken`，能读出时长就封口到 record_dir 顶层。

正式入口已收进 `python -m bilirec ops recover broken`；这里保留旧命令。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bilirec.post.repair import salvage_broken


def main(argv):
    record_dir = argv[1] if len(argv) > 1 else "./recordings"
    result = salvage_broken(record_dir, dry_run=False, log=print)
    if not result["found"]:
        print(f"{record_dir} 下没有 .broken")
        return 0
    print(f"处理 {len(result['found'])} 个，救回 {len(result['salvaged'])} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
