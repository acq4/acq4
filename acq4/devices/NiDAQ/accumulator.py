"""Per-channel NI-DAQ result processing (downsampling), computed incrementally while the record is
acquired.
"""

from typing import NamedTuple

import numpy as np
import pyqtgraph as pg

from acq4.drivers.nidaq.SuperTask import RAW_DTYPES


def checkCommand(cmd):
    """Raise ValueError if DAQ task command *cmd* requests filtering or non-integer downsampling.

    'filterMethod' and 'denoiseMethod' may be absent or 'None'.
    """
    for key in ('filterMethod', 'denoiseMethod'):
        method = cmd.get(key, 'None')
        if method != 'None':
            raise ValueError(
                f"DAQ task command requests {key}={method!r}, but filtering was removed from the"
                " NI-DAQ device; filter the data downstream"
            )
    ds = cmd.get('downsample', 1)
    if ds > 1 and ds != int(ds):
        raise ValueError(f"DAQ downsampling must be a whole number (got {ds!r})")


def binSize(cmd):
    """Return the number of input samples per output sample for DAQ task command *cmd*."""
    ds = cmd.get('downsample', 1)
    return int(ds) if ds > 1 else 1


def _downsampleMethod(chanType, ds):
    """Return how a *chanType* ('ai', 'ao', 'di', 'do') channel is downsampled by *ds* samples per
    bin.

    None when *ds* is 1, 'subsample' (every ds-th sample) for digital channels, 'mean' (bin means)
    for analog ones.
    """
    if ds == 1:
        return None
    return 'subsample' if chanType in ('di', 'do') else 'mean'


