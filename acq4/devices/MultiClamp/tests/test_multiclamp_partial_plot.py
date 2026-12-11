"""Live primary-signal curve in the MultiClamp task dock, driven by hand-built partial results."""

import numpy as np
import pyqtgraph as pg
import pytest

from acq4.devices.MultiClamp.taskGUI import MultiClampTaskGui
from acq4.tests.task_gui_fakes import FakeTaskRunner, waitPainted
from acq4.util import Qt
from acq4.util.live_curve import LIVE_PEN
from acq4.util.partial_results import TaskResultArray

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
            'holding': 0.0, 'primaryGain': 1, 'secondaryGain': 1,
            'primarySignal': 'MembranePotential', 'secondarySignal': 'MembraneCurrent',
        }


def _makeResult(seed=0, complete=False, **settled):
    """A partial result with *settled* counts (others 0), or the final one; equal *seed* gives equal data."""
    rng = np.random.default_rng(seed)
    cols = ['primary', 'secondary', 'command']
    info = [
        {'name': 'Channel', 'cols': [{'name': c} for c in cols]},
        {'name': 'Time', 'units': 's', 'values': np.arange(N) / RATE},
        {'ClampState': {}, 'DAQ': {}},
    ]
    counts = {c: N if complete else settled.get(c, 0) for c in cols}
    return TaskResultArray(rng.normal(size=(3, N)), info=info, settled=counts, complete=complete)


@pytest.fixture
def dock(qtbot):
    runner = FakeTaskRunner(devices={'DAQ': _FakeDaqGui()})
    dev = _FakeClamp()
    gui = MultiClampTaskGui(dev, runner)
    qtbot.addWidget(gui)
    gui._fakes = (runner, dev)
    yield gui
    gui.quit()


def _curves(gui):
    return gui.ui.topPlotWidget.getPlotItem().listDataItems()


def test_live_curve_shows_settled_primary_prefix(qtbot, dock):
    dock.handlePartialResult(_makeResult(primary=250, secondary=900), {})
    result = _makeResult(primary=300, secondary=900)
    dock.handlePartialResult(result, {})  # arrives before the coalesced repaint runs
    waitPainted(qtbot, dock)

    assert _curves(dock) == [dock.liveCurve.curve]
    x, y = dock.liveCurve.curve.getOriginalDataset()
    np.testing.assert_array_equal(x, result.xvals('Time')[:300])
    np.testing.assert_array_equal(y, result['primary'].view(np.ndarray)[:300])
    assert dock.liveCurve.curve.opts['autoDownsample'] is True
    assert dock.liveCurve.curve.opts['downsampleMethod'] == 'peak'
    assert dock.liveCurve.curve.opts['clipToView'] is True
    assert pg.mkPen(dock.liveCurve.curve.opts['pen']) == LIVE_PEN


def test_final_replaces_live_curve_and_cancels_pending(qtbot, dock):
    dock.handlePartialResult(_makeResult(primary=100), {})
    waitPainted(qtbot, dock)
    dock.handlePartialResult(_makeResult(primary=200), {})  # still pending when the final arrives
    result = _makeResult(complete=True)
    dock.handleResult(result, {})
    qtbot.wait(150)

    assert dock.liveCurve.curve is None
    curves = _curves(dock)
    assert len(curves) == 1
    np.testing.assert_array_equal(curves[0].getOriginalDataset()[1], result['primary'].view(np.ndarray))


def test_reset_inp_plots_honoured(qtbot, dock):
    dock.handleResult(_makeResult(seed=1), {})
    assert len(_curves(dock)) == 1

    dock.taskSequenceStarted()
    for run in range(2):
        dock.handlePartialResult(_makeResult(seed=10 + run, primary=100), {})
        waitPainted(qtbot, dock)
        assert len(_curves(dock)) == run + 1
        dock.handleResult(_makeResult(seed=10 + run, complete=True), {})
        assert len(_curves(dock)) == run + 1
