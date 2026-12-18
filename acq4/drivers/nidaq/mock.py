import numpy as np
import time

from . import SuperTask
from .base import DAQReadTimeout, checkReadIntoBuffer

# s; input samples become readable this long after they are acquired, like a device's transfer
# latency. It is the margin that mockFuncs depending on events (e.g. camera frames) rely on: an
# event logged later than READ_LATENCY after its time can be missed by the read covering it.
READ_LATENCY = 0.02


class MockNIDAQ:
    def __init__(self):
        # self.data = mockdata.getMockData('cell')
        # self.data = hstack([self.data, self.data])
        # self.loopTime = 20.
        # self.dataPtr = 0.0
        self.clocks = {}
        self.devs = {
            'Dev1': {
                'aiChans': {'/Dev1/ai0': 0, '/Dev1/ai1': 0, '/Dev1/ai2': 0, '/Dev1/ai3': 0},
                'aoChans': {'/Dev1/ao0': 0, '/Dev1/ao1': 0, '/Dev1/ao2': 0, '/Dev1/ao3': 0},
                'ports': {'/Dev1/port0': 0},
                'lines': {
                    '/Dev1/port0/line0': 0,
                    '/Dev1/port0/line1': 0,
                    '/Dev1/port0/line2': 0,
                    '/Dev1/port0/line3': 0,
                },
            }
        }
        self.sampleRate = 20000
        self.Val_Cfg_Default = -1
        self.Val_ChanForAllLines = 1
        self.Val_ChanPerLine = 0
        self.Val_Diff = 10106
        self.Val_FiniteSamps = 10178
        self.Val_NRSE = 10078
        self.Val_RSE = 10083
        self.Val_Rising = 10280
        self.Val_Task_Unreserve = 5
        self.Val_Volts = 10348

    def listAIChannels(self, dev):
        return list(self.devs[dev]['aiChans'].keys())

    def listAOChannels(self, dev):
        return list(self.devs[dev]['aoChans'].keys())

    def listDILines(self, dev):
        return list(self.devs[dev]['lines'].keys())

    def listDIPorts(self, dev):
        return list(self.devs[dev]['ports'].keys())

    def listDOLines(self, dev):
        return list(self.devs[dev]['lines'].keys())

    def listDOPorts(self, dev):
        return list(self.devs[dev]['ports'].keys())

    def listDevices(self):
        return list(self.devs.keys())

    def createSuperTask(self):
        return SuperTask.SuperTask(self)

    def start(self):
        self.dataPtr = time.time()

    def read(self, size):
        # dataLen = size / self.sampleRate
        # dataEnd = self.dataPtr + dataLen
        # now = time.time()
        # if dataEnd > now:
        #     time.sleep(dataEnd-now)
        # start = int((self.dataPtr % self.loopTime) * self.sampleRate)
        # stop = int(start + size)
        # self.dataPtr = dataEnd
        # print "read", start, stop
        # print "DAQ Returning %d:%d at %f" % (start, stop, time.time())
        # return (self.data[:, start:stop], size)
        return np.zeros(size)

    def GetReadAvailSampPerChan(self):
        return self.sampleRate * (time.time() - self.dataPtr)

    def GetDevAOMaxRate(self, dev):
        return self.sampleRate

    def createTask(self):
        return Task(self)

    def interpretMode(self, mode):
        modes = {
            'rse': self.Val_RSE,
            'nrse': self.Val_NRSE,
            'diff': self.Val_Diff,
            'chanperline': self.Val_ChanPerLine,
            'chanforalllines': self.Val_ChanForAllLines
        }
        if isinstance(mode, str):
            mode = mode.lower()
            mode = modes.get(mode, None)
        return mode

    def interpretChannel(self, chan):
        parts = chan.lstrip('/').split('/')
        dev = parts.pop(0)
        if len(parts) == 1 and parts[0].startswith('line'):
            # normalize "/Dev1/line0' => ('Dev1', 'port0/line0')
            chan = 'port0/' + parts[0]
        else:
            chan = '/'.join(parts)
        return dev, chan

    def writeAnalogSample(self, chan, value, vRange=(-10., 10.), timeout=10.0):
        """Set the value of an AO or DO port"""
        t = self.createTask()
        t.CreateAOVoltageChan(chan, "", vRange[0], vRange[1], self.Val_Volts, None)
        # t.WriteAnalogScalarF64(True, timeout, value, None)

    def readAnalogSample(self, chan, mode=None, vRange=(-10., 10.), timeout=10.0):
        """Get the value of an AI port"""
        if mode is None:
            mode = self.Val_Cfg_Default
        else:
            mode = self.interpretMode(mode)
        t = self.createTask()
        t.CreateAIVoltageChan(chan, "", mode, vRange[0], vRange[1], self.Val_Volts, None)
        # val = ctypes.c_double(0.)
        # t.ReadAnalogScalarF64(timeout, byref(val), None)
        # return val.value
        return 0.0

    def writeDigitalSample(self, chan, value, timeout=10.):
        """Set the value of an AO or DO port"""
        dev, chan = self.interpretChannel(chan)
        chan = '/%s/%s' % (dev, chan)
        self.devs[dev]['lines'][chan] = value
        # t = self.createTask()
        # t.CreateDOChan(chan, "", self.Val_ChanForAllLines)
        # t.WriteDigitalScalarU32(True, timeout, value, None)

    def readDigitalSample(self, chan, timeout=10.0):
        """Get the value of an AI port"""
        dev, chan = self.interpretChannel(chan)
        chan = '/%s/%s' % (dev, chan)
        return self.devs[dev]['lines'][chan]
        # t = self.createTask()
        # t.CreateDIChan(chan, "", self.Val_ChanForAllLines)
        # val = ctypes.c_ulong(0)
        # t.ReadDigitalScalarU32(timeout, byref(val), None)
        # return val.value

    def startClock(self, clock, duration):
        self.clocks[clock] = (time.time(), duration, None)  # (start, duration, halt time or None)

    def stopClock(self, clock):
        """Halt *clock* now, as DAQmxStopTask does; no-op if it is unknown or already finished."""
        if clock not in self.clocks:
            return
        now = time.time()
        start, dur, halted = self.clocks[clock]
        if halted is None and now < start + dur:
            self.clocks[clock] = (start, dur, now)

    def checkClock(self, clock):
        """Return True if *clock* has finished or been halted; False if running or not started."""
        if clock not in self.clocks:
            return False
        start, dur, halted = self.clocks[clock]
        return halted is not None or time.time() >= start + dur


