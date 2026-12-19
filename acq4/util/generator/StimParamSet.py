"""Simple-mode stimulus tree for StimGenerator, built on neuroanalysis.stimuli."""
import numbers
import re
import textwrap

import numpy as np
import pyqtgraph as pg
import pyqtgraph.units as pgunits
from pyqtgraph.parametertree.parameterTypes import SimpleParameter, GroupParameter, ListParameter

from neuroanalysis import stimuli

from .stimstate import SEQ_KEYS, STATE_FORMAT, checkFormat

ALL_AXES = ('x', 'y', 'xy')


def formatValue(value, units=None):
    """Return an expression string that evaluates exactly to *value*, with pyqtgraph units in scope.

    Floats use an SI-prefixed *units* suffix (e.g. ``10*ms``) when one round-trips exactly.
    """
    if isinstance(value, (bool, np.bool_)):
        return repr(bool(value))
    if isinstance(value, numbers.Integral):
        return str(int(value))
    if isinstance(value, str):
        return repr(value)
    value = float(value)
    if units and np.isfinite(value):
        for precision in range(5, 18):
            s = pg.siFormat(value, suffix=units, space='*', precision=precision, allowUnicode=False)
            try:
                if eval(s, {'__builtins__': {}}, pgunits.allUnits) == value:
                    return s
            except (NameError, SyntaxError):
                break  # units not expressible in the units namespace
    return repr(value)


def _mergeSeq(seq, new):
    for name, data in new.items():
        if name in seq:
            raise ValueError(f"Duplicate sequence parameter name {name!r}")
        seq[name] = data


def _safeName(name):
    name = re.sub(r'\W', '_', str(name)) or 'stim'
    return '_' + name if name[0].isdigit() else name


# options of SeqParameter's sequence-spec children by SEQ_KEYS name, which alone decides the children; those
# marked 'valueAxis' take the parameter's own axis
_SEQ_CHILD_OPTS = {
    'sequence': {'type': 'list', 'value': 'off', 'limits': ['off', 'range (n)', 'range (step)', 'list']},
    'start': {'type': 'float', 'valueAxis': True, 'value': 0, 'visible': False},
    'stop': {'type': 'float', 'valueAxis': True, 'value': 0, 'visible': False},
    'steps': {'type': 'int', 'value': 10, 'visible': False},
    'step size': {'type': 'float', 'valueAxis': True, 'value': 10, 'visible': False},
    'log spacing': {'type': 'bool', 'value': False, 'visible': False},
    'list': {'type': 'str', 'value': '', 'visible': False},
    'randomize': {'type': 'bool', 'value': False, 'visible': False},
}


