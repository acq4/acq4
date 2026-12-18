import re

import numpy as np
import time

from . import SuperTask
from .base import DAQReadTimeout

# s; input samples become readable this long after they are acquired, like a device's transfer
# latency. It gives mockFuncs that depend on events (e.g. camera frames) time to see them.
READ_LATENCY = 0.02


def _physicalChannelNames(chan):
    """Return the channel names in a DAQmx physical channel string: '/Dev1/ai0:2, /Dev1/ai5' -> ['/Dev1/ai0', ..., '/Dev1/ai5']."""
    names = []
    for part in chan.split(','):
        part = part.strip()
        m = re.fullmatch(r'(.*\D)(\d+):(\d+)', part)
        if m is None:
            names.append(part)
            continue
        prefix, first, last = m.group(1), int(m.group(2)), int(m.group(3))
        step = 1 if last >= first else -1
        names.extend(f'{prefix}{i}' for i in range(first, last + step, step))
    return names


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
        self.clocks[clock] = (time.time(), duration)

    def stopClock(self, clock):
        if clock not in self.clocks:
            return
        now = time.time()
        start, dur = self.clocks[clock]
        diff = (start + dur) - now
        if diff > 0:
            time.sleep(diff)

    def checkClock(self, clock):
        now = time.time()
        start, dur = self.clocks[clock]
        diff = (start + dur) - now
        return diff <= 0


class Task:
    def __init__(self, nd):
        self.nd = nd
        self.chans = []  # physical channel string per Create*Chan call
        self.chRows = []  # (first, last + 1) record rows of the virtual channels each call created
        self.chOpts = []
        self.clock = None
        self.nativeClock = None
        self.data = None
        self.mode = None

    # def __getattr__(self, attr):
    #     return lambda *args: self

    def _addChan(self, chan, kargs, nChans):
        """Record a Create*Chan call: physical channel string *chan*, its options, and its *nChans* virtual channels."""
        first = self.GetTaskNumChans()
        self.chans.append(chan)
        self.chRows.append((first, first + nChans))
        self.chOpts.append(kargs)

    def _numLines(self, chan, mode):
        """Return the number of virtual channels DAQmx creates for digital lines/ports *chan* in *mode*."""
        if mode == self.nd.Val_ChanForAllLines:
            return 1
        n = 0
        for name in _physicalChannelNames(chan):
            if '/line' in name:
                n += 1
            else:  # a whole port: one channel per line
                dev, port = self.nd.interpretChannel(name)
                lines = self.nd.devs[dev]['lines']
                n += sum(1 for line in lines if line.startswith(f'/{dev}/{port}/'))
        return n

    def CreateAIVoltageChan(self, *args, **kargs):
        """Mock DAQmxCreateAIVoltageChan: add a virtual channel per physical channel in args[0]."""
        self._addChan(args[0], kargs, len(_physicalChannelNames(args[0])))
        self.mode = 'ai'

    def CreateAOVoltageChan(self, *args, **kargs):
        """Mock DAQmxCreateAOVoltageChan: add a virtual channel per physical channel in args[0]."""
        self._addChan(args[0], kargs, len(_physicalChannelNames(args[0])))
        self.mode = 'ao'

    def CreateDIChan(self, *args, **kargs):
        """Mock DAQmxCreateDIChan: add the virtual channels for lines args[0] in line grouping args[2]."""
        self._addChan(args[0], kargs, self._numLines(args[0], args[2]))
        self.mode = 'di'

    def CreateDOChan(self, *args, **kargs):
        """Mock DAQmxCreateDOChan: add the virtual channels for lines args[0] in line grouping args[2]."""
        self._addChan(args[0], kargs, self._numLines(args[0], args[2]))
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

    def read(self, timeout=10.0):
        """Return (record, nPts), this run's whole (nChans, nPts) record, once the mock clock has produced it.

        Raises DAQReadTimeout if it would not be readable within *timeout* seconds.
        """
        if not self._waitForSamples(self.nPts, timeout):
            raise DAQReadTimeout(f"samples 0-{self.nPts} not acquired within {timeout} s")
        return (self._record(), self.nPts)

    def readInto(self, out, offset, timeout):
        """Copy samples [offset, offset + len(out)) of this run's record into *out* (samples, nChans).

        Blocks until the mock clock has produced those samples, plus READ_LATENCY. Raises
        DAQReadTimeout after *timeout* seconds if they would not be readable by then, or if the
        clock never started.
        """
        n = out.shape[0]
        if offset < 0 or offset + n > self.nPts:
            raise ValueError(f"samples {offset}-{offset + n} are outside the {self.nPts}-sample record")
        nChans = self.GetTaskNumChans()
        if out.shape[1] != nChans:
            raise ValueError(f"readInto() array has {out.shape[1]} columns; task has {nChans} channels")
        if not self._waitForSamples(offset + n, timeout):
            raise DAQReadTimeout(f"samples {offset}-{offset + n} not acquired within {timeout} s")
        out[...] = self._record()[:, offset : offset + n].T

    def _waitForSamples(self, nSamples, timeout):
        """Sleep until the first *nSamples* are readable and return True; False after *timeout* if they won't be."""
        clock = self.nd.clocks.get(self._clockName())
        if clock is None:
            wait = np.inf
        else:
            wait = clock[0] + nSamples / self.rate + READ_LATENCY - time.time()
        if wait > timeout:
            time.sleep(timeout)
            return False
        if wait > 0:
            time.sleep(wait)
        return True

    def _record(self):
        """Return this run's (nChans, nPts) input record from each channel's mockFunc(nPts, rate).

        Evaluated at every read, so a mockFunc may add data as the run goes on (e.g. a pulse per
        camera frame); it must not change samples that were readable at an earlier call.
        """
        data = np.empty((self.GetTaskNumChans(), self.nPts), dtype=SuperTask.RAW_DTYPES[self.mode])
        for (r0, r1), opts in zip(self.chRows, self.chOpts):
            data[r0:r1] = opts['mockFunc'](self.nPts, self.rate) if 'mockFunc' in opts else 0
        return data

    def _clockName(self):
        """Return the name of the clock this task runs on: its configured clock, else its native one."""
        return self.nativeClock if self.clock is None else self.clock

    def start(self):
        # only start clock if it matches the native clock for this channel
        if self.clock is None or self.clock == self.nativeClock:
            dur = self.nPts / self.rate
            self.nd.startClock(self.nativeClock, dur)

    def stop(self):
        if self.clock is None:
            self.nd.stopClock(self.nativeClock)
        else:
            self.nd.stopClock(self.clock)

    def isDone(self):
        if self.clock is None:
            return self.nd.checkClock(self.nativeClock)
        else:
            return self.nd.checkClock(self.clock)

    def GetTaskNumChans(self):
        """Return the number of virtual channels, counting each channel of a ranged or port channel string."""
        return self.chRows[-1][1] if self.chRows else 0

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
