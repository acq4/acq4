"""Tests for seeding, loading and running the bundled example Autopatch protocols.

Each `_example_*.py` template must load through ProtocolFile and run through the
Orchestrator, and must be copied into an operator's protocol directory under its
live name -- the prefix stripped -- whenever that name is missing there.

Do not test what an example *does*. The examples are templates an operator copies
and rewrites; which actions one calls, in what order, and with which params is an
illustration, not a contract, and pinning it only means every edit to an example
also edits a test that asserts the example is what it is. Test the actions those
examples call, where the behavior actually lives. The patch-seq examples are the
exception: their branch logic (fail policies, which stages each patch outcome
reaches, parameters a stage needs) lives in the example itself, so it is tested
here."""
from __future__ import annotations

import importlib
import os
from unittest.mock import MagicMock

import pytest

import acq4.modules.Autopatch.example_protocols as example_protocols_pkg
import acq4.modules.Autopatch.example_protocols._example_patch_seq as example_patch_seq_mod
import acq4.modules.Autopatch.example_protocols._example_patch_seq_allen_stimsets as allen_mod
from acq4.devices.InteractionSiteArray import InteractionSiteArray
from acq4.devices.MockStage import MockStage
from acq4.devices.Pipette.pipette import Pipette
from acq4.experiment.actions import fsm as fsm_mod
from acq4.experiment.actions import sites as sites_mod
from acq4.experiment.actions.sites import build_tube_report
from acq4.experiment.exceptions import AbortExperiment, AdvanceToNextCell
from acq4.experiment.tube_ids import generate_tube_ids, write_tube_count
from acq4.experiment.context import ExecutionContext
from acq4.experiment.orchestrator import Orchestrator
from acq4.experiment.protocol_directory import ProtocolDirectory
from acq4.experiment.protocol_file import ProtocolFile
from acq4.modules.Autopatch.example_protocols import (
    EXAMPLE_PREFIX,
    EXAMPLE_PROTOCOLS_DIR,
    seed_example_protocols,
)
import acq4.util.DataManager as dm
from acq4.util import Qt

from .fakes import fakeModule

_EXAMPLES_DIR = os.path.dirname(example_protocols_pkg.__file__)
_TEMPLATES = [
    "_example_prompt.py",
    "_example_patch.py",
    "_example_patch_seq.py",
    "_example_adaptive_seal.py",
    "_example_patch_seq_allen_stimsets.py",
]
_LIVE_NAMES = {"prompt", "patch", "patch_seq", "adaptive_seal", "patch_seq_allen_stimsets"}
_LIVE_FILES = {f"{name}.py" for name in _LIVE_NAMES}

# The `actions` package re-exports `prompt` (the function) under the same name
# as the `prompt` submodule, so `acq4.experiment.actions.prompt` no longer
# resolves to the module via attribute access; go through sys.modules (via
# import_module) to reach the real submodule for monkeypatching.
_prompt_mod = importlib.import_module("acq4.experiment.actions.prompt")


@pytest.fixture(scope="module")
def qapp():
    return Qt.QApplication.instance() or Qt.QApplication([])


@pytest.mark.parametrize("filename", _TEMPLATES)
def test_bundled_example_loads_through_protocol_file(filename):
    pf = ProtocolFile(os.path.join(_EXAMPLES_DIR, filename))
    pf.load()
    assert pf.is_loaded is True
    assert pf.load_error is None
    assert callable(pf.run)
    # PARAMS builds a param_tree without raising, for either bundled example's
    # single declared param.
    assert pf.param_tree is not None


def test_example_prompt_exposes_message_param_with_a_default():
    pf = ProtocolFile(os.path.join(_EXAMPLES_DIR, "_example_prompt.py"))
    pf.load()
    assert pf.param_values() == {"message": "Ready to patch this cell?"}


@pytest.mark.parametrize("filename", _TEMPLATES)
def test_bundled_example_declares_a_tip_on_every_param(filename):
    """Bundled examples are the templates operators copy, so every param they
    expose must demonstrate an operator-facing tip -- not just the name."""
    pf = ProtocolFile(os.path.join(_EXAMPLES_DIR, filename))
    pf.load()
    for child in pf.param_tree.children():
        assert child.opts.get("tip"), f"{filename}: {child.name()!r} has no tip"


