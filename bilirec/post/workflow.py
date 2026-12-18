"""本进程内的后处理工作流：投稿 和 转录/分析 并行，汇合后发布。

投稿只要标题/简介/封面，都不依赖字幕；一场 10 分钟的片子转录要几分钟，串成一条
流水线等于把上传白推后那么久。所以拆成两条独立轨道同时跑：

- 上传轨道：封面 → 建稿 → 等审核（→ 按 `public_visible` 决定要不要翻公开）
- 分析轨道：ASR → 短句合并 → pi 分析

发布阶段的笔记/目录/飞书文档要用分析正文，只能在两轨汇合之后跑。

`stage` 只有一个值，两条轨道抢着写就会互相覆盖（实测：分析写 transcribed、
上传写 upload_failed，谁后写谁赢，重试判断全乱）。所以分工固定：

- `stage` 归上传/发布链：pending → uploaded → done，失败落 upload_failed / 等。
- 分析进度写 `analysis_stage`：transcribing → transcribed → analyzing → analyzed，
  失败落 transcribe_failed / analyze_failed。

汇合点再把两者合起来决定这一轮的结果：分析失败就抛 `WorkflowError`，
`--status` 两个都显示。
"""

import threading
import time
from pathlib import Path

from .. import record
from . import biliapi, cover, meta, state
from . import config as post_config
from .analyze import analysis_sealed, run_analyze
from .srt_utils import merge_srt_file, srt_is_usable
from .transcribe import run_transcribe

# 审核回执没到时的复查节奏：每 30 分钟查一次，最多 6 次，之后才交人工。
AUDIT_RECHECK_SECONDS = 1800.0
AUDIT_RECHECK_LIMIT = 6

# hold：等人工/等开关（public_visible / upload_enabled / publish_enabled 关闭、
# 不可重试的失败）的场次不该被扫描器每 300 秒空转。不新造 stage：复用
# `next_retry_at`（排到远未来）+ `wait_reason`（给人看的原因），is_candidate 的
# `_retry_ready` 天然把它排除；`--force` / `--reprocess` 负责清掉。
HOLD_RETRY_SECONDS = 365 * 24 * 3600.0


def _hold(video, reason, log=None, **extra):
    """把这一场挂起（hold）：远 next_retry_at + 原因；可选顺带写其它字段。"""
    fields = {
        "next_retry_at": time.time() + HOLD_RETRY_SECONDS,
        "wait_reason": reason,
    }
    fields.update(extra)
    meta.update_meta(video, **fields)
    if log is not None:
        log(f"post: {Path(video).name} 暂停自动处理：{reason}", "WARN")


def clear_hold(video):
    """清掉 hold（人工 --reprocess / --force 的语义：现在就跑，不等排期）。"""
    current = meta.load_meta(video) or {}
    if current.get("wait_reason") or current.get("next_retry_at") is not None:
        meta.update_meta(video, next_retry_at=None, wait_reason=None)


# 「见到就跳过、等人工」的 stage：状态机里标了 needs_human 的。这里曾经手写了
# {"transcribe_failed", "analyze_failed"}，而 state.py 把这两个标成
# auto_retry=True / needs_human=False，于是 `--status` 说「下一次运行自动重试」、
# 实际每轮都跳过（2026-12-08 复盘第 10 条）。判定只留一份，别在这里再抄。
MANUAL_STAGES = set(state.HUMAN_GATED)

# 分析轨道推进的是 meta.analysis_stage（不是 stage）：它和上传/发布链是两条独立的
# 进度，共用一个字段必然互相覆盖。
ANALYSIS_IN_PROGRESS = frozenset({"transcribing", "analyzing"})

STEPS = ("all", "analysis", "upload", "publish")


class WorkflowError(RuntimeError):
    """后处理某一步失败；`retryable=False` 时扫描器不再自动重排这一场。"""

    def __init__(self, stage, message, retryable=True):
        super().__init__(f"{stage}: {message}")
        self.stage = stage
        self.retryable = retryable


def load_config(streamer_name="", path="", log=None):
    """读后处理配置；显式路径不存在时回退默认值并告警，不阻塞录制进程。"""
    log = log or (lambda msg, level="INFO": None)
    if path:
        if not Path(path).expanduser().exists():
            log(f"post: 配置文件不存在 {path}，用默认值", "WARN")
            return dict(post_config.DEFAULTS)
        return post_config.load_config(streamer_name or None, path=path)
    if not post_config.CONFIG_PATH.exists():
        log(f"post: 配置文件不存在 {post_config.CONFIG_PATH}，用默认值", "WARN")
        return dict(post_config.DEFAULTS)
    return post_config.load_config(streamer_name or None)


