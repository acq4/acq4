"""TaskRunner's partial-result plumbing, run against a stand-in manager and fake devices."""

import importlib
import logging
import threading
import time
from types import SimpleNamespace

import pytest

import pyqtgraph.configfile as configfile
from acq4.Manager import Task as ManagerTask
from acq4.devices.Device import DeviceTask, TaskGui
from acq4.modules.TaskRunner.TaskRunner import TaskRunner, TaskThread
from acq4.modules.TaskRunner.analysisModules.AnalysisModule import AnalysisModule
from acq4.tests.task_fakes import FakeDevice, FakeManager, Snapshot
from acq4.util import Qt
from acq4.util.repaint_throttle import MAX_REPAINT_RATE
from acq4.Manager import EMITTER_THREAD_PREFIX

taskRunnerModule = importlib.import_module("acq4.modules.TaskRunner.TaskRunner")


# ---- stand-ins -------------------------------------------------------------------------------


class _StreamingDeviceTask(DeviceTask):
    """Acquires nPartials chunks on its own thread; the task's emitter polls it for them.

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

    def partialResult(self):
        """Return a Snapshot of the chunks acquired so far, or raise if *failPartial*."""
        n = self.acquired
        if n == self.nPartials or self.failPartial:  # a failing device is asked only once
            self._collected.set()
        if self.failPartial:
            raise RuntimeError("partial failure")
        return Snapshot({'ch': n})

    def start(self):
        """Start the acquiring thread."""
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        """Reader thread body: acquire the chunks, then wait until a partial with all of them was
        collected.
        """
        parent = self.parentTask()
        for i in range(self.nPartials):
            self.acquired = i + 1
            time.sleep(0.002)
        if parent.updateInterval is not None:
            self._collected.wait(5)

    def isDone(self):
        """Return True once the acquiring thread has finished."""
        return not self._reader.is_alive()

    def stop(self, abort=False):
        """Wait for the acquiring thread to finish."""
        if self._reader is not None:
            self._reader.join(5)

    def getResult(self):
        """Return this task's result object."""
        return self.result


class _FakeManager(FakeManager):
    """The parts of Manager that TaskRunner, UiState and Manager.Task use."""

    def __init__(self, configDir, devNames=()):
        FakeManager.__init__(self, [FakeDevice(n, _StreamingDeviceTask) for n in devNames])
        self.configDir = configDir
        self.files = {}
        self.tasks = []

    def createTask(self, cmd):
        """Return a real Manager.Task for *cmd*, kept in *tasks*."""
        task = ManagerTask(self, cmd)
        self.tasks.append(task)
        return task

    # TaskRunner / UiState
    def listDevices(self):
        """Return no devices: the tests add docks by hand."""
        return []

    def readConfigFile(self, fileName, missingOk=True):
        """Return the config written to *fileName*, or {}."""
        return self.files.get(fileName, {})

    def writeConfigFile(self, data, fileName):
        """Keep *data* as *fileName*'s config, in memory."""
        self.files[fileName] = data

    def moduleHasQuit(self, mod):
        """Do nothing: no module registry."""


class _RecordingTaskGui(TaskGui):
    """Dock widget that records what TaskRunner hands it."""

    def __init__(self, taskRunner, cmd=None, fail=False):
        TaskGui.__init__(self, None, taskRunner)
        self.cmd = cmd or {}
        self.fail = fail
        self.partials = []
        self.partialTimes = []  # time.perf_counter() at each handlePartialResult()
        self.results = []

    def handlePartialResult(self, result, params):
        """Record the partial result and its time; raise if *fail*."""
        self.partials.append((result, params))
        self.partialTimes.append(time.perf_counter())
        if self.fail:
            raise RuntimeError("dock failure")

    def handleResult(self, result, params):
        """Record the final result."""
        self.results.append((result, params))

    def generateTask(self, params):
        """Return a copy of *cmd* as this device's command."""
        return dict(self.cmd)


def _addDock(runner, name, gui):
    """Add *gui* to *runner* as device *name*'s dock and to the current task; return *gui*."""
    dock = Qt.QDockWidget(name)
    dock.setWidget(gui)
    runner.docks[name] = dock
    runner.currentTask.addDevice(name)
    return gui


@pytest.fixture
def runner(qtbot, tmp_path, monkeypatch):
    """A TaskRunner over a _FakeManager with one streaming device, 'Dev'."""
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


# ---- TaskThread ------------------------------------------------------------------------------


