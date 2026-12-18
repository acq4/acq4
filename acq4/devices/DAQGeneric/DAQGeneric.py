import functools
from collections import OrderedDict
from typing import Optional

import numpy as np

from MetaArray import MetaArray
from acq4.devices.daq_result import ResultAccumulator, ResultColumn
from acq4.devices.DAQGeneric.taskGUI import DAQGenericTaskGui
from acq4.devices.Device import Device, DeviceTask
from acq4.util import Qt
from acq4.util.Mutex import Mutex
from pyqtgraph import siFormat
from pyqtgraph.debug import Profiler

Ui_Form = Qt.importTemplate('.DeviceTemplate')


def savedStimulus(stim):
    """Return the saved state of a command's 'stimulus' (a neuroanalysis Stimulus) for result metadata.

    Dicts (already-saved states) and None pass through unchanged.
    """
    if stim is None or isinstance(stim, dict):
        return stim
    return stim.save()


class DataMapping:
    """Class that maps values between the voltages on a DAQ channel and the physically measured units.
    By default, this class applies a simple linear scale and offset for analog channels. Digital channels
    may optionally be inverted.
        Vout = Value * scale - offset
        Value = (Vin + offset) * scale
    This class may be subclassed to allow any arbitrary mapping (eg, calibration curves, etc.)
    """

    def __init__(self, device, chans=None):
        """When mapping initializes, it immediately grabs the scale and offset for each channel
        specified in chans (or all channels if None). This means that the mapping is only valid
        as long as these values have not changed."""
        self.device = device
        self.scale = {}
        self.offset = {}
        if chans is None:
            chans = device.listChannels()
        if isinstance(chans, str):
            chans = [chans]
        for ch in chans:
            self.scale[ch] = device.getChanScale(ch)
            self.offset[ch] = device.getChanOffset(ch)

    def mapToDaq(self, chan, data):
        scale = self.scale[chan]
        offset = self.offset[chan]
        return (_signed(data, scale, offset) * scale) - offset

    def mapFromDaq(self, chan, data):
        scale = self.scale[chan]
        offset = self.offset[chan]
        return (_signed(data, scale, offset) + offset) * scale


def _signed(data, scale, offset):
    """Return unsigned-integer *data* as int64 if *scale* or *offset* is negative (numpy 2 rejects the mix)."""
    if isinstance(data, np.ndarray) and data.dtype.kind == 'u' and (scale < 0 or offset < 0):
        return data.astype(np.int64)
    return data


class ChannelHandle(object):
    def __init__(self, dev, channel):
        self.dev = dev
        self.channel = channel