def _media_seconds(video):
    """产物文件的视频内容时长；读不出来返回 0（判据退回「能解析就放行」）。"""
    try:
        return float(record.media_duration(str(video)) or 0)
    except Exception:
        return 0.0

def _started_epoch(info):
    return int(time.mktime(time.strptime(info["started"], "%Y-%m-%dT%H:%M:%S")))


def _room_title(room, config, log):
    cookies = None
    cookies_path = (config or {}).get("cookies") or ""
    if cookies_path:
        try:
            cookies = biliapi.load_cookies(cookies_path)
        except Exception as e:
            log(f"post: 读 cookies 失败 {type(e).__name__}: {e}", "WARN")
    try:
        return biliapi.get_live_status(room, cookies).get("title") or ""
    except Exception as e:
        log(f"post: 查直播间标题失败 {type(e).__name__}: {e}", "WARN")
        return ""


def build_payload(info, remark, config, log):
    """这一场的投稿元信息。

    重跑（扫描器补跑、崩溃恢复、--reprocess）必须得到与首轮相同的标题/起止时间：
    投稿查重键是「标题 + 时长」，标题里含直播间标题时现查会漂移，进而查不到上一稿
    而重复投稿。所以 meta 里已经落过的值优先，只有第一次才现查。
    """
    started = _started_epoch(info)
    duration = int(float(info.get("duration") or 0))
    room = str(info.get("room") or "")
    name = remark or room
    existing = meta.load_meta(info["file"]) or {}
    room_title = existing.get("room_title") or _room_title(room, config, log) or name
    start_time = int(existing.get("start_time") or started)
    if existing.get("end_time"):
        end_time = int(existing["end_time"])
    elif existing.get("duration_sec"):
        end_time = start_time + int(existing["duration_sec"])
    else:
        end_time = start_time + duration
    return {
        "name": name,
        "url": f"https://live.bilibili.com/{room}",
        "room_title": room_title,
        "start_time": start_time,
        "end_time": end_time,
    }


def _still_live(info, log, resumable=False):
    """主播还在播、且同房间正在写 `.part`：这一轮先不处理，等扫描器下轮再来。

    录制端在封口后立刻触发后处理，正常不会撞上；扫描器补跑时可能撞上复播。
    产物和 `.part` 都平铺在 record_dir 顶层，按房间号前缀找正在写的场次。
    带 `session_resumable` 的旧稿由录制端 worker 续录：即使 `.part` 还没建出来
    （worker 还在查状态/起编码器），只要房间在播或状态未知就先让给 worker。
    """
    if info.get("superseded"):
        return False
    room = str(info.get("room") or "")
    video = Path(info["file"])
    if not room:
        return False
    if not resumable and not record.room_part_paths(video.parent, room):
        return False
    try:
        status = biliapi.get_live_status(room) or {}
    except Exception as e:
        if resumable:
            log(f"post: 查直播间状态失败（{type(e).__name__}），"
                "可续录旧稿本轮先不抢", "WARN")
            return True
        log(f"post: 查直播间状态失败（{type(e).__name__}），按已下播处理", "WARN")
        return False
    # 真实 get_live_status 缺 live_status 会抛异常（走上面的未知分支）；
    # 走到这里只看明确的 1，兼容只 mock 了 title 的调用方/旧接口。
    return status.get("live_status") == 1


