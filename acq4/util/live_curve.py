"""The curve a task dock shows for a running task's settled data until the final plot replaces it."""

from pyqtgraph import mkPen

from acq4.util import Qt

LIVE_PEN = mkPen(200, 200, 200)


class LiveCurve:
    """Shows the settled prefix of a running task's trace in *plot* (a PlotWidget, or a PlotItem in
    a scene).

    While the curve is shown, an auto-ranging x axis is held at the whole record's time span, so
    the growing curve neither rescales the axis nor triggers an extra repaint on every update.
    """

    def __init__(self, plot):
        self._plot = plot
        self.curve = None
        self._holdsXRange = False

    def show(self, x, y, nSettled, params):
        """Plot the first *nSettled* samples of (*x*, *y*), creating the curve on first use.

        *x* spans the whole record, settled or not.
        """
        if self.curve is None:
            self.curve = self._plot.plot(pen=LIVE_PEN, params=params)
            self.curve.setDownsampling(auto=True, method='peak')
            self.curve.setClipToView(True)
            vb = self._plot.getViewBox()
            if vb.autoRangeEnabled()[0]:
                vb.setXRange(x[0], x[-1])  # disables x auto-range until _releaseXRange
                self._holdsXRange = True
        self.curve.setData(x[:nSettled], y[:nSettled])
        # the scene's queued dirty-item processing turns the change into a widget repaint request,
        # which a RepaintThrottle running this then delivers and counts as the paint's cost
        Qt.QCoreApplication.sendPostedEvents(self.curve.scene(), Qt.QEvent.MetaCall)

    def remove(self):
        """Take the curve off the plot, if it is shown."""
        if self.curve is not None:
            self._plot.removeItem(self.curve)
            self.curve = None
        self._releaseXRange()

    def forget(self):
        """Drop the curve without touching the plot's items, for when the plot was cleared."""
        self.curve = None
        self._releaseXRange()

    def _releaseXRange(self):
        if self._holdsXRange:
            self._holdsXRange = False
            self._plot.getViewBox().enableAutoRange(x=True)
