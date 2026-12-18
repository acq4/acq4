"""DAQmx call sequence of the real driver's Task.read()/readInto(), against a recording fake (no
DAQmx calls).

Without PyDAQmx installed, the driver module is imported against a stand-in PyDAQmx holding only the
constants and error classes it uses; the stand-in is not left in sys.modules.
"""

import sys
import types

import numpy as np
import pytest

from acq4.drivers.nidaq.base import DAQReadTimeout


def _standInPyDAQmx():
    """Return a module with the PyDAQmx names nidaq.py uses; values as in PyDAQmx."""
    mod = types.ModuleType("PyDAQmx")
    mod.Val_AI, mod.Val_AO, mod.Val_DI, mod.Val_DO = 10100, 10102, 10151, 10153
    mod.Val_CI, mod.Val_CO = 10131, 10132
    mod.Val_FirstSample = 10424
    mod.Val_GroupByChannel = 0
    mod.Val_GroupByScanNumber = 1

    class DAQError(Exception):
        """PyDAQmx's DAQError: a failed DAQmx call's message, error number and function name."""

        def __init__(self, mess, error, fname):
            Exception.__init__(self, f"{fname} failed: {mess}")
            self.mess, self.error, self.fname = mess, error, fname

    def errorClass(error):
        """Return the DAQError subclass PyDAQmx raises for DAQmx *error*; it takes (mess, fname)."""

        def __init__(self, mess, fname):
            DAQError.__init__(self, mess, error, fname)

        return type(f"DAQError{-error}", (DAQError,), {"__init__": __init__})

    mod.DAQError = DAQError
    errors = (-200284, -200279)  # the DAQmx errors these tests raise
    mod.DAQmxFunctions = types.SimpleNamespace(error_by_number={e: errorClass(e) for e in errors})
    return mod


try:
    import PyDAQmx
    from acq4.drivers.nidaq.nidaq import DAQMX_ERROR_SAMPLES_NOT_YET_AVAILABLE, Task
except ImportError:
    assert "acq4.drivers.nidaq.nidaq" not in sys.modules
    PyDAQmx = sys.modules["PyDAQmx"] = _standInPyDAQmx()
    try:
        from acq4.drivers.nidaq.nidaq import DAQMX_ERROR_SAMPLES_NOT_YET_AVAILABLE, Task
    finally:
        del sys.modules["PyDAQmx"]
        sys.modules.pop(
            "acq4.drivers.nidaq.nidaq", None
        )  # later imports must not get the stand-in driver


class _RecordingDriver:
    """Stands in for _NIDAQ: records each call; *responses* maps a function name to a value or
    callable.
    """

    def __init__(self, responses):
        self.calls = []
        self.responses = responses

    def __getattr__(self, name):
        """Return a stand-in for DAQmx function *name* that records its call and returns its
        response.
        """
        if name.startswith("__"):
            raise AttributeError(name)

        def fn(*args):
            """Record the call; return the response for *name*, called with *args* if callable."""
            self.calls.append((name,) + args)
            r = self.responses.get(name)
            return r(*args) if callable(r) else r

        return fn

    def names(self):
        """Return the names of the recorded calls, without the ClearTask of a deleted task."""
        return [c[0] for c in self.calls if c[0] != "ClearTask"]


def _task(chanType=PyDAQmx.Val_AI, numChans=2, read=None, sampsPerChan=None):
    """Return (driver Task, its recording driver) for a task of *numChans* channels of *chanType*;
    *read* answers its reads.
    """
    drv = _RecordingDriver(
        {
            "GetTaskNumChans": numChans,
            "GetTaskChannels": ", ".join(f"Dev1/ai{i}" for i in range(numChans)),
            "GetTaskDevices": "Dev1",
            "GetChanType": chanType,
            "GetSampQuantSampPerChan": sampsPerChan,
            "ReadAnalogF64": read,
            "ReadDigitalU32": read,
        }
    )
    task = Task.__new__(Task)  # skip CreateTask
    task.nidaq = drv
    task.handle = "H"
    return task, drv


