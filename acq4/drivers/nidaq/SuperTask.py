from collections import OrderedDict

import numpy as np
import time

from acq4.util import ptime

try:
    from PyDAQmx import DAQException
except (NotImplementedError, ImportError):
    DAQException = Exception

_READ_TIMEOUT = 10.0  # s; how long read() waits for the samples not yet read, as the driver's read() does
RAW_DTYPES = {"ai": np.float64, "di": np.uint32}  # input task type -> raw buffer dtype


class _RawInput:
    """One input task's raw buffer for a run, and how many of its samples were read into it."""

    __slots__ = ("buffer", "nRead")

    def __init__(self, buffer):
        self.buffer = buffer  # (nPts, nChans)
        self.nRead = 0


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
        self._inputs = {}  # input task key -> _RawInput, allocated by start()
        # {'numPtsAcquired': n, 'stopTime': t} once stopEarly() cut this run short, else None
        self.earlyStop = None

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
        """Give each input task a new, unread raw buffer of numPts samples."""
        self._inputs = {}
        for key in self._inputKeys():
            nChans = self.tasks[key].GetTaskNumChans()  # a ranged channel string adds several
            self._inputs[key] = _RawInput(np.empty((self.numPts, nChans), dtype=RAW_DTYPES[key[1]]))

    def _readTo(self, key, i1, timeout):
        """Read input task *key*'s samples from the first unread one up to *i1* into its raw buffer.

        Each sample is read once: the read count advances only once the read succeeded.
        *timeout* is the driver read's, in seconds.
        """
        raw = self._inputs[key]
        if i1 > raw.nRead:
            self.tasks[key].readInto(raw.buffer[raw.nRead : i1], raw.nRead, timeout)
            raw.nRead = i1

    def readAvailable(self):
        """Read every input sample acquired so far that is not yet read, without waiting for more.

        Call between start() and stop(), one call at a time, not overlapping read(). Reads only
        samples DAQmx reports as acquired (its TotalSampPerChanAcquired, which does not depend on
        the read position settings), each sample once.

        Returns
        -------
        int
            The number of samples now valid at the start of every input channel's raw buffer
            (rawChannelData()); 0 before start().
        """
        for key, raw in self._inputs.items():
            if raw.nRead < self.numPts:
                acquired = int(self.tasks[key].GetReadTotalSampPerChanAcquired())
                self._readTo(key, min(acquired, self.numPts), 0.0)  # acquired already, so no wait
        return min((raw.nRead for raw in self._inputs.values()), default=0)

    def rawChannelData(self, chan):
        """Return input channel *chan*'s full-length (nPts) raw buffer as a 1-D view.

        The samples before the count readAvailable() last returned are valid, and all of them
        after read(); the rest are written as they are read. start() allocates the buffers.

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
        if info["task"] not in self._inputs:
            raise ValueError(f"{chan} has no raw buffer (not an input channel, or not started)")
        return self._inputs[info["task"]].buffer[:, info["index"]]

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
        """Write the output waveforms, allocate the raw buffers, and start the tasks."""
        self.writeTaskData()  # Only writes if needed.

        self.result = None
        self.earlyStop = None
        self._allocateRaw()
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

    def stopEarly(self, multiple=1):
        """End a running record now, keeping the samples acquired so far; call stop() next.

        Output tasks are stopped first, so the stimulus ends as soon as possible. The samples kept
        are those every output task had generated before it was stopped and every input task has
        read once they were stopped (readAvailable(); nothing waits for more), rounded down to a
        multiple of *multiple*. Afterwards isDone() is True, and getResult() returns every channel,
        outputs included, cut to that many samples. Call between start() and stop(), not
        overlapping readAvailable().

        Returns
        -------
        dict or None
            earlyStop, ``{'numPtsAcquired': n, 'stopTime': t}`` (t in ptime seconds), if the record
            was cut short; None if it had already finished, which stop() then reads whole.
        """
        if self.isDone():
            return None
        counts = []
        for key in self._tasksOutputsFirst():
            task = self.tasks[key]
            if not task.isOutputTask():
                break
            counts.append(int(task.GetWriteTotalSampPerChanGenerated()))
            task.stop()
        stopTime = ptime.time()
        if self._inputs:
            counts.append(self.readAvailable())
        n = min(counts)
        if n >= self.numPts:
            return None
        self.earlyStop = {'numPtsAcquired': n - n % int(multiple), 'stopTime': stopTime}
        return self.earlyStop

    def _tasksOutputsFirst(self):
        """Return the task keys, output tasks first (stopping them first ends the stimulus first)."""
        return sorted(self.tasks, key=lambda k: not self.tasks[k].isOutputTask())

    def _recordLength(self):
        """Return the number of samples in the record: numPts, or the samples kept by stopEarly()."""
        return self.numPts if self.earlyStop is None else self.earlyStop['numPtsAcquired']

    def isDone(self):
        """Return True once every NI task has finished, or once stopEarly() cut the record short."""
        if self.earlyStop is not None:
            return True
        for t in self.tasks:
            if not self.tasks[t].isDone():
                # print "Task", t, "not done yet.."
                return False
        return True

    def read(self):
        """Read every input sample not yet read, waiting for the end of the record, and return all of them.

        After stopEarly(), the record ends at earlyStop['numPtsAcquired'] samples, all read already.

        Returns
        -------
        dict
            ``{taskKey: (data, nPts)}``, data (nChans, nPts) views of the raw buffers.

        Raises
        ------
        DAQReadTimeout
            If the record's last samples are not acquired within _READ_TIMEOUT.
        """
        n = self._recordLength()
        for key in self._inputs:
            self._readTo(key, n, _READ_TIMEOUT)
        return {key: (raw.buffer[:n].T, n) for key, raw in self._inputs.items()}

    def stop(self, wait=False, abort=False):
        """Stop the tasks and unreserve the hardware, even if reading fails.

        With *wait*, first wait for the tasks to finish. Unless *abort*, finished tasks' data are
        read first (getResult()). Output tasks are stopped first.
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
            for t in self._tasksOutputsFirst():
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
        *channel*: that channel's {'data', 'info'}. If reading fails, nothing is kept, so every
        call reads again. After stopEarly(), every channel's data is cut to the samples kept, and
        its info has 'stoppedEarly', 'numPtsRequested', 'numPtsAcquired' and 'stopTime'.
        """
        # print "getresult"
        if self.result is None:
            readData = self.read()
            self.result = {}
            for k in self.tasks.keys():
                # print "  ", k
                if self.tasks[k].isOutputTask():
                    # print "    output task"
                    d = self.getTaskData(k)[:, : self._recordLength()]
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
            if self.earlyStop is not None:
                n = self._recordLength()
                ret["info"]["numPts"] = n
                ret["info"]["stoppedEarly"] = True
                ret["info"]["numPtsRequested"] = self.numPts
                ret["info"]["numPtsAcquired"] = n
                ret["info"]["stopTime"] = self.earlyStop["stopTime"]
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