class _Analysis:
    """分析轨道：ASR → 短句合并 → pi 分析。跑在自己的线程里。"""

    def __init__(self, video, stage, config, transcribe_enabled, payload, log,
                 cancel=None):
        self.video = video
        self.stage = stage
        self.config = config
        self.payload = payload
        self.cancel = cancel
        self.transcribe_enabled = transcribe_enabled
        self.log = log
        self.md = Path(str(video) + ".analysis.md")
        self.srt = Path(str(video) + ".srt")
        self.outline = []
        self.error = None
        self.skipped = None

    def run(self):
        try:
            self._run()
        except WorkflowError as e:
            self.error = e
        except Exception as e:
            self.error = WorkflowError("transcribe", f"{type(e).__name__}: {e}")

    def _run(self):
        log = self.log
        if self.cancel is not None and self.cancel.is_set():
            log("post: 被复播打断，放弃分析")
            self.skipped = "canceled"
            return
        if not self.transcribe_enabled:
            meta.update_meta(self.video, analysis_stage="disabled")
            return
        expected = _media_seconds(self.video)
        if not srt_is_usable(self.srt, expected):
            meta.update_meta(self.video, analysis_stage="transcribing")
            if self.srt.exists():
                # 截断/不完整的旧 srt 挪走留证，别让 ASR 复用，也别让下一轮再误判
                try:
                    self.srt.replace(Path(str(self.srt) + ".unusable"))
                except OSError as e:
                    log(f"post: 清理不完整字幕失败 {type(e).__name__}: {e}", "WARN")
            log(f"post: 转录开始 {self.video.name}")
            got = run_transcribe(str(self.video), self.config,
                                 cancel=self.cancel)
            if self.cancel is not None and self.cancel.is_set():
                log("post: 被复播打断，放弃分析")
                self.skipped = "canceled"
                return
            if not got:
                meta.update_meta(self.video, analysis_stage="transcribe_failed")
                raise WorkflowError("transcribe", "ASR 失败")
            self.srt = Path(got)
            try:
                merge_srt_file(self.srt)
            except Exception as e:
                log(f"post: 字幕短句合并失败 {type(e).__name__}: {e}", "WARN")
            try:
                from .srt_utils import parse_srt
                entries = len(parse_srt(self.srt))
            except Exception:
                entries = 0
            if entries <= 0:
                meta.update_meta(self.video, analysis_stage="transcribe_failed")
                raise WorkflowError("transcribe", "ASR 没有产出字幕")
            log(f"post: 转录完成（{entries} 条字幕）")
            meta.update_meta(self.video, srt_path=str(self.srt),
                             analysis_stage="transcribed")

        existing = meta.load_meta(self.video) or {}
        if self.md.exists():
            outline = analysis_sealed(self.md, Path(str(self.video) + ".toc.txt"))
            if outline:
                self.outline = outline
                if existing.get("analysis_stage") not in ("analyzed", "disabled"):
                    # 老场次只有 md、没有 analysis_stage（这个字段今天才加），补写
                    # 状态；否则每一轮都会被当成没分析过，重跑一遍 pi 再付一次钱。
                    meta.update_meta(self.video, analysis_stage="analyzed",
                                     analysis_md_path=str(self.md),
                                     outline=outline)
                    log("post: 已有完整分析稿，补记 analysis_stage=analyzed")
                return
            log("post: 已有的分析稿不完整（缺头部/toc/话题），重跑分析", "WARN")
        if self.cancel is not None and self.cancel.is_set():
            log("post: 被复播打断，放弃分析")
            return
        meta.update_meta(self.video, analysis_stage="analyzing")
        log("post: 分析开始（pi agent）")
        started_at = time.monotonic()
        md_path, outline, cost = run_analyze(self.srt, self.video, self.payload,
                                             self.config, cancel=self.cancel)
        if self.cancel is not None and self.cancel.is_set():
            log("post: 被复播打断，放弃分析")
            self.skipped = "canceled"
            return
        if md_path is None:
            meta.update_meta(self.video, analysis_stage="analyze_failed")
            raise WorkflowError("analyze", f"分析失败（花费 ¥{cost:.2f}）")
        self.md = Path(md_path)
        self.outline = outline
        log(f"post: 分析完成（{len(outline)} 个话题，"
            f"{time.monotonic() - started_at:.0f}s，¥{cost:.2f}）")
        meta.update_meta(self.video, analysis_md_path=str(self.md),
                         outline=outline, analysis_stage="analyzed")

    def state(self):
        return self.md, self.srt, self.outline


