import numpy as np
import scipy.interpolate

import pyqtgraph as pg
from acq4.devices.Camera import Camera
from acq4.util import Qt
from acq4.util.task import Stopped, asynch, asynch_with_qt_signals, check_stop, current_task, set_state
from acq4.util.imaging.sequencer import acquire_z_stack
from acq4 import getManager
from acq4.motion import MoveSpec
from .pipette import Pipette


_z_stack_detection_window = None


class ZStackDetectionWidget(Qt.QWidget):
    """Widget showing a z-stack with per-frame ML pipette detection results.

    The ROI plot at the bottom shows predicted z-offset (red, left axis) and
    confidence (green, right axis) vs frame index. Dragging the timeline
    updates a crosshair on the image to the predicted tip position.
    """

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Z-Stack Pipette Detection")
        self.resize(1200, 700)

        layout = Qt.QVBoxLayout(self)
        image_row = Qt.QHBoxLayout()
        layout.addLayout(image_row)

        self.imageView = pg.ImageView()
        image_row.addWidget(self.imageView)

        self.heatmapView = pg.ImageView()
        self.heatmapView.setWindowTitle("Heatmap")
        image_row.addWidget(self.heatmapView)

        from pyqtgraph.graphicsItems.TargetItem import TargetItem
        self._target = TargetItem(size=20, movable=False, pen=pg.mkPen('r', width=2))
        self.imageView.getView().addItem(self._target)
        self._target.setVisible(False)

        self._image_positions = None
        self._heatmaps = None
        self._z_curve = None
        self._conf_curve = None
        self._conf_vb = None

        self.imageView.sigTimeChanged.connect(self._on_time_changed)

    def setData(self, frames, image_positions, z_um, confidences, heatmaps=None):
        """Update the widget with new detection results.

        Parameters
        ----------
        frames : list of Frame
        image_positions : ndarray, shape (n, 2)
            Per-frame tip position in image pixel coordinates.
        z_um : ndarray, shape (n,)
            Per-frame predicted z offset from focal plane in µm.
        confidences : ndarray, shape (n,)
            Per-frame detection confidence (0-1).
        heatmaps : list of ndarray or None
            Per-frame heatmap arrays from the detection model.
        """
        self._image_positions = image_positions
        self._heatmaps = heatmaps

        stack = np.stack([f.data() for f in frames], axis=0)
        self.imageView.setImage(stack)

        if heatmaps is not None:
            valid = [h for h in heatmaps if h is not None]
            if valid:
                # heatmaps from detect_pipette_once are shape (1, H, W); squeeze batch dim
                hm_stack = np.stack([np.squeeze(h) for h in heatmaps], axis=0)
                self.heatmapView.setImage(hm_stack)
                self.heatmapView.setColorMap(pg.colormap.get('viridis'))

        roi_plot = self.imageView.ui.roiPlot
        if self._z_curve is not None:
            roi_plot.removeItem(self._z_curve)
        if self._conf_curve is not None and self._conf_vb is not None:
            self._conf_vb.removeItem(self._conf_curve)

        x = np.arange(len(z_um))
        self._z_curve = roi_plot.plot(x, z_um, pen=pg.mkPen('r', width=2))
        roi_plot.setLabel('left', 'predicted z', units='µm')
        roi_plot.setLabel('bottom', 'frame index')
        roi_plot.showAxis('left')

        if self._conf_vb is None:
            self._conf_vb = pg.ViewBox()
            roi_plot.scene().addItem(self._conf_vb)
            roi_plot.showAxis('right')
            roi_plot.getAxis('right').linkToView(self._conf_vb)
            roi_plot.getAxis('right').setLabel('confidence')
            self._conf_vb.setXLink(roi_plot)
            roi_plot.getViewBox().sigResized.connect(self._update_conf_vb_geometry)

        self._conf_vb.clear()
        self._conf_curve = pg.PlotDataItem(x, confidences, pen=pg.mkPen('g', width=2))
        self._conf_vb.addItem(self._conf_curve)
        self._conf_vb.setRange(yRange=[0, 1])
        self._update_conf_vb_geometry()

        self._target.setVisible(True)
        self._on_time_changed(0, 0)
        self.show()
        self.raise_()

    def _update_conf_vb_geometry(self):
        if self._conf_vb is not None:
            roi_plot = self.imageView.ui.roiPlot
            self._conf_vb.setGeometry(roi_plot.getViewBox().sceneBoundingRect())
            self._conf_vb.linkedViewChanged(roi_plot.getViewBox(), self._conf_vb.XAxis)

    def _on_time_changed(self, ind, time):
        if self._image_positions is None:
            return
        idx = max(0, min(int(round(ind)), len(self._image_positions) - 1))
        pos = self._image_positions[idx]
        # image_pos_rc axes match frame.data() axis order: pos[0] → axis-0 (x in pg), pos[1] → axis-1 (y in pg)
        self._target.setPos(float(pos[0]), float(pos[1]))
        if self._heatmaps is not None:
            self.heatmapView.setCurrentIndex(idx)


