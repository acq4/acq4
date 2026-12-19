#!/usr/bin/env python
"""
StimGenerator.py -  Stimulus waveform generator + Qt widget
Copyright 2010  Luke Campagnola
Distributed under MIT/X11 license. See license.txt for more infomation.

The StimGenerator class is a Qt widget that provides a text box for
entering python code used to generate waveforms. The code can call the
functions in waveforms.py, and stim() with the neuroanalysis stimulus
classes in STIMULUS_CLASSES (see the generator's Help page).
"""

from collections import OrderedDict

import numpy as np
import re
import sys
import types

import pyqtgraph.units as units
from neuroanalysis import stimuli
from neuroanalysis.data.loaders.acq4_stimulus import prepend_holding
from acq4.logging_config import get_logger
from acq4.util import Qt
from . import waveforms
from .SeqParamSet import SequenceParamSet
from .StimParamSet import STIM_TYPES, StimParamSet
from .stimstate import STATE_FORMAT, convertLegacyState, isLegacyState, legacySeqMode

Ui_Form = Qt.importTemplate('.GeneratorTemplate')
logger = get_logger(__name__)

## neuroanalysis classes available to evaluated functions: those of the simple stim tree, plus the
## Stimulus container its compiled text uses for inputs
STIMULUS_CLASSES = {cls.__name__: cls for cls in [stimuli.Stimulus] + [t.stimClass for t in STIM_TYPES]}