class _Upload:
    """上传轨道：封面 → 建稿 → 等审核 → 按配置决定公开与否。"""

    def __init__(self, video, prev, info, remark, config, log, notify, cancel,
                 payload):
        self.video = video
        self.prev = prev
        self.info = info
        self.remark = remark
        self.config = config
        self.log = log
        self.notify = notify
        self.cancel = cancel
        self.payload = payload
        self.cover_path = None
        self.uploaded = None
        self.public = None
        self.bvid = ""
        self.skipped = None
        self.error = None

    def run(self):
        try:
            self._run()
        except WorkflowError as e:
            self.error = e
        except Exception as e:
            self.error = WorkflowError("upload", f"{type(e).__name__}: {e}")

    def _canceled(self):
        return self.cancel is not None and self.cancel.is_set()

    def _run(self):
        log = self.log
        config = self.config
        video = self.video

        self._make_cover()

        if (config.get("publish_mode") or "video").lower() == "article":
            # 文章模式不投视频：这条轨道只负责封面，汇合后由 article 发专栏。
            self.skipped = "article_mode"
            return
        if not config.get("upload_enabled", True):
            # 关掉的是功能不是失败：挂起等人工改回配置，别让扫描器每轮空转。
            self.skipped = "upload_disabled"
            _hold(video, "upload_enabled=false：投稿关闭，改回配置后跑 "
                  "`python -m bilirec ops hold clear <flv> --apply`，"
                  "再跑 `python -m bilirec ops run <flv> --apply`",
                  log=log)
            return

        bvid = self.prev.get("bvid") or ""
        if bvid:
            # 已经投过稿：重跑只补审核/发布，绝不重新上传。
            log(f"post: 复用已投稿件 bvid={bvid}")
            self.uploaded = {"bvid": bvid, "avid": self.prev.get("avid"),
                             "cid": self.prev.get("cid"),
                             "is_only_self": self.prev.get("is_only_self", True),
                             "deduped": True}
        else:
            self.uploaded = self._create(bvid)
            if self.uploaded is None:
                return
            bvid = self.uploaded["bvid"]
        self.bvid = bvid

        public_visible = bool(config.get("public_visible", False))
        if self.prev.get("public_flipped"):
            self.public = {"public_flipped": True, "avid": self.prev.get("avid"),
                           "cid": self.prev.get("cid")}
        elif not public_visible and self.prev.get("public_visible_checked"):
            # 上一轮已经确认过「过审但保持私有」：不再等审核、不翻公开、不跑附属段。
            self.public = {"public_flipped": False, "is_only_self": True,
                           "avid": self.prev.get("avid"),
                           "cid": self.prev.get("cid")}
        else:
            self.public = self._wait_public(bvid)
            if self.public is None:
                return
        if self.public.get("rejected"):
            meta.update_meta(video, stage="video_rejected",
                             video_reject_reason=self.public.get("reason") or "")
            raise WorkflowError(
                "upload", f"稿件在 B 站不可用：{self.public.get('reason') or ''}")
        public_flipped = bool(self.public.get("public_flipped"))
        updates = {
            "public_flipped": public_flipped,
            "is_only_self": bool(self.public.get("is_only_self")),
            "public_visible_checked": True,
            "public_flip_attempted": None,
            "public_flip_attempt_at": None,
            "public_flip_returned": None,
            "avid": self.public.get("avid") or self.uploaded.get("avid"),
            "cid": self.public.get("cid") or self.uploaded.get("cid"),
        }
        if public_flipped:
            updates["session_resumable"] = False
        meta.update_meta(video, **updates)
        if not self.public.get("public_flipped"):
            # 稿件保持仅自己可见：合集/目录评论/笔记/字幕都挂在公开稿件上，跑不了。
            # 这不是失败，落 uploaded 后挂起等人决定什么时候公开（改
            # public_visible=true 后清 hold 再 run 会翻公开并把附属段补上）。
            _hold(
                video,
                "public_visible=false：稿件已上传但保持仅自己可见，翻公开后跑 "
                "`python -m bilirec ops hold clear <flv> --apply`，"
                "再跑 `python -m bilirec ops run <flv> --apply`",
                log=log,
                stage="uploaded",
            )
            log(f"post: 稿件 {bvid} 按配置保持仅自己可见，附属段跳过")
            self.skipped = "not_public"

    def _make_cover(self):
        cover_path = Path(str(self.video) + ".cover.jpg")
        if not self.config.get("cover_enabled", True) or cover_path.exists():
            self.cover_path = cover_path if cover_path.exists() else None
        else:
            try:
                cover.render_cover(cover_path, name=self.payload["name"],
                                   title=self.payload["room_title"],
                                   start_time=self.payload["start_time"])
                self.cover_path = cover_path
            except Exception as e:
                self.log(f"post: 封面生成失败 {type(e).__name__}: {e}，继续", "WARN")
                self.cover_path = None
        meta.update_meta(self.video,
                         cover_path=str(self.cover_path) if self.cover_path else "")

    def _create(self, bvid):
        from .upload import UploadError, run_upload

        video = self.video
        log = self.log

        def _persist(result):
            # 稿件已经在 B 站上了，先把 bvid 落盘：这一步失败的话，下一轮会把它
            # 当没投过再投一篇，所以写失败只告警、不打断，后面还会再写一次。
            try:
                meta.update_meta(
                    video, bvid=result.get("bvid"), avid=result.get("avid"),
                    cid=result.get("cid"),
                    is_only_self=bool(result.get("is_only_self")),
                    upload_deduped=bool(result.get("deduped")),
                )
            except Exception as e:
                log(f"post: 落投稿结果失败（崩溃后可能重投）{type(e).__name__}: {e}",
                    "ERR")

        upload_info = self.info
        superseded = self.prev.get("superseded_bvids") or []
        if superseded:
            upload_info = {**self.info,
                           "exclude_bvids": list(superseded)}
        try:
            uploaded = run_upload(upload_info, self.remark, self.config, log,
                                  cover_path=self.cover_path,
                                  cancel=self.cancel, notify=self.notify,
                                  on_created=_persist)
        except UploadError as e:
            if self._canceled():
                self.skipped = "canceled"
                return None
            if not getattr(e, "retryable", True):
                # 业务码拒绝（21001/-412 等）：自动重跑每轮都会失败同一个地方，
                # 落粘性标记转人工，别让它一直占着扫描队列。
                meta.update_meta(video, stage="upload_failed",
                                 upload_need_manual=True)
                raise WorkflowError("upload", str(e), retryable=False) from e
            meta.update_meta(video, stage="upload_failed")
            raise WorkflowError("upload", str(e)) from e
        log(f"post: 投稿完成 bvid={uploaded.get('bvid')}"
            + ("（复用了已投稿件）" if uploaded.get("deduped") else ""))
        meta.update_meta(video, bvid=uploaded.get("bvid"),
                         avid=uploaded.get("avid"), cid=uploaded.get("cid"),
                         is_only_self=bool(uploaded.get("is_only_self")),
                         upload_deduped=bool(uploaded.get("deduped")))
        return uploaded

    def _wait_public(self, bvid):
        from .upload import UploadError, UploadTimeout, wait_until_public

        done = meta.load_meta(self.video) or {}
        attempts = int(done.get("upload_check_attempts") or 0)

        def mark_flip_attempt():
            meta.update_meta(
                self.video,
                public_flip_attempted=True,
                public_flip_attempt_at=int(time.time()),
            )

        def mark_flip_returned():
            meta.update_meta(self.video, public_flip_returned=True)

        try:
            result = wait_until_public(
                bvid, self.config, self.log, cancel=self.cancel,
                notify=self.notify,
                own_private=bool(self.uploaded.get("is_only_self", True)),
                # 第一轮在进程里等审核（几分钟就能拿到回执）；退回扫描器复查时
                # 只查一次，避免「复查 6 次」变成再耗 6 个小时。
                max_probes=1 if attempts else None,
                flip_attempted=bool(done.get("public_flip_attempted")),
                flip_returned=bool(done.get("public_flip_returned")),
                on_flip_attempt=mark_flip_attempt,
                on_flip_returned=mark_flip_returned)
        except UploadTimeout as e:
            if self._canceled():
                self.skipped = "canceled"
                return None
            return self._schedule_audit_recheck(attempts, str(e))
        except UploadError as e:
            if self._canceled():
                self.skipped = "canceled"
                return None
            if not self.prev.get("bvid"):
                meta.update_meta(self.video, stage="upload_failed")
            if not getattr(e, "retryable", True):
                _hold(
                    self.video,
                    f"翻公开未生效，需人工确认可见范围（确认后先跑 "
                    "`python -m bilirec ops confirm <flv> --apply`，再跑 "
                    f"`python -m bilirec ops run --step publish <flv> --apply`）：{e}",
                    log=self.log,
                )
            raise WorkflowError("upload", str(e),
                                retryable=getattr(e, "retryable", True)) from e
        if (result or {}).get("pending"):
            return self._schedule_audit_recheck(attempts, "审核还没回执")
        return result

    def _schedule_audit_recheck(self, attempts, reason):
        """审核没回执：排下一次复查，别把这一场永久挂在人工闸门上。

        稿件已经在 B 站上了，不能判成投稿失败（下一轮会重投）。原来超时就置
        upload_timeout 交给人工，而 needs_manual 会把这一场永久移出扫描队列——
        稿件后来真过审了也没人翻公开。现在限次复查，次数用完才转人工。
        """
        attempts += 1
        if attempts >= AUDIT_RECHECK_LIMIT:
            meta.update_meta(self.video, stage="uploaded", upload_timeout=True,
                             upload_check_attempts=attempts)
            raise WorkflowError(
                "upload", f"复查 {attempts} 次仍没等到审核回执，转人工：{reason}",
                retryable=False)
        meta.update_meta(self.video, stage="uploaded",
                         upload_check_attempts=attempts,
                         next_retry_at=time.time() + AUDIT_RECHECK_SECONDS)
        self.log(f"post: 审核还没回执（第 {attempts} 次），"
                 f"{AUDIT_RECHECK_SECONDS // 60} 分钟后复查")
        self.skipped = "auditing"
        return None

    def result(self):
        out = {"bvid": self.bvid,
               "cover": str(self.cover_path) if self.cover_path else ""}
        if self.skipped:
            out["skipped"] = self.skipped
        return out

    def attachments(self):
        return {"bvid": self.bvid,
                "avid": self.public.get("avid") or self.uploaded.get("avid"),
                "cid": self.public.get("cid") or self.uploaded.get("cid"),
                "is_only_self": False, "public_flipped": True}