def test_example_prompt_description_is_populated_from_its_module_docstring():
    """The operator's protocol picker shows ProtocolFile.description, so it
    must actually describe the single-acknowledgement prompt this protocol
    runs -- not some other behavior."""
    pf = ProtocolFile(os.path.join(_EXAMPLES_DIR, "_example_prompt.py"))
    pf.load()
    assert pf.description == (
        "Ask the operator to confirm they're ready.\n"
        "Hardware-free demo protocol."
    )


def test_example_protocols_dir_points_at_the_bundled_package_files():
    """The constant names the package directory itself: it is what seeding
    copies out of, so every template has to be there and has to load."""
    assert os.path.isdir(EXAMPLE_PROTOCOLS_DIR)
    assert os.path.samefile(EXAMPLE_PROTOCOLS_DIR, _EXAMPLES_DIR)
    for name in _TEMPLATES:
        pf = ProtocolFile(os.path.join(EXAMPLE_PROTOCOLS_DIR, name))
        pf.load()
        assert pf.is_loaded is True


def test_every_protocol_in_the_package_carries_the_template_prefix():
    """A template that lost its prefix would be listed and run straight out of
    the package, which is the arrangement the prefix exists to prevent."""
    found = [
        entry
        for entry in os.listdir(EXAMPLE_PROTOCOLS_DIR)
        if entry.endswith(".py") and entry != "__init__.py"
    ]
    assert all(entry.startswith(EXAMPLE_PREFIX) for entry in found)
    assert sorted(found) == sorted(_TEMPLATES)


def test_the_templates_are_never_listed_as_protocols_themselves():
    """`_`-prefixed files are skipped by the scan, so even a protocol directory
    pointed straight at the package lists nothing: a template is only ever
    reached through the copy seeding made of it."""
    directory = ProtocolDirectory(EXAMPLE_PROTOCOLS_DIR)
    directory.scan()

    assert directory.protocols == {}


def test_seeding_copies_every_template_in_under_its_live_name(tmp_path):
    """The prefix is what distinguishes a template in the repo from the
    operator's live copy of it, so the copy drops it."""
    dest = tmp_path / "autopatch_protocols"
    seed_example_protocols(str(dest))

    assert {p.name for p in dest.glob("*.py")} == _LIVE_FILES

    directory = ProtocolDirectory(str(dest))
    directory.scan()
    assert set(directory.protocols) == _LIVE_NAMES
    for name in _LIVE_NAMES:
        assert directory.get(name).is_loaded is True


def test_a_seeded_copy_is_the_template_verbatim(tmp_path):
    dest = tmp_path / "autopatch_protocols"
    seed_example_protocols(str(dest))

    for template in _TEMPLATES:
        live = template.removeprefix(EXAMPLE_PREFIX)
        with open(os.path.join(EXAMPLE_PROTOCOLS_DIR, template)) as fh:
            assert (dest / live).read_text() == fh.read()


def test_seeding_creates_the_protocol_directory_when_it_does_not_exist(tmp_path):
    dest = tmp_path / "not_yet" / "autopatch_protocols"
    seed_example_protocols(str(dest))

    assert dest.is_dir()


def test_seeding_reports_the_copies_it_made_and_nothing_on_a_second_pass(tmp_path):
    dest = tmp_path / "autopatch_protocols"

    assert set(seed_example_protocols(str(dest))) == _LIVE_FILES
    assert seed_example_protocols(str(dest)) == []


def test_seeding_leaves_an_operators_edited_copy_alone(tmp_path):
    """Missing is checked by name and never by content: once a copy exists it
    is the operator's file, however far it has diverged from the template it
    started as. This is the whole point of seeding only what is absent."""
    dest = tmp_path / "autopatch_protocols"
    dest.mkdir()
    mine = "PARAMS = []\n\n\ndef run(ctx, **params):\n    return \"mine\"\n"
    (dest / "prompt.py").write_text(mine)

    copied = seed_example_protocols(str(dest))

    assert (dest / "prompt.py").read_text() == mine
    assert "prompt.py" not in copied


