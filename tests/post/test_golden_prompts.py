"""黄金测试集：prompt 结构契约回归（P2-1）。

prompt 改动后必须跑本文件：断言 ANALYSIS_SYSTEM 的任务A/B/C 契约、JSON schema、
时间戳格式说明、标题/覆盖/无有效信息规则等关键契约不漂移，
并验证结构化 JSON 解析对黄金样例可用。不断言 LLM 输出全文，只做结构断言。
v14：示例已删除（推理模型 zero-shot），本文件为语义契约断言（非字节断言）。
"""

from pathlib import Path

from bilirec.post.prompts import (
    ANALYSIS_SYSTEM,
    PROMPT_CHANGELOG,
    PROMPT_VERSION,
)
from bilirec.post.srt_utils import entries_to_anchored_text, parse_srt

FIXTURES = Path(__file__).parent / "fixtures"


def test_prompt_version_and_changelog():
    assert PROMPT_CHANGELOG, "必须登记变更记录"
    assert PROMPT_CHANGELOG[0][1] == PROMPT_VERSION, "最新记录版本号必须与 PROMPT_VERSION 一致"


def test_analysis_system_has_task_contracts():
    """v14：系统指令含 提纲 JSON / 详细文档 契约；任务B 已删（一次对话直接产出）。"""
    assert "分析文档格式" in ANALYSIS_SYSTEM
    assert '"topics"' not in ANALYSIS_SYSTEM, "方案 B：不再要求 JSON 提纲产物"
    assert "## [开始 - 结束] 标题" in ANALYSIS_SYSTEM
    assert "第一条字幕行首的时间戳" in ANALYSIS_SYSTEM


def test_analysis_system_cut_marking():
    # v7：任务A/B schema 含 cut 标记（带货/广告独立话题=true，缺省 false），
    # 任务B 拆分保留父话题 cut 标记
    assert "直播带货" in ANALYSIS_SYSTEM
    assert "标题必须包含" in ANALYSIS_SYSTEM and "直播带货" in ANALYSIS_SYSTEM


def test_analysis_system_plain_language_contract():
    """v15（2026-10-16 用户裁定：产物不说人话、看不懂）：黑话/外号/暗指/意象词
    必须翻成直白说法；"免A"→"缅A" 是 线上出现过的 ASR 纠错示例。"""
    assert "说人话" in ANALYSIS_SYSTEM
    assert "不了解直播背景的人也能看懂" in ANALYSIS_SYSTEM
    assert "黑话" in ANALYSIS_SYSTEM and "外号" in ANALYSIS_SYSTEM
    assert "缅A" in ANALYSIS_SYSTEM, "免A→缅A 必须作为 ASR 纠错示例在位"
    assert "讲得出名字的人/机构就写名字" in ANALYSIS_SYSTEM
    assert "没讲清" in ANALYSIS_SYSTEM, "主播没给实指时要写'没讲清'，不许硬猜"
    # 2026-10-16 全片实测：删掉"代称要写清"后「A处」原样进了标题（"A处财报即将公布"）
    assert "别把代称原样留在标题或正文里" in ANALYSIS_SYSTEM
    # 2026-10-16 实测：代称的"范围写法"若不禁限定词，模型会加错国籍
    assert "也别给它加没证实的限定词" in ANALYSIS_SYSTEM
    assert "意象词" in ANALYSIS_SYSTEM and "谁对谁做了什么" in ANALYSIS_SYSTEM
    # 用户裁定（2026-10-16）：不逐句挂"主播认为"——全文默认就是主播观点
    assert "全文默认是主播观点" in ANALYSIS_SYSTEM
    assert "不逐句挂" in ANALYSIS_SYSTEM


def test_analysis_system_distillation_contract():
    """v15（2026-10-16 用户裁定：直播内容几句话就能讲清，AI 不要反复绕）：
    先结论后依据、重复不产生新要点、论据必须增量、同一判断只讲一次。"""
    assert "总原则" in ANALYSIS_SYSTEM
    assert "没看过这场直播的人" in ANALYSIS_SYSTEM
    assert "先给结论，再给支撑结论的必要事实" in ANALYSIS_SYSTEM
    assert "重复讲同一件事不产生新要点" in ANALYSIS_SYSTEM
    assert "论据必须带新信息" in ANALYSIS_SYSTEM
    assert "同一判断只讲一次" in ANALYSIS_SYSTEM


def test_analysis_system_lead_summary_contract():
    """v15 三代（2026-10-16 用户裁定：开篇先给跨话题主线，读者 10 秒看懂）。
    置顶非时间戳节不破坏「TOC 行数==话题数」校验（parse_outline_from_md 只认 `## [ts - ts]`）。"""
    assert "本期核心判断" in ANALYSIS_SYSTEM
    assert "在第一个话题节之前先写这一节" in ANALYSIS_SYSTEM
    assert "不写进 TOC" in ANALYSIS_SYSTEM
    # v18（2026-11-19 线上）：标题形式是硬契约，规则必须给出字面示例并说明后果
    assert "## 本期核心判断" in ANALYSIS_SYSTEM
    assert "不要写成加粗行" in ANALYSIS_SYSTEM
    assert "笔记发布只从第一个 `## ` 取正文" in ANALYSIS_SYSTEM