class DAQGeneric(Device):
    """
    Config format:
        channels:
            ChannelName1:
                device: 'DaqDeviceName'
                channel: '/Dev1/ao0'
                type: 'ao'
                units: 'A'
                scale: 200 * mV / nA
            ChannelName2:
                device: 'DaqDeviceName'
                channel: '/Dev1/ai3'
                type: 'ai'
                mode: 'nrse'
                units: 'A'
                scale: 200 * nA / mV
            ChannelName3:
                device: 'DaqDeviceName'
                channel: '/Dev1/line7'
                type: 'di'
                invert: True
        
    """
    sigHoldingChanged = Qt.Signal(object, object)

    def __init__(self, dm, config, name, deviceConfig=None):
        Device.__init__(self, dm, deviceConfig or config, name)
        self._DGLock = Mutex(Qt.QMutex.Recursive)  ## protects access to _DGHolding, _DGConfig
        ## Do some sanity checks here on the configuration

        # 'channels' key is expected; for backward compatibility we just use the top-level config.
        config = config.get('channels', config)
        self._DGConfig = config
        self._DGHolding = {}
        for ch in config:
            if config[ch]['type'][0] != 'a' and ('scale' in config[ch] or 'offset' in config[ch]):
                raise ValueError(f"Scale/offset only allowed for analog channels. ({name}.{ch})")

            if 'scale' not in config[ch]:
                config[ch]['scale'] = 1  ## must be int to prevent accidental type conversion on digital data
            if 'offset' not in config[ch]:
                config[ch]['offset'] = 0
            if config[ch].get('invert', False):
                if config[ch]['type'][0] != 'd':
                    raise ValueError(f"Inversion only allowed for digital channels. ({name}.{ch})")
                config[ch]['scale'] = -1
                config[ch]['offset'] = -1

            if 'holding' not in config[ch]:
                config[ch]['holding'] = 0.0

            ## It is possible to create virtual channels with no real hardware connection
            if 'device' in config[ch]:
                daq = self.dm.getDevice(config[ch]['device'])
                daq.verifyChannelBelongs(config[ch]['channel'])
            else:
                config[ch]['virtual'] = True

            ## set holding value for all output channels now
            if config[ch]['type'][1] == 'o':
                self.setChanHolding(ch, config[ch]['holding'])
                # self._DGHolding[ch] = config[ch]['holding']

        dm.declareInterface(name, ['daqChannelGroup'], self)
        for ch in config:
            dm.declareInterface(f"{name}.{ch}", ['daqChannel'], ChannelHandle(self, ch))

    def mapToDAQ(self, channel, data):
        mapping = self.getMapping(chans=[channel])
        return mapping.mapToDaq(channel, data)

    def mapFromDAQ(self, channel, data):
        mapping = self.getMapping(chans=[channel])
        return mapping.mapFromDaq(channel, data)

    def getMapping(self, chans=None):
        return DataMapping(self, chans)

    def createTask(self, cmd, parentTask):
        return DAQGenericTask(self, cmd, parentTask)

    def getConfigParam(self, param):
        return self._DGConfig.get(param, None)

    def setChanHolding(self, channel, level=None, block=True, mapping=None):
        """Define and set the holding values for this channel
        If *block* is True, then return only after the value has been set on the DAQ.
        If *block* is False, then simply schedule the change to take place when the DAQ is available.
        *mapping* is a DataMapping object which tells the device how to translate *level* into
            a voltage on the physical DAQ channel. If *mapping* is None, then it will use self.getMapping(*channel*)
            to determine the correct mapping.
        """
        prof = Profiler(disabled=True)
        with self._DGLock:
            prof('lock')
            ### Set correct holding level here...
            if level is None:
                level = self._DGHolding[channel]
                if level is None:
                    raise ValueError(f"No remembered holding level for channel {channel}")
            else:
                self._DGHolding[channel] = level

            if mapping is None:
                mapping = self.getMapping(channel)
            val = mapping.mapToDaq(channel, self._DGHolding[channel])
            prof('map')

            chConf = self._DGConfig[channel]
            isVirtual = chConf.get('virtual', False)
            if not isVirtual:
                daq = chConf['device']
                chan = chConf['channel']
                daqDev = self.dm.getDevice(daq)
            prof('get dev')

        ## release DGLock before setChannelValue
        if not isVirtual:
            if block:
                daqDev.setChannelValue(chan, val, block=True)
            else:
                daqDev.setChannelValue(chan, val, block=False,
                                       delaySetIfBusy=True)  ## Note: If a task is running, this will not be set until it completes.
        prof('set channel value')
        self.sigHoldingChanged.emit(channel, level)
        prof('emit')

    def getChanHolding(self, chan):
        with self._DGLock:
            return self._DGHolding[chan]

    def getChannelValue(self, channel, block=True, raw=False):
        with self._DGLock:
            daq = self._DGConfig[channel]['device']
            chan = self._DGConfig[channel]['channel']
            mode = self._DGConfig[channel].get('mode', None)

        ## release _DGLock before getChannelValue
        daqDev = self.dm.getDevice(daq)
        val = daqDev.getChannelValue(chan, mode=mode, block=block)
        if not raw:
            return self.mapFromDAQ(channel, val)
        else:
            return val

    def setChannelValue(self, channel, value, block=True):
        with self._DGLock:
            daq = self._DGConfig[channel]['device']
            chan = self._DGConfig[channel]['channel']
        daqDev = self.dm.getDevice(daq)
        value = self.mapToDAQ(channel, value)
        daqDev.setChannelValue(chan, value, block=block)

    def reconfigureChannel(self, chan, config):
        """Allows reconfiguration of channel properties (including the actual DAQ channel name)"""
        with self._DGLock:
            self._DGConfig[chan].update(config)

    def deviceInterface(self, win):
        """Return a widget with a UI to put in the device rack"""
        return DAQDevGui(self)

    def taskInterface(self, taskRunner):
        """Return a widget with a UI to put in the task rack"""
        return DAQGenericTaskGui(self, taskRunner)

    def getDAQName(self, channel):
        # return self._DGConfig[channel]['channel'][0]
        with self._DGLock:
            return self._DGConfig[channel]['device']

    def quit(self):
        pass

    def setChanScale(self, ch, scale, update=True, block=True):
        with self._DGLock:
            self._DGConfig[ch]['scale'] = scale
        if update and self.isOutput(ch):  ## only set Holding for output channels
            self.setChanHolding(ch, block=block)

    def setChanOffset(self, ch, offset, update=True, block=True):
        with self._DGLock:
            self._DGConfig[ch]['offset'] = offset
        if update and self.isOutput(ch):  ## only set Holding for output channels
            self.setChanHolding(ch, block=block)

    def getChanScale(self, chan):
        with self._DGLock:
            ## Scale defaults to 1.0
            ## - can be overridden in configuration
            return self._DGConfig[chan].get('scale', 1.0)

    def getChanOffset(self, chan):
        with self._DGLock:
            ## Offset defaults to 0.0
            ## - can be overridden in configuration
            return self._DGConfig[chan].get('offset', 0.0)

    def getChanUnits(self, ch):
        with self._DGLock:
            if 'units' in self._DGConfig[ch]:
                return self._DGConfig[ch]['units']
            else:
                return None

    def isOutput(self, chan):
        with self._DGLock:
            return self._DGConfig[chan]['type'][1] == 'o'

    def listChannels(self):
        with self._DGLock:
            return dict([(ch, self._DGConfig[ch].copy()) for ch in self._DGConfig])


