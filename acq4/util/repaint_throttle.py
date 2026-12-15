"""Rate-limited repainting that keeps only the newest pending request."""

import math
import time

from acq4.util import Qt

MAX_REPAINT_RATE = 20.0  # default RepaintThrottle maxRate: repaints per second


class RepaintBudget:
    """GUI-thread time shared by the throttles whose paints compete for it.

    Charged with the time of the throttles' calls and of the Paint events of the widgets passed to
    chargePaintsOf(). Each charged span of duration d pushes the time at which the throttles may
    paint again idleFactor * d past the later of that span's end and the previous ready time, so
    together the charged work uses at most about 1 / (1 + idleFactor) of the GUI thread however
    costly it becomes.
    """

    def __init__(self, idleFactor=2.0, clock=time.perf_counter):
        self.idleFactor = idleFactor
        self.clock = clock
        self.readyAt = -math.inf
        self._paintTimer = None

    def spent(self, start, end):
        """Charge GUI-thread work that ran from *start* to *end*, as read from self.clock."""
        self.readyAt = max(self.readyAt, end) + self.idleFactor * (end - start)

    def chargePaintsOf(self, widget):
        """Charge the time *widget* spends handling its Paint events, from now on. GUI thread only.

        For widgets that throttled calls make repaint; a QAbstractScrollArea (e.g. a
        QGraphicsView) paints in its viewport(), so pass that. Event filters installed on *widget*
        after this call see each of its Paint events twice (see _PaintTimer).
        """
        if self._paintTimer is None:
            self._paintTimer = _PaintTimer(self)
        widget.installEventFilter(self._paintTimer)


class _PaintTimer(Qt.QObject):
    """Event filter that delivers each Paint event of the widgets it watches itself, timing it.

    Qt has no hook after an event's delivery, so the filter re-sends the event to its widget and
    times that call. The re-send goes through every filter on the widget again: a filter installed
    after this one (Qt activates those first) sees each Paint event twice.
    """

    def __init__(self, budget):
        Qt.QObject.__init__(self)
        self._budget = budget
        self._delivering = set()  # ids of watched widgets whose Paint event is being delivered

    def eventFilter(self, obj, ev):
        if ev.type() != Qt.QEvent.Paint or id(obj) in self._delivering:
            return False
        self._delivering.add(id(obj))
        start = self._budget.clock()
        try:
            Qt.QCoreApplication.sendEvent(obj, ev)  # passes through this filter, then on to obj
        finally:
            self._delivering.discard(id(obj))
            self._budget.spent(start, self._budget.clock())
        return True


class RepaintThrottle(Qt.QObject):
    """Calls fn(*args) with the newest submitted args, at most maxRate times per second.

    GUI thread only. A submission after an idle period paints on the next event-loop pass;
    submissions arriving sooner are merged into one paint at the end of the interval.
    Paints also wait until *budget* allows them, which keeps costly paints from saturating the GUI
    thread. The budget is charged with each call of fn; charge the repaints fn causes by passing
    the repainted widgets to budget.chargePaintsOf(). Errors raised by fn propagate.
    """

    def __init__(self, fn, budget, maxRate=MAX_REPAINT_RATE, parent=None):
        Qt.QObject.__init__(self, parent)
        self._fn = fn
        self._minInterval = 1.0 / maxRate
        self._budget = budget
        self._pending = None
        self._lastPaint = -math.inf
        self._timer = Qt.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.Qt.PreciseTimer)
        self._timer.timeout.connect(self._paint)

    def submit(self, *args):
        """Replace any pending repaint with fn(*args) and schedule it."""
        self._pending = args
        if not self._timer.isActive():
            self._schedule()

    def cancel(self):
        """Drop the pending repaint, if any."""
        self._pending = None
        self._timer.stop()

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
        if self._wait() > 0:  # the budget was charged since scheduling
            self._schedule()
            return
        args, self._pending = self._pending, None
        clock = self._budget.clock
        self._lastPaint = clock()
        try:
            self._fn(*args)
        finally:
            self._budget.spent(self._lastPaint, clock())
