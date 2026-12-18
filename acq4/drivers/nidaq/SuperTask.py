import threading
from collections import OrderedDict

import numpy as np
import time

from acq4.util import ptime
from .base import DAQReadTimeout

try:
    from PyDAQmx import DAQException
except (NotImplementedError, ImportError):
    DAQException = Exception

_READ_TICK = 0.1  # s; reader's read timeout, i.e. how often it checks for a stop request
_FINAL_READ_TIMEOUT = 10.0  # s; end-of-task read of samples the reader did not get to
RAW_DTYPES = {"ai": np.float64, "di": np.uint32}  # input task type -> raw buffer dtype
READER_THREAD_PREFIX = "NI-DAQ chunk reader"  # chunk reader thread names start with this


class SuperTask:
    """Class for creating and encapsulating multiple synchronous tasks. Holds and assembles arrays for writing to each task as well as per-channel meta data."""

    def __init__(self, daq):
        self.daq = daq
        self.tasks = {}
        self.taskInfo = {}
        self.channelInfo = {}
        self.dataWrtten = False
        self.devs = daq.listDevices()
        self.triggerChannel = None
        self.result = None
        self.numPts = None
        self.raw = {}  # input task key -> (nPts, nChans) buffer, filled as read; per run
        self._samplesRead = {}  # input task key -> samples read into raw this run; per run
        self._chunkSize = None
        self._chunkHandler = None
        self._readerThread = None
        self._readerError = None  # the exception that stopped this run's reader, if any
        self._stopReader = threading.Event()

    def absChanName(self, chan):
        parts = chan.lstrip("/").split("/")
        if not parts[0] in self.devs:
            if len(self.devs) == 1:
                parts = self.devs + parts
            else:
                raise Exception("Can not determine device to use for channel %s" % chan)
        return "/" + "/".join(parts)

    def getTaskKey(self, chan, typ=None):
        """Return the task that would be responsible for handling a particular channel"""
        chan = self.absChanName(chan)
        if chan in self.channelInfo and "task" in self.channelInfo[chan]:
            return self.channelInfo[chan]["task"]

        if typ is None and chan in self.channelInfo and "type" in self.channelInfo[chan]:
            typ = self.channelInfo[chan]["type"]

        if typ is None:
            raise Exception("Must specify type of task (ai, ao, di, do)")
        parts = chan.lstrip("/").split("/")
        devn = parts[0]
        return devn, typ

    def getTask(self, chan, typ=None):
        """Return the task which should be used for this channel and i/o type. Creates the task if needed."""
        key = self.getTaskKey(chan, typ)
        if key not in self.tasks:
            self.tasks[key] = self.daq.createTask()
            self.taskInfo[key] = {"cache": None, "chans": [], "dataWritten": False}
        return self.tasks[key]

    def addChannel(self, chan, typ, mode=None, vRange=(-10.0, 10.0), **kargs):
        chan = self.absChanName(chan)
        (dev, typ) = self.getTaskKey(chan, typ)
        t = self.getTask(chan, typ)

        # Determine mode to use for this channel
        if mode is None:
            if typ == "ai":
                mode = self.daq.Val_RSE
            elif typ in ["di", "do"]:
                mode = self.daq.Val_ChanPerLine
        elif isinstance(mode, str):
            # decide which modes are allowed for this channel
            if typ == "ai":
                allowed = ["RSE", "NRSE", "Diff", "PseudoDiff"]
            elif typ in ["di", "do"]:
                allowed = ["ChanPerLine", "ChanForAllLines"]
            else:
                raise TypeError("mode argument not accepted for channel type '%s'" % typ)

            # Is the requested mode in the allowed list?
            lower = list(map(str.lower, allowed))
            try:
                ind = lower.index(mode.lower())
            except ValueError:
                raise ValueError("Mode '%s' not allowed for channel type '%s'" % (mode, typ))

            # Does the driver support the requested mode?
            try:
                mode = getattr(self.daq, "Val_" + allowed[ind])
            except AttributeError:
                raise ValueError("Mode '%s' not supported by the DAQmx driver" % mode)

        if typ == "ai":
            # print 'CreateAIVoltageChan(%s, "", %s, vRange[0], vRange[1], Val_Volts, None)' % (chan, str(mode))
            t.CreateAIVoltageChan(chan, "", mode, vRange[0], vRange[1], self.daq.Val_Volts, None, **kargs)
        elif typ == "ao":
            # print 'CreateAOVoltageChan(%s, "", vRange[0], vRange[1], Val_Volts, None)' % (chan)
            t.CreateAOVoltageChan(chan, "", vRange[0], vRange[1], self.daq.Val_Volts, None, **kargs)
        elif typ == "di":
            # print 'CreateDIChan(%s, "", %s)' % (chan, str(mode))
            t.CreateDIChan(chan, "", mode, **kargs)
        elif typ == "do":
            # print 'CreateDOChan(%s, "", %s)' % (chan, str(mode))
            t.CreateDOChan(chan, "", mode, **kargs)
        else:
            raise Exception("Don't know how to create channel type %s" % typ)
        self.taskInfo[(dev, typ)]["chans"].append(chan)
        self.channelInfo[chan] = {
            "task": (dev, typ),
            "index": t.GetTaskNumChans() - 1,
        }

    # def setChannelInfo(self, chan, info):
    #     chan = self.absChanName(chan)
    #     self.channelInfo[chan] = info

    def setWaveform(self, chan, data):
        chan = self.absChanName(chan)
        if chan not in self.channelInfo:
            raise Exception("Must create channel (%s) before setting waveform." % chan)
        # For now, all ao waveforms must be between -10 and 10

        typ = self.channelInfo[chan]["task"][1]
        if typ in "ao" and (np.any(data > 10.0) or np.any(data < -10.0)):
            self.channelInfo[chan]["data"] = np.clip(data, -10.0, 10.0)
            self.channelInfo[chan]["clipped"] = True
        else:
            self.channelInfo[chan]["data"] = data
            self.channelInfo[chan]["clipped"] = False

        key = self.getTaskKey(chan)
        self.taskInfo[key]["dataWritten"] = False

        # if info is not None:
        #     self.channelInfo[chan]['info'] = info

    def getTaskData(self, key):
        # key = self.getTaskKey(key)
        if self.taskInfo[key]["cache"] is None:
            # Assemble waveforms in correct order
            waves = []
            for c in self.taskInfo[key]["chans"]:
                if "data" not in self.channelInfo[c]:
                    raise Exception("No data specified for DAQ channel %s" % c)
                waves.append(np.atleast_2d(self.channelInfo[c]["data"]))
            try:
                self.taskInfo[key]["cache"] = np.concatenate(waves)
            except:
                print("Input shapes for %s:" % ",".join(list(self.channelInfo.keys())))
                for w in waves:
                    print(w.shape)
                raise
        return self.taskInfo[key]["cache"]

    def writeTaskData(self):
        for k in self.tasks:
            if self.tasks[k].isOutputTask() and not self.taskInfo[k]["dataWritten"]:
                d = self.getTaskData(k)
                # print "  Writing %s %s to task %s" % (d.shape, d.dtype, str(k))
                try:
                    self.tasks[k].write(d)
                except:
                    print("Error while writing data to task '%s':" % str(k))
                    raise
                self.taskInfo[k]["dataWritten"] = True

    def hasTasks(self):
        return len(self.tasks) > 0

    def configureClocks(self, rate, nPts):
        """Configure sample clock and triggering for all tasks"""
        if len(self.tasks) == 0:
            raise Exception("No tasks to configure.")
        keys = list(self.tasks.keys())
        self.numPts = nPts
        self.rate = rate

        # Make sure we're only using 1 DAQ device (not sure how to tie 2 together yet)
        # ndevs = len(set([k[0] for k in keys]))
        # if ndevs > 1:
        #     raise Exception("Multiple DAQ devices not yet supported.")
        dev = keys[0][0]

        if (dev, "ao") in keys:  # Try ao first since E-series devices don't seem to work the other way around..
            clkSource = "ao"  # '/Dev1/ao/SampleClock'
        elif (dev, "ai") in keys:
            clkSource = "ai"  # '/Dev1/ai/SampleClock'
        else:
            # Only digital tasks, configure a fake AI task so we can use the ai sample clock.
            # Even better: Configure a counter to make a clock..
            aich = "/%s/ai0" % dev
            self.addChannel(aich, "ai")
            clkSource = "ai"  # '/Dev1/ai/SampleClock'

        self.clockSource = (dev, clkSource)

        # Configure sample clock, rate for all tasks
        clk = "/%s/%s/SampleClock" % (dev, clkSource)

        # keys = self.tasks.keys()
        # keys.remove(self.clockSource)
        # keys.insert(0, self.clockSource)
        # for k in keys:

        for k in self.tasks:
            # TODO: this must be skipped for the task which uses clkSource by default.
            try:
                maxrate = self.tasks[k].GetSampClkMaxRate()
            except DAQException as exc:
                if getattr(exc, "error") == -200452:
                    # Task does not support GetSampClkMaxRate
                    pass
            else:
                # sometimes NI reports maximum rate is 0; not sure why..
                if maxrate != 0 and rate > maxrate:
                    raise ValueError(
                        "Requested sample rate %d exceeds maximum (%d) for this device." % (int(rate), int(maxrate))
                    )

            if k[1] != clkSource:
                # print "%s CfgSampClkTiming(%s, %f, Val_Rising, Val_FiniteSamps, %d)" % (str(k), clk, rate, nPts)

                self.tasks[k].CfgSampClkTiming(clk, rate, self.daq.Val_Rising, self.daq.Val_FiniteSamps, nPts)
            else:
                # print "%s CfgSampClkTiming('', %f, Val_Rising, Val_FiniteSamps, %d)" % (str(k), rate, nPts)
                self.tasks[k].CfgSampClkTiming("", rate, self.daq.Val_Rising, self.daq.Val_FiniteSamps, nPts)

    def _inputKeys(self):
        """Return the keys (device, type) of the input tasks, the ones read into raw buffers."""
        return [k for k in self.tasks if k[1] in RAW_DTYPES]

    def _allocateRaw(self):
        """Give the run new raw buffers and read counts; the previous run's results stay intact."""
        self.raw = {}
        self._samplesRead = {}
        for key in self._inputKeys():
            nChans = self.tasks[key].GetTaskNumChans()  # a ranged channel string adds several
            self.raw[key] = np.empty((self.numPts, nChans), dtype=RAW_DTYPES[key[1]])
            self._samplesRead[key] = 0

    def setChunkHandler(self, chunkSize, handler):
        """Have a reader thread call *handler* each time *chunkSize* more samples are read.

        The handler runs on a non-GUI thread and must return: read() and stop() stop the reader and
        wait for a call in progress, so it may not be called for the last samples. If a read (other
        than a read timeout) or the handler raises, the reader stops and every read() of the run
        raises an error caused by it. Call after configureClocks() and before start().

        Parameters
        ----------
        chunkSize : int
            Samples per channel to read between handler calls; at least 1.
        handler : callable
            Called as ``handler(nRead)``, where *nRead* is the number of samples now valid in every
            input channel's raw buffer.
        """
        if int(chunkSize) < 1:
            raise ValueError(f"chunkSize must be at least 1 (got {chunkSize})")
        self._chunkSize = int(chunkSize)
        self._chunkHandler = handler

    def rawChannelData(self, chan):
        """Return input channel *chan*'s full-length (nPts) raw buffer as a 1-D view.

        Samples before samplesRead() are valid; later ones are written as they are read.
        Valid from start() on; each start() allocates new buffers.

        Parameters
        ----------
        chan : str
            An input channel name, as passed to addChannel().

        Returns
        -------
        ndarray
            A view of the buffer, not a copy.

        Raises
        ------
        ValueError
            If *chan* is not an input channel, or the task was not started.
        """
        info = self.channelInfo[self.absChanName(chan)]
        if info["task"] not in self.raw:
            raise ValueError(f"{chan} has no raw buffer (not an input channel, or not started)")
        return self.raw[info["task"]][:, info["index"]]

    def outputChannelData(self, chan):
        """Return a view of the waveform written to output channel *chan* (AO values clipped to +/-10 V).

        Parameters
        ----------
        chan : str
            An output channel name, as passed to addChannel().

        Returns
        -------
        ndarray
            The channel's row of the data written to its task and returned by getResult().

        Raises
        ------
        ValueError
            If no waveform was set for *chan*.
        """
        info = self.channelInfo[self.absChanName(chan)]
        if "data" not in info:
            raise ValueError(f"No waveform set for {chan}")
        return self.getTaskData(info["task"])[info["index"]]

    def samplesRead(self):
        """Return the number of samples read into the raw buffers so far this run, from every input task."""
        return min(self._samplesRead.values(), default=0)

    def setTrigger(self, trig):
        # self.tasks[self.clockSource].CfgDigEdgeStartTrig(trig, Val_Rising)

        for t in self.tasks:
            if t[1] in ["di", "do"]:  # M-series DAQ does not have trigger for digital acquisition
                # print "  skipping trigger for digital task"
                continue
            # print t
            if self.tasks[t].absChannelName(trig) == "/%s/%s/StartTrigger" % t:
                # print "  Skipping trigger set; already correct."
                continue
            # print "  trigger %s %s" % (str(t), trig)
            self.tasks[t].CfgDigEdgeStartTrig(trig, self.daq.Val_Rising)
        self.triggerChannel = trig

    def start(self):
        """Write the output waveforms, allocate new raw buffers, and start the tasks and, with a chunk handler, the reader.

        The previous run's results stay intact.
        """
        self._joinReader()  # a reader left from an unstopped previous run
        self.writeTaskData()  # Only writes if needed.

        self.result = None
        self._allocateRaw()
        self._readerError = None
        # TODO: Reserve all hardware needed before starting tasks

        keys = list(self.tasks.keys())
        # move clock task key to the end
        if self.clockSource in keys:
            # print "  Starting %s last" % str(tt)
            keys.remove(self.clockSource)
            keys.append(self.clockSource)
        for k in keys[:-1]:
            # print "starting task", k
            self.tasks[k].start()
        # self.startTime = time.clock()
        self.startTime = ptime.time()
        # print "start time:", self.startTime
        self.tasks[keys[-1]].start()
        # print "starting clock task:", keys[-1]

        #        for k in keys:
        #          if not self.tasks[k].isRunning():
        #            print "Warning: task %s didn't start" % str(k)

        if self.triggerChannel is not None:
            # Set up callback to record time when trigger starts
            pass

        if self._chunkHandler is not None and self.raw:
            self._stopReader.clear()
            devs = ", ".join(sorted({k[0] for k in self.raw}))
            self._readerThread = threading.Thread(
                target=self._readChunks, name=f"{READER_THREAD_PREFIX} ({devs})", daemon=True
            )
            self._readerThread.start()

    def _readChunks(self):
        """Reader thread: read all input tasks in lockstep, a chunk at a time, calling the chunk handler after each.

        Exits when every sample is read, on an error (kept for read() to raise), or at its next
        stop check once _stopReader is set: each DAQmx read waits at most _READ_TICK, so it exits
        within one read and one handler call.
        """
        try:
            while not self._stopReader.is_set():
                nRead = min(self._samplesRead.values())
                if nRead >= self.numPts:
                    return
                target = min(nRead + self._chunkSize, self.numPts)
                for key, raw in self.raw.items():
                    while self._samplesRead[key] < target:
                        if self._stopReader.is_set():
                            return
                        i0 = self._samplesRead[key]
                        try:
                            self.tasks[key].readInto(raw[i0:target], i0, _READ_TICK)
                        except DAQReadTimeout:
                            continue  # not acquired yet, or still awaiting a trigger
                        self._samplesRead[key] = target
                self._chunkHandler(target)
        except Exception as exc:
            self._readerError = exc

    def _joinReader(self):
        """Stop the reader thread and wait for it to exit; no-op if there is none."""
        thread = self._readerThread
        if thread is None:
            return
        self._readerThread = None
        self._stopReader.set()
        thread.join()

    def isDone(self):
        for t in self.tasks:
            if not self.tasks[t].isDone():
                # print "Task", t, "not done yet.."
                return False
        return True

    def read(self):
        """Read every input sample not yet read, stopping a running chunk reader first, and return all of them.

        Returns
        -------
        dict
            ``{taskKey: (data, nPts)}``, data (nChans, nPts) views of the raw buffers.

        Raises
        ------
        RuntimeError
            Caused by the reader's exception, if one stopped the reader.
        """
        self._joinReader()
        if self._readerError is not None:
            raise RuntimeError("NI-DAQ chunk reader failed") from self._readerError
        for key, raw in self.raw.items():
            i0 = self._samplesRead[key]
            if i0 >= self.numPts:
                continue
            self.tasks[key].readInto(raw[i0:], i0, _FINAL_READ_TIMEOUT)
            self._samplesRead[key] = self.numPts
        return {key: (raw.T, self.numPts) for key, raw in self.raw.items()}

    def stop(self, wait=False, abort=False):
        """Stop the reader and the tasks, and unreserve the hardware, even if reading fails.

        With *wait*, first wait for the tasks to finish. Unless *abort*, finished tasks' data are
        read first (getResult()), which raises if the reader failed.
        """
        # print "ST stopping, wait=",wait, " abort:", abort
        # need to be very careful about stopping and unreserving all hardware, even if there is a failure at some point.
        try:
            if wait:
                while not self.isDone():
                    # print "Sleeping..", time.time()
                    time.sleep(10e-6)

            if not abort and self.isDone():
                # data must be read before stopping the task,
                # but should only be read if we know the task is complete.
                self.getResult()

        finally:
            try:
                self._joinReader()  # before any NI task is stopped or unreserved
            finally:
                for t in self.tasks:
                    try:
                        # print "  ST Stopping task", t
                        self.tasks[t].stop()
                        # print "    ..done"
                    finally:
                        # unreserve hardware
                        self.tasks[t].TaskControl(self.daq.Val_Task_Unreserve)
        # print "ST stop complete."

    def getResult(self, channel=None):
        """Return the run's data, reading it at the first call.

        Without *channel*: {taskKey: {'type', 'data', 'start', 'taskInfo', 'channelInfo'}}; with
        *channel*: that channel's {'data', 'info'}. Raises RuntimeError if the chunk reader failed
        (see read()); nothing is then kept, so every call raises.
        """
        # print "getresult"
        if self.result is None:
            readData = self.read()
            self.result = {}
            for k in self.tasks.keys():
                # print "  ", k
                if self.tasks[k].isOutputTask():
                    # print "    output task"
                    d = self.getTaskData(k)
                    # print "output data set to:"
                    # print d
                else:
                    d = readData[k][0]
                    # print "input data set to:", d
                    # print "    input task, read"
                    # print "    done"
                self.result[k] = {
                    "type": k[1],
                    "data": d,
                    "start": self.startTime,
                    "taskInfo": self.taskInfo[k],
                    "channelInfo": [self.channelInfo[ch] for ch in self.taskInfo[k]["chans"]],
                }
        if channel is None:
            return self.result
        else:
            res = self.result[self.channelInfo[channel]["task"]]
            ret = {
                "data": res["data"][self.channelInfo[channel]["index"]],
                "info": OrderedDict(
                    [
                        ("startTime", res["start"]),
                        ("numPts", self.numPts),
                        ("rate", self.rate),
                        ("type", self.channelInfo[channel]["task"][1]),
                    ]
                ),
            }
            if "clipped" in res:
                ret["info"]["clipped"] = res["clipped"]

            # print "=== result for channel %s=====" % channel
            # print ret
            return ret

    #
    def run(self):
        # print "Start..", time.time()
        self.start()
        # print "wait/stop..", time.time()
        # self.stop(wait=True)
        while not self.isDone():
            time.sleep(10e-6)
        # print "get samples.."
        r = self.getResult()
        return r