class SeqParameter(SimpleParameter):
    """A numeric parameter that may be sequenced over a range or list of values."""
    def __init__(self, **args):
        axis = args.get('axis', None)
        args['expanded'] = args.get('expanded', False)
        SimpleParameter.__init__(self, **args)
        initialParams = [ch.name() for ch in self]

        for name in SEQ_KEYS:
            opts = dict(_SEQ_CHILD_OPTS[name], name=name)
            if opts.pop('valueAxis', False):
                opts['axis'] = axis
            self.addChild(opts)

        self.visibleParams = {  ## list of params to display in each mode
            'off': initialParams+['sequence'],
            'range (n)': initialParams+['sequence', 'start', 'stop', 'steps', 'log spacing', 'randomize'],
            'range (step)': initialParams+['sequence', 'start', 'stop', 'step size', 'randomize'],
            'list': initialParams+['sequence', 'list', 'randomize'],
        }

    def treeStateChanged(self, param, changes):
        # catch changes to 'sequence' so we can hide/show other params.
        # Note: it would be easier to just catch self.sequence.sigValueChanged,
        # but this approach allows us to block tree change events so they are all
        # released as a single update.
        with self.treeChangeBlocker():
            # queue up change
            SimpleParameter.treeStateChanged(self, param, changes)

            # if needed, add some more changes before releasing the signal
            for param, change, data in changes:
                # if the sequence value changes, hide/show other parameters
                if param is self.param('sequence') and change == 'value':
                    vis = self.visibleParams[self['sequence']]
                    for ch in self:
                        if ch.name() in vis:
                            ch.show()
                        else:
                            ch.hide()

    def seqName(self):
        """Name of this parameter's sequence variable."""
        parent = self.parent()
        if hasattr(parent, 'seqVarName'):
            return parent.seqVarName(self.name())
        return f"{parent.varName()}_{self.name()}"

    def compile(self):
        """Return ``(valueString, None)`` if not sequenced, else ``(seqName, seqData)``."""
        if self['sequence'] == 'off':
            return self.valueString(self), None
        else:
            name = self.seqName()
            seqData = {
                'default': self.valueString(self),
                'sequence': self['sequence'],
            }
            if self['sequence'] == 'range (n)':
                seqData['start'] = self.valueString(self.param('start'))
                seqData['stop'] = self.valueString(self.param('stop'))
                seqData['steps'] = self['steps']
                seqData['log spacing'] = self['log spacing']
                seqData['randomize'] = self['randomize']
            elif self['sequence'] == 'range (step)':
                seqData['start'] = self.valueString(self.param('start'))
                seqData['stop'] = self.valueString(self.param('stop'))
                seqData['step size'] = self['step size']
                seqData['randomize'] = self['randomize']
            elif self['sequence'] == 'list':
                seqData['list'] = self['list']
                seqData['randomize'] = self['randomize']
            return name, seqData

    def valueString(self, param):
        if param.opts['type'] == 'int':
            return str(int(param.value()))
        units = param.opts.get('units') or param.opts.get('suffix')
        return formatValue(param.value(), units if isinstance(units, str) else None)

    def setOpts(self, **opts):
        SimpleParameter.setOpts(self, **opts)
        if 'readonly' in opts:  ## if this param is set to readonly, then disable sequencing.
            if opts['readonly'] is False:
                self['sequence'] = 'off'
            self.param('sequence').setOpts(readonly=opts['readonly'], visible=False)

    def getSeqState(self):
        """Return the sequence spec ({'sequence': mode, ...}) without the value."""
        mode = self['sequence']
        state = {'sequence': mode}
        for k in self.visibleParams[mode]:
            if k in SEQ_KEYS:
                state[k] = self[k]
        return state

    def setSeqState(self, state):
        """Set the sequence spec from a getSeqState() dict."""
        for k, v in state.items():
            self[k] = v
            self.param(k).setDefault(v)

    def uiParams(self):
        """Return the children that are neither the value nor its sequence spec (e.g. a pulse sum's 'affect')."""
        return [ch for ch in self if ch.name() not in SEQ_KEYS]


class InputParameter(GroupParameter):
    """Container for a named input of a stimulus; its items are summed into one Stimulus.

    Only meta for the axes in *axes* propagates into it.
    """
    def __init__(self, name, axes=ALL_AXES):
        self.axes = tuple(axes)
        GroupParameter.__init__(self, name=name, type='group', addText='Add input..',
                                addList=[cls.menuName for cls in STIM_TYPES])

    def addNew(self, typ):
        with self.treeChangeBlocker():
            child = self.addChild(STIM_TYPES_BY_MENU[typ]())
            child['start_time'] = 0  # relative to the host's start

    def addChild(self, child, *args, **kwargs):
        child = GroupParameter.addChild(self, child, *args, **kwargs)
        root = _stimRoot(self)
        if root is not None:
            root.applyMeta(child)
        return child

    def compile(self):
        exprs, seq = [], {}
        for ch in self:
            e, s = ch.compile()
            exprs.append(e)
            _mergeSeq(seq, s)
        desc = f"description={self.name()!r}"
        if not exprs:
            return f"Stimulus({desc})", seq
        body = textwrap.indent(',\n'.join(exprs), '  ')
        return f"Stimulus({desc}, items=[\n{body},\n])", seq

    def stimulusState(self):
        return stimuli.Stimulus.state_from_args({'description': self.name()}, items=[ch.stimulusState() for ch in self])

    def setStimulusState(self, state):
        """Replace this input's items from a saved stimulusState()."""
        with self.treeChangeBlocker():
            self.clearChildren()
            for itemState in state['items']:
                cls = stimParamClass(itemState['type'])
                desc = itemState.get('args', {}).get('description', cls.defaultName)
                ch = self.addChild(cls(name=_safeName(desc), autoIncrementName=True))
                ch.setStimulusState(itemState)


def _stimRoot(param):
    while param is not None and not isinstance(param, StimParamSet):
        param = param.parent()
    return param


def _axisAllowed(param, axis):
    while param is not None and not isinstance(param, StimParamSet):
        if isinstance(param, InputParameter) and axis not in param.axes:
            return False
        param = param.parent()
    return True


