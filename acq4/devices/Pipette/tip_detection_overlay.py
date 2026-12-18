"""Briefly draws an ML tip detection (masks, tip box, tip) over the Camera window, then fades it out.

Every array in a detection result is indexed like the frame's data, so items are mapped
to global coordinates by the frame's own transform.
"""

import time
import weakref

import numpy as np

import pyqtgraph as pg
from acq4.util import Qt
from pyqtgraph import ImageItem

OVERLAY_DURATION = 10.0  # seconds from appearing to leaving the scene
_HOLD_FRACTION = 0.3
_FADE_INTERVAL_MS = 50
_MASK_ALPHA = 140
_TIP_MARKER_PX = 6
_Z_VALUE = 4000


def _probabilityImage(probability, rgb):
    probability = np.clip(np.asarray(probability, dtype=float), 0.0, 1.0)
    rgba = np.zeros(probability.shape + (4,), dtype=np.ubyte)
    rgba[..., :3] = rgb
    rgba[..., 3] = np.round(probability * _MASK_ALPHA).astype(np.ubyte)
    return rgba


class TipDetectionOverlay(pg.ItemGroup):
    """One detection's drawing, grouped so that fading and removal act on one item.

    Items not present in the result (e.g. the default model's, which has no masks) are None.
    """

    def __init__(self, frame, result):
        pg.ItemGroup.__init__(self)
        self._frame = frame
        self._win = None
        self._startTime = None
        self._timer = Qt.QTimer(self)
        self._timer.timeout.connect(self._fadeStep)
        self.setZValue(_Z_VALUE)

        tipRC = np.asarray(result[0], dtype=float)
        extras = (result[3] if len(result) > 3 else None) or {}

        self.maskImage = self._addProbabilityImage(extras.get("mask"), (0, 255, 0))
        self.focusImage = self._addProbabilityImage(extras.get("focus"), (255, 0, 255))
        self.boxItem = self._addBox(extras.get("box_corners_rc"))
        self.tipMarker = self._addTipMarker(tipRC)
        self.scoreLabel = self._addScoreLabel(extras.get("focus_score"), tipRC)

    def _toGlobal(self, rc):
        pos = self._frame.mapFromFrameToGlobal(np.array([rc[0], rc[1], 0.0]))
        return Qt.QPointF(float(pos[0]), float(pos[1]))

    def _addProbabilityImage(self, probability, rgb):
        if probability is None:
            return None
        item = ImageItem(_probabilityImage(probability, rgb), levels=(0, 255))
        item.setTransform(self._frame.globalTransform().as_pyqtgraph().as2D())
        item.setParentItem(self)
        return item

    def _addPath(self, path, color):
        item = Qt.QGraphicsPathItem(path)
        item.setPen(pg.mkPen(color, width=2))
        item.setParentItem(self)
        return item

    def _addBox(self, corners):
        if corners is None:
            return None
        corners = np.asarray(corners, dtype=float).reshape(4, 2)
        path = Qt.QPainterPath(self._toGlobal(corners[0]))
        for corner in corners[1:]:
            path.lineTo(self._toGlobal(corner))
        path.lineTo(self._toGlobal(corners[0]))
        return self._addPath(path, "y")

    def _addTipMarker(self, tipRC):
        path = Qt.QPainterPath()
        for step in ([_TIP_MARKER_PX, 0], [0, _TIP_MARKER_PX]):
            path.moveTo(self._toGlobal(tipRC - step))
            path.lineTo(self._toGlobal(tipRC + step))
        return self._addPath(path, "r")

    def _addScoreLabel(self, score, tipRC):
        if score is None:
            return None
        label = pg.TextItem(f"focus {score:.2f}", color="y", anchor=(0, 1))
        label.setPos(self._toGlobal(tipRC))
        label.setParentItem(self)
        return label

    def start(self, win):
        """Add to the Camera window *win* and begin the hold-then-fade countdown."""
        self._win = win
        win.addItem(self)
        self._startTime = time.monotonic()
        self._timer.start(_FADE_INTERVAL_MS)

    def _fadeStep(self):
        elapsed = time.monotonic() - self._startTime
        if elapsed >= OVERLAY_DURATION:
            self.remove()
            return
        hold = OVERLAY_DURATION * _HOLD_FRACTION
        self.setOpacity(min(1.0, 1.0 - (elapsed - hold) / (OVERLAY_DURATION - hold)))

    def remove(self):
        """Stop fading and leave the scene. Safe to call more than once."""
        self._timer.stop()
        if self._win is not None and self.scene() is not None:
            self._win.removeItem(self)
        self._win = None


class TipDetectionOverlayDisplay(Qt.QObject):
    """Shows the latest detection in one Camera window, replacing any overlay still fading.

    Lives in the GUI thread; connect a detection signal to :meth:`show` so that detections
    reported from tracker worker threads are queued here rather than drawn off-thread.
    """

    def __init__(self, win, logger):
        Qt.QObject.__init__(self)
        self._win = weakref.ref(win)
        self._logger = logger
        self.overlay = None

    def show(self, frame, result):
        try:
            self._draw(frame, result)
        except Exception:
            self._logger.exception("Could not draw the tip detection overlay")

    def _draw(self, frame, result):
        if self.overlay is not None:
            self.overlay.remove()
            self.overlay = None
        win = self._win()
        if win is None:
            return
        overlay = TipDetectionOverlay(frame, result)
        overlay.start(win)
        self.overlay = overlay
