"""录制产物清理：删已终态的 flv 和它自己的中间产物。

产物在 `record_dir` 顶层平铺：`{remark}_{room}_{stamp}.flv` 加同名 sidecar。

判据只从 `state` 的派生集合来，不在这里手写 stage 字面量：
- `DONE_STAGES`，或已公开视频（有 bvid 且 stage ∈ `PUBLIC_VIDEO_STAGES`）：
  按 `video_retention_days` × 24 小时到期删，刚完成还没到期的留着；
- `HUMAN_GATED`：`human_gated_retention_days` > 0 且到期才删，默认永不自动删
  （这些场次还要改稿重投）；
- `needs_manual`：永不自动删；
- hold（meta 有 `wait_reason`：等人工翻公开 / 等开关 / 不可重试失败）：永不自动删，
  这些场次在等人或等配置变化，不是终态也不是可重试失败；
- 其余（处理中 / 可自动重试）：保留。
`video_retention_days = 0` 只关掉前面那档按天清理，人工闸门的
`human_gated_retention_days` 仍独立生效；两者都为 0 才是整趟关闭。

到期按**文件名里的录制开始时刻**算，不按 mtime：mtime 会随合并、补写 meta
漂移，按日期边界判会在凌晨误删昨晚刚处理完的场次。

只删 flv 本体、依附它的中间产物（`.cover.jpg` / `.anchored.txt` / `.work/`）；
`.srt` / `.analysis.md` / `.toc.txt` / `.meta.json` 是保留产物，由 `archive.py`
按月归档。`.pi-sessions/` 不再自动清理，避免误删其他场次会话。删除前先写
`stage=cleaned` 再 unlink flv：崩在两步之间时 flv 还在、stage 已是 cleaned，
下一轮接着删。删除/收尾前都先做一次非阻塞视频锁探测，拿不到就跳过，避免和
--reprocess 或扫描器并发。
"""

import re
import shutil
import time
from pathlib import Path

from . import meta, state

_STAMP_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2})_(\d{2})_(\d{2})")
_META_SUFFIX = ".meta.json"
# 刚 mkdir 出来的房间目录还空着是正常的（录制端开录先建目录再落第一段）：
# 只回收超龄空目录，别把正在录的那场目录删掉。


def _start_epoch(name):
    """文件名里的录制开始时刻（本地时区 epoch）；解析不出返回 None。"""
    matches = _STAMP_RE.findall(name)
    if not matches:
        return None
    year, month, day, hour, minute, second = matches[-1]
    try:
        return time.mktime(
            time.strptime(
                f"{year}-{month}-{day}T{hour}:{minute}:{second}",
                "%Y-%m-%dT%H:%M:%S",
            )
        )
    except (ValueError, OverflowError):
        return None


def _expired(video, retention_days):
    if retention_days <= 0:
        return False
    started = _start_epoch(video.name)
    return started is not None and time.time() - started > retention_days * 86400


def _video_on_bilibili(video_meta):
    """B 站上有可下回来的公开视频：有 bvid，且 stage 在审核之后。"""
    stage = video_meta.get("stage")
    return (
        bool(video_meta.get("bvid"))
        and isinstance(stage, str)
        and stage in state.PUBLIC_VIDEO_STAGES
    )


def _is_deletable(video, video_meta, retention_days, human_days):
    """人工闸门优先于 needs_manual：它俩重叠，闸门有自己的保留期开关。"""
    stage = video_meta.get("stage")
    if stage is not None and not isinstance(stage, str):
        return False
    if stage == "cleaned":
        # 上一轮先写了 cleaned、崩在 unlink 之前：flv 还在就是没收完，继续删。
        return True
    if video_meta.get("wait_reason"):
        # hold：workflow 挂起等人工/等开关（远 next_retry_at + 原因）。这类场次不是
        # 终态，按保留期删掉就没有可处置的源文件了；清 hold（--reprocess）后再走保留期。
        return False
    if stage in state.HUMAN_GATED:
        return human_days > 0 and _expired(video, human_days)
    if state.needs_manual(video_meta):
        return False
    if stage in state.DONE_STAGES:
        return _expired(video, retention_days)
    return _video_on_bilibili(video_meta) and _expired(video, retention_days)


def _size(path):
    try:
        if path.is_dir():
            return sum(
                child.stat().st_size for child in path.rglob("*") if child.is_file()
            )
        return path.stat().st_size
    except OSError:
        return 0


def _record(out, path, size):
    out["deleted"].append(str(path))
    out["bytes_freed"] += size


def _unlink(path, dry_run, out, log, label="文件"):
    size = _size(path)
    if dry_run:
        log(f"cleanup: [dry-run] 将删除{label} {path.name}（{size / 1e6:.1f}MB）")
        _record(out, path, size)
        return True
    try:
        path.unlink()
    except OSError as e:
        log(f"cleanup: 删除{label}失败 {path}: {e}", "WARN")
        return False
    log(f"cleanup: 已删除{label} {path.name}（{size / 1e6:.1f}MB）")
    _record(out, path, size)
    return True


def _rmtree(path, dry_run, out, log, label="目录"):
    size = _size(path)
    if dry_run:
        log(f"cleanup: [dry-run] 将删除{label} {path.name}（{size / 1e6:.1f}MB）")
        _record(out, path, size)
        return True
    try:
        shutil.rmtree(path)
    except OSError as e:
        log(f"cleanup: 删除{label}失败 {path}: {e}", "WARN")
        return False
    log(f"cleanup: 已删除{label} {path.name}（{size / 1e6:.1f}MB）")
    _record(out, path, size)
    return True


