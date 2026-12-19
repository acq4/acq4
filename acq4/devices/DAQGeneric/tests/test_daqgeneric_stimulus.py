"""DAQGeneric records each channel's neuroanalysis stimulus: task GUIs put it in the command,
and DAQGenericTask.getResult writes its saved state to Protocol[<channel>]['stimulus']."""

import numpy as np
import pytest
from MetaArray import MetaArray
from neuroanalysis import stimuli
from pyqtgraph import PlotWidget

from acq4.devices.DAQGeneric import DAQGeneric
from acq4.devices.DAQGeneric.DaqChannelGui import OutputChannelGui
from acq4.devices.DAQGeneric.taskGUI import DAQGenericTaskGui
from acq4.devices.DAQGeneric.tests.daq_task_fakes import (
    WaveDAQ, addPulse, assertSavedStimulus, checkLegacyGeneratorRestore, runDeviceCommand,
)
from acq4.tests.task_fakes import FakeManager
from acq4.tests.task_gui_fakes import FakeDaqDevice, FakeDaqDock, FakeTaskRunner, disposeDock
from acq4.util import Qt

RATE = 10e3
NPTS = 1000
AO, AI0 = '/Dev1/ao0', '/Dev1/ai0'
CHANNELS = {
    'command': {'device': 'DAQ', 'channel': AO, 'type': 'ao', 'units': 'V'},
    'primary': {'device': 'DAQ', 'channel': AI0, 'type': 'ai', 'units': 'A'},
}


@pytest.fixture
def dm():
    dm = FakeManager()
    WaveDAQ(dm)
    DAQGeneric(dm, {'channels': {k: dict(v) for k, v in CHANNELS.items()}}, 'Gen')
    return dm


def _run(dm, genCmd):
    """Run *genCmd* for device 'Gen' through a real Manager.Task; return (DAQGenericTask, result)."""
    task, result = runDeviceCommand(dm, 'Gen', genCmd, RATE, NPTS)
    return task.tasks['Gen'], result['Gen']


def _stimulus():
    return stimuli.Stimulus(description='StimGenerator', units='V', items=[
        stimuli.Offset(-60e-3),
        stimuli.SquarePulse(start_time=0.01, duration=0.02, amplitude=10e-3),
    ])


def test_getResult_records_saved_stimulus(dm):
    stim = _stimulus()
    wave = stim.eval(n_pts=NPTS, sample_rate=RATE).data
    written = []
    lowLevelConf = {'mockFunc': lambda data, dt: written.append(data)}
    chCmd = {'command': wave, 'holding': -60e-3, 'stimulus': stim, 'lowLevelConf': lowLevelConf}
    cmd = {'command': chCmd, 'primary': {'record': True}}
    _, result = _run(dm, cmd)

    assert len(written) == 1  # lowLevelConf reached the driver
    np.testing.assert_allclose(result['Channel': 'command'].asarray(), wave)
    prot = result._info[-1]['Protocol']
    saved = prot['command']['stimulus']
    assertSavedStimulus(saved, stim)
    assert 'command' not in prot['command']
    assert 'lowLevelConf' not in prot['command']
    assert prot['command']['holding'] == -60e-3
    assert prot['primary'] == {'record': True}

    # the live command is untouched
    assert chCmd['stimulus'] is stim
    assert chCmd['command'] is wave
    assert chCmd['lowLevelConf'] is lowLevelConf and list(lowLevelConf) == ['mockFunc']
    assert set(cmd) == {'command', 'primary'}


def test_getResult_repeatable(dm):
    cmd = {'command': {'command': np.zeros(NPTS), 'stimulus': _stimulus()}}
    genTask, result = _run(dm, cmd)
    first = result._info[-1]['Protocol']
    assert genTask.getResult()._info[-1]['Protocol'] == first
    # the same command run again, as a repeated task sequence does
    _, again = _run(dm, cmd)
    assert again._info[-1]['Protocol'] == first
    assert 'stimulus' in first['command']


