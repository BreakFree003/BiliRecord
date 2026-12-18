"""把老场次的分析结果补记进 meta：analysis_stage=analyzed + outline。

analysis_stage 是 2026-12-14 才加的字段，之前跑完的场次 meta 里根本没有它。
分析是否完成改成「看 analysis_stage」之后，这些老场次会被当成没分析过重跑一遍
pi，一场半小时起，还多付一次钱。这个脚本按产物反推状态。

用法：
    python tools/backfill_analysis.py --record-dir <目录> [--dry-run]

正式入口已收进 `python -m bilirec ops recover analysis`；这里保留旧命令。
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bilirec.post.repair import backfill_analysis  # noqa: E402


def backfill(record_dir, dry_run=False, log=print):
    result = backfill_analysis(record_dir, dry_run=dry_run, log=log)
    fixed = result["fixed"] if not dry_run else len(result["would_fix"])
    return fixed, result["skipped"]


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--record-dir", required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    fixed, skipped = backfill(args.record_dir, args.dry_run)
    print(f"补记 {fixed} 场，跳过 {skipped} 场")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