def _delete_intermediates(video, dry_run, out, log):
    """flv 删了，这些就没人读了；文本产物不在此列。"""
    for suffix, label in ((".cover.jpg", "封面"), (".anchored.txt", "锚文本")):
        sidecar = Path(str(video) + suffix)
        if sidecar.is_file():
            _unlink(sidecar, dry_run, out, log, label=label)
    work_dir = Path(str(video) + ".work")
    if work_dir.is_dir():
        _rmtree(work_dir, dry_run, out, log, label="中间产物目录")


def _delete_video(video, video_meta, record_dir, dry_run, out, log):
    fd = None
    if not dry_run:
        fd, locked = meta.try_lock(video)
        if not locked:
            # 和 --reprocess / 扫描器并发时，删到一半的产物会被对方当成在跑的场次。
            log(f"cleanup: {video.name} 正被别的进程处理，本轮跳过", "WARN")
            return False
    try:
        if not dry_run:
            # 先落 cleaned 再删 flv：崩在 unlink 之前，下一轮凭 stage 继续收尾。
            # 反过来（先删 flv）一旦崩在中途，flv 没了而 meta 还是 done，源段就再
            # 也没人认领，且归档会把 meta 当终态移走。写失败仍继续删 flv：盘要腾。
            try:
                meta.update_meta(video, stage="cleaned")
            except OSError as e:
                log(f"cleanup: 写 cleaned 失败 {video.name}: {e}", "WARN")
        if not _unlink(video, dry_run, out, log):
            return False
        _delete_intermediates(video, dry_run, out, log)
        return True
    finally:
        if fd is not None:
            meta.release_lock(fd)


def _needs_source_recovery(video_meta):
    """flv 已不在的场次要不要补删中间产物与源段。

    只有 stage=cleaned 一种：先写 cleaned 后删 flv，崩在中间要补删中间产物。
    """
    return video_meta.get("stage") == "cleaned"


def _recover_cleaned(record_dir, dry_run, out, log):
    """上一轮删完 flv、崩在删源段之前：按 meta 补删。

    flv 已经不在，没有活场次会和这里并发（--reprocess 没有 flv 也跑不起来），
    所以不加视频锁——加锁只会凭空造一个没人认的 .meta.lock。
    """
    root = Path(record_dir)
    for meta_path in sorted(root.glob(f"*{_META_SUFFIX}")):
        video = Path(str(meta_path)[: -len(_META_SUFFIX)])
        try:
            if video.exists():
                continue
            video_meta = meta.load_meta(video) or {}
            if not _needs_source_recovery(video_meta):
                continue
            if not dry_run and video_meta.get("stage") != "cleaned":
                try:
                    meta.update_meta(video, stage="cleaned")
                except OSError as e:
                    log(f"cleanup: 写 cleaned 失败 {video.name}: {e}", "WARN")
            _delete_intermediates(video, dry_run, out, log)
        except Exception as e:
            log(f"cleanup: 补删 {video.name} 失败 {type(e).__name__}: {e}", "WARN")


def _orphan_locks(record_dir):
    """flv 已不存在的锁文件（视频锁与 meta 更新锁）：锁只对活着的 flv 有意义。"""
    root = Path(record_dir)
    orphans = []
    for suffix in meta.LOCK_SUFFIXES:
        for lock in sorted(root.glob(f"*{suffix}")):
            if not Path(str(lock)[: -len(suffix)]).exists():
                orphans.append(lock)
    return orphans


def run_cleanup(record_dir, config, log, dry_run=False):
    """清一趟 record_dir，返回 {"deleted": [...], "kept": [...], "bytes_freed": N}。

    `deleted` 是删掉（dry-run 时将要删）的路径；`kept` 是保留的产物 flv。
    `video_retention_days = 0` 只关掉「普通产物按天清理」，人工闸门那档由
    `human_gated_retention_days` 单独决定；两者都为 0 才算整趟关闭，返回
    `{"deleted": [], "kept": [], "bytes_freed": 0, "skipped": "disabled"}`。
    """
    log = log or (lambda msg, level="INFO": None)
    config = config or {}
    retention_days = int(config.get("video_retention_days") or 0)
    human_days = int(config.get("human_gated_retention_days") or 0)
    root = Path(record_dir)
    if retention_days <= 0 and human_days <= 0:
        log("cleanup: video_retention_days=0 且未开 human_gated_retention_days，清理已关闭")
        kept = sorted(str(p) for p in root.glob("*.flv")) if root.is_dir() else []
        return {"deleted": [], "kept": kept, "bytes_freed": 0, "skipped": "disabled"}

    out = {"deleted": [], "kept": [], "bytes_freed": 0}
    if not root.is_dir():
        log(f"cleanup: 录播目录不存在 {root}", "WARN")
        return out

    # 先补上一轮没收完的尾，再处理这一轮要删的：反过来的话，本轮刚删掉 flv 的
    # 场次会立刻被当「上一轮遗留」再删一次中间产物。
    _recover_cleaned(root, dry_run, out, log)
    for video in sorted(root.glob("*.flv")):
        try:
            video_meta = meta.load_meta(video) or {}
            if _is_deletable(video, video_meta, retention_days, human_days):
                _delete_video(video, video_meta, root, dry_run, out, log)
            else:
                out["kept"].append(str(video))
        except Exception as e:
            log(f"cleanup: 检查 {video.name} 失败 {type(e).__name__}: {e}，本轮跳过",
                "WARN")
            out["kept"].append(str(video))

    for lock in _orphan_locks(root):
        _unlink(lock, dry_run, out, log, label="孤儿锁")

    log(
        f"cleanup: 删除 {len(out['deleted'])} 个路径，"
        f"释放 {out['bytes_freed'] / 1e9:.2f}GB，保留 {len(out['kept'])} 个 flv"
    )
    return out