class DAQGenericTask(DeviceTask):
    """A task that records and drives a DAQGeneric device's channels through its DAQ tasks.

    Subclasses add to the final result's info by extending _resultInfo(). A subclass that
    overrides getResult() gets no partial results unless it also overrides partialResult() to
    match.
    """

    # Manager.Task.stopEarly() allowed: getResult() truncates with the DAQ. Subclasses that add
    # result data must opt in by setting it themselves; otherwise __init_subclass__ sets False.
    supportsEarlyStop = True

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if 'supportsEarlyStop' not in cls.__dict__:
            cls.supportsEarlyStop = False

    def __init__(self, dev, cmd, parentTask):
        DeviceTask.__init__(self, dev, cmd, parentTask)
        self.daqTasks = {}
        self.initialState = {}
        self._DAQCmd = cmd
        ## Stores the list of channels that will generate or acquire buffered samples
        self.bufferedChannels = []
        self._resultAcc = None  # the task's ResultAccumulator, once _accumulator() built it

    def getConfigOrder(self):
        """return lists of devices that should be configured (before, after) this device"""
        daqs = set([self.dev.getDAQName(ch) for ch in self._DAQCmd])
        return [], list(daqs)  ## this device should be configured before its DAQs

    def configure(self):
        """Start a run: read the mapping and units, and preset or record channel values."""
        ## Record initial state or set initial value
        ## NOTE:
        ## Subclasses should call this function only _after_ making any changes that will affect the mapping between
        ## physical values and channel voltages.

        prof = Profiler('DAQGenericTask.configure', disabled=True)
        self.mapping = self.dev.getMapping(chans=list(
            self._DAQCmd.keys()))  ## remember the mapping so we can properly translate data after it has been returned
        ## units of every result column, read here because device overrides of getChanUnits() may access hardware
        channels = self.dev.listChannels()
        self._chanUnits = {ch: self.getChanUnits(ch) for ch in self._DAQCmd if ch in channels}

        self.initialState = {}
        self.holdingVals = {}
        for ch in self._DAQCmd:
            # dev = self.dev.dm.getDevice(self.dev._DGConfig[ch]['channel'][0])
            dev = self.dev.dm.getDevice(self.dev.getDAQName(ch))
            prof.mark(f'{ch} get dev')
            if 'preset' in self._DAQCmd[ch]:
                with self.dev._DGLock:
                    daqChan = self.dev._DGConfig[ch]['channel']
                # dev.setChannelValue(self.dev._DGConfig[ch]['channel'][1], self._DAQCmd[ch]['preset'])
                preVal = self.mapping.mapToDaq(ch, self._DAQCmd[ch]['preset'])
                dev.setChannelValue(daqChan, preVal)
                prof.mark(f'{ch} preset')
            elif 'holding' in self._DAQCmd[ch]:
                self.dev.setChanHolding(ch, self._DAQCmd[ch]['holding'])
                prof.mark(f'{ch} set holding')
            if 'recordInit' in self._DAQCmd[ch] and self._DAQCmd[ch]['recordInit']:
                self.initialState[ch] = self.dev.getChannelValue(ch)
                prof.mark(f'{ch} record init')
        for ch in self.dev._DGConfig:
            ## record current holding value for all output channels (even those that were not buffered for this task)
            with self.dev._DGLock:
                chanType = self.dev._DGConfig[ch]['type']
            if chanType in ['ao', 'do']:
                self.holdingVals[ch] = self.dev.getChanHolding(ch)
                prof.mark(f'{ch} record holding')
        prof.finish()

    def createChannels(self, daqTask):
        """Add this device's commanded channels that belong to *daqTask*'s DAQ to it, recording the buffered ones.

        Called once per DAQ task of the run, after configure(); adds to daqTasks and bufferedChannels.
        """
        ## Is this the correct DAQ device for any of my channels?
        ## create needed channels + info
        ## write waveform to command channel if needed

        chans = self.dev.listChannels()
        for ch in chans:
            if ch not in self._DAQCmd:
                continue
            chConf = chans[ch]
            if chConf['device'] != daqTask.devName():
                continue

            ## Input channels are only used if the command has record: True
            if chConf['type'] in ['ai', 'di']:
                # if ('record' not in self._DAQCmd[ch]) or (not self._DAQCmd[ch]['record']):
                if not self._DAQCmd[ch].get('record', False):
                    continue

            ## Output channels are only added if they have a command waveform specified
            elif chConf['type'] in ['ao', 'do']:
                if 'command' not in self._DAQCmd[ch]:
                    continue

            self.bufferedChannels.append(ch)
            # _DAQCmd[ch]['task'] = daqTask  ## ALSO DON't FORGET TO DELETE IT, ASS.
            if chConf['type'] in ['ao', 'do']:
                # scale = self.getChanScale(ch)
                cmdData = self._DAQCmd[ch]['command']
                if cmdData is None:
                    continue
                # cmdData = cmdData * scale

                ## apply scale, offset or inversion for output lines
                cmdData = self.mapping.mapToDaq(ch, cmdData)

                if chConf['type'] == 'do':
                    cmdData = cmdData.astype(np.uint32)
                    cmdData[cmdData <= 0] = 0
                    cmdData[cmdData > 0] = 0xFFFFFFFF

                daqTask.addChannel(chConf['channel'], chConf['type'], **self._DAQCmd[ch].get('lowLevelConf', {}))
                self.daqTasks[ch] = daqTask  ## remember task so we can stop it later on
                daqTask.setWaveform(chConf['channel'], cmdData)
            elif chConf['type'] == 'ai':
                mode = chConf.get('mode', None)
                # if len(chConf['channel']) > 2:
                # mode = chConf['channel'][2]
                daqTask.addChannel(chConf['channel'], chConf['type'], mode=mode,
                                   **self._DAQCmd[ch].get('lowLevelConf', {}))
                self.daqTasks[ch] = daqTask  ## remember task so we can stop it later on
            elif chConf['type'] == 'di':
                daqTask.addChannel(chConf['channel'], chConf['type'], **self._DAQCmd[ch].get('lowLevelConf', {}))
                self.daqTasks[ch] = daqTask  ## remember task so we can stop it later on

    def getChanUnits(self, chan):
        if 'units' in self._DAQCmd[chan]:
            return self._DAQCmd[chan]['units']
        else:
            return self.dev.getChanUnits(chan)

    def start(self):
        ## possibly nothing required here, DAQ will start recording without our help.
        pass

    def isDone(self):
        ## DAQ task handles this for us.
        return True

    def stop(self, abort=False):
        # with self.dev._DGLock:  ##not necessary
        ## Stop DAQ tasks before setting holding level.
        prof = Profiler(disabled=True)
        for ch in self.daqTasks:
            try:
                self.daqTasks[ch].stop(abort=abort)
            except Exception:
                self.dev.logger.exception("Error while stopping DAQ task:")
            prof(f'stop {ch} (abort={abort})')
        for ch in self._DAQCmd:
            if 'holding' in self._DAQCmd[ch]:
                self.dev.setChanHolding(ch, self._DAQCmd[ch]['holding'])
                prof(f'set holding {ch}')
            elif self.dev.isOutput(ch):  ## return all output channels to holding value
                self.dev.setChanHolding(ch)
                prof(f'reset to holding {ch}')

    def getResult(self) -> Optional[MetaArray]:
        """Return the recorded channels as a MetaArray, or None if no channels were buffered.

        Each call returns a new MetaArray over the run's result buffer, with a complete
        ``settlement`` (see ResultAccumulator.getResult).
        """
        return self._accumulator().getResult(self._resultInfo)

    def partialResult(self):
        """Return the recorded channels settled so far as a read-only MetaArray with a ``settlement``.

        Returns None if no channels are buffered, or if the task's class overrides getResult() but
        not partialResult(), as its partial results would not match its final result.
        """
        cls = type(self)
        if cls.getResult is not DAQGenericTask.getResult and cls.partialResult is DAQGenericTask.partialResult:
            return None
        return self._accumulator().partialResult()

    def _accumulator(self):
        """Return the task's ResultAccumulator, building it at the first result call.

        Not built in configure(), which runs before the DAQ tasks are configured (see
        getConfigOrder), nor in start(), which subclasses may override without calling it.
        """
        if self._resultAcc is None:
            self._resultAcc = ResultAccumulator(self._resultColumns())
        return self._resultAcc

    def _resultColumns(self):
        """Return a ResultColumn per buffered channel, in result order.

        Runs once, at the first result call: with partial results on, on the emitter thread while
        the devices run, which is why the units are read in configure() rather than here.
        """
        return [
            ResultColumn(
                name=ch,
                units=self._chanUnits[ch],
                daqTask=self.daqTasks[ch],
                channel=self.dev._DGConfig[ch]['channel'],
                mapping=functools.partial(self.mapping.mapFromDaq, ch),  ## scale/offset/invert
            )
            for ch in self.bufferedChannels
        ]

    def _resultInfo(self, infos):
        """Return the result's metadata (info[-1]), given ResultAccumulator's per-channel DAQ *infos*.

        Runs in getResult(), on whichever thread stops the task, after the devices have stopped;
        overrides should use state recorded in configure() rather than query hardware.
        """
        daqState = OrderedDict()
        for ch in self.dev._DGConfig:
            if ch in infos:
                daqState[ch] = infos[ch]
            else:
                daqState[ch] = {}

            ## record current holding value for all output channels (even those that were not buffered for this task)    
            if self.dev._DGConfig[ch]['type'] in ['ao', 'do']:
                daqState[ch]['holding'] = self.holdingVals[ch]

        ## copy everything but the command arrays and low-level configuration info
        protInfo = {}
        for ch, chCmd in self._DAQCmd.items():
            chInfo = {k: v for k, v in chCmd.items() if k not in ('command', 'lowLevelConf')}
            if 'stimulus' in chInfo:
                chInfo['stimulus'] = savedStimulus(chInfo['stimulus'])
            protInfo[ch] = chInfo

        return {'DAQ': daqState, 'Protocol': protInfo}

    def storeResult(self, dirHandle):
        DeviceTask.storeResult(self, dirHandle)
        for ch in self._DAQCmd:
            if self._DAQCmd[ch].get('recordInit', False):
                # if 'recordInit' in self._DAQCmd[ch] and self._DAQCmd[ch]['recordInit']:
                dirHandle.setInfo({(self.dev.name(), ch): self.initialState[ch]})


