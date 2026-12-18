# 录播后处理与发布链路

这份文档说的是「一场录播从封口到发布完成」的编排、状态、失败处理
和运维入口。状态机的词汇表与合法转移以 `bilirec/post/state.py` 为准；这里只写
读代码不容易推出来的东西。

## 1. 完整链路

```
录制封口 rename
  → 候选发现（录制钩子 / PostScanner 定时扫描）
  → 视频锁 + remark 锁
  → live gate（主播还在播就延后）
  → meta 落 video_path/url/room_title/duration/duration_source
  → ASR → srt 合并 → 字幕条数
  → pi 分析 → analysis.md + outline
  → 封面 cover.jpg
  → stage=analyzed
  ├─ 视频模式
  │    → 查重 + preupload + upos 分片 + complete + web add   (upload.run_upload)
  │    → 等审核 + 翻公开                                      (upload.wait_until_public)
  │    → 合集 → 目录评论 → 笔记 + 飞书兜底 → 字幕             (publish.run_publish)
  │    → 完成通知 → stage=done
  └─ 文章模式（publish_mode=article，不传视频）
       → 专栏配额预检 → 发专栏 → 审核复查 → 没过审发飞书文档 + 动态
       → stage=article_auditing / article_fallback_published
```

两个模式共用 ASR/分析/封面前半段；`publish_enabled=false` 在视频上传/审核之后、
发布和附属段之前 hold（视频模式停在 uploaded，文章模式停在 analyzed），
`upload_enabled=false` 只跳过视频上传（文章模式不受它影响）。这两种「开关关着」以及
`public_visible=false`（稿件停在 uploaded）不落失败态，也不让扫描器每轮空转：workflow
会写 `wait_reason` + 远未来 `next_retry_at` 把场次 hold 住，`ops status` 显示原因，
用 `ops hold clear <flv> --apply` 清掉 hold 再 `ops run <flv> --apply`；旧的
`--force` / `--reprocess` 仍兼容。

## 2. 状态机

完整词汇表见 `docs/spec/state.md`。常用的：

| stage | 含义 | 谁能推进 |
| --- | --- | --- |
| pending | 待处理 | 自动 |
| transcribing / analyzing | 进行中 | 自动；超过 2 小时扫描器按失败重排 |
| transcribe_failed / analyze_failed | 失败 | 自动重试，连续失败查日志 |
| analyzed | 分析完成，等投稿/发布 | 自动 |
| uploaded | 稿已上传，等审核或翻公开 | 自动；`upload_timeout` 会变人工闸门；翻公开成功后从这里进 done |
| upload_failed | 投稿失败（通常没有 bvid） | 自动重传 |
| video_rejected | 稿件被退回/转码失败 | 人工闸门 |
| note_attached / note_pending / note_failed | 笔记环节 | 自动补查/重试 |
| done | 完成（视频已公开、附属段处理完） | 终态 |
| article_* | 文章模式各阶段 | 自动；缺 dyn_rid 转人工确认 |

人工闸门的集合由 `state.needs_manual(meta)` 统一判定（不只看 stage，还看
`upload_timeout` / `article_need_manual`），workflow 入口、扫描器候选、`--status`
三处都调它，不要各写一份 `if stage == ...`。

## 3. 入口与触发

1. Daemon 录制钩子：一场封口后拉起独立 `bilirec.post.job` 子进程（新进程组），父进程
   持有 remark/视频锁并通过 `pass_fds` 传给子进程；子进程里调 `workflow.run`，日志经
   JSON 行回传，桌面通知由子进程发。daemon 登记活动与 killer，复播/关机可直接 SIGKILL
   整棵进程树；`post_job_pid` marker 和临时文件在下次启动/扫描时按 crash-only 清理。
