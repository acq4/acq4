"""The tracker briefly overlays what the ML tip detector saw on the Camera window.

Masks, tip box and tip are drawn in global coordinates over the frame they came from,
fade out, and leave the scene; a newer detection replaces an overlay still showing.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import coorx
import numpy as np
import pytest

import pyqtgraph as pg
from acq4.devices.Pipette import Pipette
from acq4.devices.Pipette import tip_detection_overlay
from acq4.devices.Pipette.tip_detection_overlay import TipDetectionOverlay, TipDetectionOverlayDisplay
from acq4.devices.Pipette.tracker import ResnetPipetteTracker
from acq4.util import Qt
from acq4.util.imaging import Frame

SHAPE = (40, 30)
PX = 0.5e-6


@pytest.fixture(scope="module")
def qapp():
    return pg.mkQApp()


def _frame():
    """A frame rotated 90 degrees and offset, so a wrong placement cannot pass by accident."""
    m = np.eye(4)
    m[:2, :2] = [[0, -PX], [PX, 0]]
    m[:3, 3] = [100e-6, -50e-6, 3e-6]
    xform = coorx.AffineTransform.from_matrix(m, from_cs="frame.xyz", to_cs="global")
    return Frame(np.zeros(SHAPE, dtype=np.float32), {"transform": xform, "pixelSize": (PX, PX)})


def _global(frame, rc):
    return np.asarray(frame.mapFromFrameToGlobal(np.array([rc[0], rc[1], 0.0])))[:2]


def _neuronDetectionResult():
    mask = np.zeros(SHAPE)
    mask[5:10, 5:8] = 1.0
    focus = np.full(SHAPE, 0.5)
    corners = np.array([[10.0, 10.0], [10.0, 20.0], [20.0, 20.0], [20.0, 10.0]])
    extras = {"mask": mask, "focus": focus, "box_corners_rc": corners, "focus_score": 0.73}
    return np.array([15.0, 12.0]), 1.5, 0.9, extras


def _model15Result():
    return np.array([15.0, 12.0]), 1.5, 0.9, {"cropped_heatmap": np.zeros((4, 4))}


class _Window:
    """Stands in for the Camera window: a real ViewBox, whose view coordinates are global."""

    def __init__(self):
        self.scene = Qt.QGraphicsScene()
        self.view = pg.ViewBox()
        self.scene.addItem(self.view)

    def addItem(self, item):
        self.view.addItem(item)

    def removeItem(self, item):
        self.view.removeItem(item)

    def items(self):
        return self.view.addedItems


def _scenePoint(item, window, xy):
    p = item.mapToItem(window.view.childGroup, Qt.QPointF(*xy))
    return np.array([p.x(), p.y()])


def test_overlay_draws_masks_box_tip_and_score(qapp):
    overlay = TipDetectionOverlay(_frame(), _neuronDetectionResult())

    assert overlay.maskImage is not None
    assert overlay.focusImage is not None
    assert overlay.boxItem is not None
    assert overlay.tipMarker is not None
    assert overlay.scoreLabel is not None
    assert "0.73" in overlay.scoreLabel.textItem.toPlainText()


def test_mask_alpha_follows_probability_in_its_colour(qapp):
    overlay = TipDetectionOverlay(_frame(), _neuronDetectionResult())

    mask = overlay.maskImage.image
    assert mask.shape == SHAPE + (4,)
    assert tuple(mask[6, 6, :3]) == (0, 255, 0)
    assert mask[6, 6, 3] == pytest.approx(140, abs=1)
    assert mask[0, 0, 3] == 0
    focus = overlay.focusImage.image
    assert tuple(focus[0, 0, :3]) == (255, 0, 255)
    assert focus[0, 0, 3] == pytest.approx(70, abs=1)


def test_model15_result_draws_only_the_tip(qapp):
    overlay = TipDetectionOverlay(_frame(), _model15Result())

    assert overlay.tipMarker is not None
    assert overlay.maskImage is None
    assert overlay.focusImage is None
    assert overlay.boxItem is None
    assert overlay.scoreLabel is None


def test_none_extras_are_skipped(qapp):
    pos, z, conf, extras = _neuronDetectionResult()
    extras.update(mask=None, focus_score=None)
    overlay = TipDetectionOverlay(_frame(), (pos, z, conf, extras))

    assert overlay.maskImage is None
    assert overlay.scoreLabel is None
    assert overlay.focusImage is not None


def test_images_are_placed_by_the_frame_transform(qapp):
    frame = _frame()
    window = _Window()
    overlay = TipDetectionOverlay(frame, _neuronDetectionResult())
    overlay.start(window)

    for rc in [(0, 0), (7, 3), (39, 29)]:
        np.testing.assert_allclose(_scenePoint(overlay.maskImage, window, rc), _global(frame, rc), atol=1e-12)
        np.testing.assert_allclose(_scenePoint(overlay.focusImage, window, rc), _global(frame, rc), atol=1e-12)
    overlay.remove()


def test_box_and_tip_are_mapped_to_global(qapp):
    frame = _frame()
    window = _Window()
    overlay = TipDetectionOverlay(frame, _neuronDetectionResult())
    overlay.start(window)

    box = overlay.boxItem.path()
    boxPoints = np.array([[box.elementAt(i).x, box.elementAt(i).y] for i in range(box.elementCount())])
    corners = _neuronDetectionResult()[3]["box_corners_rc"]
    expected = np.array([_global(frame, c) for c in list(corners) + [corners[0]]])
    np.testing.assert_allclose(boxPoints, expected, atol=1e-12)

    tipCenter = overlay.tipMarker.path().boundingRect().center()
    np.testing.assert_allclose([tipCenter.x(), tipCenter.y()], _global(frame, (15, 12)), atol=1e-12)
    overlay.remove()


def _processEventsUntil(condition, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        Qt.QApplication.processEvents()
        time.sleep(0.01)
    return condition()


def test_overlay_fades_then_leaves_the_scene(qapp, monkeypatch):
    monkeypatch.setattr(tip_detection_overlay, "OVERLAY_DURATION", 0.4)
    window = _Window()
    overlay = TipDetectionOverlay(_frame(), _neuronDetectionResult())
    overlay.start(window)

    assert overlay in window.items()
    assert overlay.scene() is window.scene
    assert overlay.opacity() == 1.0

    assert _processEventsUntil(lambda: 0.0 < overlay.opacity() < 1.0)
    assert overlay in window.items()

    assert _processEventsUntil(lambda: overlay.scene() is None)
    assert overlay not in window.items()


def test_a_newer_detection_replaces_the_overlay(qapp):
    window = _Window()
    display = TipDetectionOverlayDisplay(window, logging.getLogger("test"))

    display.show(_frame(), _neuronDetectionResult())
    first = display.overlay
    display.show(_frame(), _model15Result())

    assert first.scene() is None
    assert first not in window.items()
    assert display.overlay is not first
    assert display.overlay.scene() is window.scene
    display.overlay.remove()


def test_display_logs_instead_of_raising(qapp, caplog):
    window = _Window()
    display = TipDetectionOverlayDisplay(window, logging.getLogger("test.overlay"))
    pos, z, conf, extras = _neuronDetectionResult()
    extras["box_corners_rc"] = np.zeros((4, 3, 2))

    with caplog.at_level(logging.ERROR, logger="test.overlay"):
        display.show(_frame(), (pos, z, conf, extras))

    assert any("tip detection overlay" in r.getMessage() for r in caplog.records)


class _Emitter(Qt.QObject):
    sigTipDetected = Qt.Signal(object, object)


def test_a_detection_from_a_worker_thread_is_drawn_in_the_gui_thread(qapp):
    window = _Window()
    display = TipDetectionOverlayDisplay(window, logging.getLogger("test"))
    emitter = _Emitter()
    emitter.sigTipDetected.connect(display.show)
    drawnIn = []
    draw = display._draw

    def recordThread(frame, result):
        drawnIn.append(threading.current_thread())
        draw(frame, result)

    display._draw = recordThread
    worker = threading.Thread(target=emitter.sigTipDetected.emit, args=(_frame(), _model15Result()))
    worker.start()
    worker.join()

    assert drawnIn == []
    assert _processEventsUntil(lambda: display.overlay is not None)
    assert drawnIn == [threading.main_thread()]
    display.overlay.remove()


# -- tracker and Pipette wiring -------------------------------------------------------


class _Detector:
    def __init__(self, result):
        self.result = result

    def __call__(self, img, angle, px_size, **kwargs):
        return self.result


@pytest.fixture
def detector(monkeypatch):
    detector = _Detector(_neuronDetectionResult())
    module = types.ModuleType("acq4_automation.object_detection")
    module.do_pipette_tip_detection = detector
    monkeypatch.setitem(sys.modules, "acq4_automation.object_detection", module)
    return detector


class _TrackedPipette:
    def __init__(self, fail=False):
        self.fail = fail
        self.shown = []

    def tipDetectionArgs(self):
        return {}

    def globalDirection(self):
        return np.array([1.0, 0.0, 0.0])

    def showTipDetection(self, frame, result):
        if self.fail:
            raise RuntimeError("overlay exploded")
        self.shown.append((frame, result))


def test_find_pipette_shows_the_detection(detector):
    pipette = _TrackedPipette()
    frame = _frame()

    ResnetPipetteTracker(pipette).findPipette(frame)

    assert len(pipette.shown) == 1
    shownFrame, shownResult = pipette.shown[0]
    assert shownFrame is frame
    assert shownResult is detector.result


def test_overlay_failure_does_not_break_tracking(detector, caplog):
    pipette = _TrackedPipette(fail=True)

    with caplog.at_level(logging.ERROR):
        tipPos, confidence = ResnetPipetteTracker(pipette).findPipette(_frame())

    assert confidence == 0.9
    np.testing.assert_allclose(tipPos[:2], _global(_frame(), (15, 12)))
    assert any(r.exc_info and "overlay exploded" in str(r.exc_info[1]) for r in caplog.records)


class _Received:
    def __init__(self):
        self.calls = []

    def record(self, frame, result):
        self.calls.append((frame, result))


def _pipette(config):
    pip = Pipette.__new__(Pipette)
    Qt.QObject.__init__(pip)
    pip.config = config
    return pip


def test_show_masks_is_a_display_option_not_a_detector_argument():
    pip = _pipette({"tipDetection": {"checkpoint": "/m.pt", "showMasks": False}})

    assert pip.tipDetectionArgs() == {"neuron_detection_checkpoint": "/m.pt"}


def test_show_masks_alone_needs_no_checkpoint():
    assert _pipette({"tipDetection": {"showMasks": False}}).tipDetectionArgs() == {}


@pytest.mark.parametrize(
    "config, expectShown",
    [
        ({}, True),
        ({"tipDetection": {"checkpoint": "/m.pt"}}, True),
        ({"tipDetection": {"checkpoint": "/m.pt", "showMasks": False}}, False),
    ],
)
def test_show_masks_gates_the_overlay_signal(qapp, config, expectShown):
    pip = _pipette(config)
    received = _Received()
    pip.sigTipDetected.connect(received.record)

    pip.showTipDetection(_frame(), _model15Result())

    assert bool(received.calls) == expectShown
