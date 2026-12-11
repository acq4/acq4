"""Live curves in the DAQGeneric task dock, driven by hand-built partial results."""

import numpy as np
import pyqtgraph as pg
import pytest

from acq4.devices.DAQGeneric.taskGUI import DAQGenericTaskGui
from acq4.tests.task_gui_fakes import FakeTaskRunner, waitPainted
from acq4.util import Qt
from acq4.util.live_curve import LIVE_PEN
from acq4.util.partial_results import TaskResultArray
from acq4.util.repaint_throttle import RepaintBudget

N = 1000
RATE = 10e3


class _FakeDev:
    def __init__(self, config):
        self._DGConfig = config

    def name(self):
        return 'FakeDAQGeneric'

    def getDAQName(self, ch):
        return 'DAQ'


class _Run:
    """One run's result buffer, wrapped as partial results (settled counts) and as the final result."""

    def __init__(self, channels, seed=0):
        self.channels = list(channels)
        self.data = np.random.default_rng(seed).normal(size=(len(channels), N))

    def _info(self):
        return [
            {'name': 'Channel', 'cols': [{'name': ch, 'units': 'V'} for ch in self.channels]},
            {'name': 'Time', 'units': 's', 'values': np.arange(N) / RATE},
            {'DAQ': {}},
        ]

    def partial(self, **settled):
        return TaskResultArray(self.data, info=self._info(), settled={ch: settled.get(ch, 0) for ch in self.channels})

    def final(self):
        return TaskResultArray(self.data, info=self._info(), settled=dict.fromkeys(self.channels, N), complete=True)


def _curves(chGui):
    return chGui.plot.getPlotItem().listDataItems()


@pytest.fixture
def dock(qtbot):
    runner = FakeTaskRunner()
    dev = _FakeDev({'In0': {'type': 'ai', 'units': 'V'}, 'In1': {'type': 'ai', 'units': 'V'}})
    gui = DAQGenericTaskGui(dev, runner)
    qtbot.addWidget(gui)
    gui._runner = runner  # keep alive; the channels hold weak references
    yield gui
    gui.quit()


def test_live_curve_shows_settled_prefix(qtbot, dock):
    result = _Run(['In0', 'In1']).partial(In0=100, In1=40)
    dock.handlePartialResult(result, {})
    waitPainted(qtbot, dock)

    for ch, n in [('In0', 100), ('In1', 40)]:
        chGui = dock.channels[ch]
        assert _curves(chGui) == [chGui.liveCurve.curve]
        x, y = chGui.liveCurve.curve.getOriginalDataset()
        np.testing.assert_array_equal(x, result.xvals('Time')[:n])
        np.testing.assert_array_equal(y, result[ch].view(np.ndarray)[:n])
        assert pg.mkPen(chGui.liveCurve.curve.opts['pen']) == LIVE_PEN


def test_coalesced_repaint_shows_the_newest_partial(qtbot, dock):
    run = _Run(['In0', 'In1'])
    dock.handlePartialResult(run.partial(In0=100), {})
    dock.handlePartialResult(run.partial(In0=300), {})  # arrives before the coalesced repaint runs
    waitPainted(qtbot, dock)
    x, y = dock.channels['In0'].liveCurve.curve.getOriginalDataset()
    assert len(y) == 300


def test_live_curve_updates_in_place_then_final_replaces_it(qtbot, dock):
    run = _Run(['In0', 'In1'])
    chGui = dock.channels['In0']
    for n in (100, 500, 900):
        dock.handlePartialResult(run.partial(In0=n), {})
        waitPainted(qtbot, dock)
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


def test_none_final_removes_every_live_curve(qtbot, dock):
    dock.handlePartialResult(_Run(['In0', 'In1']).partial(In0=100, In1=50), {})
    waitPainted(qtbot, dock)
    dock.handleResult(None, {})
    for ch in ('In0', 'In1'):
        assert dock.channels[ch].liveCurve.curve is None
        assert _curves(dock.channels[ch]) == []


def test_final_without_a_channel_removes_its_live_curve(qtbot, dock):
    dock.handlePartialResult(_Run(['In0', 'In1']).partial(In1=50), {})
    waitPainted(qtbot, dock)
    dock.handleResult(_Run(['In0']).final(), {})
    assert dock.channels['In1'].liveCurve.curve is None
    assert _curves(dock.channels['In1']) == []


class _Receiver(Qt.QObject):
    sig = Qt.Signal()

    def __init__(self):
        Qt.QObject.__init__(self)
        self.calls = 0

    def onSignal(self):
        self.calls += 1