def scan_pipette_z_stack(pipette, imager=None, z_range=50e-6, z_step=5e-6, show=False):
    """Acquire a z-stack and run ML pipette detection on every frame.

    Parameters
    ----------
    pipette : Pipette
        Pipette device whose tip will be detected in each frame.
    imager : Camera, optional
        Imaging device to use. Defaults to ``pipette.imagingDevice()``.
    z_range : float, optional
        Distance above and below current focus depth to scan in meters. Default ±50 µm.
    z_step : float
        Distance between planes in meters. Default 5 µm.
    show : bool
        If True, display the stack and detection results in a
        ``ZStackDetectionWidget`` (created once and reused on subsequent calls).

    Returns
    -------
    frames : list of Frame
    global_positions : ndarray, shape (n, 3)
        Predicted global (x, y, z) tip position per frame.
    z_predictions_um : ndarray, shape (n,)
        Predicted z offset of tip from focal plane in µm per frame.
    confidences : ndarray, shape (n,)
        Detection confidence (0–1) per frame.
    heatmaps : list of (ndarray or None)
        The detector's cropped heatmap per frame, None where it returned none.
    """
    from acq4_automation.object_detection import do_pipette_tip_detection

    if imager is None:
        imager = pipette.imagingDevice()

    current_z = imager.getFocusDepth()
    z_start = current_z - z_range
    z_end = current_z + z_range

    frames = acquire_z_stack(
        imager, z_start, z_end, z_step, name="ML pipette detection stack"
    )

    pipette_dir = pipette.globalDirection()
    detection_args = pipette.tipDetectionArgs()
    global_positions = []
    z_predictions_um = []
    confidences = []
    image_positions = []
    heatmaps = []

    for frame in frames:
        img = frame.data()
        image_dir = np.array(
            frame.mapFromGlobalToFrame(pipette_dir) - frame.mapFromGlobalToFrame([0, 0, 0])
        )[:2]
        image_dir = image_dir / np.linalg.norm(image_dir)
        pipette_angle = np.arctan2(-image_dir[0], image_dir[1]) * 180 / np.pi
        px_size = frame.info()["pixelSize"][0]

        image_pos_rc, z_um, confidence, _locals = do_pipette_tip_detection(
            img, pipette_angle, px_size, show=False, **detection_args
        )
        heatmap = _locals.get('cropped_heatmap')

        tip_pos = frame.mapFromFrameToGlobal(pg.Vector(image_pos_rc))
        global_positions.append((tip_pos.x(), tip_pos.y(), tip_pos.z() + z_um * 1e-6))
        z_predictions_um.append(float(z_um))
        confidences.append(float(confidence))
        image_positions.append([float(image_pos_rc[0]), float(image_pos_rc[1])])
        heatmaps.append(heatmap)

    global_positions = np.array(global_positions)
    z_predictions_um = np.array(z_predictions_um)
    confidences = np.array(confidences)
    image_positions = np.array(image_positions)

    if show:
        from acq4.util.task import run_in_gui_thread
        run_in_gui_thread(_show_z_stack_detection_widget, frames, image_positions, z_predictions_um, confidences, heatmaps)

    return frames, global_positions, z_predictions_um, confidences, heatmaps


def _show_z_stack_detection_widget(frames, image_positions, z_um, confidences, heatmaps=None):
    global _z_stack_detection_window
    if _z_stack_detection_window is None or not _z_stack_detection_window.isVisible():
        _z_stack_detection_window = ZStackDetectionWidget()
    _z_stack_detection_window.setData(frames, image_positions, z_um, confidences, heatmaps)


