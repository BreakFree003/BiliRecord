"""FLV 字节布局与时间线的唯一来源：文件头、tag 遍历、时间戳读写、时间轴归一化、续录追写。

record 从这里取偏移、常量、遍历和时间轴归一化；flvserver 的流式解析按增量缓冲
工作，仍保持独立实现。

时间轴归一化的判据也归这里（`iter_timeline`）：只读写 11 字节 tag 头，按轨道分别
维护时间线，把 CDN 重开会话造成的回退、以及单轨时间戳基被换掉造成的前跳拉直。
"""

from typing import NamedTuple

FLV_HEADER_SIG = b"FLV"
HEADER_LEN = 9
TAG_HEADER_LEN = 11
PREV_TAG_SIZE_LEN = 4
# 文件初始 13 字节：9 字节头 + PreviousTagSize0
INIT_LEN = HEADER_LEN + PREV_TAG_SIZE_LEN

TAG_AUDIO = 8
TAG_VIDEO = 9
TAG_SCRIPT = 18
# 进时间线、会被归一化/改写的轨道；script(18) 不参与
TRACK_TYPES = (TAG_AUDIO, TAG_VIDEO)

# FLV tag 时间戳字段上界：低 3 字节 + 1 字节扩展位（32 位毫秒）
FLV_TS_MAX_MS = 0xFFFFFFFF

# 同轨相邻 tag 回退超过该值即判回退（正常抖动在毫秒级，1s 足够宽）
BACKWARD_JUMP_MS = 1_000
# 同轨相邻 tag 前跳超过该值才考虑是「时间戳基被换掉」而不是真实缺帧
FORWARD_STEP_MS = 30_000
# 缝合处保留的间隔：修好的 tag 落在「该轨上一个 tag + 1ms」
SEAM_GAP_MS = 1
# 判「两轨同步前跳」的 tag 序号窗口：真实断流时两轨会前后脚一起跳
MIRROR_WINDOW_TAGS = 2_000


class TagHead(NamedTuple):
    offset: int
    kind: int
    timestamp: int
    size: int
    raw: bytes


class TimedTag(NamedTuple):
    """归一化时间线上的一个 tag。

    `timestamp` 是拉直后应写入的时间戳；`shift` 是该轨到这里的累计位移（0 表示
    不需要改写）。`backward` 为 None 表示这里没有跳变，否则 True=原始时间戳回退、
    False=原始时间戳独自前跳。`first_frame` 标出该轨第一个内容 tag（codec config
    不算），跨度的起点取各轨这里的值。
    """

    index: int
    head: TagHead
    timestamp: int
    shift: int
    backward: bool | None
    first_frame: bool


def header_tag_offset(head, size=None):
    """从 9 字节文件头算首个 tag 偏移；不是 FLV / 头损坏返回 None。

    偏移取头部里写的 dataOffset（规范允许大于 9），再跳过 PreviousTagSize0。
    `size` 给定时校验 dataOffset 没有指到文件外；不给时只校验 >= 9。
    """
    if len(head) < HEADER_LEN or head[:3] != FLV_HEADER_SIG:
        return None
    data_offset = int.from_bytes(head[5:9], "big")
    if data_offset < HEADER_LEN:
        return None
    if size is not None and data_offset + PREV_TAG_SIZE_LEN > size:
        return None
    return data_offset + PREV_TAG_SIZE_LEN


def first_tag_offset(fh, size=None):
    """读文件头，返回首个 tag 的偏移；不是 FLV 或头损坏返回 None。

    `size` 不给时按文件实际大小校验，避免垃圾 dataOffset 算出一个文件外的偏移。
    """
    fh.seek(0)
    head = fh.read(HEADER_LEN)
    if size is None:
        fh.seek(0, 2)
        size = fh.tell()
    return header_tag_offset(head, size)


def read_timestamp(raw):
    """tag 头里的 24 位时间戳：低 3 字节 + 扩展字节。"""
    return int.from_bytes(raw[4:7], "big") | (raw[7] << 24)


