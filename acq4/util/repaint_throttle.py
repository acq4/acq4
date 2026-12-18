"""A throttle that passes on only the newest of the calls submitted to it, at a limited rate."""

import math
import time

from acq4.util import Qt

MAX_REPAINT_RATE = 20.0  # default RepaintThrottle maxRate: calls per second


class RepaintThrottle(Qt.QObject):
    """Calls fn(*args) with the newest submitted args, at most maxRate times per second. GUI thread only.

    A submission at least 1/maxRate s after the previous call is passed on at the next event-loop
    pass; submissions arriving sooner are merged into one call when that interval ends. It limits
    how often fn is called, not how long fn takes. Errors raised by fn propagate to Qt's event loop.

    Parameters
    ----------
    fn : callable
        Called with each passed-on submission's args.
    maxRate : float
        The most calls of *fn* per second.
    parent : QObject or None
        The QObject parent.
    """

    def __init__(self, fn, maxRate=MAX_REPAINT_RATE, parent=None):
        Qt.QObject.__init__(self, parent)
        self._fn = fn
        self._minInterval = 1.0 / maxRate
        self._pending = None  # args of the newest submission not yet passed on
        self._lastCall = -math.inf  # time.perf_counter() at the start of the last call of fn
        self._timer = Qt.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.Qt.PreciseTimer)
        self._timer.timeout.connect(self._callFn)

    def submit(self, *args):
        """Replace any pending call with fn(*args) and schedule it.

        Parameters
        ----------
        *args
            The arguments to call fn with.
        """
        self._pending = args
        if not self._timer.isActive():
            wait = max(0.0, self._lastCall + self._minInterval - time.perf_counter())
            self._timer.start(int(math.ceil(wait * 1000)))

    def cancel(self):
        """Drop the pending call, if any."""
        self._pending = None
        self._timer.stop()

    def _callFn(self):
        """Call fn with the pending args (the timer runs only while there are some)."""
        args, self._pending = self._pending, None
        self._lastCall = time.perf_counter()
        self._fn(*args)
