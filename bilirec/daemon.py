"""常驻监控：一个进程盯配置里的多个直播间。

每个房间一个 worker 线程；worker 退出后 5 秒重拉。进程级别还管两件事：启动时扫
崩溃残留的 `.part`，以及磁盘余量（低于阈值时收尾当前场次、恢复前不开新场）。
"""

import fcntl
import os
import shutil
import tempfile
import threading
import time

from . import record
from .config import ConfigError, check_rooms
from .log import log
from .notify import desktop
from .reconnect import Backoff

# 收尾总预算：launchd 的 ExitTimeOut 是 30 秒，超过就被 SIGKILL。原来的
# POST_DRAIN_SECONDS=900 永远等不满，等于死代码，正在传的稿照样被硬切。
# 现在整个收尾（等 worker + 等后处理）共用一个 25 秒的预算。
SHUTDOWN_BUDGET = 25.0
SHUTDOWN_JOIN_SECONDS = 10.0

# 未开播时每 60 秒看一次它复播没有：room worker 退出不代表要立刻重开，
# 没复播之前重开只会一场接一场开空录音。直播中的断流由 worker 在本场内
# 快速重连，不进入这个空闲轮询。
OFFLINE_RETRY_SECONDS = 60.0
POST_RELIVE_RETRY_SECONDS = 20.0
POST_ABORT_WAIT_SECONDS = 0.5
POST_ABORT_RETRY_SECONDS = 0.5

# 探复播打的是主循环，接口慢会拖住其它房间的重启判定，所以给短超时。
LIVE_CHECK_TIMEOUT = 3.0

# 直播状态的缓存时长：快探窗口是 5 秒一次，缓存不能比它长太多。
LIVE_CACHE_SECONDS = 4.0

# 看门狗判「管线卡死」。正在重连的场次不算卡死：源站抽风两分钟很常见，
# 按 120 秒切会把一次直播拆成两个文件，所以给更宽的窗口。
STALL_SECONDS = 120.0
STALL_SECONDS_RECONNECTING = 900.0

# 磁盘低水位期间不再开新场，改为按这个间隔复查磁盘（也就是原来 _check_disk
# 在低水位下的检查周期）：恢复之前每轮都重拉只会在满盘上反复开空录音。
DISK_LOW_RETRY_SECONDS = 60.0

INSTANCE_LOCK_NAME = ".bilirec.lock"

PROBE_BYTES = 65536


def _record_dir_writable(record_dir):
    """真往录播目录写一个临时文件再删：剩余空间够不代表写得了。

    只读挂载、配额用尽、inode 用尽时 statvfs 的 free 可能仍高于阈值；写盘失败
    锁存后必须靠一次真实写入确认，不能只看剩余空间就宣布恢复。
    """
    try:
        os.makedirs(record_dir, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix=".bilirec-probe-", dir=record_dir)
    except OSError:
        return False
    try:
        chunk = b"\0" * PROBE_BYTES
        written = 0
        while written < len(chunk):
            n = os.write(fd, chunk[written:])
            if n <= 0:
                raise OSError("写入返回 0")
            written += n
        os.fsync(fd)
    except OSError:
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(path)
        except OSError:
            pass
    return True


class InstanceLockError(RuntimeError):
    """锁文件本身拿不到（目录不可写、不是目录）；和「已有实例」是两回事。"""


def acquire_instance_lock(record_dir):
    """对 record_dir 做进程级排他锁（非阻塞）。

    两份 daemon 指向同一个 record_dir 会互相截断正在写的 .part、各自触发后处理，
    甚至重复投稿。成功返回 fd（进程存活期间持有即可释放），已有实例返回 None；
    锁文件建不出来时抛 InstanceLockError——录播目录不可写是配置/挂载故障，
    报成「已有实例在跑」会让人去查一个根本不存在的进程。
    """
    path = os.path.join(os.path.expanduser(str(record_dir)), INSTANCE_LOCK_NAME)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as e:
        raise InstanceLockError(f"打不开实例锁 {path}: {e}") from e
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        os.close(fd)
        return None
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
    except OSError:
        pass
    return fd


class PostScanner(threading.Thread):
    """定时扫 record_dir，补跑没被钩子触发的场次，顺带清理和归档。"""

    def __init__(self, cfg):
        super().__init__(name="post-scanner", daemon=True)
        self.cfg = cfg
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        try:
            self._scan_loop()
        finally:
            from . import record

            record.unregister_hook_thread(self)

    def _scan_loop(self):
        from .post import scanner, workflow

        try:
            config = workflow.load_config("", self.cfg.post_config,
                                          log=lambda m, level="INFO": log(m, level))
        except Exception as e:
            log(f"post: 扫描线程配置加载失败 {type(e).__name__}: {e}", "ERR")
            return
        interval = max(30.0, float(config.get("scan_interval_seconds") or 300))
        if not config.get("scan_enabled", True):
            return
        first = True
        while not self._stop.is_set():
            if not first:
                self._stop.wait(scanner.next_wake(self.cfg.record_dir, interval))
            first = False
            if self._stop.is_set():
                break
            try:
                rooms = getattr(self.cfg, "rooms", None) or []
                allowed = {(str(r.room_id), r.remark) for r in rooms}
                result = scanner.run_scan(
                    self.cfg.record_dir, None, log,
                    notify=desktop if self.cfg.notify else None,
                    cancel=self._stop,
                    post_config_path=self.cfg.post_config,
                    isolated=True, allowed_pairs=allowed)
                if result["done"] or result["failed"]:
                    log(f"post: 扫描完成，处理 {len(result['done'])} 场，"
                        f"失败 {len(result['failed'])} 场")
            except Exception as e:
                log(f"post: 扫描线程异常 {type(e).__name__}: {e}", "ERR")


