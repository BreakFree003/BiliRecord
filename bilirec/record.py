"""录播文件命名、封口和后处理钩子。

文件名契约（本项目的后处理与外部消费方都按这个解析）：

    <record_dir>/{remark}_{room_id}_{YYYY-MM-DDTHH_MM_SS}.flv

录制中写成 `{最终名}.part`，收尾时 flush + fsync 后 rename 成最终名；钩子在 rename 之后
触发，拿到的是最终名。同一场直播内 worker/daemon 重启会按 B 站 `live_time` 续写同一个
`.part`；确认下播、换场或没有 worker 认领时，留下的 `.part` 能读出时长就封口，读不出就
改名 `.broken`，不留无人处理的文件。
"""

import os
import re
import threading
import time

STAMP = "%Y-%m-%dT%H_%M_%S"
PART_SUFFIX = ".part"
BROKEN_SUFFIX = ".broken"

_PART_RE = re.compile(
    r"^(?P<remark>.+)_(?P<room>\d+)_(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}_\d{2}_\d{2})"
    r"\.flv\.part$"
)

_hooks = []
_hooks_lock = threading.Lock()

_recover_lock = threading.Lock()
_recovering = set()


def _claim_recover_path(path):
    """认领一个待恢复的 .part；并发恢复（启动全库扫 + 开录前按房间扫）只放一路进去。"""
    key = os.path.abspath(path)
    with _recover_lock:
        if key in _recovering:
            return False
        _recovering.add(key)
        return True


def _release_recover_path(path):
    key = os.path.abspath(path)
    with _recover_lock:
        _recovering.discard(key)


_INVALID_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_remark(remark):
    """主播名要进文件名：去掉路径分隔符和文件系统保留字符，别让备注搞出子目录。"""
    cleaned = _INVALID_NAME.sub("_", str(remark or "room")).strip(" .")
    return cleaned or "room"


def session_paths(record_dir, remark, room_id, when=None):
    """返回 (最终路径, 录制中的 .part 路径)。

    同房间同一秒重开（崩溃重拉、复播）会算出同名文件，而开录是 `open(..., "wb")`，
    直接截断前一场还没封口的残留；封口时的 `os.replace` 又会覆盖同名 `.flv`。
    这里顺延一秒直到名字空闲。
    """
    base = when or time.localtime()
    for bump in range(120):
        stamp = time.strftime(STAMP, time.localtime(time.mktime(base) + bump))
        final = os.path.join(record_dir, f"{safe_remark(remark)}_{room_id}_{stamp}.flv")
        part = final + PART_SUFFIX
        if not os.path.exists(final) and not os.path.exists(part):
            return final, part
    stamp = time.strftime(STAMP, time.localtime())
    final = os.path.join(record_dir, f"{safe_remark(remark)}_{room_id}_{stamp}.flv")
    return final, final + PART_SUFFIX


def part_is_active(path):
    """这个 `.part` 是不是还有活着的写者在写。"""
    try:
        fh = open(path, "rb")
    except OSError:
        return False
    try:
        import fcntl

        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        fh.close()


