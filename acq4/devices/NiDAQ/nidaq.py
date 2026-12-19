import acq4.util.Mutex as Mutex
from acq4.devices.Device import Device, DeviceTask
from acq4.devices.NiDAQ.accumulator import DaqChannelAccumulator, binSize, checkCommand
from acq4.devices.NiDAQ.taskGUI import NiDAQTask


class NiDAQ(Device):
    """
    National Instruments DAQ device for multi-channel analog/digital I/O operations.
    
    Provides buffered and unbuffered analog/digital input/output with hardware timing,
    triggering, and synchronized multi-channel data acquisition.
    
    Configuration options:
    
    * **mock** (bool, optional): If True, use mock DAQ instead of real hardware. Default: False
    
    * **device** (str, optional): Specific DAQ device name to use (e.g., 'Dev1'). If not specified,
      uses any available device. This allows multiple NiDAQ devices to be used simultaneously by 
      different users (as long as the underlying hardware supports this).
    
    * **defaultAIMode** (str, optional): Default input mode for analog input channels
        - 'rse': Referenced single-ended (default)
        - 'nrse': Non-referenced single-ended  
        - 'diff': Differential
    
    * **defaultAIRange** (list, optional): Default voltage range for analog inputs as [min, max].
      Default: [-10, 10]
    
    * **defaultAORange** (list, optional): Default voltage range for analog outputs as [min, max].
      Default: [-10, 10]
    
    Example configuration::
    
        DAQ:
            driver: 'NiDAQ'
            device: 'Dev1'
            defaultAIMode: 'NRSE'
            defaultAIRange: [-10, 10]
            defaultAORange: [-10, 10]
    
        # Other devices reference DAQ channels using standard syntax:
        SomeDevice:
            driver: 'DAQGeneric'
            channels:
                inputChan:
                    device: 'DAQ'
                    channel: '/Dev1/ai0'
                    type: 'ai'
                outputChan:
                    device: 'DAQ'
                    channel: '/Dev1/ao0'
                    type: 'ao'
    """

    def __init__(self, dm, config, name):
        Device.__init__(self, dm, config, name)
        self.exclusiveDevice = config.get('device', None)
        self._defaultAIRange = config.get('defaultAIRange', [-10, 10])
        self._defaultAORange = config.get('defaultAORange', [-10, 10])

        ## make local copy of device handle
        if config is not None and config.get('mock', False):
            from acq4.drivers.nidaq.mock import NIDAQ
        else:
            from acq4.drivers.nidaq.nidaq import NIDAQ
        self.n = NIDAQ
        self.logger.info(f"Created NiDAQ handle, devices are {self.n.listDevices()!r}")
        self.delayedSet = Mutex.threadsafe({})

    def createTask(self, cmd, parentTask):
        return Task(self, cmd, parentTask)

    def analogRange(self, chanType):
        """Return the (min, max) voltage range, in V, of this device's analog channels of *chanType*.

        This is the configured defaultAIRange ('ai') or defaultAORange ('ao'). Every analog channel
        uses it, except a channel that a task adds with its own vRange (Task.addChannel, e.g. from
        a DAQGeneric channel command's 'lowLevelConf').

        Raises
        ------
        ValueError
            If *chanType* is not 'ai' or 'ao'.
        """
        if chanType == 'ai':
            return tuple(self._defaultAIRange)
        if chanType == 'ao':
            return tuple(self._defaultAORange)
        raise ValueError(f"{self.name()}: no analog range for channel type {chanType!r}")

    def setChannelValue(self, chan, value, block=False, delaySetIfBusy=False, ignoreLock=False):
        """Set a channel on this DAQ. 
        Arguments:
            block: bool. If True, wait until the device is available. 
                   If False, return immediately if the device is not available.
            delaySetIfBusy: If True and the hardware is currently reserved, then
                            schedule the set to occur immediately when the hardware becomes available again.
            ignoreLock: attempt to set the channel value even if the device is reserved.
        Returns True if the channel was set, False otherwise.
        """
        if ignoreLock:
            res = True
        else:
            res = self.reserve(block=block, reserver=f"{self.name()}.setChannelValue")

        self.verifyChannelBelongs(chan)

        if not block and not res:
            if delaySetIfBusy:
                self.delayedSet[chan] = value
            return False

        try:
            if 'ao' in chan:
                self.n.writeAnalogSample(chan, value, vRange=self.analogRange('ao'))
            else:
                if value is True or value == 1:
                    value = 0xFFFFFFFF
                else:
                    value = 0
                self.n.writeDigitalSample(chan, value)
        except:
            self.logger.error(
                f"Error while setting channel {chan} to {value!r} "
                f"(range {self.analogRange('ao')}, block={block}, ignoreLock={ignoreLock})"
            )
            raise
        finally:
            if not ignoreLock:
                self.release()
        return True

    def verifyChannelBelongs(self, chan):
        if self.exclusiveDevice is not None and not chan.startswith(f"/{self.exclusiveDevice}/"):
            raise ValueError(f"Channel {chan} does not belong to device {self.exclusiveDevice}")

    def release(self):
        ## take care of any channel-value-set requests that arrived while the device was locked
        try:
            self.delayedSet.lock()
            for chan, val in self.delayedSet.items():
                try:
                    self.setChannelValue(chan, val, ignoreLock=True)
                except Exception:
                    self.logger.exception("Error resetting channel value:")
            self.delayedSet.clear()
        finally:
            self.delayedSet.unlock()
        return Device.release(self)

    def getChannelValue(self, chan, mode=None, block=True):
        if mode is None:
            mode = self.config.get('defaultAIMode', None)

        self.verifyChannelBelongs(chan)
        res = self.reserve(block=block, reserver=f"{self.name()}.getChannelValue")
        if not res:  ## False means non-blocking lock attempt failed.
            return False
        try:
            if 'ai' in chan:
                val = self.n.readAnalogSample(chan, mode=mode, vRange=self.analogRange('ai'))
            else:
                val = self.n.readDigitalSample(chan)
                if val <= 0:
                    val = 0
                else:
                    val = 1
        except:
            print(f"Error while getting channel value {chan}:")
            raise
        finally:
            self.release()
        return val

    def taskInterface(self, taskRunner):
        return NiDAQTask(self, taskRunner)

    # def listTriggerPorts(self):
    # p = self.n.listDILines()
    # return [x for x in p if 'PFI' in x]

