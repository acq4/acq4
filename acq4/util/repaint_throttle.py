"""A rate-limited trigger for repaints: many requests, at most a fixed number of calls per second."""

import math
import time

from acq4.util import Qt

MAX_REPAINT_RATE = 20.0  # default RepaintThrottle maxRate: calls per second


class RepaintThrottle(Qt.QObject):
    """Calls fn() after request(), at most maxRate times per second. GUI thread only.

    A request at least 1/maxRate s after the previous call is passed on at the next event-loop
    pass; requests arriving sooner are merged into one call when that interval ends. Callers keep
    their own record of what is pending. It limits how often fn is called, not how long fn takes.
    Errors raised by fn propagate to Qt's event loop.

    Parameters
    ----------
    fn : callable
        Called with no arguments.
    maxRate : float
        The most calls of *fn* per second.
    parent : QObject or None
        The QObject parent.
    """

    def __init__(self, fn, maxRate=MAX_REPAINT_RATE, parent=None):
        Qt.QObject.__init__(self, parent)
        self._fn = fn
        self._minInterval = 1.0 / maxRate
        self._lastCall = -math.inf  # time.perf_counter() at the start of the last call of fn
        self._timer = Qt.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.Qt.PreciseTimer)
        self._timer.timeout.connect(self._callFn)

    def request(self):
        """Schedule a call of fn, unless one is already scheduled."""
        if not self._timer.isActive():
            wait = max(0.0, self._lastCall + self._minInterval - time.perf_counter())
            self._timer.start(int(math.ceil(wait * 1000)))

    def cancel(self):
        """Drop the scheduled call, if any."""
        self._timer.stop()

    def _callFn(self):
        """Call fn; the timer fires only after a request."""
        self._lastCall = time.perf_counter()
        self._fn()