def test_seeding_leaves_an_emptied_out_copy_alone(tmp_path):
    """An operator who gutted an example meant to; a name that is taken is
    taken, even by a file that would not load."""
    dest = tmp_path / "autopatch_protocols"
    dest.mkdir()
    (dest / "patch.py").write_text("")

    seed_example_protocols(str(dest))

    assert (dest / "patch.py").read_text() == ""


def test_seeding_restores_only_the_copy_the_operator_deleted(tmp_path):
    dest = tmp_path / "autopatch_protocols"
    seed_example_protocols(str(dest))
    (dest / "patch.py").unlink()
    mine = "PARAMS = []\n\n\ndef run(ctx, **params):\n    return \"mine\"\n"
    (dest / "prompt.py").write_text(mine)

    copied = seed_example_protocols(str(dest))

    assert copied == ["patch.py"]
    assert (dest / "prompt.py").read_text() == mine


def test_seeding_leaves_an_operators_own_unrelated_protocols_alone(tmp_path):
    dest = tmp_path / "autopatch_protocols"
    dest.mkdir()
    (dest / "my_own.py").write_text("PARAMS = []\n\n\ndef run(ctx, **params):\n    pass\n")

    seed_example_protocols(str(dest))

    directory = ProtocolDirectory(str(dest))
    directory.scan()
    assert set(directory.protocols) == _LIVE_NAMES | {"my_own"}


def test_example_prompt_runs_end_to_end_and_finishes_the_cell_as_done(tmp_path, monkeypatch):
    """End-to-end demo with the operator simulated: prompt_user is patched to
    return a choice immediately (standing in for the human click) since a
    stray QApplication left behind by another test would otherwise make
    prompt() block forever waiting for a real one. Everything else is real:
    ProtocolFile loading and the orchestrator running the protocol. The
    protocol never advances the queue itself -- run() returning normally is
    what the orchestrator's success path (Orchestrator._processCell's `else`
    branch) reports as "done"."""
    monkeypatch.setattr(_prompt_mod, "prompt_user", lambda title, message, choices: choices[0])

    pf = ProtocolFile(os.path.join(EXAMPLE_PROTOCOLS_DIR, "_example_prompt.py"))
    pf.load()

    orch = Orchestrator(pf, contextFactory=lambda cell: ExecutionContext(cell=cell))
    finished = []
    orch.sigCellFinished.connect(lambda cell, status: finished.append((cell, status)))
    orch.run_sync_cell("cell-1")

    assert finished == [("cell-1", "done")]


def test_autopatch_window_init_seeds_the_examples_into_the_protocol_dir(qapp, tmp_path):
    """Startup is where the operator's directory is checked for missing copies:
    AutopatchWindow's own init creates a not-yet-existing protocol dir, copies
    every template into it under its live name, and lists those copies."""
    from acq4.modules.Autopatch.Autopatch import AutopatchWindow

    class _FakeDeviceSelector(Qt.QWidget):
        def getSelectedObj(self):
            return None

    protocolDir = tmp_path / "does_not_exist_yet" / "autopatch_protocols"
    win = AutopatchWindow(
        module=fakeModule(),
        protocolDir=str(protocolDir),
        pipetteSelector=_FakeDeviceSelector(),
        cameraSelector=_FakeDeviceSelector(),
    )

    items = {win.protocolPanel.fileCombo.itemText(i) for i in range(win.protocolPanel.fileCombo.count())}
    assert items == _LIVE_NAMES
    assert {p.name for p in protocolDir.glob("*.py")} == _LIVE_FILES
    # ...and what the picker lists are those copies, not the package's files.
    for name in _LIVE_NAMES:
        protocol = win.protocolPanel.directory.get(name)
        assert os.path.dirname(protocol.path) == str(protocolDir)


def test_autopatch_window_init_does_not_overwrite_an_edited_copy(qapp, tmp_path):
    from acq4.modules.Autopatch.Autopatch import AutopatchWindow

    class _FakeDeviceSelector(Qt.QWidget):
        def getSelectedObj(self):
            return None

    protocolDir = tmp_path / "autopatch_protocols"
    protocolDir.mkdir()
    mine = "PARAMS = []\n\n\ndef run(ctx, **params):\n    return \"mine\"\n"
    (protocolDir / "prompt.py").write_text(mine)

    AutopatchWindow(
        module=fakeModule(),
        protocolDir=str(protocolDir),
        pipetteSelector=_FakeDeviceSelector(),
        cameraSelector=_FakeDeviceSelector(),
    )

    assert (protocolDir / "prompt.py").read_text() == mine