def timestamp_bytes(ts_ms):
    """24+8 位时间戳字段的字节；越界（负数或超过 32 位）抛 ValueError。

    宁可抛错也不能静默回绕：回绕会把时间戳写成 0，造出坏时间轴。
    """
    if not 0 <= ts_ms <= FLV_TS_MAX_MS:
        raise ValueError(
            f"时间戳 {ts_ms}ms 超出 FLV 字段范围 0..{FLV_TS_MAX_MS}ms"
        )
    return ((ts_ms & 0xFFFFFF).to_bytes(3, "big")
            + bytes([(ts_ms >> 24) & 0xFF]))


def set_timestamp(tag, ts_ms):
    """把 tag 头里的时间戳改成 ts_ms，返回新字节（正文不动）；越界抛 ValueError。"""
    return tag[:4] + timestamp_bytes(ts_ms) + tag[8:]


def shift_timestamp(tag, offset):
    """时间戳整体平移，正文不动；平移后越界抛 ValueError。"""
    return set_timestamp(tag, read_timestamp(tag) + offset)


def write_timestamp(fh, offset, ts_ms):
    """把 offset 处 tag 头的时间戳改成 ts_ms；越界抛 ValueError。"""
    fh.seek(offset + 4)
    fh.write(timestamp_bytes(ts_ms))


def iter_headers(fh, start=None, size=None):
    """逐个 tag 产出 TagHead，不读正文；末尾半个 tag 头或占位 tag 直接结束。

    `size` 不给时按文件实际大小做边界校验，遍历不会越过文件末尾。
    全零的占位/结束 tag（type=0 且 size=0）之后不再产出——真实文件尾部补零不算 tag。
    """
    if size is None:
        fh.seek(0, 2)
        size = fh.tell()
    if start is None:
        start = first_tag_offset(fh, size)
        if start is None:
            raise ValueError("不是 FLV")
    pos = start
    while pos + TAG_HEADER_LEN <= size:
        fh.seek(pos)
        raw = fh.read(TAG_HEADER_LEN)
        if len(raw) < TAG_HEADER_LEN:
            return
        kind = raw[0] & 0x1F
        data_size = int.from_bytes(raw[1:4], "big")
        if kind == 0 and data_size == 0:
            return
        yield TagHead(pos, kind, read_timestamp(raw), data_size, raw)
        pos += TAG_HEADER_LEN + data_size + PREV_TAG_SIZE_LEN


def is_sequence_header(body, kind):
    """该 tag 的正文前缀是不是 codec config（AVC/HEVC/AAC sequence header），不是帧。

    视频有两种布局，都要认：
    - 经典 FLV：首字节 = frame_type<<4 | codec_id，AVC=7、HEVC=12，第二字节
      packet_type=0 即 config（`1c 00 ...`）。
    - 增强 FLV：首字节最高位 IsExHeader=1，低 4 位 packet_type=0 即 sequence start。
      ffmpeg 合并 HEVC 出 flv 时写的这种（`90 68 76 63 31` = hvc1）。

    认不出 config 的后果不是「多算一帧」：起点会落到 ts=0，跨度直接变成会话
    绝对时间（HEVC 段各段偏大 1223.9–8423.1s），归组与时长校验一起错。
    """
    if len(body) < 2:
        return False
    if kind == TAG_VIDEO:
        if body[0] & 0x80:
            return (body[0] & 0x0F) == 0
        return ((body[0] >> 4) == 1 and (body[0] & 0x0F) in (7, 12)
                and body[1] == 0)
    return (body[0] >> 4) == 0xA and body[1] == 0


