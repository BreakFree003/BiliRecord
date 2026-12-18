import random

from bilirec.reconnect import Backoff


def test_delay_grows_and_caps():
    backoff = Backoff(min_delay=1.0, max_delay=8.0, jitter=0.0, rng=random.Random(0))
    delays = [backoff.next_delay() for _ in range(5)]
    assert delays == [1.0, 2.0, 4.0, 8.0, 8.0]


def test_jitter_stays_within_band():
    backoff = Backoff(min_delay=2.0, max_delay=2.0, jitter=0.2, rng=random.Random(1))
    for _ in range(20):
        delay = backoff.next_delay()
        assert 1.6 <= delay <= 2.4


def test_reset_goes_back_to_min():
    backoff = Backoff(min_delay=1.0, max_delay=30.0, jitter=0.0, rng=random.Random(0))
    backoff.next_delay()
    backoff.next_delay()
    backoff.reset()
    assert backoff.next_delay() == 1.0


def test_rejects_bad_params():
    try:
        Backoff(min_delay=0)
    except ValueError:
        pass
    else:
        raise AssertionError("min_delay=0 应该报错")
