import copy
import json
import logging

import numpy as np
import pytest
from neuroanalysis import stimuli

from acq4.util.generator.StimGenerator import StimGenerator
from acq4.util.generator.StimParamSet import (
    STIM_TYPES, STIM_TYPES_BY_MENU, SeqParameter, StimParamSet, formatValue,
)
from acq4.util.generator import waveforms
from acq4.util.generator.stimstate import (
    LegacyStateError, convertLegacyState, legacyItemStimulus, stimulusFromState,
)

RATE = 10e3
NPTS = 2000


@pytest.fixture
def gen(qtbot):
    g = StimGenerator()
    qtbot.addWidget(g)
    g.setMeta('x', units='s', siPrefix=True)
    g.setMeta('y', units='A', siPrefix=True)
    g.setMeta('xy', units='C', siPrefix=True)
    return g


def _add(container, menuName):
    container.addNew(menuName)
    return container.children()[-1]


def _setAmplitudes(item, value=1e-9):
    for path, p in item.iterSeqParams():
        if p.opts.get('axis') == 'y' and p.writable():
            p.setValue(value)


def _seqPoints(gen):
    """Yield every params dict of the generator's sequence space."""
    seqs = gen.listSequences()
    names = list(seqs)
    for idx in np.ndindex(*[len(seqs[n]) for n in names]):
        yield dict(zip(names, idx))


def _stim(gen, params=None):
    return gen.getSingleAndStimulus(RATE, NPTS, params)[1]


def _assertStimulusReproducesWave(gen):
    """At every sequence point, the recorded stimulus evaluates to the generated waveform."""
    for p in _seqPoints(gen):
        wave, stim = gen.getSingleAndStimulus(RATE, NPTS, p)
        np.testing.assert_allclose(stim.eval(n_pts=NPTS, sample_rate=RATE).data, wave, rtol=1e-12, atol=1e-20)


def _copyGen(gen, state):
    """Return a new StimGenerator with *gen*'s meta, loaded from *state*."""
    other = StimGenerator()
    for axis in ('x', 'y', 'xy'):
        other.setMeta(axis, **gen.meta[axis])
    other.loadState(copy.deepcopy(state))
    return other


TYPE_NAMES = [cls.menuName for cls in STIM_TYPES]


def test_removed_types():
    # the pre-neuroanalysis waveform types are no longer offered
    assert not {'Sine Wave', 'Square Wave', 'Saw Wave', 'List Wave', 'Steps'} & set(TYPE_NAMES)


@pytest.mark.parametrize('menuName', TYPE_NAMES)
def test_each_type(gen, menuName):
    item = _add(gen.stimParams, menuName)
    _setAmplitudes(item)
    assert not gen.advancedMode
    assert gen.test(), gen.ui.errorText.toPlainText()
    stim = _stim(gen)
    assert isinstance(stim, stimuli.Stimulus)
    assert stim.units == 'A'
    assert len(stim.items) == 1
    assert isinstance(stim.items[0], item.stimClass)
    assert stim.items[0].description == item.name()
    wave = gen.getSingle(RATE, NPTS)
    assert wave.shape == (NPTS,)
    if menuName not in ('Pwm', 'Filter'):  # empty inputs give zero output
        assert np.abs(wave).max() > 0
    # saved state built from the parameters matches neuroanalysis' own
    assert item.stimulusState() == stim.items[0].save()
    assert gen.functionString().startswith('stim(')
    _assertStimulusReproducesWave(gen)


@pytest.mark.parametrize('menuName', TYPE_NAMES)
def test_state_round_trip(gen, menuName):
    item = _add(gen.stimParams, menuName)
    _setAmplitudes(item)
    first = next(p for _, p in item.iterSeqParams())
    first['sequence'] = 'list'
    first['list'] = '1, 2'
    state = gen.saveState()
    assert state['stimuli']['format'] == 2
    json.dumps(state['stimuli'])

    other = StimGenerator()
    for axis in ('x', 'y', 'xy'):
        other.setMeta(axis, **gen.meta[axis])
    other.loadState(copy.deepcopy(state))
    assert not other.advancedMode
    assert other.saveState()['stimuli'] == state['stimuli']
    assert other.functionString() == gen.functionString()
    assert other.listSequences() == gen.listSequences()
    for p in _seqPoints(gen):
        np.testing.assert_array_equal(other.getSingle(RATE, NPTS, p), gen.getSingle(RATE, NPTS, p))
    other.close()


def test_axis_meta_and_units(gen):
    sine = _add(gen.stimParams, 'Sine')
    assert sine.param('amplitude').opts['units'] == 'A'
    assert sine.param('offset').opts['units'] == 'A'
    assert sine.param('duration').opts['units'] == 's'
    assert sine.param('frequency').opts['units'] == 'Hz'  # static, not axis meta
    assert sine.param('phase').opts.get('axis') is None
    gen.setMeta('y', units='V')
    assert sine.param('amplitude').opts['units'] == 'V'
    assert _stim(gen).units == 'V'


def test_root_units_from_suffix(gen):
    # MultiClamp sets 'suffix' rather than 'units'
    gen.meta['y'] = {}
    gen.setMeta('y', suffix='V', siPrefix=True)
    _add(gen.stimParams, 'Pulse')
    assert _stim(gen).units == 'V'


def test_offset(gen):
    pulse = _add(gen.stimParams, 'Pulse')
    pulse['amplitude'] = 1e-9
    gen.setOffset(-60e-3)
    stim = _stim(gen)
    assert isinstance(stim.items[0], stimuli.Offset)
    assert stim.items[0].amplitude == -60e-3
    assert isinstance(stim.items[1], stimuli.SquarePulse)
    wave = gen.getSingle(RATE, NPTS)
    assert wave[0] == -60e-3
    _assertStimulusReproducesWave(gen)


def test_no_offset_item_when_zero(gen):
    _add(gen.stimParams, 'Pulse')
    assert [type(i) for i in _stim(gen).items] == [stimuli.SquarePulse]


def test_empty_tree(gen):
    assert gen.functionString() == 'stim()'
    gen.setOffset(1.0)
    wave, stim = gen.getSingleAndStimulus(RATE, 10)
    np.testing.assert_array_equal(wave, np.ones(10))
    assert stim.items == (stimuli.Offset(1.0, description='holding'),)


