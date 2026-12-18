"""Shared stand-ins for device task dock tests."""

import gc

import numpy as np

from acq4.devices.daq_result import channelRow
from acq4.util import Qt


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
        """Return the dock registered as device *name*, or None."""
        return self.devices.get(name)

    def getParam(self, name):
        """Return task parameter *name*."""
        return self.params[name]


class FakeDaqDock(Qt.QObject):
    """The parts of the NiDAQ task dock that output channel docks use: record rate and length."""

    sigChanged = Qt.Signal(object)

    def __init__(self, rate, numPts):
        Qt.QObject.__init__(self)
        self._state = {'rate': rate, 'numPts': numPts}

    def currentState(self):
        """Return {'rate', 'numPts'} of the record."""
        return dict(self._state)


class FakeDaqDevice(Qt.QObject):
    """The parts of a DAQGeneric device its task dock uses; *config* is its channel config.

    Every channel's DAQ is 'DAQ' and every holding value is 0.
    """

    sigHoldingChanged = Qt.Signal(object, object)

    def __init__(self, name, config):
        Qt.QObject.__init__(self)
        self._name = name
        self._DGConfig = config

    def name(self):
        """Return the device name."""
        return self._name

    def getDAQName(self, ch):
        """Return 'DAQ', every channel's DAQ."""
        return 'DAQ'

    def getChanHolding(self, ch):
        """Return 0.0, every channel's holding value."""
        return 0.0


def assertShowsSettled(curve, result, ch, n):
    """Assert *curve* holds the first *n* samples of channel *ch* of the DAQ *result*, and their
    times, as views.
    """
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
