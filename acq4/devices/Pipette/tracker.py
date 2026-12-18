import pickle
import time

import numpy as np
import scipy
import scipy.ndimage as ndi

import pyqtgraph as pg
from acq4.Manager import getManager
from acq4.util import Qt
from acq4.util.task import asynch
from acq4.util.image_registration import imageTemplateMatch
from acq4.util.imaging.sequencer import acquire_z_stack
from .pipette_detection import TemplateMatchPipetteDetector
from ...logging_config import get_logger

logger = get_logger(__name__)


class PipetteTracker:
    def __init__(self, pipette):
        self.pipette = pipette

    def takeFrame(self, imager=None, ensureFreshFrames=True):
        """Acquire one frame from an imaging device.

        This method guarantees that the frame is exposed *after* this method is called.
        """
        imager = self._getImager(imager)
        with imager.ensureRunning(ensureFreshFrames=True):
            return imager.acquireFrames(1).wait()[0]

    def _getImager(self, imager=None):
        if imager is None:
            imager = "Camera"
        if isinstance(imager, str):
            man = getManager()
            imager = man.getDevice("Camera")
        return imager

    def findTipInFrame(self, threshold=0.15, **kwds):
        """Automatically find the pipette tip position.

        Return the tip position in global coordinates.

        Parameters
        ----------
        threshold : float
            Minimum confidence value required. If the detection confidence is below this
            threshold, a RuntimeError is raised. Default is 0.5.
        **kwds
            All other keyword arguments are passed to `measureTipPosition()`.

        Returns
        -------
        tipPos : array-like
            (x, y, z) position of pipette tip in global coordinates

        Raises
        ------
        RuntimeError
            If the detection confidence is below threshold.
        """
        if "frame" not in kwds:
            kwds['frame'] = self.takeFrame(ensureFreshFrames=False)
        tipPos, confidence = self.measureTipPosition(**kwds)
        if confidence < threshold:
            raise RuntimeError(f"Unable to locate pipette tip (confidence {confidence:.2f} < {threshold:.2f})")
        return tipPos

    def measureTipPosition(self, frame, **kwds):
        """Measure the position of the pipette tip in global coordinates based on the provided camera frame.

        This method must be implemented by subclasses to provide specific algorithms for determining the tip position.

        Parameters
        -----------
        frame : Frame
            A frame acquired from an imager (e.g. using tracker.takeFrame() or imager.acquireFrames(1))
            Note that the frame must be acquired under simliar conditions to those used previously to collect a reference image set (same objective, filter, lighting, etc.).
        **kwds : dict
            Additional keyword arguments that may be used by specific implementations of this method.

        Returns
        -------
        tipPos : array-like
            (x, y, z) predicted location of pipette tip in global coordinates
        confidence : float
            Indicates prediction confidence. Arbitrary units, but usually values below about 0.5 will be rejected by the caller.
        """
        raise NotImplementedError()


