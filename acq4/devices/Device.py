from __future__ import annotations

import os
import sys
import threading
import traceback
from contextlib import contextmanager
from types import FrameType
from typing import Optional

import acq4
from acq4.Interfaces import InterfaceMixin
from acq4.logging_config import get_logger
from acq4.util import Qt
from acq4.util.Mutex import Mutex
from acq4.util.optional_weakref import Weakref


class Device(InterfaceMixin, Qt.QObject):  # QObject calls super, which is disastrous if not last in the MRO
    """Abstract class defining the standard interface for Device subclasses."""

    # used to ensure devices are shut down in the correct order
    _deviceCreationOrder = []

    def __init__(self, deviceManager: acq4.Manager.Manager, config: dict, name: str):
        Qt.QObject.__init__(self)

        self.logger = get_logger(f'acq4.device.{type(self).__module__}.{name}')

        # task reservation lock -- this is a recursive lock to allow a task to run its own subtasks
        # (for example, setting a holding value before exiting a task).
        # However, under some circumstances we might try to run two concurrent tasks from the same
        # thread (eg, due to calling processEvents() while waiting for the task to complete). We
        # don't have a good solution for this problem at present..
        self._lock_ = Mutex(Qt.QMutex.Recursive)

        # stack of (reserver_name, caller_frame) entries — one per recursive acquisition
        self._lock_stack_: list[tuple[str, FrameType]] = []

        self.dm = deviceManager
        self.dm.declareInterface(name, ['device'], self)
        self.config = config
        Device._deviceCreationOrder.append(Weakref(self))
        self._name = name

    def name(self):
        """Return the string name of this device.
        """
        return self._name

    def createTask(self, cmd: dict, task: acq4.Manager.Task) -> DeviceTask:
        # Read configuration, configure tasks
        # Return a handle unique to this task
        # See TaskGUI.listSequences and TaskGUI.generateTask for more info on usage.
        pass
    
    def quit(self):
        pass
    
    def deviceInterface(self, win):
        """Return a widget with a UI to put in the device rack"""
        return None
        
    def taskInterface(self, task):
        """Return a widget with a UI to put in the task rack"""
        return TaskGui(self, task)

    def configPath(self):
        """Return the path used for storing configuration data for this device.

        This path should resolve to `acq4/config/devices/DeviceName_config`.
        """
        return os.path.join('devices', f'{self.name()}_config')

    def configFileName(self, filename):
        """Return the full path to a config file for this device.
        """
        filename = os.path.join(self.configPath(), filename)
        return self.dm.configFileName(filename)

    def readConfigFile(self, filename):
        """Read a config file from this device's configuration directory.
        """
        fileName = os.path.join(self.configPath(), filename)
        return self.dm.readConfigFile(fileName)

    def writeConfigFile(self, data, filename):
        """Write data to a config file in this device's configuration directory.
        """
        fileName = os.path.join(self.configPath(), filename)
        return self.dm.writeConfigFile(data, fileName)

    def appendConfigFile(self, data, filename):
        """Append data to a config file in this device's configuration directory.
        """
        fileName = os.path.join(self.configPath(), filename)
        return self.dm.appendConfigFile(data, fileName)

    @contextmanager
    def reserved(self, reserver: str):
        self.reserve(reserver=reserver)
        try:
            yield
        finally:
            self.release()

    def reserve(self, block=True, timeout=20, reserver : str|None=None, check_other_locks=True):
        """Reserve this device globally.

        This lock allows subsystems to request exclusive access to the device. If
        mutiple devices need to be locked simultaneously, then it is strongly
        recommended to use Manager.reserveDevices() instead in order to avoid deadlocks.
        """
        if reserver is None:
            raise ValueError("Must provide a reserver name when reserving a device")

        devices_held_by_this_thread = get_devices_held_by_thread()
        if check_other_locks:
            # Check for potential deadlocks and print warnings if we might be causing one.
            if len(devices_held_by_this_thread) > 0 and self.name() not in devices_held_by_this_thread:
                self.logger.warning(
                    f"Thread {threading.current_thread().name} is reserving device {self.name()} "
                    f"while already holding locks for {list(devices_held_by_this_thread.keys())}. "
                    f"This may lead to deadlocks. "
                )

        if block:
            l = self._lock_.tryLock(int(timeout*1000))
            if not l:
                holder, stack = self.lockHolder()
                exc = TimeoutError(
                    f"Timed out waiting for device lock for {self.name()}\n  Locked by: {holder}\n")
                exc.add_note(f"Traceback where lock is currently held:\n{stack}")
                raise exc
        else:
            l = self._lock_.tryLock()
            if not l:
                return False

        self._lock_stack_.append((reserver, sys._getframe(1)))
        devices_held_by_this_thread.setdefault(self.name(), 0)
        devices_held_by_this_thread[self.name()] += 1
        # print("Device %s lock ok" % self.name())
        return True

    def release(self):
        try:
            self._lock_.unlock()
            self._lock_stack_.pop()
            devices_held_by_this_thread = get_devices_held_by_thread()
            devices_held_by_this_thread[self.name()] -= 1
            if devices_held_by_this_thread[self.name()] == 0:
                del devices_held_by_this_thread[self.name()]
        except:
            self.logger.exception(f"Failed to release device lock for {self.name()}")

    def lockHolder(self) -> tuple[str, str]:
        """Return (reserver name, formatted stack) for the most recent holder of this device's lock.

        The stack is formatted from the holder's live frame, so it shows where that code is now
        rather than where it was when the lock was taken.
        """
        if not self._lock_stack_:
            return "unknown", "(unknown)"
        reserver, frame = self._lock_stack_[-1]
        return reserver, ''.join(traceback.format_stack(frame))

    def getTriggerChannels(self, daq: str) -> dict:
        """Return the name of the channel(s) on *daq* can be used to synchronize between this device and a DAQ.

        Parameters
        ----------
        daq : str
            The name of the DAQ device to be synchronized with.
        Returns
        -------
        channels : dict
            Dictionary containing keys "input" (the name of a digital input on the DAQ that we can use to trigger the
            DAQ) and "output" (the name of a digital output that can be used to trigger this device). Either value may
            be None.
        """
        return {'input': None, 'output': None}

    def __repr__(self):
        return f'<{self.__class__.__name__} "{self.name()}">'


