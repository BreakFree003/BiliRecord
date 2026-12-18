"""录播生命周期的状态机:stage 词汇表 / 合法转移 / 终态 / 退出码的**唯一来源**。

把「终态」写在多处就会漂，而且漂的方式很贵：一个 stage 在一处被当成终态、在另一处
又不在早退集合里(或反之),它就会被每一轮自动流程重新拾起、终态标记被入口重置抹掉,
后面所有基于 stage 的守卫全部失效(见 [state.md](../../docs/spec/state.md) 记的那次
`article_rejected` 事故)。所以这里只做一件事：把判定收成一份，别处派生。

本模块只放**判定**,不做 IO:
- `STAGE_SPECS`:词汇表(名字 → 人话说明 + 下一步 + 标志位)。
- `DONE_STAGES` / `HUMAN_GATED` / `AUTO_RETRY` / `PUBLIC_VIDEO_STAGES`:从词汇表派生,
  别处一律 import,不要再手写集合字面量。
- `check_transition(src, dst)`:转移合法性。必须成立的硬规则是**人工闸门状态
  (`HUMAN_GATED`)不得被自动流程重置回 `pending`**;`done` 的出边只有四条:
  复审退回(`article_rejected` 存量)、清理(`cleaned`)、存量合集兜底
  (`season_pending`,新版不再写)、人工原地重发笔记(`note_attached`,人工工具写)。
  兜底终态(`article_fallback_*`)不再从 `done` 进入:文章发布后不再自动复查。
- `explain(meta)`:把一份 meta 翻译成「现在在哪 / 谁该动手 / 下一步做什么」,
  供 `python -m bilirec --status` 用。

「下一次运行」在文案里指两种触发：录制钩子（一场录完立刻跑），以及 daemon 里的
`post/scanner.py` 定时扫描（每 `scan_interval_seconds` 扫一次 record_dir，补跑没被
钩子触发的场次、按退避重试自动可重试的失败）。两者走同一个 `workflow.run`。
"""

import os
from dataclasses import dataclass

STRICT_ENV = "BILIREC_STATE_STRICT"

# B 站稿件 state=-16：转码失败（文件时间轴/容器坏）。重等不会变，重传同一个
# bvid 也不会好。只认这一种有明确语义的失败，不要反过来按 state 枚举猜「哪些在等」。
TRANSCODE_FAILED_STATE = -16


@dataclass(frozen=True)
class Stage:
    """一个 stage 的完整语义。标志位各有各的用途，勿合并:

    - `auto_retry`:下一次运行还会自动拾起它(`pending` 是重入点，候选扫描只排除 done)。
    - `needs_human`:自动流程不得再推进它，只能人工处置(入口守卫 + 不重复通知)。
    - `terminal`:候选扫描与入口跳过的判据(`DONE_STAGES`)。**备注 `auto_retry=False` 不等于
      已完成**:`note_rejected` / `article_rejected` 要人工,`cleaned` / `unusable_ts` 是收尾,
      它们都不进 `DONE_STAGES`。
    - `video_public`:视频已在 B 站**公开**(过了审核闸门),本地 flv 可从 B 站下回来。
      清理据此决定「能不能删」——只标在审核之后的阶段上,别标 `analyzed`
      (审核中被退回也停在它)或 `uploaded`(刚传完、还没审)。
    - `exit_code`:失败终态对应的进程退出码(hook 侧 ABI,改动等于改对外契约)。
    """

    name: str
    label: str
    next_step: str = ""
    auto_retry: bool = True
    needs_human: bool = False
    terminal: bool = False
    video_public: bool = False
    exit_code: int | None = None


