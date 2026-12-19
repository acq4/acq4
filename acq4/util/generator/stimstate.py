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


# legacy type -> (stimulus class, {legacy param name: attr}, {attr: (cast, default for a missing param)});
# legacy 'length' names the item's duration attr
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
        'n_pulses': (int, 10),
        'pulse_duration': (float, 0.005),
        'amplitude': (float, 0),
        'interval': (float, 0.01),
    }),
}


def _legacySeqSpec(paramState):
    mode = paramState.get('sequence', 'off')
    if mode == 'range':
        mode = 'range (n)'
    if mode == 'off':
        return None
    spec = {k: v for k, v in paramState.items() if k in SEQ_KEYS}
    spec['sequence'] = mode
    return spec


def convertLegacyState(state):
    """Convert a legacy {name: {'type': 'pulse'|'pulseTrain', <param>: {...}}} 'stimuli' state to the current format.

    Raises ValueError for a state that has no current form, such as one holding PR #651's types.
    """
    items = []
    for name, itemState in state.items():
        typ = itemState.get('type')
        if typ not in _LEGACY_TYPES:
            raise ValueError(f"Legacy stimulus type {typ!r} of {name!r} has no neuroanalysis form")
        stimClass, renames, params = _LEGACY_TYPES[typ]
        args = {attr: default for attr, (cast, default) in params.items()}
        sequences, ui = {}, {}
        for key, paramState in itemState.items():
            if key == 'type':
                continue
            attr = renames.get(key, key)
            if attr == 'sum':
                ui['sum.affect'] = renames['length'] if paramState.get('affect', 'length') == 'length' else 'amplitude'
            elif attr in params:
                args[attr] = params[attr][0](paramState['value'])
            else:
                raise ValueError(f"Unknown parameter {key!r} in legacy {typ} {name!r}")
            seq = _legacySeqSpec(paramState)
            if seq is not None:
                sequences[attr] = seq
        if args.get('n_pulses') == 1:
            # the legacy generator allowed a single pulse longer than its period; the period doesn't affect its waveform
            args['interval'] = max(args['interval'], args['pulse_duration'])
        stimState = stimClass.state_from_args({**args, 'description': name})
        items.append({'name': name, 'stimulus': stimState, 'sequences': sequences, 'ui': ui})
    return {'format': STATE_FORMAT, 'items': items}


def _isLegacy(state):
    return not isinstance(state.get('format'), numbers.Integral)


def normalizeStimuliState(state):
    """Return *state* in the current format, converting a legacy state; raise ValueError for an unknown format."""
    if _isLegacy(state):
        return convertLegacyState(state)
    if state['format'] != STATE_FORMAT:
        raise ValueError(f"Unsupported stimuli state format {state['format']!r}")
    return state


def stimulusFromState(stimuliState, name):
    """Return item *name*'s default (unsequenced) Stimulus from a saved simple-mode 'stimuli' state.

    Accepts the current and legacy formats. Only that item is converted and loaded, so other items
    that can't be do not matter. Raises KeyError if there is no such item, and ValueError if it is a
    legacy item with no neuroanalysis form (one of PR #651's types).
    """
    if _isLegacy(stimuliState):
        stimuliState = {name: stimuliState[name]}
    for item in normalizeStimuliState(stimuliState)['items']:
        if item['name'] == name:
            return stimuli.Stimulus.load(item['stimulus'])
    raise KeyError(name)


def legacySequenceRenames(state):
    """Return {legacy sequence name: current name} for the sequences that loading 'stimuli' *state* renames.

    Empty for a current-format state, and for a legacy state ``convertLegacyState`` can't convert: the
    generator loads that one in advanced mode from its saved function, keeping the legacy names.
    """
    if not _isLegacy(state):
        return {}
    try:
        convertLegacyState(state)
    except ValueError:
        return {}
    renames = {}
    for name, itemState in state.items():
        attrs = _LEGACY_TYPES[itemState['type']][1]
        # legacy sequences were named '<item name>_<param>'; current ones '<item var name>_<attr>'
        # (StimParameter.seqVarName)
        varName = name.replace(' ', '_')
        for key in itemState:
            if key == 'type':
                continue
            old, new = f"{name}_{key}", f"{varName}_{attrs.get(key, key)}"
            if old != new:
                renames[old] = new
    return renames
