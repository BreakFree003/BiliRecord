from pathlib import Path

# v14 起规则内容在 bilirec/post/prompt_rules/ 下（agent 环境重写版，语义等价旧 v13 内嵌文本）

# Prompt 版本化（P2-1）：改动 prompt 必须更新版本号并在变更记录登记；
# 每次改动后用黄金测试集（tests/post/test_golden_prompts.py）回归结构断言。
# v14 起：规则内容移至 bilirec/post/prompt_rules/*.md（agent 环境重写版，语义等价），
# 本文件仅保留版本机制与常量导出（从文件读取）。
PROMPT_VERSION = "v20"
PROMPT_CHANGELOG = [
    (
        "2026-12-16",
        "v20",
        "规则迁移到 prompt_rules/，补充素材边界与运行环境说明。",
    ),
    (
        "2026-11-19",
        "v18",
        "「本期核心判断」改为固定的二级标题，并在产物校验中检查位置与内容。",
    ),
    (
        "2026-11-15",
        "v17",
        "分析流程加入联网查证工具，用于补全人名、机构、事件与数字背景。",
    ),
    (
        "2026-10-20",
        "v16",
        "长视频改为分段写入，加入产物校验与自检流程。",
    ),
    (
        "2026-10-16",
        "v15",
        "强化「说人话」与提炼规则，减少黑话、代称和重复论述。",
    ),
    (
        "2026-09-01",
        "v14",
        "规则文件化，任务提示与交付契约集中在 prompt_rules/ 下。",
    ),
]
_RULES_DIR = Path(__file__).resolve().parent / "prompt_rules"


def _load_rule(filename: str) -> str:
    return (_RULES_DIR / filename).read_text(encoding="utf-8")


ANALYSIS_SYSTEM = _load_rule("analysis_rules.md")