def _validate_step(step):
    if step not in STEPS:
        raise ValueError(f"未知 step: {step!r}，可选 {'/'.join(STEPS)}")


def _step_result(step, result):
    if step != "all":
        result["step"] = step
    return result


def _clear_force_gates(video, prev):
    if prev.get("upload_timeout"):
        # --force 的语义是「人工确认过了」：清掉上传超时标记再跑，稿件不重投。
        meta.update_meta(video, upload_timeout=None)
        prev["upload_timeout"] = None
    # 人工确认过：把公开写/发布链的粘性 attempt 标记与 hold 一起清掉，否则
    # 「结果未知」的场次即使人工处置过也永远不会再自动尝试。
    from . import publish as publish_mod

    publish_mod.clear_attempt_markers(video)
    prev.pop("wait_reason", None)
    prev.pop("manual_holds", None)
    prev.pop("next_retry_at", None)
    if prev.get("upload_need_manual"):
        # 同一个语义：按提示修好配置/正文后 --force 重跑，粘性标记必须一起清，
        # 否则这场完成后仍然被当成人工闸门，cleanup 永远不删、扫描器永远跳过。
        meta.update_meta(video, upload_need_manual=None)
        prev["upload_need_manual"] = None
    # 人工确认过了：清掉 hold（长 next_retry_at + wait_reason），这次真的跑。
    clear_hold(video)
    prev["wait_reason"] = None
    prev["next_retry_at"] = None


