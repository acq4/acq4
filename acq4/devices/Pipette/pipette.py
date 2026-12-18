from __future__ import annotations

import contextlib
import json
import os
import time
import weakref
from typing import List, Any

import numpy as np
from numpy import dtype, ndarray

import pyqtgraph as pg
from acq4.devices.Device import Device
from acq4.devices.OptomechDevice import OptomechDevice
from acq4.devices.Stage import Stage, MovePathFuture
from acq4.modules.Camera import CameraModuleInterface
from acq4.motion import MoveSpec
from acq4.util import Qt, ptime
from acq4.util.task import ManualQtFriendlyTask, asynch, raise_errors, sleep, synch
from acq4.util.target import Target
from coorx import AffineTransform
from pyqtgraph import Point, siFormat
from .tip_detection_overlay import TipDetectionOverlayDisplay
from .tracker import ResnetPipetteTracker
from ..Camera import Camera
from ..ControlSurface import UnsupportedControlFeature, acquireControlFromConfig
from ..InteractionSite import InteractionSite
from ...modules.Visualize3D.travelers_proxy import MovePathException
from ...util.PromptUser import prompt
from ...util.geometry import Plane
from ...util.imaging.sequencer import run_image_sequence

CamModTemplate = Qt.importTemplate('.cameraModTemplate')


def controlLabelFromConfig(conf, default, devName, name) -> str:
    """Return the text one ``controls:`` entry wants drawn on its key.

    Shared by :class:`Pipette` and
    :class:`~acq4.devices.PatchPipette.patchpipette.PatchPipette` so that ``label`` means
    the same thing in both blocks, and the same thing it already means in
    :class:`~acq4.devices.Microscope.Microscope`.

    Parameters
    ----------
    conf : dict
        The whole config entry for this control.
    default : str
        The auto-derived label, used when the entry carries no ``label``. For both devices
        that is the name the entry is declared under, which is what the key said before
        this option existed.
    devName : str
        Name of the device doing the binding, for the error message.
    name : str
        The name the entry is declared under, for the error message.

    Returns
    -------
    str
        The label to draw.

    Raises
    ------
    ValueError
        If ``label`` is present but blank -- ``''``, whitespace, or ``None``, which is what
        a bare ``label:`` with nothing after it evaluates to. A blank label is refused
        rather than obeyed: every bound key is supposed to say what it does, so a label
        emptied by a typo is a startup error rather than a silently unlabelled key. Omit
        ``label`` to get *default*.
    """
    if 'label' not in conf:
        return default
    label = '' if conf['label'] is None else str(conf['label'])
    if label.strip() == '':
        raise ValueError(
            f"{devName}: control {name!r} has an empty 'label'; a bound key is meant to say "
            f"what it does, so either give it text or leave 'label' out to label it "
            f"{default!r}"
        )
    return label


