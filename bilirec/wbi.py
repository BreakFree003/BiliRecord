"""WBI 签名：直播与投稿接口共用同一套置换表和签名算法。"""

import hashlib
import time
import urllib.parse

MIXIN_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
    26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
    20, 34, 44, 52,
]


def mixin_key(img, sub=""):
    raw = img + sub
    return "".join(raw[i] for i in MIXIN_TAB if i < len(raw))[:32]


def sign_params(params, key):
    """返回带 w_rid/wts 的参数副本；字符串值剔除 !'()*，wts 用当前秒。"""
    wts = int(time.time())
    p = dict(params, wts=wts)
    cleaned = {}
    for k in sorted(p):
        v = p[k]
        if isinstance(v, str):
            for ch in "!'()*":
                v = v.replace(ch, "")
        if v is not None:
            cleaned[k] = v
    qs = "&".join(
        f"{urllib.parse.quote(str(k))}={urllib.parse.quote(str(v))}"
        for k, v in cleaned.items()
    )
    w_rid = hashlib.md5((qs + key).encode()).hexdigest()
    return {**params, "w_rid": w_rid, "wts": str(wts)}
