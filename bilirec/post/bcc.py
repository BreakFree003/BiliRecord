"""SRT → B 站字幕 JSON（bcc）。

`subtitle_save` 要的是整份 JSON 字符串，字段名与 B 站前端字幕编辑器一致：
`body` 每条 `{from, to, location, content}`，时间是秒（浮点）。
"""

from pathlib import Path

from .srt_utils import entry_end, entry_start, parse_srt


def srt_to_bcc(entries):
    body = []
    for entry in entries:
        from_ts = entry_start(entry)
        to_ts = entry_end(entry)
        if from_ts >= to_ts:
            continue
        body.append(
            {
                "from": from_ts,
                "to": to_ts,
                "location": 2,
                "content": entry[2],
            }
        )
    return {
        "font_size": 0.4,
        "font_color": "#FFFFFF",
        "background_alpha": 0.5,
        "background_color": "#9C27B0",
        "Stroke": "none",
        "body": body,
    }


def srt_file_to_bcc(path):
    return srt_to_bcc(parse_srt(Path(path)))
