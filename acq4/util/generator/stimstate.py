"""Saved-state format of the stim generator's simple-mode 'stimuli' tree.

Kept separate from the parameter-tree editor (StimParamSet) so analysis code can read recorded states
without importing the editor.
"""
import numbers

from neuroanalysis import stimuli

# version of the saved simple-mode 'stimuli' state. Unversioned states are legacy {name: {'type': ...}}
# dicts: pulse/pulseTrain from the original generator, which convert to this format, and the types added by
# acq4 PR #651 (sineWave, squareWave, sawWave, listWave, steps, noise), which don't.
STATE_FORMAT = 2

# SeqParameter children that describe a sequence
SEQ_KEYS = ('sequence', 'start', 'stop', 'steps', 'step size', 'log spacing', 'list', 'randomize')


class LegacyStateError(ValueError):
    """A legacy 'stimuli' state holds an item type or parameter that has no neuroanalysis form."""


def _roundInt(value):
    # pulse counts may have been stored (or sequenced) as floats
    return int(round(value))


# legacy type -> (stimulus class, {legacy param name: attr}, {attr: (cast, default for a missing param)});
# legacy 'length' names the item's duration attr. A legacy 'sum' param is duration * amplitude.
_LEGACY_TYPES = {
    'pulse': (stimuli.SquarePulse, {'start': 'start_time', 'length': 'duration'}, {
        'start_time': (float, 0.01),
        'duration': (float, 0.01),
        'amplitude': (float, 0),
    }),
    'pulseTrain': (stimuli.SquarePulseTrain, {
        'start': 'start_time', 'length': 'pulse_duration', 'period': 'interval',
        'interpulse_length': 'interval', 'pulse_number': 'n_pulses'}, {
        'start_time': (float, 0.01),
        'n_pulses': (_roundInt, 10),
        'pulse_duration': (float, 0.005),
        'amplitude': (float, 0),
        'interval': (float, 0.01),
    }),
}


def legacySeqMode(mode):
    """Return sequence mode *mode* under its current name: legacy 'range' is 'range (n)'."""
    return 'range (n)' if mode == 'range' else mode


def _legacySeqSpec(paramState):
    mode = legacySeqMode(paramState.get('sequence', 'off'))
    if mode == 'off':
        return None
    spec = {k: v for k, v in paramState.items() if k in SEQ_KEYS}
    spec['sequence'] = mode
    return spec


def _legacyType(name, itemState):
    typ = itemState.get('type')
    if typ not in _LEGACY_TYPES:
        raise LegacyStateError(f"Legacy stimulus type {typ!r} of {name!r} has no neuroanalysis form")
    return _LEGACY_TYPES[typ]


def _legacySumAffect(itemState, renames):
    """Return the attr that legacy item *itemState*'s 'sum' sets: its duration attr or 'amplitude'."""
    return renames['length'] if itemState['sum'].get('affect', 'length') == 'length' else 'amplitude'


def _legacyItemArgs(name, itemState, values):
    """Return ``(stimulus class, constructor args)`` of legacy item *name*; *values* overrides param values."""
    stimClass, renames, params = _legacyType(name, itemState)
    given = {key: paramState['value'] for key, paramState in itemState.items() if key not in ('type', 'sum')}
    given.update((key, value) for key, value in values.items() if key != 'sum')
    args = {attr: default for attr, (cast, default) in params.items()}
    for key, value in given.items():
        attr = renames.get(key, key)
        if attr not in params:
            raise LegacyStateError(f"Unknown parameter {key!r} in legacy {itemState['type']} {name!r}")
        args[attr] = params[attr][0](value)
    if 'sum' in values:
        durationAttr = renames['length']
        if _legacySumAffect(itemState, renames) == durationAttr:
            args[durationAttr] = values['sum'] / args['amplitude']
        else:
            args['amplitude'] = values['sum'] / args[durationAttr]
    if args.get('n_pulses') == 1:
        # the legacy generator allowed a single pulse longer than its period; the period doesn't affect its waveform
        args['interval'] = max(args['interval'], args['pulse_duration'])
    return stimClass, args


def legacyItemStimulus(name, itemState, values=None, units=None):
    """Return the Stimulus of item *name* of a legacy 'stimuli' state, from its saved *itemState*.

    *values* maps legacy param names ('length', 'pulse_number', 'sum', ...) to values that replace the
    saved ones, such as one trial's sequence values; a 'sum' value sets the param its 'affect' names.
    Missing params take the legacy generator's defaults. Raises LegacyStateError for an item type or
    param with no neuroanalysis form (such as PR #651's types), and ValueError for invalid values.
    """
    stimClass, args = _legacyItemArgs(name, itemState, values or {})
    return stimClass(**args, description=name, units=units)


def convertLegacyState(state):
    """Convert a legacy {name: {'type': 'pulse'|'pulseTrain', <param>: {...}}} 'stimuli' state to the current format.

    Returns ``(currentState, legacySeqNames)``: *legacySeqNames* holds one ``{attr: legacy sequence name}``
    dict per item of *currentState*, for its sequenced attrs. Raises LegacyStateError for a state that has
    no current form, such as one holding PR #651's types.
    """
    items, legacySeqNames = [], []
    for name, itemState in state.items():
        stimClass, args = _legacyItemArgs(name, itemState, {})
        renames = _legacyType(name, itemState)[1]
        sequences, seqNames = {}, {}
        ui = {'sum.affect': _legacySumAffect(itemState, renames)} if 'sum' in itemState else {}
        for key, paramState in itemState.items():
            seq = None if key == 'type' else _legacySeqSpec(paramState)
            if seq is not None:
                attr = renames.get(key, key)
                sequences[attr] = seq
                seqNames[attr] = f"{name}_{key}"
        stimState = stimClass.state_from_args({**args, 'description': name})
        items.append({'name': name, 'stimulus': stimState, 'sequences': sequences, 'ui': ui})
        legacySeqNames.append(seqNames)
    return {'format': STATE_FORMAT, 'items': items}, legacySeqNames


def isLegacyState(state):
    """Return True if 'stimuli' *state* is in the legacy (unversioned) format."""
    return not isinstance(state.get('format'), numbers.Integral)


def checkFormat(state):
    """Raise ValueError unless 'stimuli' *state* is in the current format."""
    if isLegacyState(state):
        raise ValueError("Legacy stimuli state; convert it with convertLegacyState() or legacyItemStimulus()")
    if state['format'] != STATE_FORMAT:
        raise ValueError(f"Unsupported stimuli state format {state['format']!r}")


def stimulusFromState(stimuliState, name):
    """Return item *name*'s default (unsequenced) Stimulus from a saved simple-mode 'stimuli' state.

    Accepts the current and legacy formats. Only that item is loaded, so other items that can't be
    do not matter. Raises KeyError if there is no such item, and LegacyStateError if it is a legacy
    item with no neuroanalysis form (one of PR #651's types).
    """
    if isLegacyState(stimuliState):
        return legacyItemStimulus(name, stimuliState[name])
    checkFormat(stimuliState)
    for item in stimuliState['items']:
        if item['name'] == name:
            return stimuli.Stimulus.load(item['stimulus'])
    raise KeyError(name)


def prependHolding(stimulus, holding):
    """Insert an ``Offset(holding)`` as the first item of root *stimulus*, unless *holding* is zero.

    The item is described as 'holding', as neuroanalysis's loader describes the holding level it adds
    to legacy acq4 recordings, so a recorded stimulus reads the same however it was obtained.
    """
    if holding != 0:
        stimulus.insert_item(0, stimuli.Offset(float(holding), description='holding'))
    return stimulus