def test_analysis_system_selfcheck_reads_back():
    """v15 三代：自检必须真读产物（实测凭记忆自查时日志无 read 调用，重复/复述抓不到）。"""
    assert "用 read 工具把产物读回来" in ANALYSIS_SYSTEM
    assert "不要凭记忆自查" in ANALYSIS_SYSTEM


def test_analysis_system_title_constraints():
    # v3 继承：标题要求段（目录评论截断风险 + 禁"主题：细节"式复句标点）
    # v16：删除「4-10 字」数字细则（用户裁定：模型够聪明，规则别写这么细）
    assert "4-10 字" not in ANALYSIS_SYSTEM
    assert "简短、能一眼看懂" in ANALYSIS_SYSTEM
    assert "只用核心对象/事件命名" in ANALYSIS_SYSTEM
    assert "式复句" in ANALYSIS_SYSTEM
    assert "不罗列并列内容" in ANALYSIS_SYSTEM


def test_analysis_system_timestamps_and_coverage():
    assert "HH:MM:SS" in ANALYSIS_SYSTEM, "必须说明 ≥1h 用 HH:MM:SS 标准格式（P2-3）"
    assert "第一条字幕行首的时间戳" in ANALYSIS_SYSTEM
    assert "整个时间轴完整覆盖" in ANALYSIS_SYSTEM
    assert "2 分钟" not in ANALYSIS_SYSTEM, "2026-08-18：除 20000/1000 字外不加数值硬限制"


def test_analysis_system_split_contract():
    """任务B 已删（2026-08-18 用户裁定：一次对话直接产出最终粒度）；
    拆分语义并入提纲契约。"""
    assert "切分依据是主题是否切换" in ANALYSIS_SYSTEM
    assert "单一主线不拆" in ANALYSIS_SYSTEM
    assert "长时段必须按子主题拆分" in ANALYSIS_SYSTEM  # 2026-08-19 长场次单话题问题
    assert "相互独立子主题" in ANALYSIS_SYSTEM


def test_analysis_system_two_level_expansion():
    # R3（任务C → 详细文档契约）：两层结构（要点标题 + 缩进论据）、格式契约、不照搬字幕
    assert "## [开始 - 结束] 标题" in ANALYSIS_SYSTEM
    assert "**核心观点**" in ANALYSIS_SYSTEM
    assert "要点标题" in ANALYSIS_SYSTEM
    assert "论据" in ANALYSIS_SYSTEM
    assert "独立成句" in ANALYSIS_SYSTEM
    assert "用自己的话重新" in ANALYSIS_SYSTEM
    assert "禁止照搬原句" in ANALYSIS_SYSTEM
    # v10：ASR 纠错指令（同音字/误听错误按上下文纠正，不照抄错误原词）
    assert "同音/错别字" in ANALYSIS_SYSTEM
    assert "按上下文纠正" in ANALYSIS_SYSTEM
    assert "不要凭空改动" in ANALYSIS_SYSTEM
    # v6：篇幅弹性（由信息量决定，复杂多说、简单少说）
    assert "篇幅按信息量" in ANALYSIS_SYSTEM
    # v11：纯社交内容不写进论据（感谢上舰/礼物、恭喜、欢迎送别、提醒进群、
    # 点歌回应、求点赞）——实测 v10 未遵守，话题内夹带社交细节展开
    assert "不写纯社交内容" in ANALYSIS_SYSTEM
    assert "感谢上舰" in ANALYSIS_SYSTEM
    assert "提醒进群" in ANALYSIS_SYSTEM
    assert "点歌回应" in ANALYSIS_SYSTEM
    assert "求点赞" in ANALYSIS_SYSTEM
    # v11：无有效信息话题不写要点（禁止"无实质内容"自述的语义已由"不写要点"覆盖）
    assert "核心观点写" in ANALYSIS_SYSTEM and "无实质内容" in ANALYSIS_SYSTEM

    # v11：时间边界纪律——只展开本话题时间范围内内容（防相邻话题串写）
    assert "只写本话题时间范围" in ANALYSIS_SYSTEM
    assert "相邻话题" in ANALYSIS_SYSTEM


def test_analysis_system_no_info_topics_include_livestream_selling():
    # R4（v4/v5）：直播带货/商品推销/卖货清单归入无有效信息话题（任务C 不输出要点）
    assert "无有效信息话题" in ANALYSIS_SYSTEM
    assert "直播带货" in ANALYSIS_SYSTEM
    assert "商品推销" in ANALYSIS_SYSTEM
    assert "卖货" in ANALYSIS_SYSTEM and "清单" in ANALYSIS_SYSTEM
    assert "不写要点" in ANALYSIS_SYSTEM
    assert "只留标题" in ANALYSIS_SYSTEM
    # v5：带货类话题即使包含商品/价格推销信息也不输出要点（dry-run 实测 LLM 未遵守 v4）
    assert "即使含商品推荐/价格" in ANALYSIS_SYSTEM
    # v5：切分取向——带货片段合并为单个"直播带货"话题，不按商品拆碎
    assert "合并为一个" in ANALYSIS_SYSTEM and "直播带货" in ANALYSIS_SYSTEM
    assert "不按商品逐个拆" in ANALYSIS_SYSTEM