STAGE_SPECS = (
    Stage("pending", "已入队，尚未开始", "无需操作：流水线会自动推进"),
    Stage("transcribing", "转录中"),
    Stage("transcribed", "转录完成"),
    Stage(
        "transcribe_failed",
        "转录失败",
        "下一次运行自动重试；连续失败查 ASR 模型是否可加载(mlx-qwen3-asr)",
        exit_code=5,
    ),
    Stage("analyzing", "pi 分析中"),
    Stage("analyzed", "分析完成"),
    Stage(
        "analyze_failed",
        "分析失败",
        "下一次运行自动重试；连续失败的原因只在日志里"
        "(meta.errors 恒为空):grep '分析失败' 日志(launchd 是 ~/Library/Logs/bilirec-record.log)",
        exit_code=2,
    ),
    Stage(
        "uploaded",
        "已上传，等审核/翻公开",
        "自动复查审核/翻公开；要立刻复查跑 `python -m bilirec ops run <flv> --apply`"
        "（已公开可跑 `python -m bilirec ops run --step publish <flv> --apply`）",
    ),
    Stage(
        "upload_failed",
        "投稿失败",
        "下一次运行自动重传(仅当 meta 无 bvid 时);连续失败查 cookies、网络与风控拦截",
        exit_code=6,
    ),
    Stage(
        "video_rejected",
        "视频稿件在 B 站不可用（审核退回 / 转码失败）",
        "按退回原因处置；转码失败（state=-16）先查时间轴、重建后重投。"
        "改后重投先删掉 B 站旧稿并跑 "
        "`python -m bilirec ops state unset <flv> bvid avid cid --apply`，"
        "再跑 `python -m bilirec ops state set <flv> stage=analyzed --apply`，"
        "然后跑 `python -m bilirec ops run <flv> --apply`；过审后用 "
        "`python -m bilirec.post.admin` 补附属段（合集/目录/字幕）。",
        auto_retry=False,
        needs_human=True,
    ),
    Stage(
        "note_attached",
        "笔记已附着，笔记环节处理中",
        "无需操作：笔记提交后即发飞书文档，下一轮会补查状态并补发没发成的文档",
        video_public=True,
    ),
    Stage(
        "note_pending",
        "笔记未确认公开，飞书文档也没发成功(审核中 / 配额受限 / 接口异常 / 飞书没发出去)",
        "自动重试：下一轮只复查状态 + 发飞书文档，不重投 B 站笔记",
        video_public=True,
    ),
    Stage(
        "note_fallback_published",
        "笔记没公开(或压根没建成),全文已发飞书文档且链接已进评论区",
        "无需操作；要读全文点评论区那条飞书链接(meta.note_fallback_url 是同一条);"
        "外人打不开就是没设成公开链接，去飞书文档的分享设置里打开外部分享",
        auto_retry=False,
        terminal=True,
        video_public=True,
    ),
    Stage(
        "note_rejected",
        "笔记审核不通过(存量终态，新版流水线不再写入)",
        "新版流程里笔记没公开就发飞书兜底，不再改原文重投；存量场次按 pub_reason "
        "改标题/目录/封面后跑 `python -m bilirec.post.admin note publish <flv> "
        "--apply --update-meta` 重发（meta 已有 note_id 时先跑 "
        "`python -m bilirec ops state unset <flv> note_id --apply`）；也可清 note_id 后跑 "
        "`python -m bilirec ops state set <flv> stage=note_attached --apply`，"
        "再跑 `python -m bilirec ops run --step publish <flv> --apply`",
        auto_retry=False,
        needs_human=True,
    ),
    Stage(
        "note_failed",
        "笔记发布失败",
        "下一次运行自动重试；连续失败查 79501(字数超限)/ 79508(残留笔记)",
    ),
    Stage(
        "subtitle_failed",
        "字幕上传失败(存量：新版不再写)",
        "存量场次重跑一次会按新口径跳过字幕、直接收尾，不需要人工",
        video_public=True,
    ),
    Stage(
        "season_pending",
        "合集未加成功(存量：新版不再写)",
        "存量场次重跑一次会按新口径只通知，不再为合集单独重试",
        video_public=True,
    ),
    Stage(
        "article_pending",
        "专栏配额受限",
        "自动重试：等到次日 00:01(北京)配额重置后重发",
    ),
    Stage("article_auditing", "专栏文章审核中", "自动复查：过审与被退回都会通知"),
    Stage(
        "article_audit_failed",
        "文章审核未收敛(超时 / 缺 dyn_rid)",
        "下一次运行自动复查；缺 dyn_rid 时需人工到 B 站确认是否已发布",
    ),
    Stage(
        "article_failed",
        "专栏发布失败",
        "下一次运行自动重试；连续失败查 cookies 与 WAF 412",
    ),
    Stage(
        "article_fallback_pending",
        "文章没过审，飞书兜底还没发成",
        "自动重试：下一轮只补发飞书文档 / 动态，不复查审核、不重投文章"
        "(文档已建时只补动态，见 meta.article_fallback_url);"
        "要立刻补可跑 `python -m bilirec ops run --step publish <flv> --apply`",
    ),
    Stage(
        "article_rejected",
        "文章未过审(存量终态，新版流水线不再写入)",
        "新版流程没过审就自动发飞书兜底(成了 article_fallback_published，"
        "没成 article_fallback_pending)；存量场次先跑 "
        "`python -m bilirec ops state set <flv> stage=article_auditing --apply`，"
        "再跑 `python -m bilirec ops run --step publish <flv> --apply` 补发；"
        "要改正文重投先跑 `python -m bilirec ops state unset <flv> article_id --apply`"
        " 再按这两步重投",
        auto_retry=False,
        needs_human=True,
    ),
    Stage(
        "article_fallback_published",
        "文章未过审，全文已发飞书文档且链接已发动态",
        "无需操作；要读全文点动态里的飞书链接(meta.article_fallback_url 是同一条)；"
        "外人打不开就是没设成公开链接，去飞书文档的分享设置里打开外部分享",
        auto_retry=False,
        terminal=True,
    ),
    Stage(
        "done",
        "已完成",
        "无需操作；文章若要处理 B 站的事后复审退回，以站内通知为准人工处置",
        auto_retry=False,
        terminal=True,
        video_public=True,
    ),
    Stage(
        "unusable_ts",
        "会员直播 .ts 段无法解码，已永久删除",
        "无需操作：文件已删除，内容不可恢复",
        auto_retry=False,
    ),
    Stage(
        "cleaned",
        "已完成且 flv 已被清理",
        "已标记清理：flv 若还在，跑 `python -m bilirec ops dismiss <flv> --apply` 收尾"
        "（或等 cleanup 下一轮补删）",
        auto_retry=False,
    ),
)

