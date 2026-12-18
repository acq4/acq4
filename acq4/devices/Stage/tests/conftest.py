from unittest.mock import patch

import pytest

from acq4.devices.MockStage import MockStage
from acq4.panic import GlobalHalt
from acq4.util import Qt


class _MockCamera(Qt.QObject):
    """Just enough camera for ManipulatorAxesCalibrationWindow to wire itself up."""

    sigGlobalTransformChanged = Qt.Signal(object, object)


class _MockDM:
    def __init__(self):
        self.globalHalt = GlobalHalt()
        self.camera = _MockCamera()

    def declareInterface(self, name, interfaces, obj):
        pass

    def getDevice(self, name):
        return self.camera

    def readConfigFile(self, fn):
        return {}


@pytest.fixture
def make_manipulator():
    """Return a factory for limit-free MockStage manipulators; each is quit at teardown."""
    mock_dm = _MockDM()
    devices = []

    def make(nAxes=4, scale=None):
        config = {
            "driver": "MockStage",
            "nAxes": nAxes,
            "imagingDevice": "Cam",
            "slowSpeed": 1.0,
            "fastSpeed": 1.0,
        }
        if scale is not None:
            config["scale"] = list(scale)
        dev = MockStage(mock_dm, config, f"Stage{len(devices)}")
        devices.append(dev)
        return dev

    with patch("acq4.Manager.Manager.single") as single:
        single.return_value = mock_dm
        yield make
        for dev in devices:
            dev.quit()