def test_advanced_mode_records_single_stim_call(gen):
    pulse = _add(gen.stimParams, 'Pulse')
    pulse['amplitude'] = 1e-9
    seq = pulse.param('amplitude')
    seq['sequence'] = 'list'
    seq['list'] = '1e-9, 2e-9'
    gen.setOffset(-1e-9)
    simple = [gen.getSingleAndStimulus(RATE, NPTS, p) for p in _seqPoints(gen)]
    gen.forceAdvancedClicked()
    assert gen.advancedMode
    for p, (wave, stim) in zip(_seqPoints(gen), simple):
        advWave, advStim = gen.getSingleAndStimulus(RATE, NPTS, p)
        np.testing.assert_array_equal(advWave, wave)
        assert advStim == stim
        assert advStim.items[0] == stimuli.Offset(-1e-9, description='holding')


@pytest.mark.parametrize('func', [
    'stim(SquarePulse(start_time=10*ms, duration=10*ms, amplitude=1*nA)) + pulse(30*ms, 10*ms, 1*nA)',
    'stim(SquarePulse(start_time=10*ms, duration=10*ms, amplitude=1*nA)) * 2',
    'pulse(30*ms, 10*ms, 1*nA)',
    'a = stim(SquarePulse(start_time=10*ms, duration=10*ms, amplitude=1*nA))\nb = stim()\nreturn b + a',
])
def test_advanced_mode_no_stimulus_unless_result_is_one_stim_call(gen, func):
    gen.ui.functionText.setPlainText(func)
    assert gen.advancedMode
    wave, stim = gen.getSingleAndStimulus(RATE, NPTS)
    assert np.abs(wave).max() > 0
    assert stim is None


def test_advanced_mode_stim_output_read_only(gen):
    # changing stim()'s output in place would make the recorded stimulus wrong
    gen.ui.functionText.setPlainText(
        'a = stim(SquarePulse(start_time=10*ms, duration=10*ms, amplitude=1*nA))\na[0] = 1\nreturn a')
    assert gen.advancedMode
    with pytest.raises(ValueError, match='read-only'):
        gen.getSingle(RATE, NPTS)


@pytest.mark.parametrize('offset', [0, 1e-9])
def test_advanced_mode_view_of_stim_output(gen, offset):
    gen.setOffset(offset)
    gen.ui.functionText.setPlainText('stim(SquarePulse(start_time=10*ms, duration=10*ms, amplitude=1*nA))[:nPts]')
    assert gen.test(), gen.ui.errorText.toPlainText()
    wave, stim = gen.getSingleAndStimulus(RATE, NPTS)
    assert stim is None  # a view is not exactly the output of one stim() call
    np.testing.assert_allclose(wave[[0, 150]], [offset, offset + 1e-9])


def test_recorded_stimulus_is_the_delivered_one(gen):
    # the waveform and its stimulus come from one evaluation, so they agree even for a function that isn't
    # deterministic
    gen.ui.functionText.setPlainText(
        'stim(SquarePulse(start_time=10*ms, duration=10*ms, amplitude=np.random.rand()*nA))')
    wave = gen.getSingle(RATE, NPTS)  # a preview fills the cache
    for _ in range(2):
        cached, stim = gen.getSingleAndStimulus(RATE, NPTS)
        assert cached is wave
        np.testing.assert_array_equal(stim.eval(n_pts=NPTS, sample_rate=RATE).data, wave)


def test_stimulus_new_per_call(gen):
    # each call returns its own Stimulus, also from the cache, with the current units
    _add(gen.stimParams, 'Pulse')
    s1 = _stim(gen)
    s2 = _stim(gen)
    assert s2 == s1
    assert s2 is not s1
    assert s2.items[0] is not s1.items[0]
    gen.setMeta('y', units='V')
    assert (s1.units, _stim(gen).units) == ('A', 'V')


def _countEvaluations(gen, monkeypatch):
    calls = []
    evaluate = gen._evalFunction

    def counted(rate, nPts, params, evalStimuli=True):
        calls.append((rate, nPts, dict(params), evalStimuli))
        return evaluate(rate, nPts, params, evalStimuli)
    monkeypatch.setattr(gen, '_evalFunction', counted)
    return calls


@pytest.mark.parametrize('sequenced', [False, True])
def test_one_evaluation_per_edit(gen, monkeypatch, sequenced):
    # an edit evaluates the default point once, at the real rate, and the preview it triggers reuses that
    sine = _add(gen.stimParams, 'Sine')
    sine['amplitude'] = 1e-9
    if sequenced:
        sine.param('amplitude')['sequence'] = 'list'
        sine.param('amplitude')['list'] = '1e-9, 2e-9'
    gen.ui.autoUpdateCheck.setChecked(True)
    previews = []
    gen.sigDataChanged.connect(lambda: previews.append(gen.getSingle(RATE, NPTS)))
    gen.getSingle(RATE, NPTS)
    calls = _countEvaluations(gen, monkeypatch)
    sine['frequency'] = 200.0
    assert calls == [(RATE, NPTS, {}, True)]
    assert len(previews) == 1


def test_sequence_only_edit_refreshes(gen):
    # editing only a sequence leaves the function text as it was, but still re-tests and updates
    pulse = _add(gen.stimParams, 'Pulse')
    pulse['amplitude'] = 1e-9
    amp = pulse.param('amplitude')
    amp['sequence'] = 'list'
    amp['list'] = '1e-9, 2e-9'
    gen.ui.autoUpdateCheck.setChecked(True)
    text = gen.functionString()
    emitted = []
    gen.sigFunctionChanged.connect(lambda: emitted.append('function'))
    gen.sigDataChanged.connect(lambda: emitted.append('data'))

    amp['list'] = '1e-9, bogus('
    assert gen.functionString() == text
    assert gen.ui.errorText.toPlainText().startswith('Error in parameter list')
    assert emitted == []

    amp['list'] = '1e-9, 3e-9'
    assert gen.functionString() == text
    assert gen.ui.errorText.toPlainText() == ''
    assert {'function', 'data'} <= set(emitted)
    np.testing.assert_allclose(gen.listSequences()['Pulse_amplitude'], [1e-9, 3e-9])


def test_advanced_test_tolerates_low_rate(gen):
    # until a device asks for a waveform, test() checks at rate 1, where evaluating a Sine would fail the
    # Nyquist check
    sine = _add(gen.stimParams, 'Sine')
    sine['amplitude'] = 1e-9
    gen.forceAdvancedClicked()
    assert gen.test(), gen.ui.errorText.toPlainText()