STAGE_SPECS_BY_NAME = {s.name: s for s in STAGE_SPECS}
STAGES = frozenset(STAGE_SPECS_BY_NAME)

# 以下集合一律派生，不要再手写第二份(手写过的两份已经漂过一次)。
DONE_STAGES = frozenset(n for n, s in STAGE_SPECS_BY_NAME.items() if s.terminal)
HUMAN_GATED = frozenset(n for n, s in STAGE_SPECS_BY_NAME.items() if s.needs_human)
AUTO_RETRY = frozenset(n for n, s in STAGE_SPECS_BY_NAME.items() if s.auto_retry)
PUBLIC_VIDEO_STAGES = frozenset(
    n for n, s in STAGE_SPECS_BY_NAME.items() if s.video_public
)
EXIT_CODES = {n: s.exit_code for n, s in STAGE_SPECS_BY_NAME.items() if s.exit_code}

# 人工闸门状态里**唯一**允许的自动流程前进：发布后复审退回(`done` 不再是安全落脚点)。
# 其余出自人工闸门的边都由人工工具写(直接改 stage),不在此表里表达。
# 附属段(等审核 → 合集 → 目录评论 → 笔记 → 字幕)的合法落点：上传一结束就进这条链
_ATTACHMENTS = frozenset(
    {
        "note_attached",
        "note_pending",
        "note_rejected",
        "note_failed",
        "note_fallback_published",
        "subtitle_failed",
        "season_pending",
        "done",
        "article_pending",
        "article_auditing",
        "article_audit_failed",
        "article_failed",
        "upload_failed",
        # 等审核那一轮发现稿件被退回(上传已成功、bvid 已有)
        "video_rejected",
    }
)