class DeviceTask(object):
    """
    DeviceTask handles all behavior of a single device during 
    execution of a task, including configuring the device based on the 
    contents of its command, starting the device, and collecting results.    

    DeviceTask instances are usually created by calling Device.createTask().

    The typical lifecycle of a DeviceTask is as follows:
        1. DeviceTask is created by Device.createTask().
        2. Controller calls getConfigOrder() and getPrepTimeEstimate() on all DeviceTasks to
           determine configuration order.
        3. Controller calls configure() on each DeviceTask in an order that satisfies the
           dependencies declared by getConfigOrder().
        4. Controller calls getStartOrder() on all DeviceTasks to determine start order.
        5. Controller calls start() on each DeviceTask in an order that satisfies the dependencies
           declared by getStartOrder().
           While the task runs, if its protocol has an updateInterval, the controller may call
           partialResult() on each DeviceTask, on another thread, possibly while isDone() runs
           (see partialResult()).
        6. If requested, controller calls abort() (which calls stop()) on each DeviceTask; or,
           for Manager.Task.stopEarly() (only if every DeviceTask has supportsEarlyStop), calls
           stopEarly() on each started DeviceTask, then goes on to 8.
        7. Controller periodically calls isDone() on each DeviceTask until all return True.
        8. Controller calls stop() on each DeviceTask.
        9. Controller calls getResult() and optionally storeResult() on each DeviceTask to collect
           and store results.
        10. Controller deletes DeviceTask instances.
    """

    # True if getResult() stays valid when the task is cut short by Manager.Task.stopEarly()
    supportsEarlyStop = False

    def stopEarly(self):
        """Stop acquisition now for Manager.Task.stopEarly(), before any device's stop().

        Only tasks that own acquisition timing override this; they return {'numPtsAcquired': n,
        'stopTime': t} when the run was truncated, or None when it had already finished. t is
        when the device stopped generating its stimulus (ptime seconds); the Manager publishes
        the earliest one as result['protocol']['stopTime'].
        """
        return None

    def __init__(self, dev, cmd, parentTask):
        """
        Initialization is provided 3 arguments: *dev* is the Device for which
        this DeviceTask is responsible for controlling. *cmd* is the command
        structure which describes the requested behavior of the device during 
        execution of the task. *parentTask* is the Manager-created Task object
        which coordinates action between multiple DeviceTasks that will be 
        operating synchronously.
        """
        self.dev = dev
        self.__parentTask = Weakref(parentTask)
        
    def parentTask(self):
        return self.__parentTask()
    
    def getConfigOrder(self):
        """
        This method is called by the parent task before configuration and allows 
        the DeviceTask to declare any configuration dependencies. Must return
        two lists that contain the devices (or names of devices) that
        must be configured before / after this device.
        
        By default, this method returns empty lists. The final configuration
        order is determined by topologically sorting all of the declared
        dependencies, with a weighting based on the expected preparation time
        for each device (see getPrepTimeEstimate).
        
        """
        return [], []

    def getPrepTimeEstimate(self):
        """
        Return an estimate of the amount of time this device will require 
        between returning from its configure() method and returning from its
        start() method. 
        
        This method is called by the parent task before configuration as a means
        of allowing devices with a known, long preparation time to be 
        configured as early as possible (while still satisfying the dependencies
        declared by getConfigureOrder). This allows the parent task to optimize
        the order in which devices are configured for minimum latency to start.
        
        By default, this method returns 0.
        """
        return 0
        
    def configure(self):
        """
        This method prepares the device to begin protocol execution by 
        uploading waveform data, arming triggers, and setting any device
        parameters needed.
        
        The parent Task will call this method on each DeviceTask in an order
        determined by the configuration dependencies declared in 
        DeviceTask.__init__. 
        
        This method is responsible for indicating to the parent Task any 
        start-order dependencies. For example:
        
            # 'device' must be started before self
            parentTask.addStartDependency(self, 'device')
        """
        pass

    def getStartOrder(self):
        """
        This method is called by the parent task before starting any devices.
        It allows the DeviceTask to declare any starting dependencies. Must 
        return two lists that contain the devices (or names of devices) that
        must be started before / after this device.
        
        By default, this method returns empty lists. The final start
        order is determined by topologically sorting all of the declared
        dependencies.
        """
        return [], []

    def start(self):
        """
        This method instructs the device to begin execution of the task.
        In many cases, this method will do nothing because the device has
        already been configured to start on an external trigger signal.         
        """
        pass
    
    def isDone(self):
        """
        Return true if this DeviceTask has completed.
        
        The default implementation returns True.
        """
        return True
    
    def stop(self, abort=False):
        """
        Stop this DeviceTask. If abort is True, then the task should stop as
        soon as possible. 
        
        The default implementation does nothing.
        """
        pass
    
    def getResult(self):
        """
        Return any data acquired by the device during the most recent task.
        """
        return None

    def partialResult(self):
        """Return the settled part of this task's result so far, or None (the default) if there is none.

        Once it has returned a result, it returns one at every later call of the run.

        Called one at a time on a non-GUI thread, only after every device task of the parent task
        was started and never once the parent task begins stopping them, so never during
        configure() or getResult(). It may run at the same time as isDone(), which the thread
        watching the task calls, so state shared with isDone() must be safe to use from both
        threads. It is called whenever the parent task polls for partial
        results (every updateInterval), whether or not this device acquired anything, so its cost
        in sample data must be no more than handling the samples settled since the previous call;
        copying a list of per-item references, such as a camera's frames, is fine. An exception
        is logged and ends partial results for the rest of the run (see
        Manager.Task.addPartialResultHandler).

        Returns
        -------
        object or None
            An object shaped like getResult()'s, plus a ``settlement`` attribute (an
            acq4.util.partial_results.Settlement) saying how much of it is settled. The returned
            object itself must carry it: slices, views and copies of it (e.g. a MetaArray's) do
            not. Its settled values never change and may be read from any thread at any time, and
            callers may keep it; values past them are undefined. Callers must not change it; its
            array data should be read-only views. It may share memory with later partial results
            and with the final result.
        """
        return None

    def storeResult(self, dirHandle):
        """
        Store the most recent set of results inside the specified dirHandle. 
        Although each device may determine the best data structure and formats
        to write, a few conventions are recommended: 
        
        * Create either a single file or a single directory inside dirHandle,
          and name it beginning with the name of this device in order to avoid
          name collisions with other devices.
        * If a directory is created, any file structure may be placed inside it.
        * When appropriate, store data using MetaArray.
        * To store very small amounts of data, it is acceptable to simply call
          `dirHandle.setInfo(...)`. As in the case of files, only a single key
          should be added to the directory meta-info, and it should begin with
          the name of the device.
        """
        result = self.getResult()
        if result is None:
            return
        elif isinstance(result, dict):
            for k in result:
                dirHandle.writeFile(result, self.dev.name()+'_'+str(k))
        else:
            dirHandle.writeFile(result, self.dev.name())
    
    def abort(self):
        self.stop(abort=True)