2. `post/scanner.py`：daemon 里每 `scan_interval_seconds`（默认 300 秒）扫一次
   `record_dir`。负责补跑没被钩子触发的场次、按状态机自动重试、卡住的
   transcribing/analyzing 重排、清理和归档。daemon 生产路径传 `isolated=True`，每场同样
   跑独立 job 进程组；直接调用的进程内路径保留给测试/兜底。扫描开始先
   `session.recover_interrupted_jobs`，收拾上次被直接杀掉留下的 marker、孤儿进程和临时文件。
   - 失败按 5 分钟到 1 小时指数退避，写 `attempts` / `next_retry_at` /
     `last_error`，同一 stage 只通知一次。
   - 返回 pending/deferred/canceled 的结果不清退避，模块自己排的
     `next_retry_at`（比如文章配额到次日 00:01）会被保留。
   - 卡住的进行中状态只在拿到视频锁之后才重排，不会改到正在跑的场次。
3. CLI：`python -m bilirec --post` 让 daemon 顺带处理后处理；手工运维统一走
   `python -m bilirec ops`（见 §8）：`ops run <flv> --apply` 显式重跑一场（不清闸门/
   hold，被拦时打印下一条命令）、`ops status` 只读查状态、`ops cleanup`/`ops archive`
   手动清理归档（默认干跑）。旧的 `--reprocess`/`--status`/`--cleanup`/`--archive`
   保留兼容；`bilirec.post.admin` 的远端动作已挂到 ops 下同名转发。

## 4. 并发与锁

- 视频锁：`meta.try_lock(flv)`，拿不到就跳过，不阻塞。workflow、cleanup、
  archive 都遵守；同一个场次不会有两个进程同时上传/删除。
- remark 锁：同一主播同时只跑一场，避免多个场次抢同一个账号的投稿配额。
- 复播：下播后旧稿未公开且后处理还在跑时，daemon 直接 SIGKILL 该场 job 的整棵进程树（job +
  ASR/pi 嵌套会话），不等边界；活动登记同步置取消位，in-process 兜底路径仍会走取消检查。
  中止等待按 0.5 秒一块、0.5 秒后重试，主循环不再被单个 job 卡 15 秒；killer 在进程仍存活时
  重试杀整棵树。`_prepare_relive` 只中止对应最新旧稿的活动 job；没有活跃 job 但旧稿仍带
  `session_resumable` 时直接放行续录，等待超时后重试也一样。
  job 退出时 `session.finalize_job` 判断公开/已提交状态：未公开且被复播中止保留
  `session_resumable` 与 marker，worker 解封旧 `.flv` 为 `.part` 续写同一文件，并清掉旧 meta/
  字幕/分析/封面/`.srt.manifest.json`/`.work`/`*.tmp` 后重跑；公开、翻公开请求已发出或文章已提交
  则清 marker/临时产物/续录标记，旧稿留给扫描器补收尾。正常退出/普通失败清 marker 和续录标记；
  deferred（在播保护）保留续录标记。
  daemon 每次启动先杀/清上一进程遗留的后处理 job marker，再清掉旧 `session_resumable`：旧稿
  由扫描器重新排队，不在本次启动后把复播并进旧稿；`post_enabled=false` 同理。进程被 daemon
  关机预算杀掉或 daemon 崩溃后，下次启动/扫描按 marker 杀孤儿、清理并重排；父进程死亡由 job
  内 watcher 兜底杀掉自己的进程树。启动恢复封口出来的产物也走同一 job/activity/续录路径。
- 扫描器与 worker 的复播窗口：`scanner._defer_resumable_live` 发现最新未公开或带续录标记的稿
  在播、状态未知、或目录里还有同房间 `.part` 时先跳过；这里不补 `session_resumable`，没开始过
  后处理的最新旧稿在复播时按新一场，旧稿等直播结束后再补跑。precheck 结果随 info 传给 child，
  child 不重复查。直接 `workflow.run` 入口仍由 `_still_live` 查在播状态；封口钩子不套用该保护，
  避免状态接口抖动拖延封口后的后处理。
- 封口钩子也拿 remark 锁（和扫描器同一把）：同主播已有后处理在跑时跳过，交给扫描器
  下一轮补跑，避免新旧两场并发抢投稿配额。
- 崩溃恢复与 PID 身份：`recover_interrupted_jobs` 先杀孤儿（命令行是 `bilirec.post.job`
  且 job 启动时间与 marker 对上），再拿视频锁重读 marker 后清理；父进程存活也要 pid 与启动时间
  匹配，避免父 PID 被复用时把 marker 永远跳过。`_process_recovered` 走独立 job，不再进程内跑。
