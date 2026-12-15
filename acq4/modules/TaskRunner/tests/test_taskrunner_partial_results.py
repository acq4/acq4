"""TaskRunner's partial-result plumbing, run against a stand-in manager and fake devices."""

import importlib
import logging
import math
import threading
import time
from types import SimpleNamespace

import pytest

import pyqtgraph as pg
import pyqtgraph.configfile as configfile
from acq4.Manager import Task as ManagerTask
from acq4.devices.Device import DeviceTask, TaskGui
from acq4.modules.TaskRunner.TaskRunner import TaskRunner, TaskThread, partialUpdateReport
from acq4.modules.TaskRunner.analysisModules.AnalysisModule import AnalysisModule
from acq4.tests.task_fakes import FakeDevice, FakeManager, Snapshot
from acq4.util import Qt
from acq4.util.partial_results import EMITTER_THREAD_PREFIX, SettleSpec, partialFailureMessage

INF = math.inf
taskRunnerModule = importlib.import_module("acq4.modules.TaskRunner.TaskRunner")


# ---- stand-ins -------------------------------------------------------------------------------

class _StreamingDeviceTask(DeviceTask):
    """Acquires nPartials chunks on its own reader thread, notifying its task after each.

    Finishes once a partial result with every chunk was collected (or failed), so every run emits.
    """

    def __init__(self, dev, cmd, parentTask):
        DeviceTask.__init__(self, dev, cmd, parentTask)
        self.nPartials = cmd.get('nPartials', 5)
        self.failPartial = cmd.get('failPartial', False)
        self.result = object()
        self.acquired = 0
        self._collected = threading.Event()  # a partial with every chunk was asked for
        self._reader = None

    def settleSpecs(self):
        return {'ch': SettleSpec(0.01, 'causal')}

    def partialResult(self):
        n = self.acquired
        if n == self.nPartials or self.failPartial:  # a failing device is asked only once
            self._collected.set()
        if self.failPartial:
            raise RuntimeError("partial failure")
        return Snapshot({'ch': n})

    def start(self):
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        parent = self.parentTask()
        for i in range(self.nPartials):
            self.acquired = i + 1
            parent.notifyPartialData()
            time.sleep(0.002)
        if parent.updateInterval() is not None:
            self._collected.wait(5)

    def isDone(self):
        return not self._reader.is_alive()

    def stop(self, abort=False):
        if self._reader is not None:
            self._reader.join(5)

    def getResult(self):
        return self.result


class _FakeManager(FakeManager):
    """The parts of Manager that TaskRunner, UiState and Manager.Task use."""

    def __init__(self, configDir, devNames=()):
        FakeManager.__init__(self, [FakeDevice(n, _StreamingDeviceTask) for n in devNames])
        self.configDir = configDir
        self.files = {}
        self.tasks = []

    def createTask(self, cmd):
        task = ManagerTask(self, cmd)
        self.tasks.append(task)
        return task

    # TaskRunner / UiState
    def listDevices(self):
        return []

    def readConfigFile(self, fileName, missingOk=True):
        return self.files.get(fileName, {})

    def writeConfigFile(self, data, fileName):
        self.files[fileName] = data

    def moduleHasQuit(self, mod):
        pass


class _RecordingTaskGui(TaskGui):
    """Dock widget that records what TaskRunner hands it."""

    def __init__(self, taskRunner, cmd=None, fail=False):
        TaskGui.__init__(self, None, taskRunner)
        self.cmd = cmd or {}
        self.fail = fail
        self.partials = []
        self.results = []

    def handlePartialResult(self, result, params):
        self.partials.append((result, params))
        if self.fail:
            raise RuntimeError("dock failure")

    def handleResult(self, result, params):
        self.results.append((result, params))

    def generateTask(self, params):
        return dict(self.cmd)


def _addDock(runner, name, gui):
    dock = Qt.QDockWidget(name)
    dock.setWidget(gui)
    runner.docks[name] = dock
    runner.currentTask.addDevice(name)
    return gui


