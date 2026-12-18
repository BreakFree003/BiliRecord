"""断流重连的退避策略。

短抖动（几秒）用最小延迟快速重连；连续失败按指数退避到上限；只有连接稳定超过
stable 秒才把退避清零，避免"连上就断、断了就 1 秒重连"的风暴。每次加 ±20% 抖动，
多房间同时断网时不会挤在同一秒重连。
"""

import random


class Backoff:
    def __init__(self, min_delay=1.0, max_delay=30.0, stable=60.0, jitter=0.2, rng=None):
        if min_delay <= 0 or max_delay < min_delay:
            raise ValueError("退避参数不合法")
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.stable = stable
        self.jitter = jitter
        self._rng = rng or random.Random()
        self._next = min_delay

    def reset(self):
        self._next = self.min_delay

    def next_delay(self):
        """返回这一次重连前该等多久，并把下一次的基准翻倍。"""
        base = self._next
        self._next = min(base * 2, self.max_delay)
        spread = base * self.jitter
        return max(0.0, base + self._rng.uniform(-spread, spread))