# -- example_patch_seq -------------------------------------------------------


class _SeqPipette(Qt.QObject):
    """The least PatchPipette _drive_fsm needs: it reaches the requested entry
    state and then 'out', which is the only terminal collect declares."""

    sigStateChanged = Qt.Signal(object, object, object)
    sigNewEvent = Qt.Signal(object, object)

    def __init__(self, pipetteDevice):
        super().__init__()
        self.pipetteDevice = pipetteDevice
        self.clampDevice = None
        self.cell = None
        self._current = "out"

    def name(self):
        return "Pipette1"

    def setCell(self, cell, target=True):
        self.cell = cell

    def setState(self, state, **config):
        self._changeState(state)
        self._changeState("out")

    def _changeState(self, state):
        old, self._current = self._current, state
        self.sigStateChanged.emit(self, state, old)

    def getState(self):
        return None


def _rack_pipette(rows=1, cols=4):
    """A real InteractionSiteArray behind a Pipette stub carrying the real
    site-assignment methods, wrapped in the minimal PatchPipette above."""
    storage = {}
    # Populated as devices are built; the array resolves its parentDevice during
    # construction, so getDevice has to be live before that call -- hence a dict
    # the closure reads rather than a side_effect set afterwards.
    devices = {}
    device_manager = MagicMock()
    device_manager.readConfigFile.side_effect = lambda path: storage.get(path, {})
    device_manager.writeConfigFile.side_effect = lambda data, path: storage.update(
        {path: dict(data)}
    )
    device_manager.configFileName.side_effect = lambda path: path
    device_manager.listDevices.return_value = []
    device_manager.listInterfaces.return_value = []
    device_manager.getDevice.side_effect = devices.get

    devices["TestStage"] = stage = MockStage(device_manager, {"nAxes": 3}, "TestStage")
    devices["Rack"] = array = InteractionSiteArray(
        device_manager,
        {
            "rows": rows,
            "cols": cols,
            "siteRadius": 1e-3,
            "siteHeight": 5e-3,
            "parentDevice": "TestStage",
            "role": "nucleus",
        },
        "Rack",
    )

    class _StubPipette:
        def name(self_):
            return "TestPip"

        def configPath(self_):
            return os.path.join("devices", f"{self_.name()}_config")

        def readConfigFile(self_, filename):
            return self_.dm.readConfigFile(os.path.join(self_.configPath(), filename))

        def writeConfigFile(self_, data, filename):
            self_.dm.writeConfigFile(data, os.path.join(self_.configPath(), filename))

    _StubPipette._loadSiteAssignments = Pipette._loadSiteAssignments
    _StubPipette.getSiteFor = Pipette.getSiteFor
    _StubPipette.getSiteDeviceFor = Pipette.getSiteDeviceFor
    _StubPipette.setSiteFor = Pipette.setSiteFor

    pipette_device = _StubPipette()
    pipette_device.dm = device_manager
    pipette_device.config = {}
    pipette_device._site_assignments = {}
    pipette_device._loadSiteAssignments()
    pipette_device.setSiteFor("nucleus", array)

    # The first rack is labelled the way the operator would label it, so the
    # day's tube numbering and the ids on the sites start out consistent.
    ids = generate_tube_ids("T{tube_count}_{well}", rows, cols, 0)
    for index, site in enumerate(array.sites):
        site.tube_id = ids[index]
    write_tube_count(array, len(array.sites))

    return _SeqPipette(pipette_device), array, stage


