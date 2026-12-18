import time

import numpy as np

from acq4.util.repaint_throttle import RepaintThrottle


class _Recorder:
    """A throttled function that records the time.perf_counter() of each call."""

    def __init__(self):
        self.times = []

    def __call__(self):
        self.times.append(time.perf_counter())


def test_burst_of_requests_calls_once(qtbot):
    rec = _Recorder()
    throttle = RepaintThrottle(rec)
    for _ in range(1000):
        throttle.request()
    assert rec.times == []  # never synchronous
    qtbot.waitUntil(lambda: len(rec.times) > 0, timeout=1000)
    qtbot.wait(150)
    assert len(rec.times) == 1


def test_call_rate_is_bounded_and_the_last_request_is_served(qtbot):
    rec = _Recorder()
    throttle = RepaintThrottle(rec, maxRate=20.0)
    n = 0
    start = time.perf_counter()
    while time.perf_counter() - start < 0.6:
        throttle.request()
        n += 1
        qtbot.wait(2)
    lastRequest = time.perf_counter()
    elapsed = lastRequest - start
    qtbot.wait(150)

    assert n > 50
    assert 3 <= len(rec.times) <= elapsed * 20 + 2
    assert np.diff(rec.times).min() >= 0.045
    assert rec.times[-1] >= lastRequest - 0.01  # a call follows the last request


def test_first_request_after_idle_calls_promptly(qtbot):
    rec = _Recorder()
    throttle = RepaintThrottle(rec, maxRate=0.1)
    throttle.request()
    # well under the 10 s interval a throttle that waited out a full interval would take
    qtbot.waitUntil(lambda: len(rec.times) > 0, timeout=3000)
    assert len(rec.times) == 1


def test_cancel_drops_the_scheduled_call(qtbot):
    rec = _Recorder()
    throttle = RepaintThrottle(rec)
    throttle.request()
    throttle.cancel()
    qtbot.wait(150)
    assert rec.times == []


def test_cancel_drops_a_trailing_call_and_later_requests_still_work(qtbot):
    rec = _Recorder()
    throttle = RepaintThrottle(rec)
    throttle.request()
    qtbot.waitUntil(lambda: len(rec.times) > 0, timeout=1000)
    throttle.request()  # within the interval: scheduled for later
    throttle.cancel()
    qtbot.wait(150)
    assert len(rec.times) == 1

    throttle.request()
    qtbot.waitUntil(lambda: len(rec.times) == 2, timeout=1000)