@asynch
def findNewPipette(pipette: Pipette, imager: Camera, scopeDevice, searchSpeed=0.4e-3):
    """
    Find the tip of a new pipette by moving it across the objective while recording from the imager.
    """

    try:
        # focus 2mm above surface
        surfaceZ = scopeDevice.getSurfaceDepth()
        startDepth = surfaceZ + 2e-3
        imager.setFocusDepth(startDepth, name=f"{imager.name()} focus above surface for {pipette.name()} auto-calibrate").wait()

        # move pipette to search position
        center = imager.globalCenterPosition(mode='roi')
        pipVector = pipette.globalDirection()
        pipY = np.cross(pipVector, [0, 0, 1])
        pipY /= np.linalg.norm(pipY)
        searchPos1 = center + pipVector * 1e-3 + pipY * 1e-3
        searchPos2 = center + pipVector * 1e-3 - pipY * 1e-3
        getManager().move(
            MoveSpec(pipette, searchPos1, speed='fast'),
            name=f"move {pipette.name()} to tip-detection search position",
        ).wait()

        # collect background images, analyze noise
        with imager.ensureRunning():
            bgFrames = imager.acquireFrames(10).wait()
            bgFrameArray = np.stack([f.data() for f in bgFrames], axis=0)
            bgFrame = bgFrameArray.mean(axis=0)

        # record from imager and pipette position while moving pipette across the objective
        frames, posEvents = watchMovingPipette(pipette, imager, searchPos2, speed=searchSpeed)
        framesArray = np.stack([f.data() for f in frames])

        # analyze frames for center point
        # avg should be mostly flat with a symmetrical bumpy thing in the middle
        avg = np.array([((frame.data() - bgFrame) ** 2).mean() for frame in frames])
        # avg = ((framesArray - bgFrame[None, ...])**2).mean(axis=1).mean(axis=1)

        # Find the center of the bump
        cs = np.cumsum(avg - avg.min())
        centerIndex = np.searchsorted(cs, cs.max() / 2, 'left')

        # get time of the frame with the center point
        centerTime = frames[centerIndex].info()['time']
        # get position of pipette at center time
        centerPipPos = getPipettePositionAtTime(posEvents, centerTime)

        # move back to center position
        pipette.moveToGlobalNoPlanning(centerPipPos, speed='fast', name=f"{pipette.name()} auto-calibrate return to center").wait()

        # todo: at this point we could compare the current image to the previously collected video
        # to see whether we made it back to the desired position (and if not, apply
        # a correction as well as remember the apparent time delay between camera images and
        # position updates)
        compareFrame = imager.acquireFrames(1).wait()[0].data().astype(float)
        comparisonError = ((framesArray.astype(float) - compareFrame[None, ...])**2).sum(axis=1).sum(axis=1)
        mostSimilarFrame = np.argmin(comparisonError)
        pipetteCameraDelay = frames[mostSimilarFrame].info()['time'] - frames[centerIndex].info()['time']
        correctedCenterTime = frames[centerIndex].info()['time'] - pipetteCameraDelay
        correctedCenterPipPos = getPipettePositionAtTime(posEvents, correctedCenterTime)
        pipette.moveToGlobalNoPlanning(correctedCenterPipPos, speed='fast', name=f"{pipette.name()} auto-calibrate corrected center").wait()

        # record from imager and pipette position while retracting pipette out of frame
        retractPos = centerPipPos - pipVector * 2e-3
        frames2, posEvents2 = watchMovingPipette(pipette, imager, retractPos, speed=searchSpeed)
        frames2Array = np.stack([f.data() for f in frames2])

        # measure image intensity at a line perpendicular to the pipette that crosses the center of the frame        
        profile, interpCoords = interpolate_orthogonal_line(frames2, bgFrame, pipVector)
        # avg should be drifting at the beginning and flat at the end
        # the point where we transition from drifting to flat should be where the pipette tip crosses
        # the center of the frame
        avg2 = np.abs(profile).mean(axis=1)
        avg2End = avg2[-10:]
        avg2 -= avg2End.mean()
        avg2End = avg2[-10:]  # technically not needed

        # find where we reach 10% of max value
        profileMin = profile.min(axis=1)
        profileMin -= profileMin[-10:].mean()
        threshold = profileMin.min() / 10
        endIndex = np.argwhere(profileMin > threshold).min()

        endTime = frames2[endIndex].info()['time'] - pipetteCameraDelay

        # find pipette position at end time
        endPipPos = getPipettePositionAtTime(posEvents2, endTime)

        # find center of mass when the pipette crossed the center of the frame
        cs2 = np.cumsum(np.abs(profile[endIndex]))
        centerIndex2 = np.searchsorted(cs2, cs2.max() / 2, 'left')
        # centerPos = frames2[0].globalTransform().map(list(centerPosPx) + [0])
        yDistPx = centerIndex2 - len(interpCoords) // 2
        yDist = frames2[0].info()['pixelSize'][0] * yDistPx

        # # add 1/2 width of fov
        # halfFrameWidth = frames2[0].info()['pixelSize'][0] * (frames2[0].data().shape[0] //2)
        # centerPipPos2 = endPipPos + pipVector * halfFrameWidth
        centerPipPos2 = endPipPos + np.array([0, yDist, 0])

        # move to new center
        pipette.moveToGlobalNoPlanning(centerPipPos2, speed='fast', name=f"{pipette.name()} auto-calibrate move to new center").wait()

        # autofocus
        z_range = (startDepth - 500e-6, startDepth + 500e-6, 20e-6)
        # Sweep, never step: a 1 mm autofocus range at 20 um steps is 51 planes, and only
        # the frame-to-frame difference is read off it, so stopping at each one buys
        # nothing. This asked for the same thing with max_dz_per_frame=np.inf back when
        # the blur budget was the only mode switch there was.
        zStack = acquire_z_stack(imager, *z_range, mode="fast", name="finding pipette depth")
        zStackArray = np.stack([frame.data() for frame in zStack])
        zDiff = np.abs(np.diff(zStackArray.astype(float), axis=0))
        zProfile = zDiff.max(axis=2).max(axis=1)  # most-changed pixel in each frame
        zProfile -= scipy.stats.scoreatpercentile(zProfile, 20)
        zThreshold = 0.75 * zProfile.max()
        # most in-focus z index toward the tip; pipette tip should be near here
        zIndex = np.argwhere(zProfile > zThreshold)[0, 0]


        # find tip by looking for most-in-focusest point of largest object, in the direction of the tip
        tipFrame = zStack[zIndex]
        tipImg = zDiff[zIndex]
        smoothTipImg = scipy.ndimage.gaussian_filter(tipImg, 2)
        tipThreshold = scipy.stats.scoreatpercentile(smoothTipImg, 98)
        # tipThreshold = 0.5 * (smoothTipImg.max() + smoothTipImg.min())
        tipMask = scipy.ndimage.binary_erosion(smoothTipImg > tipThreshold)

        # find largest object, hope this is the pipette
        label = scipy.ndimage.label(tipMask)[0]
        objects = scipy.ndimage.find_objects(label)
        largest = None
        for i, obj in enumerate(objects):
            size = (obj[0].stop - obj[0].start) * (obj[1].stop - obj[1].start)
            if largest is None or size > largest[0]:
                largest = (size, i+1)

        # location of all pixels in largest object
        tipPixels = np.argwhere(label == largest[1])

        # find the pixel that is farthest in the direction the pipette points
        imgVector = frame_pipette_direction(zStack[0], pipVector)[:2]
        tipPixelDistanceAlongPipette = np.dot(tipPixels, imgVector)
        tippestPixel = tipPixels[np.argmax(tipPixelDistanceAlongPipette)]

        # this is our best guess as to the global position of the pipette tip
        globalPos = tipFrame.mapFromFrameToGlobal([tippestPixel[0], tippestPixel[1], 0])

        # do initial coarse registration: reset offset to detected position, center in frame
        pipette.resetGlobalPosition(globalPos)
        pipette.moveToGlobalNoPlanning(imager.globalCenterPosition(), 'fast', name=f"{pipette.name()} auto-calibrate coarse center").wait()

        # iteratively refine tip position until convergence
        pipette.iterativelyFindTip(30)
    finally:
        task = current_task()
        if task is not None:
            task.l = locals().copy()