- 房间归属：配置里的 `remark` 必须能原样落盘，不能含文件名保留字符、控制字符或首尾空格/点；
  文件名解析出的 `(room_id, remark)` 是唯一身份。worker 只认领/续录两者都匹配的 `.part`/旧稿；
  daemon 自动扫描只处理当前配置的 `(room_id, remark)`，已删除房间或改过 remark 的旧稿只封口
  留档、不自动跑后处理；扫 `.part` 是否在录也按解析出的 room 精确比较，不做 `*_room_*` 子串匹配。
  一个房间的视频锁/remark 锁打不开或 meta 的 stage 类型异常时只跳过该文件，不中断整轮扫描、
  清理、归档；钩子拿不到视频锁也会释放 remark 锁。
- 房间隔离：活动登记带 room，`_prepare_relive(room)` 只取该房间的活动；每个 job 以
  `start_new_session=True` 起独立进程组，kill 只针对该 job 的 pid 树，不按全局进程名或
  共享进程组清场。一个房间复播不会影响其它房间正在录制或后处理的 worker/job；只有
  daemon 停止时 `_drain_post` 才在预算耗尽后清理全部活动后处理。
- meta 写入是「读-改-写」+ 原子替换；状态机校验只在 stage 变化时执行。

## 5. 失败与重试

| 情况 | 落态 | 后续 |
| --- | --- | --- |
| ASR/分析失败 | transcribe_failed / analyze_failed | 下一轮自动重试 |
| 时长未知（duration<=0，查重键不可复现） | 人工 hold（duration_unknown） | 不投稿，人工确认；不再跳过查重直传 |
| 风控/参数业务码（-412/-352/21001 等，含 HTTP 200+code） | 人工 hold（upload_need_manual） | 同一份输入重跑结果不变，不自动重传 |
| 上传网络/接口失败 | upload_failed | 无 bvid 才重传 |
| 上传超时（等审核超过 `upload_timeout_seconds`） | uploaded + `upload_timeout` | 人工确认后 `ops confirm <flv> --apply` 清标记再 `ops run`，稿件不会重投 |
| 稿件被退回/转码失败 | video_rejected | 人工闸门 |
| 笔记接口网络异常 | note_failed | 下一轮重试前先按标题找回已建的笔记，找不到才重投 |
| 公开写结果未知（评论/动态超时、5xx） | 人工 hold（wait_reason） | 落 *_attempted 标记，人工确认后 `ops confirm <flv> --apply` 清标记再跑 |
| 笔记没公开 | note_fallback_published | 飞书文档兜底，终态 |
| 文章配额受限 | article_pending + 次日 00:01 的 `next_retry_at` | 自动重试 |
| 文章 POST 结果未知 | article_audit_failed + `article_need_manual` | 人工到创作中心确认，绝不自动重投 |
| 清理/归档异常 | 只 WARN，不影响录制 | 下一轮扫描重试 |

失败终态带退出码（hook 侧 ABI）：`transcribe_failed=5`、`analyze_failed=2`、
`upload_failed=6`，定义在 `state.EXIT_CODES`，旧的 `--reprocess` 会按最终 stage 返回；`ops run` 按原语约定统一返回 1 并在 JSON/错误里给 stage。

## 6. 幂等键

后处理可能因为崩溃、超时、扫描器重试被重复执行，副作用靠这些键去重：

- `bvid`：已有 bvid 只等审核/发布，不重新上传。
- 投稿查重：标题 + 时长（不按转载 source，B 站会规范化）。同一账号下两场不同直播若
  标题和时长恰好相同会被当成同一稿复用；默认标题含主播名、直播间标题和开播时间，
  自定义 `title_format` 时应保留能区分场次的字段。
- `toc_rpid` + `toc_hash`：目录评论只在内容变化时更新；删掉旧评论后先清键再发新，
  下一轮 rpid 为空时跳过删除、只补发。
- `note_id`：笔记只提交一次；提交前落 `note_submitting` 标记，重入时凡 `note_id`
  缺失就先按标题在稿件下找回，找不到或有歧义转人工，绝不自动重投。