class StimGenerator(Qt.QWidget):
    
    sigDataChanged = Qt.Signal()        ## Emitted when the output of getSingle() is expected to have changed
    sigStateChanged = Qt.Signal()       ## Emitted when the output of saveState() is expected to have changed
    sigParametersChanged = Qt.Signal()  ## Emitted when the sequence parameter space has changed
    sigFunctionChanged = Qt.Signal()    ## Emitted when the waveform-generating function has changed
    
    def __init__(self, parent=None):
        Qt.QWidget.__init__(self, parent)
        self.offset = 0.0
        self.ui = Ui_Form()
        self.ui.setupUi(self)
        self.ui.functionText.setFontFamily('Courier')
        self.ui.errorText.setVisible(False)
        
        self.advancedMode = None  ## if True, then the current state was generated in advanced
                                  ## mode. Otherwise, it was generated from the simple stim tree.
        self.lockMode = False     ## used to temporarily block changes to self.advancedMode
        self._deferTest = False   ## while True, edits skip test() and the signals it gates; the editor
                                  ## making them (stimParamsChanged, loadState) tests once when done
        
        self.pSpace = None    ## cached sequence parameter space

        self._sequenceRenames = {}  ## {legacy sequence name: current name} applied by the last loadState()
        self._loadNote = None       ## why the last loadState() opened a simple-mode state in advanced mode
        
        self.cache = {}       ## {_cacheKey(params): (waveform, saved stimulus state or None, warnings or None)}
        ## sample rate and length a device last requested a waveform at; None until one is requested.
        ## The cache only holds waveforms at these, but they outlive clearCache(): test() evaluates there.
        self.requestedRate = None
        self.requestedNPts = None
        
        self.meta = {  ## holds some extra information about signals (units, expected scale and range, etc)
                       ## mostly information useful in configuring SpinBoxes
            'x': {},
            'y': {},
            'xy': {}  ## values that are the product of x and y values
        }
        
        ## variables that are added into the function evaluation namespace.
        self.extraParams = {}
        
        ## Simple stim generator
        self.stimParams = StimParamSet()
        self.ui.stimulusTree.setParameters(self.stimParams, showTop=False)
        self.stimParams.sigTreeStateChanged.connect(self.stimParamsChanged)
        
        ## advanced stim generator
        self.seqParams = SequenceParamSet()
        self.ui.seqTree.setParameters(self.seqParams, showTop=False)
        
        self.setAdvancedMode(False)
        self.setError()

        self.updateWidgets()
        
        self.seqParams.sigTreeStateChanged.connect(self.seqParamsChanged)
        self.ui.functionText.textChanged.connect(self.funcChanged)
        
        self.ui.updateBtn.clicked.connect(self.update)
        self.ui.autoUpdateCheck.clicked.connect(self.autoUpdateClicked)

        self.ui.errorBtn.clicked.connect(self.updateWidgets)
        self.ui.helpBtn.clicked.connect(self.updateWidgets)
        self.ui.advancedBtn.toggled.connect(self.updateWidgets)
        self.ui.forceAdvancedBtn.clicked.connect(self.forceAdvancedClicked)
        self.ui.forceSimpleBtn.clicked.connect(self.forceSimpleClicked)

    def setEvalNames(self, **kargs):
        """Make variables accessible for use by evaluated functions."""
        self.extraParams.update(kargs)
        self.clearCache()
        self.autoUpdate()
        
    def delEvalName(self, name):
        del self.extraParams[name]
        self.clearCache()
        self.autoUpdate()

    def widgetGroupInterface(self):
        return (self.sigStateChanged, StimGenerator.saveState, StimGenerator.loadState)

    def setOffset(self, o):
        """Set the offset to be added to all generated data.
        This allows, for example, writing a pulse waveform such that 0 is 
        always assumed to mean the current holding value."""
        if self.offset != o:
            self.offset = o
            self.clearCache()
            self.autoUpdate()
            
    def setMeta(self, axis, **args):
        """Set meta data for X, Y, and XY axes. This is used primarily to configure
        SpinBoxes to display the correct units, limits, step sizes, etc.
        Meta data is _updated_, not replaced. Any previously specified keys will 
        still be present.
        
        Suggested args are:
            suffix='units', dec=True, minStep=1e-3, step=1, limits=(min, max)        
        """
        self.meta[axis].update(args)
        self.stimParams.setMeta(axis, self.meta[axis])
        self.clearCache()  ## the cached stimuli carry the 'y' units

    def clearCache(self):
        self.cache = {}
    
    def functionString(self):
        return str(self.ui.functionText.toPlainText())
    
    def update(self):
        ## Let others know that waveform generation has changed.
        ## Note: it's generally better to call autoUpdate instead.
        if self.test():
            self.sigDataChanged.emit()
    
    def autoUpdate(self):
        if self.ui.autoUpdateCheck.isChecked():
            self.update()
    
    def autoUpdateClicked(self):
        self.autoUpdate()
        self.sigStateChanged.emit()        

    def forceSimpleClicked(self):
        self.ui.advancedBtn.setChecked(False)
        self.setAdvancedMode(False)

    def forceAdvancedClicked(self):
        self.ui.advancedBtn.setChecked(True)
        self.setAdvancedMode(True)

    def updateWidgets(self):
        ## show/hide widgets depending on the current mode.
        errVis = self.ui.errorBtn.isChecked()
        self.ui.errorText.setVisible(errVis)
        if errVis or str(self.ui.errorText.toPlainText()) != '':
            self.ui.errorBtn.show()
        else:
            self.ui.errorBtn.hide()
        
        if self.ui.helpBtn.isChecked():
            self.ui.stack.setCurrentIndex(3)
            return
        if self.ui.advancedBtn.isChecked():
            self.ui.stack.setCurrentIndex(2)
        else:
            if self.advancedMode:
                self.ui.stack.setCurrentIndex(1)
            else:
                self.ui.stack.setCurrentIndex(0)

    def setAdvancedMode(self, adv):
        if self.lockMode or self.advancedMode == adv:
            return
        self.ui.advancedBtn.setChecked(adv)

        if not adv:
            self._loadNote = None
            self.stimParamsChanged()  ## to clear out advanced-mode settings
        self.advancedMode = adv
        self.updateWidgets()

    def funcChanged(self):
        ## called when the function text is edited
        self.setAdvancedMode(True)
        self._retestAndNotify()

    def _retestAndNotify(self):
        ## test the new function once; if ok, let others know
        self.clearCache()
        if self._deferTest:
            return
        if self.test():
            if self.ui.autoUpdateCheck.isChecked():
                self.sigDataChanged.emit()
            self.sigFunctionChanged.emit()
        self.sigStateChanged.emit()

    def seqParamsChanged(self, *args):
        ## called when advanced sequence parameter tree has changed
        
        #print "seqParamsChanged:", args, "\n"
        ## should filter out some uninteresting events here..
        
        self.setAdvancedMode(True)
        self.clearCache()
        self.pSpace = None
        if not self._deferTest and self.test() and self.ui.autoUpdateCheck.isChecked():
            self.sigDataChanged.emit()
        self.sigParametersChanged.emit()
        self.sigStateChanged.emit()
    
    def stimParamsChanged(self, param=None, changes=None):
        ## called when the simple stim generator tree changes
        try:
            funcStr, params = self.stimParams.compile()
        except:
            self.setError(str(sys.exc_info()[1]))
            raise
        self.clearCache()
        
        #print "stimParamsChanged:", changes, "\n"
        ## Update advanced-mode widgets to reflect (and ultimately enact) changes
        deferTest = self._deferTest
        try:
            self.lockMode = True    ## don't let anyone change the mode until we're done
            self._deferTest = True  ## test and update once, below, after the function is rewritten
            block = self.signalsBlocked()
            self.blockSignals(True) ## avoid emitting dataChanged signals twice
            try:
                self.seqParams.setState(params)
            finally:
                self.blockSignals(block)
            self.sigParametersChanged.emit()

            self.ui.functionText.setPlainText(funcStr)
        finally:
            self.lockMode = False
            self._deferTest = deferTest
        self._retestAndNotify()  ## also when only the sequences changed, which leaves the text as it was

    def test(self):
        """Check the sequence parameters and the function at its default point; return whether both are valid.

        Shows the error, or the default point's warnings, in the error box. The default point is evaluated (and
        cached) at the sample rate and length a device last requested, so errors that only appear there (such
        as a Filter cutoff above Nyquist) are caught. Until a device has requested a waveform, the function runs
        at rate 1 with ``stim()`` only building its stimuli, since evaluating them at that rate would fail; its
        warnings describe that 1-sample waveform, not a real one, so they are not shown.
        """
        try:
            self.paramSpace()
        except Exception:
            self.setError("Error in parameter list:\n" + str(sys.exc_info()[1]))
            return False
        try:
            if self.requestedRate is None:
                self._evalFunction(1, 1, {}, evalStimuli=False)
                message = None
            else:
                message = self._cached(self.requestedRate, self.requestedNPts, {})[2]
        except Exception:
            self.setError("Error in function:\n" + str(sys.exc_info()[1]))
            return False
        self.setError(message)
        return True
    
    def saveState(self):
        """ Return a dict structure with the state of the widget """
        #print "Saving state:", self.functionString()
        state = {
            'function': self.functionString(), 
            'params': self.seqParams.getState(), 
            'autoUpdate': self.ui.autoUpdateCheck.isChecked(),
            'advancedMode': self.advancedMode,
        }
        if not self.advancedMode:
            state['stimuli'] = self.stimParams.getState()
        return state
    
    def loadState(self, state):
        """Set the generator from a saveState() dict.

        The whole state is converted and checked before any of it is applied, so a state that fails to
        load leaves the generator unchanged. A legacy 'stimuli' state that convertLegacyState() can't
        convert (such as one holding acq4 PR #651's sineWave or steps) loads in advanced mode from the
        state's 'function' and 'params', with the stimulus tree left empty; the reason is logged and
        shown in the error box. sequenceRenames() then reports the legacy sequences this load renamed.
        """
        self._sequenceRenames = {}
        advanced = state.get('advancedMode')
        stimuliState = state.get('stimuli')
        legacySeqNames = []
        loadNote = None
        if stimuliState is not None and isLegacyState(stimuliState):
            try:
                stimuliState, legacySeqNames = convertLegacyState(stimuliState)
            except ValueError as exc:
                loadNote = f"Opened in advanced mode: the saved stimuli can't be loaded into the simple editor ({exc})."
                stimuliState = {'format': STATE_FORMAT, 'items': []}
                advanced = True
        if stimuliState is not None:
            self.stimParams.checkState(stimuliState)
        ## in simple mode the function and params are compiled from the stimulus tree
        fromTree = stimuliState is not None and advanced is False
        params = None
        if 'params' in state and not fromTree:
            params = _convertLegacyParams(state['params'])
            self.seqParams.checkState(params)

        if loadNote is not None:
            logger.info(loadNote)
        try:
            block = self.signalsBlocked()
            self.blockSignals(True)  ## avoid emitting multiple signals
            self._deferTest = True   ## test once, below, after the whole state is applied
            ## shown in the error box while there is no error, from the test() below
            self._loadNote = loadNote
            ## the stimulus tree goes first, as its change handler rewrites the function and params
            if stimuliState is not None:
                self.stimParams.setState(stimuliState)
            if 'function' in state and not fromTree:
                self.ui.functionText.setPlainText(state['function'])
            if params is not None:
                self.seqParams.setState(params)
            else:
                ## the sequences are the tree's, under its names
                self._sequenceRenames = self._treeRenames(legacySeqNames)
            if 'autoUpdate' in state:
                self.ui.autoUpdateCheck.setChecked(state['autoUpdate'])
            if advanced is not None:
                self.setAdvancedMode(advanced)
        finally:
            self._deferTest = False
            self.blockSignals(block)
            self.test()
            self.sigDataChanged.emit()
            self.sigStateChanged.emit()
            self.sigParametersChanged.emit()
            self.sigFunctionChanged.emit()

    def _treeRenames(self, legacySeqNames):
        """Return {legacy name: current name} for the sequences of the stimulus tree's items.

        *legacySeqNames* is convertLegacyState()'s list of {attr: legacy sequence name}, one per item.
        """
        renames = {}
        for item, names in zip(self.stimParams, legacySeqNames):
            for attr, old in names.items():
                new = item.param(attr).seqName()
                if new != old:
                    renames[old] = new
        return renames

    def sequenceRenames(self):
        """Return {saved sequence name: current name} for the legacy sequences the last loadState() renamed."""
        return dict(self._sequenceRenames)

    def paramSpace(self):
        """Return an ordered dict describing the parameter space"""
        ## return looks like:
        ## {
        ##   'param1': (singleVal, [sequence]),
        ##   'param2': (singleVal, [sequence]),
        ##   ...
        ## }
        
        if self.pSpace is None:
            #self.pSpace = seqListParse(self.paramString()) # get the sequence(s) and the targets
            self.pSpace = self.seqParams.compile()
        return self.pSpace


    def listSequences(self):
        """ return an ordered dict of the sequence parameter names and values in the same order as that
        of the axes returned by get Sequence"""
        ps = self.paramSpace()
        
        #l = [(k, (ps[k][1]*self.scale)+self.offset) for k in ps.keys() if ps[k][1] != None]
        l = [(k, ps[k][1]) for k in ps.keys() if ps[k][1] is not None]
        d = OrderedDict(l)
        
        ## d should look like: { 'param1': [val1, val2, ...],  ...  }
        return d
        
    def flatParamSpace(self):
        """return a list of every point in the parameter space"""
        l = self.listSequences()
        shape = tuple(l.values())
        ar = np.ones(shape)
        return np.argwhere(ar)
        
    def setError(self, msg=None):
        """Show error *msg*, or with no *msg* clear the error, showing the last load's note if there is one."""
        if msg is None or msg == '':
            self.ui.errorText.setText(self._loadNote or '')
            self.ui.errorBtn.setStyleSheet('')
            #self.ui.errorBtn.hide()
        else:
            self.ui.errorText.setText(msg)
            self.ui.errorBtn.setStyleSheet('QToolButton {border: 2px solid #F00; border-radius: 3px}')
            #self.ui.errorBtn.show()
        self.updateWidgets()
            
        
    def getSingle(self, rate, nPts, params=None):
        """
        Return a single generated waveform (possibly cached) with the given sample rate,
        number of samples, and sequence parameters: the function string's result plus ``self.offset``.
        """
        return self._cached(rate, nPts, params)[0]

    def getSingleAndStimulus(self, rate, nPts, params=None):
        """Return ``(waveform, stimulus)`` for one sequence point, both from the same evaluation of the current
        function and offset.

        *waveform* is as for getSingle(). *stimulus* is a new root Stimulus that the waveform was generated
        from, or None unless the function's result is exactly the output of one ``stim(...)`` call. The root
        holds ``Offset(self.offset)`` (if nonzero) followed by the ``stim(...)`` items, with units from the
        'y' meta.
        """
        wave, stimState, _ = self._cached(rate, nPts, params)
        return wave, None if stimState is None else stimuli.Stimulus.load(stimState)

    @staticmethod
    def _cacheKey(params):
        return tuple(params.items()) if params else ()

    def _cached(self, rate, nPts, params):
        """Return the cache entry for one sequence point, evaluating the function on a miss.

        A miss also shows the point's warnings in the error box.
        """
        if self.requestedRate != rate or self.requestedNPts != nPts:
            self.clearCache()
            self.requestedRate = rate
            self.requestedNPts = nPts

        key = self._cacheKey(params)
        entry = self.cache.get(key)
        if entry is None:
            wave, stim, message = self._evalFunction(rate, nPts, params or {})
            entry = self.cache[key] = (wave, None if stim is None else stim.save(), message)
            self.setError(message)
        return entry

    def _seqNamespace(self, params):
        """Return {seqName: value} for every sequence parameter at point *params* (defaults where absent)."""
        ns = {}
        seq = self.paramSpace()
        for k in seq:
            if k in params:  ## select correct value from sequence list
                try:
                    ns[k] = float(seq[k][1][params[k]])
                except IndexError:
                    print("Requested value %d for param %s, but only %d in the param list." % (params[k], str(k), len(seq[k][1])))
                    raise
            else:  ## just use single value
                ns[k] = float(seq[k][0])
        return ns

    def _evalFunction(self, rate, nPts, params, evalStimuli=True):
        """Evaluate the function string at sequence point *params*; return ``(waveform, stimulus, warnings)``.

        *waveform* has self.offset added; *stimulus* is as for getSingleAndStimulus(); *warnings* is a message
        or None. With *evalStimuli* False, ``stim(...)`` builds its Stimulus but returns zeros (for validating
        at sample rates the stimuli may reject).
        """
        ## create namespace with generator functions.
        ##   - iterates over all functions provided in waveforms module
        ##   - wrap each function to automatically provide rate and nPts arguments
        ns = {}
        arg = {'rate': rate, 'nPts': nPts}
        ns.update(arg)  ## copy rate and nPts to eval namespace
        for i in dir(waveforms):
            obj = getattr(waveforms, i)
            if type(obj) is types.FunctionType:
                ns[i] = self.makeWaveFunction(i, arg)

        ## add current sequence parameter values into namespace
        ns.update(self._seqNamespace(params))

        ## add units into namespace
        ns.update(units.allUnits)

        ## neuroanalysis stimulus classes, and stim(*items) -> read-only ndarray of their sum
        ns.update(STIMULUS_CLASSES)
        stimUnits = self.meta['y'].get('units') or self.meta['y'].get('suffix') or None
        built = []  ## (output, root Stimulus) of each stim() call

        def stim(*items):
            root = stimuli.Stimulus(description='StimGenerator', units=stimUnits, items=items)
            if evalStimuli:
                warnings = _stimulusWarnings(root, rate, nPts)
                if warnings:
                    arg['message'] = '\n'.join(warnings)
                out = root.eval(n_pts=nPts, sample_rate=rate).data
            else:
                out = np.zeros(nPts)
            out.setflags(write=False)  ## so the output can't be changed away from its recorded stimulus
            built.append((out, root))
            return out
        ns['stim'] = stim

        ## add extra parameters to namespace
        ns.update(self.extraParams)

        ## evaluate and return
        fn = self.functionString()
        ns['np'] = np

        if fn.strip() == '':
            ret = np.zeros(nPts)
        else:
            try:  # first try eval() without line breaks for backward compatibility
                ret = eval(fn.replace('\n', ''), ns, {})
            except SyntaxError:  # next try exec() as contents of a function
                try:
                    run = "\noutput=fn()\n"
                    code = "def fn():\n" + "\n".join(["    "+l for l in fn.split('\n')]) + run
                    lns = {}
                    exec(code, ns, lns)
                    ret = lns['output']
                except SyntaxError as err:
                    err.lineno -= 1
                    raise err

        stimulus = None
        for out, root in built:
            out.setflags(write=True)
            if out is ret:
                stimulus = root
        if stimulus is not None:
            prepend_holding(stimulus, self.offset)

        if isinstance(ret, np.ndarray):
            if ret.flags.writeable:
                ret += self.offset
            else:  ## a view taken of a stim() output while it was read-only
                ret = ret + self.offset
        elif ret is not None:
            raise TypeError("Function must return ndarray or None.")

        return ret, stimulus, arg.get('message') or None

    def makeWaveFunction(self, name, arg):
        ## Creates a copy of a wave function (such as steps or pulses) with the first parameter filled in
        ## Must be in its own function so that obj is properly scoped to the lambda function.
        obj = getattr(waveforms, name)
        return lambda *args, **kwargs: obj(arg, *args, **kwargs)
        