class Pipette(Device, OptomechDevice):
    """Represents a pipette or electrode attached to a motorized manipulator.

    This device provides a camera module interface for driving a motorized electrode holder:

    * Visually direct pipette tip via camera module
    * Automatically align pipette tip for diagonal approach to cells
    * Automatically calibrate pipette tip position (via Tracker)

    This device must be configured with a Stage as its parent.

    The local coordinate system of the device is configured such that the X axis points in the direction of the pipette
    tip, the Z axis points upward (same as global +Z), and the Y axis is the vector perpendicular to both X and Z.

    Configuration options:

    * **pitch** (float or 'auto', required): The angle of the pipette (in degrees) relative to the horizontal plane.
      Positive values point downward. This option must be specified in the configuration.
      If the value 'auto' is given, then the pitch is derived from the parent manipulator's X axis
      (or other specified by parentAutoAxis) pitch.

    * **yaw** (float or 'auto', required): The angle of the pipette (in degrees) relative to the global +X axis (points to the operator's right
      when facing the microscope).
      Positive values are clockwise from global +X. This option must be specified in the configuration.
      If the value 'auto' is given, then the yaw is derived from the parent manipulator's X axis
      (or other specified by parentAutoAxis) yaw.

    * **parentAutoAxis** (str, optional): One of '+x' (default), '-x', '+y', '-y', '+z', or '-z' indicating the axis and direction in the
      parent manipulator's coordinate system that points along the pipette and toward the tip. This axis
      is used by the *pitch* and *yaw* options when they are set to 'auto'. If the pipette is not parallel
      to one of these axes, then a numerical value must be provided for the pitch and/or yaw.

    * **searchHeight** (float, optional): The distance to focus above the sample surface when searching for pipette tips. This
      should be about 1-2mm, enough to avoid collisions between the pipette tip and the sample during search.
      Default is 2 * mm.

    * **searchTipHeight** (float, optional): The distance above the sample surface to bring the (putative) pipette tip position
      when searching for new pipette tips. For low working-distance objectives, this should be about 0.5 mm less
      than *searchHeight* to avoid collisions between the tip and the objective during search.
      Default is 1.5 * mm.

    * **approachHeight** (float, optional): The distance to bring the pipette tip above the sample surface when beginning
      a diagonal approach. Default is 100 * um.

    * **parkHeight** (float, optional): The distance above the sample surface to hold the tip at when parked (see
      :meth:`parkPosition`). Defaults to *approachHeight*, which is the height the motion planner already treats as
      clear of the tissue -- a smaller value would have every park planned as a slow entry *into* the sample.

    * **parkRadius** (float, optional): How far from the center of the occlusion circle a parked tip is held when no
      radius is given -- i.e. the plain "get out of the field of view" retraction. Default is 400 * um.

    * **recordingChambers** (list, optional): List of names of RecordingChamber devices that this Pipette is meant to work with.

    * **cleaningWell** (str, optional): Name of the well (RecordingChamber) device associated with
        this pipette for cleaning.

    * **reasonableTipOffsetDistance** (float, optional): When updating the tip offset, this is the maximum distance (in meters)
        from the original tip offset that is considered reasonable. If the tip offset is outside this distance,
        the user will be prompted to confirm the new offset. Default is 30 * um.

    * **tipDetection** (dict, optional): Selects the ML model that finds the tip in camera frames
        (:class:`~acq4.devices.Pipette.tracker.ResnetPipetteTracker` and
        :func:`~acq4.devices.Pipette.calibration.scan_pipette_z_stack`). Omit it to use
        acq4_automation's built-in model. Keys:

        * **checkpoint** (str): Path to a Neuron_Detection pipette checkpoint, e.g. a tip_bench
          ``best.pt``. Required when this block is present.
        * **modelType** (str, optional): ``unet_mobilenetv4_boxes`` (pd4, the default), ``x1``,
          ``x1_outline`` or ``x1_focus``. These need the neuron-detection package installed in acq4's
          environment; X1 needs a version that ships ``tip_bench``.
        * **showMasks** (bool, optional): Briefly overlay each tracker detection's masks, tip
          box and tip on the Camera window, fading out over about 10 s. Default True. A
          display option only: it is not passed to the detector and needs no checkpoint.

      Example::

          tipDetection:
              checkpoint: 'C:/models/x1_acq4_only_v2_z10/best.pt'
              modelType: 'x1'

    * **controls** (dict, optional): Physical controls on a
      :class:`~acq4.devices.ControlSurface.ControlSurface` (a Stream Dock, an X-Keys pad) to bind to
      named moves of this pipette. The block is a dict of named actions; each value is a control
      address (``device``, ``type``, ``page``, ``key``) plus that action's own options. Pressing the
      control sends the tip to that location through :meth:`moveTo`.

      The accepted names are the destinations this device works out for itself: ``home``, ``search``,
      ``approach``, ``target``, ``aboveTarget`` and ``park``. Any other name is accepted only if its
      entry gives an explicit ``position``, which may name a position stored by :meth:`savePosition`
      or an interaction-site role (``clean``, ``rinse``, ``refill``).

      Per-action options:

      label : str
          Text drawn on the key, where the key can draw text. Defaults to the name the entry
          is declared under, which is what the key said before this option existed. A
          binding name is not always a good label on a 72x72 key -- ``aboveTarget`` is one
          long unbreakable word and shrinks to almost nothing -- so a short label such as
          ``'above tgt'`` goes here. Spelled as
          :class:`~acq4.devices.Microscope.Microscope` spells it. An explicitly empty label
          is refused rather than drawn: an unlabelled key is what the option exists to
          avoid.
      speed : float or str
          Speed for the move, as accepted by :meth:`moveTo`. Defaults to ``'fast'``.

      The control surface must be declared *before* this device in ``devices.cfg``: devices are
      constructed in file order and the surface is looked up by name while this device is being
      built, exactly as ``parentDevice`` is.

    Standard OptomechDevice configuration options (see OptomechDevice base class):

    * **parentDevice** (str, required): Name of parent Stage device (manipulator)

    * **transform** (dict, optional): Spatial transform relative to parent device

    Example configuration::

        PatchPipette1:
            driver: 'Pipette'
            parentDevice: 'Manipulator1'
            pitch: 15.0
            yaw: 45.0
            searchHeight: 2 * mm
            approachHeight: 100 * um
            recordingChambers: ['Chamber1']
            cleaningWell: 'CleaningWell1'
            controls:
                home: {'device': 'Dock', 'type': 'button', 'page': 0, 'key': [0, 0]}
                approach: {'device': 'Dock', 'type': 'button', 'page': 0, 'key': [0, 1], 'speed': 'slow'}
                target: {'device': 'Dock', 'type': 'button', 'page': 0, 'key': [0, 2], 'speed': 'slow'}
                park: {'device': 'Dock', 'type': 'button', 'page': 0, 'key': [0, 3]}
                aboveTarget: {'device': 'Dock', 'type': 'button', 'page': 0, 'key': [1, 1], 'label': 'above tgt'}
                cleanPot: {'device': 'Dock', 'type': 'button', 'page': 0, 'key': [1, 0], 'position': 'clean'}
    """

    sigTargetChanged = Qt.Signal(object, object)
    sigCalibrationChanged = Qt.Signal(object)
    sigTipDetected = Qt.Signal(object, object)  # frame, tip detection result

    # move start/finish are used for recording coarse movement information;
    # they are not emitted for every transform change.
    sigMoveStarted = Qt.Signal(object, object)  # self, pos
    sigMoveFinished = Qt.Signal(object, object)  # self, pos
    sigMoveRequested = Qt.Signal(object, object, object, object)  # self, pos, speed, opts

    def __init__(self, deviceManager, config, name):
        Device.__init__(self, deviceManager, config, name)
        OptomechDevice.__init__(self, deviceManager, config, name)
        self.moving = False
        self._scopeDev = None
        self._imagingDev = None
        self._boundaries = None
        self._opts = {
            'searchHeight': config.get('searchHeight', 2e-3),
            'searchTipHeight': config.get('searchTipHeight', 1.5e-3),
            'approachHeight': config.get('approachHeight', 100e-6),
            # Deliberately defaulted to approachHeight rather than to its own
            # number: approachDepth() is the boundary the motion planner uses to
            # decide whether a destination is inside the tissue, so a park below
            # it would be planned as a slow linear entry into the sample instead
            # of the retraction it is.
            'parkHeight': config.get('parkHeight', config.get('approachHeight', 100e-6)),
            'parkRadius': config.get('parkRadius', 400e-6),
            'cleanApproachHeight': config.get('cleanApproachHeight', 1500e-6),
            'showCameraModuleUI': config.get('showCameraModuleUI', False),
        }

        parent = self
        while True:
            parent = parent.parentDevice()
            if isinstance(parent, Stage):
                break
        self.parentStage: Stage = parent
        if not isinstance(self.parentStage, Stage):
            raise Exception(
                f"Pipette device requires some type of translation stage as its parentDevice (got {parent})."
            )

        parent.sigOrientationChanged.connect(self.clearSavedOffsets)
        self.keepOnStepping = True

        self._camInterfaces = weakref.WeakKeyDictionary()

        self.target = None

        self.tipDetectionArgs()  # reject a malformed tipDetection block at startup, not mid-experiment

        cal = self.readConfigFile('calibration')
        self.offset = np.array(cal.get('offset', [0, 0, 0]))
        # kept for backward compatibility
        self._calibratedPitch = cal.get('pitch', None)
        self._calibratedYaw = cal.get(
            'yaw', cal.get('angle', None)
        )  # backward support for old 'angle' config key

        self._globalDirection = None
        self._localDirection = None

        # timer used to emit sigMoveFinished when no motion is detected for a certain period
        self.moveTimer = Qt.QTimer()
        self.moveTimer.timeout.connect(self.positionChangeFinished)
        self.sigGlobalTransformChanged.connect(self.positionChanged)

        # If parent orientation changes (probably due to being recalibrated), update pitch/yaw angles if needed.
        parent.sigOrientationChanged.connect(self._directionChanged)

        self._updateTransform()

        self.tracker = ResnetPipetteTracker(self)
        deviceManager.declareInterface(name, ['pipette'], self)

        target = self.readConfigFile('target').get('targetGlobalPosition', None)
        if target is not None:
            self.setTarget(target)

        # No Panic Lock abort callback here: every Pipette motion goes through
        # self.parentStage, which registers its own ("Panic Lock Spec.md" §5.2).

        self._site_assignments: dict[str, str | None] = {}
        self._loadSiteAssignments()

        self._boundControls = {}  # config name -> Control
        self._moveControls = {}  # Control -> binding dict
        self._lastControlMove = None  # future of the most recent control-driven move
        self._setupControls(config)

    def getGeometry(self, name=None):
        if isinstance(self.config.get("geometry"), dict):
            defaults = {'color': (0, 1, 0.2, 1)}
            defaults.update(self.config["geometry"])
            self.config["geometry"] = defaults
        return super().getGeometry(name)

    def getBoundaries(self) -> List[Plane]:
        if self._boundaries is None:
            self._boundaries = []
            for plane in self.parentStage.getBoundaries():
                mapped_pt = self._solveMyGlobalPosition(plane.point)
                mapped_vec = self._solveMyGlobalPosition(plane.point + plane.normal) - mapped_pt
                new_name = self.name() + " " + plane.name.partition(" ")[2]
                self._boundaries.append(Plane(mapped_vec, mapped_pt, new_name))

        return self._boundaries

    def moveTo(self, position: str, speed, raiseErrors=False, **kwds):
        """Move the pipette tip to a named position, with safe motion planning.

        Named computed positions (home, search, approach, target, aboveTarget, park) delegate
        to the corresponding go*() method which resolves the target coordinate(s) and calls the
        global motion planner.  Stored positions use the global planner directly.

        If *raiseErrors* is True, then an exception will be raised if the move fails.
        """
        go_methods = {
            'home': self.goHome,
            'search': self.goSearch,
            'approach': self.goApproach,
            'target': self.goTarget,
            'aboveTarget': self.goAboveTarget,
            'park': self.goPark,
        }
        _site_roles = {'clean': 'clean', 'rinse': 'rinse', 'refill': 'refill'}
        if position in go_methods:
            future = go_methods[position](speed=speed, **kwds)
        elif position in _site_roles and self.getSiteFor(_site_roles[position]) is not None:
            future = self.getSiteFor(_site_roles[position]).moveToInteract(self, speed=speed)
        else:
            saved_pos = self.loadPosition(position)
            if saved_pos is None:
                raise ValueError(f"Unknown pipette move position {position!r}")
            future = self.dm.move(
                MoveSpec(self, np.asarray(saved_pos, dtype=float), speed=speed),
                name=f"move {self.name()} to {position}",
            )

        if raiseErrors is not False:
            raise_errors(
                future,
                message=f"Move to {position} position failed ({{error}}); requested from:\n{{stack}}",
            )
        return future

    def savePosition(self, name, pos=None):
        """Store a position in global coordinates for later use.

        If no position is provided, then the current position of the pipette tip is used.
        """
        if pos is None:
            pos = self.globalPosition()
        manip_pos = self._solveGlobalStagePosition(pos)
        manip: Stage = self.parentStage
        manip.checkRangeOfMotion(manip_pos, name, tolerance=0)

        cache = self.readConfigFile('stored_positions')
        cache[name] = list(pos)
        self.writeConfigFile(cache, 'stored_positions')
        self.checkRangeOfMotion(pos, name)

    def loadPosition(self, name, default=None):
        """Return a previously saved position."""
        cache = self.readConfigFile('stored_positions')
        return cache.get(name, default)

    def checkRangeOfMotion(self, pos, name, tolerance=500e-6):
        """Warn user if the position (in global coordinates) is within 500µm of the manipulator's range of motion."""
        manipulator: Stage = self.parentStage
        manipulator.checkRangeOfMotion(self._solveGlobalStagePosition(pos), name, tolerance)

    # --------------------------------------------------------- control surface bindings

    #: Move destinations this device works out for itself, each resolved by the matching
    #: ``go*()`` method through :meth:`moveTo`. These are the names :meth:`controlNames`
    #: accepts with no further configuration; anything else needs an explicit ``position``.
    computedMoveNames = ('home', 'search', 'approach', 'target', 'aboveTarget', 'park')

    def _setupControls(self, config):
        """Acquire and bind every control named in the ``controls:`` config block.

        A missing or empty block is a no-op, so a pipette on a rig with no control surface
        costs nothing. Runs at the end of :meth:`Pipette.__init__`, once the parent stage,
        the calibration and the stored site assignments are all in place, because a binding
        paints its key immediately.

        Parameters
        ----------
        config : dict
            This device's configuration.
        """
        conf = config.get('controls', None)
        if not conf:
            return
        if not isinstance(conf, dict):
            raise TypeError(
                f"{self.name()}: 'controls' must be a dict of named control specs, not "
                f"{type(conf).__name__}"
            )
        for name, spec in conf.items():
            control = acquireControlFromConfig(spec, owner=self)
            self._boundControls[name] = control
            self.bindControl(name, control, spec)

    def controlNames(self) -> list:
        """Return the action names accepted in the ``controls:`` config block.

        These are the move destinations this device computes for itself. An entry under any
        other name is still accepted if it names its destination explicitly with
        ``position``; see :meth:`bindControl`.
        """
        return list(self.computedMoveNames)

    def bindControl(self, name, control, conf):
        """Give *control* the behaviour named *name* in the ``controls:`` config block.

        Dispatch is open: a subclass overrides this, handles its own names and delegates
        anything else back here with ``Pipette.bindControl(self, name, control, conf)``.

        Parameters
        ----------
        name : str
            The key this control was declared under. One of :attr:`computedMoveNames`, or
            any name at all when the entry carries a ``position``. It is also the key's
            default label; ``label`` overrides that.
        control : Control
            The control, already acquired for this device.
        conf : dict
            The whole config entry, so that an action can read its own options (this
            action's ``speed``, ``position`` and ``label``) alongside the address.

        Raises
        ------
        ValueError
            If *name* is not an action this device offers, or if *control* cannot drive it.
        """
        opts = conf if isinstance(conf, dict) else {}
        position = opts.get('position', name)
        if name not in self.computedMoveNames and 'position' not in opts:
            raise ValueError(
                f"{self.name()}: unknown control name {name!r} in the 'controls:' config "
                f"block; {type(self).__name__} accepts {sorted(self.controlNames())}, or any"
                f" name whose entry gives an explicit 'position' (a position stored by "
                f"savePosition(), or an interaction-site role)"
            )
        self._bindMoveButton(name, position, control, opts)

    def _bindMoveButton(self, name, position, control, opts):
        """Bind a press of *control* to a move to the named *position*.

        Raises
        ------
        ValueError
            If *control* reports no press input, so that a fader or a non-pressable dial in
            the config is a startup error rather than a button that silently never fires.
        """
        caps = control.capabilities()
        if not caps['input'].get('press'):
            raise ValueError(
                f"{self.name()}: move control {name!r} is bound to {control}, which reports "
                f"no press input; a named move needs a control that can be pressed"
            )
        label = controlLabelFromConfig(opts, name, self.name(), name)
        self._moveControls[control] = {
            'name': name,
            'label': label,
            'position': position,
            'speed': opts.get('speed', 'fast'),
            'control': control,
        }
        control.sigPressed.connect(self._moveButtonPressed)
        self._labelMoveControl(name, label, control, caps)

    def _labelMoveControl(self, name, label, control, caps):
        """Write *label* on *control*, or say once that it cannot be written on.

        Output belongs to each control surface rather than to a generic interface, so what
        a key can be made to show is settled here, at bind time, from what this control
        offers and says it offers: a Stream Dock key has a little display, and an X-Keys
        key has two LEDs and no pixels at all. A key that cannot carry its label still
        starts its move.

        Parameters
        ----------
        name : str
            The name the entry is declared under, for the log line only.
        label : str
            The text to draw: the entry's ``label``, or *name* by default.
        control : Control
            The control, already acquired for this device.
        caps : dict
            *control*'s capabilities, as already read by the caller.

        Returns
        -------
        bool
            Whether the label reached the control.
        """
        if hasattr(control, 'setText') and caps['output'].get('text'):
            try:
                control.setText(label)
                return True
            except UnsupportedControlFeature:
                pass  # the class offers it, this control does not
        self.logger.warning(
            f"{self.name()}: {control} cannot draw text, so move control {name!r} will not "
            f"be labelled {label!r}. The button still starts the move."
        )
        return False

    def _moveButtonPressed(self, control):
        """Start the move bound to *control*. Always runs on the GUI thread.

        No Panic Lock check of its own: :meth:`moveTo` reaches the global motion planner
        either through a ``go*()`` method or directly, and the planner checks
        ``globalHalt`` before it reserves a single device ("Panic Lock Spec." 6.1/6.2). A
        refused move lands in the log below like any other failure, because a button press
        has no caller to raise at.
        """
        binding = self._moveControls.get(control)
        if binding is None:
            return
        try:
            self._lastControlMove = self.moveTo(binding['position'], binding['speed'])
        except Exception:
            self.logger.exception(
                f"{self.name()}: control-driven move to {binding['position']!r} failed"
            )

    def _releaseControls(self):
        """Release every control claimed from the ``controls:`` config block.

        Called from :meth:`quit`, so that a re-created device or a reopened window can
        claim the same controls again -- :meth:`Control.acquire` is strictly once until
        released. Signals are disconnected wholesale: acquisition is exclusive, so nothing
        else is listening to a control this device owns.

        Tolerates a device whose construction did not get as far as binding anything, since
        the Manager quits what it has when a rig fails to come up.
        """
        for control in getattr(self, '_boundControls', {}).values():
            for signal in (
                control.sigPressed,
                control.sigReleased,
                control.sigMoved,
                control.sigTouched,
            ):
                try:
                    signal.disconnect()
                except (TypeError, RuntimeError):
                    pass
            try:
                control.release()
            except Exception:
                self.logger.exception(f"{self.name()}: failed to release {control}")
        self._boundControls = {}
        self._moveControls = {}

    def scopeDevice(self):
        if self._scopeDev is None:
            imdev = self.imagingDevice()
            self._scopeDev = imdev.scopeDev
        return self._scopeDev

    def imagingDevice(self) -> Camera:
        if self._imagingDev is None:
            name = self.config.get('imagingDevice', None)
            if name is None:
                cams = self.dm.listInterfaces('camera')
                if len(cams) == 1:
                    name = cams[0]
                else:
                    raise Exception(
                        "Pipette requires either a single imaging device available "
                        f"(found {len(cams)}) or 'imagingDevice' specified in its configuration."
                    )
            self._imagingDev = self.dm.getDevice(name)
        return self._imagingDev

    def quit(self):
        self._releaseControls()

    def stop(self):
        # thread safety? if a user starts a new stepwise movement simultaneous with stopping, they
        # deserve to have to stop a second or even third time.
        self.keepOnStepping = False
        self.parentStage.stop()

    def deviceInterface(self, win):
        """Return a widget with a UI to put in the device rack"""
        return PipetteDeviceGui(self, win)

    def cameraModuleInterface(self, win):
        iface = PipetteCamModInterface(self, win, showUi=self._opts['showCameraModuleUI'])
        self._camInterfaces[iface] = None
        return iface

    def visualize3DAdapter(self, win):
        from acq4.devices.Pipette.visualization import PipetteVisualizerAdapter
        return PipetteVisualizerAdapter(self, win)

    _TIP_DETECTION_ARGS = {
        "checkpoint": "neuron_detection_checkpoint",
        "modelType": "neuron_detection_model_type",
    }

    _TIP_DETECTION_DISPLAY_OPTIONS = ("showMasks",)

    def tipDetectionArgs(self) -> dict:
        """Keyword arguments for acq4_automation's do_pipette_tip_detection, from *tipDetection*."""
        conf = self.config.get("tipDetection") or {}
        known = set(self._TIP_DETECTION_ARGS) | set(self._TIP_DETECTION_DISPLAY_OPTIONS)
        unknown = set(conf) - known
        if unknown:
            raise ValueError(f"Unknown tipDetection option(s) {sorted(unknown)}; expected {sorted(known)}")
        detectorConf = {key: value for key, value in conf.items() if key in self._TIP_DETECTION_ARGS}
        if detectorConf and "checkpoint" not in detectorConf:
            raise ValueError("tipDetection needs a checkpoint")
        return {self._TIP_DETECTION_ARGS[key]: value for key, value in detectorConf.items()}

    def showTipDetection(self, frame, result):
        """Overlay a tip detection *result* on *frame* in every Camera window, unless
        *tipDetection.showMasks* is False. Safe to call from any thread; returns at once."""
        if (self.config.get("tipDetection") or {}).get("showMasks", True):
            self.sigTipDetected.emit(frame, result)

    def tipOffsetIsReasonable(self, pos) -> bool:
        dist = np.linalg.norm(np.array(self.mapToGlobal((0, 0, 0))) - pos)
        return dist < self.config.get("reasonableTipOffsetDistance", 30e-6)

    def newPipetteTipOffsetIsReasonable(self, pos) -> bool:
        cal = self.readConfigFile('calibration')
        if 'offset history' in cal and len(cal['offset history']) > 10:
            avg = np.mean(cal['offset history'], axis=0)
            sigma = np.std(np.linalg.norm(np.array(cal['offset history']) - avg, axis=1))
            if np.linalg.norm(np.array(pos) - avg) > 3 * sigma:
                return False
        return True

    @asynch
    def setTipOffsetIfAcceptable(self, pos):
        if self.tipOffsetIsReasonable(pos):
            self.resetGlobalPosition(pos)
        else:
            dist = np.linalg.norm(np.array(self.mapToGlobal((0, 0, 0))) - pos)
            dist = siFormat(dist, suffix='m', precision=3)
            button_text = prompt(
                title="Pipette displacement detected",
                text=f"The tip offset for {self.name()} is {dist} off from its initial value.",
                extra_text="Do you want to use it, discard it or override all historic offsets?",
                choices=["Use", "Discard", "Override"],
            )
            if button_text == "Use":
                self.recordTipOffsetInHistory(pos)
            elif button_text == "Discard":
                return False
            elif button_text == "Override":
                self.overrideTipOffsetHistory(pos)
            else:
                raise AssertionError("Unknown button clicked")
        return True

    @asynch
    def setNewPipetteTipOffsetIfAcceptable(self, pos):
        """Returns whether the tip position was saved. Otherwise, the user requested a re-do."""
        if self.newPipetteTipOffsetIsReasonable(pos):
            self.recordTipOffsetInHistory(pos)
        else:
            button_text = prompt(
                title="Initial tip offset outlier",
                text=f"The tip offset for {self.name()} is outside of its normal range.",
                extra_text="Do you want to include this outlier, discard the value, override all historic "
                "offsets, or only use this as a temporary offset?",
                choices=["Include", "Discard", "Override", "Temporary"],
            )
            if button_text == "Include":
                self.recordTipOffsetInHistory(pos)
            elif button_text == "Discard":
                return False
            elif button_text == "Override":
                self.overrideTipOffsetHistory(pos)
            elif button_text == "Temporary":
                self.setTipOffset(pos)
            else:
                raise AssertionError("Unknown button clicked")
        return True

    def recordTipOffsetInHistory(self, pos):
        self.resetGlobalPosition(pos)
        cal = self.readConfigFile('calibration')
        cal['offset'] = list(self.offset)
        cal.setdefault('offset history', []).append(cal['offset'])
        cal['offset history'] = cal['offset history'][-20:]
        self.writeConfigFile(cal, 'calibration')

    def overrideTipOffsetHistory(self, pos):
        self.resetGlobalPosition(pos)
        cal = self.readConfigFile('calibration')
        cal['offset'] = list(self.offset)
        cal['offset history'] = [cal['offset']]
        self.writeConfigFile(cal, 'calibration')

    def clearSavedOffsets(self, parent):
        """Clear the saved offsets if the parent manipulator's axes are re-calibrated."""
        cal = self.readConfigFile('calibration')
        if 'offset history' in cal:
            del cal['offset history']
            self.writeConfigFile(cal, 'calibration')

    def setTipOffset(self, pos):
        """Given a global position, set the offset such that the pipette tip is located at that position."""
        self.resetGlobalPosition(pos)
        cal = self.readConfigFile('calibration')
        cal['offset'] = list(self.offset)
        self.writeConfigFile(cal, 'calibration')

    def averageHistoricOffset(self):
        cal = self.readConfigFile('calibration')
        if 'offset history' in cal and len(cal['offset history']) > 0:
            return np.mean(cal['offset history'], axis=0)
        else:
            return self.offset

    @asynch
    def saveManualTipPosition(self, stack=True):
        path = os.path.join(self.configPath(), "manual-calibrations")
        path = self.dm.configFileName(path)
        path = self.dm.dirHandle(path, create=True)

        pip_info = {
            "tip position": self.globalPosition(),
            "axis yaw": self.yawAngle(),
            "axis pitch": self.pitchAngle(),
        }

        cam: Camera = self.imagingDevice()
        with cam.ensureRunning():
            img = cam.acquireFrames(n=1, ensureFreshFrames=True).wait()[0]
        img.addInfo(pip_info)
        timestamp = time.strftime("%Y%m%d-%H%M%S")
        path.writeFile(
            img.data(),
            f"manual-calibration-{timestamp}.ma",
            info=img.info(),
            autoIncrement=True,
        )
        if stack:
            depth = cam.getFocusDepth()
            is_below_surface = depth <= self.scopeDevice().getSurfaceDepth()
            scan_dist = (2 + (np.random.random()**2) * (100 if is_below_surface else 100)) * 1e-6
            step = max(1e-6, scan_dist / 4)
            try:
                seq_future = run_image_sequence(
                    cam,
                    z_stack=(depth - scan_dist, depth + scan_dist, step),
                    storage_dir=path,
                    name="manual calibration stack",
                )
                seq_future.wait()
            finally:
                cam.setFocusDepth(depth, name=f"{cam.name()} restore focus after {self.name()} manual calibration stack").wait()
            fh = seq_future.imagesSavedIn
            info = {
                **fh.info(),
                **pip_info,
            }
            fh.setInfo(info)

    def resetGlobalPosition(self, pos):
        """Set the device transform such that the pipette tip is located at the global position *pos*.

        This method is for recalibration; it does not physically move the device.
        """
        pos = self.mapGlobalToParent(np.array(pos))  # put the offset into our manipulator's coordinates
        self.setOffset(pos)  # then that becomes our translation offset

    def setOffset(self, offset):
        self.offset = np.array(offset)
        self._updateTransform()
        self.sigCalibrationChanged.emit(self)

    def _updateTransform(self):
        x = self.globalDirection()
        x[2] = 0
        x = x / np.linalg.norm(x)
        z = np.array([0, 0, 1])
        y = np.cross(z, x)  # +y points left when looking down +x
        y = y / np.linalg.norm(y)
        tr = AffineTransform(dims=(3, 3))
        tr.set_mapping(
            np.asarray([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]]),  # local
            np.asarray([[0, 0, 0], x, y, z]) + self.offset,  # parent
        )
        self.setDeviceTransform(tr)

    def _directionChanged(self):
        """Orientation has changed"""
        self._globalDirection = None
        self._localDirection = None
        self._updateTransform()

    def saveCalibration(self):
        cal = self.readConfigFile('calibration')
        cal['offset'] = list(self.offset)

        # kept for backward compatibility
        if self._calibratedPitch is not None:
            cal['pitch'] = self._calibratedPitch
        if self._calibratedYaw is not None:
            cal['yaw'] = self._calibratedYaw

        self.writeConfigFile(cal, 'calibration')

    def yawAngle(self):
        """Return the yaw (azimuthal angle) of the electrode around the Z-axis in degrees.

        Value is returned in degrees such that an angle of 0 indicate the tip points along the positive x axis,
        and 90 points along the positive y axis.
        """
        if 'yaw' not in self.config:
            # for backward compatibility
            if self._calibratedYaw is not None:
                return self._calibratedYaw
            raise ValueError(f"Yaw angle is not configured for {self.name()}")
        if self.config['yaw'] == 'auto':
            return self._manipulatorOrientation()['yaw']
        else:
            return self.config['yaw']

    def pitchAngle(self):
        """Return the pitch of the electrode in degrees (angle relative to horizontal plane).

        For positive angles, the pipette tip points downward, toward -Z.
        """
        if 'pitch' not in self.config:
            # for backward compatibility
            if self._calibratedPitch is not None:
                return self._calibratedPitch
            raise ValueError(f"Pitch angle is not configured for {self.name()}")
        if self.config['pitch'] == 'auto':
            return self._manipulatorOrientation()['pitch']
        else:
            return self.config['pitch']

    def _manipulatorOrientation(self) -> dict:
        axis = self.config.get('parentAutoAxis', '+x')
        return self.parentStage.calculatedAxisOrientation(axis)

    def yawRadians(self):
        return self.yawAngle() * np.pi / 180.0

    def pitchRadians(self):
        return self.pitchAngle() * np.pi / 180.0

    def goHome(self, speed='fast', **kwds):
        """Extract pipette tip diagonally, then move to home position.

        Always routes through the global motion planner so that any
        post-interaction cleanup steps are included when needed.
        """
        return self.dm.move(
            MoveSpec(self, self.homePosition(), speed=speed),
            name=f"move {self.name()} to home",
        )

    def homePosition(self) -> ndarray[Any, dtype[Any]]:
        manipulator = self.parentDevice()
        manip_home = manipulator.homePosition()
        if manip_home is None:
            raise RuntimeError(f"No home position defined for {manipulator.name()}")
        global_move = np.asarray(manip_home) - np.asarray(manipulator.globalPosition())
        end_pos = np.asarray(self.globalPosition()) + global_move
        return end_pos

    def goSearch(self, speed='fast', distance=0):
        """Focus the scope above the surface, then move the tip to the search position.

        *distance* moves the target back along the pipette axis, away from the camera center
        (toward the manipulator), so that several pipettes searching at once stay apart.
        Negative values place the tip past the center.
        """
        scope = self.scopeDevice()
        cam = self.imagingDevice()
        surfaceDepth = scope.getSurfaceDepth()
        if surfaceDepth is None:
            raise ValueError("Cannot determine search position; surface depth is not defined.")

        scope_pos = np.array(scope.globalPosition())
        scope_pos[2] = surfaceDepth + self._opts["searchHeight"]

        globalCenter = cam.globalCenterPosition("roi")
        globalCenter[2] = surfaceDepth + self._opts["searchTipHeight"]
        target = globalCenter - self.globalDirection() * distance

        return self.dm.move(
            MoveSpec(scope, scope_pos, speed=speed),
            MoveSpec(self, target, speed=speed),
            name=f"move {self.name()} to search",
        )

    def goApproach(self, speed, **kwds):
        """Move the tip to approach depth above the target, aligned along the pipette axis."""
        approach_pos = self.positionAtDepth(self.approachDepth(), start=self.targetPosition())
        return self.dm.move(
            MoveSpec(self, approach_pos, speed=speed),
            name=f"move {self.name()} to approach",
        )

    def goTarget(self, speed, **kwds):
        """Move the tip to the current target position."""
        return self.dm.move(
            MoveSpec(self, self.targetPosition(), speed=speed),
            name=f"move {self.name()} to target",
        )

    @asynch
    def goAboveTarget(self, speed, **kwds):
        """Move the tip to above the target for calibration, then recenter the scope.

        The tip arrives via a short hysteresis-correction approach (100 µm back along the
        pipette axis) before settling at the final position.
        """
        scope = self.scopeDevice()

        target = self.targetPosition()
        surfaceDepth = scope.getSurfaceDepth()
        above_target = np.array(target)
        above_target[2] = max(surfaceDepth, target[2]) + 50e-6

        # Approach from 100 µm back along the pipette axis to normalize hysteresis.
        hysteresis_wp = above_target + self.globalDirection() * -100e-6
        self.dm.move(
            MoveSpec(self, hysteresis_wp, speed=speed),
            MoveSpec(scope, above_target, speed=speed),
            name=f"move {self.name()} to hysteresis waypoint above target",
        ).wait()
        self.dm.move(
            MoveSpec(self, above_target, speed=speed),
            name=f"move {self.name()} to above target",
        ).wait()

    def goPark(self, speed='fast', center=None, radius=None, height=None, **kwds):
        """Retract the tip to a parking position just above the sample surface and clear of
        an occlusion circle. See :meth:`parkPosition` for what that circle means.
        """
        return self.dm.move(
            MoveSpec(
                self,
                self.parkPosition(center=center, radius=radius, height=height),
                speed=speed,
            ),
            name=f"move {self.name()} to park",
        )

    def parkPosition(self, center=None, radius=None, height=None) -> np.ndarray:
        """Return the global position where this pipette parks while it is not needed in the
        sample.

        A parked tip is out of the tissue (so it stops leaking internal into it) and out of
        the objective's way over the region still to be worked, while staying close enough
        to come back down without a full home-and-approach cycle.

        The region to stay out of is given as an *occlusion circle* in the horizontal plane:
        *center* (a global position; only its x and y are read, defaulting to the center of
        the imaging device's ROI) and *radius* (defaulting to the *parkRadius* config
        option). The caller owns the padding -- this puts the tip exactly *radius* from the
        center, so a caller that wants clearance beyond the cells it measured adds that to
        the radius it passes.

        The tip is retracted *backwards along its own axis* to get there, which is the one
        direction that also carries the shaft away from the circle: everything behind the tip
        is further out and higher up. A pipette mounted vertically therefore has no parking
        position at all, and asking for one raises.

        *height* is metres above the detected sample surface, defaulting to the *parkHeight*
        config option.
        """
        scope = self.scopeDevice()
        surfaceDepth = scope.getSurfaceDepth()
        if surfaceDepth is None:
            raise ValueError("Cannot determine park position; surface depth is not defined.")
        if height is None:
            height = self._opts['parkHeight']
        if radius is None:
            radius = self._opts['parkRadius']
        if center is None:
            center = self.imagingDevice().globalCenterPosition("roi")
        center = np.asarray(center, dtype=float)

        # The pipette axis projected into the horizontal plane, pointing the way the tip
        # points -- so subtracting it walks back along the shaft.
        lateral = self.globalDirection()[:2]
        norm = np.linalg.norm(lateral)
        if norm < 1e-9:
            raise ValueError(
                f"Cannot determine park position for {self.name()}: its axis is vertical "
                f"(pitch {self.pitchAngle()}°), so retracting along it does not move the "
                f"tip out of the occlusion circle."
            )
        pos = np.empty(3, dtype=float)
        pos[:2] = center[:2] - (lateral / norm) * radius
        pos[2] = surfaceDepth + height
        return pos

    def isParked(self, center=None, radius=None, height=None, tolerance=10e-6) -> bool:
        """Return True if the tip is already clear of the occlusion circle described by
        *center*/*radius*/*height* -- at or above the park height, and at or beyond the park
        radius from the center.

        Deliberately weaker than "is at parkPosition()": anywhere further out and higher up
        (the home position, a cleaning well, the search position) is already clear, and
        driving such a tip back down to the park position would be a move in the wrong
        direction. This is what lets a park be asked for twice without it being made twice.
        """
        scope = self.scopeDevice()
        surfaceDepth = scope.getSurfaceDepth()
        if surfaceDepth is None:
            raise ValueError("Cannot tell whether the pipette is parked; surface depth is not defined.")
        if height is None:
            height = self._opts['parkHeight']
        if radius is None:
            radius = self._opts['parkRadius']
        if center is None:
            center = self.imagingDevice().globalCenterPosition("roi")
        center = np.asarray(center, dtype=float)
        pos = np.asarray(self.globalPosition(), dtype=float)
        if pos[2] < surfaceDepth + height - tolerance:
            return False
        return np.linalg.norm(pos[:2] - center[:2]) >= radius - tolerance

    def _movePath(self, path, name=None) -> MovePathFuture:
        """
        move along a path defined in global coordinates.
        Format is [(pos, speed, linear, explanation), ...]
        returns the movefuture of the last move.
        WARNING: This method does _not_ implement any motion planning.
        """

        self.sigMoveRequested.emit(self, path[-1][0], None, {'path': path, 'name': name})
        stagePath = []
        for pos, speed, linear, explanation in path:
            stagePos = self._solveGlobalStagePosition(pos)
            stagePath.append(
                {
                    'globalPos': stagePos,
                    'speed': speed,
                    'linear': linear,
                    'explanation': explanation,
                }
            )

        stage = self.parentStage
        try:
            return stage.movePath(stagePath, name=name)
        except MovePathException as e:
            e.offset_points(self.offset)
            adapter = self.dm.getOrLoadModule("Visualize3D").window().findAdapter(lambda a: a.device == self)
            e.visualize(adapter)
            raise e

    def approachDepth(self):
        """Return the global depth where the electrode should move to when starting approach mode.

        This is defined as the sample surface + 100um.
        """
        scope = self.scopeDevice()
        surface = scope.getSurfaceDepth()
        if surface is None:
            raise ValueError("Surface depth has not been set.")
        return surface + self._opts['approachHeight']

    @property
    def cleanApproachHeight(self):
        return self._opts["cleanApproachHeight"]

    def depthBelowSurface(self):
        """Return the current depth of the pipette tip below the sample surface
        (positive values are below the surface).
        """
        scope = self.scopeDevice()
        surface = scope.getSurfaceDepth()
        return surface - self.globalPosition()[2]

    def globalDirection(self):
        """Return a global unit vector pointing in the direction of the pipette axis."""
        if self._globalDirection is None:
            pitch = self.pitchRadians()
            yaw = self.yawRadians()
            s = np.cos(pitch)
            self._globalDirection = np.array([s * np.cos(yaw), s * np.sin(yaw), -np.sin(pitch)])
        return self._globalDirection.copy()

    def localDirection(self):
        """Return a local unit vector pointing in the direction of the pipette axis."""
        if self._localDirection is None:
            pitch = self.pitchRadians()
            self._localDirection = np.array([np.cos(pitch), 0, -np.sin(pitch)])
        return self._localDirection.copy()

    def positionAtDepth(self, depth, start=None):
        """Return the global position at *depth* that lies along the axis of the pipette.

        If *start* is given, then the pipette axis is assumed to go through this global position rather than
        its current position.
        """
        if start is None:
            start = self.globalPosition()
        axis = self.globalDirection()
        dz = depth - start[2]
        dist = dz / axis[2]
        return start + dist * axis

    def advance(self, depth, speed, name=None):
        """Move the electrode along its axis until it reaches the specified
        (global) depth.
        """
        if name is None:
            name = f"advance to depth {depth:0.2g}"
        pos = self.positionAtDepth(depth)
        return self.moveToGlobalNoPlanning(pos, speed, name=name)

    def retractFromSurface(self, speed='slow') -> ManualQtFriendlyTask:
        """Retract the pipette along its axis until it is above the slice surface."""
        depth = self.globalPosition()[2]
        appDepth = self.approachDepth()
        if depth < appDepth:
            return self.advance(appDepth, speed=speed, name='retract from surface')
        already_retracted = ManualQtFriendlyTask(name='retract from surface (no-op)')
        already_retracted.resolve(None)
        return already_retracted

    @asynch
    def stepwiseAdvance(
        self,
        depth: float | None = None,
        target: np.ndarray | None = None,
        speed: float = 10e-6,
        interval: float = 5,
        step: float = 1e-6,
        name: str | None = None,
    ):
        """Retract/advance in small steps, allowing for manual user movements.

        Parameters
        ----------
        depth : float | None
            The target depth (in global coordinates) to advance to.
        target : np.ndarray | None
            If specified, the pipette will advance toward this target position instead of the
            specified depth. The target should be in global coordinates.
        speed : float
            The speed (in m/s) to use for the movement.
        interval : float
            The time (in seconds) to wait between steps.
        step : float
            The step size (in meters) to use for each advance.
        """
        initial_direction = None
        self.keepOnStepping = True
        while self.keepOnStepping:
            pos = self.globalPosition()
            if target:
                goal = target
            else:
                goal = self.positionAtDepth(depth)
            direction = goal - pos
            if initial_direction is None:
                initial_direction = np.sign(direction[2])
            if np.sign(direction[2]) != initial_direction:
                break  # overshot
            distance = np.linalg.norm(direction)
            next_pos = pos + step * direction / distance
            self.moveToGlobalNoPlanning(next_pos, speed=speed, linear=True, name=name).wait()
            if distance <= step:
                break
            sleep(interval)

    def wiggle(
        self, speed, radius, repetitions, duration, pipette_direction=None, extra=None
    ):
        if pipette_direction is None:
            pipette_direction = self.globalDirection()

        def random_wiggle_direction():
            """pick a random point on a circle perpendicular to the pipette axis"""
            while (
                np.linalg.norm(vec := np.cross(pipette_direction, np.random.uniform(-1, 1, size=3)))
                == 0
            ):
                pass  # prevent division by zero
            return vec / np.linalg.norm(vec)

        pos = np.array(self.globalPosition())
        prev_dir = random_wiggle_direction()
        for step_i in range(repetitions):
            with contextlib.ExitStack() as stack:
                if extra is not None:
                    stack.enter_context(extra())
                start = ptime.time()
                while ptime.time() - start < duration:
                    while np.dot(direction := random_wiggle_direction(), prev_dir) > 0:
                        pass  # ensure different direction from previous
                    self.moveToGlobalNoPlanning(pos=pos + radius * direction, speed=speed, name=f"wiggle step {step_i}").wait()
                    prev_dir = direction
                self.moveToGlobalNoPlanning(pos=pos, speed=speed, name=f"wiggle return {step_i}").wait()

    def globalPosition(self):
        """Return the position of the electrode tip in global coordinates.

        Note: the position in local coordinates is always [0, 0, 0].
        """
        return self.mapToGlobal(np.array([0, 0, 0]))

    def moveToGlobalNoPlanning(self, pos, speed, name=None, **kwds):
        """Move the electrode tip directly to the given position in global coordinates.
        WARNING: This method does _not_ implement any motion planning.
        """
        kwds['name'] = name
        self.sigMoveRequested.emit(self, pos, speed, kwds)
        stagePos = self._solveGlobalStagePosition(pos)
        stage: Stage = self.parentStage
        try:
            adapter = self.dm.getOrLoadModule("Visualize3D").window().findAdapter(lambda a: a.device == self)
            if adapter is not None:
                adapter.setPath([self.globalPosition(), pos])
        except Exception:
            self.logger.exception("Error visualizing pipette move path")
        try:
            return stage.moveToGlobalNoPlanning(stagePos, speed, **kwds)
        except Exception as exc:
            exc.add_note(
                f"Moving {self} to global position {pos!r} (name={name})"
            )
            raise exc

    def _solveGlobalStagePosition(self, pos):
        """Return global stage position required in order to move pipette to a global position."""
        dif = np.asarray(pos) - np.asarray(self.globalPosition())
        stage = self.parentStage
        spos = np.asarray(stage.globalPosition())
        return spos + dif

    def _solveMyGlobalPosition(self, pos):
        """Return the global position of the pipette tip when the stage is at the given global position."""
        dif = np.asarray(pos) - np.asarray(self.parentStage.globalPosition())
        return np.asarray(self.globalPosition()) + dif

    def moveToLocalNoPlanning(self, pos, speed, linear=False, **kwds):
        """Move the electrode tip directly to the given position in local coordinates.
        WARNING: This method does _not_ implement any motion planning.
        """
        return self.moveToGlobalNoPlanning(self.mapToGlobal(pos), speed, linear=linear, **kwds)

    def setTarget(self, target):
        self.target = np.array(target)
        self.writeConfigFile({'targetGlobalPosition': list(map(float, self.target))}, 'target')
        self.sigTargetChanged.emit(self, self.target)

    def targetPosition(self):
        """Return the target position in global coordinates."""
        if self.target is None:
            raise RuntimeError(f"No target defined for {self.name()}")
        return self.target

    def hideMarkers(self, hide):
        for iface in self._camInterfaces.keys():
            iface.hideMarkers(hide)

    def focusTip(self, speed='fast', raiseErrors=False):
        pos = self.globalPosition()
        future = self.imagingDevice().moveCenterToGlobal(
            pos, speed=speed, name=f"focus on {self.name()}"
        )
        if raiseErrors:
            raise_errors(future, "Focus on pipette tip failed ({error}); requested from:\n{stack})")
        return future

    def focusTarget(self, speed='fast', raiseErrors=False):
        pos = self.targetPosition()
        future = self.imagingDevice().moveCenterToGlobal(
            pos, speed=speed, name=f"focus on target for {self.name()}"
        )
        if raiseErrors:
            raise_errors(
                future, "Focus on pipette target failed ({error}); requested from:\n{stack})"
            )
        return future

    def positionChanged(self):
        self.moveTimer.start(500)
        if self.moving is False:
            self.moving = True
            self.sigMoveStarted.emit(self, self.globalPosition())

    def positionChangeFinished(self):
        self.moveTimer.stop()
        self.moving = False
        self.sigMoveFinished.emit(self, self.globalPosition())

    def getRecordingChambers(self) -> List[InteractionSite]:
        """Return a list of RecordingChamber instances that are associated with this Pipette (see
        'recordingChambers' config option).
        """
        return [self.dm.getDevice(d) for d in self.config.get('recordingChambers', [])]

    def getCleaningWell(self) -> InteractionSite | None:
        """Return the site associated with this Pipette for cleaning.

        Delegates to getSiteFor('clean'). Legacy config key 'cleaningWell' is
        automatically migrated on startup.
        """
        return self.getSiteFor('clean')

    def getNucleusDepositionWell(self) -> InteractionSite | None:
        """Return the site associated with this Pipette for nucleus expulsion.

        Delegates to getSiteFor('nucleus'). Legacy config key 'nucleusExpulsionWell'
        is automatically migrated on startup.
        """
        return self.getSiteFor('nucleus')

    def getElectrodeSolutionWell(self) -> InteractionSite | None:
        """Return the site associated with this Pipette for electrode solution refill.

        Delegates to getSiteFor('refill'). Legacy config key 'electrodeSolutionWell' is
        automatically migrated on startup.
        """
        return self.getSiteFor('refill')

    def _loadSiteAssignments(self):
        saved = self.readConfigFile("saved_sites")
        self._site_assignments = saved if saved else {}
        compat_map = {
            'clean': self.config.get('cleaningWell'),
            'nucleus': self.config.get('nucleusExpulsionWell'),
            'refill': self.config.get('electrodeSolutionWell'),
        }
        for role, name in compat_map.items():
            if name is not None and role not in self._site_assignments:
                self._site_assignments[role] = name

    def getSiteDeviceFor(self, role: str):
        """Return the device assigned to this pipette for *role* -- an
        InteractionSite or an InteractionSiteArray -- or None.

        Unlike getSiteFor, an array is returned as itself rather than narrowed
        to its first available site, so a caller can still reach the array once
        every site in it is used up.
        """
        name = self._site_assignments.get(role)
        if name is None:
            return None
        try:
            device = self.dm.getDevice(name)
        except Exception:
            return None
        if device is None:
            return None
        if hasattr(device, 'getFirstAvailableSite') and getattr(device, 'role', None) != role:
            return None
        return device

    def getSiteFor(self, role: str) -> "InteractionSite | None":
        """Return the interaction site assigned to this pipette for *role*.

        If the assigned device is an InteractionSiteArray (has getFirstAvailableSite),
        its role must match *role* and the first available site is returned.
        Returns None if no site is assigned or if the assigned device no longer exists.
        """
        device = self.getSiteDeviceFor(role)
        if device is not None and hasattr(device, 'getFirstAvailableSite'):
            return device.getFirstAvailableSite()
        return device

    def setSiteFor(self, role: str, device_or_none):
        """Assign an interaction site (or None) for *role* and persist the choice.

        Accepts either a device object (with a .name() method) or a bare string device name.
        """
        if device_or_none is None:
            self._site_assignments.pop(role, None)
        else:
            n = device_or_none if isinstance(device_or_none, str) else device_or_none.name()
            self._site_assignments[role] = n
        self.writeConfigFile(self._site_assignments, "saved_sites")

    def startRecording(self):
        """Return an object that records all motion updates from this pipette"""
        return PipetteRecorder(self)

    def iterativelyFindTip(self, max_reps=10, found_threshold=3e-6, delay_after_move=0.4,
                           max_allowed_offset=None, delay_after_update=0, reserve_devices=True,
                           go_to_tip_first=False, stack_mode=False, focus_above=0):
        """Iteratively refine the tip position by finding the tip in frame and focusing, until convergence.

        Returns if convergence is reached (tip position changes less than *found_threshold* between iterations) or after *max_reps* iterations.
        Otherwise, raises an exception.

        Parameters
        ----------
        max_reps : int
            Maximum number of iterations to perform.
            If exceeded before convergence, TimeoutError is raised.
        found_threshold : float
            Distance threshold (meters) for convergence.
        delay_after_move : float
            Time to wait (seconds) after each move before finding the tip again.
        max_allowed_offset : float
            Maximum allowed tip offset distance (meters).
            If exceeded, ValueError is raised.
        delay_after_update : float
            Time to wait (seconds) after updating the tip position before the next iteration.
            Default is 0; this is used to allow visual confirmation of the update before moving on.
        reserve_devices : bool
            If True, then devices will be reserved for the duration of this method.
        go_to_tip_first : bool
            If True, then the pipette will first move to the current tip position before starting the
            iterative process.
        """
        imgr = self.imagingDevice()
        manager = self.dm

        with contextlib.ExitStack() as stack:
            if reserve_devices:
                stack.enter_context(manager.reserveDevices([self] + imgr.devicesToReserve(), timeout=30.0, reserver="Pipette.refineTipPosition"))
            try:
                last_pos = None
                start_pos = self.globalPosition()
                if go_to_tip_first:
                    self.focusAboveTip(focus_above).wait()
                    sleep(delay_after_move)

                if stack_mode:
                    pos = self._findTipViaZStack()
                    synch(self.setTipOffsetIfAcceptable)(pos)
                    return

                for _ in range(max_reps):
                    pos = self.tracker.findTipInFrame()
                    heatmap = getattr(self.tracker, 'last_heatmap', None)
                    if heatmap is not None and heatmap.max() < 2 * heatmap.std():
                        pos = self._findTipViaZStack()
                    synch(self.setTipOffsetIfAcceptable)(pos)
                    converged = last_pos is not None and np.linalg.norm(np.array(pos) - np.array(last_pos)) < found_threshold
                    sleep(delay_after_update)
                    if converged:
                        diff = np.linalg.norm(np.array(pos) - np.array(start_pos))
                        if max_allowed_offset is not None and diff > max_allowed_offset:
                            raise ValueError(f"Tip offset exceeded maximum allowed distance: {diff} > {max_allowed_offset}")
                        return

                    last_pos = pos
                    self.focusAboveTip(focus_above).wait()
                    sleep(delay_after_move)
                raise TimeoutError(f"Iterative tip finding did not converge after {max_reps} iterations.")
            except Exception as exc:
                # reset position to start if we fail, to avoid leaving the pipette in a bad position
                self.setTipOffset(start_pos)
                raise exc

    def findTipInStack(self, *, maxOffsetDistance=20e-6):
        startPos = self.globalPosition()
        pos, analysis = self.tracker.estimatePositionFromStack()
        if pos is None:
            raise RuntimeError(f"Pipette tip search failed")
        dist = np.linalg.norm(np.array(pos) - np.array(startPos))
        if dist > maxOffsetDistance:
            raise ValueError(f"Tip offset exceeded maximum allowed distance: {dist} > {maxOffsetDistance}")
        self.setTipOffset(pos)
        return pos, analysis

    def focusAboveTip(self, distance, speed='slow'):
        pos = self.globalPosition() + np.array([0, 0, distance])
        future = self.imagingDevice().moveCenterToGlobal(
            pos, speed=speed, name=f"focus on {self.name()}"
        )
        return future

    def _findTipViaZStack(self):
        """Fallback tip-finding method using a z-stack when the single-frame heatmap is ambiguous.

        Acquires a 20 µm z-stack around the current tip position, discards frames whose heatmap
        peak is less than 2× the heatmap standard deviation, then fits a line to the remaining
        (frame_z, z_prediction_um) pairs and returns the global position from the frame whose
        focus depth is closest to the crossing point where z_prediction_um = 0.
        """
        from acq4.devices.Pipette.calibration import scan_pipette_z_stack

        frames, global_positions, z_predictions_um, confidences, heatmaps = scan_pipette_z_stack(
            self, z_range=10e-6, z_step=2e-6
        )

        # Compute the focus-plane z for each frame from the global position and z prediction.
        frame_zs = global_positions[:, 2] - z_predictions_um * 1e-6

        # Discard frames where heatmap peak < 2 * heatmap stdev.
        # keep-indices must stay aligned with frame_zs / z_predictions_um /
        # global_positions, so we index into the original heatmaps list and skip
        # (rather than filter out) frames with no heatmap instead of rebinding to
        # a shorter list, which would misalign every subsequent index.
        keep = []
        if len(heatmaps) < 2:
            raise RuntimeError(f"Z-stack fallback: not enough frames ({len(heatmaps)}) to estimate tip position.")
        if sum(hm is not None for hm in heatmaps) < 2:
            raise RuntimeError("Z-stack fallback: heatmaps returned as None")
        for i, hm in enumerate(heatmaps):
            if hm is not None and hm.max() >= 2 * hm.std():
                keep.append(i)

        if len(keep) < 2:
            raise RuntimeError("Z-stack fallback: not enough high-quality frames to estimate tip position.")

        fz = frame_zs[keep]
        zp = z_predictions_um[keep]

        # Linear regression: z_prediction_um = slope * frame_z + intercept.
        # Solve for frame_z where z_prediction_um = 0.
        coeffs = np.polyfit(fz, zp, 1)
        slope, intercept = coeffs
        if abs(slope) < 1e-12:
            raise RuntimeError("Z-stack fallback: degenerate regression slope, cannot estimate tip crossing.")
        z_cross = -intercept / slope

        # Return the global position from the kept frame whose focus depth is closest to z_cross.
        dists = np.abs(fz - z_cross)
        best = keep[int(np.argmin(dists))]
        return tuple(global_positions[best])

    def findNewPipette(self):
        from acq4.devices.Pipette.calibration import findNewPipette

        future = findNewPipette(self, self.imagingDevice(), self.scopeDevice())
        self._last_calibration_future = future  # keep for easy debugging of calibration algorithm
        return future


