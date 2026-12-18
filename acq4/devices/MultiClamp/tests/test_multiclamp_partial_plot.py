"""The primary signal's run curve in the MultiClamp task dock, driven by partial results of a fake
DAQ run.
"""

import numpy as np
import pyqtgraph as pg
import pytest

from acq4.devices.MultiClamp.taskGUI import MultiClampTaskGui
from acq4.devices.tests.daq_result_fakes import FakeDaqRun
from acq4.tests.task_gui_fakes import FakeDaqDock, FakeTaskRunner, assertShowsSettled, disposeDock
from acq4.util import Qt
from acq4.util.run_curve import PEN

N = 1000
RATE = 10e3


class _FakeClamp(Qt.QObject):
    """The parts of a MultiClamp device its task dock uses, with a fixed state."""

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
    """A partial result with *settled* counts (others 0), or the final one; equal *seed* gives equal
    data.
    """
    data = np.random.default_rng(seed).normal(size=(3, N))
    channels = ['primary', 'secondary', 'command']
    run = FakeDaqRun(dict(zip(channels, data)), RATE, info={'ClampState': {}, 'DAQ': {}})
    return run.final() if complete else run.partial(**settled)


@pytest.fixture
def dock(qtbot):
    """A MultiClamp task dock over a fake clamp and DAQ dock."""
    runner = FakeTaskRunner(devices={'DAQ': FakeDaqDock(RATE, N)})
    dev = _FakeClamp()
    gui = MultiClampTaskGui(dev, runner)
    gui._fakes = (runner, dev)
    yield gui
    disposeDock(gui)


def _curves(gui):
    """Return the data items in the dock's input plot."""
    return gui.ui.topPlotWidget.getPlotItem().listDataItems()


def test_curve_shows_the_settled_primary_signal(dock):
    dock.handlePartialResult(_makeResult(primary=250, secondary=900), {})
    result = _makeResult(primary=300, secondary=900)
    dock.handlePartialResult(result, {})

    (curve,) = _curves(dock)
    assertShowsSettled(curve, result, 'primary', 300)
    assert curve.opts['autoDownsample'] is True
    assert curve.opts['downsampleMethod'] == 'peak'
    assert curve.opts['clipToView'] is True
    assert pg.mkPen(curve.opts['pen']) == PEN


def test_final_data_replace_the_settled_data_on_the_same_curve(dock):
    dock.handlePartialResult(_makeResult(primary=100), {})
    (curve,) = _curves(dock)
    result = _makeResult(complete=True)
    dock.handleResult(result, {})

    assert _curves(dock) == [curve]
    np.testing.assert_array_equal(curve.getOriginalDataset()[1], result['primary'].view(np.ndarray))


def test_none_final_removes_the_live_curve(dock):
    dock.handlePartialResult(_makeResult(primary=100), {})
    dock.handleResult(None, {})
    assert _curves(dock) == []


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