class StimParameter(GroupParameter):
    """One neuroanalysis stimulus in the simple stim tree.

    Subclasses set ``stimClass``, ``menuName``, ``defaultName`` and ``paramSpecs``: child parameter
    options named after ``stimClass`` constructor arguments (``type='list'`` gives a fixed choice,
    anything else a SeqParameter). Each name in ``stimClass._inputs`` gets an InputParameter child,
    receiving meta for ``inputAxes[name]`` (default all axes).
    """
    stimClass = None
    menuName = None
    defaultName = None
    paramSpecs = []
    inputAxes = {}

    def __init__(self, name=None, **kargs):
        if name is None:
            name = self.defaultName
            kargs['autoIncrementName'] = True
        children = [self._makeParam(spec) for spec in self.paramSpecs]
        children += [InputParameter(n, axes=self.inputAxes.get(n, ALL_AXES)) for n in self.stimClass._inputs]
        kargs.setdefault('type', self.stimClass.__name__)
        GroupParameter.__init__(self, name=name, removable=True, renamable=True, strictNaming=True,
                                children=children, **kargs)

    @staticmethod
    def _makeParam(spec):
        if spec.get('type') == 'list':
            return ListParameter(**spec)
        return SeqParameter(**spec)

    def varName(self):
        return self.name().replace(' ', '_')

    def seqVarName(self, attr):
        """Sequence variable name for *attr*: ``<item>_<attr>``, prefixed by ``<owner>_<input>_`` when nested."""
        parent = self.parent()
        if isinstance(parent, InputParameter):
            return f"{parent.parent().seqVarName(parent.name())}_{self.varName()}_{attr}"
        return f"{self.varName()}_{attr}"

    def inputParams(self):
        return [self.param(n) for n in self.stimClass._inputs]

    def iterSeqParams(self, prefix=()):
        """Yield ``(path, SeqParameter)`` for this item and its nested inputs; path is relative to this item."""
        for ch in self:
            if isinstance(ch, SeqParameter):
                yield prefix + (ch.name(),), ch
            elif isinstance(ch, InputParameter):
                for item in ch:
                    yield from item.iterSeqParams(prefix + (ch.name(), item.name()))

    def argExprs(self):
        """Return ``({attr: expression}, {seqName: seqData})`` for this item's own parameters."""
        exprs, seq = {}, {}
        for spec in self.paramSpecs:
            p = self.param(spec['name'])
            if isinstance(p, SeqParameter):
                s, seqData = p.compile()
                if seqData is not None:
                    seq[s] = seqData
                    if p.opts['type'] == 'int':
                        s = f"round({s})"
            else:
                s = repr(p.value())
            exprs[spec['name']] = s
        return exprs, seq

    def compile(self):
        """Return ``(expression, {seqName: seqData})``; the expression builds this item's Stimulus."""
        exprs, seq = self.argExprs()
        exprs['description'] = repr(self.name())
        args = ', '.join(f"{k}={v}" for k, v in exprs.items())
        cls = self.stimClass.__name__
        inputs = self.inputParams()
        if not inputs:
            return f"{cls}({args})", seq
        parts = [args]
        for inp in inputs:
            e, s = inp.compile()
            _mergeSeq(seq, s)
            parts.append(f"{inp.name()}={e}")
        body = textwrap.indent(',\n'.join(parts), '  ')
        return f"{cls}(\n{body},\n)", seq

    def stimulusState(self):
        """Return the ``save()`` state of this item's default (unsequenced) Stimulus.

        Built without instantiating, so it works for parameters the Stimulus would reject.
        """
        args = {}
        for spec in self.paramSpecs:
            v = self[spec['name']]
            if spec['type'] == 'int':
                v = int(round(float(v)))
            elif spec['type'] != 'list':
                v = float(v)
            args[spec['name']] = v
        args['description'] = self.name()
        inputs = {inp.name(): inp.stimulusState() for inp in self.inputParams()}
        return self.stimClass.state_from_args(args, inputs)

    def setStimulusState(self, state):
        """Set parameter values and inputs from a saved Stimulus state."""
        if state['type'] != self.stimClass.__name__:
            raise ValueError(f"{self.name()}: expected {self.stimClass.__name__} state, got {state['type']!r}")
        if state.get('items'):
            raise ValueError(f"{self.name()}: child items are not supported")
        args = state.get('args', {})
        for spec in self.paramSpecs:
            if spec['name'] in args:
                p = self.param(spec['name'])
                p.setValue(args[spec['name']])
                p.setDefault(args[spec['name']])
        inputs = state.get('inputs', {})
        for inp in self.inputParams():
            if inp.name() in inputs:
                inp.setStimulusState(inputs[inp.name()])

    def sequenceState(self):
        """Return {dotted path: sequence spec} for every sequenced parameter, including nested ones."""
        return {'.'.join(path): p.getSeqState() for path, p in self.iterSeqParams() if p['sequence'] != 'off'}

    def setSequenceState(self, sequences):
        for path, spec in sequences.items():
            self._paramAt(path).setSeqState(spec)

    def uiState(self):
        """Return {dotted path: value} of the acq4-only parameters (not part of the Stimulus), including nested ones."""
        return {'.'.join(path + (ch.name(),)): ch.value()
                for path, p in self.iterSeqParams() for ch in p.uiParams()}

    def setUiState(self, state):
        for path, value in state.items():
            self._paramAt(path).setValue(value)

    def _paramAt(self, path):
        """Return the parameter at a dotted path from sequenceState()/uiState()."""
        parts = path.split('.')
        item = self
        while len(parts) > 2:  # <input>.<item> steps down to a nested item
            item = item.param(parts[0], parts[1])
            parts = parts[2:]
        return item.param(*parts)


