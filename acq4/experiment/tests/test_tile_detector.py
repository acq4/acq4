"""Tests for the tile detector's orchestration: the depth arithmetic it derives
from each tile's surface, focus restoration, stop handling, cell construction,
and the tile imagery it persists under the slice's directory."""

import os

import numpy as np
import pytest
from coorx import Point, SRT3DTransform
from pyqtgraph.configfile import readConfigFile

import acq4.util.DataManager as dm
from acq4.experiment import tile_detector
from acq4.experiment.actions.device import TrackerSeed, seed_tracker_from_tile
from acq4.experiment.slice import SearchConstraints
from acq4.experiment.survey_record import TileDetections
from acq4.util.geometry import load_transform
from acq4.util.imaging.frame import Frame
from acq4.util.task import Stopped


class FakeScope:
    """`camera` is wired in so `findSurfaceDepth` can move the camera's focus to
    the surface it reports, the way `Microscope.findSurfaceDepth` ends with
    `setFocusDepth(depth, ...).wait()` on the real device. Without that, a
    focus-depth capture taken after the surface search would look identical to
    one taken before it, and the two are not interchangeable."""

    def __init__(self, camera, surface=0.0):
        self.camera = camera
        self.surface = surface
        self.moves = []
        # Ordered log of "move"/"move_waited"/"surface_search" events, so tests
        # can pin the sequence the survey performs them in, not just that each
        # one happened.
        self.events = []

    def setGlobalPosition(self, pos, speed="fast", name=None):
        self.moves.append(tuple(pos))
        self.events.append("move")
        return FakeFuture(self.events, "move_waited")

    presets = {"IR": {}, "GFP": {}}
    z = 5e-6

    def globalPosition(self):
        return (0.0, 0.0, self.z)

    def name(self):
        return "FakeScope"

    def loadPreset(self, name):
        self.events.append(("preset", name))

    def findSurfaceDepth(self, imager):
        self.events.append("surface_search")
        self.camera.setFocusDepth(self.surface, name="fake surface focus")
        return self.surface


class FakeFuture:
    def __init__(self, log=None, label=None):
        self.waited = False
        self._log = log
        self._label = label

    def wait(self, **kwargs):
        self.waited = True
        if self._log is not None:
            self._log.append(self._label)
        return None


class FakePipette:
    """Stands in for the manipulator the detector sends home before each tile.

    `goHome` returns a future the caller is expected to wait on, the way
    `Pipette.goHome` returns the motion planner's. Both the call and the wait are
    logged into the scope's own event list, so a test can pin that the tip is
    home *before* the objective moves rather than merely that both happened.
    """

    def __init__(self, events):
        self.homeCalls = []
        self.events = events

    def goHome(self, speed="fast", **kwds):
        self.homeCalls.append(speed)
        self.events.append("home")
        return FakeFuture(self.events, "home_waited")


class FakeCamera:
    def __init__(self, focus=-1e-3):
        self._focus = focus
        self.focusSets = []

    def name(self):
        return "FakeCamera"

    def getFocusDepth(self):
        return self._focus

    def setFocusDepth(self, z, speed="fast", name=None):
        self.focusSets.append(z)
        self._focus = z
        return FakeFuture()

    def getPixelSize(self):
        # Asymmetric so a test reading the wrong axis (index 1 instead of 0)
        # cannot pass by accident.
        return (0.32e-6, 0.5e-6)


# The widest-plane area detection reports for its candidate, a plausible
# cross-section for an 11 um cell so nothing downstream has cause to refuse it.
DETECTED_AREA = 8.4e-11


class FakeCell:
    """Stand-in for acq4_automation's Cell: a detection's position and score."""

    def __init__(self, position):
        self.position = position
        self.score = None


@pytest.fixture
def rig(monkeypatch):
    """A detector wired to fake devices, with the device-touching helpers replaced.

    No pipette, which is the case every test that is not about the home move
    wants: a survey on a rig with no pipette selected has to image exactly as
    well as one with a pipette to park out of the way.

    Returns a namespace carrying the camera, the scope, the recorded _acquire
    arguments, and the detector callable itself.
    """
    return _makeRig(monkeypatch)


@pytest.fixture
def homingRig(monkeypatch):
    """The same rig with a pipette for the detector to send home per tile."""
    camera = FakeCamera()
    scope = FakeScope(camera, surface=-500e-6)
    return _makeRig(monkeypatch, camera=camera, scope=scope, pipette=FakePipette(scope.events))


def _makeRig(monkeypatch, camera=None, scope=None, pipette=None, slice_dir=None, preset=None):
    camera = FakeCamera() if camera is None else camera
    scope = FakeScope(camera, surface=-500e-6) if scope is None else scope
    acquireCalls = []
    detectCalls = []

    def fakeAcquire(cam, start_z, stop_z, step_z):
        acquireCalls.append((start_z, stop_z, step_z))
        return ["frame"]

    def fakeDetect(stack, xy_scale, z_scale, models, min_volume_m3, save_prefix):
        detectCalls.append(
            (stack, xy_scale, z_scale, models, min_volume_m3, save_prefix)
        )
        return [((1e-6, 2e-6, -530e-6), 0.8, 1.5e-16, DETECTED_AREA)]

    monkeypatch.setattr(tile_detector, "_acquire", fakeAcquire)
    monkeypatch.setattr(tile_detector, "_detect", fakeDetect)

    detect = tile_detector.make_tile_detector(
        camera=camera,
        scope=scope,
        manager=None,
        pipette=pipette,
        slice_dir=slice_dir,
        preset=preset,
    )

    class Rig:
        pass

    rig = Rig()
    rig.camera = camera
    rig.scope = scope
    rig.pipette = pipette
    rig.acquireCalls = acquireCalls
    rig.detectCalls = detectCalls
    rig.sliceDir = slice_dir
    rig.detect = detect
    return rig


