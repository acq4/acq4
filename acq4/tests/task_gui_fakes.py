"""Shared stand-ins for device task dock tests."""

import gc

import numpy as np

from MetaArray import MetaArray

from acq4.devices.daq_result import channelRow
from acq4.util import Qt
from acq4.util.partial_results import Settlement


class FakeTaskRunner(Qt.QObject):
    """The parts of TaskRunner a device task dock uses.

    *devices* maps device names to the docks getDevice() returns (None for others); *params* holds
    the task parameters getParam() returns.
    """

    sigTaskSequenceStarted = Qt.Signal(object)
    sigTaskStarted = Qt.Signal(object)
    sigTaskFinished = Qt.Signal()
    sigTaskPaused = Qt.Signal()
    sigTaskChanged = Qt.Signal(object, object)

    def __init__(self, devices=None, params=None):
        Qt.QObject.__init__(self)
        self.devices = dict(devices or {})
        self.params = dict(params or {})

    def getDevice(self, name):
        return self.devices.get(name)

    def getParam(self, name):
        return self.params[name]


class FakeDaqDevice:
    """The parts of a DAQGeneric device its task dock uses; *config* is its channel config."""

    def __init__(self, name, config):
        self._name = name
        self._DGConfig = config

    def name(self):
        return self._name

    def getDAQName(self, ch):
        return 'DAQ'


def dockResult(data, channels, rate, settled=None, complete=False, info=None):
    """A partial (or, if *complete*, final) DAQ result over *data*, one row per channel.

    *settled* maps channels to settled sample counts (others 0; all for a final result); *info*
    is the result's extra info dict.
    """
    n = data.shape[1]
    counts = {ch: n if complete else (settled or {}).get(ch, 0) for ch in channels}
    axes = [
        {'name': 'Channel', 'cols': [{'name': ch, 'units': 'V'} for ch in channels]},
        {'name': 'Time', 'units': 's', 'values': np.arange(n) / rate},
        {'DAQ': {}} if info is None else info,
    ]
    result = MetaArray(data, info=axes)
    result.settlement = Settlement(counts, complete)
    return result


def assertShowsSettled(curve, result, ch, n):
    """Assert *curve* holds the first *n* samples of channel *ch* of the DAQ *result*, and their times, as views."""
    x, y = curve.getOriginalDataset()
    time, row = result.xvals('Time'), channelRow(result, ch)
    assert np.shares_memory(x, time) and np.shares_memory(y, row)
    np.testing.assert_array_equal(x, time[:n])
    np.testing.assert_array_equal(y, row[:n])


def disposeDock(gui):
    """Quit a dock and delete it and its Python garbage now, not when a later test triggers the GC.

    pyqtgraph's ViewBox registry is changed when a ViewBox is deleted, so a dock left for the
    cyclic GC can break the ViewBox a later test is constructing.
    """
    gui.quit()
    gui.close()
    gui.deleteLater()
    Qt.QCoreApplication.sendPostedEvents(None, Qt.QEvent.DeferredDelete)
    gc.collect()
