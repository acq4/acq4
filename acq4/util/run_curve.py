"""The curve a task dock draws for a run's trace: the settled samples while the run is live, then
the final data.
"""

import numpy as np
from pyqtgraph import mkPen

PEN = mkPen(200, 200, 200)


class RunCurve:
    """The curve of the current run's trace in a plot: its settled samples while the run is live,
    then its final data, on one curve.

    Each run gets a new curve; curves with final data stay in the plot until it is cleared. Each
    curve draws large traces with pyqtgraph's peak auto-downsampling and clip-to-view, so the
    painted path costs about the view's width. Each showSettled() call still makes pyqtgraph process
    every settled sample (bounds and downsampling), so a repaint's cost grows with the settled part
    of the record; the caller's repaint rate limit bounds how often that is paid. While the run is
    live, the view's x range is held at the whole record's span, if x auto-range was on, so the view
    does not rescale as samples settle; x auto-range is turned back on when the final data arrive or
    the curve is discarded, unless the user changed the x range meanwhile.

    Parameters
    ----------
    plot : PlotWidget or PlotItem
        The plot to draw in.
    """

    def __init__(self, plot):
        self._plot = plot
        self._curve = None  # the current run's curve, until its final data arrive
        self._heldXRange = None  # the view's x range showSettled() set for the live run, while held

    def showSettled(self, time, data, nSettled, params):
        """Plot the first *nSettled* samples of *data* on the current run's curve, as views, not
        copies.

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
        view = self._plot.getViewBox()
        if self._heldXRange is None and view.autoRangeEnabled()[0]:
            view.setXRange(time[0], time[-1])  # turns x auto-range off
            self._heldXRange = list(view.viewRange()[0])
        self._setData(time[:nSettled], data[:nSettled], params)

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
        self._releaseXRange()

    def discard(self):
        """Remove the current run's curve, which has no final data."""
        if self._curve is not None:
            self._plot.removeItem(self._curve)  # no-op if the plot was cleared
        self._curve = None
        self._releaseXRange()

    def _releaseXRange(self):
        """Turn x auto-range back on if showSettled() turned it off for the run and the x range is
        still the one it set.
        """
        if self._heldXRange is None:
            return
        view = self._plot.getViewBox()
        if np.allclose(view.viewRange()[0], self._heldXRange):  # else the user zoomed or panned
            view.enableAutoRange(x=True)
        self._heldXRange = None

    def _setData(self, x, y, params):
        """Set the current run's curve to (*x*, *y*), adding it to the plot first if it has none."""
        if self._curve is None:
            self._curve = self._plot.plot(x=x, y=y, pen=PEN, params=params)
            # after plot(), which gives the curve the plot's own downsampling and clipping settings
            self._curve.setDownsampling(auto=True, method='peak')
            self._curve.setClipToView(True)
        else:
            self._curve.setData(x=x, y=y)