class TaskGui(Qt.QWidget):
    
    sigSequenceChanged = Qt.Signal(object)
    
    def __init__(self, dev, taskRunner):
        Qt.QWidget.__init__(self)
        self.dev = dev
        self.taskRunner = taskRunner
        self._PGConnected = False
        self.enable()
        
    def enable(self):
        if not self._PGConnected:
            self.taskRunner.sigTaskSequenceStarted.connect(self.taskSequenceStarted) ## called at the beginning of a task/sequence
            self.taskRunner.sigTaskStarted.connect(self.taskStarted)## called at the beginning of all task runs
            self.taskRunner.sigTaskFinished.connect(self.taskFinished) ## called at the end of a task/sequence
            self._PGConnected = True
        
    def disable(self):
        if self._PGConnected:
            try:
                self.taskRunner.sigTaskSequenceStarted.disconnect(self.taskSequenceStarted)
            except TypeError:
                pass
            try:
                self.taskRunner.sigTaskStarted.disconnect(self.taskStarted)
            except TypeError:
                pass
            try:
                self.taskRunner.sigTaskFinished.disconnect(self.taskFinished)
            except TypeError:
                pass
            self._PGConnected = False
        
    def prepareTaskStart(self):
        """Called once before the start of each task or task sequence. Allows the device to execute any one-time preparations it needs."""
        pass
        
    def saveState(self):
        """Return a dictionary representing the current state of the widget."""
        return {}
        
    def restoreState(self, state):
        """Restore the state of the widget from a dictionary previously generated using saveState"""
        pass

    def sequenceRenames(self):
        """Return {saved name: current name} for the listSequence() parameters the last restoreState() renamed.

        TaskRunner calls this after restoreState() to carry a saved task's sequence parameter selection over
        to the current names.
        """
        return {}
        
    def describe(self, params=None):
        """Return a nested-dict structure that describes what the device will do during a task.
        This data will be stored along with results from a task run."""
        return self.saveState()  ## lazy; implement something nicer for your devices!
        
    def listSequence(self):
        """
        Return an OrderedDict of sequence parameter names and values {name: list_of_values}. See generateTask for more
        details on usage.
        """
        return {}
        
    def generateTask(self, params: Optional[dict] = None) -> dict:
        """
        This method should convert params' index-values back into task-values, along with any default work non-sequenced
        tasks need. WARNING! Long sequences will not automatically lock the UI or preserve the state of your parameter
        sequences. The example code below will break if a user messes with anything while the task sequence is running.

        :param params:
            This dictionary will have the same top-level shape as the return value of listSequence, but instead of a
            list, its values will be the indexes of the values currently being run. E.g.::

                listSequence() -> {'a': [10, 100, 1000], 'b': [20, 40]}
                generateTask({'a': 0, 'b': 0})
                generateTask({'a': 1, 'b': 0})
                ...

        :return:
            Valid command structure for your devices' task.
        """
        if params is None:
            params = {}
        paramSpace = self.listSequence()  # WARNING! This is not reliable!
        params = {k: paramSpace[k][v] for k, v in params.items()}
        return params
        
    def handleResult(self, result, params):
        """Display (or otherwise handle) the results of the task generated by this device.
        Does NOT handle file storage; this is handled by the device itself."""
        pass

    def handlePartialResult(self, result, params):
        """Display a partial result while the task runs. Default: no-op.

        Called on the GUI thread; taskStarted() for the run is called first. A run may end without
        handleResult(), e.g. when it is stopped, so reset per-run display state in taskStarted().

        Parameters
        ----------
        result : object
            This device's partialResult() (see DeviceTask.partialResult): only its settled part
            (see its ``settlement``) may be read.
        params : dict
            The run's sequence parameters, as passed to handleResult().
        """
        pass

    def taskSequenceStarted(self):
        """Automatically invoked before a task or sequence is started.
        Note: this signal is emitted AFTER generateTask() has been run for all devices,
        and before the task is started.
        """
        pass

    def taskStarted(self, params):
        """Automatically invoked before a single task task is started, including each task within a sequence."""
        pass
        
    def taskFinished(self):
        """Automatically invoked after a task or sequence has finished"""
        pass

    def quit(self):
        self.disable()