- `note_fallback_comment_rpid`：飞书链接评论只发一次；`*_attempted` 标记兜住
  「发了但没拿到 id」的未知结果（自动流程转人工，`ops confirm <flv> --apply` 清标记）。
- `subtitle_srt_sha256`：字幕 srt 未变就不重复上传。
- `article_id`：文章只发一次；`article_need_manual` 粘性标记兜住「发了但没拿到 ID」。
- `season_id`：合集幂等。
- `bvid`：web add 成功就由上传回调立刻落盘（不等补 avid/cid 的请求），
  这之间崩溃重跑会先走查重复用，不会多投一篇。
- `note_id`：note_add 没有幂等键；上一轮落 `note_failed` 的场次重试前会先按标题
  在稿件下的已有笔记里找回来，查不到或标题有歧义就本轮不投。
- `update_meta` 是跨进程 flock 保护的 read-modify-write，daemon 后处理线程和独立的
  `ops run`/`--reprocess`/`cleanup` 进程同时写同一份 meta 不会互相覆盖。
- `upload_need_manual`：投稿被业务码按死（21001 参数错误、-412 风控等）时置位。
  这些失败重跑同一份输入结果不变，所以扫描器不再自动重排，只留 `last_error` 并
  通知一次；修好配置或正文后 `ops marker clear <flv> upload_need_manual --apply`
  清掉这个标记再 `ops run <flv> --apply`。
- `article_published_at`：文章投出去的时刻。审核回执 24 小时还没到就按未过审发
  兜底，`article_auditing` 因此有收敛上限，不会每小时空打一次审核接口。
  存量 meta 缺这个字段时从下一轮开始计时并落盘。

## 7. 配置

录制侧 `bilirec.toml`：`record_dir`、`[[rooms]]`、`post_enabled`、`post_config`、
`notify` 等。后处理侧 `~/.config/bilirec/post.conf`（`[default]` 段，可用
`--post-config` 指向别的文件；每场可按主播名覆盖，见 `bilirec/post/README.md`）。

和后处理链相关的键：

| 键 | 作用 |
| --- | --- |
| `transcribe_enabled` | false 时跳过 ASR 和 AI 分析（分析依赖字幕），封面/投稿/发布照常；不算失败、不重试、不通知 |
| `cookies` | B 站 cookies.json 路径 |
| `upload_enabled` / `publish_enabled` | false 时停在 analyzed 不传 B 站（视频模式）；publish 关闭时视频模式传完后不跑发布/附属段，文章模式不发布 |
| `public_visible` | false（默认）时过审也不翻公开，稿件停在 `uploaded`，附属段跳过 |
| `publish_mode` | `video`（默认）或 `article` |
| `upload_slow_seconds` / `upload_timeout_seconds` | 上传慢提示 / 等审核硬超时 |
| `scan_enabled` / `scan_interval_seconds` | 定时扫描开关与间隔 |
| `cleanup_enabled` / `video_retention_days` / `human_gated_retention_days` | 清理 |
| `archive_enabled` | 归档 |
| `cover_enabled` / `season_id` / `tid` / `tag` / `title_format` / `copyright` | 投稿与发布 |
| `pi_*` / `asr_*` | 分析与 ASR |

## 8. 运维

统一入口是 `python -m bilirec ops`。会改状态的命令默认只打印计划，加 `--apply`
才执行；全局可选 `--config`、`--record-dir`、`--post-config`、`--json`，放在
根命令或叶子命令之后都行（`ops state --json fields` 这类组与子命令之间也支持；
远端动作请放在根或远端子命令之后）。退出码：0 成功（含干跑）、1 前置不满足或
执行失败、2 用法或配置错误、3 锁冲突或正在录制。

