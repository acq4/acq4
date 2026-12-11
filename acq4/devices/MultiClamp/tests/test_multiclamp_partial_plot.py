"""Live primary-signal curve in the MultiClamp task dock, driven by hand-built partial results."""

import numpy as np
import pyqtgraph as pg
import pytest

from acq4.devices.MultiClamp.taskGUI import MultiClampTaskGui
from acq4.tests.task_gui_fakes import FakeTaskRunner, disposeDock, dockResult
from acq4.util import Qt
from acq4.util.live_curve import LIVE_PEN

N = 1000
RATE = 10e3


class _FakeDaqGui(Qt.QObject):
    sigChanged = Qt.Signal(object)

    def currentState(self):
        return {'rate': RATE, 'numPts': N}


class _FakeClamp(Qt.QObject):
    sigStateChanged = Qt.Signal(object)
    sigHoldingChanged = Qt.Signal(object, object)

    def name(self):
        return 'FakeClamp'

    def getDAQName(self, channel):
        return 'DAQ'

    def listSignals(self, mode):
        return (['MembranePotential'], ['MembraneCurrent'])

    def getLastState(self, mode):
        return {
            'holding': 0.0,
            'primaryGain': 1,
            'secondaryGain': 1,
            'primarySignal': 'MembranePotential',
            'secondarySignal': 'MembraneCurrent',
        }


def _makeResult(seed=0, complete=False, **settled):
    """A partial result with *settled* counts (others 0), or the final one; equal *seed* gives equal data."""
    data = np.random.default_rng(seed).normal(size=(3, N))
    channels = ['primary', 'secondary', 'command']
    return dockResult(data, channels, RATE, settled, complete, info={'ClampState': {}, 'DAQ': {}})


@pytest.fixture
def dock(qtbot):
    runner = FakeTaskRunner(devices={'DAQ': _FakeDaqGui()})
    dev = _FakeClamp()
    gui = MultiClampTaskGui(dev, runner)
    gui._fakes = (runner, dev)
    yield gui
    disposeDock(gui)


def _curves(gui):
    return gui.ui.topPlotWidget.getPlotItem().listDataItems()


def test_live_curve_shows_settled_primary_prefix(dock):
    dock.handlePartialResult(_makeResult(primary=250, secondary=900), {})
    result = _makeResult(primary=300, secondary=900)
    dock.handlePartialResult(result, {})

    assert _curves(dock) == [dock.liveCurve.curve]
    x, y = dock.liveCurve.curve.getOriginalDataset()
    np.testing.assert_array_equal(x, result.xvals('Time')[:300])
    np.testing.assert_array_equal(y, result['primary'].view(np.ndarray)[:300])
    assert dock.liveCurve.curve.opts['autoDownsample'] is True
    assert dock.liveCurve.curve.opts['downsampleMethod'] == 'peak'
    assert dock.liveCurve.curve.opts['clipToView'] is True
    assert pg.mkPen(dock.liveCurve.curve.opts['pen']) == LIVE_PEN


def test_final_replaces_live_curve(dock):
    dock.handlePartialResult(_makeResult(primary=100), {})
    result = _makeResult(complete=True)
    dock.handleResult(result, {})

    assert dock.liveCurve.curve is None
    curves = _curves(dock)
    assert len(curves) == 1
    np.testing.assert_array_equal(
        curves[0].getOriginalDataset()[1], result['primary'].view(np.ndarray)
    )


def test_run_that_ended_without_a_result_leaves_no_live_curve_in_the_next(dock):
    dock.handlePartialResult(_makeResult(primary=800), {})  # then the run is stopped
    dock.taskStarted({})
    assert dock.liveCurve.curve is None
    assert _curves(dock) == []


def test_reset_inp_plots_honoured(dock):
    dock.handleResult(_makeResult(seed=1), {})
    assert len(_curves(dock)) == 1

    dock.taskSequenceStarted()
    for run in range(2):
        dock.taskStarted({})
        dock.handlePartialResult(_makeResult(seed=10 + run, primary=100), {})
        assert len(_curves(dock)) == run + 1
        dock.handleResult(_makeResult(seed=10 + run, complete=True), {})
        assert len(_curves(dock)) == run + 1
