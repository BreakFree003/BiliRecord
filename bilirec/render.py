import collections
import threading
import zlib

import numpy as np
from PIL import Image, ImageDraw, ImageFont

DEFAULT_FONT = "/System/Library/Fonts/Hiragino Sans GB.ttc"
# 字形缓存按字节封顶（8MB），单条超过 24 字不进缓存：长弹幕很少重复，
# 缓存它们只会把常驻内存推高。
GLYPH_CACHE_BYTES = 8 * 1024 * 1024
GLYPH_CACHE_MAX_CHARS = 24

class _GlyphCache:
    """进程级字模缓存：同字体、同字号、同缩放的字形只渲染一次。

    之前每个 DanmakuLayer 各存一份 8MB，三个房间同样的字要存三份。字形只跟
    字体、字号、缩放和文字有关，跟房间尺寸无关，所以可以跨房间共享。
    """

    def __init__(self, limit):
        self.limit = limit
        self.bytes = 0
        self._items = collections.OrderedDict()
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            item = self._items.get(key)
            if item is not None:
                self._items.move_to_end(key)
            return item

    def put(self, key, item):
        size = item["h"] * item["w"] * 4
        if size > self.limit:
            return
        with self._lock:
            if key in self._items:
                return
            while self.bytes + size > self.limit and self._items:
                _, old = self._items.popitem(last=False)
                self.bytes -= old["h"] * old["w"] * 4
            self._items[key] = item
            self.bytes += size

    def clear(self):
        with self._lock:
            self._items.clear()
            self.bytes = 0

    def __len__(self):
        with self._lock:
            return len(self._items)


GLYPH_CACHE = _GlyphCache(GLYPH_CACHE_BYTES)

SC_TIERS = [
    (2000, (0xD8, 0xD8, 0xFF), (0x32, 0x1A, 0xAB)),
    (1000, (0xE4, 0xE7, 0xFF), (0x4D, 0x4D, 0xE5)),
    (500, (0xD2, 0xEA, 0xFF), (0x43, 0x94, 0xE0)),
    (100, (0xC5, 0xF1, 0xFF), (0x2B, 0xB5, 0xE2)),
    (50, (0xFD, 0xFF, 0xDB), (0x9E, 0x7D, 0x42)),
    (0, (0xFF, 0xF5, 0xED), (0xB2, 0x60, 0x2A)),
]


def _on_color(color):
    r, g, b = color[:3]
    return (28, 30, 40, 255) if 0.299 * r + 0.587 * g + 0.114 * b > 150 else (255, 255, 255, 255)


def _rgb(value, fallback):
    if isinstance(value, str) and len(value) == 7 and value[0] == "#":
        try:
            return (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16), 255)
        except ValueError:
            pass
    return fallback


# 滚动弹幕不按条数限流，能塞进轨道就显示；但极端全 1 字弹同屏约 150 条，
# 留 200 条兜底，避免活跃字模把原生 patch 缓存（256）挤爆。
SAFETY_MAX_ACTIVE = 200


