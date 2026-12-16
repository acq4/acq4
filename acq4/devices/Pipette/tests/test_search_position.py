"""The search distance holds each tip back along its own axis, short of the camera center.

MultiPatch's Fine Search sends every selected pipette to the camera center offset by
fineSearchDistance. Pipettes approach from different sides, so a tip stopped short of
center stays clear of the others; a tip sent past center heads into their paths.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import numpy as np
import pytest

from acq4.devices.Pipette import Pipette

SURFACE_DEPTH = 1e-3
SEARCH_TIP_HEIGHT = 1.5e-3
CAMERA_CENTER = np.array([2e-3, -1e-3, 0.0])


class _RecordingManager:
    """Stands in for the Manager, capturing the specs of each motion plan."""

    def __init__(self):
        self.specs = []

    def move(self, *specs, name: str = ""):
        self.specs.extend(specs)
        return MagicMock()


def _pipette(yaw, pitch=30):
    pip = Pipette.__new__(Pipette)
    pip.config = {"yaw": yaw, "pitch": pitch}
    pip._globalDirection = None
    pip._opts = {"searchHeight": 2e-3, "searchTipHeight": SEARCH_TIP_HEIGHT}
    pip.dm = _RecordingManager()

    scope = MagicMock()
    scope.getSurfaceDepth.return_value = SURFACE_DEPTH
    scope.globalPosition.return_value = [0.0, 0.0, 5e-3]
    cam = MagicMock()
    cam.globalCenterPosition.side_effect = lambda mode: CAMERA_CENTER.copy()
    pip.scopeDevice = lambda: scope
    pip.imagingDevice = lambda: cam
    return pip


@pytest.fixture(autouse=True)
def _named(monkeypatch):
    monkeypatch.setattr(Pipette, "name", lambda self: "Pipette1")


def _search_target(pip, distance):
    pip.goSearch(distance=distance)
    (spec,) = [s for s in pip.dm.specs if s.device is pip]
    return np.asarray(spec.position)


def _search_point():
    point = CAMERA_CENTER.copy()
    point[2] = SURFACE_DEPTH + SEARCH_TIP_HEIGHT
    return point


def test_zero_distance_puts_the_tip_at_the_search_point():
    assert np.allclose(_search_target(_pipette(yaw=0), 0), _search_point())


@pytest.mark.parametrize("yaw", [0, 90, 135, 180, 270])
def test_positive_distance_holds_the_tip_back_along_its_axis(yaw):
    pip = _pipette(yaw=yaw)
    distance = 50e-6

    offset = _search_target(pip, distance) - _search_point()

    assert np.allclose(offset, -pip.globalDirection() * distance)
    # back along a downward-pointing pipette is also upward, away from the sample
    assert offset[2] > 0


def test_negative_distance_puts_the_tip_past_center():
    pip = _pipette(yaw=0)

    offset = _search_target(pip, -50e-6) - _search_point()

    assert offset[0] > 0


def test_opposing_pipettes_stop_on_their_own_sides():
    distance = 50e-6
    left = _search_target(_pipette(yaw=0), distance)  # tip points +x, manipulator at -x
    right = _search_target(_pipette(yaw=180), distance)  # tip points -x, manipulator at +x

    center_x = CAMERA_CENTER[0]
    assert left[0] < center_x < right[0]
    assert right[0] - left[0] == pytest.approx(2 * distance * np.cos(np.radians(30)))
