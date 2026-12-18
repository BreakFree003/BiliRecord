import configparser
import sys
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "bilirec"
CONFIG_PATH = CONFIG_DIR / "post.conf"

DEFAULTS = {
    "asr_bin": "",
    # 转录开关：false 时跳过 ASR 和 AI 分析（分析依赖字幕，没字幕就没得分析），
    # 封面/投稿/发布照常。关掉的是「做不了的功能」，不是「失败」，所以不落失败态、
    # 不排重试、不通知。
    "transcribe_enabled": True,
    "asr_model": "mlx-community/Qwen3-ASR-1.7B-8bit",
    "asr_language": "Chinese",
    "cookies": "",
    "tid": 36,
    "tag": "知识",
    "copyright": 2,
    "title_format": "{name} {room_title} {date} {time}",
    "video_retention_days": 1,
    "candidate_recency_hours": 48,
    "human_gated_retention_days": 0,
    # 过审后是否翻公开：false（默认）时稿件一直停在「仅自己可见」，不再翻，
    # 也不跑附属段（合集/目录评论/笔记/字幕都只在公开稿件上有意义）。
    "public_visible": False,
    "publish_mode": "video",
    "season_id": "",
    "cover_enabled": True,
    # 发布链开关：录制完的后处理默认一路跑到 done；排障时可以单独关掉
    "upload_enabled": True,
    "publish_enabled": True,
    "cleanup_enabled": True,
    "archive_enabled": True,
    # 录制端定时扫描：补跑没被钩子触发的场次、清理与归档
    "scan_enabled": True,
    "scan_interval_seconds": 300,
    "upload_slow_seconds": 1800,
    "upload_timeout_seconds": 3600,
    "pi_bin": "pi",
    "pi_provider": "codebuddy",
    "pi_model": "deepseek-v4.1-flash",
    "pi_thinking": "high",
    "pi_search": True,
    "pi_extension": "",
    "pi_timeout": 1800,
    "pi_retries": 1,
    "pi_session_dir": "",
}

INT_FIELDS = {
    "scan_interval_seconds",
    "upload_slow_seconds",
    "upload_timeout_seconds",
    "tid",
    "copyright",
    "video_retention_days",
    "candidate_recency_hours",
    "human_gated_retention_days",
    "pi_timeout",
    "pi_retries",
}

# 布尔字段必须显式解析：配置读进来都是 str，`"false"` 是真值，
# 直接用 config.get() 判真假会让开关永远为开。
BOOL_FIELDS = {"cover_enabled", "pi_search", "transcribe_enabled",
               "public_visible",
               "upload_enabled", "publish_enabled", "cleanup_enabled",
               "archive_enabled", "scan_enabled"}


def _parse_bool(raw):
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# title_format 支持的占位符（见 TEMPLATE 注释）；加载时按这份集合试渲染。
TITLE_FORMAT_FIELDS = ("name", "room_title", "date", "time")


def title_format_problem(template):
    """试渲染 title_format，返回错误描述；`None` 表示占位符可用。

    占位符写错要到投稿时才炸，而投稿侧会把裸异常兜成可重试、每轮重传整片；
    所以 config 加载时和 build_publish_text 都用这一个判据提前识别。
    """
    try:
        str(template).format(**{key: "" for key in TITLE_FORMAT_FIELDS})
    except (KeyError, IndexError, ValueError, AttributeError) as e:
        return f"{type(e).__name__}: {e}"
    return None


def _fallback_title_format(parser, config):
    """title_format 不可用时的回退值：优先 default 段的合法值，再退 DEFAULTS。"""
    fallback = DEFAULTS["title_format"]
    if "default" in parser:
        try:
            default_value = parser.get("default", "title_format").strip()
        except configparser.NoOptionError:
            default_value = ""
        if default_value and title_format_problem(default_value) is None:
            fallback = default_value
    return fallback


def _check_title_format(parser, config):
    """加载期校验 title_format：写错只告警并回退，不让 daemon 启动即崩。"""
    problem = title_format_problem(config.get("title_format"))
    if problem is None:
        return
    fallback = _fallback_title_format(parser, config)
    print(
        f"警告: title_format={config.get('title_format')!r} 占位符不可用"
        f"（{problem}），已回退 {fallback!r}",
        file=sys.stderr,
    )
    config["title_format"] = fallback

