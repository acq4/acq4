"""The run curve in the DAQGeneric task dock, driven by hand-built partial results."""

import numpy as np
import pyqtgraph as pg
import pytest

from acq4.devices.DAQGeneric.taskGUI import DAQGenericTaskGui
from acq4.tests.task_gui_fakes import (
    FakeDaqDevice,
    FakeTaskRunner,
    assertShowsSettled,
    disposeDock,
    dockResult,
)
from acq4.util.run_curve import PEN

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
    """Return the data items in a channel GUI's plot."""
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


def test_curve_shows_the_settled_data(dock):
    result = _Run(['In0', 'In1']).partial(In0=100, In1=40)
    dock.handlePartialResult(result, {})

    for ch, n in [('In0', 100), ('In1', 40)]:
        (curve,) = _curves(dock.channels[ch])
        assertShowsSettled(curve, result, ch, n)
        assert pg.mkPen(curve.opts['pen']) == PEN


def test_one_curve_shows_the_partials_then_the_final_data(dock):
    run = _Run(['In0', 'In1'])
    chGui = dock.channels['In0']
    dock.handlePartialResult(run.partial(In0=100), {})
    (curve,) = _curves(chGui)
    for n in (500, 900):
        result = run.partial(In0=n)
        dock.handlePartialResult(result, {})
        assert _curves(chGui) == [curve]
        assertShowsSettled(curve, result, 'In0', n)

    final = run.final()
    dock.handleResult(final, {})
    assert _curves(chGui) == [curve]
    x, y = curve.getOriginalDataset()
    np.testing.assert_array_equal(x, final.xvals('Time'))
    np.testing.assert_array_equal(y, final['In0'].view(np.ndarray))


def test_live_view_holds_the_record_span_until_the_final_data(dock):
    vb = dock.channels['In0'].plot.getViewBox()
    run = _Run(['In0', 'In1'])
    dock.handlePartialResult(run.partial(In0=100), {})
    xRange = vb.viewRange()[0]
    assert not vb.autoRangeEnabled()[0]
    assert xRange[0] <= 0 and xRange[1] >= (N - 1) / RATE
    dock.handlePartialResult(run.partial(In0=500), {})
    assert vb.viewRange()[0] == xRange

    dock.handleResult(run.final(), {})
    assert vb.autoRangeEnabled()[0]


def test_run_without_a_result_gives_back_x_auto_range(dock):
    vb = dock.channels['In0'].plot.getViewBox()
    dock.handlePartialResult(_Run(['In0', 'In1']).partial(In0=100), {})
    dock.taskStarted({})
    assert vb.autoRangeEnabled()[0]


def test_live_curve_keeps_a_range_the_user_set(dock):
    vb = dock.channels['In0'].plot.getViewBox()
    vb.setXRange(0.01, 0.02, padding=0)  # turns x auto-range off
    run = _Run(['In0', 'In1'])
    dock.handlePartialResult(run.partial(In0=100), {})
    dock.handleResult(run.final(), {})
    assert not vb.autoRangeEnabled()[0]
    assert vb.viewRange()[0] == [0.01, 0.02]


def test_none_final_removes_every_live_curve(dock):
    dock.handlePartialResult(_Run(['In0', 'In1']).partial(In0=100, In1=50), {})
    dock.handleResult(None, {})
    for ch in ('In0', 'In1'):
        assert _curves(dock.channels[ch]) == []


def test_final_without_a_channel_removes_its_live_curve(dock):
    dock.handlePartialResult(_Run(['In0', 'In1']).partial(In1=50), {})
    dock.handleResult(_Run(['In0']).final(), {})
    assert _curves(dock.channels['In1']) == []


def test_run_that_ended_without_a_result_leaves_no_live_curve_in_the_next(dock):
    dock.handlePartialResult(
        _Run(['In0', 'In1']).partial(In0=800, In1=800), {}
    )  # then the run is stopped
    dock.taskStarted({})
    for ch in ('In0', 'In1'):
        assert _curves(dock.channels[ch]) == []

    result = _Run(['In0', 'In1'], seed=1).partial(In0=100)
    dock.handlePartialResult(result, {})
    (curve,) = _curves(dock.channels['In0'])
    assertShowsSettled(curve, result, 'In0', 100)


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
        dock.handleResult(run.final(), {})
        assert len(_curves(chGui)) == i + 1

    dock.taskSequenceStarted()
    dock.taskStarted({})
    dock.handlePartialResult(_Run(['In0', 'In1'], seed=20).partial(In0=200), {})
    assert len(_curves(chGui)) == 1


def test_display_check_off_skips_live_curve(dock):
    chGui = dock.channels['In0']
    chGui.ui.displayCheck.setChecked(False)
    dock.handlePartialResult(_Run(['In0', 'In1']).partial(In0=100), {})
    assert _curves(chGui) == []
    assert len(_curves(dock.channels['In1'])) == 1


def test_display_check_turned_off_during_the_run_removes_its_curve(dock):
    chGui = dock.channels['In0']
    run = _Run(['In0', 'In1'])
    dock.handlePartialResult(run.partial(In0=100), {})
    chGui.ui.displayCheck.setChecked(False)
    dock.handleResult(run.final(), {})
    assert _curves(chGui) == []


def test_channel_missing_from_result_is_skipped(dock):
    dock.handlePartialResult(_Run(['In0']).partial(In0=100), {})
    assert len(_curves(dock.channels['In0'])) == 1
    assert _curves(dock.channels['In1']) == []