def test_invalid_parameters_reported(gen):
    pulse = _add(gen.stimParams, 'Pulse')
    pulse['duration'] = -1
    assert not gen.test()
    assert 'duration' in gen.ui.errorText.toPlainText()


def test_invalid_default_reported_when_sequence_points_valid(gen):
    # the unsequenced default is part of the stimulus, so it must be valid even if no sequence point uses it
    train = _add(gen.stimParams, 'Pulse Train')
    train['amplitude'] = 1e-9
    train['n_pulses'] = 2
    train['interval'] = 0.03
    train['pulse_duration'] = 0.02
    train['interval'] = 0.01
    interval = train.param('interval')
    interval['sequence'] = 'list'
    interval['list'] = '30*ms, 40*ms'
    assert not gen.test()
    assert 'interval must be >= pulse_duration' in gen.ui.errorText.toPlainText()
    for p, expected in zip(_seqPoints(gen), [0.03, 0.04]):
        wave, stim = gen.getSingleAndStimulus(RATE, NPTS, p)
        assert stim.items[0].interval == expected
        np.testing.assert_array_equal(stim.eval(n_pts=NPTS, sample_rate=RATE).data, wave)


def test_simple_mode_error_at_real_sample_rate(gen):
    sine = _add(gen.stimParams, 'Sine')
    sine['amplitude'] = 1e-9
    gen.getSingle(RATE, NPTS)
    assert gen.test()
    sine['frequency'] = RATE  # above Nyquist only at the real rate
    assert not gen.test()
    assert 'twice the frequency' in gen.ui.errorText.toPlainText()


def test_advanced_mode_error_at_real_sample_rate(gen):
    func = ("stim(Filter(input=Stimulus(items=[Noise(start_time=0, duration=0.1, sigma=1*nA, mean=0, seed=1)]), "
            "filter_type='bessel', cutoff={}))")
    gen.ui.functionText.setPlainText(func.format(1000.0))
    gen.getSingle(RATE, NPTS)
    assert gen.test(), gen.ui.errorText.toPlainText()
    gen.ui.functionText.setPlainText(func.format(RATE))  # above Nyquist only at the real rate
    assert gen.advancedMode
    assert gen.ui.errorText.toPlainText().startswith('Error in function')


def test_warning_pulse_shorter_than_sample(gen):
    train = _add(gen.stimParams, 'Pulse Train')
    train['amplitude'] = 1e-9
    gen.getSingle(RATE, NPTS)
    assert gen.ui.errorText.toPlainText() == ''
    train['pulse_duration'] = 0.5 / RATE
    assert gen.ui.errorText.toPlainText() == 'WARNING: Pulse width 5e-05 s is too short for rate 10000 Hz'
    train['pulse_duration'] = 1 / RATE
    assert gen.ui.errorText.toPlainText() == ''


def test_warning_stimulus_past_waveform_end(gen):
    pwm = _add(gen.stimParams, 'Pwm')
    pwm['start_time'] = 0
    pwm['amplitude'] = 1e-9
    sine = _add(pwm.param('duty'), 'Sine')  # nested inputs count too
    sine['duration'] = NPTS / RATE
    gen.getSingle(RATE, NPTS)
    assert gen.ui.errorText.toPlainText() == ''
    sine['start_time'] = 0.01
    assert 'longer than generated waveform' in gen.ui.errorText.toPlainText()
    sine['start_time'] = 0
    assert gen.ui.errorText.toPlainText() == ''


def test_sequences(gen):
    pulse = _add(gen.stimParams, 'Pulse')
    pulse['amplitude'] = 1e-9
    amp = pulse.param('amplitude')
    amp['sequence'] = 'range (n)'
    amp['start'] = 1e-9
    amp['stop'] = 3e-9
    amp['steps'] = 3
    train = _add(gen.stimParams, 'Pulse Train')
    train['amplitude'] = 1e-9
    train.param('n_pulses')['sequence'] = 'list'
    train.param('n_pulses')['list'] = '2, 3'
    seqs = gen.listSequences()
    assert list(seqs) == ['Pulse_amplitude', 'PulseTrain_n_pulses']
    np.testing.assert_allclose(seqs['Pulse_amplitude'], [1e-9, 2e-9, 3e-9])
    stim = _stim(gen, {'Pulse_amplitude': 2, 'PulseTrain_n_pulses': 1})
    assert stim.items[0].amplitude == 3e-9
    assert stim.items[1].n_pulses == 3
    assert isinstance(stim.items[1].n_pulses, int)
    w = gen.getSingle(RATE, NPTS, params={'Pulse_amplitude': 1})
    assert np.isclose(w[150], 2e-9)
    assert 'n_pulses=round(PulseTrain_n_pulses)' in gen.functionString()
    _assertStimulusReproducesWave(gen)


def test_pwm_with_sequenced_sine_duty(gen):
    pwm = _add(gen.stimParams, 'Pwm')
    pwm['start_time'] = 0
    pwm['duration'] = 0.2
    pwm['period'] = 0.01
    pwm['amplitude'] = 1e-9
    sine = _add(pwm.param('duty'), 'Sine')
    assert sine['start_time'] == 0
    sine['duration'] = 0.2
    sine['frequency'] = 5
    sine['offset'] = 0.5
    sine['amplitude'] = 0.25
    sine.param('amplitude')['sequence'] = 'list'
    sine.param('amplitude')['list'] = '0, 0.4'

    # duty is dimensionless: x meta only
    assert sine.param('amplitude').opts.get('units') is None
    assert sine.param('offset').opts.get('units') is None
    assert sine.param('duration').opts['units'] == 's'

    assert list(gen.listSequences()) == ['Pwm_duty_Sine_amplitude']
    stim = _stim(gen, {'Pwm_duty_Sine_amplitude': 1})
    assert stim.items[0].duty.items[0].amplitude == 0.4
    assert _stim(gen).items[0].duty.items[0].amplitude == 0.25

    # zero sine amplitude -> constant 50% duty
    w0 = gen.getSingle(RATE, NPTS, {'Pwm_duty_Sine_amplitude': 0})
    assert np.isclose((w0 > 0).mean(), 0.5)
    w1 = gen.getSingle(RATE, NPTS, {'Pwm_duty_Sine_amplitude': 1})
    assert not np.array_equal(w0, w1)

    state = gen.saveState()['stimuli']
    assert state['items'][0]['sequences'] == {
        'duty.Sine.amplitude': {'sequence': 'list', 'list': '0, 0.4', 'randomize': False}}
    _assertStimulusReproducesWave(gen)