def _seq_actions(monkeypatch, calls):
    """Stub everything that touches hardware or the FSM, leaving the three
    nucleus actions -- the gate, the swap, and collect -- real."""
    # collect drives the FSM for real, and _drive_fsm would otherwise start a
    # MultiPatchLogWriter against the cell directory. The event log is not what
    # this test is about, and a real one would write files into the tree the
    # report is read back out of.
    monkeypatch.setattr(fsm_mod, "_openWriter", lambda ctx, full: None)
    monkeypatch.setattr(
        example_patch_seq_mod,
        "clean",
        lambda ctx, only_if_needed=True: calls.append("clean"),
    )
    for name in (
        "verify_cell",
        "go_search",
        "find_tip",
        "go_above_target",
        "cellfie",
        "go_approach",
        "go_park",
        "run_task",
        "mark_important",
        "home_with_nucleus",
    ):
        monkeypatch.setattr(
            example_patch_seq_mod, name, lambda ctx, _n=name: calls.append(_n)
        )
    monkeypatch.setattr(
        example_patch_seq_mod, "load_preset", lambda ctx, preset: calls.append("preset")
    )
    monkeypatch.setattr(
        example_patch_seq_mod,
        "sonicate",
        lambda ctx, protocol, pressure=None, settle=0.0: calls.append("sonicate"),
    )
    monkeypatch.setattr(
        example_patch_seq_mod, "snap", lambda ctx, name="image": calls.append(("snap", name))
    )
    monkeypatch.setattr(
        example_patch_seq_mod, "prompt", lambda ctx, message: calls.append("prompt")
    )
    monkeypatch.setattr(example_patch_seq_mod, "patch", lambda ctx: "whole cell")
    monkeypatch.setattr(example_patch_seq_mod, "reseal", lambda ctx: "outside out")


@pytest.fixture
def seq_day(tmp_path):
    day = dm.getDirHandle(str(tmp_path / "2026.11.02_000"), create=True)
    day.setInfo({"dirType": "Day"})
    slice_dir = day.getDir("Slice_000", create=True)
    slice_dir.setInfo({"dirType": "Slice"})
    return day, slice_dir


def _info_off_disk(cell_dir):
    """The cell's info as a fresh handle reads it, bypassing the handle cache."""
    return dm.getDirHandle(cell_dir.name()).info()


class _SeqManager:
    """Hands out one fresh cell directory per cell, the way the orchestrator
    makes a cell's directory current before the protocol runs."""

    def __init__(self, slice_dir):
        self.slice_dir = slice_dir
        self.current = None
        self.made = 0

    def next_cell(self):
        name = f"Cell_{self.made:03d}"
        self.made += 1
        self.current = self.slice_dir.getDir(name, create=True)
        self.current.setInfo({"dirType": "Cell"})
        return self.current

    def getCurrentDir(self):
        return self.current


def test_example_patch_seq_fills_a_rack_cell_by_cell(qapp, monkeypatch, seq_day):
    """The defect the whole feature exists for: nothing used to set used_up, so
    every nucleus went into tube 0 forever."""
    _, slice_dir = seq_day
    pip, array, stage = _rack_pipette(cols=4)
    try:
        calls = []
        _seq_actions(monkeypatch, calls)
        monkeypatch.setattr(
            sites_mod,
            "prompt_tube_rack",
            lambda title, text, rows, cols, make_ids, start_n, extra_text=None: (
                make_ids(start_n, False),
                start_n,
            ),
        )
        manager = _SeqManager(slice_dir)

        cells = []
        for _ in range(4):
            cell_dir = manager.next_cell()
            cells.append(cell_dir)
            example_patch_seq_mod.run(
                ExecutionContext(pipette=pip, manager=manager),
                tube_id_format="T{tube_count}_{well}",
            )

        assert [c.info()["nucleus_tube_position"] for c in cells] == [
            "A01",
            "A02",
            "A03",
            "A04",
        ]
        assert [c.info()["nucleus_tube_id"] for c in cells] == [
            "T0_A01",
            "T1_A02",
            "T2_A03",
            "T3_A04",
        ]
        # Off disk, not through the handle's cache: what survives the session.
        for index, cell_dir in enumerate(cells):
            on_disk = _info_off_disk(cell_dir)
            assert on_disk["nucleus_tube_position"] == f"A0{index + 1}"
            assert on_disk["nucleus_tube_id"] == f"T{index}_A0{index + 1}"
    finally:
        stage.quit()


