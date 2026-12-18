"""A DAQ-backed device task's result buffer, filled with settled values while the task runs."""

from typing import Callable, NamedTuple, Optional, Protocol

import numpy as np

from MetaArray import MetaArray, axis
from acq4.util.partial_results import Settlement


class DaqTask(Protocol):
    """The DAQ device task interface that ResultAccumulator reads; acq4.devices.NiDAQ's Task
    implements it.

    *channel* is a channel name as passed to the task's addChannel(). Calls must not overlap each
    other or the task's stop().
    """

    def channelLayout(self, channel):
        """Return *channel*'s getData() output length, rate and dtype (a ChannelLayout); valid after
        configure().
        """

    def readAvailable(self):
        """Read the input samples acquired since the last read, without waiting, and settle the
        values they complete.

        Does nothing before start() or after getData().
        """

    def settledData(self, channel):
        """Return a view of *channel*'s leading getData() values that are settled; reads nothing.

        Settled values are final: later calls return the same values, possibly followed by more.
        """

    def getData(self, channel):
        """Return {'data': all of *channel*'s values, 'info': dict}; call once the task is stopped.

        Settles every value, so settledData() then returns the whole record.
        """


class ResultColumn(NamedTuple):
    """One channel (row) of a device task's result."""

    name: str
    units: Optional[str]
    daqTask: DaqTask
    channel: str  # DAQ channel name, as passed to daqTask.addChannel(), getData() and settledData()
    mapping: Callable  # fn(daqData) -> data in device units; pointwise


class ResultAccumulator:
    """One run's result of a DAQ device task: one buffer, rows = columns in device units.

    Values are copied in once, as the DAQ tasks settle them, mapped to device units; they are
    never rewritten. partialResult() and getResult() wrap the buffer without copying it: partial
    results are read-only views (see DeviceTask.partialResult); the final result is writable.

    Calls must not overlap; any thread may make them.

    Parameters
    ----------
    columns : list of ResultColumn
        The result's rows, in order. Their DAQ tasks must be configured, so that their channel
        layouts are known; the buffer is allocated here.

    Raises
    ------
    ValueError
        If the columns' DAQ channels have different lengths.
    """

    def __init__(self, columns):
        self._cols = list(columns)
        # each DAQ task once, in column order: partialResult() reads each one once per call
        self._daqTasks = list({id(col.daqTask): col.daqTask for col in self._cols}.values())
        self._filled = [0] * len(self._cols)  # per row: number of leading values copied in
        self._buffer = None  # (len(_cols), nSamples) array, if there are columns
        self._readOnly = None  # read-only view of _buffer, for partial results
        self._timeValues = None
        if not self._cols:
            return
        layouts = [col.daqTask.channelLayout(col.channel) for col in self._cols]
        lengths = {layout.numOutput for layout in layouts}
        if len(lengths) != 1:
            raise ValueError(f"channels have different lengths {sorted(lengths)}")
        n = lengths.pop()
        dtype = np.result_type(
            *[
                np.asarray(col.mapping(np.zeros(1, dtype=layout.dtype))).dtype
                for col, layout in zip(self._cols, layouts)
            ]
        )
        self._buffer = np.empty((len(self._cols), n), dtype=dtype)
        self._readOnly = self._buffer.view()
        self._readOnly.flags.writeable = False
        self._timeValues = np.linspace(0, float(n - 1) / float(layouts[0].rate), n)

    def _axes(self, n=None):
        """Return new Channel and Time axes for a result wrapping the buffer, or its first *n*
        samples.
        """
        return [
            axis(name='Channel', cols=[(col.name, col.units) for col in self._cols]),
            axis(name='Time', units='s', values=self._timeValues[:n]),
        ]

    def _fill(self):
        """Copy each column's values settled since the last call into the buffer, mapped to device
        units.
        """
        for row, col in enumerate(self._cols):
            settled = col.daqTask.settledData(col.channel)
            prev, n = self._filled[row], len(settled)
            if n > prev:
                self._buffer[row, prev:n] = col.mapping(settled[prev:n])
                self._filled[row] = n

    def partialResult(self):
        """Read the DAQ tasks' newly acquired samples, without waiting for more, and return the
        result settled so far.

        Each DAQ task is read once (its readAvailable()), so all columns from one DAQ task are
        settled to the same sample.

        Returns
        -------
        MetaArray or None
            A read-only MetaArray over the buffer, or None if there are no columns. Its
            ``settlement`` attribute is a Settlement of each column's settled samples. Its info
            holds only the Channel and Time axes; values past each column's settlement are
            undefined.
        """
        if not self._cols:
            return None
        for daqTask in self._daqTasks:
            daqTask.readAvailable()
        self._fill()
        result = MetaArray(self._readOnly, info=self._axes() + [{}])
        result.settlement = Settlement({col.name: n for col, n in zip(self._cols, self._filled)})
        return result

    def getResult(self, buildInfo):
        """Return the completed result; call once the DAQ tasks are stopped.

        daqTask.getData() settles each column to its full length; the buffer is then filled with
        only the values not yet in it. If a DAQ task was stopped early (Manager.Task.stopEarly),
        its getData() returns only the samples acquired, and the result is every column's first n
        samples, n the shortest column's length: a view of the buffer, whose values do not change.

        Parameters
        ----------
        buildInfo : callable
            fn(infos) -> dict, the result's metadata (info[-1]), where *infos* is
            {name: daqTask.getData() result's 'info'}, in column order. Each info carries
            'validSamples': the number of samples at the start of the record that hold recorded
            data.

        Returns
        -------
        MetaArray or None
            A new writable MetaArray over the buffer (or its first n samples) at each call, or None
            if there are no columns. Its ``settlement`` attribute is a complete Settlement.

        Raises
        ------
        RuntimeError
            If a column is still not fully settled after getData().
        """
        if not self._cols:
            return None
        infos = {}
        n = self._buffer.shape[1]
        for col in self._cols:
            res = col.daqTask.getData(col.channel)
            res['info']['validSamples'] = int(len(res['data']))
            infos[col.name] = res['info']
            n = min(n, len(res['data']))
        self._fill()
        for col, filled in zip(self._cols, self._filled):
            if filled < n:
                raise RuntimeError(
                    f"DAQ column {col.name!r} is settled to {filled} of {n} samples after getData()"
                )
        if n == self._buffer.shape[1]:
            result = MetaArray(self._buffer, info=self._axes() + [buildInfo(infos)])
        else:
            result = MetaArray(self._buffer[:, :n], info=self._axes(n) + [buildInfo(infos)])
        result.settlement = Settlement(
            dict.fromkeys([col.name for col in self._cols], n), complete=True
        )
        return result


def channelRow(result, name):
    """Return channel *name*'s samples in a DAQ device task's *result* as a plain ndarray view, not
    a copy.

    Use it on paths that run per partial result or per repaint: result[name] and
    result['Channel': name] build a MetaArray whose info copies the Time axis values, a full-length
    copy each call.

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
    """
    return result.asarray()[result.listColumns('Channel').index(name)]