class DanmakuLayer:
    def __init__(self, width, height, font_path=None, font_size=None, speed=None,
                 fixed_seconds=4.5, gap=None, max_active=0, scale=1.0):
        self.width = width
        self.height = height
        # 720p 时代的基准：30px 字、130px/s、80px 间距；换到 1080p 等比放大。
        # 130px/s 让一条十几个字的弹幕大约 10 秒横穿画面：原来的 90px/s 要 14 秒
        # 以上，看着发拖；200px/s 又偏冲。
        self.scale = float(scale)
        if font_size is None:
            font_size = max(8, int(round(30 * self.scale)))
        if speed is None:
            speed = 130.0 * self.scale
        if gap is None:
            gap = 80.0 * self.scale
        self._font_path = font_path or DEFAULT_FONT
        self._font_size = font_size
        self._font_key = (self._font_path, self._font_size, self.scale)
        self.font = ImageFont.truetype(self._font_path, font_size)
        self.line = font_size + int(round(12 * self.scale))
        self.speed = speed
        self.fixed_seconds = fixed_seconds
        self.gap = gap
        cap = int(max_active or 0)
        self.max_active = cap if cap > 0 else SAFETY_MAX_ACTIVE
        self.top_rows = 1
        self.bottom_rows = 1
        self.scroll_top = int(round(8 * self.scale)) + self.top_rows * self.line
        scroll_bottom = int(height * 0.85)
        self.scroll_rows = max(1, int((scroll_bottom - self.scroll_top) // self.line))
        self._scroll_free = [0.0] * self.scroll_rows
        self._top_free = [0.0] * self.top_rows
        self._bottom_free = [0.0] * self.bottom_rows
        self._items = []
        self._cards = []
        self._card_seq = 0
        self.dropped = 0
        self.dropped_lane = 0
        self.dropped_cap = 0
        self.dropped_fixed = 0
        self.card_drops = 0
        self._card_name_font = ImageFont.truetype(
            font_path or DEFAULT_FONT, max(8, int(round(20 * self.scale))))
        self._card_text_font = ImageFont.truetype(
            font_path or DEFAULT_FONT, max(8, int(round(24 * self.scale))))
        # FreeType face 不能跨线程共用：_wrap 跑在弹幕线程，_draw_sc 跑在出帧线程。
        self._wrap_font = ImageFont.truetype(
            font_path or DEFAULT_FONT, max(8, int(round(24 * self.scale))))
        self._lock = threading.Lock()

    def _px(self, value):
        return int(round(value * self.scale))

    def _render_glyph(self, text, fill):
        pad = max(2, self._px(4))
        width = self.font.getlength(text)
        img = Image.new("RGBA", (int(width) + 2 * pad, self.line + 2 * pad), (0, 0, 0, 0))
        ImageDraw.Draw(img).text(
            (pad, pad), text, font=self.font, fill=fill,
            stroke_width=max(1, self._px(2)), stroke_fill=(0, 0, 0, 220),
        )
        return img

    def add(self, text, color, mode, size, now):
        text = " ".join(text.split())
        if not text:
            return
        text = text[:40]
        # 弹幕统一画白色：彩色在实况画面里可读性反而更差，也省掉按颜色缓存的分支。
        fill = (255, 255, 255, 255)
        pa = self._glyph_alpha(text, fill)
        width = pa["w"]
        with self._lock:
            if mode in (4, 5):
                lanes = self._bottom_free if mode == 4 else self._top_free
                row = next((i for i, t in enumerate(lanes) if t <= now), None)
                if row is None:
                    self.dropped += 1
                    self.dropped_fixed += 1
                    return
                lanes[row] = now + self.fixed_seconds
                if mode == 5:
                    y = self._px(8) + row * self.line
                else:
                    y = self.height - self._px(12) - (row + 1) * self.line
                item = {"pa": pa, "mode": mode, "born": now, "y": y,
                        "pid": zlib.crc32(text.encode()) & 0xFFFFFFFF}
                self._items.append(item)
                return item
            active = 0
            for it in self._items:
                if it["mode"] == 1 and not it.get("dead"):
                    active += 1
            row = next((i for i, t in enumerate(self._scroll_free) if t <= now), None)
            if row is None:
                self.dropped += 1
                self.dropped_lane += 1
                return
            if active >= self.max_active:
                self.dropped += 1
                self.dropped_cap += 1
                return
            self._scroll_free[row] = now + (width + self.gap) / self.speed
            item = {"pa": pa, "mode": 1, "born": now,
                    "y": self.scroll_top + row * self.line,
                    "pid": zlib.crc32(text.encode()) & 0xFFFFFFFF}
            self._items.append(item)
            return item

    def add_sc(self, uname, text, price, top, bottom, duration, now):
        lines = self._wrap(text, self._px(520) - self._px(24))
        if not lines:
            return
        tier_top = tier_bottom = None
        for limit, top_color, bottom_color in SC_TIERS:
            if price >= limit:
                tier_top, tier_bottom = top_color, bottom_color
                break
        with self._lock:
            self._card_seq += 1
            seq = self._card_seq
        card = {
            "kind": "sc",
            # pid 按卡片实例唯一：同人同文的新旧卡不能撞 id，否则原生纹理键冲突。
            "pid": zlib.crc32(f"{uname}\0{text}\0{seq}\0{now}".encode()) & 0xFFFFFFFF,
            "uname": uname,
            "lines": lines,
            "price": price,
            "top": _rgb(top, tier_top + (255,)),
            "bottom": _rgb(bottom, tier_bottom + (255,)),
            "born": now,
            "expires": now + min(max(duration, 10.0), 300.0),
        }
        self._push_card(card)

    def _push_card(self, card):
        with self._lock:
            self._cards.append(card)
            if len(self._cards) > 6:
                del self._cards[0]
                self.card_drops += 1

    def _wrap(self, text, max_width):
        lines = []
        current = ""
        for ch in text:
            if current and self._wrap_font.getlength(current + ch) > max_width:
                lines.append(current)
                current = ch
            else:
                current += ch
        if current:
            lines.append(current)
        if len(lines) > 8:
            lines = lines[:8]
            lines[-1] = lines[-1][:-1] + "…"
        return lines

    def prune(self, now):
        """推进弹幕生命周期，丢掉已经飞完的条目。

        原生直出通道自己不画帧，如果只 add 不 prune，_items 会一路涨到
        max_active（安全上限），之后所有新弹幕都被 add 丢弃（表现为「直播流里
        前几十条之后就再没弹幕」）。
        """
        with self._lock:
            keep = []
            for it in self._items:
                if it.get("dead"):
                    continue
                if it["mode"] in (4, 5):
                    if now - it["born"] >= self.fixed_seconds:
                        continue
                else:
                    travel = (it["pa"]["w"] + self.width) / self.speed
                    if now - it["born"] >= travel:
                        continue
                keep.append(it)
            self._items = keep

    def count(self):
        with self._lock:
            return len(self._items)

    def cards(self):
        with self._lock:
            return len(self._cards)

    def _patch_yuv(self, img, neutral=False):
        """RGBA 图转成 NV12 用的补丁：Y、alpha，以及（彩色时才有）半分辨率 UV。
        白字加黑描边的色度恒等于 128，neutral=True 时省掉 UV 计算。"""
        g = np.asarray(img).astype(np.float32)
        r, gg, b, a = g[..., 0], g[..., 1], g[..., 2], g[..., 3]
        y = np.clip(16 + 0.257 * r + 0.504 * gg + 0.098 * b, 0, 255).astype(np.uint8)
        u = np.clip(128 - 0.148 * r - 0.291 * gg + 0.439 * b, 0, 255).astype(np.uint8)
        v = np.clip(128 + 0.439 * r - 0.368 * gg - 0.071 * b, 0, 255).astype(np.uint8)
        h, w = y.shape
        ph, pw = h // 2 * 2, w // 2 * 2
        ah = a[:ph, :pw].reshape(ph // 2, 2, pw // 2, 2).mean(axis=(1, 3))
        if neutral:
            uv = None
        else:
            uv = np.empty((ph // 2, pw // 2, 2), np.uint8)
            uv[..., 0] = u[:ph, :pw].reshape(ph // 2, 2, pw // 2, 2).mean(axis=(1, 3))
            uv[..., 1] = v[:ph, :pw].reshape(ph // 2, 2, pw // 2, 2).mean(axis=(1, 3))
        return {"y": y, "uv": uv, "a": a.astype(np.uint8), "ah": ah.astype(np.uint8),
                "h": h, "w": w}

    def _glyph_alpha(self, text, fill):
        key = (self._font_key, text, fill)
        cached = GLYPH_CACHE.get(key)
        if cached is not None:
            return cached
        item = self._patch_yuv(self._render_glyph(text, fill), neutral=True)
        if len(text) <= GLYPH_CACHE_MAX_CHARS:
            GLYPH_CACHE.put(key, item)
        return item

    def sc_card_patch(self, card):
        """一张 SC 卡片自己的补丁：宽高由排版算出来，和 draw_sc 画法一致。

        原生通道按卡片逐张贴图，所以每张卡要一张独立补丁，不能把整摞合成
        一张：合成后原生侧只能整摞一起失效，老卡到期会把新卡一起带走。
        """
        width = self._px(520)
        height = self._sc_height(card)
        layer = Image.new("RGBA", (width, height))
        self._draw_sc(ImageDraw.Draw(layer), card, 0, height)
        patch = self._patch_yuv(layer)
        patch["h"] = height
        return patch

    def live_cards(self, now):
        with self._lock:
            live = [c for c in self._cards if now < c["expires"]]
            if len(live) != len(self._cards):
                self._cards = live
            return list(live)

    def _sc_height(self, card):
        return (self._px(34) + len(card["lines"]) * self._px(30) + self._px(12))

    def _draw_sc(self, draw, card, x, y):
        width = self._px(520)
        pad = self._px(12)
        header = self._px(34)
        line_height = self._px(30)
        height = header + len(card["lines"]) * line_height + self._px(12)
        top = y - height
        draw.rounded_rectangle([x, top, x + width, y], radius=self._px(10),
                               fill=card["bottom"])
        draw.rounded_rectangle(
            [x, top, x + width, top + header], radius=self._px(10),
            corners=(True, True, False, False), fill=card["top"],
        )
        header_color = _on_color(card["top"])
        draw.text((x + pad, top + self._px(7)), card["uname"], font=self._card_name_font,
                  fill=header_color)
        price = f"¥{card['price']}"
        price_width = self._card_name_font.getlength(price)
        draw.text((x + width - pad - price_width, top + self._px(7)), price,
                  font=self._card_name_font, fill=header_color)
        for index, line in enumerate(card["lines"]):
            draw.text((x + pad, top + header + self._px(6) + index * line_height), line,
                      font=self._card_text_font, fill=(255, 255, 255, 255))
        return height