class PulseParameter(StimParameter):
    """SquarePulse, with a 'sum' (duration * amplitude) helper that may be sequenced instead of its *affect* target."""
    stimClass = stimuli.SquarePulse
    menuName = 'Pulse'
    defaultName = 'Pulse'
    durationAttr = 'duration'
    paramSpecs = [
        dict(name='start_time', type='float', axis='x', value=0.01),
        dict(name='duration', type='float', axis='x', value=0.01),
        dict(name='amplitude', type='float', axis='y', value=0),
    ]

    def __init__(self, name=None, **kargs):
        StimParameter.__init__(self, name, **kargs)
        dur = self.durationAttr
        self.addChild(SeqParameter(
            name='sum', type='float', axis='xy', value=0, limits=(0, None),
            children=[{'name': 'affect', 'type': 'list', 'limits': [dur, 'amplitude'], 'value': dur}]))
        self.param(dur).sigValueChanged.connect(self.lenChanged)
        self.param('amplitude').sigValueChanged.connect(self.ampChanged)
        self.param('sum').sigValueChanged.connect(self.sumChanged)

    def lenChanged(self):
        self.param('sum').setValue(abs(self[self.durationAttr]) * self['amplitude'], blockSignal=self.sumChanged)

    def ampChanged(self):
        self.param('sum').setValue(abs(self[self.durationAttr]) * self['amplitude'], blockSignal=self.sumChanged)

    def sumChanged(self):
        dur = self.durationAttr
        if self['sum', 'affect'] == dur:
            sign = 1 if self[dur] >= 0 else -1
            if self['amplitude'] == 0:
                self.param(dur).setValue(0, blockSignal=self.lenChanged)
            else:
                self.param(dur).setValue(sign * self['sum'] / self['amplitude'], blockSignal=self.lenChanged)
        else:
            sign = 1 if self['amplitude'] >= 0 else -1
            if self[dur] == 0:
                self.param('amplitude').setValue(0, blockSignal=self.ampChanged)
            else:
                self.param('amplitude').setValue(sign * self['sum'] / self[dur], blockSignal=self.ampChanged)

    def _sumTarget(self):
        """Return ``(target, other)`` attrs for a sequenced sum (target = sum / other); raise if not allowed."""
        target = self['sum', 'affect']
        other = 'amplitude' if target == self.durationAttr else self.durationAttr
        p = self.param(target)
        if not p.writable():
            raise ValueError(f"{self.name()}: Can not sequence over {target}; it is a read-only parameter.")
        if p['sequence'] != 'off':
            raise ValueError(f"{self.name()}: Can not sequence over {target} and sum simultaneously.")
        return target, other

    def argExprs(self):
        exprs, seq = StimParameter.argExprs(self)
        sumName, sumSeq = self.param('sum').compile()
        if sumSeq is not None:
            target, other = self._sumTarget()
            exprs[target] = f"{sumName} / ({exprs[other]})"
            seq[sumName] = sumSeq
        return exprs, seq