```
python -m bilirec ops status [flv...] [--json]        # 场次状态、分组、下一步
python -m bilirec ops show <flv|bvid>                  # 产物、hold、标记、锁、job、最近错误
python -m bilirec ops run <flv> --apply                # 跑后处理；不清闸门/hold
python -m bilirec ops run <flv> --step analysis|upload|publish --apply
python -m bilirec ops confirm <flv> --apply            # 确认结果未知类标记与 hold
python -m bilirec ops hold clear <flv> --apply         # 只清 hold
python -m bilirec ops marker clear <flv> upload_timeout|upload_need_manual|article_need_manual|attempts|hold|session_resumable --apply
python -m bilirec ops state set <flv> key=value [key=value...] --apply
python -m bilirec ops state unset <flv> key [key...] --apply
python -m bilirec ops state fields                     # 可改字段与类型
python -m bilirec ops dismiss <flv> --apply            # 人工闸门收尾：标 cleaned，删 flv/封面/锚文本/.work
python -m bilirec ops cleanup [--apply]                # 清理；archive 同理
python -m bilirec ops recover broken|analysis|jobs|locks [--apply]
python -m bilirec ops upload <file> --apply             # 真实投稿冒烟，默认干跑
python -m bilirec ops scan pause|resume|run [--apply]
python -m bilirec ops job list | kill <pid|flv> [--apply]
python -m bilirec ops doctor                           # 配置/daemon/磁盘/zc_pipe/job/锁体检
```

读命令 `status`、`show`、`doctor`、`job list` 不改状态。`state set/unset` 只接受
白名单字段（`bilirec/ops/state_cmds.py` 的 `STATE_FIELDS`），值支持 `null`、布尔、
整数、JSON 与合法 stage；`stage` 变更仍走 `meta.update_meta` 的状态机校验与留痕。
`state set/unset`、`hold clear`、`marker clear`、`confirm` 改 meta 前都会检查活着的
后处理 job 与视频锁，冲突退出 3；`show`/`state`/`run` 遇到“`.meta.json` 存在但
解析失败”会拒绝继续并提示先备份。写 meta 的统一入口 `meta.update_meta` 对坏
meta 抛 `MetaCorruptError`，`recover analysis` 与扫描器遇到坏 meta 也会跳过，
避免任何入口把它当空 meta 覆盖掉 `bvid`；`ops status` 会把坏 meta 场次标成需要
人工并提示先备份修复。

拆分后的核心语义：

- `run` 不自动清 hold 或人工标记。`needs_manual`、`wait_reason` 的场次被拦住时
  退出 1，并打印下一条命令。`--step analysis` 只跑本地 ASR/分析，允许在人工闸门
  场次上执行；已有完整分析稿时按幂等规则复用，不会重跑 pi（要强制重跑先自行挪走
  `.analysis.md`/`.toc.txt`）。`upload` 与 `publish` 仍受闸门约束，`publish` 要求
  已有 `bvid` 且 `public_flipped`（文章模式不要求）。`stage=cleaned` 的场次任何
  step 都拒绝，避免把清理中间态重新带回发布链；发布/文章以返回 dict 报告的
  `failed`/`manual`/`hold`/可重试或不可重试失败，以及运行中新落的 `wait_reason`
  或未公开结果，都会让 `run` 退出 1（JSON `ok=false`，带 `error`、`wait_reason`
  与下一步 `hints`），不再显示成功。
- `confirm` 只清“结果未知类”状态：publish/article 的 attempt 标记、`wait_reason`、
  `next_retry_at`、`manual_holds`、`upload_timeout`、`upload_check_attempts`；
  article 待人工态同时清 `article_need_manual`/`article_submit_attempted`/`article_error`，
  没有 `article_id` 且 stage 为 `article_audit_failed` 时写回 `article_auditing`。
  它不清 `upload_need_manual`，不清人工闸门 stage，也不清 `session_resumable`。
- `marker clear` 按标记组精确清理；`hold clear` 只清 `wait_reason`/`next_retry_at`/
  `manual_holds`；`state set/unset` 用于填回/清除 `article_id`、`note_id`、
  `bvid`/`avid`/`cid` 等。旧 `--reprocess` 仍自动清 hold，`--force` 仍清粘性标记并
  绕过闸门，兼容保留但新操作优先用上面的原语组合。旧 `--reprocess` 和直接调
  `workflow.run` 同样会跳过 `stage=cleaned`。`confirm`/`hold clear`/`marker clear`
  清完且无剩余阻止项时，终态场次提示 `run --step publish`，不提示会被终态拒绝的
  整链 `run`。