def test_analysis_system_topic_granularity():
    # v8：话题粒度硬约束——浅聊几句不算独立话题（聊天中随口聊到的多个话题
    # 合并归入"闲聊"），不足 2 分钟的话题并入相邻话题（实测 79 个话题导致
    # TOC 1000 字放不下标题只剩时间戳），同主线内互动碎片不单独开话题
    assert "浅聊几句" in ANALYSIS_SYSTEM
    assert "并入相邻或" in ANALYSIS_SYSTEM and "闲聊" in ANALYSIS_SYSTEM
    assert "话题不宜过短" in ANALYSIS_SYSTEM
    assert "并入相邻话题" in ANALYSIS_SYSTEM


def test_toc_contract_in_analysis_system():
    # TOC 压缩调用已删（2026-08-18 用户裁定：分析任务已检查字数）；
    # 目录评论格式与 1000 字上限并入分析规则文件
    assert "目录评论" in ANALYSIS_SYSTEM
    assert "1000 字" in ANALYSIS_SYSTEM


def test_golden_srt_anchored_text_has_hhmmss():
    """黄金 SRT 快照：超 1h 段锚文本时间戳必须是 HH:MM:SS（P2-3）。"""
    entries = parse_srt(FIXTURES / "golden_stream.srt")
    assert entries, "黄金 SRT 快照解析失败"
    text = entries_to_anchored_text(entries)
    assert "[1:00:00]" in text
    assert "[00:38]" in text, "1h 内时间段保持 MM:SS"


def test_analysis_system_background_check_contract():
    """v17（2026-11-15 用户裁定）：直播是实时事件的评论，模型不懂背景就只能逐句转写。
    这是提示不是工序：查哪些、查几次由模型自己判断。"""
    assert "背景（不懂就查）" in ANALYSIS_SYSTEM
    assert "web_search_exa" in ANALYSIS_SYSTEM
    assert "自己判断" in ANALYSIS_SYSTEM
    assert "观点和判断仍然只来自主播" in ANALYSIS_SYSTEM
    assert "不要编" in ANALYSIS_SYSTEM
    # 数字量级：3700 万美元那类不可能的数不能原样当事实写
    assert "主播口误" in ANALYSIS_SYSTEM and "存疑" in ANALYSIS_SYSTEM
    # 不再是强制工序（没有 background.md、没有第 0 步）
    assert "background.md" not in ANALYSIS_SYSTEM
    assert "0. **背景核对**" not in ANALYSIS_SYSTEM


def test_analysis_system_staged_workflow_contract():
    """v16（2026-10-20 用户裁定）：借鉴长视频分节写——先 plan、分段写 parts、
    拼装、核心判断最后写、循环内跑校验器；分节粒度不写死。"""
    assert "工作流程（推荐" in ANALYSIS_SYSTEM
    assert "plan.md" in ANALYSIS_SYSTEM
    assert "parts/" in ANALYSIS_SYSTEM
    assert "cat parts/*.md" in ANALYSIS_SYSTEM
    assert "任务消息给出的工作区" in ANALYSIS_SYSTEM
    assert "两位数序号" in ANALYSIS_SYSTEM
    assert "全部话题节写完后回看全片再总结" in ANALYSIS_SYSTEM
    assert "跑任务消息给出的校验命令，直到 0 error" in ANALYSIS_SYSTEM
    assert "不要通读一遍后一次性成文" in ANALYSIS_SYSTEM
    assert "修复后重新核对再交付" in ANALYSIS_SYSTEM
    assert "时间轴完整覆盖" in ANALYSIS_SYSTEM
    # 粒度由素材决定，不写死节数/分钟数
    assert "不设固定分钟数" in ANALYSIS_SYSTEM
    assert "素材不适合时可以自行调整" in ANALYSIS_SYSTEM


def test_analysis_system_drops_numeric_prescriptions():
    """v16：数字型细则改目标描述（用户裁定：模型很强，规则太细会限制发挥）；
    平台/解析硬限制（1000/20000 字、覆盖、格式）必须保留。"""
    for removed in ("4-10 字", "3-5 条", "40 分钟", "80 行", "1-2 条"):
        assert removed not in ANALYSIS_SYSTEM, f"数字型细则应已删除: {removed}"
    assert "1000 字" in ANALYSIS_SYSTEM
    assert "20000 字" in ANALYSIS_SYSTEM
    assert "整个时间轴完整覆盖" in ANALYSIS_SYSTEM


def test_output_requires_strict_json():
    """v9 禁代码块（裸 LLM 防御）→ v14 删除（agent 用 write 工具写文件，无此问题）；
    单产物方案（方案 B）：无 JSON 产物，契约由文档格式保证。"""
    assert "后续按此格式解析" in ANALYSIS_SYSTEM