class ResnetPipetteTracker(PipetteTracker):
    def measureTipPosition(self, frame, **kwds):
        return self.findPipette(frame)

    def findPipette(self, frame):
        img = frame.data()

        # find pipette direction in image
        pipetteAngle = self.pipetteAngleFromFrame(frame)

        pxSize = frame.info()["pixelSize"][0]

        # measure image pixel offset and z error to pipette tip
        xyOffset, zErr, confidence = self.estimateOffset(img, pipetteAngle, pxSize)
        try:
            self.pipette.showTipDetection(frame, self.result)
        except Exception:
            logger.exception("Could not show the tip detection overlay")

        # map pixel offsets back to physical coordinates
        tipPos = frame.mapFromFrameToGlobal(pg.Vector(xyOffset))

        return (tipPos.x(), tipPos.y(), tipPos.z() + zErr * 1e-6), confidence

    def pipetteAngleFromFrame(self, frame):
        """Calculate the angle of the pipette in the image frame, in degrees CCW from pointing right."""
        pipetteDir = self.pipette.globalDirection()
        imageDir = np.array(frame.mapFromGlobalToFrame(pipetteDir) - frame.mapFromGlobalToFrame([0, 0, 0]))[:2]
        imageDir = imageDir / np.linalg.norm(imageDir)
        pipetteAngle = np.arctan2(-imageDir[0], imageDir[1]) * 180 / np.pi
        return pipetteAngle

    def estimateOffset(self, img, pipetteAngle, pxSize):
        from acq4_automation.object_detection import do_pipette_tip_detection
        result = do_pipette_tip_detection(img, pipetteAngle, pxSize, show=False, **self.pipette.tipDetectionArgs())
        self.result = result
        self.last_heatmap = result[3].get('cropped_heatmap') if len(result) > 3 else None
        return result[:3]

    def estimatePositionFromStack(
        self,
        *,
        z_range: float = 15e-6,
        z_step: float = 1e-6,
    ) -> tuple[float, float, float] | None:
        """Find the global pipette tip position by scanning a z-stack and detecting the tip in each frame.

        Takes a z-stack centered on the current estimated tip position, runs ML-based pipette
        detection on every frame, and returns the global (x, y, z) position of the tip based
        on the first frame where both confidence is high and the detected XY position is stable.

        Assumes the pipette tip is already close (within ~10 µm) to its current estimated position.

        Parameters
        ----------
        z_range : float
            Half-range of the z-stack in meters (stack spans tip_z ± z_range). Default 15 µm.
        z_step : float
            Step size between z-stack frames in meters. Default 1 µm.

        Returns
        -------
        (x, y, z) global position of the tip in meters, or None if detection failed.
        """
        from acq4_automation.pipette_detection.stack_detection import find_pipette_in_z_stack
        pipette = self.pipette
        imager = self._getImager()

        tip_pos = pipette.globalPosition()
        z_center = tip_pos[2]

        # Scan from above the tip downward (+Z is up in global coords, so z_center+z_range is shallower).
        # The sweep runs downward but acquire_z_stack returns the stack ascending, low-z to high-z
        # (deep to shallow), which find_pipette_in_z_stack requires: its sliding z-window grows with
        # `while z[j] - z[i] < window`, so a descending stack would widen every window to the whole
        # sweep instead of ~10 um. Do not reorder these frames.
        frames = acquire_z_stack(
            imager,
            start=z_center + z_range,
            stop=z_center - z_range,
            step=z_step,
        )

        pipette_angle = self.pipetteAngleFromFrame(frames[0])

        pos, analysis = find_pipette_in_z_stack(frames, pipette_angle)
        analysis['frames'] = frames
        return pos, analysis

