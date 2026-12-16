import numpy as np
import pytest

from acq4.devices.Stage.calibration import (
    ManipulatorAxesCalibrationWindow,
)

HALF = np.sqrt(2) / 2
# Direction each device axis moves the stage in its parent frame: x, y and z along the parent
# axes, d up and forward at 45 degrees.
AXIS_DIRECTIONS = np.array(
    [
        [1, 0, 0, HALF],
        [0, 1, 0, 0],
        [0, 0, 1, HALF],
    ]
)


@pytest.mark.parametrize(
    "scale",
    [
        [1, 1, 1, 1],
        [1e-6, 1e-6, 1e-6, 1e-6],
        # A negative scale is a config's statement about the uncalibrated direction; the fit
        # must still follow the measured direction.
        [1e-6, -1e-6, -1e-6, 1e-6],
    ],
)
def test_axis_calibration_4_axes(make_manipulator, qtbot, scale):
    manipulator = make_manipulator(scale=scale)
    cal_win = ManipulatorAxesCalibrationWindow(manipulator)
    expected = AXIS_DIRECTIONS * np.abs(scale)
    device_points = [
        [0, 0, 0, 0],
        [1, 0, 0, 0],
        [2, 0, 0, 0],
        [3, 0, 0, 0],
        [3, 1, 0, 0],
        [3, 2, 0, 0],
        [3, 3, 0, 0],
        [3, 3, 1, 0],
        [3, 3, 2, 0],
        [3, 3, 3, 0],
        [3, 3, 3, 1],
        [3, 3, 3, 2],
        [3, 3, 3, 3],
    ]
    cal_win.calibration["points"] = [[p, list(expected @ p)] for p in device_points]
    cal_win.recalculate()

    np.testing.assert_allclose(
        cal_win.transform.full_matrix[:3, :4], expected, atol=1e-9 * np.abs(scale).max()
    )

    angles = manipulator.calculatedAxisOrientation("+d")
    assert angles["pitch"] == pytest.approx(-45.0, abs=0.1)
    assert angles["yaw"] == pytest.approx(0.0, abs=0.1)

    for pos, global_pos in cal_win.calibration["points"]:
        mapped = manipulator.mapDeviceToGlobalPosition(pos)
        np.testing.assert_allclose(mapped, global_pos, atol=0.1 * np.abs(scale).max())

    qtbot.wait(100)
