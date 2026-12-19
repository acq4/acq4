"""Task Runner protocols saved before the stim generator used neuroanalysis names keep their sequence
parameter selection: loading converts the legacy generator state, and the saved check state and nesting
follow the renamed sequences. Device docks are the real DAQGeneric and Camera task GUIs."""

import copy
import logging
from types import SimpleNamespace

import pytest

import pyqtgraph.configfile as configfile
from acq4.devices.Camera.taskGUI import CameraTaskGui
from acq4.devices.DAQGeneric.taskGUI import DAQGenericTaskGui
from acq4.devices.Device import TaskGui
from acq4.modules.TaskRunner.TaskRunner import TaskRunner
from acq4.tests.task_fakes import FakeManager
from acq4.tests.task_gui_fakes import FakeDaqDevice
from acq4.util import Qt

RATE = 10e3
NPTS = 1000

# 'stimuli' state written by the pre-neuroanalysis StimParamSet.getState()
LEGACY_STIMULI = {
    'Pulse': {
        'type': 'pulse',
        'start': {'sequence': 'off', 'value': 0.01},
        'length': {'sequence': 'list', 'list': '1*ms, 2*ms', 'value': 0.001},
        'amplitude': {'sequence': 'off', 'value': 1e-10},
        'sum': {'affect': 'length', 'sequence': 'off', 'value': 1e-13},
    },
    'PulseTrain': {
        'type': 'pulseTrain',
        'start': {'sequence': 'off', 'value': 0.05},
        'length': {'sequence': 'list', 'list': '1*ms, 2*ms, 3*ms', 'value': 0.001},
        'amplitude': {'sequence': 'off', 'value': 1e-9},
        'sum': {'affect': 'amplitude', 'sequence': 'off', 'value': 1e-12},
        'period': {'sequence': 'list', 'list': '10*ms, 20*ms, 30*ms', 'value': 0.02},
        'pulse_number': {'sequence': 'off', 'value': 4},
    },
}

# Task Runner's saved sequence list: Pulse_length unchecked, PulseTrain_length nested under PulseTrain_period
LEGACY_PARAMS = [
    ('Gen', 'Out.Pulse_length', False, []),
    ('Gen', 'Out.PulseTrain_period', True, [('Gen', 'Out.PulseTrain_length', True)]),
]


class _DaqDock(TaskGui):
    """The DAQ's dock: the record's rate and length, as the NiDAQ dock gives them to channel docks."""

    sigChanged = Qt.Signal(object)

    def currentState(self):
        return {'rate': RATE, 'numPts': NPTS}


class _Daq(FakeDaqDevice):
    def __init__(self):
        FakeDaqDevice.__init__(self, 'DAQ', {})

    def taskInterface(self, taskRunner):
        return _DaqDock(self, taskRunner)


class _GenDevice(FakeDaqDevice):
    """A DAQGeneric device with a generator-driven output channel 'Out' and an input 'In'."""

    logger = logging.getLogger(__name__)

    def __init__(self):
        FakeDaqDevice.__init__(self, 'Gen', {'Out': {'type': 'ao', 'units': 'A'}, 'In': {'type': 'ai', 'units': 'V'}})

    def taskInterface(self, taskRunner):
        return DAQGenericTaskGui(self, taskRunner)


class _Camera(FakeDaqDevice):
    """A camera whose dock saves its DAQGeneric state under 'daqState', with a recorded exposure channel."""

    logger = logging.getLogger(__name__)

    def __init__(self):
        FakeDaqDevice.__init__(self, 'Cam', {'exposure': {'type': 'ai', 'units': 'V'}})

    def listParams(self, params):
        return {'triggerMode': (['Normal', 'TriggerStart'], True, True, [])}

    def taskInterface(self, taskRunner):
        return CameraTaskGui(self, taskRunner)


class _Manager(FakeManager):
    """The parts of Manager that TaskRunner and UiState use."""

    def __init__(self, configDir):
        FakeManager.__init__(self, [_Daq(), _GenDevice(), _Camera()])
        self.configDir = configDir
        self.files = {}

    def listDevices(self):
        return list(self.devices)

    def readConfigFile(self, fileName, missingOk=True):
        return self.files.get(fileName, {})

    def writeConfigFile(self, data, fileName):
        self.files[fileName] = data

    def moduleHasQuit(self, mod):
        pass


