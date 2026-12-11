"""Rate-limited repainting that keeps only the newest pending request."""

import math
import time

from acq4.logging_config import get_logger
from acq4.util import Qt

logger = get_logger(__name__)


class RepaintBudget:
    """GUI-thread time shared by the throttles whose paints compete for it.

    After any of their paints ends, none of them paints again for idleFactor times that paint's
    duration, so together they use at most 1 / (1 + idleFactor) of the GUI thread however costly
    each paint becomes.
    """

    def __init__(self, idleFactor=2.0, clock=time.perf_counter):
        self.idleFactor = idleFactor
        self.clock = clock
        self.readyAt = -math.inf

    def spent(self, start, end):
        """Record a paint that ran from *start* to *end*, as read from self.clock."""
        self.readyAt = max(self.readyAt, end + self.idleFactor * (end - start))


_guiBudget = RepaintBudget()


class RepaintThrottle(Qt.QObject):
    """Calls fn(*args) with the newest submitted args, at most maxRate times per second.

    GUI thread only. A submission after an idle period paints on the next event-loop pass;
    submissions arriving sooner are merged into one paint at the end of the interval.
    Paints also wait until *budget* (by default one shared by all throttles) allows them, which
    keeps costly paints from saturating the GUI thread. A paint's cost includes the widget repaints
    it requests: pending UpdateRequest events are delivered before the paint ends, and no other
    posted events are. fn that draws into a QGraphicsScene should deliver the scene's own pending
    MetaCall events first, so the scene's repaint request is among them.
    If fn raises, the error is logged and submissions are ignored until the next cancel(), which
    docks call when a run ends: the one failure policy for partial results (see
    Manager.Task.reportPartialFailure).
    """

    def __init__(self, fn, maxRate=20.0, parent=None, budget=None):
        Qt.QObject.__init__(self, parent)
        self._fn = fn
        self._minInterval = 1.0 / maxRate
        self._budget = _guiBudget if budget is None else budget
        self._pending = None
        self._lastPaint = -math.inf
        self._failed = False
        self._timer = Qt.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.Qt.PreciseTimer)
        self._timer.timeout.connect(self._paint)

    def submit(self, *args):
        """Replace any pending repaint with fn(*args) and schedule it; ignored after a failure."""
        if self._failed:
            return
        self._pending = args
        if not self._timer.isActive():
            self._schedule()

    def cancel(self):
        """Drop the pending repaint, if any, and accept submissions again after a failure."""
        self._pending = None
        self._timer.stop()
        self._failed = False

    def isPending(self):
        return self._pending is not None

    def _wait(self):
        now = self._budget.clock()
        return max(0.0, self._lastPaint + self._minInterval - now, self._budget.readyAt - now)

    def _schedule(self):
        self._timer.start(int(math.ceil(self._wait() * 1000)))

    def _paint(self):
        if self._pending is None:
            return
        if self._wait() > 0:  # another throttle sharing the budget painted since scheduling
            self._schedule()
            return
        args, self._pending = self._pending, None
        clock = self._budget.clock
        self._lastPaint = clock()
        try:
            self._fn(*args)
            Qt.QCoreApplication.sendPostedEvents(None, Qt.QEvent.UpdateRequest)
        except Exception:
            self._failed = True
            logger.exception(f"Error in repaint {self._fn!r}; repaints off until cancel()")
        finally:
            self._budget.spent(self._lastPaint, clock())
