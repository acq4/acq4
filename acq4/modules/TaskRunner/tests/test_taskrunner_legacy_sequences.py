"""Task Runner protocols saved before the stim generator used neuroanalysis names keep their sequence
parameter selection: loading converts the legacy generator state, and the saved check state and nesting
follow the renamed sequences."""

import copy
from types import SimpleNamespace

import pytest

import pyqtgraph.configfile as configfile
from acq4.devices.Device import TaskGui
from acq4.modules.TaskRunner.TaskRunner import TaskRunner
from acq4.tests.task_fakes import FakeManager
from acq4.util import Qt
from acq4.util.generator.StimGenerator import StimGenerator
from acq4.util.generator.stimstate import legacySequenceRenames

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
    ('Gen', 'Pulse_length', False, []),
    ('Gen', 'PulseTrain_period', True, [('Gen', 'PulseTrain_length', True)]),
]


class _GenTaskGui(TaskGui):
    """A device dock that is one stim generator, saved under 'waveGeneratorWidget' as MultiClamp's is."""

    def __init__(self, dev, taskRunner):
        TaskGui.__init__(self, dev, taskRunner)
        self.gen = StimGenerator(self)
        self.gen.setMeta('x', units='s', siPrefix=True)
        self.gen.setMeta('y', units='A', siPrefix=True)
        self.gen.setMeta('xy', units='C', siPrefix=True)
        self.gen.sigParametersChanged.connect(lambda: self.sigSequenceChanged.emit(dev.name()))

    def saveState(self):
        return {'waveGeneratorWidget': self.gen.saveState()}

    def restoreState(self, state):
        self.gen.loadState(state['waveGeneratorWidget'])

    def sequenceRenames(self, state):
        return StimGenerator.sequenceRenames(state['waveGeneratorWidget'])

    def listSequence(self):
        return self.gen.listSequences()


class _GenDevice:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name

    def taskInterface(self, taskRunner):
        return _GenTaskGui(self, taskRunner)


class _Manager(FakeManager):
    """The parts of Manager that TaskRunner and UiState use, with one generator device, 'Gen'."""

    def __init__(self, configDir):
        FakeManager.__init__(self, [_GenDevice('Gen')])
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
    """Write a task file holding device 'Gen' with generator state *genState* and sequence list *params*."""
    configfile.writeConfigFile({
        'protocol': {'conf': {}, 'params': params, 'windowState': '', 'analysis': {}},
        'devices': {'Gen': {'waveGeneratorWidget': genState}},
    }, str(path))


def _load(runner, path):
    runner.loadTask(SimpleNamespace(name=lambda: str(path)))
    return runner.ui.sequenceParamList


def test_legacy_task_keeps_check_state_and_nesting(runner, tmp_path):
    path = tmp_path / 'legacy.cfg'
    _writeTask(path, {'stimuli': copy.deepcopy(LEGACY_STIMULI), 'advancedMode': False}, LEGACY_PARAMS)
    plist = _load(runner, path)

    assert plist.saveState() == [
        ('Gen', 'Pulse_duration', False, []),
        ('Gen', 'PulseTrain_interval', True, [('Gen', 'PulseTrain_pulse_duration', True)]),
    ]
    # one axis: the nested sequence runs in lockstep, the unchecked one not at all
    ((dev, param, values, childs),) = plist.listParams()
    assert (dev, param, len(values), childs) == ('Gen', 'PulseTrain_interval', 3, [('Gen', 'PulseTrain_pulse_duration')])

    # saved again, the task is in the current format and reloads with the same selection
    runner.saveTask(SimpleNamespace(name=lambda: str(tmp_path / 'current.cfg')))
    saved = configfile.readConfigFile(str(tmp_path / 'current.cfg'))
    genState = saved['devices']['Gen']['waveGeneratorWidget']
    assert StimGenerator.sequenceRenames(genState) == {}
    assert _load(runner, tmp_path / 'current.cfg').saveState() == plist.saveState()


def test_current_task_selection_is_loaded_as_saved(runner, tmp_path, qtbot):
    gen = StimGenerator()
    qtbot.addWidget(gen)
    gen.loadState({'stimuli': copy.deepcopy(LEGACY_STIMULI), 'advancedMode': False})
    params = [
        ('Gen', 'PulseTrain_pulse_duration', False, []),
        ('Gen', 'Pulse_duration', True, [('Gen', 'PulseTrain_interval', True)]),
    ]
    path = tmp_path / 'current.cfg'
    _writeTask(path, gen.saveState(), params)
    assert _load(runner, path).saveState() == params


def test_legacy_renames():
    state = copy.deepcopy(LEGACY_STIMULI)
    state['Pulse 2'] = state.pop('Pulse')  # legacy sequence names kept spaces; current ones don't
    assert legacySequenceRenames(state) == {
        'Pulse 2_start': 'Pulse_2_start_time',
        'Pulse 2_length': 'Pulse_2_duration',
        'Pulse 2_amplitude': 'Pulse_2_amplitude',
        'Pulse 2_sum': 'Pulse_2_sum',
        'PulseTrain_start': 'PulseTrain_start_time',
        'PulseTrain_length': 'PulseTrain_pulse_duration',
        'PulseTrain_period': 'PulseTrain_interval',
        'PulseTrain_pulse_number': 'PulseTrain_n_pulses',
    }
    # the generator loads a legacy state it can't convert in advanced mode, under its saved names
    state['Sine'] = {'type': 'sineWave'}
    assert legacySequenceRenames(state) == {}
