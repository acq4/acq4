"""Types for results that a task delivers, partially settled, while it is still running."""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from typing import Callable

from MetaArray import MetaArray

EMITTER_THREAD_PREFIX = "Task partial results"  # PartialResultEmitter thread names start with this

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


class PartialResultEmitter:
    """The thread that delivers a running task's partial results.

    Calls *emit()* once per wake: when notify() reports new data, or *interval* seconds after the
    previous wake, so components that do not notify (e.g. camera frames) are delivered too.
    emit() always runs on this one thread, so its calls never overlap.
    """

    def __init__(
        self, interval: float, emit: Callable[[], None], name: str = EMITTER_THREAD_PREFIX
    ):
        self._interval = interval
        self._emit = emit
        self._wake = threading.Event()
        self._stopRequested = threading.Event()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self):
        self._thread.start()

    def notify(self):
        """Wake the thread for an emission; any thread. Notifications before a wake merge into it."""
        self._wake.set()

    def stop(self, timeout=None) -> bool:
        """End the thread: no emit() starts after this; wait up to *timeout* s for one in progress.

        *timeout* None waits without limit. Returns False if the thread is still in emit() when the
        wait ends; it exits once emit() returns, and emit() should check stopRequested() before each
        step it must not take after stop(). Called from emit() itself (e.g. a handler that stops its
        task), it returns True without waiting.
        """
        self._stopRequested.set()
        self._wake.set()
        if threading.current_thread() is self._thread:
            return True
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def stopRequested(self) -> bool:
        """True once stop() was called."""
        return self._stopRequested.is_set()

    def _run(self):
        while True:
            self._wake.wait(self._interval)
            if self._stopRequested.is_set():
                return
            self._wake.clear()
            self._emit()


class PartialRun:
    """One run of a task's partial results: enabled devices and handlers, errors, settle specs, emitter.

    The task makes a new PartialRun per run, so an emitter that outlives its run (see stop())
    touches only this object. *tasks* is {devName: DeviceTask}; *handlers* are called with each
    emission. One failure policy for every thread hop (DAQ reader, emitter, GUI): the part that
    raised is disabled for the rest of the run on its first failure and reported once (report()).
    """

    def __init__(self, tasks, handlers):
        self._lock = threading.Lock()  # guards devs, handlers and errors
        self._devs = dict(tasks)  # devices whose partial results are enabled
        self._handlers = dict(enumerate(handlers))  # enabled handlers, in call order
        self.errors = []  # messages, as reported
        self.specs = None  # {devName: {component: SettleSpec}}, once the task collected them
        self.startTime = None  # the task's start time, for each emission's 'protocol' entry
        self._lastSettlement = None  # {devName: settlement()} of the last emission; emitter only
        self._emitter = None  # PartialResultEmitter, while start()ed
        self._abandoned = False  # stop() stopped waiting for the emitter

    def start(self, startTime, interval, name):
        """Start the emitter thread, delivering emissions every *interval* s or on notify()."""
        self.startTime = startTime
        self._emitter = PartialResultEmitter(interval, self.emit, name=name)
        self._emitter.start()

    def notify(self):
        """Wake the emitter, if running: a device acquired data. Any thread."""
        if self._emitter is not None:
            self._emitter.notify()

    def report(self, source, exc):
        """Log that partial results from *source* failed with *exc*, and append it to errors. Any thread."""
        msg = partialFailureMessage(source, exc)
        with self._lock:
            self.errors.append(msg)
        logger.error(msg, exc_info=exc)

    def _disable(self, enabled, key, source, exc):
        """Remove *key* from the *enabled* dict and report *exc* once, on its first failure."""
        with self._lock:
            first = enabled.pop(key, None) is not None
        if first:
            self.report(source, exc)

    def _stopped(self):
        return self._emitter is not None and self._emitter.stopRequested()

    def emit(self):
        """Collect the enabled devices' partial results and pass them to the enabled handlers.

        Runs on the emitter thread. Skipped when no device has a partial result or none's
        settlement changed since the last emission. Once stop() was called, no further device or
        handler is called.
        """
        result = {'protocol': {'startTime': self.startTime}}
        settlement = {}
        with self._lock:
            devs = list(self._devs.items())
        for devName, task in devs:
            if self._stopped():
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
        if not settlement or settlement == self._lastSettlement:
            return
        self._lastSettlement = settlement

        with self._lock:
            handlers = list(self._handlers.items())
        for key, fn in handlers:
            if self._stopped():
                return
            try:
                fn(result)
            except Exception as exc:
                self._disable(self._handlers, key, f"handler {fn!r}", exc)

    def stop(self, timeout):
        """Stop the emitter, if any, waiting up to *timeout* s for a call in progress.

        Returns at once on the emitter thread itself. An emitter still busy after the wait (a hung
        handler or device) is reported once and left behind: it calls nothing more once that call
        returns. Device tasks must tolerate that call overlapping their getResult().
        """
        emitter = self._emitter
        if emitter is None or self._abandoned or emitter.stop(timeout):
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