def test_example_patch_seq_swaps_the_rack_and_keeps_going(qapp, monkeypatch, seq_day):
    _, slice_dir = seq_day
    pip, array, stage = _rack_pipette(cols=4)
    try:
        calls = []
        _seq_actions(monkeypatch, calls)
        swaps = []

        def fake_prompt(title, text, rows, cols, make_ids, start_n, extra_text=None):
            swaps.append(extra_text)
            return make_ids(start_n, False), start_n

        monkeypatch.setattr(sites_mod, "prompt_tube_rack", fake_prompt)
        manager = _SeqManager(slice_dir)

        cells = []
        for _ in range(5):
            cells.append(manager.next_cell())
            example_patch_seq_mod.run(
                ExecutionContext(pipette=pip, manager=manager),
                tube_id_format="T{tube_count}_{well}",
            )

        # One swap, at the fifth cell -- the gate sits at the top of the
        # protocol, so the operator is called over at the START of the cell that
        # has nowhere to go rather than after the deposit that exhausted the rack.
        assert len(swaps) == 1
        # The fifth cell reuses position A01 of a NEW rack, whose id continues
        # the day's numbering rather than restarting it.
        on_disk = _info_off_disk(cells[4])
        assert on_disk["nucleus_tube_position"] == "A01"
        assert on_disk["nucleus_tube_id"] == "T4_A01"
        # And the report the operator was shown at the swap named the old rack's
        # tubes and the cells in them.
        assert "T0_A01" in swaps[0]
        assert "Slice_000/Cell_000" in swaps[0]
    finally:
        stage.quit()


def test_example_patch_seq_aborts_when_the_operator_cancels_the_swap(
    qapp, monkeypatch, seq_day
):
    """Carrying on would patch a cell with nowhere to put its nucleus."""
    _, slice_dir = seq_day
    pip, array, stage = _rack_pipette(cols=1)
    try:
        calls = []
        _seq_actions(monkeypatch, calls)
        monkeypatch.setattr(
            sites_mod,
            "prompt_tube_rack",
            lambda *a, **k: None,
        )
        manager = _SeqManager(slice_dir)
        for site in array.sites:
            site.used_up = True

        manager.next_cell()
        with pytest.raises(AbortExperiment):
            example_patch_seq_mod.run(ExecutionContext(pipette=pip, manager=manager))

        # Nothing was patched: the gate is ahead of the clean for exactly this.
        assert calls == []
    finally:
        stage.quit()


def test_example_patch_seq_skips_the_nucleus_tail_when_reseal_falls_back(
    qapp, monkeypatch, seq_day
):
    """reseal returning 'whole cell' means it fell back and there is no nucleus
    to deposit."""
    _, slice_dir = seq_day
    pip, array, stage = _rack_pipette(cols=2)
    try:
        calls = []
        _seq_actions(monkeypatch, calls)
        monkeypatch.setattr(example_patch_seq_mod, "reseal", lambda ctx: "whole cell")
        manager = _SeqManager(slice_dir)
        cell_dir = manager.next_cell()

        example_patch_seq_mod.run(ExecutionContext(pipette=pip, manager=manager))

        assert "home_with_nucleus" not in calls
        assert "nucleus_tube_id" not in cell_dir.info()
        assert array.sites[0].used_up is False
        assert calls[-1] == "go_park"
    finally:
        stage.quit()


def test_example_patch_seq_images_the_outside_out_cell_before_homing_it(
    qapp, monkeypatch, seq_day
):
    _, slice_dir = seq_day
    pip, array, stage = _rack_pipette(cols=2)
    try:
        calls = []
        _seq_actions(monkeypatch, calls)
        manager = _SeqManager(slice_dir)
        manager.next_cell()

        example_patch_seq_mod.run(ExecutionContext(pipette=pip, manager=manager))

        # reseal -> one image -> home with nucleus -> deposit.
        assert calls.count(("snap", "outside_out")) == 1
        assert calls.index(("snap", "outside_out")) < calls.index("home_with_nucleus")
    finally:
        stage.quit()


def test_example_patch_seq_parks_the_pipette_however_the_attempt_ends(
    qapp, monkeypatch, seq_day
):
    _, slice_dir = seq_day
    pip, array, stage = _rack_pipette(cols=2)
    try:
        calls = []
        _seq_actions(monkeypatch, calls)
        monkeypatch.setattr(example_patch_seq_mod, "patch", lambda ctx: "bath")
        manager = _SeqManager(slice_dir)
        manager.next_cell()

        example_patch_seq_mod.run(ExecutionContext(pipette=pip, manager=manager))

        assert calls.index("go_approach") < calls.index("go_park")
        assert "home_with_nucleus" not in calls
    finally:
        stage.quit()


