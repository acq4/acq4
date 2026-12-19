"""StimsetRunner on the real MockClamp (neuroanalysis ModelCell) and the mock NI-DAQ, kept short.

The quick counterpart of ``test_mock_chain``: real analysis functions, buildSweep, MockClamp tasks
and parameter store, with the mock clock sped up. The VC set is a production stimset. The ramp is
PSQ_Ramp on a 2.2 s ramp stimset: the ModelCell takes over a minute to simulate the production
ramp's 21.5 s sweep.
"""

from __future__ import annotations

import pytest

from acq4.util.allen_stimsets.notebook import Keys, Notebook
from acq4.util.allen_stimsets.runner import StimsetRunner
from acq4.util.allen_stimsets.stimset import EpochDef, StimsetDef, loadProductionStimsets

from .test_mock_chain import ampState, mockRig, runInThread

SPEED = 10.0
BREAK_IN = 'EXTPBREAKN180424_DA_0'
RAMP = 'X7RampShort_DA_0'


def shortRamp() -> StimsetDef:
    """One 2.2 s ramp sweep to 3 nA, which makes the ModelCell spike after about 300 ms of ramp."""
    epochs = [
        EpochDef('square', 500.0),
        EpochDef('ramp', 700.0, 3000.0),
        EpochDef('square', 1000.0),
    ]
    params = {
        'SamplingMultiplier': 4.0,
        'NumberOfSpikes': 1.0,
        'NumberOfPassingSweeps': 1.0,
        'AsyncQCChannels': [3.0],
    }
    return StimsetDef(RAMP, epochs, 1, 0.0, 'PSQ_Ramp', params)


def storedClampData(sweepDir):
    (name,) = [f for f in sweepDir.ls() if f.endswith('.ma')]
    return sweepDir[name].read()


@pytest.fixture
def rig(tmp_path):
    with mockRig(tmp_path / 'cell', SPEED) as (dm, clamp, storage):
        yield dm, clamp, storage


def test_production_vc_set_and_ic_ramp_zero_command_on_mock_clamp(rig, monkeypatch):
    dm, clamp, storage = rig
    stimsets = loadProductionStimsets()
    stimsets[RAMP] = shortRamp()
    clamp.setAutoBiasTarget(-75e-3)  # the ModelCell's resting potential
    modes = []
    setMode = clamp.setMode

    def loggedSetMode(mode):
        modes.append(mode)
        setMode(mode)

    monkeypatch.setattr(clamp, 'setMode', loggedSetMode)
    notebook = Notebook(storage)
    runner = StimsetRunner(
        clamp,
        stimsets,
        notebook,
        storage,
        manager=dm,
        testPulseDuringIti=False,
        updateInterval=0.02,  # s; several partial results per sped-up sweep
    )
    before = ampState(clamp)

    runInThread(lambda: runner.runSet(BREAK_IN))
    assert ampState(clamp) == before
    vcSweeps = notebook.sweeps('AR')
    assert vcSweeps and all(Keys.SWEEP_QC in r.values for r in vcSweeps)
    vcSweep = storage['AllenStimsets_000'][f'{BREAK_IN}_000']['sweep_000']
    assert storedClampData(vcSweep).columnUnits(0, 'primary') == 'A'

    del modes[:]
    runInThread(lambda: runner.runSet(RAMP))
    assert ampState(clamp) == before
    info = storage['AllenStimsets_001'][f'{RAMP}_000']['sweep_000'].info()
    assert info['commandZero'] is not None, info['midSweep']
    assert info['commandZero']['commandZeroedAt'] > 0
    assert modes[-3:] == ['IC', 'I=0', 'IC']  # the set's mode, the cutoff, back after the sweep
    stored = storedClampData(storage['AllenStimsets_001'][f'{RAMP}_000']['sweep_000'])
    assert stored.columnUnits(0, 'primary') == 'V'
    (ramp,) = notebook.sweeps('RA')
    assert ramp.values[Keys.SPIKE_DETECT] is True
