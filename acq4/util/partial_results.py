"""Partial results of a running task: SettlementMixin and TaskResultArray describe how much of a result is final."""

from __future__ import annotations

from MetaArray import MetaArray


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