def test_the_stack_spans_the_constrained_range_below_this_tiles_surface(rig):
    # The whole reason depth is expressed as offsets from the surface: the slab
    # follows the tissue, so a tile whose surface is at -500 um must be searched
    # 20-60 um below THAT, not below zero.
    rig.detect((0.0, 0.0), SearchConstraints(depth_range=(-20e-6, -60e-6)))

    start_z, stop_z, step_z = rig.acquireCalls[0]
    assert start_z == pytest.approx(-520e-6)
    assert stop_z == pytest.approx(-560e-6)
    assert step_z == pytest.approx(1e-6)


def test_the_depth_range_is_read_from_the_constraints_it_is_given(rig):
    # Not from a value captured when the detector was built: the operator may
    # edit the range between runs, and the slice hands its current constraints
    # to every call. Two calls on the SAME detector, so a detector that cached
    # the first call's constraints would give the second call the first call's
    # range instead of its own.
    rig.detect((0.0, 0.0), SearchConstraints(depth_range=(-20e-6, -60e-6)))
    rig.detect((0.0, 0.0), SearchConstraints(depth_range=(-5e-6, -15e-6)))

    start_z, stop_z, _ = rig.acquireCalls[1]
    assert start_z == pytest.approx(-505e-6)
    assert stop_z == pytest.approx(-515e-6)


def test_the_stage_moves_to_the_tile_before_the_surface_is_found(rig):
    # Surface is per tile, so searching for it before arriving would measure the
    # previous tile's tissue.
    rig.detect((3e-6, 4e-6), SearchConstraints())
    assert rig.scope.moves == [(3e-6, 4e-6, rig.scope.z)]
    assert rig.scope.events.index("move") < rig.scope.events.index("surface_search")


def test_the_stage_move_is_waited_on_before_the_surface_is_found(rig):
    # A future returned but never waited on means detection could run before
    # the stage has physically arrived at the tile.
    rig.detect((3e-6, 4e-6), SearchConstraints())
    assert rig.scope.events.index("move_waited") < rig.scope.events.index(
        "surface_search"
    )


def test_the_pipette_goes_home_before_the_objective_moves(homingRig):
    # The tip is parked wherever the last cell it worked was; the objective is
    # about to travel to another tile and image a stack through where it sits.
    homingRig.detect((3e-6, 4e-6), SearchConstraints())
    events = homingRig.scope.events
    assert events.index("home") < events.index("move")


def test_the_home_move_is_waited_on_before_the_objective_moves(homingRig):
    # A future returned but never waited on means the tile move starts while the
    # tip is still on its way out -- which is the whole hazard, not a smaller one.
    homingRig.detect((3e-6, 4e-6), SearchConstraints())
    events = homingRig.scope.events
    assert events.index("home_waited") < events.index("move")


def test_the_pipette_goes_home_for_every_tile(homingRig):
    # Not once per survey: a refill only happens once the queue has drained, so
    # the usual thing to have happened between two tiles is a cell being patched
    # and the tip left at that cell's target.
    homingRig.detect((0.0, 0.0), SearchConstraints())
    homingRig.detect((100e-6, 0.0), SearchConstraints())
    assert len(homingRig.pipette.homeCalls) == 2


def test_a_tile_is_surveyed_with_no_pipette_at_all(rig):
    # A run with no pipette selected is still allowed to survey; it simply has
    # nothing to move out of the way.
    cells = rig.detect((3e-6, 4e-6), SearchConstraints())
    assert rig.scope.moves == [(3e-6, 4e-6, rig.scope.z)]
    assert len(cells) == 1


@pytest.mark.parametrize("stop_at", [1, 2])
def test_a_stop_lands_before_and_after_the_home_move(homingRig, monkeypatch, stop_at):
    # The home move gets a guard on each side: the first check_stop() is the one
    # that keeps the tip where it is, and the second is what a Stop pressed
    # during the (slow) home move lands on, before the objective goes anywhere.
    calls = []

    def stopAtNth():
        calls.append(1)
        if len(calls) == stop_at:
            raise Stopped("stopped by operator")

    monkeypatch.setattr(tile_detector, "check_stop", stopAtNth)

    with pytest.raises(Stopped):
        homingRig.detect((0.0, 0.0), SearchConstraints())

    assert bool(homingRig.pipette.homeCalls) == (stop_at > 1)
    assert homingRig.scope.moves == []


def test_focus_is_restored_after_a_successful_survey(rig):
    before = rig.camera.getFocusDepth()
    rig.detect((0.0, 0.0), SearchConstraints())
    assert rig.camera.focusSets[-1] == pytest.approx(before)


def test_focus_is_restored_when_acquisition_raises(rig, monkeypatch):
    # A survey that dies mid-stack must not leave the objective parked deep in
    # the tissue for whatever runs next.
    before = rig.camera.getFocusDepth()

    def boom(cam, start_z, stop_z, step_z):
        raise RuntimeError("camera died")

    monkeypatch.setattr(tile_detector, "_acquire", boom)

    with pytest.raises(RuntimeError, match="camera died"):
        rig.detect((0.0, 0.0), SearchConstraints())

    assert rig.camera.focusSets[-1] == pytest.approx(before)


