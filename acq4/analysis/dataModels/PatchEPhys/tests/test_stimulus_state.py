import subprocess
import sys

import pytest
from neuroanalysis import stimuli

from acq4.analysis.dataModels.PatchEPhys import getPulseTiming
from acq4.util.generator.stimstate import stimulusFromState

LEGACY = {
    'Pulse': {
        'type': 'pulse',
        'start': {'sequence': 'off', 'value': 0.01},
        'length': {'sequence': 'off', 'value': 0.02},
        'amplitude': {'sequence': 'off', 'value': -5e-11},
        'sum': {'affect': 'length', 'sequence': 'off', 'value': 1e-12},
    },
    'PulseTrain': {
        'type': 'pulseTrain',
        'start': {'sequence': 'off', 'value': 0.05},
        'length': {'sequence': 'off', 'value': 0.002},
        'amplitude': {'sequence': 'off', 'value': 1.0},
        'interpulse_length': {'sequence': 'off', 'value': 0.01},
        'pulse_number': {'sequence': 'range', 'start': 3, 'stop': 8, 'steps': 6, 'value': 4},
    },
}


def _item(name, stim):
    return {'name': name, 'stimulus': stim.save(), 'sequences': {}, 'ui': {}}


NEW = {'format': 2, 'items': [
    _item('Pulse', stimuli.SquarePulse(start_time=0.01, duration=0.02, amplitude=-5e-11, description='Pulse')),
    _item('PulseTrain', stimuli.SquarePulseTrain(
        start_time=0.05, n_pulses=4, pulse_duration=0.002, amplitude=1.0, interval=0.01, description='PulseTrain')),
    _item('Sine', stimuli.Sine(start_time=0, duration=0.1, frequency=10, amplitude=1.0, description='Sine')),
]}


@pytest.mark.parametrize('state', [LEGACY, NEW], ids=['legacy', 'new'])
def test_pulse_timing(state):
    assert getPulseTiming(state) == (0.01, 0.02)
    assert getPulseTiming(state, 'PulseTrain') == (0.05, 0.002)


@pytest.mark.parametrize('state', [LEGACY, NEW], ids=['legacy', 'new'])
def test_pulse_train_item(state):
    train = stimulusFromState(state, 'PulseTrain')
    assert isinstance(train, stimuli.SquarePulseTrain)
    assert (train.start_time, train.pulse_duration, train.interval, train.n_pulses) == (0.05, 0.002, 0.01, 4)


@pytest.mark.parametrize('state', [LEGACY, NEW, {}], ids=['legacy', 'new', 'empty'])
def test_missing_item_raises_keyerror(state):
    with pytest.raises(KeyError):
        getPulseTiming(state, 'Nope')


def test_non_square_item_raises_typeerror():
    with pytest.raises(TypeError, match='Sine'):
        getPulseTiming(NEW, 'Sine')


# valid in the legacy generator but rejected by SquarePulseTrain: pulses overlap
LEGACY_OVERLAPPING_TRAIN = {
    'type': 'pulseTrain',
    'start': {'sequence': 'off', 'value': 0.0},
    'length': {'sequence': 'off', 'value': 0.02},
    'amplitude': {'sequence': 'off', 'value': 1.0},
    'period': {'sequence': 'off', 'value': 0.01},
    'pulse_number': {'sequence': 'off', 'value': 3},
}

# a type written by the generator of acq4 PR #651 that this format does not convert
LEGACY_SINE = {
    'type': 'sineWave',
    'start': {'sequence': 'off', 'value': 0.0},
    'length': {'sequence': 'off', 'value': 0.1},
}


@pytest.mark.parametrize('other', [LEGACY_OVERLAPPING_TRAIN, LEGACY_SINE], ids=['overlapping', 'unknown-type'])
def test_named_item_ignores_unloadable_items(other):
    state = {'Bad': other, 'Pulse': LEGACY['Pulse']}
    assert getPulseTiming(state) == (0.01, 0.02)
    new = dict(NEW, items=[{'name': 'Bad', 'stimulus': {'type': 'Bogus', 'args': {}}, 'sequences': {}, 'ui': {}}]
               + NEW['items'])
    assert getPulseTiming(new) == (0.01, 0.02)
    with pytest.raises(ValueError):
        stimulusFromState(state, 'Bad')


def test_legacy_single_pulse_longer_than_period():
    train = dict(LEGACY_OVERLAPPING_TRAIN, pulse_number={'sequence': 'off', 'value': 1})
    stim = stimulusFromState({'PulseTrain': train}, 'PulseTrain')
    assert (stim.n_pulses, stim.pulse_duration, stim.interval) == (1, 0.02, 0.01)
    assert getPulseTiming({'PulseTrain': train}, 'PulseTrain') == (0.0, 0.02)


@pytest.mark.parametrize('module', ['acq4.analysis.dataModels.PatchEPhys', 'acq4.util.generator.stimstate'])
def test_import_does_not_load_stimulus_editor(module):
    code = f"import sys, {module}; assert 'acq4.util.generator.StimParamSet' not in sys.modules"
    subprocess.run([sys.executable, '-c', code], check=True)


def test_unknown_format_raises_valueerror():
    with pytest.raises(ValueError):
        getPulseTiming({'format': 99, 'items': []})
