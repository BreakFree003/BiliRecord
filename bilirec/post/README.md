# 后处理模块

录制封口后的整条链路：转录 → 分析 → 封面 → 投稿 → 发布 → 清理/归档。
编排与状态语义的权威文档是 `docs/post-pipeline.md` 和 `docs/spec/state.md`，
这里只做模块索引。

## 模块

| 模块 | 用途 |
| --- | --- |
| `meta.py` | 产物 sidecar 元数据、阶段流转、ASR 串行锁、扫描锁 |
| `state.py` | 阶段判定、合法转移、人工闸门、退出码 |
| `workflow.py` | 一场产物的主编排（`run`），串起下面各阶段 |
| `scanner.py` | 扫描产物目录，按状态机自动重试或交人工 |
| `transcribe.py` | 调 `mlx-qwen3-asr` 做 ASR，带重试与退避 |
| `pi_agent.py` | 调 pi agent（规则文件经 `prompt_rules/` 传入） |
| `prompts.py` | prompt 版本号与变更记录，加载 `prompt_rules/` |
| `analyze.py` | 分析阶段编排（拼 payload、跑 agent、落产物、自检命令） |
| `check_artifacts.py` | 产物校验命令行入口（`python -m`） |
| `outline_checks.py` | 产物结构校验（目录、锚点、字数预算） |
| `srt_utils.py` | SRT 解析/写出、时间换算 |
| `cover.py` / `fonts.py` | 投稿封面渲染 |
| `biliapi.py` | B 站接口：直播状态、标题、分区/标签、封面、审核、字幕、笔记、合集、文章 |
| `upload.py` | 投稿：preupload → upos 分片 → complete → web add，以及审核等待与翻公开 |
| `bcc.py` | SRT 转 BCC 字幕 |
| `publish.py` | 笔记、目录评论、字幕提交、合集挂载 |
| `article.py` | 专栏文章发布与审核兜底 |
| `quill.py` | 笔记/文章排版 |
| `feishu.py` | 飞书文档发布 |
| `admin.py` | 人工运维 CLI（`python -m bilirec.post.admin`） |
| `cleanup.py` | 过保留期后删原始 flv/封面等大文件 |
| `archive.py` | 按月归档文本产物 |
| `status.py` | 状态查询视图 |
| `config.py` | 读 `~/.config/bilirec/post.conf` |

## 约定

- 配置与缓存独立：配置读 `~/.config/bilirec/post.conf`，锁和缓存放 `~/.cache/bilirec/`。
- 修改行为契约要同步 `docs/post-pipeline.md` 和 `docs/spec/state.md`。
- 人工操作入口（admin）默认干跑，写操作要显式 `--apply`；B 站命令按目标场次的
  `streamer` 读 `[streamer.<name>]` cookies，`--cookies` 显式指定时优先。