@pytest.fixture
def runner(qtbot, tmp_path, monkeypatch):
    manager = _FakeManager(str(tmp_path), devNames=['Dev'])
    monkeypatch.setattr("acq4.Manager.Manager.single", manager, raising=False)
    # the window's Log button would otherwise create the process-wide log window, whose handler
    # stays on the root logger and keeps every later test's logged exceptions (and their frames)
    monkeypatch.setattr(
        "acq4.util.LogWindow.get_log_window", lambda: SimpleNamespace(raise_window=lambda: None)
    )
    taskDir = tmp_path / 'protocols'
    taskDir.mkdir()
    tr = TaskRunner(manager, 'TaskRunner', {'taskDir': str(taskDir)})
    yield tr
    tr.taskThread.wait(5000)
    tr.clearDocks()  # deletes the docks now, not when a later test triggers the GC
    tr.win.close()


# ---- partialUpdateReport ---------------------------------------------------------------------

def test_report_matches_documented_layout():
    specs = {'Clamp1': {
        'primary': SettleSpec(INF, 'fixed frame count'),
        'secondary': SettleSpec(0.034),
    }}
    assert partialUpdateReport(0.05, specs) == (
        "Clamp1\n"
        "  primary:   no updates until the task ends (fixed frame count)\n"
        "  secondary: 84 ms expected lag"
    )


def test_report_lists_every_device_and_lag_reasons():
    specs = {
        'Clamp1': {'primary': SettleSpec(0.0, 'causal')},
        'Camera': {'frames': SettleSpec(INF, 'waits for the exposure channel')},
    }
    assert partialUpdateReport(0.1, specs) == (
        "Clamp1\n"
        "  primary: 100 ms expected lag (causal)\n"
        "Camera\n"
        "  frames: no updates until the task ends (waits for the exposure channel)"
    )


def test_report_device_level_component_first():
    specs = {'DAQ': {'ai0': SettleSpec(0.0), '': SettleSpec(INF, 'chunk exceeds the record')}}
    assert partialUpdateReport(0.05, specs) == (
        "DAQ\n"
        "  no updates until the task ends (chunk exceeds the record)\n"
        "  ai0: 50 ms expected lag"
    )


@pytest.mark.parametrize('interval, specs', [
    (0.05, {}),
    (0.05, {'Clamp1': {'primary': SettleSpec(0.0), 'secondary': SettleSpec(0.034)}}),
    (None, {'Clamp1': {'primary': SettleSpec(INF, 'fixed frame count')}}),  # updates off
])
def test_report_nothing_to_report(interval, specs):
    assert partialUpdateReport(interval, specs) == ''


def test_report_errors_shown_even_without_spec_problems():
    specs = {'Clamp1': {'primary': SettleSpec(0.0)}}
    text = partialUpdateReport(0.05, specs, ["handler removed", "device disabled"])
    assert text == "Errors\n  handler removed\n  device disabled"
    assert partialUpdateReport(None, {}, ["x"]) == "Errors\n  x"


def test_report_errors_follow_spec_problems():
    specs = {'Clamp1': {'primary': SettleSpec(INF)}}
    assert partialUpdateReport(0.05, specs, ["boom"]) == (
        "Clamp1\n  primary: no updates until the task ends\nErrors\n  boom"
    )


# ---- TaskThread ------------------------------------------------------------------------------

def _runThread(qtbot, manager, cmd):
    thread = TaskThread(SimpleNamespace(manager=manager, _reduceMemoryUsage=False))
    rec = SimpleNamespace(
        partials=[], partialThreads=set(), specs=[], errors=[], errorThreads=[], frames=[]
    )

    def onPartial(frame):
        rec.partials.append(frame)
        rec.partialThreads.add(threading.current_thread().name)

    def onErrors(errors):
        rec.errors.append(errors)
        rec.errorThreads.append(threading.current_thread().name)

    thread.sigPartialFrame.connect(onPartial, type=Qt.Qt.DirectConnection)
    thread.sigSettleSpecs.connect(lambda interval, specs: rec.specs.append((interval, specs)))
    thread.sigPartialResultErrors.connect(onErrors, type=Qt.Qt.DirectConnection)
    thread.sigNewFrame.connect(rec.frames.append)
    thread.startTask(cmd)
    assert thread.wait(5000)
    qtbot.waitUntil(lambda: len(rec.frames) == 1, timeout=2000)
    return rec