def test_the_finished_day_reports_every_cell_against_its_tube(
    qapp, monkeypatch, seq_day
):
    _, slice_dir = seq_day
    pip, array, stage = _rack_pipette(cols=3)
    try:
        calls = []
        _seq_actions(monkeypatch, calls)
        monkeypatch.setattr(
            sites_mod,
            "prompt_tube_rack",
            lambda title, text, rows, cols, make_ids, start_n, extra_text=None: (
                make_ids(start_n, False),
                start_n,
            ),
        )
        manager = _SeqManager(slice_dir)
        for _ in range(2):
            manager.next_cell()
            example_patch_seq_mod.run(
                ExecutionContext(pipette=pip, manager=manager),
                tube_id_format="T{tube_count}_{well}",
            )

        report = build_tube_report(array, manager.getCurrentDir())

        lines = report.split("\n")
        assert lines[1].split() == ["0", "A01", "Slice_000/Cell_000", "T0_A01"]
        assert lines[2].split() == ["1", "A02", "Slice_000/Cell_001", "T1_A02"]
        assert lines[3].split() == ["2", "A03", "--", "T2_A03"]
    finally:
        stage.quit()


def test_an_unlabelled_rack_records_the_position_and_an_empty_tube_id(
    qapp, monkeypatch, seq_day
):
    """The operator labels the first rack through the array's own device GUI
    before a run. Until they do, a cell still lands in a tube; it just has no id
    to report."""
    _, slice_dir = seq_day
    pip, array, stage = _rack_pipette(cols=2)
    try:
        for site in array.sites:
            site.tube_id = None
        calls = []
        _seq_actions(monkeypatch, calls)
        manager = _SeqManager(slice_dir)
        cell_dir = manager.next_cell()

        example_patch_seq_mod.run(ExecutionContext(pipette=pip, manager=manager))

        on_disk = _info_off_disk(cell_dir)
        assert on_disk["nucleus_tube_position"] == "A01"
        assert on_disk["nucleus_tube_id"] == ""
        lines = build_tube_report(array, cell_dir).split("\n")
        assert lines[1].split() == ["0", "A01", "--"]
    finally:
        stage.quit()


# -- example_patch_seq_allen_stimsets ----------------------------------------------------


def _run_allen_example(
    monkeypatch, seal_outcome="cell attached", failing=(), calls=None, **params
):
    """Run the allen-stimsets example with every action stubbed; return its calls as
    (name, args, kwargs), ctx excluded, also appended to *calls*. Stimsets named in
    *failing* fail."""
    from acq4.util.allen_stimsets.core import SetResult

    mod = allen_mod
    calls = [] if calls is None else calls

    def stub(name, value=None):
        def action(ctx, *args, **kwargs):
            calls.append((name, args, kwargs))
            return value(args) if callable(value) else value

        return action

    for name in (
        "cellfie",
        "clean",
        "collect",
        "find_tip",
        "go_above_target",
        "go_approach",
        "go_home",
        "go_park",
        "go_search",
        "home_with_nucleus",
        "load_preset",
        "mark_important",
        "prompt",
        "snap",
        "sonicate",
        "swap_tubes",
        "verify_cell",
    ):
        monkeypatch.setattr(mod, name, stub(name))
    monkeypatch.setattr(mod, "nucleus_sites_exhausted", stub("nucleus_sites_exhausted", False))
    monkeypatch.setattr(mod, "seal", stub("seal", seal_outcome))
    monkeypatch.setattr(mod, "break_in", stub("break_in", "whole cell"))
    monkeypatch.setattr(mod, "reseal", stub("reseal", "outside out"))
    monkeypatch.setattr(
        mod, "run_stimset", stub("run_stimset", lambda args: SetResult(args[0] not in failing))
    )
    monkeypatch.setattr(mod, "run_stimset_chain", stub("run_stimset_chain", []))

    pf = ProtocolFile(os.path.join(EXAMPLE_PROTOCOLS_DIR, "_example_patch_seq_allen_stimsets.py"))
    pf.load()
    mod.run(ExecutionContext(), **dict(pf.param_values(), **params))
    return calls


def _stimsetCalls(calls):
    return [c for c in calls if c[0] in ("run_stimset", "run_stimset_chain")]