def _runThread(qtbot, manager, cmd):
    """Run *cmd* on a TaskThread over *manager*; return what it emitted: partial frames, their
    threads, and frames.
    """
    thread = TaskThread(SimpleNamespace(manager=manager, _reduceMemoryUsage=False))
    rec = SimpleNamespace(partials=[], partialThreads=set(), frames=[])

    def onPartial(frame):
        """Record the partial frame and the thread it was emitted on."""
        rec.partials.append(frame)
        rec.partialThreads.add(threading.current_thread().name)

    thread.sigPartialFrame.connect(onPartial, type=Qt.Qt.DirectConnection)
    thread.sigNewFrame.connect(rec.frames.append)
    thread.startTask(cmd)
    assert thread.wait(5000)
    qtbot.waitUntil(lambda: len(rec.frames) == 1, timeout=2000)
    return rec


def _cmd(protocol=None, **devCmd):
    """Return a task command for 'Dev' with *devCmd*; *protocol* updates its protocol defaults."""
    return {
        'protocol': {'duration': 0.0, 'cycleTime': 0.0, 'timeout': None, **(protocol or {})},
        'Dev': devCmd,
    }


def _sigFrame(i=0, changed=None, **results):
    """A partial frame with *results*; *changed* (default: every device in it) names those that
    changed.
    """
    changed = frozenset(results if changed is None else changed)
    return {
        'params': {'i': i},
        'cmd': {},
        'result': {'protocol': {}, **results},
        'changed': changed,
    }


def test_task_thread_emits_partial_frames(qtbot, tmp_path):
    manager = _FakeManager(str(tmp_path), devNames=['Dev'])
    cmd = _cmd({'updateInterval': 0.05}, nPartials=5)
    rec = _runThread(qtbot, manager, cmd)

    devTask = manager.tasks[0].tasks['Dev']
    assert 1 <= len(rec.partials) <= 5
    assert all(name.startswith(EMITTER_THREAD_PREFIX) for name in rec.partialThreads)
    counts = [frame['result']['Dev'].settlement.counts['ch'] for frame in rec.partials]
    assert counts == sorted(set(counts)) and counts[-1] == 5
    for frame in rec.partials:
        assert set(frame) == {'params', 'cmd', 'result', 'changed'}
        assert frame['params'] == {}
        assert frame['cmd'] is cmd
        assert set(frame['result']) == {'protocol', 'Dev'}
        assert frame['changed'] == {'Dev'}
    assert rec.frames[0]['result']['Dev'] is devTask.result


def test_task_thread_inert_without_update_interval(qtbot, tmp_path):
    manager = _FakeManager(str(tmp_path), devNames=['Dev'])
    rec = _runThread(qtbot, manager, _cmd(nPartials=5))
    assert rec.partials == []


def test_task_thread_partial_failure_is_logged_and_the_final_frame_arrives(qtbot, tmp_path, caplog):
    manager = _FakeManager(str(tmp_path), devNames=['Dev'])
    with caplog.at_level(logging.ERROR, logger='acq4'):
        rec = _runThread(
            qtbot, manager, _cmd({'updateInterval': 0.05}, nPartials=3, failPartial=True)
        )
    (record,) = caplog.records
    assert record.getMessage().endswith(": partial results stopped for this run")
    assert str(record.exc_info[1]) == "partial failure"
    assert rec.partials == []
    assert rec.frames[0]['result']['Dev'] is manager.tasks[0].tasks['Dev'].result


# ---- TaskRunner module -----------------------------------------------------------------------


def test_update_interval_is_not_shorter_than_a_repaint(runner):
    runner.ui.protoUpdateIntervalSpin.setValue(0.001)
    assert runner.ui.protoUpdateIntervalSpin.value() == pytest.approx(0.05)


@pytest.mark.parametrize(
    'liveUpdate, interval, warned',
    [(True, 0.5, True), (True, 1.0, True), (True, 0.05, False), (False, 1.0, False)],
)
def test_a_slow_update_interval_is_warned_once_per_start_click(
    runner, monkeypatch, caplog, liveUpdate, interval, warned
):
    monkeypatch.setattr(runner, 'runSingle', lambda store=True, storeDirHandle=None: None)
    monkeypatch.setattr(runner, 'runSequence', lambda store=True, storeDirHandle=None: None)
    runner.ui.protoDurationSpin.setValue(0.5)
    runner.ui.protoUpdateCheck.setChecked(liveUpdate)
    runner.ui.protoUpdateIntervalSpin.setValue(interval)
    message = (
        f"The live update interval ({interval:g} s) is not shorter than the task (0.5 s);"
        " partial results may not arrive before it ends."
    )
    with caplog.at_level(logging.WARNING, logger='acq4'):
        for click in (
            runner.runSingleClicked,
            runner.testSingleClicked,
            runner.runSequenceClicked,
            runner.testSequenceClicked,
        ):
            caplog.clear()
            click()
            assert [r.getMessage() for r in caplog.records] == ([message] if warned else [])
        caplog.clear()
        runner.loopEnabled = True
        runner.loop()  # a loop's later runs are not warned about again
        runner.loopEnabled = False
        assert caplog.records == []