def _cmd(protocol=None, **devCmd):
    return {'protocol': {'duration': 0.0, 'cycleTime': 0.0, 'timeout': None, **(protocol or {})}, 'Dev': devCmd}


def _sigFrame(i=0, **results):
    return {'params': {'i': i}, 'cmd': {}, 'result': {'protocol': {}, **results}}


def test_task_thread_emits_partial_frames(qtbot, tmp_path):
    manager = _FakeManager(str(tmp_path), devNames=['Dev'])
    cmd = _cmd({'updateInterval': 0.05}, nPartials=5)
    rec = _runThread(qtbot, manager, cmd)

    devTask = manager.tasks[0].tasks['Dev']
    assert 1 <= len(rec.partials) <= 5
    assert all(name.startswith(EMITTER_THREAD_PREFIX) for name in rec.partialThreads)
    counts = [frame['result']['Dev'].settlement()['ch'] for frame in rec.partials]
    assert counts == sorted(set(counts)) and counts[-1] == 5
    for frame in rec.partials:
        assert set(frame) == {'params', 'cmd', 'result'}
        assert frame['params'] == {}
        assert frame['cmd'] is cmd
        assert set(frame['result']) == {'protocol', 'Dev'}
    assert rec.specs == [(0.05, {'Dev': {'ch': SettleSpec(0.01, 'causal')}})]
    assert rec.frames[0]['result']['Dev'] is devTask.result
    assert rec.errors == []


def test_task_thread_inert_without_update_interval(qtbot, tmp_path):
    manager = _FakeManager(str(tmp_path), devNames=['Dev'])
    rec = _runThread(qtbot, manager, _cmd(nPartials=5))
    assert rec.partials == []
    assert rec.specs == [(None, {})]
    assert rec.errors == []


def test_task_thread_reports_partial_result_errors(qtbot, tmp_path, caplog):
    """The only device failing: the error goes out live, with a frame that holds only 'protocol'."""
    manager = _FakeManager(str(tmp_path), devNames=['Dev'])
    with caplog.at_level(logging.ERROR, logger='acq4'):
        rec = _runThread(qtbot, manager, _cmd({'updateInterval': 0.05}, nPartials=3, failPartial=True))
    (msg,) = [r.getMessage() for r in caplog.records]
    assert "device 'Dev'" in msg and 'partial failure' in msg
    assert rec.errors[0] == [msg] and all(errors == [msg] for errors in rec.errors)
    assert rec.errorThreads[0].startswith(EMITTER_THREAD_PREFIX)
    assert [set(frame['result']) for frame in rec.partials] == [{'protocol'}]


def test_task_thread_reports_partial_result_errors_while_the_task_runs(qtbot, tmp_path, caplog):
    manager = _FakeManager(str(tmp_path), devNames=['Dev', 'Bad'])
    cmd = _cmd({'updateInterval': 0.05}, nPartials=5)
    cmd['Bad'] = {'nPartials': 5, 'failPartial': True}
    with caplog.at_level(logging.ERROR, logger='acq4'):
        rec = _runThread(qtbot, manager, cmd)
    (msg,) = [r.getMessage() for r in caplog.records]
    assert "device 'Bad'" in msg
    assert all(errors == [msg] for errors in rec.errors)  # each time, the run's errors so far
    assert rec.errorThreads[0].startswith(EMITTER_THREAD_PREFIX)  # delivered with a partial frame
    assert rec.partials[-1]['result']['Dev'].settlement()['ch'] == 5


# ---- TaskRunner module -----------------------------------------------------------------------