TEMPLATE = """# BiliRecord 后处理配置
[default]
# 转录开关：false 时跳过 ASR 和 AI 分析（分析要读字幕，没字幕就一并跳过），
# 封面/投稿/发布照常跑。关掉的是功能本身，不算失败，所以不落失败态、不重试、不通知。
transcribe_enabled=true
# ASR 可执行文件绝对路径（留空按 PATH 或当前解释器目录找）
asr_bin=
# ASR 模型
asr_model=mlx-community/Qwen3-ASR-1.7B-8bit
# ASR 语言
asr_language=Chinese
# cookies.json 路径
cookies=
# 过审后是否翻公开。false（默认）时稿件投稿后一直是「仅自己可见」，
# 审核通过也不翻，附属段（合集/目录评论/笔记/字幕）一律不跑。
# 要公开就改成 true；已经私有投出去的场次改 true 后 --reprocess 会翻公开再补附属段。
public_visible=false
# 投稿分区（36=知识主分区；171 是游戏-电子竞技，勿用）
tid=36
# 投稿标签
tag=知识
# 转载类型（1=自制 2=转载）
copyright=2
# 标题格式（占位符：{name} {room_title} {date} {time}）
title_format={name} {room_title} {date} {time}
# 产物保留天数（0=关闭整趟清理：flv / 源段 / 附属产物都留在录播目录）。
# 场次终结（done / 笔记或文章兜底已发 / 视频已公开）且文件名日期距今超过
# N×24 小时，就删 flv、源段和临时件，保留 srt/analysis.md/toc/meta。
video_retention_days=1
# 候选扫描只处理最近 N 小时内的录播文件（mtime 距今）；历史残留
# （cut 残留/未收敛的 note_attached 等非 done 老文件）不再被自动拾起
candidate_recency_hours=48
# 人工闸门（视频审核退回 / 文章未过审 / 合并失败）的 flv 保留天数：
# 0=永不自动删（只在 cleanup --dry-run 里单列，等人工决定）；N>0 → 文件名日期
# 距今超过 N×24h 就删。这些场次还可能改稿重投，默认不开。
human_gated_retention_days=0
# 投稿开关：false 时只做预处理（转录/分析/封面）不传 B 站，场次停在 analyzed，
# 改回 true 再跑一次会接着传。publish_enabled 关掉则传完不跑附属段。
upload_enabled=true
publish_enabled=true
# 定时扫描/清理/归档（daemon 内每 scan_interval_seconds 扫一次 record_dir）
scan_enabled=true
scan_interval_seconds=300
cleanup_enabled=true
archive_enabled=true
# 上传慢提示与硬超时（秒）
upload_slow_seconds=1800
upload_timeout_seconds=3600
# 发布模式（video=上传视频+视频笔记/评论/字幕；article=不传视频：转录/分析照常，
# analysis.md 发布为 B 站独立专栏文章（每日有配额上限，超限自动等次日 00:01
# 重试），成功/失败均发桌面通知）
publish_mode=video
# B 站合集 ID（season_id）：上传审核通过后自动把视频加入该合集；留空=不加合集。
# 在 B 站空间"合集"页 URL 中查看（https://space.bilibili.com/{mid}/lists/{season_id}?type=season）
season_id=
# 投稿封面：每场投稿生成一张 1152×720 纯文字封面（UP 主名字 + 直播间标题 +
# 开播时间），随 --cover 一并提交，避免 B 站自己从视频里抽帧当封面。
# 只在真要上传时生成（已有 bvid 的轮次不重新生成）；生成失败只告警不阻断投稿。
cover_enabled=true
# pi agent 分析链路（LLM 交互全部经 pi CLI 非交互调用）
# pi 可执行路径（PATH 中的命令名或绝对路径）
pi_bin=pi
# provider 名称：由 pi 的配置或扩展提供，按你自己的 pi 环境填写。
# 本仓库不保存任何 API key；凭据由 pi 及其 provider 配置管理。
# 这里的 codebuddy 只是作者环境的默认值，可改成任意 pi 支持的 provider。
pi_provider=codebuddy
# 模型 id（裸 id，不带 provider 前缀）
pi_model=deepseek-v4.1-flash
# 思考强度（off/minimal/low/medium/high/xhigh/max，空=pi 默认）
pi_thinking=high
# 联网查证（web_search_exa / web_fetch_exa，由 pi-exa 扩展提供）：分析时可查
# 人名、职位、事件时间线和数字量级。关掉后工具白名单只剩 read、bash、edit、write。
pi_search=true
# 显式挂载的 pi 扩展路径（逗号分隔可多个）；仅当 provider 由扩展 registerProvider
# 注册时才需要（见 pi_agent._extension_args）。由 pi 配置直接声明的 provider 可留空。
pi_extension=
# 工具白名单：read、bash、edit、write（+ web_search_exa、web_fetch_exa，见 pi_search）
# 单次 pi 进程超时秒（一场完整分析兜底）
pi_timeout=1800
# 重试次数（0=不重试；非 0 时失败后全新会话重跑 1 次，最多 1 次）
pi_retries=1
# 会话存储目录（默认主播 mv 目录下 .pi-sessions/；仅传给 pi --session-dir，不再自动清理）
pi_session_dir=

# 每主播覆盖配置（可选）
# [streamer.测试主播]
# tid=121
# asr_language=Chinese
# season_id=1234567

# 不传视频、发布独立专栏文章的主播示例（直播内容生成图文文章）
# [streamer.测试主播]
# publish_mode=article
"""