class DAQDevGui(Qt.QWidget):
    def __init__(self, dev):
        self.dev = dev
        Qt.QWidget.__init__(self)
        self.layout = Qt.QVBoxLayout()
        self.setLayout(self.layout)
        chans = self.dev.listChannels()
        self.widgets = {}
        # self.uis = {}
        self.defaults = {}
        for ch in chans:
            wid = Qt.QWidget()
            ui = Ui_Form()
            ui.setupUi(wid)
            self.layout.addWidget(wid)
            ui.analogCtrls = [ui.scaleDefaultBtn, ui.scaleSpin, ui.offsetDefaultBtn, ui.offsetSpin, ui.scaleLabel,
                              ui.offsetLabel]
            # ui.channel = ch
            for s in dir(ui):
                i = getattr(ui, s)
                if isinstance(i, Qt.QWidget):
                    i.channel = ch

            self.widgets[ch] = ui
            ui.nameLabel.setText(str(ch))
            ui.channelCombo.addItem("%s (%s)" % (ch, chans[ch]['channel']))

            holding = chans[ch].get('holding', 0)

            if chans[ch]['type'] in ['ao', 'ai']:
                ui.inputRadio.setEnabled(False)
                ui.outputRadio.setEnabled(False)
                ui.invertCheck.hide()
                scale = chans[ch].get('scale', 1)
                units = chans[ch].get('units', 'V')
                offset = chans[ch].get('offset', 0)
                ui.offsetSpin.setOpts(suffix='V', siPrefix=True, dec=True, step=1.0, minStep=1e-4)
                ui.offsetSpin.setValue(offset)
                ui.offsetSpin.sigValueChanged.connect(self.offsetSpinChanged)
                ui.offsetDefaultBtn.setText("Default (%s)" % siFormat(offset, suffix='V'))
                ui.offsetDefaultBtn.clicked.connect(self.offsetDefaultBtnClicked)
                if chans[ch]['type'] == 'ao':
                    ui.outputRadio.setChecked(True)
                    ui.scaleDefaultBtn.setText("Default (%s)" % siFormat(scale, suffix='V/' + units))
                    ui.scaleSpin.setOpts(suffix='V/' + units, siPrefix=True, dec=True, step=1.0, minStep=1e-9)
                    ui.holdingSpin.setOpts(suffix=units, siPrefix=True, step=0.01)
                    ui.holdingSpin.setValue(holding)
                    ui.holdingSpin.sigValueChanged.connect(self.holdingSpinChanged)
                elif chans[ch]['type'] == 'ai':
                    ui.inputRadio.setChecked(True)
                    ui.holdingLabel.hide()
                    ui.holdingSpin.hide()
                    ui.scaleDefaultBtn.setText("Default (%s)" % siFormat(scale, suffix=units + '/V'))
                    # ui.scaleDefaultBtn.clicked.connect(self.scaleDefaultBtnClicked)
                    ui.scaleSpin.setOpts(suffix=units + '/V', siPrefix=True, dec=True)
                ui.scaleSpin.setValue(scale)
                ui.scaleDefaultBtn.clicked.connect(self.scaleDefaultBtnClicked)
                ui.scaleSpin.sigValueChanged.connect(self.scaleSpinChanged)
                self.defaults[ch] = {
                    'scale': scale,
                    'offset': offset}
            elif chans[ch]['type'] in ['do', 'di']:
                for item in ui.analogCtrls:
                    item.hide()
                if chans[ch].get('invert', False):
                    ui.invertCheck.setChecked(True)
                if chans[ch]['type'] == 'do':
                    ui.outputRadio.setChecked(True)
                    ui.holdingSpin.setOpts(bounds=[0, 1], step=1)
                    ui.holdingSpin.setValue(holding)
                    ui.holdingSpin.sigValueChanged.connect(self.holdingSpinChanged)
                elif chans[ch]['type'] == 'di':
                    ui.inputRadio.setChecked(True)
                    ui.holdingLabel.hide()
                    ui.holdingSpin.hide()
                ui.invertCheck.toggled.connect(self.invertToggled)
        # Qt.QObject.connect(self.dev, Qt.SIGNAL('holdingChanged'), self.holdingChanged)
        self.dev.sigHoldingChanged.connect(self.holdingChanged)

    def holdingChanged(self, ch, val):
        self.widgets[ch].holdingSpin.blockSignals(True)
        self.widgets[ch].holdingSpin.setValue(val)
        self.widgets[ch].holdingSpin.blockSignals(False)

    def holdingSpinChanged(self, spin):
        ch = spin.channel
        self.dev.setChanHolding(ch, spin.value(), block=False)

    def scaleSpinChanged(self, spin):
        ch = spin.channel
        self.dev.setChanScale(ch, spin.value(), block=False)

    def offsetSpinChanged(self, spin):
        ch = spin.channel
        self.dev.setChanOffset(ch, spin.value(), block=False)

    def offsetDefaultBtnClicked(self):
        ch = self.sender().channel
        self.widgets[ch].offsetSpin.setValue(self.defaults[ch]['offset'])

    def scaleDefaultBtnClicked(self):
        ch = self.sender().channel
        self.widgets[ch].scaleSpin.setValue(self.defaults[ch]['scale'])

    def invertToggled(self, b):
        ch = self.sender().channel
        if b:
            self.dev.setChanScale(ch, -1, update=False)
            self.dev.setChanOffset(ch, 1)
        else:
            self.dev.setChanScale(ch, 1, update=False)
            self.dev.setChanOffset(ch, 0)