class PulseTrainParameter(PulseParameter):
    stimClass = stimuli.SquarePulseTrain
    menuName = 'Pulse Train'
    defaultName = 'PulseTrain'
    durationAttr = 'pulse_duration'
    paramSpecs = [
        dict(name='start_time', type='float', axis='x', value=0.01),
        dict(name='n_pulses', type='int', value=10, limits=(1, None)),
        dict(name='pulse_duration', type='float', axis='x', value=0.005),
        dict(name='amplitude', type='float', axis='y', value=0),
        dict(name='interval', type='float', axis='x', value=0.01),
    ]


_HZ = dict(units='Hz', siPrefix=True, dec=True)


class SineParameter(StimParameter):
    stimClass = stimuli.Sine
    menuName = 'Sine'
    defaultName = 'Sine'
    paramSpecs = [
        dict(name='start_time', type='float', axis='x', value=0.01),
        dict(name='duration', type='float', axis='x', value=0.1, limits=(0, None)),
        dict(name='frequency', type='float', value=10.0, limits=(0, None), **_HZ),
        dict(name='amplitude', type='float', axis='y', value=0),
        dict(name='phase', type='float', value=0, tip='Initial phase (radians)'),
        dict(name='offset', type='float', axis='y', value=0),
    ]


class ChirpParameter(StimParameter):
    stimClass = stimuli.Chirp
    menuName = 'Chirp'
    defaultName = 'Chirp'
    paramSpecs = [
        dict(name='start_time', type='float', axis='x', value=0.01),
        dict(name='duration', type='float', axis='x', value=0.1, limits=(0, None)),
        dict(name='start_frequency', type='float', value=1.0, limits=(0, None), **_HZ),
        dict(name='end_frequency', type='float', value=100.0, limits=(0, None), **_HZ),
        dict(name='amplitude', type='float', axis='y', value=0),
        dict(name='phase', type='float', value=0, tip='Initial phase (radians)'),
        dict(name='offset', type='float', axis='y', value=0),
    ]


class RampParameter(StimParameter):
    stimClass = stimuli.Ramp
    menuName = 'Ramp'
    defaultName = 'Ramp'
    paramSpecs = [
        dict(name='start_time', type='float', axis='x', value=0.01),
        dict(name='duration', type='float', axis='x', value=0.1, limits=(0, None)),
        dict(name='slope', type='float', value=0, tip='Units per second'),
        dict(name='offset', type='float', axis='y', value=0),
    ]


class PspParameter(StimParameter):
    stimClass = stimuli.Psp
    menuName = 'Psp'
    defaultName = 'Psp'
    paramSpecs = [
        dict(name='start_time', type='float', axis='x', value=0.01),
        dict(name='rise_time', type='float', axis='x', value=0.002, limits=(0, None)),
        dict(name='decay_tau', type='float', axis='x', value=0.01, limits=(0, None)),
        dict(name='amplitude', type='float', axis='y', value=0),
        dict(name='rise_power', type='float', value=2.0, limits=(0, None)),
    ]


class OffsetParameter(StimParameter):
    stimClass = stimuli.Offset
    menuName = 'Offset'
    defaultName = 'Offset'
    paramSpecs = [
        dict(name='start_time', type='float', axis='x', value=0),
        dict(name='amplitude', type='float', axis='y', value=0),
    ]


class NoiseParameter(StimParameter):
    """Noise; new items start with a random seed."""
    stimClass = stimuli.Noise
    menuName = 'Noise'
    defaultName = 'Noise'
    paramSpecs = [
        dict(name='start_time', type='float', axis='x', value=0.01),
        dict(name='duration', type='float', axis='x', value=0.1, limits=(0, None)),
        dict(name='sigma', type='float', axis='y', value=0, limits=(0, None)),
        dict(name='mean', type='float', axis='y', value=0),
        dict(name='noise_type', type='list', limits=list(stimuli.Noise.spectral_exponents), value='white'),
        dict(name='seed', type='int', value=0, limits=(0, None)),
    ]

    def __init__(self, name=None, **kargs):
        StimParameter.__init__(self, name, **kargs)
        self.param('seed').setValue(int(np.random.SeedSequence().entropy % 2**31))


class PwmParameter(StimParameter):
    """Pwm; the 'duty' input is dimensionless, so only time-axis meta reaches it."""
    stimClass = stimuli.Pwm
    menuName = 'Pwm'
    defaultName = 'Pwm'
    inputAxes = {'duty': ('x',)}
    paramSpecs = [
        dict(name='start_time', type='float', axis='x', value=0.01),
        dict(name='duration', type='float', axis='x', value=0.1, limits=(0, None)),
        dict(name='period', type='float', axis='x', value=0.001, limits=(0, None)),
        dict(name='amplitude', type='float', axis='y', value=0),
    ]