@pytest.fixture
def runner(qtbot, tmp_path, monkeypatch):
    manager = _Manager(str(tmp_path))
    monkeypatch.setattr("acq4.Manager.Manager.single", manager, raising=False)
    monkeypatch.setattr(
        "acq4.util.LogWindow.get_log_window", lambda: SimpleNamespace(raise_window=lambda: None)
    )
    taskDir = tmp_path / 'protocols'
    taskDir.mkdir()
    tr = TaskRunner(manager, 'TaskRunner', {'taskDir': str(taskDir)})
    yield tr
    tr.clearDocks()
    tr.win.close()


def _writeTask(path, genState, params):
    """Write a task file holding device 'Gen' with output generator state *genState*, a camera, and
    sequence list *params*.
    """
    configfile.writeConfigFile({
        'protocol': {'conf': {}, 'params': params, 'windowState': '', 'analysis': {}},
        'devices': {'Gen': {'channels': {'Out': {'waveGeneratorWidget': genState}}}, 'Cam': {}},
    }, str(path))


def _load(runner, path, caplog):
    """Load task *path*; check that every dock loaded without an error. Return the sequence list."""
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        runner.loadTask(SimpleNamespace(name=lambda: str(path)))
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert runner.docks['Cam'].widget().sequenceRenames() == {}
    return runner.ui.sequenceParamList


def test_legacy_task_keeps_check_state_and_nesting(runner, tmp_path, caplog):
    path = tmp_path / 'legacy.cfg'
    _writeTask(path, {'stimuli': copy.deepcopy(LEGACY_STIMULI), 'advancedMode': False}, LEGACY_PARAMS)
    plist = _load(runner, path, caplog)

    assert plist.saveState() == [
        ('Gen', 'Out.Pulse_duration', False, []),
        ('Gen', 'Out.PulseTrain_interval', True, [('Gen', 'Out.PulseTrain_pulse_duration', True)]),
    ]
    # one axis: the nested sequence runs in lockstep, the unchecked one not at all
    ((dev, param, values, childs),) = plist.listParams()
    assert (dev, param, len(values), childs) == (
        'Gen', 'Out.PulseTrain_interval', 3, [('Gen', 'Out.PulseTrain_pulse_duration')])

    # saved again, the task is in the current format and reloads with the same selection
    runner.saveTask(SimpleNamespace(name=lambda: str(tmp_path / 'current.cfg')))
    assert _load(runner, tmp_path / 'current.cfg', caplog).saveState() == plist.saveState()
    assert runner.docks['Gen'].widget().sequenceRenames() == {}


def test_legacy_task_without_advanced_mode_keeps_saved_names(runner, tmp_path, caplog):
    # saved before 'advancedMode' existed: the generator's sequences come from its saved params, unrenamed
    genState = {
        'stimuli': copy.deepcopy(LEGACY_STIMULI),
        'function': 'pulse(10*ms, Pulse_length, 100*pA) + pulse(PulseTrain_period, PulseTrain_length, 1*nA)',
        'params': {
            'Pulse_length': {'default': '1*ms', 'sequence': 'list', 'list': '1*ms, 2*ms'},
            'PulseTrain_length': {'default': '1*ms', 'sequence': 'list', 'list': '1*ms, 2*ms, 3*ms'},
            'PulseTrain_period': {'default': '20*ms', 'sequence': 'list', 'list': '10*ms, 20*ms, 30*ms'},
        },
    }
    path = tmp_path / 'legacy.cfg'
    _writeTask(path, genState, LEGACY_PARAMS)
    assert _load(runner, path, caplog).saveState() == LEGACY_PARAMS


def test_current_task_selection_is_loaded_as_saved(runner, tmp_path, caplog):
    path = tmp_path / 'legacy.cfg'
    _writeTask(path, {'stimuli': copy.deepcopy(LEGACY_STIMULI), 'advancedMode': False}, [])
    _load(runner, path, caplog)
    genState = runner.docks['Gen'].widget().saveState()['channels']['Out']['waveGeneratorWidget']
    params = [
        ('Gen', 'Out.PulseTrain_pulse_duration', False, []),
        ('Gen', 'Out.Pulse_duration', True, [('Gen', 'Out.PulseTrain_interval', True)]),
    ]
    path = tmp_path / 'current.cfg'
    _writeTask(path, genState, params)
    assert _load(runner, path, caplog).saveState() == params
