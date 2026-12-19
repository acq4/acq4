import queue
import time
from threading import Condition, Thread
from typing import Literal

import numpy as np
from MetaArray import MetaArray
from acq4.analysis.dataModels.PatchEPhys import getBridgeBalanceCompensation

from acq4.Manager import getManager, Task
from acq4.util import Qt, ptime
from acq4.util.Thread import Thread as QtThread
from acq4.util.functions import downsample
from neuroanalysis.data import TSeries, PatchClampRecording
from neuroanalysis.data.loaders.acq4_stimulus import prepend_holding
from neuroanalysis.stimuli import SquarePulse, Stimulus
from neuroanalysis.test_pulse import PatchClampTestPulse


def clampCommand(description, mode, holding, items, nPts, sampleRate):
    """Return ``(stimulus, command)`` for a PatchClamp command made of *items* on top of *holding*.

    *stimulus* is the root Stimulus recorded with the command (the holding Offset, if nonzero, then
    *items*, in mode *mode*'s command units); *command* is that stimulus evaluated at *sampleRate* over
    *nPts* samples, so the recorded stimulus is the delivered command by construction.
    """
    stimulus = Stimulus(description=description, units='V' if mode == 'VC' else 'A', items=items)
    prepend_holding(stimulus, holding)
    command = stimulus.eval(n_pts=nPts, t0=0, sample_rate=sampleRate).data
    return stimulus, command