@pytest.mark.parametrize("stop_at", [1, 2, 3, 4])
def test_a_stop_prevents_the_survey_from_imaging(rig, monkeypatch, stop_at):
    # Each of this rig's four check_stop() calls guards one slow step -- the
    # move, the surface search, the stack acquisition, and detection -- in that
    # order. Raising on only the Nth call proves that specific guard is doing
    # its job: every step from there on must not have run, regardless of
    # whether the guards before it fired. A rig with a pipette to send home has
    # a fifth, guarding that move; it is covered on its own fixture above, so
    # the numbering here stays the numbering of the imaging steps.
    calls = []

    def stopAtNth():
        calls.append(1)
        if len(calls) == stop_at:
            raise Stopped("stopped by operator")

    monkeypatch.setattr(tile_detector, "check_stop", stopAtNth)

    with pytest.raises(Stopped):
        rig.detect((0.0, 0.0), SearchConstraints())

    assert bool(rig.scope.moves) == (stop_at > 1)
    assert ("surface_search" in rig.scope.events) == (stop_at > 2)
    assert bool(rig.acquireCalls) == (stop_at > 3)
    assert rig.detectCalls == []


def test_detections_carry_their_health_score(rig):
    detections = rig.detect((0.0, 0.0), SearchConstraints())
    assert len(detections) == 1
    assert detections[0].score == pytest.approx(0.8)
    assert detections[0].position == (1e-6, 2e-6, -530e-6)
    assert detections[0].volume == pytest.approx(1.5e-16)


def test_the_pixel_size_and_step_reach_detection(rig):
    rig.detect((0.0, 0.0), SearchConstraints())
    stack, xy_scale, z_scale, models, _min_volume, _prefix = rig.detectCalls[0]
    assert stack == ["frame"]
    assert xy_scale == pytest.approx(0.32e-6)
    assert z_scale == pytest.approx(1e-6)
    assert models == {
        "segmenter": None,
        "autoencoder": None,
        "classifier": None,
        "resnet_classifier": None,
    }


def test_min_volume_reaches_detection(monkeypatch):
    # make_tile_detector's own min_volume_m3 parameter must reach _detect
    # unchanged rather than being dropped. A non-default value, so a hard-coded
    # default is caught.
    camera = FakeCamera()
    scope = FakeScope(camera, surface=-500e-6)
    detectCalls = []

    def fakeAcquire(cam, start_z, stop_z, step_z):
        return ["frame"]

    def fakeDetect(stack, xy_scale, z_scale, models, min_volume_m3, save_prefix):
        detectCalls.append(min_volume_m3)
        return []

    monkeypatch.setattr(tile_detector, "_acquire", fakeAcquire)
    monkeypatch.setattr(tile_detector, "_detect", fakeDetect)

    detect = tile_detector.make_tile_detector(
        camera=camera,
        scope=scope,
        manager=None,
        min_volume_m3=123e-18,
    )
    detect((0.0, 0.0), SearchConstraints())

    assert detectCalls[0] == pytest.approx(123e-18)