def _stimulusWarnings(root, rate, nPts):
    """Return warnings for square pulses shorter than one sample and for stimuli ending after the waveform."""
    warnings = {}
    end = 0
    todo = [root]
    while todo:
        s = todo.pop()
        todo.extend(s.items)
        todo.extend(s.inputs.values())
        end = max(end, s.global_end_time)
        if isinstance(s, stimuli.SquarePulse) and s.duration * rate < 1:
            warnings[f"WARNING: Pulse width {s.duration:g} s is too short for rate {rate:g} Hz"] = None
    if end > nPts / rate:
        warnings["WARNING: Function is longer than generated waveform."] = None
    return list(warnings)


## Old sequence parsing functions for backward compatibility:
##############################################################

def _convertLegacyParams(params):
    """Return saved advanced-mode sequence params with legacy forms (a text spec, 'range' mode) converted."""
    if isinstance(params, str):
        params = seqListParse(params)
    return OrderedDict(
        (name, {**spec, 'sequence': legacySeqMode(spec['sequence'])} if 'sequence' in spec else spec)
        for name, spec in params.items())


def seqListParse(text):
    s = OrderedDict()
    for l in text.split('\n'):
        if re.match(r'\w', l):
            seq = seqParse(l)
            name = seq['name']
            del seq['name']
            s[name] = seq
    return s
    

