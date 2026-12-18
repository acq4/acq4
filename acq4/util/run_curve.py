"""The curve a task dock draws for a run's trace: a fixed-size envelope of the settled data while the
run is live, then the final data."""

import numpy as np
from pyqtgraph import mkPen

PEN = mkPen(200, 200, 200)
ENVELOPE_BINS = 2000  # TraceEnvelope's default bin count: about the width of a wide plot in pixels


class TraceEnvelope:
    """Min/max envelope of a trace that settles from its first sample on, in a fixed number of bins
    spanning the whole record.

    update() folds in only the samples settled since its previous call.

    Parameters
    ----------
    time : ndarray
        The whole record's sample times.
    nBins : int
        The number of bins; a record shorter than this gets a bin per sample.

    Attributes
    ----------
    x, y : ndarray
        The curve to plot: two points per bin whatever the record length, the bin's max at its
        first sample's time and its min at its last sample's time; y is NaN for bins with no
        settled samples.
    """

    def __init__(self, time, nBins=ENVELOPE_BINS):
        n = len(time)
        nBins = min(nBins, n)
        self._starts = (np.arange(nBins) * n) // nBins  # each bin's first sample
        self.x = np.empty(2 * nBins)
        self.x[0::2] = time[self._starts]
        self.x[1::2] = time[np.append(self._starts[1:], n) - 1]
        self.y = np.full(2 * nBins, np.nan)
        self._nFolded = 0  # samples folded in so far

    def update(self, data, nSettled):
        """Fold the samples of *data* settled since the previous call into the envelope.

        Parameters
        ----------
        data : ndarray
            The whole record; only its settled samples not yet folded in are read.
        nSettled : int
            The number of settled samples at the start of *data*; never less than at the previous
            call.
        """
        start = self._nFolded
        if nSettled <= start:
            return
        first, last = np.searchsorted(self._starts, [start, nSettled - 1], side='right') - 1
        cuts = self._starts[first:last + 1] - start  # each touched bin's first new sample, in seg
        cuts[0] = 0
        seg = data[start:nSettled]
        ymax = self.y[0::2][first:last + 1]
        np.fmax(ymax, np.maximum.reduceat(seg, cuts), out=ymax)
        ymin = self.y[1::2][first:last + 1]
        np.fmin(ymin, np.minimum.reduceat(seg, cuts), out=ymin)
        self._nFolded = nSettled


class RunCurve:
    """The curve of the current run's trace in a plot: the TraceEnvelope of its settled data while
    the run is live, then its final data at full resolution.

    Each run gets a new curve; curves with final data stay in the plot until it is cleared.

    Parameters
    ----------
    plot : PlotWidget or PlotItem
        The plot to draw in.
    """

    def __init__(self, plot):
        self._plot = plot
        self._curve = None  # the current run's curve, until its final data arrive
        self._envelope = None  # the current run's TraceEnvelope

    def showSettled(self, time, data, nSettled, params):
        """Plot the envelope of the first *nSettled* samples of *data* on the current run's curve.

        Parameters
        ----------
        time : ndarray
            The whole record's sample times.
        data : ndarray
            The whole record; samples past *nSettled* are not read.
        nSettled : int
            The number of settled samples at the start of *data*.
        params : dict
            The run's sequence parameters, passed to the plot with a new curve.
        """
        if self._envelope is None:
            self._envelope = TraceEnvelope(time)
        self._envelope.update(data, nSettled)
        self._setData(self._envelope.x, self._envelope.y, params)

    def showFinal(self, time, data, params):
        """Plot the run's final data on its curve; the next run gets a new curve.

        Parameters
        ----------
        time : ndarray
            The sample times.
        data : ndarray
            The final data.
        params : dict
            The run's sequence parameters, passed to the plot with a new curve.
        """
        self._setData(time, data, params)
        self._curve = None
        self._envelope = None

    def discard(self):
        """Remove the current run's curve, which has no final data, and forget its envelope."""
        if self._curve is not None:
            self._plot.removeItem(self._curve)  # no-op if the plot was cleared
        self._curve = None
        self._envelope = None

    def _setData(self, x, y, params):
        """Set the current run's curve to (*x*, *y*), adding it to the plot first if it has none."""
        if self._curve is None:
            self._curve = self._plot.plot(x=x, y=y, pen=PEN, params=params)
        else:
            self._curve.setData(x=x, y=y)