_EDGES = {
    # 主流程(逐条对应 docs/post-pipeline.md 的链路)
    "transcribing": frozenset({"transcribed", "transcribe_failed"}),
    # transcribed → analyze_failed：分析在开跑前就失败（配置停用 / 锚文本建不出来），
    # 没有经过 analyzing 是真实路径，别逼着先写一个假的 analyzing。
    "transcribed": frozenset({"analyzing", "analyzed", "analyze_failed", "upload_failed"}),
    "analyzing": frozenset({"analyzed", "analyze_failed"}),
    # analyzed → article_rejected / done:已发布文章被复查那一轮，入口重置成 pending→…→analyzed
    # 之后才轮询站内消息，当场退回/过审都从 analyzed 落笔(不是从 article_auditing)。
    "analyzed": _ATTACHMENTS
    | {
        "article_rejected",
        "article_fallback_pending",
        "article_fallback_published",
        "done",
    },
    "note_attached": frozenset(
        {
            "note_pending",
            "note_fallback_published",
            "note_rejected",
            "note_failed",
            "done",
            "subtitle_failed",
            "season_pending",
        }
    ),
    "note_pending": frozenset(
        {
            "note_rejected",
            "note_fallback_published",
            "note_attached",
            "note_failed",
            "done",
            "subtitle_failed",
        }
    ),
    # note_failed 是网络异常/响应为空时的可重试态：下一轮可能补发成功(→note_attached/
    # done)、也可能走飞书兜底或落到人工,不能只有 season_pending 一条边。
    "note_failed": frozenset(
        {
            "note_attached",
            "note_pending",
            "note_fallback_published",
            "done",
            "subtitle_failed",
            "season_pending",
        }
    ),
    # 退回是人工闸门：出边只有人工恢复(清闸续跑附属段)与人工决定后的清理。
    # 清闸写 analyzed 而不是 pending —— reset 成 pending 会抹掉「曾被退回」这件事。
    "video_rejected": frozenset({"analyzed", "cleaned"}),
    "subtitle_failed": frozenset(
        {"season_pending", "note_pending", "note_rejected", "note_fallback_published",
         "note_failed", "done"}
    ),
    "upload_failed": frozenset({"season_pending"}),
    # 上传轨翻公开成功后先落 uploaded（publish.py 写入），publish 再从 uploaded 写 done/附件段
    "pending": frozenset({"uploaded"}),
    "season_pending": frozenset(
        {
            "done",
            "note_attached",
            "note_pending",
            "note_rejected",
            "note_fallback_published",
            "note_failed",
            "subtitle_failed",
        }
    ),
    "article_auditing": frozenset(
        {
            "done",
            "article_rejected",
            "article_audit_failed",
            "article_fallback_pending",
            "article_fallback_published",
        }
    ),
    # 1800s 超时之后才拿到退回收据也是真实路径:复查那一轮从这里落到兜底
    "article_audit_failed": frozenset(
        {
            "article_auditing",
            "done",
            "article_rejected",
            "article_fallback_pending",
            "article_fallback_published",
        }
    ),
    "article_pending": frozenset({"article_auditing", "article_failed"}),
    "article_failed": frozenset({"article_auditing"}),
    # 人工入口写的边(`_do_upload` 薄壳 / 人工命令 / cleanup):只在人
    # 显式调用时出现，不是自动流程的路径。列全是为了让这张表成为「全部合法写入」
    # 的完整一份;`→ pending` 那条硬规则对它们照样生效(见 check_transition)。
    "uploaded": _ATTACHMENTS | {"season_pending"},
    "note_rejected": frozenset({"done", "note_attached", "note_fallback_published"}),
    # cleanup 删除 flv 后写 cleaned（判据见 cleanup._is_deletable，不止终态）
    "note_fallback_published": frozenset({"cleaned", "season_pending", "note_attached"}),
    "article_rejected": frozenset(
        {
            "article_auditing",
            "article_failed",
            "article_audit_failed",
            # 人工补发兜底:存量退回场次从来没兜底过,人跑一次把文档 / 动态补上
            "article_fallback_published",
        }
    ),
    # 兜底没发成:下一轮自动重试(与 note_pending 同语义),成功即终态
    "article_fallback_pending": frozenset({"article_fallback_published"}),
    # 兜底终态的两条真实出边:cleanup 删 flv 后写 cleaned;
    # 人工改正文重投后写 article_auditing(重投前会清掉旧的兜底字段)
    "article_fallback_published": frozenset({"cleaned", "article_auditing"}),
    # done → note_attached:人工入口原地重发笔记
    "done": frozenset(
        {
            "article_rejected",
            "cleaned",
            "season_pending",
            "note_attached",
        }
    ),
}

