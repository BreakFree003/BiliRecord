import contextlib
import fcntl
import json
import os
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from . import state

CACHE_DIR = Path.home() / ".cache" / "bilirec"
_ASR_LOCK_PATH = CACHE_DIR / "asr.lock"

# 派生自状态机(bilirec/post/state.py),不要在这里手写第二份集合字面量。
_DONE_STAGES = state.DONE_STAGES

# meta 里留痕的转移历史长度:够还原「怎么走到这一步」,又不至于把 meta 撑大
_STAGE_HISTORY_LIMIT = 10
_STAGE_VIOLATION_LIMIT = 5

# 同一进程内可能有两个线程同时写同一份 meta（后台上传线程落 bvid/avid，主线程写
# 转录/分析进度）：`update_meta` 是 read-modify-write，不串行就会互相覆盖——后写的
# 线程读到旧快照，把先写线程刚落盘的 bvid 抹掉，崩溃窗口守卫随之失效。
# 锁按视频分：A 场等自己的跨进程锁时，B 场的 meta 更新不能被一起堵住。
_UPDATE_LOCKS = {}
_UPDATE_LOCKS_GUARD = threading.Lock()


def _video_update_lock(video):
    key = os.path.abspath(str(video))
    with _UPDATE_LOCKS_GUARD:
        lock = _UPDATE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _UPDATE_LOCKS[key] = lock
        return lock


def _remark_lock_path(remark):
    """每主播候选扫描锁路径（.cache/bilirec/scan-{remark}.lock）。"""
    return CACHE_DIR / f"scan-{remark}.lock"


def try_remark_lock(remark):
    """对候选扫描做按主播非阻塞互斥锁（固定路径，跨进程）。

    成功返回 fd（调用方须 try/finally 释放），失败返回 None。
    锁文件按主播名区分（scan-{remark}.lock）：同一主播同一时刻只允许一个
    进程扫描处理（settle 挂起长驻时同主播新进程拿不到锁，等定稿）；
    不同主播互不阻塞（2026-08-26 修复：原全局锁被 A 主播 settle 挂起
    长驻持有，B 主播下播触发全部被拒——测试事故）。
    """
    lock_path = _remark_lock_path(remark)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except (BlockingIOError, OSError):
        os.close(fd)
        return None


def release_remark_lock(fd):
    """释放每主播候选扫描锁。"""
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


VIDEO_LOCK_SUFFIX = ".meta.lock"
UPDATE_LOCK_SUFFIX = ".meta.json.lock"
LOCK_SUFFIXES = (VIDEO_LOCK_SUFFIX, UPDATE_LOCK_SUFFIX)


def _meta_path(video):
    return Path(str(video) + ".meta.json")


def _lock_path(video):
    return Path(str(video) + VIDEO_LOCK_SUFFIX)


def _update_lock_path(video):
    # 和 try_lock 用不同的文件：POSIX flock 对同一进程的两次 open 也会互斥，
    # 已经持有视频锁的进程再 flock 同一个文件会把自己锁死。
    return Path(str(video) + UPDATE_LOCK_SUFFIX)


class MetaCorruptError(RuntimeError):
    """meta 文件存在但无法解析：拒绝覆盖，避免丢失 bvid 等防重投凭据。"""


def load_meta(video):
    p = _meta_path(video)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    return data if isinstance(data, dict) else None


def is_corrupt(video):
    """meta 文件存在但读不出 dict（JSON 损坏或不是对象）。"""
    return _meta_path(video).exists() and load_meta(video) is None


