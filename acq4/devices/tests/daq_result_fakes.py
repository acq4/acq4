"""A fake NI-DAQ device task, and DAQ device results built from it by a real ResultAccumulator."""

import numpy as np

from acq4.devices.NiDAQ.accumulator import ChannelLayout
from acq4.devices.daq_result import ResultAccumulator, ResultColumn


class FakeDaqTask:
    """The parts of an NI-DAQ device task that ResultAccumulator uses, over one record per channel
    whose settled prefix the test sets by hand in *settled* ({channel: count}).

    Parameters
    ----------
    records : dict
        {channel: ndarray}, each channel's whole record; all the same length.
    rate : float
        The sample rate (Hz).
    finalizes : bool
        Whether getData() settles the channel's whole record, as the real task does once stopped.
    """

    def __init__(self, records, rate, finalizes=True):
        self.records = dict(records)
        self.rate = rate
        self.finalizes = finalizes
        self.settled = dict.fromkeys(self.records, 0)
        self.readCalls = 0  # number of readAvailable() calls

    def channelLayout(self, channel):
        """Return the ChannelLayout of *channel*'s record."""
        record = self.records[channel]
        return ChannelLayout(len(record), self.rate, record.dtype)

    def readAvailable(self):
        """Count the call in readCalls; the test settles channels by hand instead."""
        self.readCalls += 1

    def settledData(self, channel):
        """Return the settled prefix of *channel*'s record."""
        return self.records[channel][: self.settled[channel]]

    def getData(self, channel):
        """Return {'data', 'info'} for *channel*'s whole record, settling it all first if
        *finalizes*.
        """
        if self.finalizes:
            self.settled[channel] = len(self.records[channel])
        return {'data': self.records[channel], 'info': {}}


class FakeDaqRun:
    """One run's DAQ device result: a real ResultAccumulator over a FakeDaqTask, with a column per
    channel whose values in device units are the records' values.

    Parameters
    ----------
    records : dict
        {channel: ndarray}, as for FakeDaqTask, in result row order.
    rate : float
        The sample rate (Hz).
    units : str or None
        Every column's units.
    info : dict or None
        The final result's info (info[-1]); None for {'DAQ': ResultAccumulator's per-channel infos}.
    """

    def __init__(self, records, rate, units='V', info=None):
        self.daqTask = FakeDaqTask(records, rate)
        columns = [
            ResultColumn(ch, units, self.daqTask, ch, np.asarray) for ch in self.daqTask.records
        ]
        self.accumulator = ResultAccumulator(columns)
        self._buildInfo = lambda infos: {'DAQ': infos} if info is None else info

    def partial(self, **settled):
        """Return the partial result once each channel named in *settled* is settled to its count.

        A channel's count must never be less than at a previous call.
        """
        self.daqTask.settled.update(settled)
        return self.accumulator.partialResult()

    def final(self):
        """Return the final result: every channel settled."""
        return self.accumulator.getResult(self._buildInfo)