class PipetteRecorder:
    def __init__(self, pip):
        self.pip = pip
        self.events = []

        self.pip.sigGlobalTransformChanged.connect(self.recordPos, Qt.Qt.DirectConnection)
        self.pip.sigMoveStarted.connect(self.recordMoveStarted, Qt.Qt.DirectConnection)
        self.pip.sigMoveFinished.connect(self.recordMoveFinished, Qt.Qt.DirectConnection)
        self.pip.sigMoveRequested.connect(self.recordMoveRequested, Qt.Qt.DirectConnection)

        self.newEvent(
            'init',
            {
                'position': tuple(self.pip.globalPosition()),
                'direction': tuple(self.pip.globalDirection()),
            },
        )

    def recordPos(self):
        self.newEvent('position_change', {'position': tuple(self.pip.globalPosition())})

    def recordMoveStarted(self, pip, pos):
        self.newEvent('move_start', {'position': tuple(pos)})

    def recordMoveFinished(self, pip, pos):
        self.newEvent('move_stop', {'position': tuple(pos)})

    def recordMoveRequested(self, pip, pos, speed, opts):
        self.newEvent('move_request', {'position': tuple(pos), 'speed': speed, 'opts': opts})

    def newEvent(self, eventType, eventData):
        newEv = dict(
            [
                ('device', self.pip.name()),
                ('event_time', ptime.time()),
                ('event', eventType),
            ]
        )
        if eventData is not None:
            newEv.update(eventData)
        self.events.append(newEv)

    def stop(self):
        self.pip.sigGlobalTransformChanged.disconnect(self.recordPos)
        self.pip.sigMoveStarted.disconnect(self.recordMoveStarted)
        self.pip.sigMoveFinished.disconnect(self.recordMoveFinished)
        self.pip.sigMoveRequested.disconnect(self.recordMoveRequested)

    def store(self, filename):
        json.dump(self.events, open(f'{filename}.json', 'w'))