class Task(DeviceTask):
    """An NI-DAQ device task, running one SuperTask.

    channelLayout(), readAvailable(), settledData() and getData() implement
    acq4.devices.daq_result.DaqTask, which documents their contract; their docstrings here say
    only what is specific to NI-DAQ.
    """

    supportsEarlyStop = True  # see Manager.Task.stopEarly()

    def __init__(self, dev, cmd, parentTask):
        checkCommand(cmd)
        DeviceTask.__init__(self, dev, cmd, parentTask)
        self.cmd = cmd

        ## Create supertask from nidaq driver
        self.st = self.dev.n.createSuperTask()

        self._accumulators = {}  # absolute channel name -> DaqChannelAccumulator, per addChannel()

    def getChanSampleRate(self, ch):
        """Return the sample rate that will be used for ch"""

        return self.cmd['rate']  ## currently, all channels use the same rate

    def configure(self):
        """Have the parent task's devices add their channels (each gets a new accumulator), and configure clock and trigger.

        Output channels are settled here, from their waveforms.
        """
        # defaultAIMode = self.dev.config.get('defaultAIMode', None)

        ## Request to all devices that they create the channels they use on this task
        tasks = self.parentTask().tasks
        for dName in tasks:
            if hasattr(tasks[dName], 'createChannels'):
                tasks[dName].createChannels(self)

        ## If no devices requested buffered operations, then do not configure clock.
        ## This might eventually cause some triggering issues..
        if not self.st.hasTasks():
            return

        ## Determine the sample clock source, configure tasks
        self.st.configureClocks(rate=self.cmd['rate'], nPts=self.cmd['numPts'])

        ## Determine how the task will be triggered
        if 'triggerChan' in self.cmd:
            self.st.setTrigger(self.cmd['triggerChan'])
        elif 'triggerDevice' in self.cmd:
            tDevName = self.cmd['triggerDevice']
            tDev = self.dev.dm.getDevice(tDevName)
            triggerChan = tDev.getTriggerChannels(self.dev.name())['input']
            assert triggerChan is not None, f"Task requests for {tDevName} to trigger {self.dev.name()}, but no trigger channel is configured between these devices."
            self.st.setTrigger(triggerChan)

        for acc in self._accumulators.values():
            if not acc.isInput:  # outputs are settled before the run starts
                acc.setOutputWaveform(self.st.outputChannelData(acc.channel))

    def channelLayout(self, channel):
        """Return *channel*'s layout (DaqTask.channelLayout), from its accumulator."""
        return self._accumulators[self.st.absChanName(channel)].layout()

    def readAvailable(self):
        """Read new samples (DaqTask.readAvailable) via SuperTask.readAvailable(); settle input channels."""
        nRead = self.st.readAvailable()
        if nRead == 0:
            return
        for acc in self._accumulators.values():
            if acc.isInput:
                acc.update(self.st.rawChannelData(acc.channel), nRead)

    def settledData(self, channel):
        """Return a view of *channel*'s settled values (DaqTask.settledData).

        Output channels are settled after configure(); input channels by readAvailable() and
        getData().
        """
        acc = self._accumulators[self.st.absChanName(channel)]
        return acc.output[: acc.nSettled]

    def getStartOrder(self):
        before = []
        after = []
        if 'triggerDevice' in self.cmd:
            after.append(self.cmd['triggerDevice'])
        return before, after

    def addChannel(self, channel, type, mode=None, **kwargs):
        """Add *channel* of *type* ('ai', 'ao', 'di', 'do') to the task, with this device's default mode and range.

        Also creates the channel's accumulator for this run, which getData() and settledData() read.
        """
        ## set default channel mode before adding
        if type == 'ai' and mode is None:
            mode = self.dev.config.get('defaultAIMode', None)
        if type in ('ai', 'ao') and 'vRange' not in kwargs:
            kwargs['vRange'] = self.dev.analogRange(type)

        self.st.addChannel(channel, type, mode, **kwargs)
        chan = self.st.absChanName(channel)
        self._accumulators[chan] = DaqChannelAccumulator(chan, type, self.cmd)

    def setWaveform(self, *args, **kwargs):
        return self.st.setWaveform(*args, **kwargs)

    def start(self):
        if self.st.hasTasks():
            self.st.start()

    def isDone(self):
        if self.st.hasTasks():
            return self.st.isDone()
        else:
            return True

    def stop(self, wait=False, abort=False):
        if self.st.hasTasks():
            self.st.stop(wait=wait, abort=abort)

    def stopEarly(self):
        """End the record now, keeping the samples acquired so far (DeviceTask.stopEarly).

        Returns SuperTask.stopEarly()'s ``{'numPtsAcquired': n, 'stopTime': t}``, n a multiple of
        the downsampling factor, or None if the record had already finished or there is none.
        getData() then returns every channel cut to n samples before downsampling, with info
        'stoppedEarly', 'numPtsRequested', 'numPtsAcquired' and 'stopTime'.
        """
        if not self.st.hasTasks():
            return None
        return self.st.stopEarly(multiple=binSize(self.cmd))

    def getResult(self):
        ## Results should be collected by individual devices using getData
        return None

    def storeResult(self, dirHandle):
        pass

    def getData(self, channel):
        """Return *channel*'s data (DaqTask.getData); 'info' holds 'rate', 'numPts', ...

        Values already settled are returned unchanged.
        """
        res = self.st.getResult(channel)
        return self._accumulators[self.st.absChanName(channel)].settleAndFill(res)

    def devName(self):
        return self.dev.name()