def test_update_interval_is_not_shorter_than_a_repaint(runner):
    runner.ui.protoUpdateIntervalSpin.setValue(0.001)
    assert runner.ui.protoUpdateIntervalSpin.value() == pytest.approx(0.05)


def test_update_controls_and_generate_task(runner):
    ui = runner.ui
    assert not ui.protoUpdateCheck.isChecked()
    assert ui.protoUpdateIntervalSpin.value() == pytest.approx(0.05)
    assert not ui.protoUpdateIntervalSpin.isEnabled()
    assert runner.generateTask(None)['protocol']['updateInterval'] is None

    ui.protoUpdateCheck.setChecked(True)
    assert ui.protoUpdateIntervalSpin.isEnabled()
    assert runner.generateTask(None)['protocol']['updateInterval'] == pytest.approx(0.05)

    ui.protoUpdateIntervalSpin.setValue(0.2)
    assert runner.generateTask(None)['protocol']['updateInterval'] == pytest.approx(0.2)

    ui.protoUpdateCheck.setChecked(False)
    assert runner.generateTask(None)['protocol']['updateInterval'] is None


def test_task_files_round_trip_and_old_files_get_defaults(runner, tmp_path):
    ui = runner.ui
    ui.protoUpdateCheck.setChecked(True)
    ui.protoUpdateIntervalSpin.setValue(0.2)
    path = str(tmp_path / 'withKeys.cfg')
    runner.currentTask.write(path)

    oldPath = str(tmp_path / 'old.cfg')
    conf = configfile.readConfigFile(path)
    del conf['protocol']['conf']['liveUpdate']
    del conf['protocol']['conf']['liveUpdateInterval']
    configfile.writeConfigFile(conf, oldPath)

    runner.loadTask(SimpleNamespace(name=lambda: oldPath))
    assert not ui.protoUpdateCheck.isChecked()
    assert ui.protoUpdateIntervalSpin.value() == pytest.approx(0.05)
    assert not ui.protoUpdateIntervalSpin.isEnabled()
    assert runner.generateTask(None)['protocol']['updateInterval'] is None

    runner.loadTask(SimpleNamespace(name=lambda: path))
    assert ui.protoUpdateCheck.isChecked()
    assert ui.protoUpdateIntervalSpin.isEnabled()
    assert runner.generateTask(None)['protocol']['updateInterval'] == pytest.approx(0.2)

    runner.newTask()
    assert not ui.protoUpdateCheck.isChecked()
    assert ui.protoUpdateIntervalSpin.value() == pytest.approx(0.05)


def test_warning_indicator(qtbot, runner):
    btn = runner.ui.protoUpdateWarnBtn
    assert btn.text() == '!'
    assert not btn.isCheckable()
    assert btn.isHidden()

    problem = {'Clamp1': {'primary': SettleSpec(INF, 'fixed frame count'), 'secondary': SettleSpec(0.034)}}
    runner.taskSettleSpecs(0.05, problem)
    assert not btn.isHidden()
    assert btn.toolTip() == partialUpdateReport(0.05, problem)
    assert 'border: 2px solid #F00' in btn.styleSheet()

    runner.showPartialUpdateReport()
    qtbot.waitUntil(Qt.QToolTip.isVisible, timeout=2000)
    assert Qt.QToolTip.text() == btn.toolTip()
    Qt.QToolTip.hideText()

    fine = {'Clamp1': {'primary': SettleSpec(0.0)}}
    runner.taskSettleSpecs(0.05, fine)  # next task start resets
    assert btn.isHidden()

    runner.taskPartialResultErrors(["handler removed"])
    assert not btn.isHidden()
    assert btn.toolTip() == partialUpdateReport(0.05, fine, ["handler removed"])

    # errors outlive later task starts in the same sequence or loop, without duplicates
    runner.taskSettleSpecs(0.05, fine)
    runner.taskPartialResultErrors(["handler removed", "device disabled"])
    assert btn.toolTip() == partialUpdateReport(0.05, fine, ["handler removed", "device disabled"])

    runner.clearPartialResultErrors()  # the user starts a new run
    assert btn.isHidden()

    runner.taskSettleSpecs(None, {})
    assert btn.isHidden()
    assert btn.toolTip() == ''