def _gate_result(video, prev, stage, step, log, force):
    if state.needs_manual(prev) and not force:
        log(f"post: {video.name} 停在人工闸门（{stage}），跳过", "WARN")
        return _step_result(step, {"skipped": "needs_manual", "stage": stage})
    if state.needs_manual(prev):
        log(f"post: {video.name} 带 --force 重跑人工闸门（{stage}）", "WARN")
    if step != "all" and prev.get("wait_reason") and not force:
        log(f"post: {video.name} 处于 hold（{prev['wait_reason']}），跳过", "WARN")
        return _step_result(step, {"skipped": "hold", "stage": stage})
    return None


def _publish_only(info, remark, config, log, notify, cancel, video, prev):
    if cancel is not None and cancel.is_set():
        log("post: 被复播打断，放弃本轮")
        return _step_result("publish", {"canceled": True})

    mode = (config.get("publish_mode") or "video").lower()
    if mode == "article":
        if not config.get("publish_enabled", True):
            _hold(video,
                  "publish_enabled=false：发布链关闭，改回配置后跑 "
                  "`python -m bilirec ops hold clear <flv> --apply`，"
                  "再跑 `python -m bilirec ops run --step publish <flv> --apply`",
                  log=log)
            return _step_result("publish", {"skipped": "publish_disabled"})
        from .article import run_article

        try:
            published = run_article(info, remark, config, log, notify=notify,
                                    cancel=cancel)
        except WorkflowError:
            raise
        except Exception as e:
            log(f"post: 文章发布异常 {type(e).__name__}: {e}", "ERR")
            raise WorkflowError("article", str(e)) from e
        log(f"post: 完成 {video.name}")
        return _step_result("publish", {"publish": published})

    bvid = prev.get("bvid") or ""
    if not bvid:
        log(f"post: {video.name} 还没有投稿（缺 bvid），跳过发布", "WARN")
        return _step_result("publish", {"skipped": "not_uploaded"})
    if not prev.get("public_flipped"):
        log(f"post: 稿件 {bvid} 还没有公开，跳过发布", "WARN")
        return _step_result("publish", {"skipped": "not_public"})
    if not config.get("publish_enabled", True):
        _hold(video, "publish_enabled=false：发布链关闭，改回配置后跑 "
                  "`python -m bilirec ops hold clear <flv> --apply`，"
                  "再跑 `python -m bilirec ops run --step publish <flv> --apply`",
              log=log)
        return _step_result("publish", {"skipped": "publish_disabled"})

    attachments = {"bvid": bvid, "avid": prev.get("avid"),
                   "cid": prev.get("cid"), "is_only_self": False,
                   "public_flipped": True}
    from .publish import run_publish

    try:
        published = run_publish(info, remark, config, log, attachments,
                                notify=notify, cancel=cancel)
    except Exception as e:
        log(f"post: 发布异常 {type(e).__name__}: {e}", "ERR")
        raise WorkflowError("publish", str(e)) from e
    log(f"post: 完成 {video.name}")
    return _step_result("publish", {"bvid": bvid, "publish": published})


