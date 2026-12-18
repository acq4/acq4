"""Per-channel NI-DAQ result processing (downsampling), computed incrementally while the record is acquired."""

from typing import NamedTuple

import numpy as np

from acq4.drivers.nidaq.SuperTask import RAW_DTYPES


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


def binMeans(data, ds):
    """Return the mean of each complete bin of *ds* samples of 1-D *data*; a trailing partial bin is dropped."""
    n = data.shape[0] // ds
    return data[: n * ds].reshape(n, ds).mean(axis=1)


class ChannelLayout(NamedTuple):
    """What a device task needs to know about one DAQ channel's getData() output."""

    numOutput: int  # number of output samples
    rate: float  # output sample rate (Hz)
    dtype: np.dtype


class DaqChannelAccumulator:
    """One channel's getData() output, settled progressively while the task acquires it.

    Settled values are final: getData() computes the rest with the same code and never rewrites them.
    Output channels (ao/do) are settled by setOutputWaveform(); input channels by update().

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
        1-D; output[:nSettled] holds final values. Output channels get a new array at each
        setOutputWaveform(). Input channels get a new array at each reset() when downsampling;
        without downsampling, output is the run's raw buffer itself, bound by update() or
        settleAndFill().
    nSettled : int
        Settled output samples; never decreases within a run. Set after the values it covers are
        written, so output[:nSettled] may be read from another thread.
    """

    def __init__(self, channel, chanType, cmd):
        self.channel = channel
        self.isInput = chanType in ('ai', 'di')
        self._numInput = int(cmd['numPts'])
        rate = cmd['rate']
        self._ds = binSize(cmd)
        if self._ds == 1:
            self._method = None
        else:
            self._method = 'subsample' if chanType in ('di', 'do') else 'mean'
        self.numOutput = self._outputCount(self._numInput)
        self.outputRate = rate / self._ds

        self._dtype = None  # input channels' output dtype
        if self.isInput:
            probe = np.zeros((1, self._ds), dtype=RAW_DTYPES[chanType])
            self._dtype = probe.mean(axis=1).dtype if self._method == 'mean' else probe.dtype

        self.reset()

    def layout(self):
        """Return this channel's ChannelLayout. For output channels, valid once setOutputWaveform() ran."""
        dtype = self._dtype if self.isInput else self.output.dtype
        return ChannelLayout(self.numOutput, self.outputRate, dtype)

    def _outputCount(self, nIn):
        """Return the number of output samples computable from the first *nIn* input samples."""
        if self._method == 'mean':
            return nIn // self._ds
        if self._method == 'subsample':
            return -(-nIn // self._ds)
        return nIn

    def _outputSamples(self, raw, j0, j1):
        """Return output samples [j0, j1) from *raw*, which holds at least the input they need."""
        ds = self._ds
        if self._method == 'mean':
            return binMeans(raw[j0 * ds : j1 * ds], ds)
        if self._method == 'subsample':
            return raw[j0 * ds : j1 * ds : ds]
        return raw[j0:j1]

    def reset(self):
        """Start a new run: discard settled values."""
        self.nSettled = 0
        if not self.isInput:
            self.output = None  # until setOutputWaveform()
        elif self._method is None:
            self.output = np.empty(0, dtype=self._dtype)  # until update() binds the raw buffer
        else:
            self.output = np.empty(self.numOutput, dtype=self._dtype)

    def _checkLength(self, data):
        """Raise ValueError unless *data* is 1-D and as long as the run's input record."""
        if data.shape != (self._numInput,):
            raise ValueError(
                f"{self.channel}: expected {self._numInput} samples, got shape {data.shape}"
            )

    def setOutputWaveform(self, waveform):
        """Fill output from the full *waveform* written to this output channel and mark it all settled."""
        waveform = np.asarray(waveform)
        self._checkLength(waveform)
        self.output = np.array(self._outputSamples(waveform, 0, self.numOutput))
        self.nSettled = self.numOutput

    def update(self, raw, nRead):
        """Settle the output computable from input channel *raw* up to sample *nRead*.

        *raw* is the channel's full-length raw buffer for this run (ValueError otherwise). Called
        with non-decreasing *nRead*.
        """
        self._checkLength(raw)
        j0 = self.nSettled
        j1 = self._outputCount(min(int(nRead), self._numInput))
        if j1 <= j0:
            return
        if self._method is None:
            self.output = raw
        else:
            self.output[j0:j1] = self._outputSamples(raw, j0, j1)
        self.nSettled = j1

    def settleAndFill(self, res):
        """Settle all of output, and turn SuperTask.getResult(channel)'s *res* into getData()'s result in place.

        Input channels: computes only the unsettled rest of output from res['data'] (the raw
        buffer). Output channels were settled before the run. res['data'] becomes output and
        res['info'] gets the output's numPts and downsampling. Safe to call more than once.

        Parameters
        ----------
        res : dict
            {'data': ndarray, 'info': dict}, as SuperTask.getResult(channel) returns.

        Returns
        -------
        dict
            *res*, updated.
        """
        if self.isInput:
            self.update(res['data'], self._numInput)
        info = res['info']
        if self._method is not None:
            info['downsampling'] = self._ds
            info['downsampleMethod'] = self._method
            info['rate'] = self.outputRate
        info['numPts'] = self.numOutput
        res['data'] = self.output
        return res