def frame_pipette_direction(frame, pipVector):
    """Return the direction a pipette points in image coordinates for a frame"""
    frame_tr = frame.globalTransform().inverse
    imgVector = frame_tr.map(pipVector) - frame_tr.map([0, 0, 0])
    imgVector /= np.linalg.norm(imgVector)
    return imgVector


def interpolate_orthogonal_line(frames, bgFrame, pipVector):
    """Given a video in *frames* and a background frame to subtract, return
    a 2D slice of the video data across all frames and along the diagonal line that is
    orthogonal to the pipette x axis and passes through the center of the frame
    
    This is a cheaper way of measuring the cross-section of the pipette
    without having to rotate the entire video relative to the pipette yaw angle.

    Returns
    -------
        profile : ndarray of shape (n_frames, n_points)
            The 2D profile (frames, points) sliced from the video
        interpCoords : ndarray of shape (n_points, 2)
            The (row,col) image coordinates chosen to slice values from the video.
            len(interpCoords) == profile.shape[1]
    """
    center = np.array(frames[0].shape) // 2
    imgVector = frame_pipette_direction(frames[0], pipVector)
    orthoVector = np.array([imgVector[1], -imgVector[0]])  # 90 deg CW

    radiusPx = (center**2).sum()**0.5
    start = center - radiusPx * orthoVector
    interpCoords = start + np.arange(int(radiusPx*2))[:, np.newaxis] * orthoVector[np.newaxis, :]

    profile = np.empty((len(frames), interpCoords.shape[0]))
    for i,frame in enumerate(frames):
        profile[i] = scipy.interpolate.interpn(
            points=(np.arange(frame.shape[0]), np.arange(frame.shape[1])),
            values=frame.data() - bgFrame,
            xi=interpCoords,
            method='nearest',
            bounds_error=False,
            fill_value=0,
        )
    return profile, interpCoords