def run(info, remark="", log=None, config=None, cancel=None, notify=None,
        lock_held=False, force=False, step="all"):
    """跑一遍后处理；`cancel` 置位后在阶段之间尽快退出（正在跑的 ASR 不打断）。

    同一场只允许一个进程/线程处理：封口钩子和定时扫描可能同时看上同一个文件，
    拿不到视频锁就安静退出，让拿到锁的那一方跑完。`lock_held=True` 是给已经
    持有锁的调用方（扫描器）用的。

    `step` 为 "all"（默认）时跑完整流水线；"analysis"/"upload"/"publish" 只跑对应
    阶段，结果里带 `step` 字段。
    """
    _validate_step(step)
    log = log or (lambda msg, level="INFO": None)
    video = Path(info["file"])
    if not video.exists():
        # 候选列表生成后 flv 被 cleanup 删掉：这不是失败（下一轮不该重建 meta）。
        log(f"post: 文件已不存在（可能已被 cleanup 删掉），跳过 {video.name}", "WARN")
        return _step_result(step, {"skipped": "missing"})
    lock_fd = None
    if not lock_held:
        lock_fd, locked = meta.try_lock(video)
        if not locked:
            log("post: 这一场已有别的进程在处理，跳过", "WARN")
            return _step_result(step, {"skipped": "locked"})
    result = None
    try:
        result = _run_locked(info, remark=remark, log=log, config=config,
                             cancel=cancel, notify=notify, force=force,
                             step=step)
        return result
    finally:
        try:
            current = meta.load_meta(video) or {}
            canceled = cancel is not None and cancel.is_set()
            deferred = bool(
                isinstance(result, dict)
                and (result.get("deferred") or result.get("skipped") == "locked"))
            public = bool(current.get("public_flipped")) or (
                current.get("stage") in state.PUBLIC_VIDEO_STAGES)
            if current.get("session_resumable"):
                if step == "all":
                    if public or (not canceled and not deferred):
                        meta.update_meta(video, session_resumable=False)
                elif public:
                    meta.update_meta(video, session_resumable=False)
        except Exception as e:
            log(f"post: 清理复播续录标记失败 {type(e).__name__}: {e}", "WARN")
        if lock_fd is not None:
            meta.release_lock(lock_fd)


