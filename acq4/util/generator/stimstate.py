"""Saved-state format of the stim generator's simple-mode 'stimuli' tree.

Kept separate from the parameter-tree editor (StimParamSet) so analysis code can read recorded states
without importing the editor.
"""
import numbers

from neuroanalysis import stimuli
from neuroanalysis.data.loaders.acq4_stimulus import legacy_attr, legacy_item_args, legacy_item_stimulus, legacy_sum_attr

# version of the saved simple-mode 'stimuli' state. Unversioned states are legacy {name: {'type': ...}}
# dicts: pulse/pulseTrain from the original generator, which convert to this format, and the types added by
# acq4 PR #651 (sineWave, squareWave, sawWave, listWave, steps, noise), which don't.
STATE_FORMAT = 2

# SeqParameter children that describe a sequence
SEQ_KEYS = ('sequence', 'start', 'stop', 'steps', 'step size', 'log spacing', 'list', 'randomize')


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


def convertLegacyState(state):
    """Convert a legacy {name: {'type': 'pulse'|'pulseTrain', <param>: {...}}} 'stimuli' state to the current format.

    Items are mapped by neuroanalysis's ``legacy_item_args``. Returns ``(currentState, legacySeqNames)``:
    *legacySeqNames* holds one ``{attr: legacy sequence name}`` dict per item of *currentState*, for its
    sequenced attrs. Raises LegacyStateError for a state that has no current form, such as one holding
    PR #651's types.
    """
    items, legacySeqNames = [], []
    for name, itemState in state.items():
        stimClass, args = legacy_item_args(name, itemState)
        sequences, seqNames = {}, {}
        ui = {'sum.affect': legacy_sum_attr(name, itemState)} if 'sum' in itemState else {}
        for key, paramState in itemState.items():
            seq = None if key == 'type' else _legacySeqSpec(paramState)
            if seq is not None:
                attr = legacy_attr(name, itemState, key)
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
        raise ValueError("Legacy stimuli state; convert it with convertLegacyState() or legacy_item_stimulus()")
    if state['format'] != STATE_FORMAT:
        raise ValueError(f"Unsupported stimuli state format {state['format']!r}")


def stimulusFromState(stimuliState, name):
    """Return item *name*'s default (unsequenced) Stimulus from a saved simple-mode 'stimuli' state.

    Accepts the current and legacy formats. Only that item is loaded, so other items that can't be
    do not matter. Raises KeyError if there is no such item, and LegacyStateError if it is a legacy
    item with no neuroanalysis form (one of PR #651's types).
    """
    if isLegacyState(stimuliState):
        return legacy_item_stimulus(name, stimuliState[name])
    checkFormat(stimuliState)
    for item in stimuliState['items']:
        if item['name'] == name:
            return stimuli.Stimulus.load(item['stimulus'])
    raise KeyError(name)