# 手动薄壳(`_do_upload`)专用标记：任何非终态都可以直接进，不参与自动流程判定。
# 生产主流程不写它，留着是为了认存量 meta。
_MANUAL_TARGETS = frozenset({"uploaded"})

# 平台审核退回可在任一处理阶段被发现（上传线程先记录、主线程再落 stage）。
# 这些来源都允许 → video_rejected；不补进 _EDGES 的逐条表，避免只补半张表。
_REJECTABLE = frozenset(
    {
        "pending",
        "transcribing",
        "transcribed",
        "analyzing",
        "transcribe_failed",
        "analyze_failed",
        "upload_failed",
        "analyzed",
        # 附件段/人工薄壳也可能在 ensure_public 等审核时才发现退回；这些来源同样
        # 必须能落人工闸门，否则严格模式下会抛 StateViolation。
        "uploaded",
        "note_attached",
        "note_pending",
        "subtitle_failed",
        "season_pending",
    }
)


class StateViolation(RuntimeError):
    """`BILIREC_STATE_STRICT=1` 时的非法转移。"""


def strict():
    return os.environ.get(STRICT_ENV, "") == "1"


def describe(stage):
    """stage → 人话说明(未登记或类型异常返回 None)。"""
    spec = STAGE_SPECS_BY_NAME.get(stage) if isinstance(stage, str) else None
    return spec.label if spec else None


UPLOAD_NEED_MANUAL_STEP = (
    "投稿被 B 站按业务码拒绝（参数错误 / 风控 / 违规），同一份输入重试不会有"
    "不同结果：先看日志里的 code 与 body，修正配置或正文后跑 "
    "`python -m bilirec ops marker clear <flv> upload_need_manual --apply` 清掉标记，"
    "再跑 `python -m bilirec ops run <flv> --apply`"
)

ARTICLE_NEED_MANUAL_STEP = (
    "文章已提交但响应缺 dyn_rid(拿不到文章 ID):到 B 站创作中心确认这篇是否真的发出去了;"
    "发出去了就跑 `python -m bilirec ops state set <flv> article_id=12345 --apply`"
    "(12345 换成实际文章 ID)，再跑 `python -m bilirec ops run <flv> --apply` 复查审核;"
    "确认没发出就跑 `python -m bilirec ops confirm <flv> --apply` 重置文章待人工态，"
    "再跑 `python -m bilirec ops run <flv> --apply`。"
    "若已把该主播改回 video 模式，同样先跑 `python -m bilirec ops confirm <flv> --apply`"
)