class TestPulseThread(QtThread):
    """Background thread that runs periodic test pulses on a single patch clamp channel.
    """

    sigTestPulseAnalyzed = Qt.Signal(object, object)  # device, result

    class StopRequested(Exception):
        pass

    def __init__(self, dev: 'PatchClamp', params):
        super().__init__(name=f"TestPulseThread({dev.name()})")
        self._clampDev = dev
        self._stop = False
        # pause()/resume() nesting count, and whether runOnce() is running a pulse (between its
        # abort check after reserving the devices and the end of its device use); both guarded by
        # _pauseCond, which is notified when either changes and on stop()
        self._pauseCond = Condition()
        self._pauseCount = 0
        self._pulseRunning = False
        self._params = {
            'postProcessing': dev.testPulsePostProcessing,
            'clampMode': None,
            'interval': None,
            'autoBiasEnabled': True,
            'autoBiasTarget': -70e-3,  # if None, use VC holding
            'autoBiasFollowRate': 0.5,
            'autoBiasMaxCurrent': 2e-9,  # bias current is limited to +/- this value
            'autoBiasMinResistance': 50e6,  # skip bias updates when the measured resistance is lower than this
            'autoBiasVCCarryover': 1.0,
            'sampleRate': 500000,
            'downsample': 20,
            'vcPreDuration': 5e-3,
            'vcPulseDuration': 10e-3,
            'vcPostDuration': 5e-3,
            'vcAmplitude': -10e-3,
            'vcAverage': 4,
            'icPreDuration': 10e-3,
            'icPulseDuration': 80e-3,
            'icPostDuration': 80e-3,
            'icAmplitude': -10e-12,
            'icAverage': 4,
            '_index': 0,
        }
        self._params.update(self._clampDev.testPulseConfig)
        self._lastTask = None

        self._daqName = self._clampDev.getDAQName("primary")
        self._clampName = self._clampDev.name()
        self._manager = getManager()
        self._testPulsesToProcess = queue.Queue()
        self._processingThread = Thread(name=f"TestPulseProcessing({dev.name()})", target=self._processTestPulses)

        self.setParameters(**params)

    def paramsForMode(self, mode: Literal['VC', 'IC', 'I=0']):
        taskParams = self._params.copy()
        taskParams['clampMode'] = mode
        if mode == 'I=0':
            test = 'ic'
        else:
            test = mode.lower()
        # select parameters to use based on clamp mode
        for k in self._params:
            # rename like icPulseDuration => pulseDuration
            if k[:2] == test:
                taskParams[k[2].lower() + k[3:]] = taskParams[k]
            # remove all ic__ and vc__ params
            if k[:2] in ('ic', 'vc'):
                taskParams.pop(k)
        return taskParams

    def setParameters(self, **kwds):
        newParams = self._params.copy()
        for k, v in kwds.items():
            if k not in self._params:
                raise KeyError(f"Unknown parameter {k}")
            newParams[k] = v
        newParams['_index'] += 1
        self._params = newParams

    def getParameter(self, param):
        return self._params[param]

    def start(self, **kwargs):
        self._stop = False
        if not self._processingThread.is_alive():
            self._processingThread.start()
        super().start(**kwargs)

    def pause(self):
        """Hold the thread idle until a matching resume(); calls nest.

        Blocks until a pulse already running has finished with the devices (including its auto
        bias update), so no pulse uses them once this returns. A pulse still waiting for its
        device reservation does not run: it gives the devices up unused (see runOnce()).
        """
        with self._pauseCond:
            self._pauseCount += 1
            while self._pulseRunning:
                self._pauseCond.wait()

    def resume(self):
        """Undo one pause(); raises RuntimeError if not paused."""
        with self._pauseCond:
            if self._pauseCount == 0:
                raise RuntimeError("Test pulse thread is not paused")
            self._pauseCount -= 1
            self._pauseCond.notify_all()

    def isPaused(self):
        return self._pauseCount > 0

    def stop(self, block=False):
        with self._pauseCond:
            self._stop = True
            self._pauseCond.notify_all()
        if self._processingThread.is_alive():
            self._testPulsesToProcess.put(None)
            self._processingThread.join()
            self._processingThread = Thread(name=f"TestPulseProcessing({self._clampDev.name()})", target=self._processTestPulses)
        if block and not self.wait(10000):
            raise RuntimeError("Timed out waiting for test pulse thread exit.")

    def run(self):
        while True:
            try:
                with self._pauseCond:
                    while self._pauseCount > 0 and not self._stop:
                        self._pauseCond.wait()
                self.checkStop()
                start = ptime.time()
                self.runOnce(checkStop=True)

                interval = self._params['interval']
                if interval is None:
                    # start again immediately
                    continue

                # otherwise, wait until interval is over
                while True:
                    nextRun = start + self._params['interval']
                    now = ptime.time()
                    if now >= nextRun:
                        break
                    time.sleep(min(0.03, nextRun-now))
                    self.checkStop()
            except self.StopRequested:
                break
            except Exception as e:
                self._clampDev.logger.warning(
                    "Error in test pulse thread (will try again)", exc_info=e
                )
                time.sleep(2.0)

    def runOnce(self, checkStop=False):
        currentMode = self._clampDev.getMode()
        params = self._params
        runMode = currentMode if params['clampMode'] is None else params['clampMode']

        # Can't reuse tasks yet; remove this when we can.
        self._lastTask = None

        if self._lastTask is None or self._lastTask._paramIndex != params['_index'] or self._lastTask._clampMode != runMode:
            taskParams = self.paramsForMode(runMode)
            task = self.createTask(taskParams)
            task._paramIndex = params['_index']
            task._clampMode = runMode
            self._lastTask = task
            self._lastTaskParams = taskParams
        else:
            task = self._lastTask

        try:
            task.reserveDevices(reserver="TestPulse")
            try:
                # Abort if the clamp mode changed, or a pause() began, while we waited for the
                # reservation (a pause() caller may hold it). The pause check and setting
                # _pulseRunning are atomic with pause(): either pause() sees this pulse running and
                # waits for it, or this pulse sees the pause and gives the devices up unused.
                if self._clampDev.getMode() != currentMode:
                    return
                with self._pauseCond:
                    if self._pauseCount > 0:
                        return
                    self._pulseRunning = True

                task.execute()

                while not task.isDone():
                    if checkStop:
                        self.checkStop()
                    time.sleep(0.01)

                tp = None
                if params['autoBiasEnabled']:
                    # update bias before unlocking
                    tp = self._makeTpResult(task)
                    self.updateAutoBias(tp)
            finally:
                task.releaseDevices()

            if tp is None:
                # no auto bias, release before doing analysis
                tp = self._makeTpResult(task)
        finally:
            with self._pauseCond:
                if self._pulseRunning:
                    self._pulseRunning = False
                    self._pauseCond.notify_all()

        self._testPulsesToProcess.put(tp)

    def _processTestPulses(self):
        while True:
            tp = self._testPulsesToProcess.get()
            if tp is None:
                break
            try:
                tp.analysis  # force calculation now, while we're in the bg thread
            except:
                self._clampDev.logger.exception("Error calculating test pulse analysis")
            if self._params['postProcessing'] is not None:
                try:
                    tp = self._params['postProcessing'](tp)
                except:
                    self._clampDev.logger.exception("Error in test pulse post-processing")
            self.sigTestPulseAnalyzed.emit(self._clampDev, tp)

    def _makeTpResult(self, task: Task) -> PatchClampTestPulse:
        mode = task.command[self._clampName]['mode']
        params = self.paramsForMode(mode)
        all_channels = task.getResult()
        result: MetaArray = all_channels[self._clampName]
        if result is None:
            raise ValueError("No data returned from test pulse task")
        start_time = result._info[2]['DAQ']['primary']['startTime']
        pri = result['Channel': 'primary'].asarray()
        pulse_len = len(pri) // params['average']

        times = result.xvals('Time')  # starts at 0
        times = times[:pulse_len]

        pri = pri[:pulse_len * params['average']]
        pri = pri.reshape((params['average'], pulse_len)).mean(axis=0)
        pri = TSeries(
            channel_id='primary',
            data=pri,
            time_values=times,
            units='A' if mode == 'VC' else 'V',
            start_time=start_time,
        )

        cmd = task.command[self._clampName]['command']
        cmd = downsample(cmd[:pulse_len * params['downsample']], params['downsample'])
        holding = cmd[0]
        if mode == 'VC':
            extra_kwds = {
                'holding_potential': holding,
            }
        else:
            extra_kwds = {
                'holding_current': holding,
                'bridge_balance': getBridgeBalanceCompensation(result),
            }
        cmd -= holding  # neuroanalysis will double-count the baseline otherwise
        cmd = TSeries(
            channel_id='command',
            data=cmd,
            time_values=times,
            units='V' if mode == 'VC' else 'A',
            start_time=start_time,
        )

        rec = PatchClampRecording(
            channels={'primary': pri, 'command': cmd},
            clamp_mode=mode.lower(),
            device_type='patch clamp amplifier',
            device_id=self._clampName,
            start_time=start_time,
            **extra_kwds,
        )
        pri.recording = rec
        cmd.recording = rec

        tp = PatchClampTestPulse(rec, stimulus=task.testPulseSquare)
        if self._params['postProcessing'] is not None:
            tp = self._params['postProcessing'](tp)
        return tp

    def createTask(self, params: dict) -> Task:
        duration = params['preDuration'] + params['pulseDuration'] + params['postDuration']
        numPts = int(float(duration * params['sampleRate']) * params['downsample']) // params['downsample']
        params['numPts'] = numPts  # send this back for analysis
        mode = params['clampMode']

        square = SquarePulse(
            start_time=params['preDuration'],
            duration=params['pulseDuration'],
            amplitude=params['amplitude'],
        )
        # one pulse per averaged repeat, each starting a numPts-long chunk after the last
        chunk = numPts / params['sampleRate']
        pulses = [
            SquarePulse(
                start_time=params['preDuration'] + i * chunk,
                duration=params['pulseDuration'],
                amplitude=params['amplitude'],
            )
            for i in range(params['average'])
        ]
        stimulus, cmdData = clampCommand(
            'test pulse', mode, self._clampDev.getHolding(mode), pulses,
            numPts * params['average'], params['sampleRate'],
        )

        cmd = {
            'protocol': {'duration': duration * params['average']},
            self._daqName: {
                'rate': params['sampleRate'],
                'numPts': numPts * params['average'],
                'downsample': params['downsample'],
            },
            self._clampName: {
                'mode': mode,
                'command': cmdData,
                'stimulus': stimulus,
                'recordState': ['BridgeBalResist', 'BridgeBalEnable'],
            },
        }

        task = self._manager.createTask(cmd)
        task.testPulseSquare = square  # the bare single pulse PatchClampTestPulse expects; not recorded
        return task

    def checkStop(self):
        if self._stop:
            raise self.StopRequested()

    def updateAutoBias(self, tp: PatchClampTestPulse):
        analysis = tp.analysis
        mode = tp.recording.clamp_mode
        rss = analysis['steady_state_resistance']
        # also rejects NaN and negative resistances from failed fits
        if not rss >= self._params['autoBiasMinResistance']:
            return
        maxI = self._params['autoBiasMaxCurrent']

        if mode.upper() == 'VC':
            # set ic holding from baseline current, multiplied by some factor for a little more added safety.
            newHolding = analysis['baseline_current'] * self._params['autoBiasVCCarryover']
            self._clampDev.setHolding('IC', np.clip(newHolding, -maxI, maxI))
        else:
            target = self._params['autoBiasTarget']
            if target is None:
                target = self._clampDev.getHolding("VC")

            rm = min(rss, 10e9)
            vm = analysis['baseline_potential']

            dv = target - vm
            di = dv / rm

            holding = self._clampDev.getHolding(mode)
            newHolding = holding + di * self._params['autoBiasFollowRate']
            newHolding = np.clip(newHolding, -maxI, maxI)

            self._clampDev.setHolding(mode, newHolding)
