import weakref

from acq4.devices.DAQGeneric.DaqChannelGui import OutputChannelGui, InputChannelGui
from acq4.devices.Device import TaskGui
from acq4.devices.daq_result import channelRow
from acq4.util import Qt
from acq4.util.generator.StimGenerator import StimGenerator
from pyqtgraph import PlotWidget
from pyqtgraph.WidgetGroup import WidgetGroup

Ui_Form = Qt.importTemplate('.TaskTemplate')


class DAQGenericTaskGui(TaskGui):
    
    def __init__(self, dev, task, ownUi=True):
        TaskGui.__init__(self, dev, task)
        self.plots = weakref.WeakValueDictionary()
        self.channels = {}
        
        if ownUi:
            self.ui = Ui_Form()
            self.ui.setupUi(self)
            self.stateGroup = WidgetGroup([
                (self.ui.topSplitter, 'splitter1'),
                (self.ui.controlSplitter, 'splitter2'),
                (self.ui.plotSplitter, 'splitter3'),
            ])
            self.createChannelWidgets(self.ui.controlSplitter, self.ui.plotSplitter)
            self.ui.topSplitter.setStretchFactor(0, 0)
            self.ui.topSplitter.setStretchFactor(1, 1)
            
        else:
            ## If ownUi is False, then the UI is created elsewhere and createChannelWidgets must be called from there too.
            self.stateGroup = None
        
    def createChannelWidgets(self, ctrlParent, plotParent):
        ## Create plots and control widgets
        for ch in self.dev._DGConfig:
            (w, p) = self.createChannelWidget(ch)
            plotParent.addWidget(p)
            ctrlParent.addWidget(w)

    def createChannelWidget(self, ch, daqName=None):
        conf = self.dev._DGConfig[ch]
        p = PlotWidget(self)
        p.setObjectName(f"DAQGeneric_{self.dev.name()}_{ch}_plot")
        
        units = ''
        if 'units' in conf:
            units = conf['units']
            
        p.setLabel('left', text=ch, units=units)
        self.plots[ch] = p
        
        p.registerPlot(self.dev.name() + '.' + ch)
        
        if conf['type'] in ['ao', 'do']:
            w = OutputChannelGui(self, ch, conf, p, self.dev, self.taskRunner, daqName)
            w.sigSequenceChanged.connect(self.sequenceChanged)
        elif conf['type'] in ['ai', 'di']:
            w = InputChannelGui(self, ch, conf, p, self.dev, self.taskRunner, daqName)
        else:
            raise Exception("Unrecognized device type '%s'" % conf['type'])
        self.channels[ch] = w
        
        return (w, p)

    def saveState(self):
        if self.stateGroup is not None:
            state = self.stateGroup.state().copy()
        else:
            state = {}
        state['channels'] = {}
        for ch in self.channels:
            state['channels'][ch] = self.channels[ch].saveState()
        return state

    def restoreState(self, state):
        try:
            if self.stateGroup is not None:
                self.stateGroup.setState(state)
            for ch in state['channels']:
                try:
                    self.channels[ch].restoreState(state['channels'][ch])
                except KeyError:
                    msg = f"Warning: Cannot restore state for channel {self.dev.name()}.{ch} (channel does not exist on this device)"
                    self.dev.logger.exception(msg)
                    continue
        except:
            self.dev.logger.exception('Error while restoring GUI state:')

    def sequenceRenames(self, state):
        renames = {}
        for ch, chState in state['channels'].items():
            # input channels have no generator
            if ch in self.channels and 'waveGeneratorWidget' in chState:
                chRenames = StimGenerator.sequenceRenames(chState['waveGeneratorWidget'])
                renames.update({f"{ch}.{old}": f"{ch}.{new}" for old, new in chRenames.items()})
        return renames

    def listSequence(self):
        ## returns sequence parameter names and lengths
        l = {}
        for ch in self.channels:
            chl = self.channels[ch].listSequence()
            for k in chl:
                l[ch+'.'+k] = chl[k]
        return l
        
    def sequenceChanged(self):
        self.sigSequenceChanged.emit(self.dev.name())
        
    def taskStarted(self, params):  ## automatically invoked from TaskGui
        """Remove the previous run's live curves, then pass this device's *params* to the channels."""
        for chGui in self.channels.values():
            chGui.discardLiveData()  # left over if the last run ended without a result
        ## Pull out parameters for this device
        params = dict([(p[1], params[p]) for p in params if p[0] == self.dev.name()])
        
        for ch in self.channels:
            ## Extract just the parameters the channel will need
            chParams = {}
            search = ch + '.'
            for k in params:
                if k[:len(search)] == search:
                    chParams[k[len(search):]] = params[k]
            self.channels[ch].taskStarted(chParams)
            
    def taskSequenceStarted(self):  ## automatically invoked from TaskGui
        for ch in self.channels:
            self.channels[ch].taskSequenceStarted()
        
    def generateTask(self, params=None):
        if params is None:
            params = {}
        p = {}
        for ch in self.channels:
            ## Extract just the parameters the channel will need
            chParams = {}
            search = ch + '.'
            for k in params:
                if k[:len(search)] == search:
                    chParams[k[len(search):]] = params[k]
            ## request the task from the channel
            p[ch] = self.channels[ch].generateTask(chParams)
        return p
        
    def handlePartialResult(self, result, params):
        """Show each displayed channel's settled samples of the partial *result* (see TaskGui.handlePartialResult)."""
        settled = result.settlement.counts
        time = result.xvals('Time')
        for ch in result.listColumns('Channel'):
            if ch in self.channels:
                self.channels[ch].showLiveData(time, channelRow(result, ch), settled.get(ch, 0), params)

    def handleResult(self, result, params):
        """Pass each channel its column of the final *result*; a channel without one discards its live curve."""
        for ch, chGui in self.channels.items():
            if result is not None and result.hasColumn(0, ch):
                chGui.handleResult(result[ch], params)
            else:
                chGui.discardLiveData()
            
    def getChanHolding(self, chan):
        """Return the holding value that this channel will use when the task is run."""
        return self.dev.getChanHolding(chan)
            
    def quit(self):
        TaskGui.quit(self)
        for ch in self.channels:
            self.channels[ch].quit()
        