def save_meta(video, meta):
    p = _meta_path(video)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(p))
        # meta 里的 bvid 是唯一防重投凭据：rename 没落盘，崩一次就会重投一篇。
        try:
            dfd = os.open(str(p.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _cross_process_update_lock(video, timeout=5.0):
    """update_meta 的跨进程互斥：daemon 的后处理线程和独立 --reprocess/--cleanup
    进程同时写同一份 meta 时，read-modify-write 会互相覆盖（丢 bvid 就是重复投稿）。

    等锁最多 `timeout` 秒；拿不到只告警并继续（不能因为一把锁把流水线卡死），
    此时只剩进程内锁，退化行为与旧版一致。
    """
    path = _update_lock_path(video)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as e:
        print(f"  警告: 打不开 meta 更新锁 {path}: {e}", file=sys.stderr)
        yield
        return
    deadline = time.monotonic() + timeout
    got = False
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = True
            break
        except (BlockingIOError, OSError):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
    if not got:
        print(f"  警告: 等 meta 更新锁超时 {path}，本次只保证进程内互斥",
              file=sys.stderr)
    try:
        yield
    finally:
        if got:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        else:
            os.close(fd)


def update_meta(video, **updates):
    """唯一写入口:改 stage 时顺带校验状态机转移 + 留痕。

    状态机判定放在这里而不是各调用点,是因为 stage 的写入点有 40+ 处:
    逐个调用点补校验必然漏,而漏掉的那一处正是终态被覆盖的地方
    (2026-10 的 `article_rejected` 事故)。非法转移默认**只记不抛**——
    判定不得成为新的停机原因;`BILIREC_STATE_STRICT=1` 时抛 `StateViolation`,
    供测试与 `--status` 的自检路径用。
    """
    with _video_update_lock(video), _cross_process_update_lock(video):
        loaded = load_meta(video)
        if loaded is None and _meta_path(video).exists():
            raise MetaCorruptError(
                f"meta 文件存在但读不出来：{_meta_path(video)}；"
                "先备份后修复或删除，拒绝覆盖"
            )
        meta = loaded or {}
        prev = meta.get("stage")
        new = updates.get("stage")
        violation = None
        if new is not None and new != prev:
            # 只改内存并取回违规原因;**先落盘再决定抛不抛** —— 抛在 save_meta 之前
            # 等于「严格模式下一违规反而不留痕」,排障时连现场都没有。
            violation = _record_transition(meta, prev, new)
        meta.update(updates)
        meta["updated_at"] = datetime.now(UTC).isoformat()
        save_meta(video, meta)
    if violation is not None:
        if state.strict():
            raise state.StateViolation(f"{Path(str(video)).name}: {violation}")
        print(
            f"  警告: 状态机非法转移 {Path(str(video)).name}: {prev} → {new}: {violation}",
            file=sys.stderr,
        )
    return meta


def _record_transition(meta, prev, new):
    """在内存 meta 里留痕(历史 + 非法转移),返回违规原因(合法则 None)。"""
    history = list(meta.get("stage_history") or [])
    history.append(new)
    meta["stage_history"] = history[-_STAGE_HISTORY_LIMIT:]

    problems = state.check_transition(prev, new)
    if not problems:
        return None
    violations = list(meta.get("stage_violations") or [])
    violations.append(
        {
            "from": prev,
            "to": new,
            "why": problems[0],
            "at": datetime.now(UTC).isoformat(),
        }
    )
    meta["stage_violations"] = violations[-_STAGE_VIOLATION_LIMIT:]
    return problems[0]


def is_done(video):
    """meta stage 是否为已完成。"""
    meta = load_meta(video)
    if not meta:
        return False
    stage = meta.get("stage")
    return isinstance(stage, str) and stage in _DONE_STAGES


def try_lock(video):
    """对视频做非阻塞排他锁。

    成功返回 (fd, True)，失败返回 (None, False)。
    fd 在整个 _run() 生命周期内持有，进程退出自动释放。
    """
    lock_file = _lock_path(video)
    try:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError:
        return None, False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd, True
    except (BlockingIOError, OSError):
        os.close(fd)
        return None, False


def release_lock(fd):
    """释放视频级排他锁。"""
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def acquire_asr_lock():
    """全局阻塞型 ASR 串行锁，保证同一时刻只有一个 mlx-qwen3-asr 进程。"""
    _ASR_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(_ASR_LOCK_PATH), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        print("  等待 ASR 锁（其他转录可能在进行）...", file=sys.stderr, flush=True)
        fcntl.flock(fd, fcntl.LOCK_EX)
        print("  获取 ASR 锁", file=sys.stderr, flush=True)
        return fd
    except BaseException:
        os.close(fd)
        raise


def release_asr_lock(fd):
    """释放 ASR 锁。"""
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
