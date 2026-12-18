"""The primary signal's run curve in the MultiClamp task dock, driven by hand-built partial results."""

import numpy as np
import pyqtgraph as pg
import pytest

from acq4.devices.MultiClamp.taskGUI import MultiClampTaskGui
from acq4.tests.task_gui_fakes import FakeTaskRunner, disposeDock, dockResult
from acq4.util import Qt
from acq4.util.run_curve import PEN

N = 1000  # fewer samples than envelope bins: the envelope holds each settled sample twice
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


def test_curve_shows_the_envelope_of_the_settled_primary_signal(dock):
    dock.handlePartialResult(_makeResult(primary=250, secondary=900), {})
    result = _makeResult(primary=300, secondary=900)
    dock.handlePartialResult(result, {})

    (curve,) = _curves(dock)
    x, y = curve.getOriginalDataset()
    np.testing.assert_array_equal(x, np.repeat(result.xvals('Time'), 2))
    expected = np.full(2 * N, np.nan)
    expected[:600] = np.repeat(result['primary'].view(np.ndarray)[:300], 2)
    np.testing.assert_array_equal(y, expected)
    assert curve.opts['autoDownsample'] is True
    assert curve.opts['downsampleMethod'] == 'peak'
    assert curve.opts['clipToView'] is True
    assert pg.mkPen(curve.opts['pen']) == PEN


def test_final_data_replace_the_envelope_on_the_same_curve(dock):
    dock.handlePartialResult(_makeResult(primary=100), {})
    (curve,) = _curves(dock)
    result = _makeResult(complete=True)
    dock.handleResult(result, {})

    assert _curves(dock) == [curve]
    np.testing.assert_array_equal(curve.getOriginalDataset()[1], result['primary'].view(np.ndarray))


def test_run_that_ended_without_a_result_leaves_no_live_curve_in_the_next(dock):
    dock.handlePartialResult(_makeResult(primary=800), {})  # then the run is stopped
    dock.taskStarted({})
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