class CorrelationPipetteTracker(PipetteTracker):
    """Provides functionality for automated tracking and recalibration of pipette tip position
    based on camera feedback.

    The current implementation uses normalized cross-correlation to do template matching against
    a stack of reference images collected with `takeReferenceFrames()`. 

    """

    detectorClass = TemplateMatchPipetteDetector

    def __init__(self, pipette):
        PipetteTracker.__init__(self, pipette)
        fileName = self.pipette.configFileName("ref_frames.pk")
        try:
            with open(fileName, "rb") as fh:
                self.reference = pickle.load(fh)
        except Exception:
            self.reference = {}

    def getTipImageArea(self, frame, padding, pos=None, tipLength=None):
        """Generate coordinates needed to clip a camera frame to include just the
        tip of the pipette and some padding.

        By default, images will include the tip of the pipette to a length of 100 pixels.

        Return a tuple (minImgPos, maxImgPos, tipRelPos), where the first two
        items are (x,y) coordinate pairs giving the corners of the image region to 
        be extracted, and tipRelPos is the subpixel location of the pipette tip
        within this region.
        """
        img = frame.data()
        if img.ndim == 3:
            img = img[0]

        if tipLength is None:
            tipLength = self.suggestTipLength(frame)

        # determine bounding rectangle that we would like to acquire from the tip
        if pos is not None:
            tipPos = pos
        else:
            tipPos = self.pipette.globalPosition()
        tipPos = np.array([tipPos[0], tipPos[1]])
        angle = self.pipette.yawRadians()
        da = 10 * np.pi / 180  # half-angle of the tip
        pxw = frame.info()["pixelSize"][0]
        # compute back points of a triangle that circumscribes the tip
        backPos1 = np.array([-tipLength * np.cos(angle + da), -tipLength * np.sin(angle + da)])
        backPos2 = np.array([-tipLength * np.cos(angle - da), -tipLength * np.sin(angle - da)])

        # convert to image coordinates
        tr = frame.globalTransform().inverse
        originImgPos = tr.map(pg.Vector([0, 0]))
        backImgPos1 = tr.map(pg.Vector(backPos1)) - originImgPos
        backImgPos2 = tr.map(pg.Vector(backPos2)) - originImgPos
        backImgPos1 = np.array([backImgPos1.x(), backImgPos1.y()])
        backImgPos2 = np.array([backImgPos2.x(), backImgPos2.y()])

        # Pixel positions of bounding corners in the image relative to tip, including padding.
        # Note this is all calculated without actual tip position; this ensures the image
        # size is constant even as the tip moves.
        allPos = np.vstack([[0, 0], backImgPos1, backImgPos2]).astype("int")
        padding = int(padding / pxw)
        minRelPos = allPos.min(axis=0) - padding
        maxRelPos = allPos.max(axis=0) + padding

        # Get absolute pixel position of tip within image
        tipImgPos = tr.map(pg.Vector(tipPos))
        tipImgPos = np.array([tipImgPos.x(), tipImgPos.y()])
        tipImgPx = tipImgPos.astype("int")

        # clip bounding coordinates
        minRelPos = [
            np.clip(minRelPos[0], -tipImgPx[0], img.shape[0] - 1 - tipImgPx[0]),
            np.clip(minRelPos[1], -tipImgPx[1], img.shape[1] - 1 - tipImgPx[1]),
        ]
        maxRelPos = [
            np.clip(maxRelPos[0], -tipImgPx[0], img.shape[0] - 1 - tipImgPx[0]),
            np.clip(maxRelPos[1], -tipImgPx[1], img.shape[1] - 1 - tipImgPx[1]),
        ]

        # absolute image coordinates of bounding rect
        minImgPos = tipImgPx + minRelPos
        maxImgPos = tipImgPx + maxRelPos

        if np.any(maxImgPos - minImgPos < 1):
            raise RuntimeError("No part of tip overlaps with camera frame.")

        # subpixel location of tip within image
        tipRelPos = tipImgPos - tipImgPx - minRelPos

        return minImgPos, maxImgPos, tipRelPos

    def takeTipImage(self, padding=50e-6):
        """Acquire an image of the pipette tip plus some padding.

        Return a tuple (image, tipPosition).
        """
        frame = self.takeFrame()

        minImgPos, maxImgPos, tipRelPos = self.getTipImageArea(frame, padding)

        # clipped image region
        subimg = frame.data()[minImgPos[0] : maxImgPos[0], minImgPos[1] : maxImgPos[1]]

        return subimg, tipRelPos

    def suggestTipLength(self, frame):
        # return a suggested tip length to image, given the image resolution
        # currently just returns the length of 100 pixels in the frame
        return frame.info()["pixelSize"][0] * 100

    @asynch
    def takeReferenceFrames(
        self, zRange=None, zStep=None, imager=None, tipLength=None
    ):
        """Collect a series of images of the pipette tip at various focal depths.

        The collected images are used as reference templates for determining the most likely location 
        and focal depth of the tip after the calibration is no longer valid.

        This method assumes that the tip is in focus near the center of the camera frame, and that its
        position is well-calibrated. Ideally, the illumination is flat and the area surrounding the tip
        is free of any artifacts.
        """
        imager = self._getImager(imager)
        centerFrame = self.takeFrame()

        if tipLength is None:
            tipLength = self.suggestTipLength(centerFrame)

        minImgPos, maxImgPos, tipRelPos = self.getTipImageArea(centerFrame, padding=tipLength * 0.15, tipLength=tipLength)
        center = centerFrame.data()[minImgPos[0]: maxImgPos[0], minImgPos[1]: maxImgPos[1]]
        if zRange is None:
            zRange = tipLength * 1.5
        zStart = self.pipette.globalPosition()[2] + zRange / 2
        zEnd = self.pipette.globalPosition()[2] - zRange / 2
        if zStep is None:
            zStep = zRange / 30

        # collect pipette stack
        frames = acquire_z_stack(
            imager, zStart, zEnd, zStep, name="pipette reference stack"
        )
        pxSize = frames[0].info()["pixelSize"]
        frames = np.stack([f.data()[minImgPos[0]:maxImgPos[0], minImgPos[1]:maxImgPos[1]] for f in frames], axis=0).astype(float)

        # collect background stack
        self.pipette.moveToLocalNoPlanning([-tipLength * 3, 0, 0], "slow").wait()
        bg_frames = acquire_z_stack(
            imager, zStart, zEnd, zStep, name="background for subtracting"
        )
        bg_frames = np.stack([f.data()[minImgPos[0]:maxImgPos[0], minImgPos[1]:maxImgPos[1]] for f in bg_frames], axis=0).astype(float)

        # return pipette to original position
        self.pipette.moveToLocalNoPlanning([tipLength * 3, 0, 0], "slow")

        # find frame that most closely matches center frame
        maxInd = np.argmax([imageTemplateMatch(f, center)[1] for f in frames])

        key = imager.getDeviceStateKey()
        self.reference[key] = {
            "frames": frames - bg_frames.mean(axis=0),
            "zStep": zStep,
            "centerInd": maxInd,
            "centerPos": tipRelPos,
            "pixelSize": pxSize,
            "tipLength": tipLength,
        }

        # Store with pickle because configfile does not support arrays
        with open(self.pipette.configFileName("ref_frames.pk"), "wb") as fh:
            pickle.dump(self.reference, fh)

    def measureTipPosition(
        self, frame, searchRegion="near_tip", padding=50e-6, pos=None, movePipette=False
    ):
        """Find the pipette tip location by template matching within a region surrounding the
        expected tip position.

        Parameters
        -----------
        frame : Frame
            A frame acquired from an imager (e.g. using tracker.takeFrame() or imager.acquireFrames(1))
            Note that the frame must be acquired under simliar conditions to those used previously to collect
            a reference image set (same objective, filter, lighting, etc.).
        searchRegion : str
            May be "near_tip" to search near the expected position of the pipette, or "full_frame"
            to search the entire camera field of view.
        padding : float
            Distance (m) around expected tip position to search. Applies only when searchRegion=="near_tip".
        pos : array-like
            Expected position of tip in global coordinates
        movePipette : bool
            If True, then take two frames with the pipette moved away for the second frame to allow background subtraction

        Returns
        -------
        tipPos : array-like
            (x, y, z) predicted location of pipette tip in global coordinates
        confidence : float
            Indicates confidence in tipPos (arbitrary units)
        """
        detector = self.detectorClass(tracker=self, pipette=self.pipette)

        tipLength = detector.suggestTipLength()
        if padding is None:
            padding = tipLength

        if movePipette:
            # move pipette and take a background frame
            if pos is None:
                pos = self.pipette.globalPosition()
            self.pipette.moveToLocalNoPlanning([-tipLength * 3, 0, 0], "fast").wait()
            bg_frame = self.takeFrame()
        else:
            bg_frame = None

        if searchRegion == 'near_tip':
            # generate suggested crop and pipette position
            minImgPos, maxImgPos, tipRelPos = self.getTipImageArea(frame, padding, pos=pos, tipLength=tipLength)
            # apply machine vision algorithm
            tipPos, performance = detector.findPipette(frame, bg_frame, minImgPos, maxImgPos, pos)
        elif searchRegion == 'entire_frame':
            tipPos, performance = detector.findPipette(frame, bg_frame)
        else:
            raise ValueError("searchRegion must be 'near_tip' or 'entire_frame'")

        return tipPos, performance

    def measureError(self, padding=50e-6, threshold=0.7, frame=None, pos=None, movePipette=False):
        """Return an (x, y, z) tuple indicating the error vector from the calibrated tip position to the
        measured (actual) tip position.

        Raises RuntimeError if confidence is below threshold.
        """
        if pos is None:
            expectedTipPos = self.pipette.globalPosition()
        else:
            expectedTipPos = pos

        measuredTipPos, confidence = self.measureTipPosition(frame, padding=padding, pos=pos, movePipette=movePipette)
        if confidence < threshold:
            raise RuntimeError(f"Unable to locate pipette tip (confidence {confidence:.2f} < {threshold:.2f})")
        return tuple([measuredTipPos[i] - expectedTipPos[i] for i in (0, 1, 2)])

    def getReference(self):
        key = self._getImager().getDeviceStateKey()
        try:
            return self.reference[key]
        except KeyError:
            raise Exception(
                "No reference frames found for this pipette / objective / filter combination: %s" % repr(key)
            )

    def mapErrors(
        self,
        nSteps=(5, 5, 7),
        stepSize=(50e-6, 50e-6, 50e-6),
        padding=60e-6,
        threshold=0.4,
        speed="slow",
        show=False,
        intermediateDist=60e-6,
        moveStageXY=True,
    ):
        """Move pipette tip randomly to locations in a grid and measure the position error
        at each location.

        All tip locations must be within the field of view.

        If *show* is True, then a window is displayed showing each test image as it is acquired,
        with a yellow marker showing the _target_ position of the pipette, a red marker showing
        the _detected_ position of the pipette, and a blue marker showing the _reported_ position
        of the pipette.
        """
        imager = self._getImager()
        startTime = time.time()
        start = np.array(self.pipette.globalPosition())
        npts = nSteps[0] * nSteps[1] * nSteps[2]
        inds = np.mgrid[0 : nSteps[0], 0 : nSteps[1], 0 : nSteps[2]].reshape((3, npts)).transpose()
        order = np.arange(npts)
        np.random.shuffle(order)
        misses = 0
        err = np.zeros(nSteps + (3,))

        stepSize = np.array(stepSize)

        if show:
            imv = pg.image()
            # target marker
            mark1 = Qt.QGraphicsEllipseItem(Qt.QRectF(-8, -8, 16, 16))
            mark1.setBrush(pg.mkBrush(255, 255, 0, 100))
            mark1.setZValue(100)
            imv.addItem(mark1)
            # visually detected marker
            mark2 = Qt.QGraphicsEllipseItem(Qt.QRectF(-5, -5, 10, 10))
            mark2.setBrush(pg.mkBrush(255, 0, 0, 100))
            mark2.setZValue(100)
            imv.addItem(mark2)
            # manipulator reported marker
            mark3 = Qt.QGraphicsEllipseItem(Qt.QRectF(-5, -5, 10, 10))
            mark3.setBrush(pg.mkBrush(0, 0, 255, 200))
            mark3.setZValue(100)
            imv.addItem(mark3)

        # loop over all points in random order, and such that we do heavy computation while
        # pipette is moving.
        images = []
        offsets = []
        try:
            with pg.ProgressDialog("Acquiring error map...", 0, len(order)) as dlg:
                for i in range(len(order) + 1):
                    print("Iteration %d/%d" % (i, len(order)))
                    if i > 0:
                        lastPos = pos
                    if i < len(order):
                        ind = inds[order[i]]
                        pos = start.copy() + (stepSize * ind)

                        # Jump to position + a random 20um offset to avoid hysteresis
                        offset = np.random.normal(size=3)
                        offset *= intermediateDist / (offset ** 2).sum() ** 0.5
                        offsets.append(offset)

                        # move manipulator
                        mfut = self.pipette.moveToGlobalNoPlanning(pos + offset, speed, name=f"{self.pipette.name()} tracker calibration step {i}")

                        # move camera
                        if moveStageXY:
                            cpos = pos
                        else:
                            cpos = imager.globalCenterPosition("roi")
                            cpos[2] = pos[2]
                        ffut = imager.moveCenterToGlobal(cpos, speed, center="roi", name=f"{imager.name()} center on {self.pipette.name()} for tracker calibration step {i}")
                    if i > 0:
                        ind = inds[order[i - 1]]

                        print("Frame: %d/%d %s" % (i - 1, len(order), lastPos))
                        try:
                            err[tuple(ind)] = self.measureError(
                                padding=padding, threshold=threshold, frame=frame, pos=lastPos
                            )
                        except RuntimeError:
                            print("Could not detect pipette here.")
                            err[tuple(ind)] = (np.nan, np.nan, np.nan)
                        print("    error: %s" % err[tuple(ind)])
                        dlg += 1

                        if show:
                            imv.setImage(frame.data())
                            p1 = frame.globalTransform().inverse.map(pg.Vector(lastPos))
                            p2 = frame.globalTransform().inverse.map(pg.Vector(lastPos + err[tuple(ind)]))
                            p3 = frame.globalTransform().inverse.map(pg.Vector(reportedPos))
                            mark1.setPos(p1.x(), p1.y())
                            mark2.setPos(p2.x(), p2.y())
                            mark3.setPos(p3.x(), p3.y())

                    # wait for previous moves to complete
                    try:
                        mfut.wait(updates=True)
                    except:
                        logger.exception("Manipulator missed intermediate target:")

                    try:
                        ffut.wait(updates=True)
                    except:
                        logger.exception("Stage missed target:")

                    # step back to actual target position
                    try:
                        self.pipette.moveToGlobalNoPlanning(pos, speed, name=f"{self.pipette.name()} tracker calibration return to target").wait(updates=True)
                    except RuntimeError as exc:
                        misses += 1
                        logger.exception("Manipulator missed target:")

                    time.sleep(0.2)

                    frame = self.takeFrame()
                    reportedPos = self.pipette.globalPosition()

                    if dlg.wasCanceled():
                        return None
        finally:
            self.pipette.moveToGlobalNoPlanning(start, "fast", name=f"{self.pipette.name()} tracker calibration return to start")
            self.pipette.scopeDevice().setFocusDepth(start[2], "fast", name=f"{self.pipette.scopeDevice().name()} tracker calibration return focus to start")

        self.errorMap = {
            "err": err,
            "nSteps": nSteps,
            "stepSize": stepSize,
            "order": order,
            "inds": inds,
            "offsets": offsets,
            "time": time.time() - startTime,
            "misses": misses,
        }

        print("Manipulator missed target %d times" % misses)

        filename = self.pipette.configFileName("error_map.np")
        np.save(filename, self.errorMap)

        return self.errorMap

    def showErrorAnalysis(self):
        if not hasattr(self, "errorMap"):
            filename = self.pipette.configFileName("error_map.np")
            self.errorMap = np.load(filename)[np.newaxis][0]

        err = self.errorMap
        imx = pg.image(err["err"][..., 0].transpose(2, 0, 1), title="X error", axes={"t": 0, "x": 1, "y": 2})
        imy = pg.image(err["err"][..., 1].transpose(2, 0, 1), title="Y error", axes={"t": 0, "x": 1, "y": 2})
        imz = pg.image(err["err"][..., 2].transpose(2, 0, 1), title="Z error", axes={"t": 0, "x": 1, "y": 2})

        # get N,3 array of offset values used to randomize hysteresis
        off = np.vstack(err["offsets"])
        sh = err["err"].shape

        # Get N,3 array of measured position errors
        errf = err["err"].reshape(sh[0] * sh[1] * sh[2], 3)[err["order"]]

        # Display histogram of errors
        win = pg.GraphicsWindow(title="%s error" % self.pipette.name())
        # subtract out slow drift
        normErr = errf - scipy.ndimage.gaussian_filter(errf, (20, 0))
        # calculate magnitude of error
        absErr = (normErr ** 2).sum(axis=1) ** 0.5
        # errPlot.plot(absErr)
        title = "Error Histogram (mean=%s)" % pg.siFormat(absErr.mean(), suffix="m")
        errPlot = win.addPlot(row=0, col=0, title=title, labels={"bottom": ("Position error", "m")})
        hist = np.histogram(absErr, bins=50)
        errPlot.plot(hist[1], hist[0], stepMode=True)

        # display drift and hysteresis plots
        driftPlot = win.addPlot(
            row=0,
            col=1,
            rowspan=1,
            colspan=2,
            title="Pipette Drift",
            labels={"left": ("Position error", "m"), "bottom": ("Time", "s")},
        )
        driftPlot.plot(np.linspace(0, err["time"], errf.shape[0]), errf[:, 0], pen="r")
        driftPlot.plot(np.linspace(0, err["time"], errf.shape[0]), errf[:, 1], pen="g")
        driftPlot.plot(np.linspace(0, err["time"], errf.shape[0]), errf[:, 2], pen="b")

        xhplot = win.addPlot(
            row=1,
            col=0,
            title="X Hysteresis",
            labels={"left": ("Position error", "m"), "bottom": ("Last pipette movement", "m")},
        )
        xhplot.plot(-off[:, 0], errf[:, 0], pen=None, symbol="o")

        yhplot = win.addPlot(
            row=1,
            col=1,
            title="Y Hysteresis",
            labels={"left": ("Position error", "m"), "bottom": ("Last pipette movement", "m")},
        )
        yhplot.plot(-off[:, 1], errf[:, 1], pen=None, symbol="o")

        zhplot = win.addPlot(
            row=1,
            col=2,
            title="Z Hysteresis",
            labels={"left": ("Position error", "m"), "bottom": ("Last pipette movement", "m")},
        )
        zhplot.plot(-off[:, 2], errf[:, 2], pen=None, symbol="o")

        # Print best fit for manipulator axes
        expPos = err["inds"] * err["stepSize"]
        measPos = expPos + off
        guess = np.array([[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]], dtype="float")

        def errFn(v):
            return ((measPos - np.dot(expPos, v.reshape(3, 4))[:, :3]) ** 2).sum()

        fit = scipy.optimize.minimize(errFn, guess)
        print("Pipette position transform:", fit)

        self.errorMapAnalysis = (imx, imy, imz, win)


