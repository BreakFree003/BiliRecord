"""运行配置：一份 TOML 承载房间列表和各项参数，命令行只做覆盖。

```toml
record_dir = "/Users/me/records"
post_enabled = true

[[rooms]]
room_id = "10001"
remark = "测试主播"
```
"""

import os
import sys
import tomllib
from dataclasses import dataclass, field, fields


def reference_bitrate_bps(width, height, fps):
    """两条链路共用的目标码率参考档。

    1080p30 取 1200k，按像素面积 × 帧率等比缩放；3 小时约 1.6 到 1.8 GB（含音频），
    在能接受的 2 GB 以内。测试那场源码率只有 538k，这里留了接近一倍的余量，
    静态画面不会真按上限花，动作画面能保住细节。配置里写了 video_bitrate 就听配置。
    """
    ref = 1_200_000.0 * (int(width) * int(height) * int(fps)) / (1920 * 1080 * 30)
    return int(min(max(ref, 200_000.0), 9_000_000.0))


def parse_bitrate(text):
    """把配置里的 "2200k"/"4950k" 或纯数字转成 bps。"""
    if not text:
        return None
    raw = str(text).strip().lower()
    if raw.endswith("k"):
        return int(float(raw[:-1]) * 1000)
    if raw.endswith("m"):
        return int(float(raw[:-1]) * 1_000_000)
    return int(float(raw))


class ConfigError(ValueError):
    pass


def check_remark(remark):
    """主播名要原样进文件名，也不能破坏消费方的 section 匹配。

    文件名契约和 streamer 配置段、remark 锁都拿 remark 当身份；落盘时一旦被
    `safe_remark` 改写，钩子和扫描器就会用两个名字找配置/锁。因此配置只接受
    能被文件名无损保存的 remark。
    """
    if not remark:
        raise ConfigError("room 缺 remark")
    for bad, why in (("/", "不能含 /"), ("\n", "不能含换行"), ("\x00", "不能含 NUL")):
        if bad in remark:
            raise ConfigError(f"remark {remark!r} {why}")
    from .record import safe_remark

    if safe_remark(remark) != remark:
        raise ConfigError(
            f"remark {remark!r} 含文件名不允许的字符，或首尾有空格/点；"
            "请改成能原样写进文件名的名字（不要含 : * ? \" < > | \\ 或控制字符）")


@dataclass
class Room:
    room_id: int
    remark: str

    def __post_init__(self):
        try:
            self.room_id = int(self.room_id)
        except (TypeError, ValueError):
            raise ConfigError(f"room_id {self.room_id!r} 不是数字") from None
        check_remark(self.remark)


@dataclass
class Config:
    record_dir: str = "./recordings"
    cookies: str = ""
    sessdata: str = ""
    # 输出画布固定为 1080p30：源分辨率/帧率变化时缩放重采到这一档，继续写同一
    # 个文件；码率留空时按画布推算（1080p30 为 1200k）。
    output_width: int = 1920
    output_height: int = 1080
    output_fps: int = 30
    # 空 = 按输出画布推算
    video_bitrate: str = ""
    port: int = 19170
    # 0 = 不按条数限流，按轨道容量尽量全显示（内部 200 条安全兜底）；
    # 正整数 = 额外限制同屏滚动弹幕条数。
    max_danmaku: int = 0
    preview: bool = False
    # 预览页监听地址。默认只听本机；`0.0.0.0` 让内网手机/电视也能打开
    # （内网里谁都能看，只在明确要看的时候开）。
    preview_host: str = "127.0.0.1"
    notify: bool = True
    post_enabled: bool = False
    post_config: str = ""
    disk_min_gb: float = 2.0
    room_list: list = field(default_factory=list)

    @property
    def rooms(self):
        return self.room_list


# 可配置键就是 Config 的字段名；房间列表走 [[rooms]]，不在这里
KEYS = frozenset(f.name for f in fields(Config)) - {"room_list"}

_INT_KEYS = {"port", "max_danmaku", "output_width", "output_height", "output_fps"}
_FLOAT_KEYS = {"disk_min_gb"}
_BOOL_KEYS = {"preview", "notify", "post_enabled"}
_STR_KEYS = {"record_dir", "cookies", "sessdata", "video_bitrate",
             "post_config", "preview_host"}

