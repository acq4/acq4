"""Loopback check of the NI-DAQ read path on real hardware, through Manager.Task with and without
partial results.

Skipped unless PyDAQmx loads and ACQ4_RIG_LOOPBACK names wired loopback channels; it drives the
named outputs, so set it only on a rig where they are wired to nothing else. See rig_loopback.md.
"""

import os

import numpy as np
import pytest

LOOPBACK = os.environ.get('ACQ4_RIG_LOOPBACK')  # e.g. '/Dev1/ao0:/Dev1/ai0'
DIGITAL_LOOPBACK = os.environ.get(
    'ACQ4_RIG_DIGITAL_LOOPBACK'
)  # e.g. '/Dev1/port0/line0:/Dev1/port0/line1'
if not LOOPBACK:
    pytest.skip("ACQ4_RIG_LOOPBACK is not set (see rig_loopback.md)", allow_module_level=True)
try:
    from acq4.drivers.nidaq.nidaq import NIDAQ
except (ImportError, NotImplementedError, OSError) as exc:
    pytest.skip(f"PyDAQmx / NI-DAQmx not available: {exc}", allow_module_level=True)

from acq4.devices.DAQGeneric import DAQGeneric
from acq4.devices.DAQGeneric.tests.daq_task_fakes import (
    PartialRecorder,
    checkPartials,
    downsampled,
    runTask,
)
from acq4.devices.NiDAQ.nidaq import NiDAQ
from acq4.tests.task_fakes import FakeManager

RATE = 20_000.0
NPTS = 40_000  # 2 s, long enough for many partial results
INTERVAL = 0.05
ANALOG_TOLERANCE = (
    0.05  # V; loopback noise and AO/AI gain error, well below the waveform's 2 V amplitude
)


def _channels(spec):
    """Return (output, input) channel names from 'output:input'."""
    out, inp = spec.split(':')
    return out, inp


AO, AI = _channels(LOOPBACK)
DIGITAL = _channels(DIGITAL_LOOPBACK) if DIGITAL_LOOPBACK else None
DEVICE = AO.strip('/').split('/')[0]
if DEVICE not in NIDAQ.listDevices():
    pytest.skip(
        f"DAQ device {DEVICE!r} not found (have {NIDAQ.listDevices()!r})", allow_module_level=True
    )


def aoWave(n):
    """Return *n* output samples: a slow 2 V sine, smooth enough that a one-sample AO/AI lag is far
    below tolerance.
    """
    return 2.0 * np.sin(2 * np.pi * 3 * np.arange(n) / RATE)


def doWave(n):
    """Return *n* digital output samples: high and low for 1000 samples each."""
    return ((np.arange(n) // 1000) % 2).astype(float)


@pytest.fixture
def rig():
    """Return a FakeManager with the real DAQ and a DAQGeneric 'Loop' over the loopback channels."""
    dm = FakeManager()
    NiDAQ(dm, {'device': DEVICE}, 'DAQ')
    channels = {
        'Out': {'device': 'DAQ', 'channel': AO, 'type': 'ao', 'units': 'V'},
        'In': {'device': 'DAQ', 'channel': AI, 'type': 'ai', 'units': 'V'},
    }
    if DIGITAL is not None:
        channels['DOut'] = {'device': 'DAQ', 'channel': DIGITAL[0], 'type': 'do'}
        channels['DIn'] = {'device': 'DAQ', 'channel': DIGITAL[1], 'type': 'di'}
    DAQGeneric(dm, {'channels': channels}, 'Loop')
    return dm


def command(interval, ds):
    """Return a Manager.Task command for one loopback run, partial results every *interval* s (None:
    off), downsampled by *ds*.
    """
    loop = {'Out': {'command': aoWave(NPTS), 'holding': 0.0}, 'In': {'record': True}}
    if DIGITAL is not None:
        loop['DOut'] = {'command': doWave(NPTS), 'holding': 0}
        loop['DIn'] = {'record': True}
    return {
        'protocol': {'duration': NPTS / RATE, 'updateInterval': interval},
        'DAQ': {'rate': RATE, 'numPts': NPTS, 'downsample': ds},
        'Loop': loop,
    }


@pytest.mark.parametrize('ds', [1, 10])
@pytest.mark.parametrize('interval', [None, INTERVAL])
def test_loopback_reads_back_the_written_waveform(rig, interval, ds):
    rec = PartialRecorder('Loop')
    task, result = runTask(rig, command(interval, ds), rec)
    final = result['Loop']
    assert final is not None, "the DAQ result failed; see the log"
    assert final.shape[1] == len(downsampled('ai', aoWave(NPTS), ds))

    # what the inputs read is what the outputs wrote
    written, read = final['Out'].asarray(), final['In'].asarray()
    np.testing.assert_allclose(read, written, atol=ANALOG_TOLERANCE, rtol=0)
    if DIGITAL is not None:
        high = final['DOut'].asarray() != 0
        readHigh = final['DIn'].asarray() != 0
        assert np.mean(high != readHigh) < 0.01  # at most a sample of lag at each edge

    # every partial result's settled values are the final result's, and the outputs were settled
    # from the start
    if interval is None:
        assert rec.calls == []
    else:
        outputs = ('Out', 'DOut') if DIGITAL is not None else ('Out',)
        checkPartials(rec, final, outputs=outputs)
        assert any(0 < call['settled']['In'] < final.shape[1] for call in rec.calls)
