import time
from contextlib import contextmanager

import numpy as np
from typing import Literal

from acq4.Manager import getManager
from acq4.devices.Device import Device
from acq4.devices.PatchClamp.gui import PatchClampDeviceGui
from acq4.devices.PatchClamp.testpulse import TestPulseThread, clampCommand
from acq4.filetypes.MultiPatchLog import TEST_PULSE_NUMPY_DTYPE
from acq4.util import Qt, ptime
from neuroanalysis.stimuli import SquarePulse
from neuroanalysis.test_pulse import PatchClampTestPulse


class PatchClamp(Device):
    """
    Base class for all patch clamp amplifier devices.

    This class provides common functionality for patch clamp amplifiers including
    test pulse generation, state monitoring, and device interfaces.

    Common configuration options for subclasses:

    * **vcHolding** (float, optional): Default voltage clamp holding potential (V)

    * **icHolding** (float, optional): Default current clamp holding current (A)

    * **testPulse** (dict, optional): Configuration parameters for test pulse generation
    
    Signals
    -------
    sigStateChanged(state)
        Emitted when any state parameters have changed
    sigHoldingChanged(clamp_mode, holding_value)
        Emitted when the holding value for any clamp mode has changed
    sigTestPulseFinished(self, testpulse)
        Emitted when a test pulse measurement is completed
    sigTestPulseEnabled(self, enabled)
        Emitted when test pulse is enabled/disabled
    sigAutoBiasChanged(self, enabled, target)
        Emitted when auto bias settings change
    """

    sigStateChanged = Qt.Signal(object)  # state
    sigHoldingChanged = Qt.Signal(object, object)  # mode, value
    sigTestPulseFinished = Qt.Signal(object, object)  # self, TestPulse
    sigTestPulseEnabled = Qt.Signal(object, object)  # self, enabled
    sigAutoBiasChanged = Qt.Signal(object, object, object)  # self, enabled, target

    def __init__(self, deviceManager, config, name):
        Device.__init__(self, deviceManager, config, name)
        self.testPulseConfig = config.get('testPulse', {})
        self._lastTestPulse = None
        self._testPulseThread = None
        self._initTestPulse(config.get('testPulse', {}))
        self._testPulseHistorySize = 0
        self._testPulseHistory = None
        self._testPulseAnalysisOverrides = {}
        self.resetTestPulseHistory()
        deviceManager.globalHalt.add_abort_callback(self.abort, name=f"{name}.abort")

    def abort(self):
        """Stop anything this amplifier is running; the Panic Lock abort callback.

        Registered in __init__ (see "Panic Lock Spec.md" §5.2). The only work this
        class starts on its own is the test pulse thread, so stopping it is the whole
        job here. Tasks the amplifier merely takes part in are owned by the Manager
        and aborted by *its* callback.

        Mode and holding are deliberately left alone (§5.2). A clamp amplifier is not
        made safer by being switched out from under the cell: dropping the holding
        command to zero is a change in the delivered stimulus, not a reduction of it,
        and §6.1 gives PatchClamp exactly one Allowed operation -- "Stop a running
        task". Do not "helpfully" zero the holding here.

        Called with ``block=False``: the fan-out has no deadline (§5.3), but there is
        also no reason to hold this task open for up to ten seconds waiting on a Qt
        thread that has already been told to stop.
        """
        if self._testPulseThread is not None:
            # Called directly rather than through enableTestPulse(): stopping is the
            # safe direction and must stay reachable however that method is guarded.
            self._testPulseThread.stop(block=False)

    def quit(self):
        self.dm.globalHalt.remove_abort_callback(self.abort)
        Device.quit(self)

    def deviceInterface(self, win):
        return PatchClampDeviceGui(self, win)

    def description(self) -> str:
        return str(type(self))

    def getState(self):
        """Return a dictionary of active state parameters
        """
        raise NotImplementedError()

    def getLastState(self, mode=None):
        """Return the state when last in the given mode"""
        raise NotImplementedError()

    def getParam(self, param):
        """Return the value of a single state parameter
        """
        raise NotImplementedError()

    def setParam(self, param, value):
        """Set the value of a single state parameter
        """
        raise NotImplementedError()

    def getHolding(self, mode=None):
        """Return the holding value for a specific clamp mode.
        
        If no clamp mode is given, then return the holding value for the currently active clamp mode.
        """
        raise NotImplementedError()

    def setHolding(self, mode=None, value=None):
        """Set the holding value for a specific clamp mode.
        """
        raise NotImplementedError()

    def mockTestPulseAnalysis(self, **values):
        self._testPulseAnalysisOverrides.update(values)

    def disableMockTestPulseAnalysis(self):
        self._testPulseAnalysisOverrides = {}

    def testPulsePostProcessing(self, tp: PatchClampTestPulse):
        """Perform extra modifications to the test pulse, e.g. manually override its analysis."""
        if self._testPulseAnalysisOverrides:
            tp.analysis.update(self._testPulseAnalysisOverrides)
        return tp

    def zap(self, duration=1e-3, amplitude=1.0):
        """Apply a brief voltage pulse ("zap") on top of the current holding to help clear or
        rupture the membrane.

        The command waveform is generated at the device's own test-pulse sample rate.

        Parameters
        ----------
        duration : float
            Duration (seconds) of the zap pulse (default 1 ms).
        amplitude : float
            Amplitude (Volts in VC, Amps in IC) of the zap relative to the holding value
            (default 1 V). 1 V is the conventional break-in "zap" amplitude in the patch-clamp
            literature (e.g. Axon instrumentation); some protocols go higher (up to ~5 V) with
            correspondingly briefer pulses. The default assumes VC; an IC zap would need a sane
            current amplitude supplied explicitly.
        """
        sampleRate = self.testPulseConfig.get('sampleRate', 500000)
        mode = self.getMode()
        pad = 1e-3
        total = pad + duration + pad
        numPts = int(total * sampleRate)
        square = SquarePulse(start_time=pad, duration=duration, amplitude=amplitude)
        stimulus, cmdData = clampCommand('zap', mode, self.getHolding(mode), [square], numPts, sampleRate)
        daqName = self.getDAQName("primary")
        cmd = {
            'protocol': {'duration': total},
            daqName: {'rate': sampleRate, 'numPts': numPts, 'downsample': 1},
            self.name(): {'mode': mode, 'command': cmdData, 'stimulus': stimulus},
        }
        task = getManager().createTask(cmd)
        task.reserveDevices(reserver=f"{self.name()}.zap")
        try:
            task.execute()
            while not task.isDone():
                time.sleep(0.01)
        finally:
            task.releaseDevices()

    def autoPipetteOffset(self):
        """Automatically set the pipette offset.
        """
        raise NotImplementedError()

    def autoBridgeBalance(self):
        """Automatically set the bridge balance.
        """
        raise NotImplementedError()

    def autoCapComp(self):
        """Automatically configure capacitance compensation.
        """
        raise NotImplementedError()

    def getMode(self) -> Literal['VC', 'IC', 'I=0']:
        """Get the currently active clamp mode ('IC', 'VC', etc.)
        """
        raise NotImplementedError()

    def setMode(self, mode: Literal['VC', 'IC', 'I=0']):
        """Set the currently active clamp mode ('IC', 'VC', etc.)
        """
        raise NotImplementedError()

    def getDAQName(self, channel):
        """Return the name of the DAQ device that performs digitization for this amplifier channel.
        """
        raise NotImplementedError()

    def commandRange(self, mode: Literal['VC', 'IC']) -> float:
        """Return the largest command magnitude the amplifier can be given in *mode*, in SI units.

        This is the full-scale output of the DA channel that drives the command input, as a command
        (V in VC, A in IC); its DA converter's resolution is relative to it. math.inf means the
        command has no such limit.

        Not implemented in the base class: a clamp whose command limit is unknown must not pass for
        one without a limit.
        """
        raise NotImplementedError()

    def _initTestPulse(self, params):
        self.resetTestPulseHistory()
        self._testPulseThread = TestPulseThread(self, params)
        self._testPulseThread.sigTestPulseAnalyzed.connect(self._testPulseFinished)
        self._testPulseThread.started.connect(self.testPulseEnabledChanged)
        self._testPulseThread.finished.connect(self.testPulseEnabledChanged)

    def _testPulseFinished(self, dev, result: PatchClampTestPulse):
        self._lastTestPulse = result
        if self._testPulseHistory is not None and self._testPulseHistorySize >= self._testPulseHistory.shape[0]:
            newTPH = np.empty(self._testPulseHistory.shape[0] * 2, dtype=self._testPulseHistory.dtype)
            newTPH[:self._testPulseHistory.shape[0]] = self._testPulseHistory
            self._testPulseHistory = newTPH
        analysis = result.analysis
        self._testPulseHistory[self._testPulseHistorySize]['event_time'] = result.recording.start_time
        for k in analysis:
            val = analysis[k]
            if val is None:
                val = np.nan
            self._testPulseHistory[self._testPulseHistorySize][k] = val
        self._testPulseHistorySize += 1

        self.sigTestPulseFinished.emit(self, result)

    def testPulseHistory(self):
        return self._testPulseHistory[:self._testPulseHistorySize].copy()

    def resetTestPulseHistory(self):
        self._lastTestPulse = None
        self._testPulseHistory = np.empty(1000, dtype=TEST_PULSE_NUMPY_DTYPE)

        self._testPulseHistorySize = 0

    def enableTestPulse(self, enable=True, block=False):
        if enable:
            self._testPulseThread.start()
        elif self._testPulseThread is not None:
            self._testPulseThread.stop(block=block)

    def testPulseEnabled(self):
        return self._testPulseThread.isRunning()

    @contextmanager
    def testPulsePaused(self):
        """Keep the test pulse idle for the duration of the block; nests.

        Entering blocks until a pulse already running has finished with the devices, so no test
        pulse uses them inside the block (TestPulseThread.pause()). The test pulse stays enabled,
        and resumes when the block exits.
        """
        self._testPulseThread.pause()
        try:
            yield
        finally:
            self._testPulseThread.resume()

    def switchToZeroCurrent(self) -> float:
        """Switch from IC to I=0 as fast as the device allows; return ptime.time() when it took effect.

        Raises ValueError unless the current mode is IC.
        """
        if self.getMode() != 'IC':
            raise ValueError(f"{self.name()}: switchToZeroCurrent requires IC mode, not {self.getMode()}")
        self.setMode('I=0')
        return ptime.time()

    def testPulseEnabledChanged(self):
        self.sigTestPulseEnabled.emit(self, self.testPulseEnabled())

    def setTestPulseParameters(self, **params):
        self._testPulseThread.setParameters(**params)

    def getTestPulseParameter(self, name):
        """Return test pulse parameter *name* (SI units, e.g. 'vcPulseDuration'); KeyError if unknown."""
        return self._testPulseThread.getParameter(name)

    def lastTestPulse(self):
        return self._lastTestPulse

    def enableAutoBias(self, enable=True):
        self.setTestPulseParameters(autoBiasEnabled=enable)
        self.sigAutoBiasChanged.emit(self, enable, self.autoBiasTarget())

    def autoBiasEnabled(self):
        return self._testPulseThread.getParameter('autoBiasEnabled')

    def setAutoBiasTarget(self, v):
        self.setTestPulseParameters(autoBiasTarget=v)
        enabled = self.autoBiasEnabled()
        self.sigAutoBiasChanged.emit(self, enabled, v)

    def autoBiasTarget(self):
        return self._testPulseThread.getParameter('autoBiasTarget')
