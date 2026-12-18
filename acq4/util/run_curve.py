"""The curve a task dock draws for a run's trace: the settled samples while the run is live, then the
final data."""

from pyqtgraph import mkPen

PEN = mkPen(200, 200, 200)


class RunCurve:
    """The curve of the current run's trace in a plot: its settled samples while the run is live, then
    its final data, on one curve.

    Each run gets a new curve; curves with final data stay in the plot until it is cleared. The plot
    draws large traces with its own peak downsampling and clip-to-view. While the run is live, the
    view's x range is held at the whole record's span, if x auto-range was on, so the view does not
    rescale as samples settle; x auto-range is turned back on when the final data arrive or the
    curve is discarded.

    Parameters
    ----------
    plot : PlotWidget or PlotItem
        The plot to draw in.
    """

    def __init__(self, plot):
        self._plot = plot
        self._curve = None  # the current run's curve, until its final data arrive
        self._holdsXRange = False  # True while the live curve holds the view's x range

    def showSettled(self, time, data, nSettled, params):
        """Plot the first *nSettled* samples of *data* on the current run's curve, as views, not copies.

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
        if not self._holdsXRange and view.autoRangeEnabled()[0]:
            view.setXRange(time[0], time[-1])  # turns x auto-range off
            self._holdsXRange = True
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
        """Turn x auto-range back on if showSettled() turned it off for the run."""
        if self._holdsXRange:
            self._plot.getViewBox().enableAutoRange(x=True)
            self._holdsXRange = False

    def _setData(self, x, y, params):
        """Set the current run's curve to (*x*, *y*), adding it to the plot first if it has none."""
        if self._curve is None:
            self._curve = self._plot.plot(x=x, y=y, pen=PEN, params=params)
        else:
            self._curve.setData(x=x, y=y)
