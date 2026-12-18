import ctypes
from inspect import signature

import PyDAQmx
import numpy as np

from .base import DAQReadTimeout

DAQMX_ERROR_SAMPLES_NOT_YET_AVAILABLE = -200284

dataTypeConversions = {
    '<f8': 'F64',
    '<i2': 'I16',
    '<i4': 'I32',
    '<u2': 'U16',
    '<u4': 'U32',
    '|u1': 'U8',
}

NIDAQ = None


def init():
    global NIDAQ
    NIDAQ = _NIDAQ()


class _NIDAQ:
    NIDAQ_CREATED = False

    def __init__(self):
        if _NIDAQ.NIDAQ_CREATED:
            raise Exception("Will not create another nidaq instance--use the pre-existing NIDAQ object.")
        self.devices = {}

        # cached tasks used for scalar AO/AI operations
        # (this shaves a few ms from the cost of reading/writing scalars)
        self._scalarTasks = {}

        # :TODO: initialize the driver
        _NIDAQ.NIDAQ_CREATED = True

    def __repr__(self):
        return "<niDAQmx driver wrapper>"

    def listDevices(self):
        return self.GetSysDevNames().split(", ")

    def __getattr__(self, attr):
        if not hasattr(PyDAQmx, attr):
            raise NameError(f"{attr} not found among DAQmx constants or functions")
        if callable(getattr(PyDAQmx, attr)):
            return lambda *args: self.call(attr, *args)
        else:
            return getattr(PyDAQmx, attr)

    def call(self, func, *args):
        fn = getattr(PyDAQmx, func)

        sig = signature(fn)

        if "bufferSize" in sig.parameters:
            buffSize = fn(data=None, bufferSize=0, *args)
            ret = ctypes.create_string_buffer(b"\0" * buffSize)
            if "reserved" in sig.parameters and len(args) < len(sig.parameters):
                args += (None,)
            fn(*args, data=ret, bufferSize=buffSize)
            return ret.value.decode("utf-8")
        elif len(args) < len(sig.parameters):
            cfuncInfo = PyDAQmx.function_dict["DAQmx" + func]
            ret = None
            while len(args) < len(sig.parameters):
                nextArgName = cfuncInfo['arg_name'][len(args)]
                nextArgType = cfuncInfo['arg_type'][len(args)]
                if nextArgName in ["data", "isTaskDone"] or (nextArgName == "value" and not func.startswith("Write")):
                    ret = nextArgType._type_()  # create an instance of the return type (e.g. LP_c_double())
                    args += (nextArgType(ret),)
                elif nextArgName == "reserved":
                    args += (None,)
                else:
                    raise Exception(f"Don't know how to fill in argument '{nextArgName}' (type {nextArgType}) for function '{func}'")
            
            try:
                fn(*args)
            except Exception as e:
                e.add_note(f"Error in function {func}({', '.join(map(str, args))})")
                raise

            if ret is not None:
                return ret.value
        else:
            return fn(*args)

        # if func[:3] == "Get":  # byref arguments will be handled automatically.
        #     # functions that return char* can be called with a null pointer to get the size of the buffer needed.
        #     if (argSig[-2][1] == ["char", "*"] or argSig[-2][1] == ["char", [-1]]) and argSig[-1][0] == "bufferSize":
        #         returnValue = argSig[-2][0]
        #         extra = {returnValue: None, "bufferSize": 0}
        #         buffSize = fn(*args, **extra)()
        #         ret = ctypes.create_string_buffer(b"\0" * buffSize)
        #         args += (ret, buffSize)
        #
        # # Python 3 requires bytes instead of str arguments here
        # args = list(args)
        # for i, arg in enumerate(args):
        #     if isinstance(arg, str):
        #         args[i] = arg.encode()
        #
        # # if there is a 'reserved' argument, it MUST be 0 (don't let clibrary try to fill it for us)
        # if argSig[-1][0] == "reserved":
        #     ret = fn(*args, reserved=None)
        # else:
        #     ret = fn(*args)
        #
        # errCode = ret()
        #
        # if errCode < 0:
        #     msg = "NiDAQ Error while running function '%s%s':\n%s" % (func, str(args), self.error())
        #     raise NIDAQError(errCode, msg)
        # elif errCode > 0:
        #     print("NiDAQ Warning while running function '%s%s'" % (func, str(args)))
        #     print(self.error(errCode))
        #
        # if returnValue is not None:  # If a specific return value was indicated, return it now
        #     return ret[returnValue]
        #
        # # otherwise, try to guess which values should be returned
        # vals = ret.auto()
        # if len(vals) == 1:
        #     return vals[0]
        # elif len(vals) > 1:
        #     return vals

    def _call(self, func, *args, **kargs):
        try:
            return getattr(self.nidaq, func)(*args, **kargs)
        except:
            print(func, args)
            raise

    def CreateTask(self, taskName):
        taskPtr = PyDAQmx.TaskHandle()
        self.call("CreateTask", taskName, taskPtr)
        return taskPtr.value

    def error(self, errCode=None):
        """Return a string with error information. If errCode is None, then the currently 'active' error will be used."""
        if errCode is None:
            err = self.GetExtendedErrorInfo().decode("ascii")
        else:
            err = self.GetErrorString(errCode).decode("ascii")
        err.replace("\\n", "\n")
        return err

    def __del__(self):
        self.__class__.NIDAQ_CREATED = False

    def createTask(self, name=""):
        return Task(self, name)

    def createSuperTask(self):
        from . import SuperTask

        return SuperTask.SuperTask(self)

    def interpretMode(self, mode):
        modes = {
            "rse": PyDAQmx.Val_RSE,
            "nrse": PyDAQmx.Val_NRSE,
            "diff": PyDAQmx.Val_Diff,
            "chanperline": PyDAQmx.Val_ChanPerLine,
            "chanforalllines": PyDAQmx.Val_ChanForAllLines,
        }
        if isinstance(mode, str):
            mode = mode.lower()
            mode = modes.get(mode, None)
        return mode

    def writeAnalogSample(self, chan, value, vRange=(-10.0, 10.0), timeout=10.0):
        """Set the value of an AO port"""
        key = ("ao", chan)
        t = self._scalarTasks.get(key, None)
        if t is None:
            t = self.createTask()
            t.CreateAOVoltageChan(chan, "", vRange[0], vRange[1], PyDAQmx.Val_Volts, None)
            self._scalarTasks[key] = t
        try:
            t.WriteAnalogScalarF64(True, timeout, value)
        except Exception:
            # a failed auto-started write leaves the task running, which reserves the channel
            # and blocks every other task that uses it until the task is stopped
            t.StopTask()
            raise

    def readAnalogSample(self, chan, mode=None, vRange=(-10.0, 10.0), timeout=10.0):
        """Get the value of an AI port"""
        if mode is None:
            mode = PyDAQmx.Val_Cfg_Default
        else:
            mode = self.interpretMode(mode)

        key = ("ai", mode, chan)
        t = self._scalarTasks.get(key, None)
        if t is None:
            t = self.createTask()
            t.CreateAIVoltageChan(chan, "", mode, vRange[0], vRange[1], PyDAQmx.Val_Volts, None)
            self._scalarTasks[key] = t
        return t.ReadAnalogScalarF64(timeout)

    def writeDigitalSample(self, chan, value, timeout=10.0):
        """Set the value of an AO or DO port"""
        key = ("do", chan)
        t = self._scalarTasks.get(key, None)
        if t is None:
            t = self.createTask()
            t.CreateDOChan(chan, "", PyDAQmx.Val_ChanForAllLines)
            self._scalarTasks[key] = t
        t.WriteDigitalScalarU32(True, timeout, value)

    def readDigitalSample(self, chan, timeout=10.0):
        """Get the value of a DI port"""
        key = ("di", chan)
        t = self._scalarTasks.get(key, None)
        if t is None:
            t = self.createTask()
            t.CreateDIChan(chan, "", PyDAQmx.Val_ChanForAllLines)
            self._scalarTasks[key] = t
        return t.ReadDigitalScalarU32(timeout)

    def listAIChannels(self, dev=None):
        return self.GetDevAIPhysicalChans(dev).split(", ")

    def listAOChannels(self, dev):
        return self.GetDevAOPhysicalChans(dev).split(", ")

    def listDILines(self, dev):
        return self.GetDevDILines(dev).split(", ")

    def listDIPorts(self, dev):
        return self.GetDevDIPorts(dev).split(", ")

    def listDOLines(self, dev):
        return self.GetDevDOLines(dev).split(", ")

    def listDOPorts(self, dev):
        return self.GetDevDOPorts(dev).split(", ")