def test_filter_with_noise_input(gen):
    filt = _add(gen.stimParams, 'Filter')
    filt['filter_type'] = 'butterworth'
    filt['cutoff'] = 200.0
    noise = _add(filt.param('input'), 'Noise')
    noise['duration'] = 0.2
    noise['sigma'] = 1e-9
    noise.param('seed')['sequence'] = 'list'
    noise.param('seed')['list'] = '1, 2'
    # Filter input has the host's units
    assert noise.param('sigma').opts['units'] == 'A'

    assert list(gen.listSequences()) == ['Filter_input_Noise_seed']
    filtered = gen.getSingle(RATE, NPTS, {'Filter_input_Noise_seed': 0})
    root = _stim(gen, {'Filter_input_Noise_seed': 0})  # items reference their root weakly
    raw = root.items[0].input.eval(n_pts=NPTS, sample_rate=RATE).data
    assert filtered.std() < 0.5 * raw.std()
    assert _stim(gen, {'Filter_input_Noise_seed': 1}).items[0].input.items[0].seed == 2
    _assertStimulusReproducesWave(gen)


def test_two_level_nesting(gen):
    filt = _add(gen.stimParams, 'Filter')
    filt['cutoff'] = 500.0
    pwm = _add(filt.param('input'), 'Pwm')
    pwm['amplitude'] = 1e-9
    pwm['duration'] = 0.15
    pwm['period'] = 0.005
    assert pwm.param('amplitude').opts['units'] == 'A'
    sine = _add(pwm.param('duty'), 'Sine')
    sine['duration'] = 0.15
    sine['offset'] = 0.5
    sine.param('amplitude')['sequence'] = 'range (n)'
    sine.param('amplitude')['start'] = 0.1
    sine.param('amplitude')['stop'] = 0.4
    sine.param('amplitude')['steps'] = 2
    assert sine.param('amplitude').opts.get('units') is None
    assert sine.param('start_time').opts['units'] == 's'

    name = 'Filter_input_Pwm_duty_Sine_amplitude'
    assert list(gen.listSequences()) == [name]
    stim = _stim(gen, {name: 1})
    assert stim.items[0].input.items[0].duty.items[0].amplitude == 0.4

    state = gen.saveState()
    assert list(state['stimuli']['items'][0]['sequences']) == ['input.Pwm.duty.Sine.amplitude']
    _assertStimulusReproducesWave(gen)

    other = StimGenerator()
    for axis in ('x', 'y', 'xy'):
        other.setMeta(axis, **gen.meta[axis])
    other.loadState(state)
    assert other.saveState()['stimuli'] == state['stimuli']
    assert list(other.listSequences()) == [name]
    loadedSine = other.stimParams.child('Filter').param('input', 'Pwm', 'duty', 'Sine')
    assert loadedSine.param('amplitude').opts.get('units') is None
    assert loadedSine.param('duration').opts['units'] == 's'
    other.close()


def test_duplicate_sequence_names_rejected():
    sp = StimParamSet()
    pwm = _add(sp, 'Pwm')
    sine = _add(pwm.param('duty'), 'Sine')
    sine.param('amplitude')['sequence'] = 'list'
    sine.param('amplitude')['list'] = '1'
    clash = _add(sp, 'Sine')
    clash.setName('Pwm_duty_Sine')
    clash.param('amplitude')['sequence'] = 'list'
    clash.param('amplitude')['list'] = '1'
    with pytest.raises(ValueError, match='Duplicate'):
        sp.compile()


def test_pulse_sum_affect(gen):
    pulse = _add(gen.stimParams, 'Pulse')
    pulse['amplitude'] = 2e-9
    pulse['duration'] = 0.01
    assert np.isclose(pulse['sum'], 2e-11)
    assert pulse['sum', 'affect'] == 'duration'
    pulse['sum'] = 4e-11
    assert np.isclose(pulse['duration'], 0.02)
    pulse['sum', 'affect'] = 'amplitude'
    pulse['sum'] = 2e-11
    assert np.isclose(pulse['amplitude'], 1e-9)


@pytest.mark.parametrize('menuName,durAttr', [('Pulse', 'duration'), ('Pulse Train', 'pulse_duration')])
def test_sequence_over_sum(gen, menuName, durAttr):
    pulse = _add(gen.stimParams, menuName)
    pulse['amplitude'] = 1e-9
    pulse[durAttr] = 0.002
    s = pulse.param('sum')
    s['sequence'] = 'list'
    s['list'] = '1e-12, 3e-12'
    name = f'{pulse.name()}_sum'
    assert list(gen.listSequences()) == [name]
    assert f'{durAttr}={name} / (1*nA)' in gen.functionString()
    durs = [getattr(_stim(gen, {name: i}).items[0], durAttr) for i in range(2)]
    np.testing.assert_allclose(durs, [1e-3, 3e-3])
    _assertStimulusReproducesWave(gen)

    s['sequence'] = 'off'
    pulse['sum', 'affect'] = 'amplitude'
    s['sequence'] = 'list'
    amps = [_stim(gen, {name: i}).items[0].amplitude for i in range(2)]
    np.testing.assert_allclose(amps, [0.5e-9, 1.5e-9])
    assert gen.saveState()['stimuli']['items'][0]['ui'] == {'sum.affect': 'amplitude'}


@pytest.mark.parametrize('host,inputName', [('Filter', 'input'), ('Pwm', 'duty')])
def test_nested_sum_affect_round_trip(gen, host, inputName):
    # a nested pulse keeps its sum's target through save/load, like a top-level one
    hostItem = _add(gen.stimParams, host)
    hostItem['start_time'] = 0
    pulse = _add(hostItem.param(inputName), 'Pulse')
    pulse['amplitude'] = 0.5
    pulse['duration'] = 0.01
    pulse['sum', 'affect'] = 'amplitude'
    s = pulse.param('sum')
    s['sequence'] = 'list'
    s['list'] = '0.001, 0.002'
    name = f'{host}_{inputName}_Pulse_sum'
    assert f'amplitude={name} / (10*ms)' in gen.functionString()
    state = gen.saveState()
    assert state['stimuli']['items'][0]['ui'] == {f'{inputName}.Pulse.sum.affect': 'amplitude'}

    other = _copyGen(gen, state)
    assert other.stimParams.child(host).param(inputName, 'Pulse')['sum', 'affect'] == 'amplitude'
    assert other.functionString() == gen.functionString()
    assert other.listSequences() == gen.listSequences()
    assert other.saveState() == state
    for p in _seqPoints(gen):
        np.testing.assert_array_equal(other.getSingle(RATE, NPTS, p), gen.getSingle(RATE, NPTS, p))
    other.close()