def needs_manual(meta):
    """这份 meta 现在只能人工推进?

    三类情况合并成一处判定，因为都不该被自动流程碰:
    - stage 落在人工闸门里(终态 / 待人工处置);
    - 上传超过 60 分钟已停止(`upload_timeout` 粘性标记):可能服务端已建稿,
      不能下一轮自动重传;
    - **文章已提交但拿不到 ID**:那一轮既没写 article_id,也没留下可轮询的 id。
      stage(`article_audit_failed`)会被下一轮入口重置，所以认的是粘性标记
      `article_need_manual`;**存量 meta 没有这个标记**,只能靠入口那一刻还能读到的
      原始 stage 认出来 —— 否则每轮都会再发一篇真文章。
    """
    meta = meta or {}
    stage = meta.get("stage")
    if is_human_gated(stage):
        return True
    if meta.get("upload_timeout"):
        return True
    if meta.get("upload_need_manual"):
        return True
    return not meta.get("article_id") and (
        bool(meta.get("article_need_manual")) or stage == "article_audit_failed"
    )


NOTE_LOCKED_STEP = (
    "笔记已锁定(pub_status=4):没有重发脚本入口(两个脚本都只收 3),"
    "锁定后连续重投会升级 —— 先停手取证(pub_reason + 站内消息),再决定申诉/换选题/放弃;"
    "决定放弃就跑 `python -m bilirec ops dismiss <flv> --apply` 收尾"
    "——标 cleaned 并删 flv/封面/锚文本/.work,保留 srt/analysis.md/toc.txt/meta"
)

# 人工闸门处理完的提醒(2026-11-15 用户要求):默认不自动删,处理完若不再重投
# 就必须人工收尾,否则 flv 会一直占盘且 cleanup --dry-run 之外没有任何提示。
HUMAN_GATE_DELETE_HINT = (
    "处理完(或决定不再重投)跑 `python -m bilirec ops dismiss <flv> --apply` 收尾"
    "——标 cleaned 并删 flv/封面/锚文本/.work,保留 srt/analysis.md/toc.txt/meta;"
    "cleanup 默认不删人工闸门"
)

UPLOAD_TIMEOUT_STEP = (
    "上传超过 60 分钟已停止：先到 B 站创作中心确认是否已有稿件；"
    "确认没有就跑 `python -m bilirec ops confirm <flv> --apply` 清掉 upload_timeout，"
    "再跑 `python -m bilirec ops run <flv> --apply`；"
    "已有稿件就先跑 `python -m bilirec ops confirm <flv> --apply` 清掉 upload_timeout，"
    "再跑 `python -m bilirec ops state set <flv> bvid=... avid=... cid=... --apply` "
    "补齐稿件三件套(已有就跳过)，然后跑 "
    "`python -m bilirec ops run --step publish <flv> --apply` 补附属段"
    "(提示稿件还没翻公开时先跑 `python -m bilirec ops run --step upload <flv> --apply` "
    "复查审核并翻公开)；不要了就跑 `python -m bilirec ops dismiss <flv> --apply` 收尾"
)