@pytest.mark.parametrize(
    "seal_outcome, stimsets, broke_in",
    [
        (
            "cell attached",
            [
                allen_mod.SMOKE_TEST,
                allen_mod.IN_BATH,
                allen_mod.CELL_ATTACHED,
                allen_mod.BREAK_IN,
                allen_mod.WHOLE_CELL_CHAIN[0],
                allen_mod.EXPERIMENT_END,
            ],
            True,
        ),
        # seal() already reached whole cell: no seal recording, no break-in
        (
            "whole cell",
            [
                allen_mod.SMOKE_TEST,
                allen_mod.IN_BATH,
                allen_mod.BREAK_IN,
                allen_mod.WHOLE_CELL_CHAIN[0],
                allen_mod.EXPERIMENT_END,
            ],
            False,
        ),
        ("bath", [allen_mod.SMOKE_TEST, allen_mod.IN_BATH], False),
    ],
)
def test_example_patch_seq_allen_stimsets_stages_per_seal_outcome(
    monkeypatch, seal_outcome, stimsets, broke_in
):
    calls = _run_allen_example(monkeypatch, seal_outcome)
    stimsetCalls = _stimsetCalls(calls)
    assert [args[0] for _, args, _ in stimsetCalls] == stimsets
    assert any(name == "break_in" for name, _, _ in calls) == broke_in
    assert calls[-1][0] == "go_park"  # no prompt: each of these is an expected end
    in_bath = [kw for _, args, kw in stimsetCalls if args[0] == allen_mod.IN_BATH]
    assert in_bath[0]["pressure"] == 3500.0


def test_example_patch_seq_allen_stimsets_whole_cell_stages(monkeypatch):
    for run_chirps, then in [(False, []), (True, [allen_mod.CHIRP_CHAIN])]:
        calls = _run_allen_example(monkeypatch, run_chirps=run_chirps, in_bath_pressure=2000.0)
        byFirstArg = {args[0]: (name, args, kw) for name, args, kw in _stimsetCalls(calls)}
        name, args, kw = byFirstArg[allen_mod.WHOLE_CELL_CHAIN[0]]
        # the chirps run in the same chain call, so VM's autobias target still holds for them
        assert name == "run_stimset_chain" and args == allen_mod.WHOLE_CELL_CHAIN
        assert kw["then"] == then
        assert byFirstArg[allen_mod.EXPERIMENT_END][2]["clamp_mode"] == "VC"
        assert byFirstArg[allen_mod.IN_BATH][2]["pressure"] == 2000.0


def test_example_patch_seq_allen_stimsets_prompts_after_an_unexpected_seal_outcome(monkeypatch):
    calls = _run_allen_example(monkeypatch, "failed")
    assert [c[0] for c in calls[-2:]] == ["go_park", "prompt"]


_FAIL_STAGES = [
    ("on_smoke_test_fail", allen_mod.SMOKE_TEST, allen_mod.IN_BATH),
    ("on_in_bath_fail", allen_mod.IN_BATH, allen_mod.CELL_ATTACHED),
    ("on_cell_attached_fail", allen_mod.CELL_ATTACHED, allen_mod.BREAK_IN),
    ("on_break_in_fail", allen_mod.BREAK_IN, allen_mod.WHOLE_CELL_CHAIN[0]),
]


@pytest.mark.parametrize("param, failed, following", _FAIL_STAGES)
@pytest.mark.parametrize(
    "policy, raised",
    [("continue", None), ("next cell", AdvanceToNextCell), ("abort run", AbortExperiment)],
)
def test_example_patch_seq_allen_stimsets_fail_policies(
    monkeypatch, param, failed, following, policy, raised
):
    calls = []
    if raised is None:
        _run_allen_example(monkeypatch, failing=(failed,), calls=calls, **{param: policy})
    else:
        with pytest.raises(raised):
            _run_allen_example(monkeypatch, failing=(failed,), calls=calls, **{param: policy})
    played = [args[0] for _, args, _ in _stimsetCalls(calls)]
    assert failed in played and (following in played) == (raised is None)
    # the pipette is parked on the way out, except when the smoke test ends the cell
    # before the pipette has left home
    parked = any(name == "go_park" for name, _, _ in calls)
    assert parked == (raised is None or failed != allen_mod.SMOKE_TEST)
