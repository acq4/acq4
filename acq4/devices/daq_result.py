"""A DAQ-backed device task's result buffer, filled with settled values while the task runs."""

from typing import Callable, NamedTuple, Optional

import numpy as np

from MetaArray import MetaArray, axis
from acq4.util.partial_results import Settlement


class ResultColumn(NamedTuple):
    """One channel (row) of a device task's result."""

    name: str
    units: Optional[str]
    daqTask: object  # NiDAQ.Task
    channel: str  # DAQ channel name, as passed to daqTask.addChannel() and getData()
    mapping: Callable  # fn(daqData) -> data in device units; pointwise


class ResultAccumulator:
    """A DAQ device task's result: one buffer per run, rows = columns in device units.

    Values are copied in once, as the DAQ tasks settle them (settledData()), mapped to device
    units; they are never rewritten. partialResult() and getResult() wrap the buffer without
    copying it, so a partial result's settled values never change.

    Calls must not overlap; any thread may make them.

    Parameters
    ----------
    columns : callable
        fn() -> [ResultColumn, ...] in result row order; called once per run, when the buffer is
        first needed (partialResult() or getResult()). It may raise if the task cannot produce a
        result.
    buildInfo : callable
        fn(infos) -> dict, the result's metadata (info[-1]), where *infos* is
        {name: daqTask.getData() result's 'info'}, in column order. Each info carries
        'validSamples': the number of samples at the start of the record that hold recorded data.
    """

    def __init__(self, columns, buildInfo):
        self._columns = columns
        self._buildInfo = buildInfo
        self.reset()

    def reset(self):
        """Forget the previous run's result; the next call allocates a new buffer."""
        self._cols = None  # [ResultColumn] for this run, once allocated
        self._buffer = None  # (len(_cols), nSamples) array
        self._filled = []  # per row: number of leading values copied in
        self._timeValues = None

    def _runColumns(self):
        """Return this run's columns, allocating the buffer at the first call."""
        if self._cols is None:
            cols = list(self._columns())
            if cols:
                layouts = [col.daqTask.channelLayout(col.channel) for col in cols]
                lengths = {layout.numOutput for layout in layouts}
                if len(lengths) != 1:
                    raise ValueError(f"channels have different lengths {sorted(lengths)}")
                n = lengths.pop()
                dtype = np.result_type(
                    *[
                        np.asarray(col.mapping(np.zeros(1, dtype=layout.dtype))).dtype
                        for col, layout in zip(cols, layouts)
                    ]
                )
                self._buffer = np.empty((len(cols), n), dtype=dtype)
                self._filled = [0] * len(cols)
                self._timeValues = np.linspace(0, float(n - 1) / float(layouts[0].rate), n)
            self._cols = cols
        return self._cols

    def _axes(self):
        """Return new Channel and Time axes for a result wrapping the buffer."""
        return [
            axis(name='Channel', cols=[(col.name, col.units) for col in self._cols]),
            axis(name='Time', units='s', values=self._timeValues),
        ]

    def _fill(self):
        """Copy each column's newly settled values into the buffer, mapped to device units."""
        for row, col in enumerate(self._cols):
            settled = col.daqTask.settledData(col.channel)
            prev, n = self._filled[row], len(settled)
            if n > prev:
                self._buffer[row, prev:n] = col.mapping(settled[prev:n])
                self._filled[row] = n

    def partialResult(self):
        """Return the result settled as far as the DAQ tasks are, without waiting for them.

        Returns
        -------
        MetaArray or None
            A MetaArray over the buffer, or None if there are no columns. Its ``settlement``
            attribute is a Settlement of each column's settled samples. Its info holds only the
            Channel and Time axes; values past each column's settlement are undefined.
        """
        cols = self._runColumns()
        if not cols:
            return None
        self._fill()
        result = MetaArray(self._buffer, info=self._axes() + [{}])
        result.settlement = Settlement({col.name: n for col, n in zip(cols, self._filled)})
        return result

    def getResult(self):
        """Return the completed result; call once the DAQ tasks are stopped.

        daqTask.getData() settles each column to its full length; the buffer is then filled from
        settledData() with only the values not yet in it.

        Returns
        -------
        MetaArray or None
            A new MetaArray over the buffer at each call, or None if there are no columns. Its
            ``settlement`` attribute is a complete Settlement.

        Raises
        ------
        RuntimeError
            If a column is still not fully settled after getData().
        """
        cols = self._runColumns()
        if not cols:
            return None
        infos = {}
        for col in cols:
            res = col.daqTask.getData(col.channel)
            res['info']['validSamples'] = int(len(res['data']))
            infos[col.name] = res['info']
        self._fill()
        n = self._buffer.shape[1]
        for col, filled in zip(cols, self._filled):
            if filled != n:
                raise RuntimeError(
                    f"DAQ column {col.name!r} is settled to {filled} of {n} samples after getData()"
                )
        result = MetaArray(self._buffer, info=self._axes() + [self._buildInfo(infos)])
        result.settlement = Settlement(dict.fromkeys([col.name for col in cols], n), complete=True)
        return result


def channelRow(result, name):
    """Return channel *name*'s samples in a DAQ device task's *result* as a plain ndarray view, not a copy.

    Parameters
    ----------
    result : MetaArray
        A result with a Channel axis first, e.g. from ResultAccumulator.partialResult().
    name : str
        A column name of the Channel axis; ValueError if there is none.

    Returns
    -------
    ndarray
        Row *name* of ``result.asarray()``.

    For paths that run per partial result or per repaint: result[name] and result['Channel': name]
    build a MetaArray whose info copies the Time axis values, a full-length copy each call.
    """
    return result.asarray()[result.listColumns('Channel').index(name)]
