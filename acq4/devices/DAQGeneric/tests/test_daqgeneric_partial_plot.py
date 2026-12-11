"""Live curves in the DAQGeneric task dock, driven by hand-built partial results."""

import numpy as np
import pyqtgraph as pg
import pytest

from acq4.devices.DAQGeneric.taskGUI import DAQGenericTaskGui
from acq4.tests.task_gui_fakes import FakeDaqDevice, FakeTaskRunner, disposeDock, dockResult
from acq4.util.live_curve import LIVE_PEN

N = 1000
RATE = 10e3


class _Run:
    """One run's result buffer, wrapped as partial results (settled counts) and as the final result."""

    def __init__(self, channels, seed=0):
        self.channels = list(channels)
        self.data = np.random.default_rng(seed).normal(size=(len(channels), N))

    def partial(self, **settled):
        return dockResult(self.data, self.channels, RATE, settled)

    def final(self):
        return dockResult(self.data, self.channels, RATE, complete=True)


def _curves(chGui):
    return chGui.plot.getPlotItem().listDataItems()


@pytest.fixture
def dock(qtbot):
    runner = FakeTaskRunner()
    dev = FakeDaqDevice(
        'FakeDAQGeneric', {'In0': {'type': 'ai', 'units': 'V'}, 'In1': {'type': 'ai', 'units': 'V'}}
    )
    gui = DAQGenericTaskGui(dev, runner)
    gui._runner = runner  # keep alive; the channels hold weak references
    yield gui
    disposeDock(gui)


def test_live_curve_shows_settled_prefix(dock):
    result = _Run(['In0', 'In1']).partial(In0=100, In1=40)
    dock.handlePartialResult(result, {})

    for ch, n in [('In0', 100), ('In1', 40)]:
        chGui = dock.channels[ch]
        assert _curves(chGui) == [chGui.liveCurve.curve]
        x, y = chGui.liveCurve.curve.getOriginalDataset()
        np.testing.assert_array_equal(x, result.xvals('Time')[:n])
        np.testing.assert_array_equal(y, result[ch].view(np.ndarray)[:n])
        assert pg.mkPen(chGui.liveCurve.curve.opts['pen']) == LIVE_PEN


def test_live_curve_updates_in_place_then_final_replaces_it(dock):
    run = _Run(['In0', 'In1'])
    chGui = dock.channels['In0']
    for n in (100, 500, 900):
        dock.handlePartialResult(run.partial(In0=n), {})
        assert _curves(chGui) == [chGui.liveCurve.curve]
        assert len(chGui.liveCurve.curve.getOriginalDataset()[1]) == n
    assert chGui.liveCurve.curve.opts['autoDownsample'] is True
    assert chGui.liveCurve.curve.opts['downsampleMethod'] == 'peak'
    assert chGui.liveCurve.curve.opts['clipToView'] is True

    final = run.final()
    dock.handleResult(final, {})
    assert chGui.liveCurve.curve is None
    curves = _curves(chGui)
    assert len(curves) == 1
    np.testing.assert_array_equal(curves[0].getOriginalDataset()[1], final['In0'].view(np.ndarray))


def test_none_final_removes_every_live_curve(dock):
    dock.handlePartialResult(_Run(['In0', 'In1']).partial(In0=100, In1=50), {})
    dock.handleResult(None, {})
    for ch in ('In0', 'In1'):
        assert dock.channels[ch].liveCurve.curve is None
        assert _curves(dock.channels[ch]) == []


def test_final_without_a_channel_removes_its_live_curve(dock):
    dock.handlePartialResult(_Run(['In0', 'In1']).partial(In1=50), {})
    dock.handleResult(_Run(['In0']).final(), {})
    assert dock.channels['In1'].liveCurve.curve is None
    assert _curves(dock.channels['In1']) == []


def test_run_that_ended_without_a_result_leaves_no_live_curve_in_the_next(dock):
    dock.handlePartialResult(
        _Run(['In0', 'In1']).partial(In0=800, In1=800), {}
    )  # then the run is stopped
    dock.taskStarted({})
    for ch in ('In0', 'In1'):
        assert dock.channels[ch].liveCurve.curve is None
        assert _curves(dock.channels[ch]) == []

    dock.handlePartialResult(_Run(['In0', 'In1'], seed=1).partial(In0=100), {})
    chGui = dock.channels['In0']
    assert _curves(chGui) == [chGui.liveCurve.curve]
    assert len(chGui.liveCurve.curve.getOriginalDataset()[1]) == 100


def test_live_curve_spans_the_whole_record_then_final_autoranges(dock):
    vb = dock.channels['In0'].plot.getViewBox()
    run = _Run(['In0', 'In1'])
    for n in (100, 500):
        dock.handlePartialResult(run.partial(In0=n), {})
        (x0, x1), _ = vb.viewRange()
        assert x0 <= 0 and x1 >= (N - 1) / RATE
        assert x1 < 1.5 * N / RATE

    dock.handleResult(run.final(), {})
    assert vb.autoRangeEnabled()[0]


def test_sequence_overlays(dock):
    chGui = dock.channels['In0']
    dock.handleResult(_Run(['In0', 'In1'], seed=1).final(), {})
    assert len(_curves(chGui)) == 1

    dock.taskSequenceStarted()
    for i in range(2):
        run = _Run(['In0', 'In1'], seed=10 + i)
        dock.taskStarted({})
        dock.handlePartialResult(run.partial(In0=200), {})
        # first partial of the sequence cleared the earlier plot; later runs overlay
        assert len(_curves(chGui)) == i + 1
        assert chGui.liveCurve.curve in _curves(chGui)
        dock.handleResult(run.final(), {})
        assert len(_curves(chGui)) == i + 1
        assert chGui.liveCurve.curve is None

    dock.taskSequenceStarted()
    dock.taskStarted({})
    dock.handlePartialResult(_Run(['In0', 'In1'], seed=20).partial(In0=200), {})
    assert _curves(chGui) == [chGui.liveCurve.curve]


def test_display_check_off_skips_live_curve(dock):
    chGui = dock.channels['In0']
    chGui.ui.displayCheck.setChecked(False)
    dock.handlePartialResult(_Run(['In0', 'In1']).partial(In0=100), {})
    assert chGui.liveCurve.curve is None
    assert _curves(chGui) == []
    assert dock.channels['In1'].liveCurve.curve is not None


def test_channel_missing_from_result_is_skipped(dock):
    dock.handlePartialResult(_Run(['In0']).partial(In0=100), {})
    assert dock.channels['In0'].liveCurve.curve is not None
    assert dock.channels['In1'].liveCurve.curve is None