# 取值区间；None 表示不检查上限
_RANGES = {
    "port": (1, 65535), "max_danmaku": (0, 200),
    "output_width": (16, 8192), "output_height": (16, 8192),
    "output_fps": (1, 240),
    "disk_min_gb": (0.0, None),
}


def _coerce_bool(key, value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}:
        return True
    if isinstance(value, str) and value.strip().lower() in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{key} 应为布尔值（true/false），实际是 {value!r}")


def _coerce(key, value):
    """把配置值转成 Config 字段该有的类型；转不了就抛带键名的 ConfigError。"""
    if key in _BOOL_KEYS:
        return _coerce_bool(key, value)
    if key in _INT_KEYS:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ConfigError(f"{key} 应为整数，实际是 {value!r}")
        try:
            return int(value)
        except (TypeError, ValueError):
            raise ConfigError(f"{key} 应为整数，实际是 {value!r}") from None
    if key in _FLOAT_KEYS:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ConfigError(f"{key} 应为数字，实际是 {value!r}")
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ConfigError(f"{key} 应为数字，实际是 {value!r}") from None
    if key in _STR_KEYS:
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return str(value)
        raise ConfigError(f"{key} 应为字符串，实际是 {value!r}")
    raise ConfigError(f"未知配置项 {key!r}")


def _check_ranges(cfg):
    errors = []
    for key, (low, high) in _RANGES.items():
        value = getattr(cfg, key)
        if low is not None and value < low:
            errors.append(f"{key}={value!r} 不能小于 {low}")
        if high is not None and value > high:
            errors.append(f"{key}={value!r} 不能大于 {high}")
    return errors


def _apply_key(cfg, key, value):
    setattr(cfg, key, _coerce(key, value))


def check_rooms(rooms):
    """房间列表的跨项约束：同一 room_id 只能出现一次，否则同秒开录会算出同名 .part。"""
    seen = {}
    errors = []
    for room in rooms:
        if room.room_id in seen:
            errors.append(
                f"room_id {room.room_id} 重复（{seen[room.room_id]} 与 {room.remark}）")
        else:
            seen[room.room_id] = room.remark
    return errors


def _validate(cfg):
    errors = _check_ranges(cfg) + check_rooms(cfg.room_list)
    if errors:
        raise ConfigError("；".join(errors))
    return cfg


def load(path):
    """读 TOML；不存在的路径直接报错，免得默默用了默认值。"""
    path = os.path.expanduser(path)
    if not os.path.exists(path):
        raise ConfigError(f"配置文件不存在: {path}")
    try:
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as e:
        # 目录、无权限、TOML 语法错都算「配置错误」：main 会落成退出码 2，
        # 而不是抛栈被 launchd 当崩溃反复拉起。
        raise ConfigError(f"读取配置失败: {path}: {e}") from e

    cfg = Config()
    errors = []
    for key in KEYS:
        if key in raw:
            try:
                _apply_key(cfg, key, raw[key])
            except ConfigError as e:
                errors.append(str(e))
    unknown = sorted(set(raw) - KEYS - {"rooms"})
    if unknown:
        print(f"警告: {path} 里有未知配置项（已忽略）: {', '.join(unknown)}",
              file=sys.stderr)
    rooms = raw.get("rooms")
    if not isinstance(rooms, list) or not rooms:
        errors.append(f"{path} 里没有 [[rooms]]")
    else:
        try:
            cfg.room_list = [Room(r.get("room_id"), r.get("remark", ""))
                             for r in rooms]
        except ConfigError as e:
            errors.append(str(e))
    try:
        _validate(cfg)
    except ConfigError as e:
        errors.append(str(e))
    if errors:
        raise ConfigError("；".join(errors))
    return cfg


def apply_overrides(cfg, overrides):
    """命令行传了值就覆盖配置文件；None 表示没传。"""
    for key, value in overrides.items():
        if value is not None and key in KEYS:
            _apply_key(cfg, key, value)
    return _validate(cfg)


def adhoc(rooms, **overrides):
    """不写配置文件时按房间号临时跑，remark 用房间号本身。"""
    cfg = Config()
    cfg.room_list = [Room(room, str(room)) for room in rooms]
    return apply_overrides(cfg, overrides)
