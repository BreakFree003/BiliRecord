"""直播故障代理的故障判定（纯逻辑，不碰网络）。

`tools/live_proxy.py` 把真实直播间当上游，这些判定决定什么时候掐连接、
什么时候拒绝、什么时候卡住、带宽压到多少。抽出来是为了能用假时钟直接测，
不必真起服务。
"""

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_tool():
    path = ROOT / "tools" / "live_proxy.py"
    spec = importlib.util.spec_from_file_location("live_proxy_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


live_proxy = load_tool()


def make(**cfg):
    defaults = dict(cut_every=0.0, outage=0.0, stall_after=0.0, stall_for=0.0,
                    throttle=0.0, jitter=0.0, jitter_prob=0.0, corrupt_prob=0.0,
                    chaos_every=0.0, seed=0)
    defaults.update(cfg)
    return live_proxy.Faults(**defaults)


def test_cut_fires_once_at_the_configured_age():
    faults = make(cut_every=3.0)
    conn = live_proxy.Conn(100.0)
    assert faults.should_cut(conn, 102.9) is False
    assert faults.should_cut(conn, 103.0) is True
    # 一条连接只掐一次：判过一次之后不再重复触发（否则会反复断同一个连接）
    assert faults.should_cut(conn, 103.5) is False
    # 换一条新连接要能重新计时
    assert faults.should_cut(live_proxy.Conn(103.5), 106.6) is True


def test_cut_every_zero_never_cuts():
    faults = make()
    assert faults.should_cut(live_proxy.Conn(0.0), 10_000.0) is False


def test_outage_refuses_new_connections_for_the_configured_time():
    faults = make(outage=2.0)
    faults.begin_outage(100.0)
    assert faults.in_outage(101.0) is True
    assert faults.in_outage(102.5) is False


def test_stall_window_blocks_sending_without_closing():
    faults = make(stall_after=5.0, stall_for=2.0)
    conn = live_proxy.Conn(0.0)
    assert faults.stall_remaining(conn, 4.0) == 0.0
    assert faults.stall_remaining(conn, 5.5) > 0.0
    # 卡顿只卡一次：mid-stall 反复询问不能每次再睡一轮
    assert faults.stall_remaining(conn, 6.0) == 0.0
    assert faults.stall_remaining(live_proxy.Conn(0.0), 7.5) == 0.0


def test_throttle_turns_bytes_into_delay():
    """100KB/秒时吐 64KB 要等 0.64 秒：带宽上限就是靠这个换算出来的。"""
    faults = make(throttle=102_400)
    assert faults.delay(65_536, 0.0) == 0.64


def test_no_throttle_sends_immediately():
    assert make().delay(1_000_000, 0.0) == 0.0


def test_jitter_is_bounded_and_not_always_on():
    faults = make(jitter=0.05, jitter_prob=1.0, seed=7)
    delays = [faults.delay(1024, float(i)) for i in range(50)]
    assert all(0.0 <= d <= 0.15 for d in delays), delays
    assert max(delays) > 0.0

    always_off = make(jitter=0.05, jitter_prob=0.0, seed=7)
    assert all(always_off.delay(1024, float(i)) == 0.0 for i in range(50))


def test_corrupt_keeps_length_but_damages_bytes():
    """坏包必须保持长度：长度变了会被当成流结构错误，测不到解码器回退。"""
    faults = make(corrupt_prob=1.0, seed=3)
    chunk = bytes(range(256)) * 16
    damaged = faults.maybe_corrupt(chunk)
    assert len(damaged) == len(chunk)
    assert damaged != chunk


def test_corrupt_off_leaves_bytes_untouched():
    faults = make(corrupt_prob=0.0, seed=3)
    chunk = b"\x01\x02\x03" * 100
    assert faults.maybe_corrupt(chunk) == chunk


def test_chaos_only_uses_enabled_faults():
    """--chaos 是「把已配置的故障随机排期」，不能凭空造出没配置的故障。"""
    faults = make(chaos_every=5.0, outage=3.0, stall_for=2.0, seed=11)
    kinds = set()
    now = 0.0
    for _ in range(60):
        now += 1.0
        action = faults.chaos_tick(now)
        if action:
            kinds.add(action)
    assert kinds, "chaos 一次都没触发"
    assert kinds <= {"outage", "stall"}, kinds


def test_chaos_tick_is_quiet_before_the_interval():
    faults = make(chaos_every=5.0, outage=3.0, seed=1)
    assert faults.chaos_tick(4.9) is None


def test_stats_count_each_fault_kind():
    faults = make(outage=1.0, stall_after=1.0, stall_for=1.0)
    faults.begin_outage(0.0)
    faults.stall_remaining(live_proxy.Conn(0.0), 1.5)
    faults.note("cut")
    stats = faults.snapshot()
    assert stats["outage"] == 1
    assert stats["stall"] == 1
    assert stats["cut"] == 1


def test_throttle_paces_by_deadline_not_per_chunk_sleep():
    """限速要按「累计发送量对应的截止时间」算，不能每块读完再睡一块。

    每块都 `sleep(块大小/带宽)` 的话，实际速率 = 块大小/(读耗时 + sleep)，
    必然低于配置值：配 200KB/s 实测只有 143KB/s。下游看到的是抖动和带宽
    双低，故障注入就不准了。
    """
    faults = make(throttle=102_400)      # 100KB/s
    chunk = 8192
    read_cost = 0.05                     # 每块实际读上游要 50ms
    now = 0.0
    sent = 0
    for _ in range(10):
        now += read_cost
        sent += chunk
        now += faults.delay(chunk, now)
    ideal = sent / 102_400               # 按带宽该花的时间
    assert now <= ideal + 0.12, (
        f"10 块共 {sent} 字节用了 {now:.2f}s，带宽 100KB/s 应该只要 {ideal:.2f}s")


def test_throttle_does_not_accumulate_credit_while_idle():
    """空闲一段时间之后不许一次性补发。

    攒额度的话，卡住 5 秒之后会瞬间灌一大坨，把 muxer 冲垮——那不是「恢复
    正常速率」，是另一种故障。
    """
    faults = make(throttle=102_400)
    faults.delay(8192, 0.0)
    # 空闲 10 秒
    wait = faults.delay(8192, 10.0)
    assert wait <= 8192 / 102_400 + 1e-6, f"空闲后补发了 {wait:.2f}s 的量"