def test_getResult_without_stimulus(dm):
    cmd = {'command': {'command': np.zeros(NPTS)}}
    _, result = _run(dm, cmd)
    assert result._info[-1]['Protocol'] == {'command': {}}


def test_saved_stimulus_survives_metaarray_file(dm, tmp_path):
    stim = _stimulus()
    cmd = {'command': {'command': np.zeros(NPTS), 'stimulus': stim}}
    _, result = _run(dm, cmd)
    fn = str(tmp_path / 'result.ma')
    result.write(fn)
    loaded = MetaArray(file=fn)
    assert stimuli.Stimulus.load(loaded._info[-1]['Protocol']['command']['stimulus']) == stim


## OutputChannelGui.generateTask


class _ParentGui(Qt.QWidget):
    """The task dock holding the channel, with a settable holding value."""
    holding = -60e-3

    def getChanHolding(self, chan):
        return self.holding


@pytest.fixture
def channelGui(qtbot):
    parent = _ParentGui()
    qtbot.addWidget(parent)
    runner = FakeTaskRunner(devices={'DAQ': FakeDaqDock(RATE, NPTS)})
    dev = FakeDaqDevice('DAQGenericDev', {})
    plot = PlotWidget()  # closed by gui.quit()
    gui = OutputChannelGui(parent, 'command', {'type': 'ao', 'units': 'V'}, plot, dev, runner)
    gui._refs = (parent, runner, dev)
    yield gui
    gui.quit()


def _addPulse(gen):
    return addPulse(gen, [10e-3, 20e-3])


def test_generateTask_simple_mode(channelGui):
    gen = channelGui.ui.waveGeneratorWidget
    _addPulse(gen)
    assert channelGui.ui.functionCheck.isChecked()

    for params, amp in [({}, 10e-3), ({'Pulse_amplitude': 1}, 20e-3)]:
        prot = channelGui.generateTask(params)
        stim = prot['stimulus']
        assert isinstance(stim, stimuli.Stimulus)
        assert [type(i) for i in stim.items] == [stimuli.Offset, stimuli.SquarePulse]
        assert stim.items[0].amplitude == -60e-3
        assert stim.items[1].amplitude == amp
        np.testing.assert_array_equal(stim.eval(n_pts=NPTS, sample_rate=RATE).data, prot['command'])


def test_generateTask_offset_follows_holding(channelGui):
    _addPulse(channelGui.ui.waveGeneratorWidget)
    channelGui.taskGui().holding = -70e-3
    prot = channelGui.generateTask()
    assert prot['stimulus'].items[0].amplitude == -70e-3
    assert prot['command'][0] == -70e-3


def test_generateTask_advanced_mode(channelGui):
    gen = channelGui.ui.waveGeneratorWidget
    _addPulse(gen)
    gen.ui.functionText.setPlainText('pulse(10*ms, 10*ms, 10*mV)')  # advanced mode, no stim(...)
    assert gen.advancedMode
    prot = channelGui.generateTask()
    assert 'command' in prot
    assert 'stimulus' not in prot


def test_generateTask_function_disabled(channelGui):
    _addPulse(channelGui.ui.waveGeneratorWidget)
    channelGui.ui.functionCheck.setChecked(False)
    prot = channelGui.generateTask()
    assert 'command' not in prot
    assert 'stimulus' not in prot


## DAQGenericTaskGui.sequenceRenames


def test_task_gui_reports_legacy_sequence_renames(qtbot):
    """The renames are reported under the channel-prefixed names listSequence() gives after the load."""
    runner = FakeTaskRunner(devices={'DAQ': FakeDaqDock(RATE, NPTS)})
    dev = FakeDaqDevice('Gen', {'Out': {'type': 'ao', 'units': 'V'}, 'In': {'type': 'ai', 'units': 'V'}})
    gui = DAQGenericTaskGui(dev, runner)
    try:
        def setGenState(state, genState):
            state['channels']['Out']['waveGeneratorWidget'] = genState

        checkLegacyGeneratorRestore(gui, setGenState, prefix='Out.')
    finally:
        disposeDock(gui)
