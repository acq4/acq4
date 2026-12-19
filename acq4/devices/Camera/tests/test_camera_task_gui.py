"""Live image in the camera task dock, driven by hand-built partial results."""

import numpy as np
import pytest

from acq4.devices.Camera.Camera import CameraTaskResult
from acq4.devices.Camera.taskGUI import CameraTaskGui
from acq4.devices.Camera.tests.camera_fakes import (
    NORMAL,
    PRECISE,
    NPTS,
    RATE,
    FakeFixedFuture,
    FakeFuture,
    SyntheticDaq,
    makeFrames,
    makeTask,
    pulseTrace,
)
from acq4.tests.task_gui_fakes import FakeDaqDevice, FakeTaskRunner, assertShowsSettled, disposeDock


class _FakeCameraDev(FakeDaqDevice):
    """The parts of a Camera its task dock uses: a recorded exposure channel, two trigger modes."""

    def __init__(self):
        FakeDaqDevice.__init__(
            self,
            'FakeCam',
            {'exposure': {'type': 'ai', 'units': 'V', 'device': 'DAQ', 'channel': '/Dev1/ai0'}},
        )

    def listParams(self, params):
        return {'triggerMode': (['Normal', 'TriggerStart'], True, True, [])}


@pytest.fixture
def dock(qtbot):
    """A camera task dock with display on."""
    runner = FakeTaskRunner()
    gui = CameraTaskGui(_FakeCameraDev(), runner)
    gui._runner = runner  # keep alive; the channels hold weak references
    gui.ui.displayCheck.setChecked(True)
    yield gui
    disposeDock(gui)


def _partial(nFrames, nSettledSamples=NPTS // 2):
    """Return (task, its partial result) for a free-running camera task with *nFrames* frames and
    *nSettledSamples* settled DAQ samples."""
    daq = SyntheticDaq(np.zeros(NPTS))
    future = FakeFuture(makeFrames(nFrames))
    task = makeTask(NORMAL, daq, future)
    daq.settle(nSettledSamples)
    return task, task.partialResult()


def test_live_image_is_the_newest_settled_frame(dock):
    task, res = _partial(3)
    dock.handlePartialResult(res, {})
    np.testing.assert_array_equal(dock.ui.imageView.image, res.frames()[-1].data())

    # DAQ channels get their live curves from the DAQ part of the result
    (curve,) = dock.channels['exposure'].plot.getPlotItem().listDataItems()
    assertShowsSettled(curve, res.daqResult(), 'exposure', NPTS // 2)

    task._future.arrive(makeFrames(5)[3:])
    newer = task.partialResult()
    dock.handlePartialResult(newer, {})
    np.testing.assert_array_equal(dock.ui.imageView.image, newer.frames()[4].data())


def test_no_live_image_when_display_is_off(dock):
    dock.ui.displayCheck.setChecked(False)
    _, res = _partial(3)
    dock.handlePartialResult(res, {})
    assert dock.ui.imageView.image is None


def test_no_live_image_without_settled_frames(dock):
    _, res = _partial(0)
    dock.handlePartialResult(res, {})
    assert dock.ui.imageView.image is None


def test_run_that_ended_without_a_result_does_not_hold_back_the_next(dock, monkeypatch):
    _, res = _partial(5)
    dock.handlePartialResult(res, {})  # then the run is stopped
    calls = _recordSetImage(monkeypatch, dock)
    dock.taskStarted({})
    task, nextRes = _partial(3)
    dock.handlePartialResult(nextRes, {})
    assert len(calls) == 1
    img, kw = calls[0]
    np.testing.assert_array_equal(img, nextRes.frames()[-1].data())
    assert kw == {'autoRange': True}

    # later live images of the run keep the user's zoom and pan
    task._future.arrive(makeFrames(5)[3:])
    newer = task.partialResult()
    dock.handlePartialResult(newer, {})
    assert len(calls) == 2
    img, kw = calls[1]
    np.testing.assert_array_equal(img, newer.frames()[-1].data())
    assert kw == {'autoRange': False}


def _recordSetImage(monkeypatch, gui):
    """Replace the dock's ImageView.setImage with a recorder; return the list of (image, kwargs)
    calls, so a test can check which image was shown and whether it autoranged.
    """
    calls = []
    monkeypatch.setattr(gui.ui.imageView, 'setImage', lambda img, **kw: calls.append((img, kw)))
    return calls


def _finalResult(pulses):
    """Return a final result of 3 frames from a task whose exposure trace has *pulses*."""
    frames = makeFrames(3)
    task = makeTask(PRECISE, SyntheticDaq(pulseTrace(pulses)), FakeFixedFuture(frames))
    return task.getResult()


def test_final_result_shows_stack_on_frame_times(dock):
    final = CameraTaskResult(makeFrames(3), None)
    dock.handleResult(final, {})
    times, precise = final.frameTimes()
    assert not precise
    assert dock.ui.imageView.image is final.asArray()
    assert np.array_equal(dock.ui.imageView.tVals, times)


def test_final_result_shows_stack_on_exposure_times(dock):
    final = _finalResult([(200, 300), (700, 800), (1200, 1300)])
    dock.handleResult(final, {})
    times, precise = final.frameTimes()
    assert precise
    np.testing.assert_allclose(times, np.array([200, 700, 1200]) / RATE)
    assert dock.ui.imageView.image is final.asArray()
    assert np.array_equal(dock.ui.imageView.tVals, times)


def test_none_final_drops_live_image_and_curves(dock):
    _, res = _partial(3)
    dock.handlePartialResult(res, {})
    assert dock.ui.imageView.image is not None

    dock.handleResult(None, {})
    assert dock.ui.imageView.image is None
    assert dock.channels['exposure'].plot.getPlotItem().listDataItems() == []