def watchMovingPipette(pipette: Pipette, imager: Camera, pos, speed):
    with imager.ensureRunning():
        pipRecorder = None
        imgFuture = None
        try:
            imgFuture = imager.acquireFrames()
            pipRecorder = pipette.startRecording()
            pipFuture = pipette.moveToGlobalNoPlanning(pos, speed=speed, name=f"{pipette.name()} watchMovingPipette")
            pipFuture.wait(timeout=40)  # for some reason one of these moves takes a long time to finish..
        finally:
            if pipRecorder is not None:
                pipRecorder.stop()
            if imgFuture is not None:
                imgFuture.stop()

    # return only position change events
    events = [ev for ev in pipRecorder.events if ev['event'] == 'position_change']

    return imgFuture.wait(), events


def getPipettePositionAtTime(events, time):
    pipTimes = [ev['event_time'] for ev in events]
    pipIndex = np.searchsorted(pipTimes, time, 'left')
    return events[pipIndex]['position']


def _upward_axis_directions(manipulator, pos):
    """Return +1 or -1 per device axis: the direction the current axis transform says raises the tip.

    An axis the transform calls level gets +1.
    """
    here = manipulator.mapDeviceToGlobalPosition(pos)[2]
    directions = []
    for axis in range(manipulator.nAxes):
        stepped = pos.copy()
        stepped[axis] += 1
        directions.append(-1 if manipulator.mapDeviceToGlobalPosition(stepped)[2] < here else 1)
    return directions


def _restore_saved_tip_offset(pipette: Pipette, saved_offset):
    """Put back the tip offset saved in the pipette's calibration file before the run.

    A failed iterativelyFindTip saves the offset it started from, which mid-sweep is a
    prediction through the transform being calibrated.
    """
    cal = pipette.readConfigFile('calibration')
    if cal.get('offset') == saved_offset:
        return
    if saved_offset is None:
        del cal['offset']
    else:
        cal['offset'] = saved_offset
    pipette.writeConfigFile(cal, 'calibration')