def _run_locked(info, remark="", log=None, config=None, cancel=None, notify=None,
                force=False, step="all"):
    _validate_step(step)
    video = Path(info["file"])
    config = config if config is not None else load_config(remark, log=log)

    prev = meta.load_meta(video) or {}
    stage = prev.get("stage")
    if stage == "cleaned":
        log(f"post: {video.name} 已标 cleaned（清理中间态/已收尾），不能重跑", "WARN")
        return _step_result(step, {"skipped": "cleaned", "stage": stage})
    if step != "analysis":
        if force:
            _clear_force_gates(video, prev)
        gate = _gate_result(video, prev, stage, step, log, force)
        if gate is not None:
            return gate

    if step == "publish":
        return _publish_only(info, remark, config, log, notify, cancel, video,
                             prev)

    resumable_pending = bool(prev.get("session_resumable"))
    # 扫描器在起 job 前已查过在播状态并通过 info 传下来；child 不重复查，直接信
    # 这次 precheck。其它入口（直接 workflow.run）仍自己查，防止抢 worker 的旧稿。
    guard_resumable = (resumable_pending and info.get("trigger") != "hook"
                       and not info.get("resumable_live_checked"))
    if (stage in (None, "pending") or guard_resumable) and _still_live(
            info, log, resumable=guard_resumable):
        log("post: 主播还在播，这一轮先不处理，等扫描器下一轮再跑", "WARN")
        if stage in (None, "pending") and step != "analysis":
            meta.update_meta(video, stage="pending")
        return _step_result(step, {"deferred": True})

    payload = build_payload(info, remark, config, log)
    duration_sec = payload["end_time"] - payload["start_time"]
    updates = {
        "video_path": str(video), "url": payload["url"],
        "room_title": payload["room_title"], "streamer": payload["name"],
        "start_time": payload["start_time"], "end_time": payload["end_time"],
        "duration_sec": duration_sec, "errors": [],
    }
    if stage in (None, "pending") and step != "analysis":
        updates["stage"] = "pending"
    if step != "analysis":
        meta.update_meta(video, **updates)
    log(f"post: 开始 {video.name}（{duration_sec}s，{payload['room_title']}）")

    if cancel is not None and cancel.is_set():
        log("post: 被复播打断，放弃本轮")
        return _step_result(step, {"canceled": True})

    transcribe_enabled = bool(config.get("transcribe_enabled", True))
    if step != "upload" and not transcribe_enabled:
        log("post: 转录已关闭（transcribe_enabled=false），跳过 ASR 与 AI 分析")

    if step == "analysis":
        analysis = _Analysis(video=video, stage=stage, config=config,
                             transcribe_enabled=transcribe_enabled,
                             payload=payload, log=log, cancel=cancel)
        analysis.run()
        if (analysis.skipped == "canceled"
                or (cancel is not None and cancel.is_set())):
            return _step_result(step, {"canceled": True})
        if analysis.error is not None:
            raise analysis.error
        md, srt, outline = analysis.state()
        return _step_result(step, {
            "md": str(md) if md.exists() else "",
            "srt": str(srt) if srt.exists() else "",
            "topics": len(outline),
        })

    upload = _Upload(video=video, prev=prev, info=info, remark=remark,
                     config=config, log=log, notify=notify, cancel=cancel,
                     payload=payload)
    if step == "upload":
        upload.run()
        if (upload.skipped == "canceled"
                or (cancel is not None and cancel.is_set())):
            return _step_result(step, {"canceled": True})
        if upload.error is not None:
            raise upload.error
        return _step_result(step, upload.result())

    analysis = _Analysis(video=video, stage=stage, config=config,
                         transcribe_enabled=transcribe_enabled,
                         payload=payload, log=log, cancel=cancel)

    thread = threading.Thread(target=analysis.run, name="post-analysis",
                              daemon=True)
    thread.start()
    try:
        upload.run()
    finally:
        thread.join()

    md, srt, outline = analysis.state()
    result = {"md": str(md) if md.exists() else "",
              "srt": str(srt) if srt.exists() else "",
              "topics": len(outline)}
    result.update(upload.result())
    if (upload.skipped == "canceled" or analysis.skipped == "canceled"
            or (cancel is not None and cancel.is_set())):
        return {"canceled": True}
    if analysis.error is not None:
        raise analysis.error
    if upload.error is not None:
        raise upload.error
    if upload.skipped == "auditing":
        # 还没过审：这一轮到此为止，下一轮复查（已排好 next_retry_at）。
        result["skipped"] = "auditing"
        return result

    mode = (config.get("publish_mode") or "video").lower()
    if not config.get("publish_enabled", True):
        # 发布链关掉：稿件已传/分析已完成，挂起等人工改回配置后清 hold 再跑。
        _hold(video, "publish_enabled=false：发布链关闭，改回配置后跑 "
                  "`python -m bilirec ops hold clear <flv> --apply`，"
                  "再跑 `python -m bilirec ops run --step publish <flv> --apply`",
              log=log)
        if stage == "analyzed":
            result["skipped"] = True
        return result
    if cancel is not None and cancel.is_set():
        return result

    if mode == "article":
        # 文章模式不传视频：汇合后直接发专栏，跳过 upload 轨道建的那条视频稿。
        if not md.exists():
            raise WorkflowError(
                "analyze",
                "文章模式要发的是分析正文，但转录已关闭或没有分析产物"
                "（transcribe_enabled=false），这一场发不出去：改成 video 模式，"
                "或打开转录后先跑 `python -m bilirec ops hold clear <flv> --apply`，"
                "再跑 `python -m bilirec ops run <flv> --apply`",
                retryable=False)
        from .article import run_article

        try:
            published = run_article(info, remark, config, log, notify=notify,
                                    cancel=cancel)
        except WorkflowError:
            raise
        except Exception as e:
            log(f"post: 文章发布异常 {type(e).__name__}: {e}", "ERR")
            raise WorkflowError("article", str(e)) from e
        result["publish"] = published
        log(f"post: 完成 {video.name}")
        return result

    if upload.skipped == "upload_disabled":
        return result
    if not upload.public.get("public_flipped"):
        return result

    from .publish import run_publish

    try:
        published = run_publish(info, remark, config, log, upload.attachments(),
                                notify=notify, cancel=cancel)
    except Exception as e:
        log(f"post: 发布异常 {type(e).__name__}: {e}", "ERR")
        raise WorkflowError("publish", str(e)) from e
    result["publish"] = published
    log(f"post: 完成 {video.name}")
    return result
