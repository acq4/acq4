"""Per-channel NI-DAQ result processing (downsampling), computed incrementally while the record is acquired."""

import logging
from typing import NamedTuple, Optional

import numpy as np

from acq4.drivers.nidaq.SuperTask import RAW_DTYPES
from acq4.util.partial_results import SettleSpec

_defaultLogger = logging.getLogger(__name__)


def checkCommand(cmd):
    """Raise ValueError if DAQ task command *cmd* requests filtering or non-integer downsampling.

    'filterMethod' and 'denoiseMethod' may be absent or 'None'.
    """
    for key in ('filterMethod', 'denoiseMethod'):
        method = cmd.get(key, 'None')
        if method != 'None':
            raise ValueError(
                f"DAQ task command requests {key}={method!r}, but filtering was removed from the NI-DAQ "
                "device; filter the data downstream"
            )
    ds = cmd.get('downsample', 1)
    if ds > 1 and ds != int(ds):
        raise ValueError(f"DAQ downsampling must be a whole number (got {ds!r})")


def binSize(cmd):
    """Return the number of input samples per output sample for DAQ task command *cmd*."""
    ds = cmd.get('downsample', 1)
    return int(ds) if ds > 1 else 1


def meanDownsample(data, ds):
    """Return the mean of each complete bin of *ds* samples of 1-D *data*; a trailing partial bin is dropped."""
    n = data.shape[0] // ds
    return data[: n * ds].reshape(n, ds).mean(axis=1)


def _sameArray(a, b):
    if a.dtype != b.dtype or a.shape != b.shape:
        return False
    return np.array_equal(a, b, equal_nan=a.dtype.kind in 'fc')


class ChannelLayout(NamedTuple):
    """What a device task needs to know about one DAQ channel's getData() output."""

    numOutput: int  # number of output samples
    rate: float  # output sample rate (Hz)
    dtype: np.dtype
    settleSpec: Optional[SettleSpec]  # None for output channels: settled before the run starts


class DaqChannelAccumulator:
    """One channel's getData() output, settled progressively while the task acquires it.

    Settled values are final: getData() computes the rest with the same code and never rewrites them.

    Attributes:
        channel: absolute channel name.
        chanType: 'ai', 'ao', 'di' or 'do'.
        numOutput: length of output.
        outputRate: output sample rate (Hz).
        output: 1-D array; output[:nSettled] holds final values. Input channels get a new array
            at each reset(), output channels at each setOutputWaveform().
        nSettled: settled output samples; never decreases within a run. Set after the values it
            covers are written, so output[:nSettled] may be read from another thread.
        settleDepth: input samples behind the acquisition edge at which output settles.
        settleSpec: SettleSpec for settleDepth.

    Output channels (ao/do) are settled by setOutputWaveform(); input channels by update().
    *cmd* must pass checkCommand().
    """

    def __init__(self, channel, chanType, cmd, logger=None):
        """*cmd* is the DAQ task command (rate, numPts, downsample)."""
        self.channel = channel
        self.chanType = chanType
        self.isInput = chanType in ('ai', 'di')
        self._logger = logger if logger is not None else _defaultLogger
        self._numInput = int(cmd['numPts'])
        rate = cmd['rate']
        ds = cmd.get('downsample', 1)
        self._dsCmd = ds  # as given; recorded in the result info
        self._ds = binSize(cmd)
        if self._ds == 1:
            self._method = None
        else:
            self._method = 'subsample' if chanType in ('di', 'do') else 'mean'
        self.numOutput = self._outputCount(self._numInput)
        self.outputRate = rate / ds if ds > 1 else rate

        if not self.isInput:
            self.settleDepth, reason = 0, "output waveform"
        elif self._method == 'mean':
            self.settleDepth, reason = self._ds - 1, f"{self._ds}x mean downsampling"
        else:
            self.settleDepth, reason = 0, ""
        self.settleSpec = SettleSpec(self.settleDepth / rate, reason)

        self.reset()

    def layout(self):
        """Return this channel's ChannelLayout. For output channels, valid once setOutputWaveform() ran."""
        return ChannelLayout(
            self.numOutput,
            self.outputRate,
            self.output.dtype,
            self.settleSpec if self.isInput else None,
        )

    def _outputCount(self, nIn):
        """Return the number of output samples computable from the first *nIn* input samples."""
        if self._method == 'mean':
            return nIn // self._ds
        if self._method == 'subsample':
            return -(-nIn // self._ds)
        return nIn

    def _compute(self, raw, j0, j1):
        """Return output samples [j0, j1) from *raw*, which holds at least the input they need."""
        ds = self._ds
        if self._method == 'mean':
            return meanDownsample(raw[j0 * ds : j1 * ds], ds)
        if self._method == 'subsample':
            return raw[j0 * ds : j1 * ds : ds]
        return raw[j0:j1]

    def reset(self):
        """Start a new run: discard settled values."""
        self._finalized = False
        self.nSettled = 0
        if self.isInput:
            probe = np.zeros((1, self._ds), dtype=RAW_DTYPES[self.chanType])
            dtype = probe.mean(axis=1).dtype if self._method == 'mean' else probe.dtype
            self.output = np.empty(self.numOutput, dtype=dtype)
        else:
            self.output = None  # until setOutputWaveform()

    def _checkLength(self, data):
        if data.shape != (self._numInput,):
            raise ValueError(
                f"{self.channel}: expected {self._numInput} samples, got shape {data.shape}"
            )

    def setOutputWaveform(self, waveform):
        """Fill output from the full *waveform* written to this output channel and mark it all settled."""
        waveform = np.asarray(waveform)
        self._checkLength(waveform)
        self.output = np.array(self._compute(waveform, 0, self.numOutput))
        self.nSettled = self.numOutput

    def update(self, raw, nAcquired):
        """Settle the output computable from raw input up to sample *nAcquired*.

        *raw* is the channel's full-length raw buffer. Called on the DAQ reader thread with
        non-decreasing *nAcquired*. No-op for output channels and once finalized.
        """
        if self._finalized or not self.isInput:
            return
        self._advance(raw, nAcquired)

    def _advance(self, raw, nAcquired):
        """Compute and settle output samples from nSettled up to what *nAcquired* inputs allow."""
        j0 = self.nSettled
        j1 = self._outputCount(min(int(nAcquired), self._numInput))
        if j1 <= j0:
            return
        self._checkLength(raw)
        self.output[j0:j1] = self._compute(raw, j0, j1)
        self.nSettled = j1

    def finalize(self, res):
        """Return getData()'s result from SuperTask.getResult(channel)'s *res*, and settle all of output.

        Input channels: computes only the unsettled rest of output from res['data'] (the raw buffer).
        Output channels: settles from res['data'] if not yet settled, else raises RuntimeError if
        it differs from what was settled. *res* is updated in place; its 'data' becomes output.
        Safe to call more than once.
        """
        raw = res['data']
        if self.isInput:
            self._checkLength(raw)
            self._advance(raw, self._numInput)
        elif self.output is None:
            self.setOutputWaveform(raw)
        else:
            self._checkLength(raw)
            if not _sameArray(self._compute(raw, 0, self.numOutput), self.output):
                msg = f"Waveform of output channel {self.channel} changed after its partial result was settled"
                self._logger.error(msg)
                raise RuntimeError(msg)
        self._finalized = True

        info = res['info']
        if self._method is not None:
            info['downsampling'] = self._dsCmd
            info['downsampleMethod'] = self._method
            info['rate'] = info['rate'] / self._dsCmd
        info['numPts'] = self.output.shape[0]
        res['data'] = self.output
        return res