def _prompt(label, default=None):
    hint = f" [{default}]" if default else ""
    while True:
        try:
            value = input(f"{label}{hint}: ").strip()
        except EOFError:
            return None
        if value:
            return value
        if default is not None:
            return default
        print("  不能为空，请重新输入", file=sys.stderr)


def interactive_setup():
    print("首次使用，请配置：", file=sys.stderr, flush=True)

    cookies = _prompt("cookies.json 路径", default="")
    if cookies is None:
        _write_template()
        return dict(DEFAULTS)

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    content = (
        f"# BiliRecord 后处理配置\n[default]\n"
        f"asr_model={DEFAULTS['asr_model']}\n"
        f"asr_language={DEFAULTS['asr_language']}\n"
        f"cookies={cookies}\n"
        f"tid={DEFAULTS['tid']}\n"
        f"tag={DEFAULTS['tag']}\n"
        f"copyright={DEFAULTS['copyright']}\n"
        f"title_format={DEFAULTS['title_format']}\n"
    )
    CONFIG_PATH.write_text(content, encoding="utf-8")
    print(f"已保存配置: {CONFIG_PATH}", file=sys.stderr, flush=True)

    config = dict(DEFAULTS)
    config["cookies"] = cookies
    return config


def _write_template():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(TEMPLATE, encoding="utf-8")
        print(f"已创建配置文件: {CONFIG_PATH}", file=sys.stderr, flush=True)
    print("请编辑后重新运行。", file=sys.stderr, flush=True)


def _read_section(parser, section, config):
    for key in DEFAULTS:
        if key in parser[section] and parser[section][key].strip():
            raw = parser[section][key].strip()
            if key in INT_FIELDS:
                try:
                    config[key] = int(raw)
                except ValueError:
                    # 一个手误不能让 daemon 启动即崩、被 launchd 反复拉起；
                    # 用默认值继续跑，并在 stderr 里留一条明确告警。
                    print(f"警告: 后处理配置 {key}={raw!r} 不是整数，用默认值 "
                          f"{DEFAULTS[key]}", file=sys.stderr)
            elif key in BOOL_FIELDS:
                config[key] = _parse_bool(raw)
            else:
                config[key] = raw


def load_config(streamer_name=None, path=None):
    config = dict(DEFAULTS)

    config_path = Path(path).expanduser() if path else CONFIG_PATH
    if not config_path.exists():
        if path:
            raise FileNotFoundError(str(config_path))
        return interactive_setup()

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(config_path, encoding="utf-8")
    except (configparser.Error, OSError) as e:
        print(f"警告: 后处理配置读不了（{type(e).__name__}: {e}），全部用默认值",
              file=sys.stderr)
        return config

    if "default" in parser:
        _read_section(parser, "default", config)

    if streamer_name:
        section = f"streamer.{streamer_name}"
        if section in parser:
            _read_section(parser, section, config)

    _check_title_format(parser, config)

    # 2026-08-12：publish_mode 只允许 video/article（local 模式已删除）。
    # 旧配置残留 local 会静默按 video 上传——契约反转必须显式告警；
    # 回退优先继承 default 段生效值（如全局 article），再退 DEFAULTS。
    if config.get("publish_mode") not in ("video", "article"):
        base = DEFAULTS["publish_mode"]
        if "default" in parser:
            try:
                default_pm = parser.get("default", "publish_mode").strip()
            except configparser.NoOptionError:
                default_pm = ""
            if default_pm in ("video", "article"):
                base = default_pm
        print(
            f"警告: publish_mode={config.get('publish_mode')!r} 无效"
            f"(仅支持 video/article),已回退默认 {base}",
            file=sys.stderr,
        )
        config["publish_mode"] = base

    return config
