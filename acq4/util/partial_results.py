"""Partial results of a running task: Settlement describes how much of a result is final."""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping, Optional


class Settlement:
    """How much of a task result is settled (final): settled values per component, and completeness.

    Every partial result holds one as its ``settlement`` attribute (see
    DeviceTask.partialResult); a final result may hold a complete one, but need not. Components
    are channel names for DAQ devices, 'frames' for cameras. A Settlement never changes, so it may
    be kept and read from any thread.

    Parameters
    ----------
    counts : mapping of str to int, optional
        {component: number of settled values}; copied. Default: nothing settled.
    complete : bool
        True only when the result is a task's final result; False for every partial result.
    """

    __slots__ = ('_counts', '_complete')

    def __init__(self, counts: Optional[Mapping[str, int]] = None, complete: bool = False):
        self._counts = MappingProxyType({c: int(n) for c, n in (counts or {}).items()})
        self._complete = bool(complete)

    @property
    def counts(self) -> Mapping[str, int]:
        """Read-only {component: number of settled values}; unlisted components have none."""
        return self._counts

    def isComplete(self) -> bool:
        """Return whether this was made complete, which only a final result's Settlement is; False
        for every partial result.
        """
        return self._complete

    def __eq__(self, other):
        """Return True if *other* is a Settlement with the same counts and completeness."""
        if not isinstance(other, Settlement):
            return NotImplemented
        return self._complete == other._complete and self._counts == other._counts

    def __hash__(self):
        """Return a hash consistent with __eq__."""
        return hash((frozenset(self._counts.items()), self._complete))

    def __repr__(self):
        """Return e.g. ``Settlement({'primary': 250}, complete=False)``."""
        return f"Settlement({dict(self._counts)!r}, complete={self._complete})"
