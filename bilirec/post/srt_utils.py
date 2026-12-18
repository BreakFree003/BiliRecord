import json
import os
import re
import tempfile
from pathlib import Path


class SrtWriteError(RuntimeError):
    """写回 SRT 失败；原文件保持不动。"""


def parse_srt_text(raw):
    blocks = re.split(r"\n\n+", raw.strip())
    entries = []
    for b in blocks:
        lines = b.strip().splitlines()
        if len(lines) < 3:
            continue
        try:
            idx = int(lines[0])
            entries.append((idx, lines[1], "\n".join(lines[2:])))
        except ValueError:
            continue
    return entries


def parse_srt(path):
    raw = Path(path).read_text(encoding="utf-8")
    return parse_srt_text(raw)


def compose_srt(entries):
    return "\n\n".join(f"{i}\n{t}\n{x}" for i, t, x in entries)


def _parse_ts(ts):
    parts = ts.replace(",", ".").split(":")
    if len(parts) == 2:
        m, s = parts
        return float(m) * 60 + float(s)
    h, m, s = parts
    return float(h) * 3600 + float(m) * 60 + float(s)


def _format_ts(sec):
    """秒 → SRT 时间戳 (HH:MM:SS,mmm)。"""
    ms = int(round((sec - int(sec)) * 1000))
    h = int(sec // 3600)
    m = int(sec % 3600 // 60)
    s = int(sec % 60)
    if ms == 1000:
        s += 1
        ms = 0
    if s == 60:
        s = 0
        m += 1
    if m == 60:
        m = 0
        h += 1
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def merge_short_entries(
    entries,
    max_len=3,
    max_gap=0.5,
    time_merge_gap=0.2,
    max_duration=10,
):
    """把相邻短条目合并为完整句子，仿 JavChineseSubtitle.engine.srt_utils。

    规则：
    - 条目间隔 ≤ time_merge_gap 秒：无条件合并（同一句的连续 ASR 输出）。
    - 否则两条目都较短（≤ max_len 字符）且间隔 ≤ max_gap 秒：合并。
    - 合并组累计时长 > max_duration 秒：停止合并（B 站字幕单条时长上限，
      超限会上传失败 79014）。
    合并后时间范围为首条开始 → 末条结束，文本直接拼接（保留各自结尾标点）。
    返回新条目列表，序号重排。
    """
    if not entries:
        return entries
    merged = []
    buf = [entries[0]]
    for e in entries[1:]:
        last = buf[-1]
        last_end = entry_end(last)
        cur_start = entry_start(e)
        gap = cur_start - last_end

        should_merge = False
        if gap <= time_merge_gap:
            should_merge = True
        elif len(last[2]) <= max_len and len(e[2]) <= max_len and gap <= max_gap:
            should_merge = True

        if should_merge and (entry_end(e) - entry_start(buf[0])) <= max_duration:
            buf.append(e)
            continue
        merged.append(_join_entries(buf))
        buf = [e]
    merged.append(_join_entries(buf))
    return merged


def entry_duration(entry):
    return entry_end(entry) - entry_start(entry)


def split_long_entries(entries, max_duration=15):
    """把超长条目按标点切分为 ≤ max_duration 秒的条目。

    B 站字幕单条时长有限制（实测 22s 报错 79014，21.4s 通过，保守取 15s）。
    ASR 单条本身可能超长（连续语音），合并上限不适用；此处按标点切分文本，
    时间按字符比例分配，保留语义边界（尽量在标点处断）。
    返回新条目列表，序号重排。
    """
    import re as _re

    out = []
    idx = 1
    for e in entries:
        dur = entry_duration(e)
        if dur <= max_duration:
            out.append((idx, e[1], e[2]))
            idx += 1
            continue
        text = e[2].strip()
        start = entry_start(e)
        total_len = max(1, len(text))
        seg_frac = max_duration / dur  # 每段最大字符占比（对应时长 ≤ max_duration）
        punct = list(_re.finditer(r"[。！？；，、\n]", text))
        cuts = [0]
        cur = 0
        guard = 0
        while cur < total_len and guard < 1000:
            guard += 1
            target = min(cur + seg_frac * total_len, total_len)
            best = None
            for m in punct:
                if m.end() > cur and m.end() <= target:
                    best = m
            end = best.end() if best is not None and best.end() > cur else target
            end = int(max(end, cur + 1))  # 保证推进
            cuts.append(end)
            cur = end
        cuts = sorted(set(cuts))
        # 后处理：标点切分可能让某些段仍超时（标点分布不均/稀疏文本），
        # 对仍超限且多字符的段按字符比例强制二次切分（允许断在字符中间）
        guard2 = 0
        while guard2 < 100:
            guard2 += 1
            split_needed = False
            new_cuts = list(cuts)
            for j in range(len(cuts) - 1):
                seg_len = cuts[j + 1] - cuts[j]
                seg_dur = (seg_len / total_len) * dur
                if seg_dur > max_duration and seg_len > 1:
                    mid = (cuts[j] + cuts[j + 1]) // 2
                    if mid > cuts[j] and mid < cuts[j + 1]:
                        new_cuts.append(mid)
                        split_needed = True
            if not split_needed:
                break
            cuts = sorted(set(new_cuts))
        for j in range(len(cuts) - 1):
            seg = text[cuts[j] : cuts[j + 1]].strip()
            if not seg:
                continue
            seg_start = start + (cuts[j] / total_len) * dur
            seg_end = start + (cuts[j + 1] / total_len) * dur
            out.append(
                (
                    idx,
                    f"{_format_ts(seg_start)} --> {_format_ts(seg_end)}",
                    seg,
                )
            )
            idx += 1
    return out


def _join_entries(buf):
    start_ts = _format_ts(entry_start(buf[0]))
    end_ts = _format_ts(entry_end(buf[-1]))
    text = "".join(e[2].rstrip() for e in buf)
    return (buf[0][0], f"{start_ts} --> {end_ts}", text)


MIN_CUE_DURATION = 0.5


def pad_zero_length_entries(entries, min_duration=MIN_CUE_DURATION):
    """给零长条目（start == end）补一个最小时长，让文字真的能显示出来。

    零长条目**永远显示不出来**：B 站上传时会直接丢掉它，里面的字等于白丢。
    实测中曾出现本地 1038 条、线上只剩 1032 条的情况，丢的正是 6 条零长条目。

    产生端是**外部 ASR**（`mlx-qwen3-asr` 直接输出 start == end 的条目，见
    transcribe.py）——它改不了，但它输出后的第一个环节就是这里。为什么不并回邻居：
    某个单字可能属于前一条，也可能属于后一条，方向要靠文本语义判断，凭时间间隔猜
    容易判错 ⇒ 只补时长、**不动顺序也不移动时间轴**。

    规则：借用与下一条之间的空档补到 `min_duration`；空档不足以放下最小时长，就把文本
    并入下一条的开头（不占时间）。
    """
    if not entries:
        return entries
    starts = [entry_start(e) for e in entries]
    stamps = [e[1] for e in entries]
    texts = [e[2] for e in entries]
    dropped: set[int] = set()
    for i in range(len(entries)):
        start = starts[i]
        if entry_end(entries[i]) > start:
            continue
        room = (starts[i + 1] - start) if i + 1 < len(entries) else min_duration
        if room >= min_duration:
            stamps[i] = f"{_format_ts(start)} --> {_format_ts(start + min_duration)}"
        else:
            texts[i + 1] = texts[i] + texts[i + 1]
            dropped.add(i)
    return [
        (n + 1, stamps[i], texts[i])
        for n, i in enumerate(i for i in range(len(entries)) if i not in dropped)
    ]


def clip_entries_to_duration(entries, duration, margin=0.1):
    """裁掉超过视频时长的字幕条目（B 站 79014 会整份退回）。

    2026-10-17 线上实测：ASR 末尾时间戳会越过媒体结尾（9188.18s 的视频，
    SRT 最后两条到 9192.0s），B 站返回 79014「字幕超过限制」，`data[]`
    里才是真实原因「字幕时间点超过视频时间长度」——整份字幕一起被拒，
    stage=subtitle_failed 每轮重试都失败、每轮重复通知。

    规则：起点越过时长的条目整条丢弃；跨界的条目把 end 收到上限以内。
    `margin` 留一点余量，避免和 B 站取整后的时长打边界。
    """
    if not entries or not duration or duration <= 0:
        return entries
    limit = duration - margin
    if limit <= 0:
        return entries
    clipped = []
    for entry in entries:
        start = entry_start(entry)
        if start >= limit:
            continue
        end = entry_end(entry)
        time_range = entry[1]
        if end > limit:
            time_range = f"{_format_ts(start)} --> {_format_ts(limit)}"
        clipped.append((len(clipped) + 1, time_range, entry[2]))
    return clipped


def _merge_to_fixpoint(entries):
    """反复合并直到没有新的可合并条目。

    单遍 `merge_short_entries` 会留下「组尾短句 + 下一组首句」仍满足合并
    条件的情况：前一组因累计时长超限被截断，组尾那条短句在下一遍不再受
    前组时长牵制，就能和下一组首句合并。只合并一遍会让 merge_srt_file
    每跑一次再少几条（2026-10-17 实测 2203 → 2201，与「幂等」契约不符）。
    """
    for _ in range(100):
        merged = merge_short_entries(entries)
        if len(merged) == len(entries):
            return merged
        entries = merged
    return entries


def merge_srt_file(srt_path, max_duration=15):
    """合并 SRT 文件中的短条目并拆分超长条目，原地覆盖写回。

    返回处理后条目数。幂等（重跑安全）：合并到不动点、拆分超长条目、补零长
    条目后**再合并到不动点**——split 会造出新的可合并邻居（长条目拆出的小段
    与下一条间隔 ≤0.5s 且都短），只在 split 前合并的话，第二次调用还会继续合。
    """
    entries = parse_srt(srt_path)
    if not entries:
        return 0
    for _ in range(10):
        merged = _merge_to_fixpoint(entries)
        processed = split_long_entries(merged, max_duration=max_duration)
        processed = pad_zero_length_entries(processed)
        if processed == entries:
            break
        entries = processed
    text = compose_srt(processed)
    path = Path(srt_path)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        tmp = None
        write_srt_manifest(path, processed)
    except OSError as e:
        raise SrtWriteError(f"{path}: {e}") from e
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return len(processed)


def manifest_path(srt_path):
    return Path(str(srt_path) + ".manifest.json")


def write_srt_manifest(srt_path, entries):
    """写下这份 srt 的完整性回执：条数与末条终点。

    有没有回执是「这份 srt 是本版原子写出来的」的标志；判据只看末条终点和视频
    时长对不对得上，所以旧版本留下的完整 srt 没有回执也照常能用。
    """
    last_end = 0.0
    if entries:
        try:
            last_end = _parse_ts(entries[-1][1].split("-->")[1].strip())
        except (IndexError, ValueError):
            last_end = 0.0
    payload = {"entries": len(entries), "last_end": round(last_end, 3)}
    path = manifest_path(srt_path)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        tmp = None
    except OSError:
        # 回执只是诊断辅助：写不出来不能让转录失败，下一轮按「无回执」的老口径放行
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def srt_is_usable(srt_path, expected_seconds=None):
    """这份 srt 能不能直接当前置产物用。

    - 不存在 / 解析不出条目 → 不可用；
    - 有回执且时长对得上（≥90% 或相差 ≤120s）→ 可用；对不上说明是崩溃留下的
      截断文件（旧实现原地覆盖写的产物），必须重转；
    - 没有回执（本版之前写的完整文件）→ 只要能解析就放行，不能为了补判据让
      存量场次全部重跑 ASR。
    """
    path = Path(srt_path)
    if not path.exists():
        return False
    try:
        entries = parse_srt(path)
    except (OSError, ValueError):
        return False
    if not entries:
        return False
    try:
        manifest = json.loads(manifest_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    try:
        last_end = float(manifest.get("last_end") or 0)
        expected = float(expected_seconds or 0)
    except (TypeError, ValueError):
        return True
    if expected <= 0 or last_end <= 0:
        return True
    return last_end >= expected * 0.9 or expected - last_end <= 120.0


def find_repetition(entries, min_len=20, min_repeats=5):
    """找 ASR 重复循环（repetition loop）：单条字幕里同一段文字重复多次。

    返回 `(entry_idx, 样本)` 或 `None`。判据是「同一条 cue 内某个 ≥min_len 的子串
    出现 ≥min_repeats 次」：2026-11-04 存量第 1226 条是 0.5 秒 975 字，同一句英文
    在**这一条内**重复约 20 遍，20-gram 必中；正常字幕允许同一短语出现一两次
    （口头禅、报数），到 5 次就是解码退化了。

    为什么不在 `merge_short_entries` 里按字符数截断：那会把合法的长句切碎，而且
    循环文本被切碎后仍是坏字幕，只是坏得看不出来。检测放在上传前（投给 B 站的
    边界），只拦不修。
    """
    for idx, _time_range, text in entries:
        norm = "".join(str(text).split())
        if len(norm) < min_len * min_repeats:
            continue
        seen = {}
        for i in range(len(norm) - min_len + 1):
            sub = norm[i : i + min_len]
            count = seen.get(sub, 0) + 1
            if count >= min_repeats:
                return idx, sub
            seen[sub] = count
    return None


def entry_start(entry):
    return _parse_ts(entry[1].split(" --> ")[0])


def entry_end(entry):
    return _parse_ts(entry[1].split(" --> ")[1])


def format_mmss(sec):
    """秒 → 展示用时间戳。≥1h 输出 HH:MM:SS（如 1:01:01），<1h 输出 MM:SS。

    标准格式（P2-3）：≥1h 禁止 61:01 式 MM:SS（LLM 易误读为 61 秒 1 分）。
    非法输入（NaN/Inf/负数）兜底为 00:00，不让垃圾值进入展示文本。
    """
    try:
        sec = int(sec)
    except (ValueError, TypeError, OverflowError):
        return "00:00"
    if sec < 0:
        sec = 0
    if sec >= 3600:
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}"
    m, s = divmod(sec, 60)
    return f"{m:02d}:{s:02d}"


def entries_to_anchored_text(entries, target_chars=120):
    """SRT 条目 → 带真实时间戳的锚定文本。

    每条字幕一行 `[MM:SS]/[HH:MM:SS] 文本`（≥1h 用 HH:MM:SS），
    时间戳取该条目真实 start 时间（不估算、不错位）。
    按 target_chars 累积分块，块间空行；块边界天然落在条目边界
    （子任务 2 短句合并后条目即完整句子，分割点即语义边界）。
    """
    lines = []
    buf = []
    buf_len = 0

    for entry in entries:
        line = f"[{format_mmss(entry_start(entry))}] {entry[2]}"
        buf.append(line)
        buf_len += len(line)
        if buf_len >= target_chars:
            lines.append("\n".join(buf))
            buf = []
            buf_len = 0

    if buf:
        lines.append("\n".join(buf))

    return "\n\n".join(lines)


def snap_to_entries(ts_str, entries, max_snap=10):
    """把 AI 估算的时间戳吸附到最近的真实 SRT 条目时间。

    偏差 ≤ max_snap 秒才吸附（错位修正）；偏差过大说明估算漂移或静默时段
    延伸（如结尾话题 end 取视频时长），保留原值（避免吸附到无关位置）。
    返回吸附后的 MM:SS/HH:MM:SS 字符串。
    """
    sec = _parse_ts(ts_str)
    best = None
    best_diff = None
    for e in entries:
        d = abs(entry_start(e) - sec)
        if best_diff is None or d < best_diff:
            best_diff = d
            best = entry_start(e)
    if best is not None and best_diff is not None and best_diff <= max_snap:
        return format_mmss(int(best))
    return ts_str