def test_detection_is_asked_for_every_cell_it_found(monkeypatch):
    # `n=None` is the whole of the truncate-before-filtering fix. detect_neurons
    # returns its cells best-first and `n` slices that list, so asking it for
    # the top few would spend the quota before CellProducer has dropped the
    # cells outside the region or below the health cutoff -- and a tile at a
    # region's edge, where the field of view straddles the outline on purpose,
    # is exactly where those discards cluster.
    pytest.importorskip(
        "acq4_automation",
        reason="needs acq4_automation's real object_detection module to monkeypatch",
    )
    from acq4_automation import object_detection

    calls = []

    def fakeDetectNeurons(stack, **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(object_detection, "detect_neurons", fakeDetectNeurons)
    tile_detector._detect(
        _frames(),
        xy_scale=0.5e-6,
        z_scale=1e-6,
        models={"segmenter": None},
        min_volume_m3=0.0,
        save_prefix=None,
    )

    assert calls[0]["n"] is None


def test_step_z_reaches_acquisition_and_detection(monkeypatch):
    # step_z must reach both _acquire and _detect unchanged. The default is
    # 1e-6, so a non-default value is required to catch a hard-coded 1e-6 in
    # either call site.
    camera = FakeCamera()
    scope = FakeScope(camera, surface=-500e-6)
    acquireCalls = []
    detectCalls = []

    def fakeAcquire(cam, start_z, stop_z, step_z):
        acquireCalls.append(step_z)
        return ["frame"]

    def fakeDetect(stack, xy_scale, z_scale, models, min_volume_m3, save_prefix):
        detectCalls.append(z_scale)
        return []

    monkeypatch.setattr(tile_detector, "_acquire", fakeAcquire)
    monkeypatch.setattr(tile_detector, "_detect", fakeDetect)

    detect = tile_detector.make_tile_detector(
        camera=camera, scope=scope, manager=None, step_z=3e-6
    )
    detect((0.0, 0.0), SearchConstraints())

    assert acquireCalls[0] == pytest.approx(3e-6)
    assert detectCalls[0] == pytest.approx(3e-6)


class FakeManager:
    def __init__(self, misc):
        self.config = {"misc": misc}


def test_health_models_come_from_the_misc_config():
    models = tile_detector._health_models(
        FakeManager({"segmenterPath": "/seg.pt", "classifierPath": "/cls.pt"})
    )
    assert models["segmenter"] == "/seg.pt"
    assert models["classifier"] == "/cls.pt"
    assert models["autoencoder"] is None
    assert models["resnet_classifier"] is None


def test_health_models_without_a_manager_are_all_unset():
    # A headless or partially-configured rig must not raise here; detect_neurons
    # accepts None for every model.
    assert set(tile_detector._health_models(None).values()) == {None}


# -- the tile's own imagery ----------------------------------------------


@pytest.fixture
def sliceDir(tmp_path):
    """A real managed directory standing in for the one `newSlice` creates.

    Real rather than a double because what these tests are about is what the
    Data Manager can see afterwards, and "is this file indexed" is a question
    only a genuine DirHandle answers.
    """
    return dm.getDirHandle(str(tmp_path / "slice"), create=True)


STACK_OFFSET = (1e-3, 2e-3, -5e-4)
STACK_PIXEL = 0.32e-6


STEP_Z = 2e-6


def _frames(n=3, affine=True, step=STEP_Z, flip_y=False):
    """A synthetic z-stack of real Frames shaped like acquire_z_stack's output: each
    frame `step` further along z than the last, with a known transform.

    Real frames carry an AffineTransform whose z column is the unit z direction times
    the step (see stamp_z_stack_planes); `affine=False` gives plain SRT frames.
    `flip_y` images y flipped relative to global, as a rig's camera does."""
    frames = []
    for i in range(n):
        transform = SRT3DTransform(
            scale=(STACK_PIXEL, -STACK_PIXEL if flip_y else STACK_PIXEL, 1.0),
            offset=(STACK_OFFSET[0], STACK_OFFSET[1], STACK_OFFSET[2] + i * step),
            from_cs="frame",
            to_cs="global",
        )
        if affine:
            transform = transform.as_affine()
            m = transform.matrix
            m[:, 2] = m[:, 2] / np.linalg.norm(m[:, 2]) * step
            transform.matrix = m
        frames.append(Frame(np.zeros((4, 4)), {"transform": transform}))
    return frames


def _savingRig(monkeypatch, sliceDir, writes=("stack", "mask")):
    """A rig whose detection stand-in writes the files the real detector writes.

    `detect_neurons` hands `save_prefix` across an RPC to a subprocess that
    writes `{prefix}.ma` and `{prefix}_cellpose_masks.npy` by raw path, so a
    double that only records the prefix would never exercise the indexing that
    has to follow those writes. `writes` names which of the two to produce, so
    a test can stand for a detector whose save failed and was swallowed.
    """
    camera = FakeCamera()
    scope = FakeScope(camera, surface=-500e-6)
    prefixes = []

    def fakeAcquire(cam, start_z, stop_z, step_z):
        return _frames()

    def fakeDetect(stack, xy_scale, z_scale, models, min_volume_m3, save_prefix):
        prefixes.append(save_prefix)
        if save_prefix is not None:
            if "stack" in writes:
                with open(f"{save_prefix}.ma", "wb") as fh:
                    fh.write(b"detection stack")
            if "mask" in writes:
                with open(f"{save_prefix}_cellpose_masks.npy", "wb") as fh:
                    fh.write(b"cellpose masks")
        return [((1e-6, 2e-6, -530e-6), 0.8, 1.5e-16), ((3e-6, 2e-6, -530e-6), 0.7, 1.4e-16)]

    monkeypatch.setattr(tile_detector, "_acquire", fakeAcquire)
    monkeypatch.setattr(tile_detector, "_detect", fakeDetect)

    detect = tile_detector.make_tile_detector(
        camera=camera, scope=scope, manager=None, slice_dir=sliceDir, step_z=STEP_Z
    )

    class Rig:
        pass

    rig = Rig()
    rig.detect = detect
    rig.prefixes = prefixes
    rig.sliceDir = sliceDir
    return rig


def _tilesDir(sliceDir):
    return sliceDir.getDir("tiles")


def test_the_tile_stack_and_masks_are_saved_under_the_slice_directory(
    monkeypatch, sliceDir
):
    # The whole point of the prefix: at the default depth range and step a tile
    # stack is ~41 full camera frames, and without somewhere to put it every one
    # of them is discarded the moment the tile's detections have been extracted.
    rig = _savingRig(monkeypatch, sliceDir)

    rig.detect((0.0, 0.0), SearchConstraints())

    tiles = _tilesDir(sliceDir)
    written = sorted(os.listdir(tiles.name()))
    assert [f for f in written if f.endswith(".ma")]
    assert [f for f in written if f.endswith("_cellpose_masks.npy")]


def test_the_saved_tile_files_are_indexed_so_the_data_manager_sees_them(
    monkeypatch, sliceDir
):
    # The detector writes them by raw path from a teleprox subprocess that has
    # no DirHandle to write through, so nothing has told the Data Manager they
    # exist. An unindexed file does not appear in the file tree at all.
    rig = _savingRig(monkeypatch, sliceDir)

    rig.detect((7e-6, 9e-6), SearchConstraints())

    tiles = _tilesDir(sliceDir)
    base = os.path.basename(rig.prefixes[0])
    assert tiles.isManaged(f"{base}.ma")
    assert tiles.isManaged(f"{base}_cellpose_masks.npy")
    # The file names carry only a timestamp, so the coordinate they were taken
    # at is what makes a stack findable from a place on the slice.
    info = tiles[f"{base}.ma"].info()
    assert list(info["tile_center"]) == pytest.approx([7e-6, 9e-6])


def test_every_tile_gets_its_own_base_name(monkeypatch, sliceDir):
    # Two tiles of one survey write into the same directory; a shared base name
    # would have the second tile overwrite the first's stack and mask.
    rig = _savingRig(monkeypatch, sliceDir)

    rig.detect((0.0, 0.0), SearchConstraints())
    rig.detect((100e-6, 0.0), SearchConstraints())

    assert rig.prefixes[0] != rig.prefixes[1]
    assert len(os.listdir(_tilesDir(sliceDir).name())) >= 4


def test_the_tile_header_records_where_its_stack_and_mask_were_saved(monkeypatch, sliceDir):
    # A cell in a Cell directory has to be relatable back to the stack and mask
    # it was found in; the base name is the only thing that relates them.
    rig = _savingRig(monkeypatch, sliceDir)

    result = rig.detect((7e-6, 9e-6), SearchConstraints())

    assert result.header["detection_prefix"] == rig.prefixes[0]
    assert result.header["tile_center"] == pytest.approx([7e-6, 9e-6])


def test_the_tile_header_records_the_models_that_scored_it(monkeypatch, sliceDir):
    # score is a raw model output; without the checkpoint that produced it the
    # number cannot be compared with a score from any other run.
    camera = FakeCamera()
    scope = FakeScope(camera, surface=-500e-6)
    monkeypatch.setattr(tile_detector, "_acquire", lambda *a, **k: ["frame"])
    monkeypatch.setattr(
        tile_detector, "_detect", lambda *a, **k: [((1e-6, 2e-6, -530e-6), 0.8, 1.5e-16)]
    )
    detect = tile_detector.make_tile_detector(
        camera=camera,
        scope=scope,
        manager=FakeManager({"segmenterPath": "/models/tuned", "classifierPath": "/c.pt"}),
    )

    result = detect((0.0, 0.0), SearchConstraints())

    assert result.header["detection_models"]["segmenter"] == "/models/tuned"
    assert result.header["detection_models"]["classifier"] == "/c.pt"


def test_a_slice_with_no_directory_still_surveys(monkeypatch):
    # A run started without ever pressing "New slice" leaves Slice.dirHandle at
    # None. It must survey exactly as well, and simply save no imagery.
    rig = _makeRig(monkeypatch)

    result = rig.detect((0.0, 0.0), SearchConstraints())

    assert rig.detectCalls[0][-1] is None
    assert len(result) == 1
    assert result.header["detection_prefix"] is None


def test_a_storage_failure_does_not_abort_the_survey(monkeypatch, sliceDir):
    # The experiment is the experiment: a disk that cannot take the tile stack
    # must not cost the operator the cells in it.
    def boom(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(type(sliceDir), "getDir", boom)
    rig = _savingRig(monkeypatch, sliceDir)

    detections = rig.detect((0.0, 0.0), SearchConstraints())

    assert rig.prefixes[0] is None
    assert len(detections) == 2


def test_the_tile_header_records_no_prefix_when_the_stack_never_landed(monkeypatch, sliceDir):
    # detect_neurons logs and swallows its own save failure, so the survey can
    # be handed detections with the prefix's files missing. The header must not
    # carry a pointer to a stack that was never written.
    rig = _savingRig(monkeypatch, sliceDir, writes=())

    result = rig.detect((0.0, 0.0), SearchConstraints())

    assert rig.prefixes[0] is not None
    assert result.header["detection_prefix"] is None


def test_the_survey_preset_is_loaded_before_every_tile_is_imaged(monkeypatch):
    camera = FakeCamera()
    scope = FakeScope(camera, surface=-500e-6)
    rig = _makeRig(
        monkeypatch, camera=camera, scope=scope, pipette=FakePipette(scope.events), preset="IR"
    )
    rig.detect((0.0, 0.0), SearchConstraints())
    rig.detect((1e-6, 0.0), SearchConstraints())

    events = rig.scope.events
    loads = [i for i, e in enumerate(events) if e == ("preset", "IR")]
    searches = [i for i, e in enumerate(events) if e == "surface_search"]
    homes = [i for i, e in enumerate(events) if e == "home_waited"]
    assert len(loads) == 2
    for home, load, search in zip(homes, loads, searches):
        assert home < load < search


def test_no_preset_is_loaded_when_none_is_configured(rig):
    rig.detect((0.0, 0.0), SearchConstraints())
    assert not any(isinstance(e, tuple) for e in rig.scope.events)


def test_an_unknown_survey_preset_fails_when_the_detector_is_built(monkeypatch):
    with pytest.raises(ValueError, match="GFPP"):
        _makeRig(monkeypatch, preset="GFPP")


def test_the_saved_tile_files_record_the_stacks_global_transform(monkeypatch, sliceDir):
    # Without it a saved stack cannot be placed in the world: the name carries
    # only a timestamp and tile_center has no z and no orientation.
    rig = _savingRig(monkeypatch, sliceDir)

    rig.detect((7e-6, 9e-6), SearchConstraints())

    tiles = _tilesDir(sliceDir)
    base = os.path.basename(rig.prefixes[0])
    # Read from disk rather than the cached handle, so this checks what a later
    # session would find.
    index = readConfigFile(os.path.join(tiles.name(), ".index"), np=np)
    expected = (
        STACK_OFFSET[0] + 2 * STACK_PIXEL,
        STACK_OFFSET[1] + 3 * STACK_PIXEL,
        STACK_OFFSET[2] + 1 * STEP_Z,
    )
    for name in (f"{base}.ma", f"{base}_cellpose_masks.npy"):
        restored = load_transform(index[name]["transform"])
        np.testing.assert_allclose(restored.map((2, 3, 1)), expected)


@pytest.mark.parametrize("affine", [True, False])
def test_computing_the_stack_transform_leaves_the_frames_transform_alone(affine):
    frames = _frames(affine=affine)
    before = frames[0].globalTransform().map((0, 0, 1))
    tile_detector._stack_transform(frames, STEP_Z)
    np.testing.assert_allclose(frames[0].globalTransform().map((0, 0, 1)), before)


@pytest.mark.parametrize("affine", [True, False])
def test_the_stack_transform_puts_each_index_at_its_frames_depth(affine):
    frames = _frames(affine=affine)
    transform = tile_detector._stack_transform(frames, STEP_Z)
    for i, frame in enumerate(frames):
        assert transform.map((0, 0, i))[2] == pytest.approx(frame.globalTransform().map((0, 0, 0))[2])


def test_each_detection_gets_its_own_candidate_id(monkeypatch, sliceDir):
    detections = _savingRig(monkeypatch, sliceDir).detect((0.0, 0.0), SearchConstraints())
    ids = [d.candidate_id for d in detections]
    assert all(len(i) == 32 for i in ids)
    assert len(set(ids)) == len(ids)


def test_the_tile_header_records_the_uuid_of_its_stack(monkeypatch, sliceDir):
    rig = _savingRig(monkeypatch, sliceDir)
    result = rig.detect((0.0, 0.0), SearchConstraints())
    base = os.path.basename(rig.prefixes[0])
    assert result.header["tile_id"] == _tilesDir(sliceDir)[f"{base}.ma"].info()["__uuid__"]


def test_the_tile_header_records_no_tile_id_when_the_stack_never_landed(monkeypatch, sliceDir):
    result = _savingRig(monkeypatch, sliceDir, writes=("mask",)).detect((0.0, 0.0), SearchConstraints())
    assert result.header["tile_id"] is None


def test_the_detector_hands_back_the_tiles_record_header(monkeypatch, sliceDir):
    rig = _savingRig(monkeypatch, sliceDir)
    constraints = SearchConstraints()

    result = rig.detect((7e-6, 9e-6), constraints)

    assert isinstance(result, TileDetections)
    base = os.path.basename(rig.prefixes[0])
    assert result.recordName == f"{base}_detections.yaml"
    assert result.recordDir.name() == _tilesDir(sliceDir).name()
    assert result.header["detection_prefix"] == rig.prefixes[0]
    assert result.header["tile_center"] == pytest.approx([7e-6, 9e-6])
    assert result.header["surface_depth"] == pytest.approx(-500e-6)
    assert result.header["z_bounds"] == pytest.approx(list(constraints.z_bounds(-500e-6)))
    assert isinstance(result.header["detected_at"], float)
    assert result.header["constraints"] == {
        "min_health": constraints.min_health,
        "min_cell_spacing": constraints.min_cell_spacing,
        "depth_range": list(constraints.depth_range),
        "rescans_allowed": constraints.rescans_allowed,
        "min_volume_m3": 0.0,
        "step_z": STEP_Z,
    }


def test_with_no_slice_directory_there_is_nowhere_to_record(rig):
    result = rig.detect((0.0, 0.0), SearchConstraints())
    assert result.recordDir is None
    assert result.recordName is None


def test_a_detection_carries_the_cross_section_detection_measured(rig):
    [detection] = rig.detect((0.0, 0.0), SearchConstraints())
    assert detection.area == DETECTED_AREA


def test_a_detection_from_an_older_detector_has_no_area(rig, monkeypatch):
    # acq4_automation is a separate repository on its own release cadence, and
    # one old enough to report only (position, score, volume) must still survey.
    def olderDetect(stack, xy_scale, z_scale, models, min_volume_m3, save_prefix):
        return [((1e-6, 2e-6, -530e-6), 0.8, 1.5e-16)]

    monkeypatch.setattr(tile_detector, "_detect", olderDetect)

    [detection] = rig.detect((0.0, 0.0), SearchConstraints())

    assert detection.area is None


def test_a_stack_that_landed_but_could_not_be_indexed_keeps_its_prefix_but_has_no_tile_id(
    monkeypatch, sliceDir, caplog
):
    real = type(sliceDir).indexFile

    def failOnStack(self, name, *args, **kwargs):
        if name.endswith(".ma"):
            raise OSError("cannot index")
        return real(self, name, *args, **kwargs)

    monkeypatch.setattr(type(sliceDir), "indexFile", failOnStack)
    rig = _savingRig(monkeypatch, sliceDir)

    with caplog.at_level("WARNING"):
        result = rig.detect((0.0, 0.0), SearchConstraints())

    assert result.header["detection_prefix"] == rig.prefixes[0]
    assert result.header["tile_id"] is None
    assert "could not index it" in caplog.text


# -- seeding a tracker from the saved tile ---------------------------------


# The z step the tracker's reference is resampled at; a stack spaced otherwise is refused.
TRACKER_Z_STEP = 1e-6


@pytest.fixture
def trackerStep():
    """Seeding checks a stack's step against acq4_automation's tracker."""
    pytest.importorskip("acq4_automation")
    return TRACKER_Z_STEP


def _savedTile(sliceDir, shape=(3, 4, 5), transform=True, step=TRACKER_Z_STEP, data=None):
    """A real tile stack on disk, saved (z, y, x) and indexed like the detector's; returns its prefix.

    `transform` writes the detector's transform into the stack file, as it does."""
    from MetaArray import MetaArray

    tiles = sliceDir.getDir("tiles", create=True)
    if data is None:
        data = np.arange(np.prod(shape), dtype=np.uint16).reshape(shape)
    state = tile_detector._stack_transform(_frames(data.shape[0]), step).save_state()
    info = [{"name": "z"}, {"name": "y"}, {"name": "x"}, {"transform": state} if transform else {}]
    MetaArray(data, info=info).write(os.path.join(tiles.name(), "tile_a.ma"))
    tiles.indexFile("tile_a.ma")
    return os.path.join(tiles.name(), "tile_a"), data


def test_the_saved_tile_stack_is_read_back_as_placed_frames(sliceDir, trackerStep):
    prefix, data = _savedTile(sliceDir)

    frames = tile_detector.load_tile_frames(prefix)

    assert len(frames) == data.shape[0]
    for i, frame in enumerate(frames):
        # Frame data is (x, y); the file is (z, y, x).
        np.testing.assert_array_equal(frame.data(), data[i].T)
        np.testing.assert_allclose(
            frame.globalTransform().map((2, 3, 0)),
            (
                STACK_OFFSET[0] + 2 * STACK_PIXEL,
                STACK_OFFSET[1] + 3 * STACK_PIXEL,
                STACK_OFFSET[2] + i * trackerStep,
            ),
        )


def test_a_tile_stack_reference_is_centred_on_the_cell(sliceDir, trackerStep):
    """The frames the tracker is handed put the cell's voxel at the middle of its ROI."""
    from acq4_automation.feature_tracking import CameraCellTracker

    shape = (40, 160, 160)
    data = np.zeros(shape, dtype=np.uint16)
    zi, yi, xi = 20, 80, 80
    data[zi, yi, xi] = 1000
    prefix, _ = _savedTile(sliceDir, data=data)
    frames = tile_detector.load_tile_frames(prefix)
    target = frames[zi].globalTransform().map((xi, yi, 0))

    roi, _, center = CameraCellTracker.__new__(CameraCellTracker)._extract_object_roi(frames, target, single=False)

    peak = np.unravel_index(np.argmax(roi), roi.shape)
    # Both are (z, y, x) ROI indices; the ROI is 20 planes deep, so a cell cut at its
    # true depth sits at plane 10.
    assert np.asarray(center) == pytest.approx(np.array(peak), abs=1.0)
    assert peak[0] == pytest.approx(roi.shape[0] // 2, abs=1)


def test_a_stack_at_another_z_step_is_not_used(sliceDir, trackerStep, caplog):
    prefix, _ = _savedTile(sliceDir, step=2 * TRACKER_Z_STEP)

    with caplog.at_level("WARNING"), pytest.raises(tile_detector.TileStackUnusable) as unusable:
        tile_detector.load_tile_frames(prefix)

    assert unusable.value.reason is tile_detector.TrackerSeed.Z_STEP_MISMATCH
    assert "tile_a.ma" in caplog.text and "2e-06" in caplog.text


def test_a_saved_stack_with_no_transform_is_not_used(sliceDir, trackerStep):
    prefix, _ = _savedTile(sliceDir, transform=False)
    with pytest.raises(tile_detector.TileStackUnusable) as unusable:
        tile_detector.load_tile_frames(prefix)
    assert unusable.value.reason is tile_detector.TrackerSeed.NO_TRANSFORM


def test_the_index_entrys_transform_is_not_a_substitute_for_the_stack_files(sliceDir, trackerStep):
    prefix, _ = _savedTile(sliceDir, transform=False)
    # The file is what detection used; an index entry that has a transform of its own
    # does not stand in for the file having none.
    sliceDir.getDir("tiles").indexFile(
        "tile_a.ma", info={"transform": tile_detector._stack_transform(_frames(3), TRACKER_Z_STEP).save_state()}
    )

    with pytest.raises(tile_detector.TileStackUnusable) as unusable:
        tile_detector.load_tile_frames(prefix)
    assert unusable.value.reason is tile_detector.TrackerSeed.NO_TRANSFORM


def test_a_stack_deleted_after_indexing_is_unreadable(sliceDir, trackerStep, caplog):
    prefix, _ = _savedTile(sliceDir)
    os.remove(f"{prefix}.ma")

    with caplog.at_level("WARNING"), pytest.raises(tile_detector.TileStackUnusable) as unusable:
        tile_detector.load_tile_frames(prefix)

    assert unusable.value.reason is tile_detector.TrackerSeed.UNREADABLE
    assert "tile_a.ma" in caplog.text


def test_a_truncated_stack_is_unreadable(sliceDir, trackerStep):
    prefix, _ = _savedTile(sliceDir)
    with open(f"{prefix}.ma", "r+b") as f:
        f.truncate(60)

    with pytest.raises(tile_detector.TileStackUnusable) as unusable:
        tile_detector.load_tile_frames(prefix)
    assert unusable.value.reason is tile_detector.TrackerSeed.UNREADABLE


# -- detections the tracker could not cut a reference for ------------------

# A stack at the tracker's z step, (x, y, z) = (200, 160, 30) voxels: wider than tall,
# so a seed that mixed x and y up would not come out the size it should.
WIDE_SHAPE = (200, 160, 30)
# A voxel on the stack's low-x face, the other axes centred.
AT_LOW_X = (0, WIDE_SHAPE[1] // 2, WIDE_SHAPE[2] // 2)


def _wideFrames(step=TRACKER_Z_STEP, flip_y=False):
    frames = _frames(WIDE_SHAPE[2], step=step, flip_y=flip_y)
    return [Frame(np.zeros(WIDE_SHAPE[:2]), f.info()) for f in frames]


def _surveyTile(monkeypatch, frames, indices, slice_dir, step=TRACKER_Z_STEP, lands=True):
    """Survey one tile whose stack is `frames`, detecting a cell at each voxel index
    (x, y, z) in `indices`; returns the tile's `TileDetections`.

    The stand-in detector saves the stack the way the real one does -- (z, y, x),
    with the transform it mapped its detections through -- so a cell can be seeded
    from it afterwards. With `lands` False it saves nothing, as a real detector does
    when its save fails and is swallowed."""
    from MetaArray import MetaArray

    camera = FakeCamera()
    scope = FakeScope(camera, surface=-500e-6)

    def fakeDetect(stack, xy_scale, z_scale, models, min_volume_m3, save_prefix):
        transform = tile_detector._stack_transform(stack, z_scale)
        if save_prefix is not None and lands:
            data = np.stack([f.data().T for f in stack]).astype(np.uint16)
            info = [{"name": "z"}, {"name": "y"}, {"name": "x"}, {"transform": transform.save_state()}]
            MetaArray(data, info=info).write(f"{save_prefix}{tile_detector._TILE_STACK_SUFFIX}")
        return [(transform.map(index), 0.8, 1.5e-16, DETECTED_AREA) for index in indices]

    monkeypatch.setattr(tile_detector, "_acquire", lambda *args: frames)
    monkeypatch.setattr(tile_detector, "_detect", fakeDetect)
    detect = tile_detector.make_tile_detector(
        camera=camera, scope=scope, manager=None, slice_dir=slice_dir, step_z=step
    )
    return detect((0.0, 0.0), SearchConstraints())


def _faceToFace():
    """Voxel indices sweeping each axis of a WIDE_SHAPE stack from one face to the
    other, the other axes centred."""
    middle = [size // 2 for size in WIDE_SHAPE]
    indices = []
    for axis, size in enumerate(WIDE_SHAPE):
        for i in range(size):
            index = list(middle)
            index[axis] = i
            indices.append(tuple(index))
    return indices


@pytest.mark.parametrize("flip_y", [False, True])
def test_the_survey_keeps_a_detection_exactly_when_its_cell_can_be_seeded(
    monkeypatch, sliceDir, trackerStep, flip_y
):
    # Where a cell is too close to the stack's edge is the tracker's to say; the
    # survey has only to agree with a real seed, as verify_cell makes it, from the
    # stack as saved.
    from acq4_automation.feature_tracking.cell import Cell

    tile = _surveyTile(monkeypatch, _wideFrames(flip_y=flip_y), _faceToFace(), sliceDir)
    prefix = tile.header["detection_prefix"]
    assert prefix is not None

    kept = set()
    for detection in tile:
        cell = Cell(Point(np.asarray(detection.position), "global"))
        cell.detection_prefix = prefix
        seeded = seed_tracker_from_tile(cell, None, use_cellpose=True, cell_area_m2=DETECTED_AREA)
        assert seeded in (TrackerSeed.SEEDED, TrackerSeed.EDGE)
        assert (seeded is TrackerSeed.SEEDED) is not detection.at_stack_edge, detection.position
        # A cut that fails leaves no tracker for verify_cell to mistake for a seeded one.
        assert cell.isInitialized is not detection.at_stack_edge
        if cell.isInitialized:
            # The 40 um lateral box at 0.32 um/px is 125 px each way, in the planes of
            # a stack wider (200) than tall (160): swapping x and y would not fit it.
            # (Within a voxel: the tracker truncates the box's float size.)
            shape = cell._tracker.motion_estimator.original_object_stack.data.shape
            assert shape == pytest.approx((20, 125, 125), abs=1)
        kept.add(not detection.at_stack_edge)
    assert kept == {True, False}, "the sweep must reach both sides of the edge"


def test_a_failed_save_marks_no_detection_at_the_stack_edge(monkeypatch, sliceDir, trackerStep):
    # Nothing will be seeded from a stack that never landed, so a cell at its edge
    # gets a fresh reference like any other and must not be lost.
    landed = _surveyTile(monkeypatch, _wideFrames(), [AT_LOW_X], sliceDir)
    failed = _surveyTile(monkeypatch, _wideFrames(), [AT_LOW_X], sliceDir, lands=False)

    assert [d.at_stack_edge for d in landed] == [True]
    assert failed.header["detection_prefix"] is None
    assert [d.at_stack_edge for d in failed] == [False]


def test_without_a_saved_stack_no_detection_is_at_its_edge(monkeypatch, trackerStep):
    tile = _surveyTile(monkeypatch, _wideFrames(), [AT_LOW_X], slice_dir=None)
    assert [d.at_stack_edge for d in tile] == [False]


def test_a_stack_seeding_would_refuse_has_no_detection_at_its_edge(monkeypatch, sliceDir, trackerStep):
    # At another z step seeding refuses the whole stack, so its cells all get fresh references.
    step = 2 * TRACKER_Z_STEP
    tile = _surveyTile(monkeypatch, _wideFrames(step=step), [AT_LOW_X], sliceDir, step=step)
    assert tile.header["detection_prefix"] is not None
    assert [d.at_stack_edge for d in tile] == [False]