class PipetteCamModInterface(CameraModuleInterface):
    """**DEPRECATED** use MultiPatch module instead
    This is only used for displaying targets.
    Implements user interface for Pipette.
    """

    canImage = False

    def __init__(self, dev: "Pipette", win, showUi=True):
        CameraModuleInterface.__init__(self, dev, win)
        self._haveTarget = False
        self._showUi = showUi

        self.ui = CamModTemplate()
        self.ctrl = Qt.QWidget()
        self.ui.setupUi(self.ctrl)

        self.calibrateAxis = Axis([0, 0], 0, inverty=False)
        self.calibrateAxis.setZValue(5000)
        win.addItem(self.calibrateAxis)
        self.calibrateAxis.setVisible(False)

        self.centerArrow = pg.ArrowItem()
        self.centerArrow.setZValue(5000)
        win.addItem(self.centerArrow)

        self.target = Target()
        self.target.setZValue(5000)
        win.addItem(self.target)
        self.target.setVisible(False)

        self.tipDetectionOverlay = TipDetectionOverlayDisplay(win, dev.logger)
        dev.sigTipDetected.connect(self.tipDetectionOverlay.show)

        # decide how / whether to add a label for the target
        basename = dev.name().rstrip('0123456789')
        self.pipetteNumber = dev.name()[len(basename) :]

        showLabel = False
        if basename != dev.name():
            # If this device looks like "Name00" and another device has the same
            # prefix, then we will label all targets with their device numbers.
            for devname in dev.dm.listDevices():
                if devname.startswith(basename):
                    showLabel = True
                    break
        if showLabel:
            self._updateTargetLabel()

        self.depthTarget = Target(movable=False)
        win.getDepthView().addItem(self.depthTarget)
        self.depthTarget.setVisible(False)

        self.depthArrow = pg.ArrowItem(angle=180 - dev.yawAngle())
        win.getDepthView().addItem(self.depthArrow)

        # self.ui.setOrientationBtn.toggled.connect(self.setOrientationToggled)
        self.ui.setOrientationBtn.setEnabled(False)
        win.getView().scene().sigMouseClicked.connect(self.sceneMouseClicked)
        dev.sigGlobalTransformChanged.connect(self.transformChanged)
        dev.imagingDevice().sigGlobalTransformChanged.connect(self.focusChanged)
        dev.sigTargetChanged.connect(self.targetChanged)
        self.calibrateAxis.sigRegionChangeFinished.connect(self.calibrateAxisChanged)
        self.calibrateAxis.sigRegionChanged.connect(self.calibrateAxisChanging)
        self.ui.homeBtn.clicked.connect(self.homeClicked)
        self.ui.searchBtn.clicked.connect(self.searchClicked)
        self.ui.setTargetBtn.toggled.connect(self.setTargetToggled)
        self.ui.targetBtn.clicked.connect(self.targetClicked)
        self.ui.approachBtn.clicked.connect(self.approachClicked)
        self.ui.autoCalibrateBtn.clicked.connect(self.autoCalibrateClicked)
        self.ui.getRefBtn.clicked.connect(self.getRefFramesClicked)
        self.ui.aboveTargetBtn.clicked.connect(self.aboveTargetClicked)
        self.target.sigPositionChangeFinished.connect(self.targetDragged)

        self.transformChanged()
        try:
            targetPos = dev.targetPosition()
        except RuntimeError:
            pass  # no target defined
        else:
            self.targetChanged(dev, targetPos)
        self.updateCalibrateAxis()

    def setOrientationToggled(self):
        self.updateCalibrateAxis()
        self.calibrateAxis.setVisible(self.ui.setOrientationBtn.isChecked())

    def selectedSpeed(self):
        return 'fast' if self.ui.fastRadio.isChecked() else 'slow'

    def hideMarkers(self, hide):
        self.centerArrow.setVisible(not hide)
        self.target.setVisible(not hide and self._haveTarget)

    def sceneMouseClicked(self, ev):
        if ev.button() != Qt.Qt.LeftButton:
            return

        if self.ui.setCenterBtn.isChecked():
            self.ui.setCenterBtn.setChecked(False)
            pos = self.win().getView().mapSceneToView(ev.scenePos())
            self.calibrateAxis.setPos(pos)

        elif self.ui.setTargetBtn.isChecked():
            pos = self.win().getView().mapSceneToView(ev.scenePos())
            z = self.getDevice().imagingDevice().getFocusDepth()
            self.setTargetPos(pos, z)
            self.target.setFocusDepth(z)

    def setTargetPos(self, pos, z):
        self.dev().setTarget((pos.x(), pos.y(), z))

    def targetChanged(self, dev, pos):
        self.target.setPos(pg.Point(pos[:2]))
        self.target.setDepth(pos[2])
        self.depthTarget.setPos(Point(0, pos[2]))
        self.target.setVisible(True)
        self._haveTarget = True
        self.depthTarget.setVisible(True)
        self.ui.targetBtn.setEnabled(True)
        self.ui.approachBtn.setEnabled(True)
        self.ui.setTargetBtn.setChecked(False)
        self.focusChanged()

    def targetDragged(self):
        z = self.getDevice().imagingDevice().getFocusDepth()
        self.setTargetPos(self.target.pos(), z)
        self.target.setFocusDepth(z)

    def transformChanged(self):
        # manipulator's global transform has changed; update the center arrow and orientation axis
        pos, angle = self.analyzeTransform()

        self.centerArrow.setPos(pos[0], pos[1])
        self.centerArrow.setStyle(angle=180 - angle)
        # self.depthLine.setValue(pos[2])
        self.depthArrow.setPos(0, pos[2])

        if self.target.label() is not None:
            self._updateTargetLabel()

    def _updateTargetLabel(self):
        num = self.pipetteNumber
        dev = self.getDevice()
        angle = dev.yawAngle() + 180
        offset = 16 * np.cos(angle * np.pi / 180), 16 * np.sin(angle * np.pi / 180)
        self.target.setLabel(num, {'offset': offset, 'anchor': (0.5, 0.5)})

    def analyzeTransform(self):
        """Return the position and yaw angle of the device transform"""
        dev = self.getDevice()
        pos = dev.mapToGlobal([0, 0, 0])
        x = dev.mapToGlobal([1, 0, 0])
        p1 = pg.Point(x[:2])
        p2 = pg.Point(pos[:2])
        p3 = pg.Point(1, 0)
        angle = (p1 - p2).angle(p3)
        if angle is None:
            angle = 0

        return pos, angle

    def updateCalibrateAxis(self):
        pos, angle = self.analyzeTransform()
        with pg.SignalBlock(self.calibrateAxis.sigRegionChangeFinished, self.calibrateAxisChanged):
            self.calibrateAxis.setPos(pos[:2])
            self.calibrateAxis.setAngle(angle)

    def focusChanged(self):
        try:
            tdepth = self.dev().targetPosition()[2]
        except RuntimeError:
            return
        fdepth = self.dev().imagingDevice().getFocusDepth()
        self.target.setFocusDepth(fdepth)

    def calibrateAxisChanging(self):
        pos = self.calibrateAxis.pos()
        angle = self.calibrateAxis.angle()

        self.centerArrow.setPos(pos[0], pos[1])
        self.centerArrow.setStyle(angle=180 - angle)

    def calibrateAxisChanged(self):
        pos = self.calibrateAxis.pos()
        angle = self.calibrateAxis.angle()
        size = self.calibrateAxis.size()
        dev = self.getDevice()
        z = dev.imagingDevice().getFocusDepth()

        # first orient the parent stage
        dev.setCalibratedOrientation(yaw=angle)

        # next set our position offset
        pos = [pos.x(), pos.y(), z]
        dev.resetGlobalPosition(pos)

    def controlWidget(self):
        if self._showUi:
            return self.ctrl
        else:
            return None

    def boundingRect(self):
        return None

    def quit(self):
        for item in self.calibrateAxis, self.centerArrow, self.depthArrow:
            scene = item.scene()
            if scene is not None:
                scene.removeItem(item)

    def homeClicked(self):
        self.getDevice().goHome(self.selectedSpeed())

    def searchClicked(self):
        self.getDevice().goSearch(self.selectedSpeed())

    def setTargetToggled(self, b):
        if b:
            self.ui.setCenterBtn.setChecked(False)

    def setCenterToggled(self, b):
        if b:
            self.ui.setTargetBtn.setChecked(False)

    def targetClicked(self):
        self.getDevice().goTarget(self.selectedSpeed())

    def approachClicked(self):
        self.getDevice().goApproach(self.selectedSpeed())

    def autoCalibrateClicked(self):
        pip = self.getDevice()
        pos = pip.tracker.findTipInFrame()
        tip_future = pip.setTipOffsetIfAcceptable(pos)
        tip_future.add_finish_callback(self._handleTipPositionSet)

    def _handleTipPositionSet(self, result, exc):
        if not result:
            return self.autoCalibrateClicked()

    def getRefFramesClicked(self):
        dev = self.getDevice()
        zrange = dev.config.get('referenceZRange', None)
        zstep = dev.config.get('referenceZStep', None)
        dev.tracker.takeReferenceFrames(zRange=zrange, zStep=zstep)

    def aboveTargetClicked(self):
        self.getDevice().goAboveTarget(self.selectedSpeed())