class DriftMonitorWidget(Qt.QWidget):
    """Widget that continuously tracks and plots pipette tip drift over time.

    Parameters
    ----------
    trackers : list of PipetteTracker
    applyCorrections : bool
        Whether to call setTipOffset on each measurement (default True).
    refocusThreshold : float or None
        If set, refocus the imager on the measured tip whenever its z distance from the
        focal plane exceeds this value (m). None disables refocusing.
    """

    def __init__(self, trackers, applyCorrections=True, refocusThreshold=None):
        super().__init__()
        self.trackers = trackers
        self.applyCorrections = applyCorrections
        self.refocusThreshold = refocusThreshold
        self._focusFuture = None
        self._nextFrame = None
        self._positions = []
        self._times = []
        self._imager = None

        layout = Qt.QVBoxLayout()
        self.setLayout(layout)

        self.gv = pg.GraphicsLayoutWidget()
        layout.addWidget(self.gv)

        pens = [pg.mkPen(i, len(trackers)) for i in range(len(trackers))]

        self.distPlot = self.gv.addPlot(labels={"left": ("Drift distance", "m"), "bottom": ("Time", "s")})
        self.distPlot.addLegend()
        self.xplot = self.gv.addPlot(labels={"left": ("X", "m")}, row=1, col=0)
        self.yplot = self.gv.addPlot(labels={"left": ("Y", "m")}, row=2, col=0)
        self.zplot = self.gv.addPlot(labels={"left": ("Z", "m"), "bottom": ("Time", "s")}, row=3, col=0)
        for plt in [self.xplot, self.yplot, self.zplot]:
            plt.setYRange(-10e-6, 10e-6)

        self._distCurves = [
            self.distPlot.plot(pen=pens[i], name=trackers[i].pipette.name())
            for i in range(len(trackers))
        ]
        self._axisCurves = [
            [plt.plot(pen=pens[i]) for i in range(len(trackers))]
            for plt in [self.xplot, self.yplot, self.zplot]
        ]

        self._timer = Qt.QTimer()
        self._timer.timeout.connect(self._onTimer)

    def start(self, interval_ms=2000):
        if not self.trackers:
            raise RuntimeError("DriftMonitorWidget has no trackers configured")
        self.reset()
        self._imager = self.trackers[0]._getImager()
        self._imager.sigNewFrame.connect(self._onNewFrame)
        self._timer.start(interval_ms)

    def stop(self):
        self._timer.stop()
        if self._imager is not None:
            try:
                self._imager.sigNewFrame.disconnect(self._onNewFrame)
            except RuntimeError:
                pass
            self._imager = None

    def reset(self):
        self._positions = []
        self._times = []
        self._nextFrame = None
        self._focusFuture = None
        for curve in self._distCurves:
            curve.setData([], [])
        for axCurves in self._axisCurves:
            for curve in axCurves:
                curve.setData([], [])

    def _needsRefocus(self, tipZ):
        if self.refocusThreshold is None:
            return False
        return abs(tipZ - self._imager.getFocusDepth()) > self.refocusThreshold

    def _onNewFrame(self, frame):
        self._nextFrame = frame

    def _onTimer(self):
        try:
            if self._focusFuture is not None:
                if not self._focusFuture.is_done:
                    return
                self._focusFuture = None
                self._nextFrame = None  # frames taken during the focus move are stale
            if self._nextFrame is None:
                return
            frame = self._nextFrame
            self._nextFrame = None

            self._times.append(time.time())
            x = np.array(self._times)
            x -= x[0]

            pos = []
            for t in self.trackers:
                try:
                    found = t.findTipInFrame(frame=frame, padding=50e-6)
                    if self.applyCorrections:
                        t.pipette.setTipOffsetIfAcceptable(found)
                    pos.append(found)
                    if self._focusFuture is None and self._needsRefocus(found[2]):
                        self._focusFuture = self._imager.setFocusDepth(
                            found[2], "fast", name=f"drift monitor refocus on {t.pipette.name()}"
                        )
                except RuntimeError:
                    pos.append([np.nan, np.nan, np.nan])

            self._positions.append(pos)
            pos = np.array(self._positions)
            pos -= pos[0]
            dist = (pos ** 2).sum(axis=2) ** 0.5

            for i in range(len(self.trackers)):
                self._distCurves[i].setData(x, dist[:, i])
                for ax, axCurves in enumerate(self._axisCurves):
                    axCurves[i].setData(x, pos[:, i, ax])

        except Exception:
            self._timer.stop()
            raise

    def closeEvent(self, event):
        self.stop()
        return super().closeEvent(event)