def test_partial_result_errors_shown_are_capped(runner):
    msgs = [f"error {i}" for i in range(runner.maxPartialResultErrors + 5)]
    runner.taskSettleSpecs(0.05, {})
    runner.taskPartialResultErrors(msgs)
    shown = partialUpdateReport(0.05, {}, msgs[-runner.maxPartialResultErrors :])
    assert runner.ui.protoUpdateWarnBtn.toolTip() == shown
    runner.taskPartialResultErrors(msgs)  # a run re-sends its errors so far
    assert runner.ui.protoUpdateWarnBtn.toolTip() == shown


def test_failing_dock_is_disabled_for_the_run_and_reported(qtbot, runner, caplog):
    good = _addDock(runner, 'Dev', _RecordingTaskGui(runner))
    bad = _addDock(runner, 'Bad', _RecordingTaskGui(runner, fail=True))
    runner.taskStarted({})
    btn = runner.ui.protoUpdateWarnBtn
    msg = partialFailureMessage("the 'Bad' dock", RuntimeError('dock failure'))

    with caplog.at_level(logging.ERROR, logger='acq4'):
        runner.handlePartialFrame(_sigFrame(0, Dev=0, Bad=0))
        qtbot.waitUntil(lambda: len(bad.partials) == 1 and len(good.partials) == 1, timeout=1000)
        for i in range(1, 5):
            runner.handlePartialFrame(_sigFrame(i, Dev=i, Bad=i))
            qtbot.waitUntil(lambda: good.partials[-1][0] == i, timeout=1000)

    assert bad.partials == [(0, {'i': 0})]
    assert [r.getMessage() for r in caplog.records] == [msg]
    assert runner._partialErrors == [msg]
    assert not btn.isHidden() and msg in btn.toolTip()

    runner.taskStarted({})  # the next run re-enables the dock
    with caplog.at_level(logging.ERROR, logger='acq4'):
        runner.handlePartialFrame(_sigFrame(5, Dev=5, Bad=5))
        qtbot.waitUntil(lambda: len(bad.partials) == 2, timeout=1000)
    assert len(caplog.records) == 2 and runner._partialErrors == [msg]  # duplicates are dropped


def test_dock_gets_the_newest_of_a_burst_of_partials(qtbot, runner):
    gui = _addDock(runner, 'Dev', _RecordingTaskGui(runner))
    runner.taskStarted({})
    emitted = []
    runner.sigPartialFrame.connect(emitted.append)
    frames = [_sigFrame(i, Dev=i) for i in range(50)]
    for frame in frames:
        runner.handlePartialFrame(frame)
    assert emitted == frames  # analysis modules get every frame
    qtbot.waitUntil(lambda: len(gui.partials) > 0, timeout=1000)
    qtbot.wait(150)
    assert gui.partials == [(49, {'i': 49})]


def test_final_frame_cancels_the_pending_partial(qtbot, runner):
    gui = _addDock(runner, 'Dev', _RecordingTaskGui(runner))
    runner.taskStarted({})
    runner.handlePartialFrame(_sigFrame(0, Dev=0))
    qtbot.waitUntil(lambda: len(gui.partials) == 1, timeout=1000)
    runner.handlePartialFrame(_sigFrame(1, Dev=1))  # within the repaint interval: pending
    runner.handleFrame(_sigFrame(2, Dev='final'))
    qtbot.wait(150)
    assert gui.partials == [(0, {'i': 0})]
    assert gui.results == [('final', {'i': 2})]


def test_run_start_drops_the_last_runs_pending_partial(qtbot, runner):
    gui = _addDock(runner, 'Dev', _RecordingTaskGui(runner))
    runner.taskStarted({})
    runner.handlePartialFrame(_sigFrame(0, Dev=0))
    qtbot.waitUntil(lambda: len(gui.partials) == 1, timeout=1000)
    runner.handlePartialFrame(_sigFrame(1, Dev=1))  # pending when the run is stopped
    runner.taskStarted({})
    qtbot.wait(150)
    assert gui.partials == [(0, {'i': 0})]