@asynch_with_qt_signals
def calibrate_manipulator_axes(pipette: Pipette, n_steps: int = 10, step_size: float = 50e-6):
    """Automatically collect axis calibration data for a manipulator using the pipette tip finder.

    Steps the manipulator along each axis in turn, starting from the same position every time,
    and locates the tip with `Pipette.iterativelyFindTip` after every step. Each axis is stepped
    in the direction the current axis transform says raises the tip; if the first step lowers it
    instead, the axis goes back to the start and is swept the other way. Each measured
    displacement must be within half a step of *step_size*, or the run fails.

    If the run fails, the manipulator retraces its sweep back to the start and the pipette's tip
    offset is restored. A stopped run leaves the manipulator where it stopped.

    Pre-conditions:
      - Pipette tip is in focus and visible in the camera frame.
      - Manipulator scale (meters per device unit) is correctly configured.
      - Stage and focus device are calibrated.
      - There is n_steps * step_size of clear travel upward along every axis.

    Parameters
    ----------
    pipette : Pipette
        The pipette device whose manipulator axes are being calibrated.
    n_steps : int
        Number of steps to take per axis. Total points collected per axis = n_steps + 1.
    step_size : float
        Distance to move per step, in meters. The tip must stay within the camera field of
        view after one step.

    Returns
    -------
    list of (device_pos, parent_pos, global_pos)
        The raw device position, and the measured tip position in the manipulator's parent
        coordinate system and in global coordinates. The (device_pos, parent_pos) pairs are
        ManipulatorAxesCalibrationWindow calibration points. On return the manipulator is at
        its start, the pipette's tip offset puts the tip at its measured start position, and
        the camera is centred there.
    """
    manipulator = pipette.parentStage
    parent_dev = manipulator.parentDevice()
    scale = np.abs(manipulator.getAxisScale())
    start_pos = np.asarray(manipulator.getPosition(), dtype=float)
    start_offset = pipette.offset.copy()
    saved_offset = pipette.readConfigFile('calibration').get('offset')
    upward = _upward_axis_directions(manipulator, start_pos)
    points = []

    def locate_tip():
        # iterativelyFindTip first centres the camera where the pipette predicts its tip, so
        # the prediction must be within a field of view of the real tip.
        pipette.iterativelyFindTip(10, go_to_tip_first=True)
        global_pos = np.asarray(pipette.globalPosition())
        parent_pos = global_pos if parent_dev is None else parent_dev.mapFromGlobal(global_pos)
        points.append((list(manipulator.getPosition()), list(parent_pos), list(global_pos)))
        return global_pos

    def return_to_start(start_global):
        manipulator.move(start_pos, 'slow', name=f"{manipulator.name()} calibrate return to start").wait()
        # Predicting the tip through the transform being calibrated would miss it by that
        # transform's error over the whole sweep; the measured start does not.
        pipette.resetGlobalPosition(start_global)
        pipette.focusTip().wait()

    def sweep(axis, direction, start_global, may_reverse):
        """Step *axis* away from the start. Return False, back at the start, if the first step
        lowered the tip and *may_reverse* is set."""
        last_global = start_global
        for step_idx in range(1, n_steps + 1):
            check_stop()
            set_state(f"axis {axis + 1}/{manipulator.nAxes}, step {step_idx}/{n_steps}")
            target = start_pos.copy()
            target[axis] += direction * step_idx * step_size / scale[axis]
            manipulator.move(
                target, 'slow', name=f"{manipulator.name()} calibrate axis {axis} step {step_idx}"
            ).wait()
            global_pos = locate_tip()
            moved = np.linalg.norm(global_pos - last_global)
            if not 0.5 * step_size <= moved <= 1.5 * step_size:
                raise RuntimeError(
                    f"{pipette.name()} tip moved {moved * 1e6:.1f} µm for a {step_size * 1e6:.1f} µm "
                    f"step of {manipulator.name()} axis {axis}; check the axis scale and the tip detection."
                )
            if may_reverse and step_idx == 1 and global_pos[2] < start_global[2] - 0.1 * step_size:
                points.pop()
                return_to_start(start_global)
                return False
            last_global = global_pos
        return True

    try:
        set_state("locating tip")
        start_global = locate_tip()
        for axis in range(manipulator.nAxes):
            if axis > 0:
                check_stop()
                set_state(f"axis {axis + 1}/{manipulator.nAxes}, locating tip at start")
                locate_tip()
            if not sweep(axis, upward[axis], start_global, may_reverse=True):
                sweep(axis, -upward[axis], start_global, may_reverse=False)
            set_state(f"axis {axis + 1}/{manipulator.nAxes}, returning to start")
            return_to_start(start_global)
    except Stopped:
        raise
    except Exception:
        # The way back to the start is the way the sweep just came.
        manipulator.move(start_pos, 'slow', name=f"{manipulator.name()} calibrate retreat to start").wait()
        pipette.setOffset(start_offset)
        raise
    finally:
        _restore_saved_tip_offset(pipette, saved_offset)

    return points