def test_live_paint_delivers_no_queued_signals(qtbot, dock, monkeypatch):
    receiver = _Receiver()
    emitter = _Receiver()
    emitter.sig.connect(receiver.onSignal, Qt.Qt.QueuedConnection)
    chGui = dock.channels['In0']
    original = type(chGui).showLiveColumn

    def emitting(self, column, nSettled, params):
        emitter.sig.emit()  # e.g. the next partial result arriving from the emitter thread
        return original(self, column, nSettled, params)

    monkeypatch.setattr(type(chGui), 'showLiveColumn', emitting)
    callsAtPaintEnd = []
    spent = RepaintBudget.spent

    def recording(self, start, end):
        callsAtPaintEnd.append(receiver.calls)
        spent(self, start, end)

    monkeypatch.setattr(RepaintBudget, 'spent', recording)
    dock.handlePartialResult(_Run(['In0']).partial(In0=100), {})
    qtbot.waitUntil(lambda: receiver.calls == 1, timeout=1000)
    assert callsAtPaintEnd == [0]
    assert chGui.liveCurve.curve is not None


def test_live_curve_spans_the_whole_record_then_final_autoranges(qtbot, dock):
    vb = dock.channels['In0'].plot.getViewBox()
    run = _Run(['In0', 'In1'])
    for n in (100, 500):
        dock.handlePartialResult(run.partial(In0=n), {})
        waitPainted(qtbot, dock)
        (x0, x1), _ = vb.viewRange()
        assert x0 <= 0 and x1 >= (N - 1) / RATE
        assert x1 < 1.5 * N / RATE

    dock.handleResult(run.final(), {})
    assert vb.autoRangeEnabled()[0]


def test_final_cancels_pending_partial_repaint(qtbot, dock):
    run = _Run(['In0', 'In1'])
    dock.handlePartialResult(run.partial(In0=100), {})
    assert dock._partialRepaint.isPending()
    dock.handleResult(run.final(), {})
    assert not dock._partialRepaint.isPending()
    qtbot.wait(150)
    chGui = dock.channels['In0']
    assert chGui.liveCurve.curve is None
    assert len(_curves(chGui)) == 1


def test_sequence_overlays(qtbot, dock):
    chGui = dock.channels['In0']
    dock.handleResult(_Run(['In0', 'In1'], seed=1).final(), {})
    assert len(_curves(chGui)) == 1

    dock.taskSequenceStarted()
    for i in range(2):
        run = _Run(['In0', 'In1'], seed=10 + i)
        dock.handlePartialResult(run.partial(In0=200), {})
        waitPainted(qtbot, dock)
        # first partial of the sequence cleared the earlier plot; later runs overlay
        assert len(_curves(chGui)) == i + 1
        assert chGui.liveCurve.curve in _curves(chGui)
        dock.handleResult(run.final(), {})
        assert len(_curves(chGui)) == i + 1
        assert chGui.liveCurve.curve is None

    dock.taskSequenceStarted()
    dock.handlePartialResult(_Run(['In0', 'In1'], seed=20).partial(In0=200), {})
    waitPainted(qtbot, dock)
    assert _curves(chGui) == [chGui.liveCurve.curve]


def test_display_check_off_skips_live_curve(qtbot, dock):
    chGui = dock.channels['In0']
    chGui.ui.displayCheck.setChecked(False)
    dock.handlePartialResult(_Run(['In0', 'In1']).partial(In0=100), {})
    waitPainted(qtbot, dock)
    assert chGui.liveCurve.curve is None
    assert _curves(chGui) == []
    assert dock.channels['In1'].liveCurve.curve is not None


def test_channel_missing_from_result_is_skipped(qtbot, dock):
    dock.handlePartialResult(_Run(['In0']).partial(In0=100), {})
    waitPainted(qtbot, dock)
    assert dock.channels['In0'].liveCurve.curve is not None
    assert dock.channels['In1'].liveCurve.curve is None


def test_many_partials_bounded_repaints(qtbot, dock, monkeypatch):
    chGui = dock.channels['In0']
    paints = []
    original = type(chGui).showLiveColumn

    def counting(self, result, nSettled, params):
        paints.append(nSettled)
        return original(self, result, nSettled, params)

    monkeypatch.setattr(type(chGui), 'showLiveColumn', counting)
    run = _Run(['In0'])
    for n in range(1, 201):
        dock.handlePartialResult(run.partial(In0=n), {})
    waitPainted(qtbot, dock)
    qtbot.wait(100)
    assert paints == [200]