class NativeWorker(threading.Thread):
    """一个房间一个 worker 线程，底层是 NativeRoom。"""

    def __init__(self, room_id, remark, port, room, on_exit=None):
        super().__init__(name=f"room-{room_id}", daemon=True)
        self.room = room_id
        self.remark = remark
        self.port = port
        self.pipeline = room
        # worker 退出要叫醒 daemon：主循环的兜底 sleep 是 30 秒，不叫醒就是
        # 重启判定、复播探测全都白等这一拍。
        self.on_exit = on_exit

    def run(self):
        try:
            self.pipeline.run()
        except Exception:
            import traceback

            log(f"[{self.room}] native worker 异常退出\n{traceback.format_exc()}", "ERR")
        finally:
            if self.on_exit is not None:
                try:
                    self.on_exit()
                except Exception:
                    pass

    def stop(self):
        self.pipeline.stop()

    @property
    def ended_by_offline(self):
        return getattr(self.pipeline, "ended_by_offline", False)


class _Slot:
    """一个房间的 worker 和它的重启记账。

    原来是六条按下标对齐的平行 list（worker / retry_at / last_frames /
    last_frames_at / backoff / spawned_at / crashes），加一项状态就要在各处同步。
    """

    def __init__(self, worker):
        self.worker = worker
        self.retry_at = 0.0
        self.last_frames = 0
        self.last_frames_at = 0.0
        self.spawned_at = time.monotonic()
        self.crashes = []
        self.backoff = Backoff(5.0, 60.0, stable=600.0)