def test_loading_a_task_drops_the_running_tasks_queued_partial_frames(qtbot, runner, tmp_path):
    """loadTask() during a live-updating run: frames queued before clearDocks() are dropped."""
    path = str(tmp_path / 'next.cfg')
    runner.currentTask.write(path)
    gui = _addDock(runner, 'Dev', _RecordingTaskGui(runner))
    runner.taskStarted({})
    runner.handlePartialFrame(_sigFrame(0, Dev=0))
    qtbot.waitUntil(lambda: len(gui.partials) == 1, timeout=1000)
    emitted = []
    runner.sigPartialFrame.connect(emitted.append)
    # queued to the GUI thread by the run's emitter, which the abort does not stop at once
    t = threading.Thread(target=runner.taskThread.sigPartialFrame.emit, args=(_sigFrame(1, Dev=1),))
    t.start()
    t.join()

    runner.loadTask(SimpleNamespace(name=lambda: path))  # its clearDocks() delivers the frame
    qtbot.wait(150)
    assert emitted == [] and gui.partials == [(0, {'i': 0})]

    runner.taskStarted({})  # the next run's frames are handled
    runner.handlePartialFrame(_sigFrame(2))
    assert emitted == [_sigFrame(2)]


class _PlotTaskGui(_RecordingTaskGui):
    """A live plot, and a control panel's list, which partial results do not repaint."""

    def __init__(self, taskRunner):
        _RecordingTaskGui.__init__(self, taskRunner)
        self.plot = pg.PlotWidget(self)
        self.list = Qt.QListWidget(self)
        layout = Qt.QVBoxLayout(self)
        layout.addWidget(self.plot)
        layout.addWidget(self.list)


class _NamedViewTaskGui(_RecordingTaskGui):
    """A live view that is not a pyqtgraph GraphicsView, named by the dock."""

    def __init__(self, taskRunner):
        _RecordingTaskGui.__init__(self, taskRunner)
        self.view = Qt.QLabel('live', self)
        Qt.QVBoxLayout(self).addWidget(self.view)

    def liveDisplayWidgets(self):
        return [self.view]


def _chargedSpans(qtbot, runner, monkeypatch, gui):
    """Show *gui*'s dock, hand it a partial; return the list the budget's charged spans go to."""
    _addDock(runner, 'Dev', gui)
    dock = runner.docks['Dev']
    dock.show()
    qtbot.waitExposed(dock)
    runner.taskStarted({})
    runner.handlePartialFrame(_sigFrame(0, Dev=0))
    qtbot.waitUntil(lambda: len(gui.partials) == 1, timeout=1000)
    spans = []
    monkeypatch.setattr(runner._repaintBudget, 'spent', lambda *span: spans.append(span))
    return spans


def test_repaints_of_dock_plots_are_charged_to_the_live_display_budget(qtbot, runner, monkeypatch):
    gui = _PlotTaskGui(runner)
    spans = _chargedSpans(qtbot, runner, monkeypatch, gui)
    gui.plot.viewport().repaint()
    assert len(spans) == 1
    gui.list.viewport().repaint()
    assert len(spans) == 1


def test_repaints_of_the_views_a_dock_names_are_charged(qtbot, runner, monkeypatch):
    gui = _NamedViewTaskGui(runner)
    spans = _chargedSpans(qtbot, runner, monkeypatch, gui)
    gui.view.repaint()
    assert len(spans) == 1


def test_partial_path_never_collects_garbage(runner, monkeypatch):
    calls = []
    monkeypatch.setattr(taskRunnerModule.gc, 'collect', lambda *a: calls.append(a))
    runner._reduceMemoryUsage = True
    _addDock(runner, 'Dev', _RecordingTaskGui(runner))
    runner.taskStarted({})
    frame = {'params': {}, 'cmd': {}, 'result': {'protocol': {}, 'Dev': 1}}
    for _ in range(10):
        runner.handlePartialFrame(frame)
    assert calls == []
    runner.handleFrame(frame)  # the final-frame path still does
    assert len(calls) == 1