def test_sum_and_target_both_sequenced_rejected():
    sp = StimParamSet()
    pulse = _add(sp, 'Pulse')
    pulse['amplitude'] = 1e-9
    pulse.param('sum')['sequence'] = 'list'
    pulse.param('duration')['sequence'] = 'list'
    with pytest.raises(ValueError, match='simultaneously'):
        sp.compile()


def test_laser_readonly_meta(gen):
    pulse = _add(gen.stimParams, 'Pulse')
    pulse['amplitude'] = 1e-3
    pulse['duration'] = 0.01
    energy = pulse['sum']
    gen.setMeta('y', value=2e-3, readonly=True)
    assert pulse['amplitude'] == 2e-3
    assert not pulse.param('amplitude').writable()
    pulse['sum'] = energy  # as LaserTaskGui does to preserve energy
    assert np.isclose(pulse['duration'], 0.005)
    # new items pick up the stored readonly meta
    sine = _add(gen.stimParams, 'Sine')
    assert sine['amplitude'] == 2e-3
    assert not sine.param('amplitude').writable()
    # dimensionless duty items are unaffected
    pwm = _add(gen.stimParams, 'Pwm')
    duty = _add(pwm.param('duty'), 'Sine')
    assert duty.param('amplitude').writable()
    assert duty['amplitude'] == 0


def test_noise_seed_random_and_deterministic(gen):
    a = _add(gen.stimParams, 'Noise')
    b = _add(gen.stimParams, 'Noise')
    assert a['seed'] != b['seed']
    a['sigma'] = 1e-9
    w1 = gen.getSingle(RATE, NPTS).copy()
    gen.clearCache()
    np.testing.assert_array_equal(gen.getSingle(RATE, NPTS), w1)


def test_unknown_type_raises():
    with pytest.raises(ValueError):
        convertLegacyState({'X': {'type': 'bogus'}})
    with pytest.raises(ValueError):
        # legacy states are converted once, by StimGenerator.loadState
        StimParamSet().setState({'X': copy.deepcopy(LEGACY_PULSE)})
    with pytest.raises(ValueError):
        StimParamSet().setState({'format': 2, 'items': [
            {'name': 'X', 'stimulus': {'type': 'Bogus', 'args': {}}, 'sequences': {}, 'ui': {}}]})
    with pytest.raises(ValueError):
        StimParamSet().setState({'format': 3, 'items': []})


def test_formatValue_exact():
    rng = np.random.default_rng(0)
    for v in list(rng.uniform(-1, 1, 200) * 10.0 ** rng.integers(-12, 3, 200)) + [0.0, 0.01, 1e-9, 2.5e-3]:
        for units in (None, 's', 'A', 'V*s'):
            s = formatValue(float(v), units)
            import pyqtgraph.units as u
            assert eval(s, {}, u.allUnits) == float(v), (v, units, s)
    assert formatValue(0.01, 's') == '10*ms'
    assert formatValue(12345678901) == '12345678901'
    assert formatValue(1.5, 'furlongs') == '1.5'


# ---- legacy state ----
# Built in the format written by the pre-neuroanalysis StimParamSet.getState().

LEGACY_PULSE = {
    'type': 'pulse',
    'start': {'sequence': 'off', 'value': 0.01},
    'length': {'sequence': 'off', 'value': 0.02},
    'amplitude': {'sequence': 'off', 'value': -5e-11},
    'sum': {'affect': 'length', 'sequence': 'off', 'value': 1e-12},
}

LEGACY_PULSE_SEQ = {
    'type': 'pulse',
    'start': {'sequence': 'off', 'value': 0.005},
    'length': {'sequence': 'off', 'value': 0.01},
    'amplitude': {'sequence': 'range', 'start': -1e-10, 'stop': 1e-10, 'steps': 5, 'value': 0.0},
    'sum': {'affect': 'length', 'sequence': 'off', 'value': 0.0},
}

LEGACY_TRAIN_INTERPULSE = {
    'type': 'pulseTrain',
    'start': {'sequence': 'off', 'value': 0.0},
    'length': {'sequence': 'off', 'value': 0.002},
    'amplitude': {'sequence': 'off', 'value': 0.1},
    'sum': {'affect': 'length', 'sequence': 'off', 'value': 0.0002},
    'interpulse_length': {'sequence': 'off', 'value': 0.01},
    'pulse_number': {'sequence': 'range', 'start': 3, 'stop': 8, 'steps': 6, 'value': 3},
}

LEGACY_TRAIN = {
    'type': 'pulseTrain',
    'start': {'sequence': 'off', 'value': 0.05},
    'length': {'sequence': 'list', 'list': '1*ms, 2*ms', 'randomize': True, 'value': 0.001},
    'amplitude': {'sequence': 'off', 'value': 1e-9},
    'sum': {'affect': 'amplitude', 'sequence': 'off', 'value': 1e-12},
    'period': {'sequence': 'range (step)', 'start': 0.01, 'stop': 0.03, 'step size': 0.01, 'value': 0.02},
    'pulse_number': {'sequence': 'off', 'value': 4},
}


def _legacy():
    return copy.deepcopy({
        'Pulse': LEGACY_PULSE,
        'Pulse2': LEGACY_PULSE_SEQ,
        'PulseTrain': LEGACY_TRAIN_INTERPULSE,
        'PulseTrain2': LEGACY_TRAIN,
    })