# Thread-local storage for {device_name: lock_count} per thread.
# Used to track which devices are currently held by each thread, for deadlock warning purposes.
_thread_local = threading.local()

def get_devices_held_by_thread() -> dict:
    """Return the current thread's {device_name: lock_count} dict."""
    if not hasattr(_thread_local, 'device_locks'):
        _thread_local.device_locks = {}
    return _thread_local.device_locks


class DeviceLocker(object):
    def __init__(self, manager, devices, timeout=10.0, reserver: str = None):
        if reserver is None:
            raise ValueError("reserver name is required when reserving devices")
        if not isinstance(devices, (list, tuple)):
            raise TypeError("devices must be a list or tuple of device names or Device instances")

        devices = [manager.getDevice(d) if isinstance(d, str) else d for d in devices]
        # make sure we lock devices in a predictable order; this is what prevents deadlocks
        self.devices = sorted(devices, key=lambda d: d.name())
        self.locked = []
        self.timeout = timeout
        self.reserver = reserver
        self.lockErr = None

    def tryLock(self, timeout=None):
        # if devices are already reserved in this thread, then print a warning
        # if we are trying to reserve new devices that are not already reserved
        thread_locks = frozenset(get_devices_held_by_thread().keys())
        if len(thread_locks) > 0:
            devs_not_already_held = set(dev.name() for dev in self.devices) - thread_locks
            if len(devs_not_already_held) > 0:
                logger = get_logger(f'acq4.devices.Device.DeviceLocker')
                logger.warning(
                    f"Thread {threading.current_thread().name} is reserving device {list(devs_not_already_held)} "
                    f"while already holding locks for {list(thread_locks)}. This may lead to deadlocks. ",
                    stack_info=True,
                )

        # Try locking all devices in order
        try:
            for device in self.devices:
                if timeout is None:
                    reserved = device.reserve(block=False, reserver=self.reserver, check_other_locks=False)
                    if not reserved:
                        self.lockErr = f"Device {device.name()} is already reserved"
                        self.unlock()
                        return False
                else:
                    # will raise TimeoutError if lock fails
                    device.reserve(block=True, timeout=timeout, reserver=self.reserver, check_other_locks=False)
                self.locked.append(device)
            return True
        except Exception:
            self.unlock()
            raise

    def lock(self):
        locked = self.tryLock(timeout=self.timeout)
        if not locked:
            self.unlock()
            raise RuntimeError("Failed to lock devices: %s" % self.lockErr)

    def unlock(self):
        for device in self.locked:
            try:
                device.release()
            except:
                pass
        self.locked = []

    def __enter__(self):
        self.lock()
        return self

    def __exit__(self, *args):
        self.unlock()
