"""Partial results of a running task: their types, and the per-run thread that delivers them.

SettleSpec, SettlementMixin and TaskResultArray describe how much of a result is final.
PartialRun is one run's emitter thread with the one failure policy for partial results; every
failure message is worded by partialFailureMessage().
"""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass

from MetaArray import MetaArray

EMITTER_THREAD_PREFIX = "Task partial results"  # PartialRun emitter thread names start with this

logger = logging.getLogger(__name__)


def partialFailureMessage(source, exc) -> str:
    """Return the one message reporting that partial results from *source* failed with *exc*."""
    return f"Partial results from {source} disabled for this run: {exc!r}"


@dataclass(frozen=True)
class SettleSpec:
    """Declared settling delay of one result component.

    delay: seconds behind the acquisition edge at which values become final; math.inf means
        the component does not settle until the task ends.
    reason: short human-readable cause, e.g. "10x mean downsampling".
    """

    delay: float
    reason: str = ''

    def __post_init__(self):
        if not self.delay >= 0:
            raise ValueError(f"SettleSpec delay must be >= 0 (got {self.delay!r})")

    @property
    def updates(self) -> bool:
        """True if the component settles during the run (finite delay)."""
        return math.isfinite(self.delay)


class SettlementMixin:
    """How much of a result object is settled (final), fixed when the object is made.

    Components are channel names for DAQ devices, 'frames' for cameras. A partial result is a
    snapshot: its settlement never changes, and only the settled values of each component may be
    read; they never change either, so the object may be kept and read from any thread.
    """

    def _initSettlement(self, settled=None, complete=False) -> None:
        """Set {component: number of settled values} and whether the result is complete."""
        self._settled = {c: int(n) for c, n in (settled or {}).items()}
        self._complete = bool(complete)

    def settlement(self) -> dict[str, int]:
        """Return a copy of {component: number of settled values}."""
        return dict(self._settled)

    def isComplete(self) -> bool:
        """Public API: True only for a task's final result; False for every partial result."""
        return self._complete


class TaskResultArray(SettlementMixin, MetaArray):
    """MetaArray returned by DAQ-backed device tasks, as partial and as final results.

    Constructed like MetaArray, plus *settled* ({column name: settled samples}) and *complete*.
    Partial and final results of one run may wrap the same buffer. Slicing, copy() and arithmetic
    return plain MetaArray.
    """

    def __init__(self, *args, settled=None, complete=False, **kwargs):
        MetaArray.__init__(self, *args, **kwargs)
        self._initSettlement(settled, complete)

    def row(self, name):
        """Return channel *name*'s samples as a plain ndarray view (a row of axis 0), not a copy.

        For paths that run per emission or per repaint: result[name] and result['Channel': name]
        build a MetaArray whose info copies the Time axis values, a full-length copy each call.
        """
        return self.asarray()[self.listColumns('Channel').index(name)]


class PartialRun:
    """One run of a task's partial results: its emitter thread, enabled devices, handlers, errors.

    The task makes a new PartialRun per run, so an emitter thread that outlives its run (see
    stop()) touches only this object. *tasks* is {devName: DeviceTask}; *handlers* are called with
    each emission. One failure policy for every thread hop (DAQ reader, emitter, GUI): the part
    that raised is disabled for the rest of the run on its first failure and reported once
    (report()).
    """

    def __init__(self, tasks, handlers):
        self._lock = threading.Lock()  # guards devs, handlers, errors and abandoned
        self._devs = dict(tasks)  # devices whose partial results are enabled
        self._handlers = dict(enumerate(handlers))  # enabled handlers, in call order
        self.errors = []  # messages, as reported
        self.specs = None  # {devName: {component: SettleSpec}}, once the task collected them
        self.startTime = None  # the task's start time, for each emission's 'protocol' entry
        self._lastSettlement = None  # {devName: settlement()} of the last emission; emitter only
        self._lastErrorCount = 0  # len(errors) at the last emission; emitter only
        self._wake = threading.Event()  # set by notify(), report() and stop()
        self._stopRequested = threading.Event()
        self._thread = None  # the emitter thread, once start()ed
        self._abandoned = False  # stop() stopped waiting for the emitter thread

    def start(self, startTime, interval, name=EMITTER_THREAD_PREFIX):
        """Start the emitter thread, which calls emit() once per wake.

        It wakes on notify() and report(), and *interval* s after its previous wake, so components
        that do not notify (e.g. camera frames) are delivered too. Wakes during an emission merge
        into one more. emit() runs only on this thread, so its calls never overlap.
        """
        self.startTime = startTime
        self._thread = threading.Thread(target=self._run, args=(interval,), name=name, daemon=True)
        self._thread.start()

    def _run(self, interval):
        while True:
            self._wake.wait(interval)
            if self._stopRequested.is_set():
                return
            self._wake.clear()
            self.emit()

    def notify(self):
        """Wake the emitter thread: a device acquired data. Any thread."""
        self._wake.set()

    def report(self, source, exc):
        """Log that partial results from *source* failed with *exc*; record it and wake the emitter.

        Any thread. The wake sends the error out with an emission even when the failure stops
        every device from settling further.
        """
        msg = partialFailureMessage(source, exc)
        with self._lock:
            self.errors.append(msg)
        self._wake.set()
        logger.error(msg, exc_info=exc)

    def _disable(self, enabled, key, source, exc):
        """Remove *key* from the *enabled* dict and report *exc* once, on its first failure."""
        with self._lock:
            first = enabled.pop(key, None) is not None
        if first:
            self.report(source, exc)

    def emit(self):
        """Collect the enabled devices' partial results and pass them to the enabled handlers.

        Runs on the emitter thread. Skipped unless some device's settlement changed or an error
        was reported since the last emission; one sent for errors alone may hold only 'protocol'.
        Once stop() was called, no further device or handler is called.
        """
        result = {'protocol': {'startTime': self.startTime}}
        settlement = {}
        with self._lock:
            devs = list(self._devs.items())
        for devName, task in devs:
            if self._stopRequested.is_set():
                return
            try:
                devResult = task.partialResult()
                if devResult is None:
                    continue
                settlement[devName] = devResult.settlement()
            except Exception as exc:
                self._disable(self._devs, devName, f"device '{devName}'", exc)
                continue
            result[devName] = devResult
        with self._lock:
            nErrors = len(self.errors)
        settled = settlement and settlement != self._lastSettlement
        if not settled and nErrors == self._lastErrorCount:
            return
        self._lastSettlement = settlement
        self._lastErrorCount = nErrors

        with self._lock:
            handlers = list(self._handlers.items())
        for key, fn in handlers:
            if self._stopRequested.is_set():
                return
            try:
                fn(result)
            except Exception as exc:
                self._disable(self._handlers, key, f"handler {fn!r}", exc)

    def stop(self, timeout):
        """Stop the emitter thread: no emission starts after this; wait *timeout* s for one under way.

        Returns at once when there is no thread, and on the emitter thread itself (e.g. a handler
        stopping its task). A thread still busy after the wait (a hung handler or device) is
        reported once and left behind: it calls nothing more once that call returns. Device tasks
        must tolerate that call overlapping their getResult().
        """
        self._stopRequested.set()
        self._wake.set()
        thread = self._thread
        if thread is None or thread is threading.current_thread() or self._abandoned:
            return
        thread.join(timeout)
        if not thread.is_alive():
            return
        with self._lock:
            first = not self._abandoned
            self._abandoned = True
        if first:
            exc = TimeoutError(
                f"a partial-result handler or device did not return within {timeout:g} s;"
                " the task was stopped without waiting for it"
            )
            self.report("the emitter thread", exc)