def _outputCount(nIn, method, ds):
    """Return the number of output samples *method* computes from the first *nIn* input samples."""
    if method == 'mean':
        return nIn // ds
    if method == 'subsample':
        return -(-nIn // ds)
    return nIn


def _outputSamples(raw, j0, j1, method, ds):
    """Return output samples [j0, j1) computed by *method* from *raw*, which holds at least the
    input they need.
    """
    if method == 'mean':
        return pg.downsample(raw[j0 * ds : j1 * ds], ds)
    if method == 'subsample':
        return raw[j0 * ds : j1 * ds : ds]
    return raw[j0:j1]


def downsampleWaveform(waveform, chanType, ds):
    """Return *waveform* downsampled as a *chanType* DAQ channel's getData() downsamples it by *ds*.

    Parameters
    ----------
    waveform : array
        1-D, one value per DAQ sample.
    chanType : str
        'ai', 'ao', 'di' or 'do'.
    ds : int
        Input samples per output sample, as the DAQ result info's 'downsampling'.

    Returns
    -------
    ndarray
        As long as the channel's getData() 'data' for a record of len(waveform) samples.
    """
    waveform = np.asarray(waveform)
    method = _downsampleMethod(chanType, ds)
    return _outputSamples(waveform, 0, _outputCount(len(waveform), method, ds), method, ds)


class ChannelLayout(NamedTuple):
    """What a device task needs to know about one DAQ channel's getData() output."""

    numOutput: int  # number of output samples
    rate: float  # output sample rate (Hz)
    dtype: np.dtype


class DaqChannelAccumulator:
    """One channel's getData() output, settled progressively while the task acquires it.

    Settled values are final: getData() computes the rest with the same code and never rewrites
    them. Output channels (ao/do) are settled by setOutputWaveform(); input channels by update().
    One accumulator serves one run: NiDAQ.Task.addChannel() makes a new one for each.

    Parameters
    ----------
    channel : str
        The absolute channel name.
    chanType : str
        'ai', 'ao', 'di' or 'do'.
    cmd : dict
        The DAQ task command (rate, numPts, downsample); must pass checkCommand().

    Attributes
    ----------
    channel : str
        The absolute channel name.
    isInput : bool
        True for input channels (ai/di).
    numOutput : int
        Length of output.
    outputRate : float
        Output sample rate (Hz).
    output : ndarray
        1-D; output[:nSettled] holds final values. Output channels: set by setOutputWaveform(), a
        view of the written waveform unless mean-downsampled. Input channels: a new array when
        downsampling; without downsampling, the run's raw buffer itself, bound by update() or
        settleAndFill().
    nSettled : int
        Settled output samples; never decreases within a run, except when settleAndFill() cuts
        an early-stopped run short.
    """

    def __init__(self, channel, chanType, cmd):
        self.channel = channel
        self.isInput = chanType in ('ai', 'di')
        self._numInput = int(cmd['numPts'])
        rate = cmd['rate']
        self._ds = binSize(cmd)
        self._method = _downsampleMethod(chanType, self._ds)
        self.numOutput = _outputCount(self._numInput, self._method, self._ds)
        self.outputRate = rate / self._ds

        # input channels' output dtype: the raw one, as mean-binning (ai only) keeps float64
        self._dtype = RAW_DTYPES[chanType] if self.isInput else None

        self.nSettled = 0
        if not self.isInput:
            self.output = None  # until setOutputWaveform()
        elif self._method is None:
            self.output = np.empty(0, dtype=self._dtype)  # until update() binds the raw buffer
        else:
            self.output = np.empty(self.numOutput, dtype=self._dtype)

    def layout(self):
        """Return this channel's ChannelLayout. For output channels, valid once setOutputWaveform()
        ran.
        """
        dtype = self._dtype if self.isInput else self.output.dtype
        return ChannelLayout(self.numOutput, self.outputRate, dtype)

    def setOutputWaveform(self, waveform):
        """Set output from the full *waveform* written to this output channel and mark it all
        settled.

        Without mean-downsampling, output is a view of *waveform*, which must not change afterwards.
        """
        waveform = np.asarray(waveform)
        if waveform.shape != (self._numInput,):
            raise ValueError(
                f"{self.channel}: expected {self._numInput} samples, got shape {waveform.shape}"
            )
        self.output = _outputSamples(waveform, 0, self.numOutput, self._method, self._ds)
        self.nSettled = self.numOutput

    def update(self, raw, nRead):
        """Settle the output computable from input channel *raw* up to sample *nRead*.

        *raw* is the channel's full-length raw buffer for this run. Called with non-decreasing
        *nRead*.
        """
        j0 = self.nSettled
        j1 = _outputCount(min(int(nRead), self._numInput), self._method, self._ds)
        if j1 <= j0:
            return
        if self._method is None:
            self.output = raw
        else:
            self.output[j0:j1] = _outputSamples(raw, j0, j1, self._method, self._ds)
        self.nSettled = j1

    def settleAndFill(self, res):
        """Settle all of output, and turn SuperTask.getResult(channel)'s *res* into getData()'s
        result in place.

        Input channels: computes only the unsettled rest of output from res['data'] (the raw
        buffer). Output channels were settled before the run. res['data'] becomes output and
        res['info'] gets the output's numPts and downsampling. Safe to call more than once.

        If res['info'] has 'stoppedEarly', res['data'] holds only the samples acquired; output is
        cut to the samples computable from them, and nSettled lowered to match. The values kept
        are unchanged.

        Parameters
        ----------
        res : dict
            {'data': ndarray, 'info': dict}, as SuperTask.getResult(channel) returns.

        Returns
        -------
        dict
            *res*, updated.
        """
        info = res['info']
        if info.get('stoppedEarly', False):
            nIn = len(res['data'])
            nOut = _outputCount(nIn, self._method, self._ds)
        else:
            nIn, nOut = self._numInput, self.numOutput
        if self.isInput:
            self.update(res['data'], nIn)
        if nOut < len(self.output):
            self.output = self.output[:nOut]
            self.nSettled = nOut
        if self._method is not None:
            info['downsampling'] = self._ds
            info['downsampleMethod'] = self._method
            info['rate'] = self.outputRate
        info['numPts'] = nOut
        res['data'] = self.output
        return res
