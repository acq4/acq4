"""NiDAQ task dock: saved states, including ones from before DAQ filtering was removed."""

import logging

import pytest

from acq4.devices.NiDAQ.taskGUI import NiDAQTask
from acq4.tests.task_gui_fakes import FakeTaskRunner, disposeDock


class _FakeManager:
    """A Manager with no devices."""

    def listDevices(self):
        """Return no device names."""
        return []


class _FakeDev:
    """The parts of the NiDAQ device its task dock uses."""

    dm = _FakeManager()

    def name(self):
        """Return 'DAQ'."""
        return 'DAQ'


OLD_STATE = {
    'rate': 50000.0,
    'downsample': 5,
    'triggerDevice': 'No Trigger',
    'denoiseMethod': 'Pointwise',
    'denoiseThreshold': 4.0,
    'denoiseWidth': 1,
    'filterMethod': 'Bessel',
    'besselCutoff': 2000.0,
    'besselOrder': 4,
    'besselBidirectional': True,
    'butterworthPassband': 20e3,
    'butterworthStopband': 40e3,
    'butterworthPassDB': 3.0,
    'butterworthStopDB': 40.0,
    'butterworthBidirectional': False,
}


@pytest.fixture
def gui(qtbot):
    """A NiDAQ task dock in a fake TaskRunner, disposed of after the test."""
    runner = FakeTaskRunner(params={'duration': 0.2})
    gui = NiDAQTask(_FakeDev(), runner)
    gui._runner = runner
    yield gui
    disposeDock(gui)


@pytest.mark.parametrize(
    'key, method', [('filterMethod', 'Bessel'), ('denoiseMethod', 'Pointwise')]
)
def test_old_state_requesting_filtering_raises(gui, key, method):
    state = {**OLD_STATE, 'filterMethod': 'None', 'denoiseMethod': 'None', key: method}
    gui.restoreState({'rate': 20000.0, 'downsample': 2, 'triggerDevice': 'No Trigger'})
    with pytest.raises(ValueError, match=f"{key}='{method}'"):
        gui.restoreState(state)
    assert gui.generateTask() == {
        'rate': 20000.0,
        'downsample': 2,
        'numPts': 4000,
    }  # nothing restored


def test_old_state_with_unfiltered_keys_restores(gui, caplog):
    with caplog.at_level(logging.WARNING, logger='acq4'):
        gui.restoreState({**OLD_STATE, 'filterMethod': 'None', 'denoiseMethod': 'None'})
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    cmd = gui.generateTask()
    assert cmd == {'rate': 50000.0, 'downsample': 5, 'numPts': 10000}
    assert set(gui.saveState()) == {'rate', 'downsample', 'triggerDevice'}


def test_generated_command_round_trips(gui):
    gui.restoreState({'rate': 20000.0, 'downsample': 2, 'triggerDevice': 'No Trigger'})
    assert gui.generateTask() == {'rate': 20000.0, 'downsample': 2, 'numPts': 4000}
    assert not any(hasattr(gui.ui, name) for name in ('filterCombo', 'denoiseCombo', 'besselCtrl'))