HOLD_NEXT_STEP = {
    "toc_attempt_unknown": (
        "先到评论区确认目录评论是否已发出：没发就跑 "
        "`python -m bilirec ops confirm <flv> --apply` 清掉 toc_attempted 等标记，"
        "再跑 `python -m bilirec ops run --step publish <flv> --apply` 补发；"
        "已发就跑 `python -m bilirec ops state set <flv> toc_rpid=<rpid> toc_hash=<md5> --apply`"
        "（md5 取 toc.txt 的 md5），再跑 `python -m bilirec ops confirm <flv> --apply` 清标记；"
        "置顶没生效就跑 `python -m bilirec.post.admin reply top <flv> <rpid> --apply` 补置顶"
    ),
    "public_flip_ineffective": (
        "到 B 站创作中心确认可见范围并确保稿件已公开，然后跑 "
        "`python -m bilirec ops confirm <flv> --apply` 清掉翻公开结果未知标记与 hold，"
        "再跑 `python -m bilirec ops run --step publish <flv> --apply`；"
        "若提示稿件还没翻公开，先跑 "
        "`python -m bilirec ops run --step upload <flv> --apply` 复查/翻公开后再 publish"
    ),
    "note_missing_id": (
        "到 B 站创作中心确认笔记是否已发出：已发就跑 "
        "`python -m bilirec ops state set <flv> note_id=<note_id> --apply`，"
        "再跑 `python -m bilirec ops confirm <flv> --apply` 清掉 hold 与提交标记，"
        "然后跑 `python -m bilirec ops run --step publish <flv> --apply` 复查；"
        "没发就跑 `python -m bilirec ops confirm <flv> --apply` 清标记，"
        "再跑 `python -m bilirec ops run --step publish <flv> --apply` 重发"
    ),
    "note_ambiguous": (
        "先到 B 站创作中心/空间确认哪篇笔记是本场的：确认后跑 "
        "`python -m bilirec ops state set <flv> note_id=<note_id> --apply`，"
        "再跑 `python -m bilirec ops confirm <flv> --apply`，然后跑 "
        "`python -m bilirec ops run --step publish <flv> --apply` 复查；"
        "若是重复笔记就删掉多余的（`python -m bilirec.post.admin note delete <flv> <note_id> --apply`），"
        "再跑 `python -m bilirec ops confirm <flv> --apply` 和 "
        "`python -m bilirec ops run --step publish <flv> --apply` 重投"
    ),
    "fallback_comment_attempt_unknown": (
        "到视频评论区确认飞书链接评论是否已发出：已发就跑 "
        "`python -m bilirec ops state set <flv> note_fallback_comment_rpid=<rpid> --apply`，"
        "再跑 `python -m bilirec ops confirm <flv> --apply` 清标记与 hold；"
        "没发就跑 `python -m bilirec ops confirm <flv> --apply` 清标记，"
        "再跑 `python -m bilirec ops run --step publish <flv> --apply` 补发"
    ),
    "article_fallback_dyn_attempt_unknown": (
        "到 B 站动态确认飞书链接动态是否已发出：没发就跑 "
        "`python -m bilirec ops confirm <flv> --apply` 清标记与 hold，"
        "再跑 `python -m bilirec ops run --step publish <flv> --apply` 补发；"
        "已发就跑 `python -m bilirec ops state set <flv> stage=article_fallback_published --apply`，"
        "再跑 `python -m bilirec ops confirm <flv> --apply` 清标记与 hold"
    ),
}


def hold_next_step(wait_reason):
    """hold 的 wait_reason 是已知机器码时 → 可执行的处置步骤；否则返回空串。"""
    return HOLD_NEXT_STEP.get(wait_reason, "")


def manual_next_step(meta):
    """需要人工时该做什么(具体标记/状态优先于 stage 的通用文案)。

    人工闸门的状态永远不自动删 flv,所以这一步要带上「处理完用 ops dismiss 收尾」。
    """
    meta = meta or {}
    stage = meta.get("stage")
    if not meta.get("article_id") and (
        meta.get("article_need_manual") or stage == "article_audit_failed"
    ):
        step = ARTICLE_NEED_MANUAL_STEP
    elif meta.get("upload_need_manual"):
        step = UPLOAD_NEED_MANUAL_STEP
    elif meta.get("upload_timeout"):
        step = UPLOAD_TIMEOUT_STEP
        if stage in ("transcribe_failed", "analyze_failed"):
            step += f"；另外当前 stage={stage}，该失败也要先处理"
    elif stage == "video_rejected" and meta.get("video_reject_state") == TRANSCODE_FAILED_STATE:
        step = (
            f"B 站转码失败(state={TRANSCODE_FAILED_STATE})：先检查源文件是否可正常播放，"
            "必要时重新录制后再重投；删掉 B 站坏稿后跑 "
            "`python -m bilirec ops state unset <flv> bvid avid cid --apply`，"
            "再跑 `python -m bilirec ops state set <flv> stage=analyzed --apply`，"
            "然后跑 `python -m bilirec ops run <flv> --apply`，别只清 stage"
        )
    elif stage == "note_rejected" and meta.get("note_pub_status") == 4:
        step = NOTE_LOCKED_STEP
    else:
        step = next_step(stage)
    if is_human_gated(stage) and "ops dismiss" not in step:
        step = step.rstrip("。") + "；" + HUMAN_GATE_DELETE_HINT
    return step


