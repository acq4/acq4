"""Automatic manipulator axis calibration: the sweep in calibrate_manipulator_axes and the
window's "auto collect" button that runs it.

The camera and the ML tip finder cannot run offline, so the pipette here is a stand-in whose
iterativelyFindTip reports where a hidden "true" axis matrix puts the tip. The manipulator is a
real MockStage.
"""

import copy

import numpy as np
import pytest

from acq4.devices.Pipette import calibration as pipette_calibration
from acq4.devices.Stage import calibration as stage_calibration
from acq4.devices.Stage.calibration import ManipulatorAxesCalibrationWindow
from acq4.util.HelpfulException import HelpfulException
from acq4.util.task import Stopped, current_task, synch

SCALE = np.array([1e-6, 1e-6, -1e-6, 1e-6])
COS30, SIN30 = np.cos(np.pi / 6), np.sin(np.pi / 6)
# Where each device axis really moves the tip (columns, metres per device unit):
# x is pitched 30 degrees down although its scale says horizontal; y is horizontal;
# z points down, as its negative scale says; d runs forward and down along the pipette,
# which the uncalibrated 4-axis transform does not know about at all.
TRUE_MATRIX = np.array(
    [
        [COS30, 0, 0, -COS30],
        [0, 1, 0, 0],
        [-SIN30, 0, -1, -SIN30],
    ]
) * np.abs(SCALE)
START = np.array([5000.0, 5000.0, 5000.0, 5000.0])
STEP = 50e-6
N_STEPS = 3


class _Done:
    def wait(self):
        return None


class _Imager:
    def __init__(self):
        self.centered_on = []

    def moveCenterToGlobal(self, pos, speed, name=None):
        self.centered_on.append(np.asarray(pos))
        return _Done()


class _TipFinderPipette:
    """Pipette stand-in: its tip finder reports the tip where TRUE_MATRIX puts it."""

    def __init__(self, manipulator):
        self.parentStage = manipulator
        self.offset = np.zeros(3)
        self.saved_calibration = {"offset": [1e-3, 2e-3, 3e-3]}
        self.found = []
        self.transforms_at_find = []
        self.on_find = None  # called with the number of finds so far, before each find
        self.direction = np.array([1.0, 0.0, 0.0])
        self._imager = _Imager()

    def name(self):
        return "Pipette"

    def imagingDevice(self):
        return self._imager

    def globalDirection(self):
        return self.direction.copy()

    def _predictedTipWithoutOffset(self):
        stage = self.parentStage
        return np.asarray(stage.mapDeviceToGlobalPosition(stage.getPosition()))

    def trueTip(self):
        return TRUE_MATRIX @ np.asarray(self.parentStage.getPosition())

    def globalPosition(self):
        return self._predictedTipWithoutOffset() + self.offset

    def setOffset(self, offset):
        self.offset = np.array(offset, dtype=float)

    def resetGlobalPosition(self, pos):
        self.setOffset(np.asarray(pos) - self._predictedTipWithoutOffset())

    def focusTip(self):
        return self._imager.moveCenterToGlobal(self.globalPosition(), "fast")

    def readConfigFile(self, name):
        assert name == "calibration"
        return copy.deepcopy(self.saved_calibration)

    def writeConfigFile(self, data, name):
        assert name == "calibration"
        self.saved_calibration = copy.deepcopy(data)

    def saveCalibration(self):
        cal = self.readConfigFile("calibration")
        cal["offset"] = list(self.offset)
        self.writeConfigFile(cal, "calibration")

    def iterativelyFindTip(self, max_reps=10, **kwds):
        if self.on_find is not None:
            self.on_find(len(self.found))
        pos = self.trueTip()
        self.resetGlobalPosition(pos)
        self.found.append(pos)
        self.transforms_at_find.append(self.parentStage.axisTransform())


def _fail_finding_at(pipette, call_index):
    def on_find(n_found):
        if n_found == call_index:
            # Pipette.iterativelyFindTip saves the offset it started from when its search fails.
            pipette.writeConfigFile({"offset": list(pipette.offset)}, "calibration")
            raise RuntimeError("Unable to locate pipette tip")

    return on_find


@pytest.fixture
def manipulator(make_manipulator):
    dev = make_manipulator(scale=SCALE)
    dev.move(START, "fast").wait()
    return dev


@pytest.fixture
def pipette(manipulator):
    pip = _TipFinderPipette(manipulator)
    pip.resetGlobalPosition(pip.trueTip())
    return pip


def _calibrate(pipette):
    return synch(pipette_calibration.calibrate_manipulator_axes)(
        pipette, n_steps=N_STEPS, step_size=STEP
    )


def test_each_axis_is_swept_upward_and_the_manipulator_returns_to_start(
    manipulator, pipette, qtbot
):
    start_tip = pipette.trueTip()

    points = _calibrate(pipette)

    assert len(points) == manipulator.nAxes * (N_STEPS + 1)
    for axis in range(manipulator.nAxes):
        axis_points = points[axis * (N_STEPS + 1) : (axis + 1) * (N_STEPS + 1)]
        device = np.array([p[0] for p in axis_points])
        others = np.delete(device, axis, axis=1)
        np.testing.assert_allclose(
            others, np.delete(np.tile(START, (len(device), 1)), axis, axis=1), atol=1e-3
        )
        assert len(np.unique(np.round(device[:, axis]))) == N_STEPS + 1
    recorded_z = np.array([p[2][2] for p in points])
    assert recorded_z.min() >= start_tip[2] - 1e-9
    # x and d were predicted level and turned out to point down: one probe step each, no more.
    found_z = np.array([p[2] for p in pipette.found])
    assert found_z.min() >= start_tip[2] - STEP
    assert (found_z < start_tip[2] - 1e-9).sum() == 2
    np.testing.assert_allclose(manipulator.getPosition(), START, atol=1e-3)


