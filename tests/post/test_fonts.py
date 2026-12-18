"""字体发现与「挑最粗的 face」（`bilirec/post/fonts.py`）。

`load_font` 必须挑到字体族里**最粗**的 face：封面标题/主播名在信息流里缩到
300~400px 时，可读性几乎只取决于笔画粗细（不是审美偏好）。

判据是**墨迹覆盖率**（同一串字渲染后非背景像素数）——与实现无关的外部度量。
只复述 `_WEIGHT_RANKS` 的测试等于把实现抄一遍，改不动任何东西；按 index 顺序
取第一个「看起来像粗体」的旧实现会在 `Songti.ttc` 上变红（见下）。
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from bilirec.post.fonts import _FONT_CANDIDATES, load_font

_TEXT = "测试主播测试标题测试内容"
_SIZE = 40
_MAX_FACES = 32


def _faces(path):
    """该字体文件里能加载出来的全部 face（按 index）。"""
    out = []
    for index in range(_MAX_FACES):
        try:
            out.append(ImageFont.truetype(path, _SIZE, index=index))
        except OSError:
            break
    return out


def _ink(font) -> int:
    """墨迹覆盖率：非背景像素数。"""
    img = Image.new("L", (1400, 140), 255)
    ImageDraw.Draw(img).text((10, 10), _TEXT, font=font, fill=0)
    return sum(1 for v in img.tobytes() if v < 128)


def _is_traditional(font) -> bool:
    family = (font.getname() or ("", ""))[0]
    return "TC" in family.split() or "Traditional" in family


def _existing_candidates():
    return [(p, _faces(p)) for p in _FONT_CANDIDATES if Path(p).is_file()]


def test_font_candidates_are_the_known_macos_fonts():
    """候选表写死：删掉 Songti 这类真正出过事的字体，这里必须红。"""
    assert _FONT_CANDIDATES == (
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    )


def test_load_font_picks_a_boldest_face_of_every_candidate():
    """每个候选字体文件里，`load_font` 挑出的 face 都得是最粗的那一档。

    实测（本机 2026-10-07）：`Songti.ttc` 的最粗面是 index 0 `Songti SC Black`
    （墨迹 8315），而按 (2,1,0) 取第一个粗体面的旧实现会拿到 index 2 `Songti TC Bold`
    （6351，只有 76%）——繁体、且不是最粗的。
    留 5% 余量是给同权重的地区面：`STHeiti Medium.ttc` 的 `Heiti TC`/`Heiti SC`
    墨迹只差 1 个像素。
    """
    candidates = _existing_candidates()
    assert candidates, "候选字体一个都不存在（封面在这台机器上不可用）"
    for path, faces in candidates:
        assert faces, f"{path} 一个 face 都加载不了"
        chosen = load_font(path, _SIZE)
        best = max(_ink(f) for f in faces)
        got = _ink(chosen)
        assert got >= 0.95 * best, (
            f"{Path(path).name}: load_font 挑了 {chosen.getname()}（墨迹 {got}），"
            f"最粗的 face 有 {best}；文件里的 face：{[f.getname() for f in faces]}"
        )


def test_load_font_never_picks_a_traditional_face_when_a_plain_one_is_as_bold():
    """同权重面里不许挑繁体——简体项目渲染出繁体字形是错的。

    墨迹覆盖率分不出这一条（`STHeiti Medium.ttc` 的 TC/SC 两面只差 1px），所以单独
    钉地区面：只要文件里**存在**一个同样够粗的非繁体面，挑出来的那个就不能是繁体。
    旧实现在 `Songti.ttc` 上挑 `Songti TC Bold`（而 `Songti SC Black` 更粗）会红。
    """
    candidates = _existing_candidates()
    assert candidates, "候选字体一个都不存在（封面在这台机器上不可用）"
    for path, faces in candidates:
        chosen = load_font(path, _SIZE)
        best = max(_ink(f) for f in faces)
        plain = [f for f in faces if not _is_traditional(f) and _ink(f) >= 0.95 * best]
        if not plain:
            continue  # 文件里本来就没有够粗的非繁体面（如只有繁体族）
        assert not _is_traditional(chosen), (
            f"{Path(path).name}: 挑了繁体面 {chosen.getname()}，而 "
            f"{[f.getname() for f in plain]} 同样够粗且非繁体"
        )