class Task:
    def __init__(self, nd):
        self.nd = nd
        self.chans = []  # one channel per Create*Chan call
        self.chOpts = []
        self.clock = None
        self.nativeClock = None
        self.data = None
        self.mode = None

    # def __getattr__(self, attr):
    #     return lambda *args: self

    def CreateAIVoltageChan(self, *args, **kargs):
        self.chans.append(args[0])
        self.chOpts.append(kargs)
        self.mode = 'ai'

    def CreateAOVoltageChan(self, *args, **kargs):
        self.chans.append(args[0])
        self.chOpts.append(kargs)
        self.mode = 'ao'

    def CreateDIChan(self, *args, **kargs):
        self.chans.append(args[0])
        self.chOpts.append(kargs)
        self.mode = 'di'

    def CreateDOChan(self, *args, **kargs):
        self.chans.append(args[0])
        self.chOpts.append(kargs)
        self.mode = 'do'

    def CfgSampClkTiming(self, clock, rate, b, c, nPts):
        if 'ai' in self.chans[0]:
            self.nativeClock = self.device() + '/ai/SampleClock'
        elif 'ao' in self.chans[0]:
            self.nativeClock = self.device() + '/ao/SampleClock'

        if clock == '':
            clock = None
        self.clock = clock
        self.rate = rate
        self.nPts = nPts
        # print self.chans, self.clock

    def GetSampClkMaxRate(self):
        return 2e6

    def device(self):
        return '/' + self.chans[0].split('/')[1]

    def write(self, data):
        self.data = data

        # Send data off to callbacks if they were specified
        # print "write:", self.chOpts
        for i in range(len(self.chOpts)):
            if 'mockFunc' in self.chOpts[i]:
                self.chOpts[i]['mockFunc'](data[i], 1.0 / self.rate)

        return len(data)

    def GetReadTotalSampPerChanAcquired(self):
        """Mock DAQmxGetReadTotalSampPerChanAcquired: the number of samples per channel readable now."""
        return self._readableAt(time.time())

    def GetWriteTotalSampPerChanGenerated(self):
        """Mock DAQmxGetWriteTotalSampPerChanGenerated: the samples per channel generated so far."""
        return self._samplesBy(time.time())

    def readInto(self, out, offset, timeout):
        """Fill *out* (samples, nChans) with samples [offset, offset + len(out)) of this run's record.

        Blocks until the mock clock has produced those samples, plus READ_LATENCY. Each channel's
        values come from its ``mockFunc(nPts, rate, start, stop, clockStart)``, which returns
        samples [start, stop) of the nPts-sample record whose sample 0 was acquired at time
        *clockStart*; channels without one read 0. A mockFunc is asked for each sample once, when
        it is readable, so it may depend on events up to then (e.g. a pulse per camera frame).

        Raises
        ------
        DAQReadTimeout
            After *timeout* seconds, if the samples would not be readable by then (e.g. the clock
            never started).
        ValueError
            If *out* is not a valid buffer for this task, or the samples are outside the record.
        """
        checkReadIntoBuffer(out, self.GetTaskNumChans())
        stop = offset + out.shape[0]
        if offset < 0 or stop > self.nPts:
            raise ValueError(f"samples {offset}-{stop} are outside the {self.nPts}-sample record")
        clockStart = self._waitUntilReadable(stop, timeout)
        for i, opts in enumerate(self.chOpts):
            out[:, i] = opts['mockFunc'](self.nPts, self.rate, offset, stop, clockStart) if 'mockFunc' in opts else 0

    def _readableAt(self, t):
        """Return the number of samples per channel readable at time *t*: those acquired by t - READ_LATENCY."""
        return self._samplesBy(t - READ_LATENCY)

    def _samplesBy(self, t):
        """Return the number of samples per channel the clock produced by time *t* (none after it was halted)."""
        clock = self.nd.clocks.get(self._clockName())
        if clock is None:
            return 0
        start, dur, halted = clock
        if halted is not None:
            t = min(t, halted)
        return int(min(self.nPts, max(0.0, (t - start) * self.rate)))

    def _waitUntilReadable(self, nSamples, timeout):
        """Sleep until the first *nSamples* are readable; return the clock's start time.

        Raises DAQReadTimeout after *timeout* seconds if they are not readable by then.
        """
        deadline = time.time() + timeout
        while self._readableAt(time.time()) < nSamples:
            if time.time() >= deadline:
                raise DAQReadTimeout(f"samples 0-{nSamples} not acquired within {timeout} s")
            time.sleep(1e-3)
        return self.nd.clocks[self._clockName()][0]

    def _clockName(self):
        """Return the name of the clock this task runs on: its configured clock, else its native one."""
        return self.nativeClock if self.clock is None else self.clock

    def start(self):
        # only start clock if it matches the native clock for this channel
        if self.clock is None or self.clock == self.nativeClock:
            dur = self.nPts / self.rate
            self.nd.startClock(self.nativeClock, dur)

    def stop(self):
        # halts only the clock start() started; another task's clock keeps running
        if self.clock is None or self.clock == self.nativeClock:
            self.nd.stopClock(self.nativeClock)

    def isDone(self):
        if self.clock is None:
            return self.nd.checkClock(self.nativeClock)
        else:
            return self.nd.checkClock(self.clock)

    def GetTaskNumChans(self):
        return len(self.chans)

    def isOutputTask(self):
        return self.mode in ['ao', 'do']

    def isInputTask(self):
        return self.mode in ['ai', 'di']

    def TaskControl(self, *args):
        pass

    def WriteAnalogScalarF64(self, a, timeout, val, b):
        pass

    def WriteDigitalScalarU32(self, a, timeout, val, b):
        pass


# class SuperTask:
#     def __init__(self, nd):
#         self.nd = nd
#
#     def __getattr__(self, attr):
#         print "SuperTask."+attr
#         return lambda *args, **kargs: self


NIDAQ = MockNIDAQ()

# class ModWrapper(object):
#     def __init__(self, wrapped):
#         self.wrapped = wrapped
#
#     def __getattr__(self, name):
#         try:
#             return getattr(self.wrapped, name)
#         except AttributeError:
#             if name[:3] == 'Val':
#                 return None
#             else:
#                 return lambda *args: NIDAQ
#
#     def __iter__

# sys.modules[__name__] = ModWrapper(sys.modules[__name__])