def _forward_targets(fh, size):
    """流式算出要拉回的 tag 序号。

    两轨在同一个时间点一起前跳 = 真实断流（录制停了一阵），时间轴本来就该往前
    走，动了等于把真实空档吃掉；只有一轨前跳 = 该轨时间戳基被换掉（E17），
    拉回该轨上一个 tag 之后才对得上另一轨。

    只有一条轨（或另一条轨一个 tag 都没有）时无法互证，一律不拉，留给人工。
    """
    prev = dict.fromkeys(TRACK_TYPES)
    steps: dict[int, list[tuple[int, int]]] = {t: [] for t in TRACK_TYPES}
    present = set()
    total = 0
    for head in iter_headers(fh, size=size):
        total += 1
        if head.kind not in prev:
            continue
        present.add(head.kind)
        last = prev[head.kind]
        if last is not None and head.timestamp - last[1] > FORWARD_STEP_MS:
            steps[head.kind].append((total, head.timestamp - last[1]))
        prev[head.kind] = (total, head.timestamp)
    if len(present) < 2:
        return set()
    targets = set()
    for kind in TRACK_TYPES:
        other = steps[TAG_VIDEO if kind == TAG_AUDIO else TAG_AUDIO]
        for index, delta in steps[kind]:
            mirrored = any(
                abs(other_delta - delta) <= max(BACKWARD_JUMP_MS, delta // 5)
                and abs(other_index - index) <= MIRROR_WINDOW_TAGS
                for other_index, other_delta in other
            )
            if not mirrored:
                targets.add(index)
    return targets


def iter_timeline(fh, size=None):
    """按文件顺序产出归一化后的时间线（TimedTag）。

    - 按轨道（audio=8 / video=9）分别维护时间线：两轨合法地互有毫秒级错位，
      混成一条线会把正常交错判成回退。
    - 同轨回退超过 `BACKWARD_JUMP_MS`、或该轨独自前跳超过 `FORWARD_STEP_MS`
      （两轨一起前跳是真实断流，不动）→ 把后续时间戳接到「该轨上一个 tag + 1ms」。
    - script tag 原样产出（`shift=0`、`backward=None`），不进时间线也不改写。
    """
    if size is None:
        fh.seek(0, 2)
        size = fh.tell()
    forward = _forward_targets(fh, size)
    prev: dict[int, int | None] = dict.fromkeys(TRACK_TYPES)
    shift: dict[int, int] = dict.fromkeys(TRACK_TYPES, 0)
    first_frame: dict[int, bool] = dict.fromkeys(TRACK_TYPES, False)
    for index, head in enumerate(iter_headers(fh, size=size), 1):
        kind = head.kind
        if kind not in prev:
            yield TimedTag(index, head, head.timestamp, 0, None, False)
            continue
        raw_ms = head.timestamp
        cur = raw_ms + shift[kind]
        backward = prev[kind] is not None and cur < prev[kind] - BACKWARD_JUMP_MS
        forward_here = (
            not backward
            and index in forward
            and prev[kind] is not None
            and cur > prev[kind] + FORWARD_STEP_MS
        )
        jumped = backward or forward_here
        if jumped:
            shift[kind] += (prev[kind] + SEAM_GAP_MS) - cur
            cur = raw_ms + shift[kind]
        is_first_frame = False
        if not first_frame[kind]:
            fh.seek(head.offset + TAG_HEADER_LEN)
            if not is_sequence_header(fh.read(2), kind):
                first_frame[kind] = True
                is_first_frame = True
        prev[kind] = cur
        yield TimedTag(
            index, head, cur, shift[kind], backward if jumped else None, is_first_frame
        )


def span_ms(first_frame_ms, track_end_ms, first_tag_ms=None):
    """内容跨度（毫秒）：含有内容帧的轨道的全轨末点 − 各轨首个内容 tag 的最小值。

    起点不能取「首条 tag 的时间戳」：分段录制的 FLV 每段开头会先写三条 ts=0 的 tag
    （script / AVC seq header / AAC seq header），真正的首帧才带「开播到本段开始」
    的偏移。用 ts=0 当起点等于把会话绝对时间当段长——2026-11-26 实测首段只多算
    0.04s、其余五段各多算 1223.9–8423.1s，Σ 32896.6s vs 真实 8696.0s，合并产物
    （正确）被判 `duration_mismatch`。

    只有 codec config、没有内容帧的轨道不参与（无视频时自然退回音频）。
    一条内容帧都认不出来时（退化文件：整条轨都是 config 形状的 tag）退回按
    各轨首条 tag 算，与旧口径保持兼容，不把可读文件判成「测不出时长」。
    `first_tag_ms` 是各轨首条 tag 的时间戳，只在上面这个退化分支用。
    """
    if first_frame_ms:
        starts = list(first_frame_ms.values())
        ends = [track_end_ms[kind] for kind in first_frame_ms if kind in track_end_ms]
    else:
        starts = list((first_tag_ms or {}).values())
        ends = list(track_end_ms.values())
    if not starts or not ends:
        return 0
    return max(0, max(ends) - min(starts))


def content_span_ms(path):
    """文件的内容跨度（毫秒），`span_ms` 的文件级入口；读不出返回 None。

    时长口径的唯一实现：record.media_duration（封口钩子）、post/scanner 扫描、
    daemon 崩溃恢复都直接调这里。同一文件必须给出同一个整秒值，否则同一场录像的
    meta 事实会随触发路径漂移。

    这是**文件事实**，不是容器声明的时长：回退段（E14）与独自前跳段（E17）的
    原始 `format.duration` 分别是「尾部会话时长」和「被换掉的基」，跨度才是内容
    真正覆盖的长度。读不出来（非 FLV / 文件里没有任何轨道 tag）返回 None。
    """
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            if first_tag_offset(fh, size) is None:
                return None
            first_tag: dict[int, int] = {}
            first_frame: dict[int, int] = {}
            ends: dict[int, int] = {}
            for tag in iter_timeline(fh, size):
                kind = tag.head.kind
                if kind not in TRACK_TYPES:
                    continue
                first_tag.setdefault(kind, tag.timestamp)
                if tag.first_frame and kind not in first_frame:
                    first_frame[kind] = tag.timestamp
                ends[kind] = max(ends.get(kind, tag.timestamp), tag.timestamp)
    except (OSError, ValueError):
        return None
    if not ends:
        return None
    return span_ms(first_frame, ends, first_tag)


def last_timestamp_ms(path) -> int | None:
    """文件里 audio/video tag 的最大原始时间戳（毫秒）；读不出返回 None。

    script(18) 不参与；不是 FLV、不可读或没有任何音视频 tag 都返回 None。
    """
    try:
        with open(path, "rb") as fh:
            stamps = [
                head.timestamp
                for head in iter_headers(fh)
                if head.kind in TRACK_TYPES
            ]
    except (OSError, ValueError):
        return None
    return max(stamps, default=None)


class FLVAppendFilter:
    """把新编码器流改写成可接在已有 .part 后面的字节。

    跳过新流文件头与 script(18) tag，只保留 audio/video tag：时间戳整体加
    offset_ms，PreviousTagSize 按「11 + data_size」重写。feed 接受任意分块。
    """

    def __init__(self, offset_ms: int):
        if (not isinstance(offset_ms, int) or isinstance(offset_ms, bool)
                or not 0 <= offset_ms <= FLV_TS_MAX_MS):
            raise ValueError(f"offset_ms 必须是 0..{FLV_TS_MAX_MS} 的 int")
        self._offset_ms = offset_ms
        self._buf = bytearray()
        self._header_done = False
        self._finished = False

    def feed(self, data: bytes) -> bytes:
        if self._finished:
            raise ValueError("finish 之后不能再 feed")
        self._buf += data
        if not self._header_done:
            if len(self._buf) < HEADER_LEN:
                return b""
            start = header_tag_offset(bytes(self._buf[:HEADER_LEN]))
            if start is None:
                raise ValueError("不是 FLV")
            if len(self._buf) < start:
                return b""
            del self._buf[:start]
            self._header_done = True
        buf = self._buf
        pos = 0
        out = bytearray()
        while len(buf) - pos >= TAG_HEADER_LEN:
            raw = bytes(buf[pos:pos + TAG_HEADER_LEN])
            data_size = int.from_bytes(raw[1:4], "big")
            end = pos + TAG_HEADER_LEN + data_size + PREV_TAG_SIZE_LEN
            if len(buf) < end:
                break
            if (raw[0] & 0x1F) in TRACK_TYPES:
                out += shift_timestamp(raw, self._offset_ms)
                out += buf[pos + TAG_HEADER_LEN:pos + TAG_HEADER_LEN + data_size]
                out += (TAG_HEADER_LEN + data_size).to_bytes(
                    PREV_TAG_SIZE_LEN, "big"
                )
            pos = end
        self._buf = buf[pos:]
        return bytes(out)

    def finish(self) -> bytes:
        if self._finished:
            return b""
        if self._buf:
            where = "tag" if self._header_done else "header"
            raise ValueError(f"FLV 流在半个{where}处结束")
        self._finished = True
        return b""
