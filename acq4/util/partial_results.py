"""Partial results of a running task: their types, and the per-run thread that delivers them.

SettlementMixin and TaskResultArray describe how much of a result is final. PartialRun is one
run's emitter thread.
"""

from __future__ import annotations

import logging
import threading

from MetaArray import MetaArray

EMITTER_THREAD_PREFIX = "Task partial results"  # PartialRun emitter thread names start with this

logger = logging.getLogger(__name__)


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
    """One run of a task's partial results: its emitter thread, and the devices and handlers it calls.

    The task makes a new PartialRun per run, so an emitter thread that outlives its run (see
    stop()) touches only this object. *tasks* is {devName: DeviceTask}; *handlers* are called with
    each emission. An exception from a device or handler is logged and ends the emitter thread:
    the run gets no further partial results, and its final result is unaffected.
    """

    def __init__(self, tasks, handlers):
        self._tasks = dict(tasks)
        self._handlers = list(handlers)
        self.startTime = None  # the task's start time, for each emission's 'protocol' entry
        self._lastSettlement = None  # {devName: settlement()} of the last emission; emitter only
        self._wake = threading.Event()  # set by notify() and stop()
        self._stopRequested = threading.Event()
        self._thread = None  # the emitter thread, once start()ed

    def start(self, startTime, interval, name=EMITTER_THREAD_PREFIX):
        """Start the emitter thread, which calls emit() once per wake.

        It wakes on notify(), and *interval* s after its previous wake, so components that do not
        notify (e.g. camera frames) are delivered too. Wakes during an emission merge into one
        more. emit() runs only on this thread, so its calls never overlap.
        """
        self.startTime = startTime
        self._thread = threading.Thread(target=self._run, args=(interval,), name=name, daemon=True)
        self._thread.start()

    def _run(self, interval):
        try:
            while True:
                self._wake.wait(interval)
                if self._stopRequested.is_set():
                    return
                self._wake.clear()
                self.emit()
        except Exception:
            logger.exception("Partial results stopped for this run")

    def notify(self):
        """Wake the emitter thread: a device acquired data. Any thread."""
        self._wake.set()

    def emit(self):
        """Collect the devices' partial results and pass them to the handlers.

        Runs on the emitter thread. Skipped unless some device's settlement changed since the last
        emission. Once stop() was called, no further device or handler is called.
        """
        result = {'protocol': {'startTime': self.startTime}}
        settlement = {}
        for devName, task in self._tasks.items():
            if self._stopRequested.is_set():
                return
            devResult = task.partialResult()
            if devResult is not None:
                settlement[devName] = devResult.settlement()
                result[devName] = devResult
        if not settlement or settlement == self._lastSettlement:
            return
        self._lastSettlement = settlement

        for fn in self._handlers:
            if self._stopRequested.is_set():
                return
            fn(result)

    def stop(self, timeout):
        """Stop the emitter thread: no emission starts after this; wait *timeout* s for one under way.

        Returns at once when there is no thread, and on the emitter thread itself (e.g. a handler
        stopping its task). A thread still busy after the wait (a hung handler or device) is
        logged and left behind: it calls nothing more once that call returns. Device tasks must
        tolerate that call overlapping their getResult().
        """
        self._stopRequested.set()
        self._wake.set()
        thread = self._thread
        if thread is None or thread is threading.current_thread():
            return
        self._thread = None
        thread.join(timeout)
        if thread.is_alive():
            logger.error(
                "A partial-result handler or device did not return within %g s;"
                " the task was stopped without waiting for it", timeout
            )
