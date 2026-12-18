"""中文字体发现：投稿封面（`cover.py`）使用。

macOS **不保证**有 PingFang.ttc（本机就没有），写死单一路径会在别的机器上
直接抛 OSError；候选项按「渲染中文清楚」排序，逐个探到第一个存在的。
"""

from functools import lru_cache
from pathlib import Path

_FONT_CANDIDATES = (
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
)

# face 的 style 名 → 粗细排名（越大越粗）。按「包含」匹配后取命中的**最高**排名，
# 所以 "Semibold"（65）不会被 "Bold"（70）抢走、"ExtraBold"（80）不会退成 Bold。
# 只覆盖候选表里实际会出现的 macOS face 名（Black~Light / W1~W9）。
_WEIGHT_RANKS = {
    "black": 90, "w9": 90,
    "heavy": 85, "w8": 85,
    "extrabold": 80, "ultrabold": 80,
    "w7": 75,
    "bold": 70,
    "semibold": 65, "demibold": 65, "w6": 65,
    "medium": 55, "w5": 55,
    "regular": 40, "normal": 40, "book": 40, "w4": 40,
    "light": 30, "w3": 30,
    "thin": 20, "w2": 20, "w1": 20,
}

# 枚举 face 的上限：只防「truetype 永远不抛 OSError」导致死循环，正常族远小于它。
_MAX_FACES = 32


class FontNotFoundError(RuntimeError):
    """没有任何候选中文字体存在。调用方各自决定 fail-soft 方式。"""


def find_font() -> str:
    """返回第一个存在的中文字体路径；都没有则抛 `FontNotFoundError`。"""
    for candidate in _FONT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    raise FontNotFoundError("找不到可用的中文字体（候选：" + "、".join(_FONT_CANDIDATES) + "）")


def _face_key(family: str, style: str, index: int):
    """选 face 的排序键：**权重 > 简体 > 非私有变体 > index 小**。

    `family` 形如 `Songti SC` / `Songti TC`（末段是地区）、`.Hiragino Sans GB Interface`
    （以 `.` 开头的私有/UI 变体）。同权重时必须优先简体、避开私有变体，否则
    `Songti.ttc` 会挑到繁体面、Hiragino 会挑到 Interface 变体。
    """
    lowered = style.lower()
    rank = max((r for name, r in _WEIGHT_RANKS.items() if name in lowered), default=0)
    traditional = "TC" in family.split() or "Traditional" in family
    return (rank, not traditional, not family.startswith("."), -index)


@lru_cache(maxsize=8)
def _boldest_face_index(path: str) -> int:
    """挑该字体文件里**最粗**的 face，返回 index（一个都加载不了时返回 0）。

    **必须逐个 face 比权重，不能按 index 顺序取第一个「看起来像粗体」的**：同一族的
    face 顺序不统一，还会混进繁体/私有变体。实测 `Songti.ttc`：index 0 是
    `Songti SC Black`（最粗 + 简体），index 2 是 `Songti TC Bold`——按 (2,1,0) 扫第一个
    粗体面会挑到**繁体 Bold**，笔画比 Black 少 24%（墨迹 6351 vs 8315）。
    """
    from PIL import ImageFont

    best_key = None
    best_index = 0
    for index in range(_MAX_FACES):
        try:
            font = ImageFont.truetype(path, 16, index=index)
        except OSError:
            break
        family, style = font.getname() or ("", "")
        key = _face_key(family, style, index)
        if best_key is None or key > best_key:
            best_key, best_index = key, index
    return best_index


@lru_cache(maxsize=64)
def load_font(path: str, size: int):
    """加载该字体文件里**最粗**的 face，返回 PIL 字体对象。

    为什么要挑粗体面：白底大标题缩到信息流 360px 时，可读性几乎只取决于笔画
    粗细（实测同一标题 W3 → W6 墨迹覆盖率 +58%，而 advance 一模一样 ⇒ 排版
    宽度不变）。face 由 `_boldest_face_index` 按权重挑（结果按路径缓存）。
    带 lru_cache：按字号逐档试排时会反复取同一组字号。
    """
    from PIL import ImageFont

    return ImageFont.truetype(path, size, index=_boldest_face_index(path))