class Axis(pg.ROI):
    """Used for calibrating pipette position and orientation."""

    def __init__(self, pos, angle, inverty):
        arrow = pg.makeArrowPath(headLen=20, tipAngle=30, tailLen=60, tailWidth=2).translated(
            -84, 0
        )
        tr = Qt.QTransform()
        tr.rotate(180)
        self._path = tr.map(arrow)
        tr.rotate(90)
        self._path |= tr.map(arrow)
        self.pxLen = [1, 1]
        self._bounds = None

        pg.ROI.__init__(self, pos, angle=angle, invertible=True, movable=False)
        if inverty:
            self.setSize([1, -1])
        else:
            self.setSize([1, 1])
        self.addRotateHandle([1, 0], [0, 0])
        self.addScaleHandle([0, 1], [0, 0])
        self.addTranslateHandle([0, 0])
        self.viewTransformChanged()

        self.x = pg.TextItem('X', anchor=(0.5, 0.5))
        self.x.setParentItem(self)
        self.y = pg.TextItem('Y', anchor=(0.5, 0.5))
        self.y.setParentItem(self)

        self.sigRegionChanged.connect(self.viewTransformChanged)

    def viewTransformChanged(self):
        if not self.isVisible():
            return
        w = self.pixelLength(pg.Point(1, 0))
        if w is None:
            self._pxLen = [None, None]
            return
        h = self.pixelLength(pg.Point(0, 1))
        if self.size()[1] < 0:
            h = -h
        self._pxLen = [w, h]
        self.blockSignals(True)
        try:
            self.setSize([w * 50, h * 50])
        finally:
            self.blockSignals(False)
        self.updateText()
        self._bounds = None
        self.prepareGeometryChange()

    def updateText(self):
        w, h = self._pxLen
        if w is None:
            return
        self.x.setPos(w * 100, 0)
        self.y.setPos(0, h * 100)

    def boundingRect(self):
        if self._bounds is None:
            w, h = self._pxLen
            if w is None:
                return Qt.QRectF()
            w = w * 100
            h = abs(h * 100)
            self._bounds = Qt.QRectF(-w, -h, w * 2, h * 2)
        return self._bounds

    def setVisible(self, v):
        pg.ROI.setVisible(self, v)
        if v is True:
            self.viewTransformChanged()

    def paint(self, p, *args):
        p.setRenderHint(p.Antialiasing)
        w, h = self._pxLen
        p.setPen(pg.mkPen('y'))
        p.setBrush(pg.mkBrush(255, 255, 0, 100))
        p.scale(w, h)
        p.drawPath(self._path)

    def setAngle(self, angle, update=True, **kwds):
        if self.state['angle'] == angle:
            return
        pg.ROI.setAngle(self, angle, update=update, **kwds)


class PipetteDeviceGui(Qt.QWidget):
    def __init__(self, dev, win):
        Qt.QWidget.__init__(self)
        self.win = win
        self.dev = dev

        self.layout = Qt.QGridLayout()
        self.setLayout(self.layout)

        self.posLabelLayout = Qt.QHBoxLayout()
        self.layout.addLayout(self.posLabelLayout, 0, 0)

        self.posLabels = [Qt.QLabel(), Qt.QLabel(), Qt.QLabel()]
        for l in self.posLabels:
            self.posLabelLayout.addWidget(l)

        self.dev.sigGlobalTransformChanged.connect(self.pipetteMoved)
        self.pipetteMoved()

    def pipetteMoved(self):
        pos = self.dev.globalPosition()
        for i in range(3):
            self.posLabels[i].setText("%0.3f mm" % (pos[i] * 1e3))
