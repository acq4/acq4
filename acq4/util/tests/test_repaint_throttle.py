import logging
import time

import numpy as np

from acq4.util import Qt
from acq4.util.repaint_throttle import RepaintBudget, RepaintThrottle


class _Recorder:
    def __init__(self, fail=False):
        self.calls = []
        self.times = []
        self.fail = fail

    def __call__(self, *args):
        self.calls.append(args)
        self.times.append(time.perf_counter())
        if self.fail:
            raise RuntimeError("repaint failure")


def test_burst_paints_once_with_newest_args(qtbot):
    rec = _Recorder()
    throttle = RepaintThrottle(rec)
    for i in range(1000):
        throttle.submit(i, 'x')
    assert rec.calls == []  # never synchronous
    qtbot.waitUntil(lambda: len(rec.calls) > 0, timeout=1000)
    qtbot.wait(150)
    assert rec.calls == [(999, 'x')]
    assert not throttle.isPending()


def test_paint_rate_is_bounded_and_newest_is_painted(qtbot):
    rec = _Recorder()
    throttle = RepaintThrottle(rec, maxRate=20.0)
    n = 0
    start = time.perf_counter()
    while time.perf_counter() - start < 0.6:
        throttle.submit(n)
        n += 1
        qtbot.wait(2)
    elapsed = time.perf_counter() - start
    qtbot.wait(150)

    assert n > 50
    assert 3 <= len(rec.calls) <= elapsed * 20 + 2
    assert np.diff(rec.times).min() >= 0.045
    assert rec.calls[-1] == (n - 1,)
    values = [c[0] for c in rec.calls]
    assert values == sorted(values)


def test_first_submission_after_idle_paints_promptly(qtbot):
    rec = _Recorder()
    throttle = RepaintThrottle(rec, maxRate=1.0)
    throttle.submit(1)
    qtbot.waitUntil(lambda: len(rec.calls) > 0, timeout=200)
    assert rec.calls == [(1,)]


def test_cancel_drops_pending_repaint(qtbot):
    rec = _Recorder()
    throttle = RepaintThrottle(rec)
    throttle.submit(1)
    assert throttle.isPending()
    throttle.cancel()
    assert not throttle.isPending()
    qtbot.wait(150)
    assert rec.calls == []


def test_cancel_drops_trailing_repaint(qtbot):
    rec = _Recorder()
    throttle = RepaintThrottle(rec)
    throttle.submit(1)
    qtbot.waitUntil(lambda: len(rec.calls) > 0, timeout=1000)
    throttle.submit(2)  # within the interval: scheduled for later
    assert throttle.isPending()
    throttle.cancel()
    qtbot.wait(150)
    assert rec.calls == [(1,)]

    throttle.submit(3)
    qtbot.waitUntil(lambda: len(rec.calls) == 2, timeout=1000)
    assert rec.calls[-1] == (3,)


def test_failure_disables_repaints_until_cancel(qtbot, caplog):
    rec = _Recorder(fail=True)
    throttle = RepaintThrottle(rec, maxRate=100.0)

    def failures():
        return [r for r in caplog.records if 'Error in repaint' in r.getMessage()]

    with caplog.at_level(logging.ERROR, logger='acq4'):
        throttle.submit(0)
        qtbot.waitUntil(lambda: len(rec.calls) == 1, timeout=1000)
        for i in range(1, 3):
            throttle.submit(i)
            assert not throttle.isPending()
        qtbot.wait(50)
        assert rec.calls == [(0,)]
        assert len(failures()) == 1

        throttle.cancel()
        throttle.submit(3)
        qtbot.waitUntil(lambda: len(rec.calls) == 2, timeout=1000)
        assert rec.calls[-1] == (3,)
        assert len(failures()) == 2


class _CostClock:
    """perf_counter plus simulated paint time, so a paint can take *cost* seconds without sleeping."""

    def __init__(self):
        self.offset = 0.0

    def __call__(self):
        return time.perf_counter() + self.offset


def _costlyPaint(clock, cost, spans):
    def paint(*args):
        start = clock()
        clock.offset += cost
        spans.append((start, clock()))

    return paint