def test_legacy_load(gen):
    legacy = _legacy()
    gen.loadState({'advancedMode': False, 'stimuli': legacy})
    assert legacy == _legacy()  # not mutated
    assert not gen.advancedMode
    assert list(gen.listSequences()) == [
        'Pulse2_amplitude', 'PulseTrain_n_pulses', 'PulseTrain2_pulse_duration', 'PulseTrain2_interval']
    seqs = gen.listSequences()
    np.testing.assert_allclose(seqs['Pulse2_amplitude'], np.linspace(-1e-10, 1e-10, 5))
    assert list(seqs['PulseTrain_n_pulses']) == [3, 4, 5, 6, 7, 8]
    np.testing.assert_allclose(seqs['PulseTrain2_interval'], [0.01, 0.02])

    items = _stim(gen).items
    p, p2, t, t2 = items
    assert (type(p), p.start_time, p.duration, p.amplitude) == (stimuli.SquarePulse, 0.01, 0.02, -5e-11)
    assert (p2.start_time, p2.duration) == (0.005, 0.01)
    assert type(t) is stimuli.SquarePulseTrain
    assert (t.start_time, t.pulse_duration, t.amplitude, t.interval, t.n_pulses) == (0.0, 0.002, 0.1, 0.01, 3)
    assert (t2.start_time, t2.pulse_duration, t2.amplitude, t2.interval, t2.n_pulses) == (0.05, 0.001, 1e-9, 0.02, 4)

    train = gen.stimParams.child('PulseTrain2')
    assert train['sum', 'affect'] == 'amplitude'
    assert train.param('pulse_duration')['randomize'] is True
    assert gen.stimParams.child('Pulse')['sum', 'affect'] == 'duration'

    assert _stim(gen, {'PulseTrain_n_pulses': 5}).items[2].n_pulses == 8
    assert _stim(gen, {'Pulse2_amplitude': 4}).items[1].amplitude == pytest.approx(1e-10)

    # matches the legacy waveform function for a pulse train
    root = _stim(gen, {'PulseTrain_n_pulses': 0})  # items reference their root weakly
    w = root.items[2].eval(n_pts=NPTS, sample_rate=RATE).data
    old = waveforms.pulse({'rate': RATE, 'nPts': NPTS}, times=0.0 + np.linspace(0, 0.01 * 2, 3), widths=0.002, values=0.1)
    np.testing.assert_array_equal(w, old)

    _assertStimulusReproducesWave(gen)


# valid in the legacy generator but rejected by SquarePulseTrain: pulses overlap
LEGACY_OVERLAPPING_TRAIN = {
    'type': 'pulseTrain',
    'start': {'sequence': 'off', 'value': 0.0},
    'length': {'sequence': 'off', 'value': 0.02},
    'amplitude': {'sequence': 'off', 'value': 1.0},
    'period': {'sequence': 'off', 'value': 0.01},
    'pulse_number': {'sequence': 'off', 'value': 3},
}


def test_legacy_overlapping_train_loads_with_error(gen):
    # the old generator accepted it; it loads as it was, in simple mode, with the error shown for the user to fix
    gen.loadState({'advancedMode': False, 'stimuli': {'PulseTrain': copy.deepcopy(LEGACY_OVERLAPPING_TRAIN)}})
    assert not gen.advancedMode
    [item] = gen.saveState()['stimuli']['items']
    assert item['name'] == 'PulseTrain'
    assert (item['stimulus']['args']['pulse_duration'], item['stimulus']['args']['interval']) == (0.02, 0.01)
    assert 'pulses would overlap' in gen.ui.errorText.toPlainText()
    assert not gen.test()
    assert 'pulses would overlap' in gen.ui.errorText.toPlainText()


def test_legacy_load_reports_renamed_sequences(gen):
    gen.loadState({'advancedMode': False, 'stimuli': _legacy()})
    renames = gen.sequenceRenames()
    assert renames == {
        'PulseTrain_pulse_number': 'PulseTrain_n_pulses',
        'PulseTrain2_length': 'PulseTrain2_pulse_duration',
        'PulseTrain2_period': 'PulseTrain2_interval',
    }
    assert set(gen.listSequences()) == set(renames.values()) | {'Pulse2_amplitude'}

    # a later load of a current-format state renames nothing
    gen.loadState(gen.saveState())
    assert gen.sequenceRenames() == {}


def test_legacy_load_without_advanced_mode_renames_what_it_loads(gen):
    # states saved before 'advancedMode' existed; their sequences come from the saved 'params' when present
    stimuli_ = {'Pulse': copy.deepcopy(LEGACY_PULSE_SEQ)}
    stimuli_['Pulse']['length'] = {'sequence': 'list', 'list': '1*ms, 2*ms', 'value': 0.001}
    params = {'Pulse_length': {'default': '1*ms', 'sequence': 'list', 'list': '1*ms, 2*ms'}}
    gen.loadState({'stimuli': copy.deepcopy(stimuli_), 'function': 'pulse(5*ms, Pulse_length, -100*pA)',
                   'params': params})
    assert list(gen.listSequences()) == ['Pulse_length']
    assert gen.sequenceRenames() == {}

    gen.loadState({'stimuli': stimuli_})
    assert list(gen.listSequences()) == ['Pulse_duration', 'Pulse_amplitude']
    assert gen.sequenceRenames() == {'Pulse_length': 'Pulse_duration'}


def test_legacy_round_trip_to_new_format(gen):
    gen.loadState({'stimuli': _legacy()})
    state = gen.saveState()['stimuli']
    assert state['format'] == 2
    by_name = {i['name']: i for i in state['items']}
    assert by_name['PulseTrain']['sequences'] == {
        'n_pulses': {'sequence': 'range (n)', 'start': 3.0, 'stop': 8.0, 'steps': 6, 'log spacing': False,
                     'randomize': False}}
    assert by_name['Pulse']['ui'] == {'sum.affect': 'duration'}
    other = StimParamSet()
    other.setState(state)
    assert other.getState() == state


def test_stimulusFromState_legacy():
    legacy = _legacy()
    assert stimulusFromState(legacy, 'Pulse') == stimuli.SquarePulse(
        start_time=0.01, duration=0.02, amplitude=-5e-11, description='Pulse')
    assert stimulusFromState(legacy, 'PulseTrain') == stimuli.SquarePulseTrain(
        start_time=0.0, n_pulses=3, pulse_duration=0.002, amplitude=0.1, interval=0.01, description='PulseTrain')
    assert stimulusFromState(legacy, 'PulseTrain2').interval == 0.02


def _assertConvertsLike(name, item, expected):
    """convertLegacyState and legacyItemStimulus (unsequenced) both give *expected*."""
    assert legacyItemStimulus(name, item) == expected
    assert stimuli.Stimulus.load(convertLegacyState({name: item})[0]['items'][0]['stimulus']) == expected


def test_legacy_item_single_pulse_longer_than_period():
    item = dict(copy.deepcopy(LEGACY_TRAIN), period={'sequence': 'off', 'value': 0.0005},
                pulse_number={'sequence': 'off', 'value': 1})
    _assertConvertsLike('T', item, stimuli.SquarePulseTrain(
        start_time=0.05, n_pulses=1, pulse_duration=0.001, amplitude=1e-9, interval=0.001, description='T'))
    # the clamp also applies when a trial's sequence value makes the train a single pulse
    assert legacyItemStimulus('T', copy.deepcopy(LEGACY_TRAIN), {'pulse_number': 1, 'period': 0.0005}).interval == 0.001


