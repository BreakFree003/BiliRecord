"""文本产物按月归档：flv 已不存在的场次，把 sidecar 移进 `archive/YYYY-MM/`。

BiliRecord 的产物平铺在 `record_dir` 顶层。cleanup 删掉 flv 之后，`.srt` /
`.analysis.md` / `.toc.txt` / `.meta.json` 这些还留在根目录，候选扫描、人工翻目录
都会被历史文件淹没。归档只看「对应的 flv 还在不在」，不看 stage、mtime：
flv 在 = 场次还在处理，sidecar 是它的入口，留着；flv 不在 = 场次已收尾，移走。
但 flv 不在也可能是异常（人工误删 / 崩溃窗口），所以移动 meta 之前再核对一次
状态：只有 `cleaned` 或终态才归档，非终态留在原地并告警，别把现场搬走。

月份取文件名里的录制开始日期（`YYYY-MM-DDTHH_MM_SS`），不按文件时间：mtime 会
被补写 meta 刷新，按它分月会把同一场分到不同月份。

`archive/` 根下平铺的旧源段（flv 及其 sidecar）也按同样规则收拢进月份子目录，
与按月归档的文本产物放在一起。flv 本体不在根目录归档（处理中的场次由
cleanup 负责），只有已经在 `archive/` 里的历史源段会被收拢。

移动前对「flv 还存在的场次」（archive/ 根下平铺的历史段）做一次非阻塞视频锁
探测：拿不到锁就跳过，避免和 --reprocess / 扫描器抢同一份产物。根目录里
flv 已不存在的 sidecar 不加锁——没有 flv 就没有进程会处理它，加锁只会凭空造一个没人认的 .meta.lock。

sidecar 对应的 flv 只按文件名契约反推（`{remark}_{room}_{stamp}.flv`，remark 里
可以有下划线）：反推不出 base 的名字（`{room}_native_{stamp}_{port}.flv` 这类
非契约产物）不猜，WARN 后留在原地。`.meta.lock`（视频锁）和 `.meta.json.lock`
（meta 更新锁）都不是产物，不归档。flv 已不在但 meta 里没有 stage（人工清过）
的场次同样只告警、不搬，别把没查清现场的目录搬走。

整组重名顺延时 flv 与它的 sidecar 用**同一个** `.N` 后缀：逐文件各加各的会把
配对拆散（`X.flv.1` 配 `X.flv.meta.json`），归档后 stage/bvid 与文件对不上。

执行顺序：cleanup 必须先于 archive。cleanup 判 stage 要读根目录的 meta.json，
归档先把它移走会让 flv 永远不满足删除判据。
"""

import os
import re
from pathlib import Path

from . import meta, state

_STAMP_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2})_(\d{2})_(\d{2})")
# 产物文件名契约（与 post/scanner.py 的 _NAME_RE 同规则）。这里不 import scanner：
# scanner 会 import archive，反向 import 成环。remark 允许包含下划线和点。
_CONTRACT_RE = re.compile(
    r"^(?P<base>.+_\d+_\d{4}-\d{2}-\d{2}T\d{2}_\d{2}_\d{2}\.flv)(?P<suffix>\..+)?$"
)
# 录制 / 合并 / 原子写在途的临时文件：对应 flv 可能还没封口，移走就打断在跑的场次。
_TRANSIENT_SUFFIXES = (".part", ".broken", ".merging", ".tmp")


def _is_transient(name):
    return name.endswith(_TRANSIENT_SUFFIXES)


def _is_lock(name):
    return name.endswith(meta.LOCK_SUFFIXES)


def _month(name):
    """文件名里的开播月（YYYY-MM）；解析不出返回 None。"""
    matches = _STAMP_RE.findall(name)
    if not matches:
        return None
    year, month = matches[-1][:2]
    return f"{year}-{month}"


def _flv_base(name):
    """sidecar 名 → 对应 flv 名；不是契约名返回 None。

    只认 `{remark}_{room}_{stamp}.flv`（或其 sidecar `...flv.{suffix}`）：时间戳
    前面必须有房间号、后面紧跟 `.flv`。按时间戳末尾切会把
    `{room}_native_{stamp}_{port}.flv` 这类非契约名也反推出一个假 base，进而把
    flv 还在的场次 sidecar 搬走。
    """
    match = _CONTRACT_RE.match(name)
    return match.group("base") if match else None


def _group_targets(paths, month_dir):
    """整组一起定目标名：重名时整组加同一个 `.N` 后缀，保持 flv↔sidecar 配对。

    archive 里已有的那份不能被覆盖，源文件也不能留在原地。逐文件独立顺延会把
    `X.flv` 改成 `X.flv.1` 而 `X.flv.meta.json` 不变，归档后 meta 配到旧文件上。
    """
    for index in range(1000):
        suffix = "" if index == 0 else f".{index}"
        targets = [month_dir / (path.name + suffix) for path in paths]
        if not any(target.exists() for target in targets):
            return targets
    raise OSError(f"归档重名顺延超过 1000 次：{month_dir}")