def seqParse(seqStr):
    seqStr = re.sub(r'\s', '', seqStr)
    
    ## Match like this: "varName=singleValue;sequenceString"
    m = re.match(r'(\w+)=([\deE\-\.]+)(;$|;(.*))?$', seqStr)
    if m is None:
        raise Exception("Syntax error in variable definition '%s'" % seqStr)
    (name, single, junk, seqStr) = m.groups()
    if seqStr is None:  ## no sequence specified, return now
        return {'name': name, 'default': single, 'sequence': 'off'}
    
    ## Match list format: "[val1,val2,...]"
    m = re.match(r'\[[\deE\-\.,]+\]$', seqStr)
    if m is not None:
        seq = seqStr.strip(' []')
        #seq = np.array(eval(seqStr))
        return {'name': name, 'default': single, 'sequence': 'list', 'list': seq}
    
    ## Match like this: "start:stop/length:opts" or "start:stop:step:opts"
    m = re.match(r'([\deE\-\.]+):([\deE\-\.]+)(/|:)([\deE\-\.]+)(:(\w+))?$', seqStr)
    if m is None:
        raise Exception("Syntax error in sequence string '%s'" % seqStr)
    
    (v1, v2, stepChar, v3, junk, opts) = m.groups()
    #v1 = float(v1)
    #v2 = float(v2)
    #v3 = float(v3)
    if opts is None:
        opts = ''

    if stepChar == ':':  ## convert stepSize -> nSteps
        seq = np.arange(float(v1), float(v2), float(v3))
        v2 = str(seq[-1])
        v3 = str(len(seq))
        
    return {'name': name, 'default': single, 'sequence': 'range', 
        'start': v1, 'stop': v2, 'steps': v3,
        'log spacing': 'l' in opts, 'randomize': 'r' in opts
    }
    #return (name, single, seq)