class FilterParameter(StimParameter):
    stimClass = stimuli.Filter
    menuName = 'Filter'
    defaultName = 'Filter'
    paramSpecs = [
        dict(name='start_time', type='float', axis='x', value=0),
        dict(name='filter_type', type='list', limits=list(stimuli.Filter.filter_types), value='bessel'),
        dict(name='cutoff', type='float', value=1000.0, limits=(0, None), **_HZ),
        dict(name='order', type='int', value=4, limits=(1, None)),
    ]


## Stimulus classes offered in the "Add Stimulus" menus, in menu order.
STIM_TYPES = [
    PulseParameter,
    PulseTrainParameter,
    SineParameter,
    ChirpParameter,
    RampParameter,
    PspParameter,
    OffsetParameter,
    NoiseParameter,
    PwmParameter,
    FilterParameter,
]
STIM_TYPES_BY_MENU = {cls.menuName: cls for cls in STIM_TYPES}


def stimParamClass(stimType):
    """Return the StimParameter class for a neuroanalysis class name; raise ValueError if unknown."""
    for cls in STIM_TYPES:
        if cls.stimClass.__name__ == stimType:
            return cls
    raise ValueError(f"Unknown stimulus type {stimType!r}")


class StimParamSet(GroupParameter):
    """Top-level parameter of the simple stim generator tree."""
    def __init__(self):
        GroupParameter.__init__(self, name='Stimuli', type='group',
                           addText='Add Stimulus..', addList=[cls.menuName for cls in STIM_TYPES])
        self.meta = {}

    def addNew(self, typ):
        with self.treeChangeBlocker():  ## suppress change signal until all children are built
            self.addChild(STIM_TYPES_BY_MENU[typ]())

    def addChild(self, child, *args, **kwargs):
        child = GroupParameter.addChild(self, child, *args, **kwargs)
        self.applyMeta(child)
        return child

    def applyMeta(self, item):
        """Apply stored meta to the descendants of *item*, honoring input axis restrictions."""
        for axis, opts in self.meta.items():
            if _axisAllowed(item, axis):
                self.setMeta(axis, opts, root=item)

    def setMeta(self, axis, opts=None, root=None, **kargs):  ## set units, limits, etc.
        ## Set meta-properties (units, limits, readonly, etc.) for specific sets of values
        ## axis should be 'x', 'y', or 'xy'
        if opts is None:
            opts = {}
        opts.update(kargs)
        if root is None:
            root = self
            self.meta[axis] = opts
        for ch in root:
            if ch.opts.get('axis', None) == axis:   ## set options on any parameter that matches axis
                ch.setOpts(**opts)
            if isinstance(ch, InputParameter) and axis not in ch.axes:
                continue
            self.setMeta(axis, opts, root=ch)

    def compile(self):
        """Return ``(functionString, {seqName: seqData})``; the string is an equivalent advanced-mode expression."""
        exprs, seq = [], {}
        for ch in self:
            e, s = ch.compile()
            exprs.append(e)
            _mergeSeq(seq, s)
        if not exprs:
            return 'stim()', seq
        body = textwrap.indent(',\n'.join(exprs), '  ')
        return f"stim(\n{body},\n)", seq

    def setState(self, state):
        """Load a current-format saved 'stimuli' state; StimGenerator.loadState converts legacy ones."""
        checkFormat(state)
        with self.treeChangeBlocker():
            self.clearChildren()
            self._addItems(state)

    def checkState(self, state):
        """Raise the error that setState(*state*) would, without changing this tree."""
        # Loads into a scratch root with the same meta. Items built there aren't moved into this tree,
        # because adding a parameter to a tree widget writes its value back clamped to the widget's limits.
        checkFormat(state)
        scratch = StimParamSet()
        scratch.meta = self.meta
        scratch._addItems(state)

    def _addItems(self, state):
        for item in state['items']:
            stimState = item['stimulus']
            ch = self.addChild(stimParamClass(stimState['type'])(name=item['name']))
            ch.setStimulusState(stimState)
            ch.setSequenceState(item['sequences'])
            ch.setUiState(item['ui'])

    def getState(self):
        items = []
        for ch in self:
            items.append({
                'name': ch.name(),
                'stimulus': ch.stimulusState(),
                'sequences': ch.sequenceState(),
                'ui': ch.uiState(),
            })
        return {'format': STATE_FORMAT, 'items': items}