def _move(source, target, dry_run, out, log):
    renamed = "" if target.name == source.name else f"（重名，改名为 {target.name}）"
    if dry_run:
        log(f"archive: [dry-run] 将归档 {source.name} → archive/{target.parent.name}/"
            + renamed)
        out["moved"].append(str(source))
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(str(source), str(target))
    except OSError as e:
        log(f"archive: 归档失败 {source.name}: {e}", "WARN")
        return
    log(f"archive: 已归档 {source.name} → archive/{target.parent.name}/{renamed}")
    out["moved"].append(str(source))


def _archivable(video, log):
    """flv 已不在的场次能不能归档：只认 cleaned 或终态。

    meta 存在但**没有 stage**（人工改过）时状态未知，
    明确告警并留在原地：静默搬走等于把一个要重跑、要人工判断的现场藏进归档。
    """
    video_meta = meta.load_meta(video)
    if not video_meta:
        return True
    stage = video_meta.get("stage")
    if stage is None:
        log(
            f"archive: {video.name} 的 flv 不在且 meta 无 stage（可能被人工清过），"
            "状态未知，暂不归档（先确认这场是否还要重跑）",
            "WARN",
        )
        return False
    if not isinstance(stage, str):
        log(
            f"archive: {video.name} 的 flv 不在且 meta stage 异常（{stage!r}），"
            "状态未知，暂不归档（先确认这场是否还要重跑）",
            "WARN",
        )
        return False
    if stage == "cleaned" or stage in state.DONE_STAGES:
        return True
    log(
        f"archive: {video.name} 的 flv 不在但 stage={stage} 不是终态，"
        "暂不归档（先查 flv 为什么不见了）",
        "WARN",
    )
    return False


def _locked_archive(video, paths, month_dir, dry_run, out, log):
    """移动前对还在的场次做非阻塞视频锁探测；拿不到锁整组跳过。

    `video` 不存在（根目录 sidecar 的标准情形）时不加锁：没有 flv 就没有
    --reprocess / 扫描器会处理它，加锁只会凭空造一个没人认的 .meta.lock。
    整组重名顺延时 flv 与 sidecar 用同一个后缀，见 `_group_targets`。
    """
    targets = _group_targets(paths, month_dir)
    if dry_run:
        for path, target in zip(paths, targets, strict=True):
            _move(path, target, dry_run, out, log)
        return
    fd = None
    if video.exists():
        fd, locked = meta.try_lock(video)
        if not locked:
            log(f"archive: {video.name} 正被别的进程处理，本轮跳过", "WARN")
            return
    try:
        for path, target in zip(paths, targets, strict=True):
            _move(path, target, dry_run, out, log)
    finally:
        if fd is not None:
            meta.release_lock(fd)


def _archive_sidecars(root, dry_run, out, log):
    """根目录里 flv 已经不在的文本产物，按开播月移走。"""
    groups = {}
    for path in sorted(root.iterdir()):
        if not path.is_file() or path.name.endswith(".flv"):
            continue
        if _is_lock(path.name) or _is_transient(path.name):
            continue
        if ".flv" not in path.name:
            continue
        base = _flv_base(path.name)
        month = _month(path.name)
        if base is None or month is None:
            log(
                f"archive: {path.name} 反推不出契约名对应的 flv"
                f"（{{remark}}_{{room}}_{{stamp}}.flv 规则），跳过不搬",
                "WARN",
            )
            continue
        if (root / base).exists():
            continue
        groups.setdefault((base, month), []).append(path)
    for (base, month), paths in sorted(groups.items()):
        try:
            video = root / base
            if not _archivable(video, log):
                continue
            _locked_archive(video, paths, root / "archive" / month, dry_run, out,
                            log)
        except Exception as e:
            log(f"archive: 归档 {base} 失败 {type(e).__name__}: {e}，跳过这一组",
                "WARN")


def _gather_flat_archive_files(root, dry_run, out, log):
    """archive/ 根下平铺的历史源段（flv 与 sidecar）收进月份子目录。"""
    archive_root = root / "archive"
    if not archive_root.is_dir():
        return
    groups = {}
    for path in sorted(archive_root.iterdir()):
        if not path.is_file() or _is_transient(path.name):
            continue
        if _is_lock(path.name):
            continue
        month = _month(path.name)
        if month is None:
            continue
        base = _flv_base(path.name)
        if base is None:
            log(
                f"archive: {path.name} 反推不出契约名对应的 flv"
                f"（{{remark}}_{{room}}_{{stamp}}.flv 规则），跳过不搬",
                "WARN",
            )
            continue
        groups.setdefault((base, month), []).append(path)
    for (base, month), paths in sorted(groups.items()):
        try:
            _locked_archive(
                archive_root / base, paths, archive_root / month, dry_run, out,
                log
            )
        except Exception as e:
            log(f"archive: 收拢 {base} 失败 {type(e).__name__}: {e}，跳过这一组",
                "WARN")


def run_archive(record_dir, config, log, dry_run=False):
    """归档一趟 record_dir，返回 {"moved": [源路径, ...]}。

    `config` 目前不参与判定，保留在签名里与 cleanup 对称，接线侧不用分两套。
    """
    log = log or (lambda msg, level="INFO": None)
    root = Path(record_dir)
    out = {"moved": []}
    if not root.is_dir():
        log(f"archive: 录播目录不存在 {root}", "WARN")
        return out
    _archive_sidecars(root, dry_run, out, log)
    _gather_flat_archive_files(root, dry_run, out, log)
    log(f"archive: 归档 {len(out['moved'])} 个文件")
    return out