def test_update_controls_and_generate_task(runner):
    ui = runner.ui
    assert not ui.protoUpdateCheck.isChecked()
    assert ui.protoUpdateIntervalSpin.value() == pytest.approx(0.05)
    assert not ui.protoUpdateIntervalSpin.isEnabled()
    assert runner.generateTask(None)['protocol']['updateInterval'] is None

    ui.protoUpdateCheck.setChecked(True)
    assert ui.protoUpdateIntervalSpin.isEnabled()
    protocol = runner.generateTask(None)['protocol']
    assert protocol['updateInterval'] == pytest.approx(0.05)
    assert 'liveUpdate' not in protocol and 'liveUpdateInterval' not in protocol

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


def test_failing_dock_is_logged_and_disabled_for_the_run(qtbot, runner, caplog):
    good = _addDock(runner, 'Dev', _RecordingTaskGui(runner))
    bad = _addDock(runner, 'Bad', _RecordingTaskGui(runner, fail=True))
    runner.taskStarted({})
    msg = "Error while handling partial result from device 'Bad'; no more this run"

    with caplog.at_level(logging.ERROR, logger='acq4'):
        runner.handlePartialFrame(_sigFrame(0, Dev=0, Bad=0))
        qtbot.waitUntil(lambda: len(bad.partials) == 1 and len(good.partials) == 1, timeout=1000)
        for i in range(1, 5):
            runner.handlePartialFrame(_sigFrame(i, Dev=i, Bad=i))
            qtbot.waitUntil(lambda: good.partials[-1][0] == i, timeout=1000)

    assert bad.partials == [(0, {'i': 0})]
    assert [r.getMessage() for r in caplog.records] == [msg]
    assert str(caplog.records[0].exc_info[1]) == "dock failure"

    runner.taskStarted({})  # the next run re-enables the dock
    with caplog.at_level(logging.ERROR, logger='acq4'):
        runner.handlePartialFrame(_sigFrame(5, Dev=5, Bad=5))
        qtbot.waitUntil(lambda: len(bad.partials) == 2, timeout=1000)
    assert [r.getMessage() for r in caplog.records] == [msg, msg]


def test_only_the_docks_of_changed_devices_are_repainted(qtbot, runner):
    a = _addDock(runner, 'A', _RecordingTaskGui(runner))
    b = _addDock(runner, 'B', _RecordingTaskGui(runner))
    runner.taskStarted({})
    runner.handlePartialFrame(_sigFrame(0, changed={'A'}, A=0, B=0))
    qtbot.waitUntil(lambda: len(a.partials) == 1, timeout=1000)
    runner.handlePartialFrame(_sigFrame(1, changed={'B'}, A=0, B=1))
    qtbot.waitUntil(lambda: len(b.partials) == 1, timeout=1000)
    qtbot.wait(150)
    assert a.partials == [(0, {'i': 0})]
    assert b.partials == [(1, {'i': 1})]


def test_docks_share_one_repaint_rate(qtbot, runner):
    """Docks with new partials are repainted together, at most MAX_REPAINT_RATE times per second in
    all.
    """
    a = _addDock(runner, 'A', _RecordingTaskGui(runner))
    b = _addDock(runner, 'B', _RecordingTaskGui(runner))
    runner.taskStarted({})
    runner.handlePartialFrame(_sigFrame(0, changed={'A'}, A=0, B=0))
    qtbot.waitUntil(lambda: len(a.partials) == 1, timeout=1000)
    runner.handlePartialFrame(_sigFrame(1, changed={'B'}, A=0, B=1))
    runner.handlePartialFrame(_sigFrame(2, changed={'A'}, A=2, B=1))
    qtbot.waitUntil(lambda: len(a.partials) == 2 and len(b.partials) == 1, timeout=1000)
    assert a.partials[1] == (2, {'i': 2}) and b.partials == [(1, {'i': 2})]  # the newest frame's
    interval = 1 / MAX_REPAINT_RATE
    assert abs(a.partialTimes[1] - b.partialTimes[0]) < interval / 2  # one repaint for both
    assert (
        b.partialTimes[0] - a.partialTimes[0] >= interval * 0.9
    )  # not sooner than the rate allows