def next_step(stage):
    """stage → 「下一步做什么」(未登记返回补登记提示)。"""
    spec = STAGE_SPECS_BY_NAME.get(stage) if isinstance(stage, str) else None
    return spec.next_step if spec else "补登记到 bilirec/post/state.py"


def is_known(stage):
    return isinstance(stage, str) and stage in STAGES


def is_human_gated(stage):
    return isinstance(stage, str) and stage in HUMAN_GATED


def check_transition(src, dst):
    """返回不合法原因列表(空 = 合法)。

    `src is None`(meta 还没有 stage / 旧存量 meta)不校验边，只校验词汇表:
    首次写入必然是从「无」开始，拿它当非法转移只会产生噪声。
    """
    if not is_known(dst):
        return [f"stage {dst!r} 未在 bilirec/post/state.py 登记(新加的 stage 必须登记,--status 才认得)"]
    if src is None or src == dst:
        return []
    if not is_known(src):
        # 存量 meta 里可能有已消失的 stage 值(历史版本写的),不因它拦住新写入
        return []
    if dst == "cleaned":
        # 清理是「flv 已不存在」这个事实的落点,不是流程推进:任何 stage 都可能被
        # cleanup 删掉(冻结的可重试态 / 人工闸门)或人工删掉。真正的闸门是
        # cleanup._is_deletable 的判据与人工决定,不在状态图上 —— 在这里要求每条边
        # 都登记,只会逼着人事后补一堆同义边。
        return []
    if dst == "video_rejected" and src in _REJECTABLE:
        # 平台退回可能在转录/分析/上传任一阶段被发现；stage 由主线程 finalize。
        return []
    if dst in _EDGES.get(src, frozenset()):
        return []
    if src == "pending" and dst in AUTO_RETRY:
        # pending 是恢复点：每轮把 stage 重置回这里，再按已有产物跳到
        # transcribing / transcribed / analyzed 等恢复点(缓存命中就跳)。
        return []
    if dst == "pending" and src in AUTO_RETRY:
        return []  # 反过来也是同一件事：可自动重试的 stage 会被下一轮重置回 pending
    if dst == "pending":
        return [
            f"{src} 是人工闸门/终态，自动流程不得把它重置为 pending"
            "(会抹掉终态标记并重跑整条链路；人工处置先看 docs/post-pipeline.md 的运维一节)"
        ]
    if dst in _MANUAL_TARGETS and src not in DONE_STAGES:
        return []
    return [f"{src} → {dst} 不在状态机图里(若是新增的合法路径，请补 bilirec/post/state.py 的 _EDGES)"]


def explain(meta):
    """把一份 meta 翻译成可读的状态说明(`--status` / admin 用)。"""
    meta = meta or {}
    stage = meta.get("stage")
    spec = STAGE_SPECS_BY_NAME.get(stage) if isinstance(stage, str) else None
    return {
        "stage": stage,
        "label": spec.label if spec else "(未登记的 stage:代码写了但没进词汇表)",
        "next_step": spec.next_step if spec else "补登记到 bilirec/post/state.py,否则所有派生集合都漏掉它",
        "terminal": bool(spec and spec.terminal),
        "auto_retry": bool(spec and spec.auto_retry),
        # 未登记的 stage 一律当成需人工：宁可让人看一眼，也不能让 agent 读成「已完成、无事」
        "needs_human": bool(spec.needs_human) if spec else True,
        "unknown": spec is None,
        "exit_code": spec.exit_code if spec else None,
        "history": list(meta.get("stage_history") or []),
        "violations": list(meta.get("stage_violations") or []),
    }