def test_collected_points_fit_the_true_axes(manipulator, pipette, qtbot):
    points = _calibrate(pipette)

    cal_win = ManipulatorAxesCalibrationWindow(manipulator)
    cal_win.calibration["points"] = [[d, p] for d, p, _ in points]
    cal_win.recalculate()

    np.testing.assert_allclose(
        cal_win.transform.full_matrix[:3, :4], TRUE_MATRIX, atol=1e-9
    )


def test_a_failed_run_returns_to_start_and_restores_the_tip_offset(
    manipulator, pipette, qtbot
):
    start_offset = pipette.offset.copy()
    saved = copy.deepcopy(pipette.saved_calibration)
    pipette.on_find = _fail_finding_at(pipette, 6)

    with pytest.raises(RuntimeError, match="Unable to locate"):
        _calibrate(pipette)

    np.testing.assert_allclose(manipulator.getPosition(), START, atol=1e-3)
    np.testing.assert_allclose(pipette.offset, start_offset)
    assert pipette.saved_calibration == saved


def test_a_detection_that_does_not_match_the_step_aborts_the_run(
    manipulator, pipette, qtbot
):
    true_tip = pipette.trueTip

    def misplaced_after_start():
        tip = true_tip()
        return tip if len(pipette.found) == 0 else tip + [200e-6, 0, 0]

    pipette.trueTip = misplaced_after_start

    with pytest.raises(RuntimeError, match="moved"):
        _calibrate(pipette)

    np.testing.assert_allclose(manipulator.getPosition(), START, atol=1e-3)


def test_a_stopped_run_stays_where_it_stopped(manipulator, pipette, qtbot):
    saved = copy.deepcopy(pipette.saved_calibration)

    def stop_at_third_find(n_found):
        if n_found == 3:
            current_task().stop("operator stop")

    pipette.on_find = stop_at_third_find
    task = pipette_calibration.calibrate_manipulator_axes(
        pipette, n_steps=N_STEPS, step_size=STEP
    )

    with pytest.raises(Stopped):
        task.wait(timeout=10)

    stopped_at = np.asarray(manipulator.getPosition())
    assert not np.allclose(stopped_at, START, atol=1e-3)
    qtbot.wait(200)
    np.testing.assert_allclose(manipulator.getPosition(), stopped_at, atol=1e-3)
    assert len(pipette.found) == 4
    assert pipette.saved_calibration == saved


class _CameraWindow:
    def __init__(self):
        self.items = []

    def addItem(self, item):
        self.items.append(item)


class _CameraModule:
    def __init__(self):
        self._window = _CameraWindow()

    def window(self):
        return self._window


def _auto_collect_window(manipulator, pipette, monkeypatch):
    monkeypatch.setattr(
        stage_calibration, "_find_pipette_for_manipulator", lambda dev: pipette
    )
    cal_win = ManipulatorAxesCalibrationWindow(manipulator)
    cam_mod = _CameraModule()
    monkeypatch.setattr(cal_win, "getCameraModule", lambda: cam_mod)
    return cal_win, cam_mod


def test_auto_collect_applies_the_points_then_refinds_the_tip(
    manipulator, pipette, monkeypatch, qtbot
):
    # The window runs the sweep inside its own task; keep the test's sweep short.
    real = pipette_calibration.calibrate_manipulator_axes
    monkeypatch.setattr(
        pipette_calibration,
        "calibrate_manipulator_axes",
        lambda pip: synch(real)(pip, n_steps=N_STEPS, step_size=STEP),
    )
    cal_win, cam_mod = _auto_collect_window(manipulator, pipette, monkeypatch)

    with qtbot.waitSignal(cal_win.autoCollectBtn.sigFinished, timeout=20000):
        cal_win.autoCollectBtn.click()

    n_points = manipulator.nAxes * (N_STEPS + 1)
    assert cal_win.pointTree.topLevelItemCount() == n_points
    assert len(cal_win.calibration["points"]) == n_points
    assert len(cam_mod.window().items) == n_points
    np.testing.assert_allclose(
        cal_win.transform.full_matrix[:3, :4], TRUE_MATRIX, atol=1e-9
    )
    assert pipette.transforms_at_find[-1] is cal_win.transform
    # The offset saved is the one found under the fitted transform.
    np.testing.assert_allclose(pipette.saved_calibration["offset"], pipette.offset)
    np.testing.assert_allclose(pipette.globalPosition(), pipette.trueTip(), atol=1e-12)
    assert cal_win.saveBtn.text() == "*save calibration*"


def test_auto_collect_refuses_a_pipette_whose_direction_is_unknown(
    manipulator, pipette, monkeypatch, qtbot
):
    cal_win, _ = _auto_collect_window(manipulator, pipette, monkeypatch)
    pipette.direction = np.array([np.nan, np.nan, np.nan])

    with pytest.raises(HelpfulException, match="direction"):
        cal_win._startAutoCollect()

    assert pipette.found == []
    np.testing.assert_allclose(manipulator.getPosition(), START, atol=1e-3)
