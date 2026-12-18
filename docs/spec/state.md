# 状态机：硬规则与「故意没做成状态」的东西

状态词汇表、合法转移、终态、人工闸门、退出码的唯一来源是
`bilirec/post/state.py`；这份文档只写从代码里读不出来的前提和事故。改 stage 流转、
新增 stage、判断「某状态该不该自动重试」之前先读这一份。

## 1. 为什么只有一份

终态判据写在多处就会漂，而且漂的方式很贵：一个 stage 同时出现在「吸收排除」集合和
「定稿早退」里（或反过来），它就会被自动流程反复拾起、终态标记被入口重置抹掉，
后面所有基于 stage 的守卫同时失效。曾出现过每轮白等 1800 秒、拒因被覆写的事故，
单测还全绿——因为用例直接调守卫函数，故障发生在守卫之前的入口重置。

所以：

- `STAGE_SPECS` 是词汇表（名字 → 人话 + 下一步 + 标志位），`DONE_STAGES` /
  `HUMAN_GATED` / `AUTO_RETRY` / `PUBLIC_VIDEO_STAGES` / `EXIT_CODES` 全部从它派生，
  别处只 import，不要再手写第二份集合。合并链路删除后词表里不再有 segment/merge
  阶段，历史 meta 里的旧 stage 值按未登记状态交人工。
- 写入侧唯一执行点是 `meta.update_meta`：stage 变化时才校验，合法则追加
  `stage_history`，非法则记 `stage_violations` + stderr；`BILIREC_STATE_STRICT=1`
  时直接抛。
- 校验不是停机理由：「状态机没报警」不等于没问题，要主动看
  `python -m bilirec --status`。

新增一个 stage 的步骤：

1. 在 `STAGE_SPECS` 加一条，写清 `label` / `next_step` 和标志位
   （`auto_retry` / `needs_human` / `terminal` / `video_public` / `exit_code`；
   `exit_code` 是 hook 侧 ABI，给了就是改对外契约）。
2. 在 `_EDGES` 补进出边（谁写它、它能去哪）。**漏边没有任何测试会替你发现**，
   只有用例真的走到那条转移才会红；拿不准就对调用点手写一遍，再用
   `BILIREC_STATE_STRICT=1 pytest` 跑一遍。
3. 跑全量测试；严格模式下把「没被覆盖的路径漏边」当已知风险记下来。

## 2. 人工推进的判定只有一处：`state.needs_manual(meta)`

「这场还能不能自动推进」不是单看 stage：

- stage 落在人工闸门（`video_rejected`，以及存量的 `note_rejected` /
  `article_rejected`）；未登记的历史 stage 也一律算需人工；
- 文章已提交但拿不到 ID：`article_need_manual` 粘性标记，或存量 meta 的
  `article_audit_failed` + 无 `article_id`；
- 上传超时粘性标记 `upload_timeout`（新版会写：等审核超过
  `upload_timeout_seconds` 落 `uploaded` + 标记，稿件不重投）。

workflow 入口、`post/scanner.py` 的候选判定、`--status` 三处都调同一个函数，
不要各写一份 `if stage == ...`。

## 3. 三条硬规则

1. 人工闸门状态不得被自动流程重置为 `pending`。重置等于宣布「这场没处理过」，
   后面所有守卫失效。人工恢复入口是按提示处置后 `--reprocess`（必要时
   `--force`）或清 meta，不是重跑。
   `video_rejected` 例外地有 `_REJECTABLE` 规则：平台退回可能在
   `pending / transcribing / transcribed / analyzing / transcribe_failed /
   analyze_failed / upload_failed / analyzed`，以及附件段 `uploaded /
   note_attached / note_pending / subtitle_failed / season_pending` 任一阶段被发现，
   都允许 → `video_rejected`；不要把这几个来源拆成多个 `_EDGES` key。
2. `cleaned` 是通用落点，不是流程推进。任何 stage 都可能因为「flv 被 cleanup 删掉 /
   人工删掉」写 `cleaned`；真正闸门是 `cleanup._is_deletable` 的判据和人工决定。
   要求每条 `→ cleaned` 都登记出边只会逼着事后补一堆同义边。
3. `done` 有出边。别写「终态永不改变」的断言：`done → cleaned`（清理）、
   `done → note_attached`（人工重发笔记）、`done → article_rejected`（存量）。

## 4. 故意没并进来的「状态」

| 东西 | 为什么不做成一个状态机 |
| --- | --- |
| 平台审核（`pub_status` 2/3/4/6、站内消息、稿件 `state`） | 枚举和错误语义各不相同（笔记 4=锁定，视频 -60=审核中）。共同纪律只有一条：只认能证明退回的证据，别按枚举猜 |
| 附属段「做没做过」 | 用幂等键表达（`toc_rpid`+`toc_hash`、`note_id`、`subtitle_srt_sha256`、`season_id`），不为它加 stage；附件是增强不是前提 |
| 「暂停自动处理」（hold） | 用 `next_retry_at` + `wait_reason` 表达，不加 stage：开关关着、稿件停在 uploaded、公开写结果未知都属于「暂时不动」，不是流程状态；`--force` 清掉 |
| 处理中又开播 | 不做本地回滚：复播时录制端发 `cancel`，workflow 放弃旧场次，新场次独立处理 |
| 视频私有 / 已公开 | 用 `is_only_self` / `public_flipped` 表达，stage 仍是 analyzed→附件段 |
| pi 重试链 | 有界直线代码，进程内即生即灭，落 meta 只会留没人读的垃圾 |
| 清理/归档的时间窗 | 时间判据不是状态；文件已不在的孤儿场次由 `--status` 说出来 |
| 进程锁 | 生命周期随进程，`flock` 已经表达；写进 meta 会留下「进程已死锁还在」的假状态 |
| `--dry-run` | 全域开关，不是状态；新增删/移/写路径必须透传它 |

## 5. 退出码

`state.EXIT_CODES`：`transcribe_failed=5`、`analyze_failed=2`、`upload_failed=6`。
这是 hook 侧 ABI（launchd 按它区分失败类型），新增失败终态时先想清楚「该不该给
退出码」，给了就是改对外契约。`--reprocess` 按最终 stage 返回对应退出码；转录/分析
失败只写 `analysis_stage`（stage 归上传/发布链，两轨不抢写），因此 stage 没有对应
码时回退读 `analysis_stage`，5/2 仍然可达。

## 6. 兼容约束

`*.flv.meta.json` 是磁盘上的既有契约：线上 meta 不停机演进，里面可能有词汇表已不认
的值（如已废弃的 `uploading`）。所以：

- 状态机只做加法，`stage_history` / `stage_violations` / `attempts` /
  `next_retry_at` 都是新键，读侧一律 `.get()`，老 meta 缺它们照常工作。
- `check_transition` 对未知 src 放行、只拦未知 dst；`--status` 把不认识的 stage
  标成需人工，不能读成已完成。
- 改字段名 / 改 stage 字符串之前，先想清楚存量 meta 谁来读。