- `dismiss` 是人工闸门场次的收尾入口：拿视频锁、写 `stage=cleaned` 并清掉 hold/
  人工标记、删 flv 与 `.cover.jpg`/`.anchored.txt`/`.work/`，保留 `.srt`/
  `.analysis.md`/`.toc.txt`/`.meta.json`；job 存活或锁被占用时退出 3。
- `cleanup`/`archive` 默认干跑；`scan pause` 写 `.scan-paused` 哨兵，daemon 的扫描
  线程与 `ops scan run` 都会跳过；`ops scan run --apply` 与 daemon 一轮扫描同语义，
  处理候选后也会按开关跑清理/归档。`recover broken` 吸收 `tools/salvage.py`，
  `recover analysis` 吸收 `tools/backfill_analysis.py`，两者旧脚本保留为薄封装。

`ops status` 每个场次给出 stage、label、下一步、needs_manual、held、attempts、
next_retry、last_error、upload_timeout、artifacts、bvid；人工闸门提示优先使用
`manual_next_step`（含 `upload_timeout`/`upload_need_manual`/`article_need_manual`
的精确处置命令）。`wait_reason` 非空即算 `held`，即使 `stage=done` 也归“已暂停
自动处理”并提示用 `--step publish` 补发，不显示为已完成。分组顺序：需要人工 →
已暂停自动处理 → 会自动重试/待处理 → 已完成。

B 站/飞书的补发与修正在 ops 下同名转发到 `bilirec.post.admin`：
`video`、`note`、`reply`、`toc`、`subtitle`、`season`、`cover`、`feishu`。
写操作默认干跑，`--apply` 才发；ops 先按 `--config`/cwd `bilirec.toml`/`--record-dir`/
`--post-config` 解析出与本地命令同源的 `record_dir` 与 `post_config` 再传给 admin，
避免远端动作误用默认账号；`--cookies`/`--json` 同样透传。写在远端子命令之后的
`--config`/`--record-dir`/`--post-config`/`--cookies`/`--json` 会先被 ops 提取并
覆盖根选项与 cwd 配置，再原样交给 admin，不会被末尾追加的默认值覆盖。`--apply` 与 `--dry-run`
同时出现在任何位置都按用法错误退 2，不会转发给 admin；admin 的干跑返回码 2 归一
为 0（`--json` 时输出一条 `dry_run` 摘要），参数/接口错误沿用 admin 的 1。
admin 仍可直接 `python -m bilirec.post.admin <子命令>` 调用，
B 站命令按目标场次 meta 的 `streamer`（缺失时按文件名 remark）读
`[streamer.<name>]` 覆盖段里的 cookies；`--cookies` 显式指定时优先，避免多账号
房间的手工操作落到默认账号。

`tools/` 中 `salvage.py`、`backfill_analysis.py`、`upload_smoke.py` 已收编为
ops 的薄封装；`live_metrics.py` 仍负责定时采样 CSV，`fault_proxy`、`live_proxy`、
`capture_live`、`replay_capture`、`soak`、`reconnect_bench`、`e2e_acceptance`
仍是开发/验证工具，不属日常人工运维入口。

## 9. 文件布局

```
record_dir/
  {主播}_{房间}_{时间戳}.flv           产物
  *.flv.srt / *.flv.analysis.md / *.flv.cover.jpg / *.flv.toc.txt
  *.flv.meta.json                     状态（唯一权威，丢了就不知道跑到哪）
  archive/                            归档后的产物
```

一场直播一个产物，录制中只有 `.part`，续录也直接追写回同一个 `.part`，没有中间段也没有合并步骤。cleanup 在产物终态
（或 hold 到期/人工许可）且过保留期后删 flv 与图标类中间产物；archive 把 flv 已不在
的场次 sidecar 按月移到 `archive/`（base 只能按契约名反推，推不出就跳过；锁文件不搬）。
两者都遵守视频锁。

## 10. 已知限制

视频模式的公开写链路已跑通；文章模式、大文件真上传和部分失败分支仍需更多真实账号验证。大文件不支持断点续传。analyze 阶段的退出码 5/2 由 `--reprocess` 按 stage 缺码时回退 `analysis_stage` 取得。
