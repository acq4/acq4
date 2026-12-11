"""A DAQ-backed device task's result buffer, filled with settled values while the task runs."""

import threading
from typing import Callable, NamedTuple, Optional

import numpy as np

from MetaArray import axis
from acq4.util.partial_results import TaskResultArray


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
    copying it, so a partial result's settled part equals the final values bit for bit.

    *columns* is fn() -> [ResultColumn, ...] in result row order; it is called once per run, when
    the buffer is first needed (settleSpecs(), which the parent Task calls on its own thread
    before any partial result, or getResult()), and may raise if the task cannot produce a
    result. *buildInfo* is fn(infos) -> dict, the result's metadata (info[-1]), where *infos* is
    {name: daqTask.getData() result's 'info'}, in column order. Each info carries 'validSamples',
    public stored metadata: the number of valid samples in the record, currently always the full
    record.

    Any thread may call any method: partialResult() runs on the parent Task's emitter thread, and
    a call the Task stopped waiting for may still be running during getResult() or reset(); a
    lock serializes them.
    """

    def __init__(self, columns, buildInfo):
        self._columns = columns
        self._buildInfo = buildInfo
        self._lock = threading.Lock()  # guards the run's buffer and fill state
        with self._lock:
            self._reset()

    def reset(self):
        """Forget the previous run's result; the next call allocates a new buffer."""
        with self._lock:
            self._reset()

    def _reset(self):
        self._cols = None  # [ResultColumn] for this run, once allocated
        self._buffer = None  # (len(_cols), nSamples) array
        self._filled = []  # per row: number of leading values copied in
        self._timeValues = None

    def _allocate(self):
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

    def settleSpecs(self):
        """Return {column name: SettleSpec} for columns recorded from DAQ input channels.

        Allocates this run's buffer if not yet done: call after the DAQ tasks are configured.
        """
        specs = {}
        with self._lock:
            cols = self._allocate()
        for col in cols:
            spec = col.daqTask.channelLayout(col.channel).settleSpec
            if spec is not None:
                specs[col.name] = spec
        return specs

    def partialResult(self):
        """Return a TaskResultArray over the buffer, settled as far as the DAQ tasks are, or None without columns.

        Its info holds only the Channel and Time axes; values past each column's settlement are undefined.
        """
        with self._lock:
            cols = self._allocate()
            if not cols:
                return None
            self._fill()
            settled = {col.name: n for col, n in zip(cols, self._filled)}
            return TaskResultArray(self._buffer, info=self._axes() + [{}], settled=settled)

    def getResult(self):
        """Return the completed result, or None if there are no columns.

        Call once the DAQ tasks are stopped. daqTask.getData() settles each column to its full
        length; the buffer is then filled from settledData() with only the values not yet in it.
        Raises RuntimeError if a column is still not fully settled. Each call returns a new
        TaskResultArray over the same buffer.
        """
        with self._lock:
            cols = self._allocate()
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
            return TaskResultArray(
                self._buffer,
                info=self._axes() + [self._buildInfo(infos)],
                settled={col.name: n for col in cols},
                complete=True,
            )