def test_docks_and_analysis_modules_get_the_newest_of_a_burst_of_partials(qtbot, runner):
    gui = _addDock(runner, 'Dev', _RecordingTaskGui(runner))
    runner.taskStarted({})
    emitted = []
    runner.sigPartialFrame.connect(emitted.append)
    frames = [
        _sigFrame(i, changed={'Dev'} if i % 2 else {'Other'}, Dev=i, Other=i) for i in range(50)
    ]
    for frame in frames:
        runner.handlePartialFrame(frame)
    assert emitted == []  # never synchronous
    qtbot.waitUntil(lambda: len(gui.partials) > 0, timeout=1000)
    qtbot.wait(150)
    assert gui.partials == [(49, {'i': 49})]
    # the newest frame, naming every device that changed in the frames it replaced
    assert emitted == [dict(frames[-1], changed=frozenset({'Dev', 'Other'}))]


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
    qtbot.waitUntil(lambda: emitted == [_sigFrame(2)], timeout=1000)


def test_partial_path_never_collects_garbage(runner, monkeypatch):
    calls = []
    monkeypatch.setattr(taskRunnerModule.gc, 'collect', lambda *a: calls.append(a))
    runner._reduceMemoryUsage = True
    _addDock(runner, 'Dev', _RecordingTaskGui(runner))
    runner.taskStarted({})
    frame = _sigFrame(Dev=1)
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
    frame = _sigFrame(Dev=1)
    t = threading.Thread(
        target=lambda: [runner.taskThread.sigPartialFrame.emit(frame) for _ in range(3)]
    )
    t.start()
    t.join()
    assert threads == [] and emitted == []
    qtbot.waitUntil(lambda: len(emitted) == 1 and len(threads) == 1, timeout=2000)
    assert set(threads + emitted) == {threading.get_ident()}


def test_run_single_end_to_end(qtbot, runner, monkeypatch):
    gui = _addDock(runner, 'Dev', _RecordingTaskGui(runner, cmd={'nPartials': 4}))

    # the first partial frame is already queued to the GUI when execute() returns
    firstPartial = threading.Event()
    emitPartialFrame = TaskThread._emitPartialFrame
    execute = ManagerTask.execute

    def emitting(self, *args):
        """Emit the partial frame as TaskThread does, then signal that the first one was emitted."""
        emitPartialFrame(self, *args)
        firstPartial.set()

    def executing(self, *args, **kwargs):
        """Execute as Manager.Task does, then return only once a partial frame was emitted."""
        execute(self, *args, **kwargs)
        assert firstPartial.wait(5)

    monkeypatch.setattr(TaskThread, '_emitPartialFrame', emitting)
    monkeypatch.setattr(ManagerTask, 'execute', executing)
    events = []
    runner.sigTaskStarted.connect(lambda params: events.append('started'))
    runner.sigPartialFrame.connect(
        lambda frame: events.append(frame['result']['Dev'].settlement.counts['ch'])
    )
    runner.ui.protoUpdateCheck.setChecked(True)
    runner.ui.protoDurationSpin.setValue(0.001)

    runner.runSingle(store=False)
    qtbot.waitUntil(lambda: len(gui.results) == 1, timeout=5000)

    final = gui.results[0][0]
    assert events[0] == 'started'  # before any of the run's partials
    assert len(events) >= 2
    counts = [result.settlement.counts['ch'] for result, _ in gui.partials]
    assert counts == sorted(set(counts)) and counts == events[1:]
    assert final is runner.manager.tasks[0].tasks['Dev'].result


# ---- AnalysisModule --------------------------------------------------------------------------


class _RecordingAnalysis(AnalysisModule):
    """An analysis module that records the partial frames it gets."""

    def __init__(self, taskRunner):
        AnalysisModule.__init__(self, taskRunner)
        self.partials = []

    def newPartialFrame(self, frame):
        """Record the frame."""
        self.partials.append(frame)


def test_analysis_module_default_is_noop(qtbot, runner):
    module = AnalysisModule(runner)
    qtbot.addWidget(module)
    assert module.newPartialFrame(_sigFrame()) is None
    runner.sigPartialFrame.emit(_sigFrame())
    module.quit()


def test_analysis_module_receives_partial_frames_until_quit(qtbot, runner):
    module = _RecordingAnalysis(runner)
    qtbot.addWidget(module)
    frame = _sigFrame()
    runner.taskStarted({})
    runner.handlePartialFrame(frame)
    qtbot.waitUntil(lambda: module.partials == [frame], timeout=1000)

    module.quit()
    runner.handlePartialFrame(frame)
    qtbot.wait(150)
    assert module.partials == [frame]