def test_legacy_item_missing_params_take_defaults():
    _assertConvertsLike('P', {'type': 'pulse', 'amplitude': {'sequence': 'off', 'value': 1.0}},
                        stimuli.SquarePulse(start_time=0.01, duration=0.01, amplitude=1.0, description='P'))
    _assertConvertsLike('T', {'type': 'pulseTrain'}, stimuli.SquarePulseTrain(
        start_time=0.01, n_pulses=10, pulse_duration=0.005, amplitude=0, interval=0.01, description='T'))


def test_legacy_item_float_pulse_count_rounds():
    item = dict(copy.deepcopy(LEGACY_TRAIN), pulse_number={'sequence': 'off', 'value': 2.9999999})
    assert legacyItemStimulus('T', item).n_pulses == 3
    assert convertLegacyState({'T': item})[0]['items'][0]['stimulus']['args']['n_pulses'] == 3
    assert legacyItemStimulus('T', copy.deepcopy(LEGACY_TRAIN), {'pulse_number': 4.9999999}).n_pulses == 5


@pytest.mark.parametrize('item, values, attr, expected', [
    (LEGACY_PULSE, {'sum': -2e-12}, 'duration', 0.04),  # affect=length: sum / amplitude
    (LEGACY_PULSE, {'sum': -2e-12, 'amplitude': -1e-10}, 'duration', 0.02),  # sequenced amplitude used
    (LEGACY_TRAIN, {'sum': 3e-12}, 'amplitude', 3e-9),  # affect=amplitude: sum / pulse_duration
    (LEGACY_TRAIN, {'sum': 3e-12, 'length': 0.002}, 'amplitude', 1.5e-9),
])
def test_legacy_item_sequenced_sum(item, values, attr, expected):
    assert getattr(legacyItemStimulus('X', copy.deepcopy(item), values), attr) == pytest.approx(expected)


def test_legacy_item_values_and_units():
    stim = legacyItemStimulus('P', copy.deepcopy(LEGACY_PULSE), {'amplitude': 2e-10, 'start': 0.03}, units='A')
    assert stim == stimuli.SquarePulse(start_time=0.03, duration=0.02, amplitude=2e-10, description='P', units='A')


def test_legacy_item_unknown_type_or_param():
    with pytest.raises(LegacyStateError):
        legacyItemStimulus('S', {'type': 'sineWave'})
    with pytest.raises(LegacyStateError):
        legacyItemStimulus('P', copy.deepcopy(LEGACY_PULSE), {'bogus': 1})


def test_stimulusFromState_new(gen):
    pwm = _add(gen.stimParams, 'Pwm')
    pwm['amplitude'] = 1e-9
    sine = _add(pwm.param('duty'), 'Sine')
    sine['amplitude'] = 0.3
    sine.param('amplitude')['sequence'] = 'list'
    sine.param('amplitude')['list'] = '0.1, 0.2'
    _add(gen.stimParams, 'Pulse')
    state = gen.saveState()['stimuli']
    pwmStim = stimulusFromState(state, 'Pwm')
    assert pwmStim == _stim(gen).items[0]
    assert pwmStim.duty.items[0].amplitude == 0.3  # default, not sequenced
    assert stimulusFromState(state, 'Pulse') == _stim(gen).items[1]


# A generator state saved by acq4 PR #651's simple mode (StimGenerator.saveState), with meta x='s', y='A'.
STATE_651 = {
    'advancedMode': False,
    'autoUpdate': False,
    'function': 'sineWave(\n'
                '  period=20*ms,\n'
                '  amplitude=Sine_amplitude,\n'
                '  phase=0,\n'
                '  start=10*ms,\n'
                '  stop=(10*ms) + (120*ms)\n'
                ') + \n'
                'steps(\n'
                '  times=[10*ms, 50*ms, 150*ms],\n'
                '  values=[0, 1*nA, -0.5*nA]\n'
                ')',
    'params': {'Sine_amplitude': {'default': '1*nA', 'sequence': 'list', 'list': '1*nA, 2*nA'}},
    'stimuli': {
        'Sine': {
            'start': {'sequence': 'off', 'value': 0.01},
            'duration': {'sequence': 'off', 'value': 0.12},
            'period': {'sequence': 'off', 'value': 0.02},
            'amplitude': {'sequence': 'list', 'list': '1*nA, 2*nA', 'value': 1e-09},
            'phase': {'sequence': 'off', 'value': 0},
            'type': 'sineWave',
        },
        'Steps': {
            'times': {'value': '10*ms, 50*ms, 150*ms'},
            'values': {'value': '0, 1*nA, -0.5*nA'},
            'type': 'steps',
        },
    },
}


def _wave651(amplitude):
    # the #651-era evaluation of STATE_651's function
    params = {'rate': RATE, 'nPts': NPTS}
    return (waveforms.sineWave(params, period=0.02, amplitude=amplitude, phase=0, start=0.01, stop=0.13)
            + waveforms.steps(params, times=[0.01, 0.05, 0.15], values=[0, 1e-9, -0.5e-9]))


def test_load_651_state_in_advanced_mode(gen, caplog):
    _add(gen.stimParams, 'Pulse')
    with caplog.at_level(logging.INFO, logger='acq4.util.generator.StimGenerator'):
        gen.loadState(copy.deepcopy(STATE_651))
    assert gen.advancedMode
    assert gen.stimParams.children() == []
    assert gen.sequenceRenames() == {}
    # why it opened in advanced mode is logged, and shown in the error box while there is no error
    reason = "Legacy stimulus type 'sineWave' of 'Sine' has no neuroanalysis form"
    assert reason in caplog.text
    assert reason in gen.ui.errorText.toPlainText()
    gen.ui.functionText.setPlainText('bogus(')
    assert gen.ui.errorText.toPlainText().startswith('Error in function')
    gen.ui.functionText.setPlainText(STATE_651['function'])
    assert reason in gen.ui.errorText.toPlainText()
    gen.forceSimpleClicked()
    assert gen.ui.errorText.toPlainText() == ''
    gen.loadState(copy.deepcopy(STATE_651))
    assert gen.functionString() == STATE_651['function']
    seqs = gen.listSequences()
    assert list(seqs) == ['Sine_amplitude']  # legacy sequence name kept
    np.testing.assert_allclose(seqs['Sine_amplitude'], [1e-9, 2e-9])
    assert gen.test(), gen.ui.errorText.toPlainText()
    for i, amp in enumerate([1e-9, 2e-9]):
        wave, stim = gen.getSingleAndStimulus(RATE, NPTS, {'Sine_amplitude': i})
        np.testing.assert_allclose(wave, _wave651(amp), rtol=0, atol=1e-21)
        assert stim is None
    np.testing.assert_allclose(gen.getSingle(RATE, NPTS), _wave651(1e-9), rtol=0, atol=1e-21)
    # saving keeps it in advanced mode, without a stimulus tree
    saved = gen.saveState()
    assert saved['advancedMode'] and 'stimuli' not in saved