class Daemon:
    def __init__(self, cfg, base_port=None, port_step=2, duration=0, **overrides):
        room_errors = check_rooms(cfg.rooms)
        if room_errors:
            raise ConfigError("；".join(room_errors))
        self.cfg = cfg
        self.duration = duration
        self._stopped = threading.Event()
        self._disk_low = False
        # 低水位期间只告警一次，别在 60 秒一次的复查里刷屏。
        self._disk_low_warned = False
        self._last_disk_check = 0.0
        base = base_port if base_port is not None else cfg.port
        self.base_port = base
        self.port_step = port_step
        self.overrides = overrides
        self._wake = threading.Event()
        # worker 崩了不要固定 5 秒重拉：崩溃循环时 recover 会每 5 秒重跑
        # 一次（每次都扫 record_dir 和登记簿）。退避封顶 60 秒，稳定 10 分钟清零。
        self._stop_lock = threading.Lock()
        self._offline_warned = set()
        self._live_lock = threading.Lock()
        self._live_cache = {}
        self._live_pending = set()
        self.slots = [
            _Slot(self._spawn(room.room_id, room.remark, base + index * port_step))
            for index, room in enumerate(cfg.rooms)
        ]

    @property
    def workers(self):
        return [slot.worker for slot in self.slots]

    @property
    def rooms(self):
        return [room.room_id for room in self.cfg.rooms]

    def _spawn(self, room_id, remark, port):
        from .native_room import NativeRoom

        os.makedirs(self.cfg.record_dir, exist_ok=True)
        # 产物名必须和下游契约一致（remark_room_stamp）：后处理按这个名字扫候选，
        # 崩溃恢复也按这个正则认领 .part。
        final, _part = record.session_paths(self.cfg.record_dir, remark, room_id)
        room = NativeRoom(room_id, final, self.duration,
                          remark=remark,
                          cookies=self.cfg.cookies or None,
                          sessdata=self.cfg.sessdata or None,
                          max_danmaku=self.cfg.max_danmaku,
                          preview=self.cfg.preview, port=port,
                          preview_host=self.cfg.preview_host,
                          output_width=self.cfg.output_width,
                          output_height=self.cfg.output_height,
                          output_fps=self.cfg.output_fps,
                          bitrate=self.cfg.video_bitrate or None,
                          notify=desktop if self.cfg.notify else None,
                          # 这一场的取消事件：daemon 在开下一场前 set 它，让上一场
                          # 还在跑的后处理尽快收手（复播时不抢投稿配额）。
                          cancel=threading.Event(),
                          on_sealed=self._post_runner(room_id, remark),
                          record_dir=self.cfg.record_dir)
        return NativeWorker(room_id, remark, port, room, on_exit=self._wake.set)

    def _post_runner(self, room_id, remark):
        """封口后跑后处理：独立进程组 job，复播/关机时可直接 SIGKILL。

        父进程只负责拿 remark/视频锁、登记活动与 killer、转发 job 日志；子进程退出后
        由 `session.finalize_job` 清 marker，未公开旧稿的续录/清理交给 worker resolver
        或下次启动的 `recover_interrupted_jobs`。
        """
        if not self.cfg.post_enabled:
            return None
        from .post import job, workflow

        def room_log(msg, level="INFO"):
            return log(f"[{room_id}] {msg}", level)

        try:
            config = workflow.load_config(remark, self.cfg.post_config,
                                          log=room_log)
        except Exception as e:
            room_log(f"后处理配置加载失败 {type(e).__name__}: {e}，本房间后处理关闭",
                     "ERR")
            return None

        def run(info):
            from .post import activity, session
            from .post import meta as post_meta

            cancel = info.get("cancel")
            if cancel is None:
                cancel = threading.Event()
                info = {**info, "cancel": cancel}
            # 封口钩子/恢复补跑不是扫描器抢跑：不套用“可续录旧稿让给 worker”的
            # 在播保护，否则 B 站状态接口抖动会让封口后的后处理一直延期。
            info = {**info, "trigger": "hook"}
            video = str(info.get("file") or "")
            remark_lock = post_meta.try_remark_lock(remark)
            if remark_lock is None:
                room_log("后处理：同一主播已有另一场在处理，本轮跳过（扫描器会补跑）",
                         "WARN")
                return
            lock_fd = None
            handle = None
            thread = None
            started = False
            try:
                if not video or not os.path.isfile(video):
                    room_log(f"post: 文件已不存在（可能已被 cleanup 删掉），跳过 {video}",
                             "WARN")
                    return
                lock_fd, locked = post_meta.try_lock(video)
                if not locked:
                    room_log("post: 这一场已有别的进程在处理，跳过", "WARN")
                    return
                try:
                    post_meta.update_meta(video, session_resumable=True)
                except Exception as e:
                    room_log(f"标记复播可续录失败 {type(e).__name__}: {e}", "WARN")
                handle = activity.register(room_id, video, cancel)
                try:
                    def body():
                        result = None
                        try:
                            result = job.run_job(
                                info, remark, config, room_log,
                                notify=self.cfg.notify, lock_held=True,
                                lock_fds=(lock_fd, remark_lock), cancel=cancel,
                                on_spawn=lambda killer: activity.set_killer(handle, killer))
                            if result.get("error"):
                                room_log(f"后处理失败: {result['error']}", "ERR")
                        except Exception:
                            import traceback

                            room_log(f"后处理失败\n{traceback.format_exc()}", "ERR")
                        finally:
                            try:
                                current = post_meta.load_meta(video) or {}
                                killed = bool(result and result.get("killed"))
                                deferred = bool(result and result.get("deferred"))
                                canceled = bool(cancel is not None and cancel.is_set())
                                public = session.is_public(video)
                                if current.get("session_resumable") and (
                                        public or (not killed and not deferred
                                                   and not canceled)):
                                    post_meta.update_meta(video, session_resumable=False)
                            except Exception as e:
                                room_log(f"清理复播续录标记失败 {type(e).__name__}: {e}",
                                         "WARN")
                            try:
                                post_meta.release_lock(lock_fd)
                            except Exception:
                                pass
                            try:
                                post_meta.release_remark_lock(remark_lock)
                            except Exception:
                                pass
                            activity.unregister(handle)
                            record.unregister_hook_thread(thread)

                    thread = threading.Thread(target=body, name=f"post-{room_id}",
                                              daemon=True)
                    record.register_hook_thread(thread)
                    thread.start()
                    started = True
                except Exception:
                    if handle is not None:
                        activity.unregister(handle)
                    if thread is not None:
                        record.unregister_hook_thread(thread)
                    raise
            finally:
                if not started:
                    if lock_fd is not None:
                        try:
                            post_meta.release_lock(lock_fd)
                        except Exception:
                            pass
                    try:
                        post_meta.release_remark_lock(remark_lock)
                    except Exception:
                        pass
        return run

    def _recover_all(self):
        """启动恢复：封口残留的 `.part`。

        当前配置里的房间不在这里动：它们的 worker 会按 live_time 决定续录同一场
        还是给旧场封口，提前封掉会把一场直播切成两个文件。删掉/改名的房间仍要
        封口，否则下游永远不知道有这么一段录像。
        """
        known = {(int(room.room_id), room.remark) for room in self.cfg.rooms}
        recovered = []
        for kind, path in record.recover(self.cfg.record_dir, log,
                                         skip_rooms=set(self.rooms)):
            if kind != "sealed":
                continue
            # post.scanner 会连带加载整条后处理链；没有删房/改 remark 残留时
            # 不要为了一个文件名解析让空闲 daemon 常驻这些模块。
            from .post.scanner import parse_contract_name

            parsed = parse_contract_name(path) or {}
            recovered.append((parsed.get("room", ""), parsed.get("remark", ""), path))
        return recovered, known

    def _dispatch_recovered(self, recovered, known):
        """封口恢复出来的产物按 (room_id, remark) 是否还在配置里决定要不要补跑后处理。

        房间已经删掉或 remark 已改的只留档：跑 ASR 是花钱，归属也别混到新主播。
        """
        for room_id, remark, path in recovered:
            try:
                key = (int(room_id), remark)
            except (TypeError, ValueError):
                key = None
            if key not in known:
                log(f"[{room_id}] 恢复产物 {os.path.basename(path)} 所属房间"
                    f"不在配置里，只封口不跑后处理", "WARN")
                continue
            try:
                self._process_recovered(room_id, remark, path)
            except Exception:
                import traceback

                log(f"[{room_id}] 恢复产物处理失败 "
                    f"{os.path.basename(path)}\n{traceback.format_exc()}", "ERR")

    def start(self):
        from .post import session as post_session

        try:
            cleaned = post_session.recover_interrupted_jobs(
                self.cfg.record_dir, log)
            if cleaned:
                log(f"daemon: 启动清理上次中断的后处理残留 {cleaned} 场")
        except Exception as e:
            log(f"daemon: 启动清理后处理残留失败 {type(e).__name__}: {e}", "WARN")
        # 启动时清掉上一进程遗留的续录标记：旧后处理由扫描器重试，不在
        # 本次启动后把任意复播并进旧稿；本进程运行期间 hook/扫描器会重新标记。
        try:
            cleared = post_session.clear_resumable_markers(
                self.cfg.record_dir, log)
            if cleared:
                log(f"daemon: 清掉上一进程遗留的续录标记 {cleared} 场"
                    "（旧稿留给扫描器重试）")
        except Exception as e:
            log(f"daemon: 清理旧续录标记失败 {type(e).__name__}: {e}", "WARN")
        self._check_disk(now=0.0)
        if self.cfg.post_enabled:
            self.scanner = PostScanner(self.cfg)
            # 扫描线程也登记进钩子表：关机时由 _drain_post 等它取消/收尾活跃 job，
            # 不再只依赖父进程死亡 watcher 和下次启动清理。
            record.register_hook_thread(self.scanner)
            try:
                self.scanner.start()
            except Exception:
                record.unregister_hook_thread(self.scanner)
                raise
        log("daemon: 监控 " + ", ".join(f"{w.remark}/{w.room}(:{w.port})"
                                       for w in self.workers))
        for worker in self.workers:
            try:
                worker.start()
            except Exception as e:
                room = getattr(worker, "room", "?")
                log(f"[{room}] 启动 worker 失败 {type(e).__name__}: {e}，"
                    "交给重启检查重试", "ERR")
        # 恢复放在开录之后：它要串行扫残留 .part，每个文件最坏等一次 ffprobe，
        # 4 个房间各 9GB 时会把第一个字节拖后 50 秒。.part 有写者锁，恢复不会
        # 碰到正在写的新文件。
        thread = threading.Thread(target=self._recover_async, name="recover-all",
                                  daemon=True)
        record.register_hook_thread(thread)
        try:
            thread.start()
        except Exception:
            record.unregister_hook_thread(thread)
            raise

    def _recover_async(self):
        try:
            self._dispatch_recovered(*self._recover_all())
        except Exception:
            import traceback

            log(f"daemon: 启动恢复失败\n{traceback.format_exc()}", "ERR")
        finally:
            record.unregister_hook_thread(threading.current_thread())

    def _process_recovered(self, room_id, remark, path):
        """崩溃恢复封口出来的产物：按 meta 判断要不要补跑后处理，别重复花钱。"""
        from .post import workflow
        from .post.scanner import parse_contract_name

        meta = workflow.meta.load_meta(path) or {}
        stage = meta.get("stage")
        name = os.path.basename(path)
        if stage == "analyzed" or stage in workflow.MANUAL_STAGES:
            log(f"[{room_id}] 恢复产物 {name} 的状态是 {stage}，跳过补跑", "WARN")
            return
        try:
            duration = record.media_duration(path)
            if duration is None:
                raise ValueError("读不出时长")
        except Exception as e:
            log(f"[{room_id}] 恢复产物 {name} 读时长失败（{type(e).__name__}），"
                f"跳过补跑，需人工处理", "ERR")
            return
        parsed = parse_contract_name(path)
        started = parsed["started"] if parsed else ""
        info = {"file": os.path.abspath(path), "room": str(room_id),
                "started": started, "duration": f"{duration:.0f}"}
        # 恢复产物同样走独立 job + activity + session_resumable，不再走进程内后处理：
        # 否则复播中止看不到它，daemon 崩溃也会留下孤儿 ASR/pi。
        hook = self._post_runner(room_id, remark)
        if hook is None:
            log(f"[{room_id}] 恢复产物 {name} 未处理过，但后处理没开，跳过", "WARN")
            return
        log(f"[{room_id}] 恢复产物 {name} 未处理过，补跑后处理（{duration:.0f}s）", "WARN")
        hook(info)

    def run(self):
        self.start()
        deadline = time.monotonic() + self.duration if self.duration else None
        next_health = time.monotonic() + 30.0
        while not self._stopped.is_set():
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                log(f"daemon: 到达 --duration {self.duration:g}s，收尾")
                break
            try:
                self._check_disk(now)
                self._restart_dead(now)
                if now >= next_health:
                    next_health = now + 30.0
                    self._check_workers(now)
            except Exception:
                import traceback

                log(f"daemon: 主循环检查异常，跳过这一轮\n{traceback.format_exc()}",
                    "ERR")
            # 等 worker 退出、停止信号或下一个检查点，不再固定 1 秒轮询
            waits = [max(0.1, next_health - time.monotonic())]
            if deadline is not None:
                waits.append(max(0.1, deadline - time.monotonic()))
            for slot in self.slots:
                if not slot.worker.is_alive() and slot.retry_at > now:
                    waits.append(max(0.1, slot.retry_at - now))
            self._wake.wait(min(waits))
            self._wake.clear()
        self.stop()

    def _room_live(self, room_id):
        """读后台探测的结果：True 在播且有可录 FLV / False 未开播或只有 HLS / None 还不知道。

        不许在主循环里同步查：一次接口慢就拖住其它房间的重启判定和磁盘检查。
        缓存过期视为未知并重探：旧值可能正是「下播前还在播」的 True，拿它当复播
        会开一场空录。查不到状态返回 None，后台稍后再探，不能当成已下播，也不能
        直接当成复播立刻开新场。
        """
        now = time.monotonic()
        with self._live_lock:
            item = self._live_cache.get(room_id)
        if item is not None and now - item[1] <= LIVE_CACHE_SECONDS:
            return item[0]
        self._kick_live_probe(room_id)
        return None

    def _kick_live_probe(self, room_id):
        from . import bili

        with self._live_lock:
            if room_id in self._live_pending:
                return
            self._live_pending.add(room_id)

        def run():
            try:
                session = bili.shared_session(self.cfg.cookies or None,
                                              self.cfg.sessdata or None,
                                              room_id=room_id)
                value = bili.live_status(session, room_id,
                                         timeout=LIVE_CHECK_TIMEOUT)
                if value is True:
                    available = bili.flv_available(
                        session, room_id, timeout=LIVE_CHECK_TIMEOUT)
                    if available is False:
                        value = False
                    elif available is None:
                        value = None
            except Exception as e:
                log(f"[{room_id}] 查直播状态失败 {type(e).__name__}: {e}，"
                    "按未知处理，稍后再探", "WARN")
                value = None
            with self._live_lock:
                self._live_cache[room_id] = (value, time.monotonic())
                self._live_pending.discard(room_id)
            # 主循环在等新探测结果（未知期间不 spawn）：结果回来立刻叫醒它。
            self._wake.set()

        threading.Thread(target=run, name=f"live-probe-{room_id}",
                         daemon=True).start()

    def _offline_interval(self, room, remark=None):
        from .post import activity, session

        if activity.active(room):
            return POST_RELIVE_RETRY_SECONDS
        try:
            if session.resumable_final(self.cfg.record_dir, room,
                                       remark=remark) is not None:
                return POST_RELIVE_RETRY_SECONDS
        except Exception as e:
            log(f"[{room}] 检查可续录旧稿失败 {type(e).__name__}: {e}", "WARN")
        return OFFLINE_RETRY_SECONDS

    def _adopt_active_final(self, room, pending, remark=None):
        """最新未公开旧稿有活着的 post job 但缺 session_resumable 时补标记。

        正常 hook/扫描器都会在起 job 前写标记；这里兜底旧数据或标记写入失败，
        避免复播时漏掉旧后处理，另开新场。只认 meta 里仍在跑的 job pid。
        """
        from .post import meta as post_meta
        from .post import proc, session

        try:
            latest = session.latest_final(self.cfg.record_dir, room,
                                          remark=remark)
        except Exception:
            return None
        if latest is None or session.is_public(latest):
            return None
        target = os.path.abspath(str(latest))
        if not any(os.path.abspath(str(item.video)) == target for item in pending):
            return None
        try:
            data = post_meta.load_meta(latest) or {}
            if data.get("session_resumable") is False:
                # 已明确被 workflow/finalize 清掉（后处理结束、私有 hold 或失败）：
                # 不能因为 job 进程还没退干净就把它反推回可续录。
                return None
            pid = int(data.get("post_job_pid") or 0)
            if not (pid and proc.pid_alive(pid) and proc.is_post_job_pid(pid)):
                return None
            post_meta.update_meta(latest, session_resumable=True)
        except Exception as e:
            log(f"[{room}] 补记活跃旧稿续录标记失败 {type(e).__name__}: {e}", "WARN")
            return None
        log(f"[{room}] 最新未公开旧稿有活跃后处理但缺续录标记，补标记后中止", "WARN")
        return latest

    def _prepare_relive(self, room, remark=None):
        from .post import activity, session

        try:
            final = session.resumable_final(self.cfg.record_dir, room,
                                            remark=remark)
        except Exception as e:
            log(f"[{room}] 检查可续录旧稿失败 {type(e).__name__}: {e}", "WARN")
            return "new"
        pending_all = [item for item in activity.active(room)
                       if not session.is_public(item.video)]
        if final is None and pending_all:
            final = self._adopt_active_final(room, pending_all, remark)
        if final is None:
            if pending_all:
                log(f"[{room}] 旧稿已公开或后处理已结束，按新一场开录")
            return "new"
        target = os.path.abspath(str(final))
        # 只中止对应这个最新旧稿的活动；同房间更老稿的 job 不在本次合并范围。
        pending = [item for item in pending_all
                   if os.path.abspath(str(item.video)) == target]
        if pending:
            log(f"[{room}] 复播且最新旧稿未公开，直接杀掉旧后处理并续录同一场")
            activity.abort(pending)
            if not activity.wait(pending, POST_ABORT_WAIT_SECONDS):
                log(f"[{room}] 旧稿后处理进程还没退出，稍后重试续录", "WARN")
                return "wait"
            try:
                final = session.resumable_final(self.cfg.record_dir, room,
                                                remark=remark)
            except Exception:
                final = None
            if final is None:
                log(f"[{room}] 旧稿已公开或后处理已结束，按新一场开录")
                return "new"
        return "resume"

    def _old_final_public(self, room, remark=None):
        from .post import session

        try:
            final = session.latest_final(self.cfg.record_dir, room,
                                         remark=remark)
            return bool(final is not None and session.is_public(final))
        except Exception:
            return False

    def _restart_dead(self, now):
        for slot in self.slots:
            try:
                self._restart_slot(slot, now)
            except Exception as e:
                room = getattr(slot.worker, "room", "?")
                log(f"[{room}] 重启检查失败 {type(e).__name__}: {e}，"
                    "稍后重试", "ERR")
                try:
                    delay = slot.backoff.next_delay()
                except Exception:
                    delay = 5.0
                slot.retry_at = now + max(1.0, delay)

    def _restart_slot(self, slot, now):
        worker = slot.worker
        if worker.is_alive() or now < slot.retry_at:
            return
        pipeline = getattr(worker, "pipeline", None)
        disk_full = getattr(pipeline, "disk_full", None)
        if disk_full is not None and disk_full():
            # 写失败可能正好落在上一轮 _check_disk 扫完之后、worker 退出之前；
            # 槽位一换新 worker 就再也看不到这个信号，所以重拉前再兜一次。
            self._block_on_disk(self.workers, "有房间写盘失败（磁盘满或配额用尽）")
        if self._disk_low:
            # _check_disk 的 block_sessions 只落在当时那个 worker 实例上，
            # worker 退出后新实例的 _blocked 是空的，照着重拉就会在满盘上
            # 再开一场。阻断状态必须放在 Daemon 级：低水位期间不 spawn，
            # 只把 retry_at 排到下一次磁盘检查；恢复后 _check_disk 写探针
            # 成功才清标记，下一轮自然重拉。
            slot.retry_at = now + DISK_LOW_RETRY_SECONDS
            if not self._disk_low_warned:
                self._disk_low_warned = True
                log(f"[{worker.room}] 磁盘问题未解除，暂不重拉 worker"
                    f"（随每 {DISK_LOW_RETRY_SECONDS:.0f} 秒一次的磁盘检查复查）",
                    "WARN")
            return
        if not getattr(worker, "ended_by_offline", False):
            from .post import activity, session

            try:
                resumable = session.resumable_final(
                    self.cfg.record_dir, worker.room,
                    remark=worker.remark) is not None
            except Exception:
                resumable = False
            # 只有真有过期后处理活动需要中止时才先探活；没有活动时直接重拉 worker，
            # 避免 API 未知把崩溃重拉无限挡在探测上。
            if resumable and activity.active(worker.room):
                live = self._room_live(worker.room)
                if live is None:
                    slot.retry_at = time.monotonic() + 2.0
                    return
                if live and self._prepare_relive(worker.room,
                                                 worker.remark) == "wait":
                    slot.retry_at = time.monotonic() + POST_ABORT_RETRY_SECONDS
                    return
        if getattr(worker, "ended_by_offline", False):
            # 下播是正常结束，不算崩溃：等它复播，别一场接一场开空录音。
            live = self._room_live(worker.room)
            if live is None:
                # 状态还在后台查，先别开一场空录音；探针完成会叫醒主循环。
                # 未知结果有缓存窗口：期间别再拉空场，等过期后再探一次。
                # 探针可能在 _room_live 返回后才写入结果，这里补看一眼缓存。
                with self._live_lock:
                    pending = worker.room in self._live_pending
                    item = self._live_cache.get(worker.room)
                known = item is not None and item[0] is not None
                slot.retry_at = now if (pending or known) else now + LIVE_CACHE_SECONDS
                return
            if not live:
                interval = self._offline_interval(worker.room, worker.remark)
                if worker.room not in self._offline_warned:
                    self._offline_warned.add(worker.room)
                    log(f"[{worker.room}] 已下播，等复播后再开录"
                        f"（每 {interval:.0f} 秒探一次）", "INFO")
                slot.retry_at = now + interval
                return
            self._offline_warned.discard(worker.room)
            action = self._prepare_relive(worker.room, worker.remark)
            if action == "wait":
                slot.retry_at = time.monotonic() + POST_ABORT_RETRY_SECONDS
                return
            log(f"[{worker.room}] 复播了，重新开录")
            slot.backoff.reset()
            slot.crashes = []
            delay = 0.0
        else:
            if now - slot.spawned_at >= slot.backoff.stable:
                slot.backoff.reset()
            delay = slot.backoff.next_delay()
            # 这一次是立刻重拉，delay 只是「再崩就等这么久」的下限
            log(f"[{worker.room}] worker 已退出，立刻重拉"
                f"（再崩则退避 {delay:.0f} 秒）", "WARN")
            slot.crashes = [t for t in slot.crashes if now - t < 300] + [now]
            if len(slot.crashes) >= 3:
                log(f"[{worker.room}] 5 分钟内已崩 {len(slot.crashes)} 次，"
                    f"检查配置或上游，别让它一直空转", "ERR")
        # 新一场要开了：未公开旧稿的续录已在上面的复播判定里中止过后处理；
        # 旧稿已经公开时不再动它的后处理，让它自己收尾（新一场开新文件）。
        request_cancel = getattr(
            getattr(worker, "pipeline", None), "request_cancel", None)
        if request_cancel is not None and not self._old_final_public(
                worker.room, worker.remark):
            try:
                request_cancel()
            except Exception as e:
                log(f"[{worker.room}] 取消上一场后处理失败 "
                    f"{type(e).__name__}: {e}", "WARN")
        new = self._spawn(worker.room, worker.remark, worker.port)
        new.start()
        slot.worker = new
        slot.retry_at = now + delay
        slot.spawned_at = now

    def stop(self):
        # 信号路径会调两次，收尾只做一遍：重复 join + drain 会把关机拖到两倍预算。
        with self._stop_lock:
            if self._stopped.is_set():
                return
            self._stopped.set()
        self._wake.set()
        if getattr(self, "scanner", None) is not None:
            self.scanner.stop()
        log("daemon: 收到停止信号，收尾中")
        deadline = time.monotonic() + SHUTDOWN_BUDGET
        workers = self.workers
        for worker in workers:
            try:
                worker.stop()
            except Exception as e:
                room = getattr(worker, "room", "?")
                log(f"[{room}] 停止 worker 失败 {type(e).__name__}: {e}", "WARN")
        join_by = min(deadline, time.monotonic() + SHUTDOWN_JOIN_SECONDS)
        for worker in workers:
            try:
                worker.join(timeout=max(0.0, join_by - time.monotonic()))
            except Exception as e:
                room = getattr(worker, "room", "?")
                log(f"[{room}] 等待 worker 退出失败 {type(e).__name__}: {e}", "WARN")
        self._drain_post(max(0.0, deadline - time.monotonic()))

    def _drain_post(self, timeout=None):
        """等封口后触发的后处理跑完再退出。

        后处理在封口后启动，daemon 收到停止信号时可能正传到一半；以前这里只等
        15 秒，worker 一 join 完进程就退，正在传的稿件被直接丢掉（2026-12-14 实测：
        分片传完、还没来得及建稿，上传断在半路）。等不到就留痕迹，
        下次启动扫描器会按 meta 的 stage 接着处理。
        """
        alive = record.active_hooks()
        if not alive:
            return
        timeout = max(1.0, timeout if timeout is not None else SHUTDOWN_BUDGET)
        log(f"daemon: 等后处理收尾（最多 {timeout:.0f} 秒）：{', '.join(alive)}")
        deadline = time.monotonic() + timeout
        while True:
            record.wait_hooks(timeout=max(0.0, deadline - time.monotonic()))
            alive = record.active_hooks()
            # 等待期间可能有恢复线程又拉起了新 hook（如 recover-all -> post-*），
            # 再快照一次，直到没有活动钩子或预算耗尽。
            if not alive or time.monotonic() >= deadline:
                break
        if alive:
            # 后处理 job 在独立进程组里，daemon 退出不会自动带走它；预算内没结束就
            # 直接杀掉整棵进程树，marker/临时产物留给下次启动清理，避免孤儿继续上传。
            from .post import activity

            active = activity.active()
            if active:
                log(f"daemon: 后处理仍未结束，直接中止进程组并交给下次启动清理"
                    f"（{', '.join(alive)}）", "WARN")
                activity.abort(active)
                activity.wait(active, 3.0)
            else:
                log(f"daemon: 后处理还没跑完就退出了（{', '.join(alive)}），"
                    f"下次启动扫描器会接着处理", "WARN")

    def _check_workers(self, now):
        """worker 线程还活着但管线卡住了（出帧线程不转、帧数不动），重启这一路。"""
        for slot in self.slots:
            try:
                self._check_worker(slot, now)
            except Exception as e:
                room = getattr(slot.worker, "room", "?")
                log(f"[{room}] 看门狗检查失败 {type(e).__name__}: {e}，"
                    "跳过这一轮", "WARN")

    def _check_worker(self, slot, now):
        worker = slot.worker
        if not worker.is_alive():
            return
        health = worker.pipeline.health()
        # 只有正在录的场次才谈得上"卡住"：没开播时本来就没有帧和 tick
        if not health.get("recording"):
            return
        limit = (STALL_SECONDS_RECONNECTING if health.get("reconnecting")
                 else STALL_SECONDS)
        stuck = health["tick_age"] is not None and health["tick_age"] > limit
        frames = health["frames"]
        if frames != slot.last_frames:
            slot.last_frames = frames
            slot.last_frames_at = now
        elif slot.last_frames_at == 0.0:
            slot.last_frames_at = now
        elif now - slot.last_frames_at > limit:
            stuck = True
        if stuck:
            log(f"[{worker.room}] 管线一段时间没进展，重启这一路", "ERR")
            slot.last_frames_at = now
            worker.stop()

    def _block_on_disk(self, workers, reason):
        if not self._disk_low:
            log(f"disk: {reason}，收尾当前场次并暂停开新场", "ERR")
        self._disk_low = True
        for worker in workers:
            room = getattr(worker, "room", "?")
            try:
                worker.pipeline.finish_session("disk")
            except Exception as e:
                log(f"[{room}] 磁盘阻断时收尾当前场次失败 {type(e).__name__}: {e}",
                    "WARN")
            try:
                worker.pipeline.block_sessions()
            except Exception as e:
                log(f"[{room}] 磁盘阻断时暂停开新场失败 {type(e).__name__}: {e}",
                    "WARN")
            # worker 的 disk_full 是一次性信号，看到就消费；是否恢复由 Daemon 级
            # 的 _disk_low 加写探针决定，不能因为下一次检查读不到信号就判恢复。
            try:
                worker.pipeline.clear_disk_full()
            except Exception as e:
                log(f"[{room}] 清除写盘失败信号失败 {type(e).__name__}: {e}",
                    "WARN")

    def _check_disk(self, now):
        # 正常状态下每 5 分钟查一次，不是原来的 30 分钟。写满如果发生在两次检查
        # 之间，这一场会一直写到 OSError 才停，中间可能已经把文件写坏。
        # 一次 statvfs 的代价可以忽略，没必要省。
        workers = self.workers
        failed = []
        for w in workers:
            try:
                if w.pipeline.disk_full():
                    failed.append(w)
            except Exception as e:
                room = getattr(w, "room", "?")
                log(f"[{room}] 读取写盘失败信号异常 {type(e).__name__}: {e}，"
                    "跳过这一路信号", "WARN")
        interval = DISK_LOW_RETRY_SECONDS if self._disk_low else 300.0
        # 写盘失败不能等 300 秒那一拍：worker 可能已经退出，槽位一换新 worker
        # 就再也看不到旧 pipeline 的失败信号了。有失败信号就立刻进检查。
        if not failed and now and now - self._last_disk_check < interval:
            return
        self._last_disk_check = now or time.monotonic()
        try:
            os.makedirs(self.cfg.record_dir, exist_ok=True)
            free = shutil.disk_usage(self.cfg.record_dir).free
        except OSError as e:
            log(f"disk: 查不到剩余空间 {e}", "WARN")
            if failed:
                self._block_on_disk(workers, "有房间写盘失败（磁盘满或配额用尽）")
            return
        # 两条独立的信号都会导致"不能继续写"：
        #   1. 剩余空间低于阈值（正常的水位兜底）；
        #   2. 某一路真的写盘失败了。后者剩余空间未必变小——配额用尽、
        #      inode 用尽、挂载点变只读都会这样，光看 free 会漏。
        # 失败信号消费掉之后，Daemon 级的 _disk_low 必须一直锁存到写探针成功：
        # free 高不代表写得了，只看 free 会 60 秒后就误报恢复并重拉。
        need = self.cfg.disk_min_gb * 1024 ** 3
        if free < need or failed:
            reason = (f"剩余 {free / 1024 ** 3:.1f}GB 低于阈值 {self.cfg.disk_min_gb:g}GB"
                      if free < need else "有房间写盘失败（磁盘满或配额用尽）")
            self._block_on_disk(workers, reason)
            return
        if self._disk_low:
            if not _record_dir_writable(self.cfg.record_dir):
                log(f"disk: 剩余 {free / 1024 ** 3:.1f}GB，但 {self.cfg.record_dir} "
                    f"写探针失败，继续暂停开新场", "ERR")
                return
            log(f"disk: 剩余 {free / 1024 ** 3:.1f}GB，恢复录制")
        self._disk_low = False
        # 恢复后下一个低水位窗口要能重新告警，_restart_dead 也才会再放行 spawn。
        self._disk_low_warned = False
        for worker in workers:
            try:
                worker.pipeline.unblock_sessions()
            except Exception as e:
                room = getattr(worker, "room", "?")
                log(f"[{room}] 解除写盘阻断失败 {type(e).__name__}: {e}", "WARN")