def _fill(handle, n, timeout, fillMode, arr, size, sampsRead):
    """A DAQmx read stand-in: fill *arr* with 0, 1, 2, ..."""
    arr[...] = np.arange(arr.size).reshape(arr.shape)


def test_readInto_reads_by_scan_at_offset_into_caller_buffer():
    task, drv = _task(read=_fill)
    raw = np.zeros((100, 2))
    out = raw[10:14]
    task.readInto(out, 10, 0.1)

    assert drv.names() == [
        "GetTaskNumChans",
        "GetTaskChannels",
        "GetTaskDevices",
        "GetChanType",
        "SetReadRelativeTo",
        "SetReadOffset",
        "ReadAnalogF64",
    ]
    calls = {c[0]: c[1:] for c in drv.calls}
    assert calls["SetReadRelativeTo"] == ("H", PyDAQmx.Val_FirstSample)
    assert calls["SetReadOffset"] == ("H", 10)
    h, n, timeout, fillMode, arr, size, sampsRead = calls["ReadAnalogF64"]
    assert (h, n, timeout, fillMode, size, sampsRead) == (
        "H",
        4,
        0.1,
        PyDAQmx.Val_GroupByScanNumber,
        8,
        None,
    )
    assert arr is out
    np.testing.assert_array_equal(raw[10:14], np.arange(8).reshape(4, 2))


def test_readInto_uses_digital_read_for_uint32():
    task, drv = _task(chanType=PyDAQmx.Val_DI, numChans=1, read=_fill)
    task.readInto(np.zeros((5, 1), dtype=np.uint32), 0, 0.1)
    assert drv.names()[-1] == "ReadDigitalU32"


def test_readInto_maps_samples_not_available_to_DAQReadTimeout():
    timeoutError = PyDAQmx.DAQmxFunctions.error_by_number[DAQMX_ERROR_SAMPLES_NOT_YET_AVAILABLE]

    def read(*args):
        raise timeoutError("not yet", "DAQmxReadAnalogF64")

    task, drv = _task(read=read)
    with pytest.raises(DAQReadTimeout):
        task.readInto(np.zeros((4, 2)), 0, 0.1)


def test_readInto_passes_other_DAQ_errors_through():
    otherError = PyDAQmx.DAQmxFunctions.error_by_number[-200279]

    def read(*args):
        raise otherError("overflow", "DAQmxReadAnalogF64")

    task, drv = _task(read=read)
    with pytest.raises(otherError):
        task.readInto(np.zeros((4, 2)), 0, 0.1)


@pytest.mark.parametrize("out", [np.zeros((2, 8))[:, ::2], np.zeros((4, 3)), np.zeros(8)])
def test_readInto_rejects_bad_buffers_before_reading(out):
    task, drv = _task(read=_fill)
    with pytest.raises(ValueError):
        task.readInto(out, 0, 0.1)
    assert not any(name.startswith(("Read", "SetRead")) for name in drv.names())


def test_read_call_sequence_unchanged():
    task, drv = _task(read=_fill, sampsPerChan=6)
    buf, _ = task.read()
    assert buf.shape == (2, 6)
    assert drv.names() == [
        "GetSampQuantSampPerChan",
        "GetTaskNumChans",
        "GetTaskChannels",
        "GetTaskDevices",
        "GetChanType",
        "SetReadRelativeTo",
        "SetReadOffset",
        "ReadAnalogF64",
    ]
    calls = {c[0]: c[1:] for c in drv.calls}
    assert calls["SetReadOffset"] == ("H", 0)
    h, n, timeout, fillMode, arr, size, sampsRead = calls["ReadAnalogF64"]
    assert (n, timeout, fillMode, size, sampsRead) == (
        6,
        10.0,
        PyDAQmx.Val_GroupByChannel,
        12,
        None,
    )
    assert arr is buf