def test_load_651_state_with_pulse_in_advanced_mode(gen):
    # a convertible pulse doesn't pull an unconvertible item into simple mode
    state = copy.deepcopy(STATE_651)
    state['stimuli']['Pulse'] = copy.deepcopy(LEGACY_PULSE)
    state['function'] += ' + pulse(10*ms, 20*ms, -50*pA)'
    gen.loadState(state)
    assert gen.advancedMode
    assert gen.stimParams.children() == []
    old = waveforms.pulse({'rate': RATE, 'nPts': NPTS}, 0.01, 0.02, -5e-11)
    np.testing.assert_allclose(gen.getSingle(RATE, NPTS), _wave651(1e-9) + old, rtol=0, atol=1e-21)


def _brokenStates(gen):
    """Yield states that fail to load, each at a different stage."""
    filt = _add(gen.stimParams, 'Filter')
    _add(filt.param('input'), 'Pulse')
    _add(gen.stimParams, 'Sine')
    simple = gen.saveState()
    gen.stimParams.clearChildren()

    badNested = copy.deepcopy(simple)
    badNested['stimuli']['items'][0]['stimulus']['inputs']['input']['items'][0]['type'] = 'Bogus'
    yield badNested

    badSequence = copy.deepcopy(simple)
    badSequence['stimuli']['items'][1]['sequences'] = {'bogus': {'sequence': 'list', 'list': '1'}}
    yield badSequence

    yield {'advancedMode': False, 'stimuli': {'format': 3, 'items': []}}

    yield {'advancedMode': True, 'function': 'stim()', 'params': {'a': {'default': '1', 'bogus': 1}}}


def test_failed_load_leaves_state_unchanged(gen):
    broken = list(_brokenStates(gen))
    gen.loadState({'advancedMode': False, 'stimuli': _legacy()})
    before = gen.saveState()
    seqs = gen.listSequences()
    for state in broken:
        with pytest.raises((ValueError, KeyError)):
            gen.loadState(state)
        assert gen.saveState() == before
        assert gen.listSequences().keys() == seqs.keys()

    gen.ui.functionText.setPlainText('pulse(10*ms, 10*ms, amp)')
    gen.seqParams.addNew()
    gen.seqParams.children()[-1].setName('amp')
    before = gen.saveState()
    assert before['advancedMode']
    for state in broken:
        with pytest.raises((ValueError, KeyError)):
            gen.loadState(state)
        assert gen.saveState() == before


def test_legacy_advanced_range_sequence(gen):
    gen.loadState({
        'advancedMode': True,
        'function': 'pulse(30*ms, 15*ms, amp)',
        'params': {'amp': {'default': '10*mV', 'sequence': 'range', 'start': '20*mV', 'stop': '30*mV', 'steps': 5}},
    })
    np.testing.assert_allclose(gen.listSequences()['amp'], np.linspace(20e-3, 30e-3, 5))
    assert gen.getSingleAndStimulus(RATE, NPTS)[1] is None  # pulse(), not stim()


def test_seqparameter_standalone_compile():
    # OdorDelivery uses SeqParameter outside a stimulus tree
    from pyqtgraph.parametertree.parameterTypes import GroupParameter

    class Parent(GroupParameter):
        def varName(self):
            return 'ev'

    parent = Parent(name='ev')
    p = parent.addChild(SeqParameter(name='Start', type='float', value=0.5, units='s'))
    assert p.compile() == ('500*ms', None)
    p['sequence'] = 'list'
    p['list'] = '1, 2'
    assert p.compile()[0] == 'ev_Start'


def test_advanced_mode_units_follow_y_meta(gen):
    gen.ui.functionText.setPlainText('stim(SquarePulse(start_time=10*ms, duration=10*ms, amplitude=1*nA))')
    assert _stim(gen).units == 'A'
    gen.setMeta('y', units='V')
    assert _stim(gen).units == 'V'


def test_load_note_cleared_by_later_load(gen):
    pulse = _add(gen.stimParams, 'Pulse')
    pulse['amplitude'] = 1e-9
    simple = gen.saveState()
    gen.loadState(copy.deepcopy(STATE_651))
    assert 'Opened in advanced mode' in gen.ui.errorText.toPlainText()
    gen.loadState(copy.deepcopy(simple))
    assert not gen.advancedMode
    assert gen.ui.errorText.toPlainText() == ''


def test_warning_at_sequence_point_shown(gen):
    train = _add(gen.stimParams, 'Pulse Train')
    train['amplitude'] = 1e-9
    dur = train.param('pulse_duration')
    dur['sequence'] = 'list'
    dur['list'] = f'{1 / RATE!r}, {0.5 / RATE!r}'
    gen.getSingle(RATE, NPTS)
    assert gen.ui.errorText.toPlainText() == ''
    gen.getSingle(RATE, NPTS, {'PulseTrain_pulse_duration': 1})
    assert gen.ui.errorText.toPlainText() == 'WARNING: Pulse width 5e-05 s is too short for rate 10000 Hz'


@pytest.mark.parametrize('advanced', [False, True])
def test_load_evaluates_default_once(gen, monkeypatch, advanced):
    sine = _add(gen.stimParams, 'Sine')
    sine['amplitude'] = 1e-9
    sine.param('amplitude')['sequence'] = 'list'
    sine.param('amplitude')['list'] = '1e-9, 2e-9'
    if advanced:
        gen.forceAdvancedClicked()
    state = gen.saveState()
    # loaded over the other mode, so applying it changes the function, sequences and mode
    gen.forceSimpleClicked() if advanced else gen.forceAdvancedClicked()
    gen.getSingle(RATE, NPTS)
    calls = _countEvaluations(gen, monkeypatch)
    gen.loadState(copy.deepcopy(state))
    assert calls == [(RATE, NPTS, {}, True)]
