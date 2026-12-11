"""Types for results that a task delivers, partially settled, while it is still running."""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Callable

from MetaArray import MetaArray

EMITTER_THREAD_PREFIX = "Task partial results"  # PartialResultEmitter thread names start with this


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
        """True for a task's final result; False for a partial result."""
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