def test_partial_frames_queued_to_gui_thread(qtbot, runner):
    gui = _addDock(runner, 'Dev', _RecordingTaskGui(runner))
    runner.taskStarted({})
    threads = []
    gui.handlePartialResult = lambda result, params: threads.append(threading.get_ident())
    emitted = []
    runner.sigPartialFrame.connect(lambda frame: emitted.append(threading.get_ident()))
    frame = {'params': {}, 'cmd': {}, 'result': {'protocol': {}, 'Dev': 1}}
    t = threading.Thread(target=lambda: [runner.taskThread.sigPartialFrame.emit(frame) for _ in range(3)])
    t.start()
    t.join()
    assert threads == [] and emitted == []
    qtbot.waitUntil(lambda: len(emitted) == 3 and len(threads) == 1, timeout=2000)
    assert set(threads + emitted) == {threading.get_ident()}


def test_run_single_end_to_end(qtbot, runner, monkeypatch):
    gui = _addDock(runner, 'Dev', _RecordingTaskGui(runner, cmd={'nPartials': 4}))

    # the first partial frame is already queued to the GUI when execute() returns
    firstPartial = threading.Event()
    emitPartialFrame = TaskThread._emitPartialFrame
    execute = ManagerTask.execute

    def emitting(self, *args):
        emitPartialFrame(self, *args)
        firstPartial.set()

    def executing(self, *args, **kwargs):
        execute(self, *args, **kwargs)
        assert firstPartial.wait(5)

    monkeypatch.setattr(TaskThread, '_emitPartialFrame', emitting)
    monkeypatch.setattr(ManagerTask, 'execute', executing)
    events = []
    runner.sigTaskStarted.connect(lambda params: events.append('started'))
    runner.sigPartialFrame.connect(
        lambda frame: events.append(frame['result']['Dev'].settlement()['ch'])
    )
    runner.ui.protoUpdateCheck.setChecked(True)
    runner.ui.protoDurationSpin.setValue(0.001)

    runner.runSingle(store=False)
    qtbot.waitUntil(lambda: len(gui.results) == 1, timeout=5000)

    final = gui.results[0][0]
    assert events[0] == 'started'  # before any of the run's partials
    assert events[-1] == 4 and len(events) >= 2
    counts = [result.settlement()['ch'] for result, _ in gui.partials]
    assert counts == sorted(set(counts)) and set(counts) <= set(events[1:])
    assert final is runner.manager.tasks[0].tasks['Dev'].result
    assert runner._updateInterval == 0.05
    assert runner._settleSpecs == {'Dev': {'ch': SettleSpec(0.01, 'causal')}}
    assert runner._partialErrors == []
    assert runner.ui.protoUpdateWarnBtn.isHidden()


# ---- AnalysisModule --------------------------------------------------------------------------

class _RecordingAnalysis(AnalysisModule):
    def __init__(self, taskRunner):
        AnalysisModule.__init__(self, taskRunner)
        self.partials = []

    def newPartialFrame(self, frame):
        self.partials.append(frame)


def test_analysis_module_default_is_noop(qtbot, runner):
    module = AnalysisModule(runner)
    qtbot.addWidget(module)
    assert module.newPartialFrame({'params': {}, 'cmd': {}, 'result': {}}) is None
    runner.sigPartialFrame.emit({'params': {}, 'cmd': {}, 'result': {}})
    module.quit()


def test_analysis_module_receives_partial_frames_until_quit(qtbot, runner):
    module = _RecordingAnalysis(runner)
    qtbot.addWidget(module)
    frame = {'params': {}, 'cmd': {}, 'result': {'protocol': {}}}
    runner.taskStarted({})
    runner.handlePartialFrame(frame)
    runner.handlePartialFrame(frame)
    assert module.partials == [frame, frame]

    module.quit()
    runner.handlePartialFrame(frame)
    assert len(module.partials) == 2