def fsync_file(path):
    """把文件内容刷进盘；断电后 rename 才不会指向一段没落盘的正文。"""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def fsync_dir(path):
    """目录项本身也要落盘，否则 rename 可能断电后消失。"""
    try:
        fd = os.open(path or ".", os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def seal(part, final):
    """原子改名成最终名，并把正文和目录都刷盘。

    原来只 os.replace：kill -9 不怕（页缓存还在），但断电会丢最后一段，甚至
    rename 本身没落盘。
    """
    fsync_file(part)
    os.replace(part, final)
    fsync_dir(os.path.dirname(os.path.abspath(final)))
    return final


def has_content(path):
    """这段录像里有没有至少一个完整的 FLV tag。

    用来区分「重连撞出来的空段」和「短但真实的一段」。不能用文件大小或时长卡：
    断流时开出的段可能只有一两秒，但里面有可播的画面，删掉就是丢录像：
    未完成的录像一律保留，FLV 截断后前面仍可播放。这里只认"一个完整 tag 都凑不出来"才算空。

    非 FLV 的残留文件一律算「有内容」：判错方向的两边代价不对等，删掉真录像
    不可挽回，留一个可疑文件只是占点磁盘。
    """
    from . import flv
    from .flv import TAG_HEADER_LEN

    try:
        size = os.path.getsize(path)
        if size <= 0:
            return False
        with open(path, "rb") as fh:
            start = flv.first_tag_offset(fh)
            if start is None:
                return True
            if start + TAG_HEADER_LEN > size:
                return False
            fh.seek(start)
            tag = fh.read(TAG_HEADER_LEN)
            if len(tag) < TAG_HEADER_LEN:
                return False
            data_size = int.from_bytes(tag[1:4], "big")
            return start + TAG_HEADER_LEN + data_size <= size
    except OSError:
        return False


def parse_part_name(name):
    """从 `.part` 文件名里拆出 remark、room_id、时间戳。"""
    match = _PART_RE.match(name)
    if not match:
        return None
    return match.group("remark"), match.group("room"), match.group("stamp")


def room_part_paths(directory, room):
    """这个房间里仍在写的 `.flv.part` 路径；按文件名解析出的 room 精确匹配。

    不能用 `Path.glob(f"*_{room}_*.flv.part")`：别的房间 remark 里如果带
    `_<room>_` 字样，glob 会把它误认成这个房间正在录。
    """
    found = []
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return found
    for entry in entries:
        if not entry.is_file() or not entry.name.endswith(".flv.part"):
            continue
        parsed = parse_part_name(entry.name)
        if parsed is not None and parsed[1] == str(room):
            found.append(entry.path)
    return found


def lock_part(fh):
    """写者给已经打开的 `.part` 加独占锁，恢复线程据此判活。"""
    import fcntl

    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def scan_tags(path):
    """一次遍历拿到封口要的事实。

    返回 (尾部完整, 最后一条 tag 的结束位置, 最后一条视频 tag 的结束位置, 文件大小)。
    尾部完整指文件正好停在一个完整 tag 的末尾；最后视频 tag 的位置用来截掉
    「视频停了、音频还在写」的尾巴。
    """
    from . import flv
    from .flv import PREV_TAG_SIZE_LEN, TAG_HEADER_LEN, TAG_VIDEO

    try:
        size = os.path.getsize(path)
    except OSError:
        return False, None, None, 0
    last_end = None
    last_video_end = None
    try:
        with open(path, "rb") as fh:
            start = flv.first_tag_offset(fh)
            if start is None:
                return False, None, None, size
            for tag in flv.iter_headers(fh, start=start):
                end = tag.offset + TAG_HEADER_LEN + tag.size + PREV_TAG_SIZE_LEN
                if end > size:
                    break
                last_end = end
                if tag.kind == TAG_VIDEO:
                    last_video_end = end
    except (OSError, ValueError):
        return False, None, None, size
    return last_end == size, last_end, last_video_end, size


def media_duration(path):
    """按 FLV tag 时间戳算这一段的真实时长（秒）；读不出来给 None。

    这是最可靠的口径：墙钟会把断流空档算进去（实测一场墙钟 394 秒、文件只有
    242 秒），而这个值会进 meta、投稿标题的起止时间和查重用的时长，偏大就错。
    唯一实现在 `flv.content_span_ms`：全轨末点 − 各轨首个内容 tag 的最小值。
    hook 封口、scanner 扫描、崩溃恢复、投稿都走它，同一文件必须同一个整秒值，
    否则同一场录像的 meta 事实会随触发路径漂移。

    返回值是 float 秒（保留 3 位），读不出内容帧时返回 None。
    """
    from . import flv

    span = flv.content_span_ms(path)
    if span is None:
        return None
    return round(span / 1000.0, 3)


def truncate_at(path, offset):
    """把文件截到 offset；返回截掉的字节数。"""
    try:
        size = os.path.getsize(path)
        if offset is None or offset >= size:
            return 0
        with open(path, "r+b") as fh:
            fh.truncate(offset)
        return size - offset
    except OSError:
        return 0


def _seal_one(record_dir, entry_path, directory, name, log, probe, done):
    """处理一个 `.part`：能播就封口，写坏了就标 `.broken`。

    两种结果都记进登记簿 —— 不记的话，那个 `open` 事件会永远挂着，每次启动
    都当成「还没封口」重新查一遍。
    """
    from . import registry

    parsed = parse_part_name(name)
    if parsed is None:
        # 认不出名字的 .part 不能装作没看见：至少告警，让人知道有个文件
        # 留在那儿没人管。不删是因为里面可能有内容。
        log(f"record: 恢复跳过，认不出文件名 {name}", "WARN")
        return False
    remark, room, stamp = parsed
    final = os.path.join(directory, f"{remark}_{room}_{stamp}.flv")

    def give_up(reason):
        broken = final + BROKEN_SUFFIX
        try:
            os.replace(entry_path, broken)
        except OSError as e:
            log(f"record: 恢复 {name} 失败 {e}", "ERR")
            return
        registry.record_seal(record_dir, room, remark, entry_path, broken, broken=True)
        log(f"record: 崩溃恢复，{reason}，改名为 {os.path.basename(broken)}", "WARN")
        done.append(("broken", broken))

    complete, end, _video_end, size = scan_tags(entry_path)
    if end is None:
        # 一个完整的 tag 都没有：空文件或根本不是 FLV，交出去没意义
        give_up("没有完整的 tag")
        return True
    if not complete and end < size:
        # 崩溃时最后一条 tag 只写了一半：截掉尾巴，前面的帧都还能播。
        # 2026-12-09 用 kill -9 实测，不截就得把整场录像标成 .broken。
        try:
            with open(entry_path, "r+b") as fh:
                fh.truncate(end)
        except OSError as e:
            log(f"record: 恢复 {name} 失败 {e}", "ERR")
            return True
        log(f"record: 崩溃恢复，截掉尾部 {size - end} 字节的半个 tag")
    duration = probe(entry_path)
    if not duration:
        give_up("文件读不出时长")
        return True
    try:
        seal(entry_path, final)
    except OSError as e:
        log(f"record: 恢复 {name} 失败 {e}", "ERR")
        return True
    registry.record_seal(record_dir, room, remark, entry_path, final)
    log(f"record: 崩溃恢复，封口 {os.path.basename(final)}（{duration:.0f}s）")
    done.append(("sealed", final))
    return True


def recover(record_dir, log, probe=media_duration, room=None, exclude=(),
            only=None, skip_rooms=()):
    """处理留下的 `.part`：能播就封口，写坏了就标 `.broken`。

    两条来源，登记簿优先：

    1. **登记簿**（`registry`）：开段时记过路径，直接照着办。它知道「哪一段开过
       但没封口」，还能找到房间号变化后落在旧目录里的段——这两件事目录扫描做不到。
    2. **扫目录**：兜底。登记簿丢了、或者别的版本的进程留下的 `.part` 只在磁盘上，
       扫描还能捞回来。两条都跑，同一份文件靠路径去重。

    **不看当前配置**：任何 `.part` 都要处理。原来的实现只认「配置里还存在的房间号
    或 remark」，房间从配置里删掉、或者 remark 改了，它留下的 `.part` 就永远没人
    扫到——既不会封口也不会标 `.broken`，下游永远不知道有这么一段录像。

    `room` 给了就只看这个房间的目录（每开一场都会调一次，别每次扫全库）。
    一个 `.part` 同一时刻只允许一路恢复去封口：daemon 启动时的全库恢复和
    worker 开录前的按房间恢复会并发扫到同一个文件，都去 rename 的话后到的那路
    会报 ERR，登记簿也可能写重。

    `exclude` / `only` 按绝对路径过滤；`skip_rooms` 留给 daemon：配置里的房间由
    各自 worker 决定续录还是封口，启动恢复不能先把它正在续的 `.part` 封掉。
    """
    if not os.path.isdir(record_dir):
        return []
    exclude = {os.path.abspath(p) for p in exclude}
    only = {os.path.abspath(p) for p in only} if only is not None else None
    skip_rooms = {str(r) for r in skip_rooms}
    done = []
    seen = set()

    def _allowed(path, item_room=None):
        ap = os.path.abspath(path)
        if ap in exclude:
            return False
        if only is not None and ap not in only:
            return False
        if item_room is not None and str(item_room) in skip_rooms:
            return False
        if room and item_room is not None and str(item_room) != str(room):
            return False
        return True

    # 1) 登记簿：开过但没封口的那几段
    from . import registry

    pending = registry.reconcile(registry.read_events(record_dir))
    for item_room, _remark, directory, name in pending.unsealed:
        path = os.path.join(directory, name)
        if not _allowed(path, item_room):
            continue
        if not os.path.isfile(path) or path in seen:
            continue
        if not _claim_recover_path(path):
            continue
        seen.add(path)
        try:
            if not os.path.isfile(path):
                continue
            if part_is_active(path):
                log(f"恢复: {name} 还有活着的写者，跳过", "WARN")
                continue
            _seal_one(record_dir, path, directory, name, log, probe, done)
        finally:
            _release_recover_path(path)

    # 2) 兜底扫目录
    if os.path.isdir(record_dir):
        for entry in sorted(os.scandir(record_dir), key=lambda e: e.name):
            if not entry.is_file() or not entry.name.endswith(".flv" + PART_SUFFIX):
                continue
            if entry.path in seen:
                continue
            parsed = parse_part_name(entry.name)
            parsed_room = parsed[1] if parsed is not None else None
            if parsed_room is not None and parsed_room in skip_rooms:
                continue
            if room:
                if parsed_room is not None and parsed_room != str(room):
                    continue
            if not _allowed(entry.path, parsed_room):
                continue
            if not _claim_recover_path(entry.path):
                continue
            seen.add(entry.path)
            try:
                if not os.path.isfile(entry.path):
                    continue
                if part_is_active(entry.path):
                    log(f"恢复: {entry.name} 还有活着的写者，跳过", "WARN")
                    continue
                _seal_one(record_dir, entry.path, record_dir, entry.name, log, probe, done)
            finally:
                _release_recover_path(entry.path)
    return done


def register_hook_thread(thread):
    """把一段外部后处理线程登记进钩子表，收尾时由 wait_hooks 一起等。"""
    with _hooks_lock:
        _hooks.append(thread)


def unregister_hook_thread(thread):
    """线程跑完自己摘掉：只 append 不 remove 会让钩子表随场次线性增长。"""
    with _hooks_lock:
        try:
            _hooks.remove(thread)
        except ValueError:
            pass


def active_hooks():
    """还在跑的后处理线程名。"""
    with _hooks_lock:
        threads = list(_hooks)
    return [t.name for t in threads if t.is_alive()]


def wait_hooks(timeout=15.0):
    """进程退出前等正在跑的钩子，别把后处理进程半路丢了。

    返回超时后仍在跑的线程名：后处理（转录/上传）可能跑几十分钟，收尾不能
    无限等，但**必须留下痕迹**——否则「上传传到一半进程没了」在日志里查不出来。
    """
    deadline = time.monotonic() + timeout
    with _hooks_lock:
        threads = list(_hooks)
    for thread in threads:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        # 线程创建后 start 失败的钩子可能留在表里；join 未启动线程会抛
        # RuntimeError，不能让它把收尾和其他房间的后处理一起打断。
        if thread.ident is None:
            continue
        thread.join(left)
    return [t.name for t in threads if t.is_alive()]


def finalize_part(record_dir, part_path, log, probe=media_duration):
    """把指定 `.part` 收尾成 `.flv` 或 `.broken`；返回 (状态, 路径)。

    状态：sealed / broken / missing / busy / failed。只动这一个文件，用于 worker
    发现旧场次已下播（或换成新一场直播）时，先给旧场一个唯一产物再开新场。
    """
    path = os.path.abspath(part_path)
    if not os.path.isfile(path):
        return "missing", path
    if part_is_active(path):
        return "busy", path
    done = recover(record_dir, log, probe=probe, only={path})
    if not done:
        return "failed", path
    return done[0]


def salvage_broken(path, out_dir=None):
    """把留档的 `.broken` 救回成正常 `.flv`（尾部不完整就先截到最后一个完整 tag）。

    2026-12-10 线上有一次写管道卡死把一段 407MB、尾部其实完整的录像标成了
    `.broken`，只能人工去捞。这个函数就是那次操作的固化：能读出时长就封口，
    读不出就返回 None、保持原样。
    """
    if not path.endswith(BROKEN_SUFFIX):
        return None
    complete, end, _video_end, _size = scan_tags(path)
    if not complete and end is None:
        return None
    # 先算时长再截断：media_duration 只在 tag 头的时间戳上算内容跨度，遇到半个
    # tag 会自然停在有效处，不改文件就能判断。原来的顺序是先截断再校验，校验不过
    # 时唯一副本已经被动过了。
    duration = media_duration(path)
    if not duration:
        return None
    target = os.path.join(out_dir or os.path.dirname(path),
                          os.path.basename(path)[:-len(BROKEN_SUFFIX)])
    if os.path.exists(target):
        return None
    if not complete:
        truncate_at(path, end)
        if scan_tags(path)[0] is not True:
            return None
    try:
        seal(path, target)
    except OSError:
        return None
    return target, duration