def test_costly_paints_leave_idle_time_proportional_to_cost(qtbot):
    clock = _CostClock()
    spans = []
    throttle = RepaintThrottle(
        _costlyPaint(clock, 0.1, spans), maxRate=100.0, budget=RepaintBudget(2.0, clock)
    )
    throttle.submit(0)
    qtbot.waitUntil(lambda: len(spans) == 1, timeout=1000)
    throttle.submit(1)
    qtbot.waitUntil(lambda: len(spans) == 2, timeout=2000)
    assert spans[1][0] - spans[0][1] >= 0.2


def test_throttles_sharing_a_budget_leave_idle_time_after_each_others_paints(qtbot):
    clock = _CostClock()
    budget = RepaintBudget(2.0, clock)
    spans = []
    throttles = [
        RepaintThrottle(_costlyPaint(clock, 0.1, spans), maxRate=100.0, budget=budget)
        for _ in range(3)
    ]
    for t in throttles:
        t.submit()  # all due at once
    qtbot.waitUntil(lambda: len(spans) == 3, timeout=3000)
    for (_, prevEnd), (start, _) in zip(spans, spans[1:]):
        assert start - prevEnd >= 0.2


class _EventTarget(Qt.QObject):
    """Takes *cost* seconds of *clock* time per posted UpdateRequest, like a widget repaint, and
    records the other posted events and queued signals it receives."""

    sig = Qt.Signal()

    def __init__(self, clock=None, cost=0.0):
        Qt.QObject.__init__(self)
        self.clock = clock
        self.cost = cost
        self.delivered = []

    def event(self, ev):
        if ev.type() == Qt.QEvent.UpdateRequest:
            self.clock.offset += self.cost
            return True
        if ev.type() == Qt.QEvent.User:
            self.delivered.append('event')
            return True
        return Qt.QObject.event(self, ev)

    def onSignal(self):
        self.delivered.append('signal')


def test_cost_includes_the_repaints_a_paint_requests(qtbot):
    clock = _CostClock()
    target = _EventTarget(clock, 0.1)
    starts = []

    def paint(*args):
        starts.append(clock())
        Qt.QCoreApplication.postEvent(target, Qt.QEvent(Qt.QEvent.UpdateRequest))

    throttle = RepaintThrottle(paint, maxRate=100.0, budget=RepaintBudget(2.0, clock))
    throttle.submit(0)
    qtbot.waitUntil(lambda: len(starts) == 1, timeout=1000)
    throttle.submit(1)
    qtbot.waitUntil(lambda: len(starts) == 2, timeout=2000)
    assert starts[1] - starts[0] >= 0.3


def test_paint_delivers_no_other_posted_events_or_queued_signals(qtbot):
    receiver = _EventTarget()
    emitter = _EventTarget()
    emitter.sig.connect(receiver.onSignal, Qt.Qt.QueuedConnection)
    deliveredAtPaintEnd = []

    class _Budget(RepaintBudget):
        def spent(self, start, end):
            deliveredAtPaintEnd.append(list(receiver.delivered))
            RepaintBudget.spent(self, start, end)

    def paint():
        emitter.sig.emit()
        Qt.QCoreApplication.postEvent(receiver, Qt.QEvent(Qt.QEvent.User))

    throttle = RepaintThrottle(paint, budget=_Budget())
    throttle.submit()
    qtbot.waitUntil(lambda: len(receiver.delivered) == 2, timeout=1000)
    assert deliveredAtPaintEnd == [[]]


def test_cheap_paints_still_run_at_max_rate(qtbot):
    clock = _CostClock()
    spans = []
    throttle = RepaintThrottle(
        _costlyPaint(clock, 0.0, spans), maxRate=50.0, budget=RepaintBudget(2.0, clock)
    )
    throttle.submit(0)
    qtbot.waitUntil(lambda: len(spans) == 1, timeout=1000)
    throttle.submit(1)
    qtbot.waitUntil(lambda: len(spans) == 2, timeout=1000)
    assert 0.019 <= spans[1][0] - spans[0][0] < 0.5