init()

chTypes = {
    PyDAQmx.Val_AI: "AI",
    PyDAQmx.Val_AO: "AO",
    PyDAQmx.Val_DI: "DI",
    PyDAQmx.Val_DO: "DO",
    PyDAQmx.Val_CI: "CI",
    PyDAQmx.Val_CO: "CO",
}


class Task:
    # TaskHandle = None

    def __init__(self, nidaq, taskName=""):
        self.nidaq = nidaq
        self.handle = self.nidaq.CreateTask(taskName)

    def __del__(self):
        self.nidaq.ClearTask(self.handle)

    def __getattr__(self, attr):
        func = getattr(self.nidaq, attr)
        return lambda *args: func(self.handle, *args)

    def __repr__(self):
        return "<Task: %s>" % str(self.GetTaskChannels())

    def start(self):
        self.StartTask()

    def stop(self):
        self.StopTask()

    def isDone(self):
        return self.IsTaskDone()

    def read(self, samples=None, timeout=10.0, dtype=None):
        """Read *samples* per channel (default: the task's whole record) from the first sample; return (buf, nRead).

        *buf* is a new (nChans, samples) array of *dtype* (default by task type). Blocks up to
        *timeout* seconds.
        """
        # reqSamps = samples
        # if samples is None:
        #    samples = self.GetSampQuantSampPerChan()
        #    reqSamps = -1
        if samples is None:
            samples = self.GetSampQuantSampPerChan()
        reqSamps = samples

        numChans = self.GetTaskNumChans()

        shape = (numChans, samples)
        # print "Shape: ", shape

        # Determine the default dtype based on the task type
        tt = self.taskType()
        if dtype is None:
            if tt in [PyDAQmx.Val_AI, PyDAQmx.Val_AO]:
                dtype = np.float64
            elif tt in [PyDAQmx.Val_DI, PyDAQmx.Val_DO]:
                dtype = np.uint32  # uint8 / 16 might be sufficient, but don't seem to work anyway.
            else:
                raise Exception("No default dtype for %s tasks." % chTypes[tt])

        buf = np.empty(shape, dtype=dtype)
        # samplesRead = ctypes.c_long()

        fName = self._readFunctionName(tt, dtype)

        self.SetReadRelativeTo(PyDAQmx.Val_FirstSample)
        self.SetReadOffset(0)

        nPts = getattr(self, fName)(reqSamps, timeout, PyDAQmx.Val_GroupByChannel, buf, buf.size, None)
        return buf, nPts

    def readInto(self, out, offset, timeout):
        """Read ``out.shape[0]`` samples per channel, starting at absolute sample *offset*, into *out*.

        Blocks up to *timeout* seconds.

        Parameters
        ----------
        out : ndarray
            A C-contiguous, writeable (samples, nChans) array whose dtype selects the read
            function; samples are grouped by scan.
        offset : int
            The record's sample index of out[0].
        timeout : float
            Seconds to wait for the samples.

        Raises
        ------
        DAQReadTimeout
            If the samples have not been acquired within *timeout*.
        ValueError
            If *out* has the wrong shape or layout.
        """
        if out.ndim != 2 or not out.flags.c_contiguous or not out.flags.writeable:
            raise ValueError("readInto() needs a writeable, C-contiguous (samples, nChans) array")
        numChans = self.GetTaskNumChans()
        if out.shape[1] != numChans:
            raise ValueError(f"readInto() array has {out.shape[1]} columns; task has {numChans} channels")
        fName = self._readFunctionName(self.taskType(), out.dtype)

        self.SetReadRelativeTo(PyDAQmx.Val_FirstSample)
        self.SetReadOffset(offset)
        try:
            getattr(self, fName)(out.shape[0], timeout, PyDAQmx.Val_GroupByScanNumber, out, out.size, None)
        except PyDAQmx.DAQError as exc:
            if exc.error == DAQMX_ERROR_SAMPLES_NOT_YET_AVAILABLE:
                raise DAQReadTimeout(
                    f"samples {offset}-{offset + out.shape[0]} not acquired within {timeout} s"
                ) from exc
            raise

    @staticmethod
    def _readFunctionName(tt, dtype):
        """Return the DAQmx read function (e.g. 'ReadAnalogF64') for task type *tt* and *dtype*."""
        fName = "Read"
        if tt == PyDAQmx.Val_AI:
            if dtype == np.float64:
                fName += "Analog"
            elif dtype in [np.int16, np.uint16, np.int32, np.uint32]:
                fName += "Binary"
            else:
                raise Exception(
                    "dtype %s not allowed for AI channels (must be float64, int16, uint16, int32, or uint32)"
                    % str(dtype)
                )
        elif tt == PyDAQmx.Val_DI:
            if dtype in [np.uint8, np.uint16, np.uint32]:
                fName += "Digital"
            else:
                raise Exception("dtype %s not allowed for DI channels (must be uint8, uint16, or uint32)" % str(dtype))
        elif tt == PyDAQmx.Val_CI:
            fName += "Counter"
        else:
            raise Exception("read() not allowed for this task type (%s)" % chTypes[tt])

        return fName + dataTypeConversions[np.dtype(dtype).descr[0][1]]

    def write(self, data, timeout=10.0):
        numChans = self.GetTaskNumChans()
        # samplesWritten = c_long()

        # Determine the correct write function to call based on dtype and task type
        fName = "Write"
        tt = self.taskType()
        if tt == PyDAQmx.Val_AO:
            if data.dtype == np.float64:
                fName += "Analog"
            elif data.dtype in [np.int16, np.uint16]:
                fName += "Binary"
            else:
                raise Exception(
                    "dtype %s not allowed for AO channels (must be float64, int16, or uint16)" % str(data.dtype)
                )
        elif tt == PyDAQmx.Val_DO:
            if data.dtype in [np.uint8, np.uint16, np.uint32]:
                fName += "Digital"
            else:
                raise Exception(
                    "dtype %s not allowed for DO channels (must be uint8, uint16, or uint32)" % str(data.dtype)
                )
        else:
            raise Exception("write() not implemented for this task type (%s)" % chTypes[tt])

        fName += dataTypeConversions[data.dtype.descr[0][1]]

        nPts = getattr(self, fName)(data.size // numChans, False, timeout, PyDAQmx.Val_GroupByChannel, data, None)
        return nPts

    def absChannelName(self, n):
        parts = n.lstrip("/").split("/")
        devs = self.GetTaskDevices().split(", ")
        if parts[0] not in devs:
            if len(devs) != 1:
                raise Exception("Cannot determine device to prepend on channel '%s'" % n)
            parts = [devs[0]] + parts
        return "/" + "/".join(parts)

    def taskType(self):
        # print "taskType:"
        ch = self.GetTaskChannels().split(", ")
        # print ch
        ch = self.absChannelName(ch[0])
        # print "First task channel:", ch
        return self.GetChanType(ch)

    def isInputTask(self):
        return self.taskType() in [PyDAQmx.Val_AI, PyDAQmx.Val_DI]

    def isOutputTask(self):
        return self.taskType() in [PyDAQmx.Val_AO, PyDAQmx.Val_DO]
