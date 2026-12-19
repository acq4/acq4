import argparse
import atexit
import contextlib
import gc
import getpass
import importlib
import os
import socket
import sys
import threading
import time
import weakref
from collections import OrderedDict

import pyqtgraph as pg
from MetaArray import MetaArray
from pyqtgraph import configfile
from pyqtgraph.debug import Profiler
from pyqtgraph.util.mutex import Mutex
from . import __version__
from . import modules
from .Interfaces import InterfaceDirectory
from .devices import getDeviceClass
from .devices.Device import Device, DeviceTask, DeviceLocker, get_devices_held_by_thread
from .logging_config import get_logger, set_log_file
from .panic import GlobalHalt, GlobalPanicHotkey
from .util import DataManager, ptime, Qt
from .util import reload
from .util.DataManager import DirHandle
from .util.HelpfulException import HelpfulException
from .util.LogWindow import get_log_window, get_error_dialog
from .util.PanicDialog import PanicDialogController
from .util.task import ManualQtFriendlyTask, asynch, synch, Event

logger = get_logger()


def __reload__(old):
    Manager.CREATED = old['Manager'].CREATED
    Manager.single = old['Manager'].single


class Manager(Qt.QObject):
    """Manager class is responsible for:
      - Loading/configuring device modules and storing their handles
      - Managing the device rack GUI
      - Creating acquisition task handles
      - Loading gui modules and storing their handles
      - Creating and managing DirectoryHandle objects
      - Providing unified timestamps
      - Making sure all devices/modules are properly shut down at the end of the program"""

    sigConfigChanged = Qt.Signal()
    sigModulesChanged = Qt.Signal()
    sigModuleHasQuit = Qt.Signal(object)  ## (module name)
    sigCurrentDirChanged = Qt.Signal(object, object, object)  # (file, change, args)
    sigBaseDirChanged = Qt.Signal()
    sigLogDirChanged = Qt.Signal(object)  # dir
    sigTaskCreated = Qt.Signal(object, object)  ## for debugger module

    CREATED = False
    single = None

    @classmethod
    def makeArgParser(cls):
        parser = argparse.ArgumentParser(description="CQ4 control script")
        parser.add_argument("--config", "-c", help="Configuration file to load", default=cls._getConfigFile())
        parser.add_argument("--config-name", "-a", help="Named configuration to load", action="append")
        parser.add_argument("--module", "-m", help="Module name to load", action="append")
        parser.add_argument("--base-dir", "-b", help="Base directory to use")
        parser.add_argument("--storage-dir", "-s", help="Storage directory to use")
        parser.add_argument("--disable", "-d", help="Disable the device specified", action="append")
        parser.add_argument("--disable-all", "-D", help="Disable all devices", action="store_true")
        parser.add_argument("--exit-on-error", "-x", help="Whether to exit immidiately on the first exception during initial Manager setup", action="store_true")
        parser.add_argument("--no-manager", "-n", help="Do not load manager module", action="store_true")
        return parser

    @classmethod
    def runFromCommandLine(cls, args):
        """Run the Manager from the command line."""
        m = cls()
        m.initFromCommandLine(args)
        return m

    def __init__(self):
        self.moduleLock = Mutex(recursive=True)  ## used for keeping some basic methods thread-safe
        self.isReady = Event()
        self.modules = OrderedDict()  # all currently running modules
        self.devices = OrderedDict()  # all devices loaded via Manager
        self.definedModules = OrderedDict()  # all custom-defined module configurations
        self.config = OrderedDict()
        self.currentDir = None
        self.baseDir = None
        self.exitOnError = False
        self.gui = None
        self.shortcuts = []
        self.disableDevs = []
        self.disableAllDevs = False
        self.alreadyQuit = False
        self.taskLock = Mutex(Qt.QMutex.Recursive)
        self._folderTypes = None
        self._logFile = None
        self._motion_planner = None
        self._device_zones = None

        # Panic Lock, created before anything that can fail: the error path below
        # and every device constructed later need globalHalt to exist.
        self.globalHalt = GlobalHalt()
        # Focus-independent panic key; created from config (see _loadConfig).
        self.panicHotkey = None
        # GUI-thread QObject; builds the resume dialog lazily on first halt.
        self._panicDialogController = PanicDialogController(self.globalHalt)
        # Tasks that have been started and not yet stopped. Weak, so a task that
        # is dropped without stopping cannot be kept alive by the registry.
        self._tasksInProgress = weakref.WeakSet()
        self._taskRegistryLock = threading.Lock()
        self.globalHalt.add_abort_callback(self.abortAllTasks, name="Manager")

        try:
            if Manager.CREATED:
                raise ValueError("Manager object already created!")

            Manager.CREATED = True
            Manager.single = self
            self.logWindow = get_log_window()
            self.documentation = Documentation()

            Qt.QObject.__init__(self)
            atexit.register(self.quit)
            # Shut down devices before Qt's event loop exits, including on last-window close.
            Qt.QApplication.instance().aboutToQuit.connect(self.quit)
            self.interfaceDir = InterfaceDirectory()

            # Import all built-in module classes
            modules.importBuiltinClasses()

            logger.info(f'ACQ4 version {__version__} started.')

        except:
            Manager.CREATED = False
            Manager.single = None
            if self.exitOnError:
                raise
            else:
                logger.exception(
                    "Error while configuring Manager",
                    extra={"docs": ["userGuide/configuration.html"]}
                )

    def initFromCommandLine(self, args: argparse.Namespace):
        self.exitOnError = args.exit_on_error
        self.disableDevs = args.disable or []
        self.disableAllDevs = args.disable_all

        self.configDir = os.path.dirname(args.config)
        self.readConfig(args.config)

        ## Act on options if they were specified..
        try:
            for name in (args.config_name or []):
                self.loadDefinedConfig(name)

            if args.base_dir is not None:
                self.setBaseDir(args.base_dir)
            if args.storage_dir is not None:
                self.setCurrentDir(args.storage_dir)
            if not args.no_manager:
                self.showGUI()
                self.createWindowShortcut('F1', self.gui.win)
            for m in (args.module or []):
                try:
                    if m in self.definedModules:
                        self.loadDefinedModule(m)
                    else:
                        self.loadModule(m)
                except Exception:
                    if args.no_manager:
                        # we have to show it now, otherwise we'll have no windows
                        self.showGUI()
                    raise

        except Exception:
            if self.exitOnError:
                raise
            else:
                logger.exception("Error while acting on command line options")
        finally:
            self.isReady.set()
            if len(self.modules) == 0:
                self.quit()
                raise RuntimeError(
                    "No modules loaded during startup (likely due to errors above). Exiting now.")

    @staticmethod
    def _getConfigFile():
        ## search all the default locations to find a configuration file.
        from acq4 import CONFIGPATH
        for path in CONFIGPATH:
            cf = os.path.join(path, 'default.cfg')
            if os.path.isfile(cf):
                return cf
        raise FileNotFoundError(f"Could not find default.cfg file in any of: {CONFIGPATH}")

    def _appDataDir(self):
        # return the user application data directory
        if sys.platform == 'win32':
            # resolves to "C:/Documents and Settings/User/Application Data/acq4" on XP
            # and "C:\User\Username\AppData\Roaming" on win7
            return os.path.join(os.environ['APPDATA'], 'acq4')
        elif sys.platform == 'darwin':
            return os.path.expanduser('~/Library/Preferences/acq4')
        else:
            return os.path.expanduser('~/.local/acq4')

    def readConfig(self, configFile):
        """Read configuration file, create device objects, add devices to list"""
        logger.info(f"============= Starting Manager configuration from {configFile} =================")
        ns = {
            'hostname': socket.gethostname(),
            'username': getpass.getuser(),
            'environ': os.environ,
            'configpath': self.configDir,
        }
        cfg = configfile.readConfigFile(configFile, **ns)
        self.config.update(cfg)

        ## read modules, devices, and stylesheet out of config
        self.configure(self.config)

        self.configFile = configFile
        logger.info("============= Manager configuration complete =================")

    def exec_(self, pyfile):
        """Execute a Python file.

        This is used to enable easy loading of customizations from an externally defined file.
        Note that sys.path is temporarily modified to allow the external file to import from
        scripts in its own path.

        For more complex customizations, it is recommended to build an importable
        module instead.

        Parameters
        ----------
        pyfile : str
            The full path to the python file to be exec'd

        Returns
        -------
        globs : dict
            global namespace defined by the exec
        """
        modDir = os.path.dirname(pyfile)
        sys.path.insert(0, modDir)
        try:
            globs = {}
            with open(pyfile, 'rb') as fh:
                exec(fh.read(), globs)
        finally:
            sys.path.pop(0)
        return globs

    def configure(self, cfg):
        """Load the devices, modules, stylesheet, and storageDir defined in cfg"""

        self._loadConfig(cfg)

        self.sigConfigChanged.emit()

    def _loadConfig(self, cfg):
        # Handle custom import prior to loading devices
        if 'imports' in cfg:
            try:
                if isinstance(cfg["imports"], str):
                    cfg["imports"] = [cfg["imports"]]
                for mod in cfg["imports"]:
                    __import__(mod)
            except:
                if self.exitOnError:
                    raise
                else:
                    logger.exception("Unable to import module specified in config file")

        for key, val in cfg.items():
            try:
                # Hand custom exec
                if key == 'execFiles':
                    if isinstance(val, str):
                        val = [val]
                    for pyfile in val:
                        self.exec_(pyfile)

                ## configure new devices
                elif key == 'devices':
                    for k in cfg['devices']:
                        if self.disableAllDevs or k in self.disableDevs:
                            logger.info(f"    --> Ignoring device '{k}' -- disabled by request")
                            continue
                        logger.info(f"  === Configuring device '{k}' ===")
                        try:
                            conf = cfg['devices'][k]
                            try:
                                driverName = conf['driver']
                            except KeyError as exc:
                                raise KeyError(f"No driver specified for device {k}") from exc
                            if 'config' in conf:  # for backward compatibility
                                conf = conf['config']
                            self.loadDevice(driverName, conf, k)
                        except Exception as exc:
                            if self.exitOnError:
                                raise RuntimeError(f"Error configuring device {k}") from exc
                            else:
                                logger.exception(f"Error configuring device {k}")

                    logger.info("=== Device configuration complete ===")

                ## Copy in new module definitions
                elif key == 'modules':
                    for m in cfg['modules']:
                        self.definedModules[m] = cfg['modules'][m]

                ## set new storage directory
                elif key == 'storageDir':
                    logger.info(f"=== Setting base directory: {cfg['storageDir']} ===")
                    self.setBaseDir(cfg['storageDir'])

                elif key == 'defaultCompression':
                    comp = cfg['defaultCompression']
                    try:
                        if isinstance(comp, tuple):
                            cstr = comp[0]
                            assert isinstance(comp[1], int)
                        else:
                            cstr = comp
                        assert cstr in [None, 'gzip', 'szip', 'lzf']
                    except Exception as exc:
                        raise ValueError(
                            "'defaultCompression' option must be one of: None, 'gzip', 'szip',"
                            f" 'lzf', ('gzip', 0-9), or ('szip', opts). Got: '{comp}'"
                        ) from exc

                    logger.info(f"=== Setting default HDF5 compression: {comp} ===")
                    MetaArray.defaultCompression = comp

                elif key == 'folderTypes':
                    self._folderTypes = val

                ## load stylesheet
                elif key == 'stylesheet':
                    css = open(os.path.join(self.configDir, cfg['stylesheet'])).read()
                    Qt.QApplication.instance().setStyleSheet(css)

                elif key == 'disableErrorPopups':
                    get_error_dialog().disable(bool(cfg[key]))

                elif key == 'defaultMouseMode':
                    mode = cfg[key].lower()
                    if mode == 'onebutton':
                        pg.setConfigOption('leftButtonPan', False)
                    elif mode == 'threebutton':
                        pg.setConfigOption('leftButtonPan', True)
                    else:
                        logger.warning(
                            "Warning: ignored config option 'defaultMouseMode'; value must be"
                            "either 'oneButton' or 'threeButton'."
                        )
                elif key == 'useOpenGL':
                    pg.setConfigOption('useOpenGL', cfg[key])

                elif key == 'panicHotkey':
                    # True -> bare Esc; 'Ctrl+Alt+Esc' -> that chord;
                    # False/absent -> off, leaving only the focus-dependent
                    # Esc QShortcut.
                    self._startPanicHotkey(cfg[key])

                elif key == 'misc':
                    # Let's start moving things out of the top level, but stay backwards compatible
                    self._loadConfig(cfg[key])

            except:
                if self.exitOnError:
                    raise
                else:
                    logger.exception("Error in ACQ4 configuration", docs=["userGuide/configuration.html"])

    def listConfigurations(self):
        """Return a list of the named configurations available"""
        return list(self.config.get('configurations', {}).keys())

    def loadDefinedConfig(self, name):
        try:
            cfg = self.config['configurations'][name]
        except KeyError:
            raise KeyError(f"Could not find configuration named '{name}'")
        self.configure(cfg)

    def readConfigFile(self, fileName, missingOk=True):
        fileName = self.configFileName(fileName)
        if os.path.isfile(fileName):
            return configfile.readConfigFile(fileName)
        else:
            if missingOk:
                return {}
            else:
                raise FileNotFoundError(f'Config file "{fileName}" not found.')

    def writeConfigFile(self, data, fileName):
        """Write a file into the currently used config directory."""
        fileName = self.configFileName(fileName)
        dirName = os.path.dirname(fileName)
        if not os.path.exists(dirName):
            os.makedirs(dirName)
        return configfile.writeConfigFile(data, fileName)

    def appendConfigFile(self, data, fileName):
        fileName = self.configFileName(fileName)
        if os.path.exists(fileName):
            return configfile.appendConfigFile(data, fileName)
        else:
            raise FileNotFoundError(f"Could not find file '{fileName}'")

    def updateConfig(self, config: dict):
        self.config.update(config)

    def configFileName(self, name):
        return os.path.join(self.configDir, name)

    def loadDevice(self, devClassName, conf, name):
        """Create a new instance of a device.

        Parameters
        ----------
        devClassName : str
            The name of a device class that was registered using acq4.devices.registerDeviceClass().
            See acq4.devices.DEVICE_CLASSES for access to all available device classes.
        conf : dict
            A structure passed to the device providing configuration options
        name : str
            The name of this device. The instantiated device object will be retrievable using
            ``Manager.getDevice(name)``

        Returns
        -------
        device : Device instance
            The instantiated device object
        """
        devclass = getDeviceClass(devClassName)
        dev = devclass(self, conf, name)
        self.devices[name] = dev  # just to prevent device being collected
        return dev

    def getDevice(self, name):
        """Return a device instance given its name.
        """
        name = str(name)
        try:
            return self.getInterface('device', name)
        except KeyError as exc:
            raise ValueError(f"No device named {name}. Options are {','.join(self.listDevices())}") from exc

    def listDevices(self):
        """Return a list of the names of available devices.
        """
        return self.listInterfaces('device')

    def reserveDevices(self, devices, timeout=10.0, reserver: str = None):
        """Return a DeviceLocker that can be used to reserve multiple devices simultaneously::

            with manager.reserveDevices([camera, clamp1, stage], reserver='MySubsystem'):
                # .. do stuff

        Parameters
        ----------
        devices : list of Device
            The devices to be reserved
        timeout : float
            The amount of time to wait for the devices to become available before raising a TimeoutError
        reserver : str
            Name identifying the caller reserving these devices. Required for deadlock diagnostics.
        """
        return DeviceLocker(self, devices, timeout=timeout, reserver=reserver)

    @property
    def motionPlanner(self):
        """Return the global motion planner, instantiating it on first access.

        The planner class is configurable via ``motionPlanner.class`` in the ACQ4 config file.
        Defaults to DefaultMotionPlanner when not configured. All other keys are passed as
        arguments to the motion planner constructor.
        """
        if self._motion_planner is None:
            cfg = self.config.get("motionPlanner", {}).copy()
            cls_path = cfg.pop("class", "acq4.motion.DefaultMotionPlanner")
            module_path, cls_name = cls_path.rsplit(".", 1)
            mod = importlib.import_module(module_path)
            cls = getattr(mod, cls_name)
            self._motion_planner = cls(**cfg)
        return self._motion_planner

    @motionPlanner.setter
    def motionPlanner(self, planner):
        self._motion_planner = planner

    @property
    def deviceZones(self):
        """Return the DeviceZones singleton, instantiating it on first access."""
        if self._device_zones is None:
            from acq4.motion.zones import DeviceZones
            self._device_zones = DeviceZones(manager=self)
        return self._device_zones

    @deviceZones.setter
    def deviceZones(self, dz):
        self._device_zones = dz

    def move(self, *specs, name: str = ""):
        """Execute a motion plan for one or more MoveSpec objects.

        Returns a Future that resolves when all moves are complete.

        If the calling thread already holds device reservations, the plan is executed
        inline in this thread rather than on a worker thread. The planner reserves the
        plan's devices via reserveDevices(); the reservation mutex is recursive only
        within the holding thread, so a worker thread would block forever waiting on a
        device this thread already holds (e.g. a focus move inside a z-stack that has
        reserved the Stage). Running inline re-enters the existing reservation. The
        returned Future is already resolved in that case.
        """
        if get_devices_held_by_thread():
            # Run the plan inline in this thread (re-entering the recursive
            # per-thread reservation) instead of on a worker thread, then hand
            # back an already-resolved task so callers' wait()/signals still work.
            move = ManualQtFriendlyTask(name=name or "move")
            try:
                move.resolve(synch(self.motionPlanner.execute)(list(specs), name=name))
            except BaseException as exc:
                move.fail(exc)
            return move
        return self.motionPlanner.execute(list(specs), name=name)

    def getOrLoadModule(self, name):
        if name in self.modules:
            return self.getModule(name)
        if name in self.definedModules:
            return self.loadDefinedModule(name)
        return self.loadModule(name)

    def loadModule(self, moduleClassName, name=None, config=None, forceReload=False, importMod=None, execPath=None):
        """Create a new instance of a user interface module.

        Parameters
        ----------
        moduleClassName : str
            The name of the module *class* to instantiate. The class must have been
            registered by calling acq4.modules.registerModuleClass(). See
            acq4.modules.MODULE_CLASSES for access to all available module classes.
        name : str or None
            The name to assign to the newly instantiated module. If None, then the class
            name is used instead. Module names are automatically modified to avoid name
            collision with previously loaded modules.
        config : dict | None
            Configuration options to pass to the module constructor
        """
        if name is None:
            name = moduleClassName

        ## Find an unused name for this module
        baseName = name
        n = 0
        with self.moduleLock:
            while name in self.listInterfaces().get("module", []):
                name = "%s_%d" % (baseName, n)
                n += 1
            if name in self.modules:
                raise NameError(f"Module name '{name}' is already in use.")
            self.modules[name] = None  # reserve this spot

        if config is None:
            config = {}

        logger.info(f'Loading module "{moduleClassName}" as "{name}"...')

        # deprecated args
        if importMod is not None:
            __import__(importMod)
        elif execPath is not None:
            self.exec_(execPath)

        modclass = modules.getModuleClass(moduleClassName)

        try:
            mod = modclass(self, name, config)
        except BaseException:
            # Release the reservation made above. Leaving the placeholder None behind
            # would make every later getOrLoadModule() hand out None as though the
            # module had loaded, turning one failed load into a permanent -- and
            # silent, for callers that swallow the AttributeError -- failure.
            with self.moduleLock:
                if name in self.modules and self.modules[name] is None:
                    del self.modules[name]
            raise
        self.modules[name] = mod

        self.sigModulesChanged.emit()
        return mod

    def listModules(self):
        """List names of currently loaded modules. """
        return list(self.modules.keys())

    def getDirOfSelectedFile(self):
        """Returns the directory that is currently selected, or the directory of the file that is
        currently selected in Data Manager."""
        try:
            f = self.getModule("Data Manager").selectedFile()
            if not isinstance(f, DirHandle):
                f = f.parent()
        except Exception:
            f = False
            logger.warning("Can't find currently selected directory, Data Manager has not been loaded.")
            if self.exitOnError:
                raise
        return f

    def getModule(self, name: str):
        """Return a module"""
        with self.moduleLock:
            if name not in self.modules:
                # loadModule() renames on collision, so the module may not be filed
                # under the name requested here; hand back what was actually loaded.
                return self.loadDefinedModule(name)
        return self.modules[name]

    def getCurrentDatabase(self):
        """Return the database currently selected in the Data Manager"""
        return self.getModule("Data Manager").currentDatabase()

    def listDefinedModules(self):
        """List module configurations defined in the config file"""
        return self.definedModules.copy()

    def loadDefinedModule(self, name, forceReload=False):
        """Load a module and configure as defined in the config file"""
        if name not in self.definedModules:
            logger.error(f"Module '{name}' is not defined. Options are: {list(self.definedModules.keys())}")
            return
        conf = self.definedModules[name]

        mod = conf['module']
        config = conf.get('config', {})

        # Allow mechanisms for importing custom modules
        execPath = conf.get('exec', None)
        importMod = conf.get('import', None)

        mod = self.loadModule(mod, name, config, forceReload=forceReload, execPath=execPath, importMod=importMod)
        win = mod.window()
        if 'shortcut' in conf and win is not None:
            self.createWindowShortcut(conf['shortcut'], win)
        logger.info(f"Loaded module '{mod.name}'")
        return mod

    def moduleHasQuit(self, mod):
        with self.moduleLock:
            if mod.name in self.modules:
                del self.modules[mod.name]
                self.interfaceDir.removeObject(mod)
            else:
                return
        self.removeWindowShortcut(mod.window())
        self.sigModulesChanged.emit()
        self.sigModuleHasQuit.emit(mod.name)

    def unloadModule(self, name):
        try:
            mod = self.getModule(name)
            if mod is not None:
                mod.quit()
        except:
            logger.exception(f"Error while requesting that module '{name}' quit.")

        ## Module should have called moduleHasQuit already, but just in case:
        mod = self.modules.pop(name, None)
        if mod is not None:
            self.sigModulesChanged.emit()

    def reloadAll(self):
        """Reload all python code"""
        # path = os.path.split(os.path.abspath(__file__))[0]
        # path = os.path.abspath(os.path.join(path, '..'))
        logger.info("---- Reloading libraries with changed source ----")
        results = reload.reloadChanged(debug=True)
        reloaded = sorted(name for name, (ok, _reason) in results.items() if ok)
        failed = sorted(
            name
            for name, (ok, reason) in results.items()
            if not ok and reason.startswith(reload.FAILED)
        )
        if failed:
            # reload.reloadChanged already logged each traceback at ERROR, which raises
            # the error dialog; this summary stays at INFO.
            logger.info(f"{len(failed)} module(s) failed to reload: {', '.join(failed)}")
        if reloaded:
            logger.info(f"Reloaded {len(reloaded)} module(s): {', '.join(reloaded)}")
        elif not failed:
            logger.info("No changed sources; nothing reloaded.")

    def createWindowShortcut(self, keys, win):
        ## Note: this is probably not safe to call from other threads.
        try:
            sh = Qt.QShortcut(Qt.QKeySequence(keys), win)
            sh.setContext(Qt.Qt.ApplicationShortcut)
            def raiseWindow(*rargs):
                win.setWindowState(win.windowState() & ~Qt.QtCore.Qt.WindowMinimized)
                win.raise_()
                win.activateWindow()
            sh.activated.connect(raiseWindow)
        except:
            if self.exitOnError:
                raise
            else:
                logger.exception(f"Error creating shortcut '{keys}'")

        self.shortcuts.append((sh, keys, weakref.ref(win)))

    def removeWindowShortcut(self, win):
        ## Need to remove shortcuts after window is closed, because the shortcut is hanging on to all the widgets in the window
        for s in self.shortcuts:
            if s[2]() == win:
                self.shortcuts.remove(s)
                break

    def runTask(self, cmd):
        """
        Convenience function that runs a task and returns its results.
        """
        # Panic Lock guard, before the Task is built; Task.execute() checks again.
        self.globalHalt.check()
        t = Task(self, cmd)
        t.execute()
        return t.getResult()

    def _startPanicHotkey(self, spec):
        """Enable the focus-independent panic key described by *spec*.

        Off by default. It fires wherever the key is pressed -- including in other
        applications -- so a bare Esc binding is easy to trigger by accident, and an
        accidental panic latches the rig mid-experiment. A chord is safer on a shared
        machine. A bad spec must not take the rest of the config down with it.
        """
        if self.panicHotkey is not None:
            self.panicHotkey.stop()
            self.panicHotkey = None
        try:
            hotkey = GlobalPanicHotkey(self.globalHalt, spec)
        except ValueError:
            logger.exception("Invalid 'panicHotkey' config option; global panic key disabled")
            return
        if hotkey.enabled:
            hotkey.start()
            self.panicHotkey = hotkey

    def abortAllTasks(self):
        """Abort every task currently in progress; the Manager's Panic Lock abort callback.

        Failures are logged, not raised, so one bad abort cannot stop the rest.
        """
        with self._taskRegistryLock:
            tasks = list(self._tasksInProgress)
        for task in tasks:
            asynch(
                task.abort,
                name=f"abort(Task[{task.id}])",
                detach=True,
                raise_errors="{name} failed: {error}",
            )()

    def _taskStarted(self, task):
        """Record *task* as in progress (see abortAllTasks)."""
        with self._taskRegistryLock:
            self._tasksInProgress.add(task)

    def _taskFinished(self, task):
        """Forget *task*; it has been stopped or aborted."""
        with self._taskRegistryLock:
            self._tasksInProgress.discard(task)

    def createTask(self, cmd) -> "Task":
        """
        Creates a new Task instance from the specified command structure.
        """
        t = Task(self, cmd)
        self.sigTaskCreated.emit(cmd, t)
        return t

    def showGUI(self):
        """Show the Manager GUI"""
        if self.gui is None:
            self.gui = self.loadModule('Manager', 'Manager', {})
            # win = self.modules[list(self.modules.keys())[0]].window() ?
            win = self.gui.window()
            self.quitShortcut = Qt.QShortcut(Qt.QKeySequence('Ctrl+q'), win)
            self.quitShortcut.setContext(Qt.Qt.ApplicationShortcut)
            self.abortShortcut = Qt.QShortcut(Qt.QKeySequence('Esc'), win)
            self.abortShortcut.setContext(Qt.Qt.ApplicationShortcut)
            self.reloadShortcut = Qt.QShortcut(Qt.QKeySequence('Ctrl+r'), win)
            self.reloadShortcut.setContext(Qt.Qt.ApplicationShortcut)
            self.quitShortcut.activated.connect(self.quit)
            # Only key trigger for the Panic Lock; dead while the GUI thread is wedged.
            self.abortShortcut.activated.connect(
                lambda: self.globalHalt.halt("User pressed ESC"))
            self.reloadShortcut.activated.connect(self.reloadAll)

        self.gui.show()

    def getCurrentDir(self):
        """
        Return a directory handle to the currently-selected directory for data storage.
        """
        if self.currentDir is None:
            raise HelpfulException("Storage directory has not been set.",
                                    docs=["userGuide/modules/DataManager.html#acquired-data-storage"])
        return self.currentDir

    def setLogDir(self, d: DirHandle):
        """
        Set the directory to which log messages are stored.
        """
        # start a new log file in the new directory
        # also migrates any temporary log messages to the new file
        set_log_file(os.path.join(d.name(), "log.json"))

        self.sigLogDirChanged.emit(d)

    def setCurrentDir(self, d):
        """
        Set the currently-selected directory for data storage.
        """
        if self.currentDir is not None:
            with contextlib.suppress(TypeError):
                self.currentDir.sigChanged.disconnect(self.currentDirChanged)
        if isinstance(d, str):
            d = self.baseDir.getDir(d, create=True)
        if not isinstance(d, DirHandle):
            raise TypeError(f"Argument must be a string or DirHandle. Got {type(d)}")
        self.currentDir = d

        # Storage directory is about to change;
        logDir = self._logFile.parent() if self._logFile else None
        while not d.info().get('expUnit', False) and d != self.baseDir and d != logDir:
            d = d.parent()
        if d not in [self.baseDir, logDir]:
            self.setLogDir(d)
        else:
            if logDir is None:
                docs = "userGuide/dataManagement.html#notes-and-logs"
                logger.warning(
                    "No log directory set. Log messages will not be stored.", extra={"docs": docs}
                )

        self.currentDir.sigChanged.connect(self.currentDirChanged)
        self.sigCurrentDirChanged.emit(None, None, None)

    def currentDirChanged(self, fh, change=None, args=()):
        """Handle situation where currentDir is moved or renamed"""
        self.sigCurrentDirChanged.emit(fh, change, args)

    def getBaseDir(self):
        """
        Return a directory handle to the base directory for data storage. 

        This is the highest-level directory where acquired data may be stored. If 
        the base directory has not been set, return None.
        """
        return self.baseDir

    def setBaseDir(self, d):
        """
        Set the base directory for data storage. 
        """
        if isinstance(d, str):
            dh = self.dirHandle(d, create=False)
        elif isinstance(d, DirHandle):
            dh = d
        else:
            raise TypeError("Invalid argument type: ", type(d), d)

        changed = False
        if self.baseDir is not dh:
            self.baseDir = dh
            changed = True

        if changed:
            self.sigBaseDirChanged.emit()
            self.setCurrentDir(self.baseDir)

    def dirHandle(self, d, create=False) -> DirHandle:
        """Return a directory handle for the specified directory string."""
        # return self.dataManager.getDirHandle(d, create)
        return DataManager.getDirHandle(d, create=create)

    def fileHandle(self, d):
        """Return a file or directory handle for d"""
        # return self.dataManager.getHandle(d)
        return DataManager.getFileHandle(d)

    ## These functions just wrap the functionality of an InterfaceDirectory
    def declareInterface(self, *args, **kargs):  ## args should be name, [types..], object  
        return self.interfaceDir.declareInterface(*args, **kargs)

    def removeInterface(self, *args, **kargs):
        return self.interfaceDir.removeInterface(*args, **kargs)

    def listInterfaces(self, *args, **kargs):
        return self.interfaceDir.listInterfaces(*args, **kargs)

    def getInterface(self, *args, **kargs):
        """Return the object that was previously declared with *name* and interface *type*.
        """
        return self.interfaceDir.getInterface(*args, **kargs)

    def suggestedDirFields(self, file):
        """Given a DirHandle with a dirType, suggest a set of meta-info fields to use."""
        fields = OrderedDict()
        if isinstance(file, DirHandle):
            info = file.info()
            if 'dirType' in info:
                # infoKeys.remove('dirType')
                dt = info['dirType']
                folderTypesConfig = self.folderTypesConfig()
                if dt in folderTypesConfig:
                    fields = folderTypesConfig[dt]['info']

        if 'notes' not in fields:
            fields['notes'] = 'text', 5
        if 'important' not in fields:
            fields['important'] = 'bool'

        return fields

    def folderTypesConfig(self):
        return self._folderTypes

    def showDocumentation(self, label=None):
        self.documentation.show(label)

    def quit(self):
        """Nicely request that all devices and modules shut down"""
        if not self.alreadyQuit:  ## Need this because multiple triggers can call this function during quit
            self.alreadyQuit = True
            if self.panicHotkey is not None:
                self.panicHotkey.stop()
            lm = len(self.modules)
            ld = len(self.listDevices())
            with pg.ProgressDialog("Shutting down..", 0, lm + ld, cancelText=None, wait=0) as dlg:
                self.documentation.quit()

                logger.info("Requesting all modules shut down..")
                while len(self.modules) > 0:  ## Modules may disappear from self.modules as we ask them to quit
                    m = list(self.modules.keys())[0]
                    logger.info(f"    Closing {m}")

                    self.unloadModule(m)
                    dlg.setValue(lm - len(self.modules))

                logger.info("Requesting all devices shut down..")
                devs = Device._deviceCreationOrder[::-1]
                for d in devs:  # shut down in reverse order
                    d = d()
                    if d is None:
                        # device was already deleted
                        continue
                    logger.info(f"    Closing {d}")
                    try:
                        d.quit()
                    except:
                        logger.exception(f"Error while requesting device '{d.name()}' quit.")

                    dlg.setValue(lm + ld - len(devs))

                logger.info("Closing windows..")
                Qt.QApplication.instance().closeAllWindows()
                Qt.QApplication.instance().processEvents()
            logger.info("\n    ciao.")
        Qt.QApplication.quit()


# All other modules can use this function to get the manager instance
def getManager() -> Manager:
    if Manager.single is None:
        raise RuntimeError("No manager created yet")
    return Manager.single


EMITTER_THREAD_PREFIX = "Task partial results"  # PartialResultEmitter thread names start with this


class PartialResultEmitter:
    """A task's partial-result emitter: a thread that polls the devices and calls the handlers.

    *tasks* is {devName: DeviceTask}. Deliveries follow the rules of Task.addPartialResultHandler
    (and DeviceTask.partialResult for the devices). An exception ends partial results for the run;
    its final result is unaffected.
    """

    def __init__(self, tasks):
        self._tasks = tasks
        self._handlers = ()  # set by start()
        self._protocol = {}  # each delivery's 'protocol' entry is a copy of this; set by start()
        self._interval = None  # seconds between polls, set by start()
        self._lastSettlement = {}  # {devName: Settlement} of the devices' last partial results
        self._stopRequested = threading.Event()
        # created here rather than in start(), so stop() always has a thread to check; one not yet
        # started is not alive, and if start() starts it after stop(), it exits at its first wait
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self, handlers, protocol, interval, label):
        """Start the emitter thread, which calls pollAndDeliver() every *interval* seconds until stop().

        Call at most once. *handlers* are called with each delivery, in order; *protocol* is the
        dict copied into each delivery's 'protocol' entry. Both are copied here, so later changes
        to them have no effect. The thread is named EMITTER_THREAD_PREFIX followed by *label*.
        """
        self._handlers = tuple(handlers)
        self._protocol = dict(protocol)
        self._interval = interval
        self._thread.name = f"{EMITTER_THREAD_PREFIX} ({label})"
        self._thread.start()

    def _run(self):
        """Emitter thread body: call pollAndDeliver() every interval until stop(); log an exception and exit."""
        try:
            while not self._stopRequested.wait(self._interval):
                self.pollAndDeliver()
        except Exception:
            logger.exception(f"{threading.current_thread().name}: partial results stopped for this run")

    def pollAndDeliver(self):
        """Ask each device for its partial result now, and call the handlers with them if any device changed.

        Blocks while the devices and handlers are called, on the calling thread. 'changed' is as
        Task.addPartialResultHandler defines it. Calls no handler once stop() was called.
        """
        result = {'protocol': dict(self._protocol)}
        changed = set()
        for devName, task in self._tasks.items():
            devResult = task.partialResult()
            if devResult is None:
                continue
            result[devName] = devResult
            settlement = devResult.settlement
            previous = self._lastSettlement.get(devName)
            if settlement != previous and (previous is not None or any(settlement.counts.values())):
                changed.add(devName)
            self._lastSettlement[devName] = settlement
        if not changed:
            return
        changed = frozenset(changed)

        for fn in self._handlers:
            if self._stopRequested.is_set():
                return
            fn(result, changed)

    def stop(self):
        """Stop the emitter thread and wait for it to exit; no device or handler is called after this returns.

        Any number of threads may call it, at once or again later, before or after start(); each
        waits for a running emitter to exit. Called on the emitter thread itself (e.g. by a
        handler stopping its task), it returns at once, and nothing more is called once that
        handler returns.
        """
        self._stopRequested.set()
        thread = self._thread
        if thread is threading.current_thread() or not thread.is_alive():
            return
        thread.join()

    def isEmitterThread(self):
        """Return True if called on the emitter thread, i.e. from a partial-result handler or a
        device's partialResult().
        """
        return threading.current_thread() is self._thread


class Task:
    id = 0

    def __init__(self, dm, command):
        self.dm = dm
        self.command = command
        self.result = None

        self.taskLock = Mutex(recursive=True)
        self.deviceLock = None

        self.startedDevs = []
        self.startTime = None
        self.stopTime = None
        self.stopped = False
        self.abortRequested = False
        self._done = False
        # entries stopEarly() adds to result['protocol']; set (not None) once stopEarly() has begun
        self._earlyStopInfo = None

        self._executed = False  # a Task runs once; execute() raises if called again

        # Partial results: the handlers, copied by the emitter when it starts, and the emitter,
        # built at the end of __init__ so stop() always has one. They never involve taskLock;
        # stop() stops the emitter before taking it.
        self._partialHandlers = []

        # self.reserved = False
        try:
            self.cfg = command['protocol']
        except:
            logger.error("================== Manager Task.__init__ command: =================")
            logger.error(command)
            logger.error("===========================================================")
            raise TypeError("Command specified for task is invalid. (Must be dictionary with 'protocol' key)")
        interval = self.cfg.get('updateInterval')
        if interval is not None and not interval > 0:
            raise ValueError(f"protocol['updateInterval'] must be positive seconds or None (got {interval!r})")
        # partial-result interval in seconds, or None when partial results are off
        self.updateInterval = None if interval is None else float(interval)
        self.id = Task.id
        Task.id += 1

        ## TODO:  set up data storage with cfg['storeData'] and ['writeLocation']
        self.devNames = list(command.keys())
        self.devNames.remove('protocol')
        self.devs = {devName: self.dm.getDevice(devName) for devName in self.devNames}

        ## Create task objects. Each task object is a handle to the device which is unique for this task run.
        self.tasks: dict[str, DeviceTask] = {}

        for devName in self.devNames:
            task = self.devs[devName].createTask(self.command[devName], self)
            if task is None:
                logger.warning(f"Device '{devName}' does not have a task interface; ignoring.")
                continue
            self.tasks[devName] = task
        self._partialEmitter = PartialResultEmitter(self.tasks)

    @staticmethod
    def getDevName(obj):
        if isinstance(obj, str):
            return obj
        elif isinstance(obj, Device):
            return obj.name()
        elif isinstance(obj, DeviceTask):
            return obj.dev.name()

    def getConfigOrder(self):
        ## determine the order in which tasks must be configured
        ## This is determined by tasks having called Task.addConfigDependency()
        ## when they were initialized.

        # request config order dependencies from devices
        deps = {devName: set() for devName in self.devNames}
        for devName, task in self.tasks.items():
            before, after = task.getConfigOrder()
            deps[devName] |= set(map(Task.getDevName, before))
            for t in map(self.getDevName, after):
                if t in deps:
                    deps[t].add(devName)

        # request estimated configure time
        cost = {devName: self.tasks[devName].getPrepTimeEstimate() for devName in self.devNames}

        # convert sets to lists
        deps = dict([(k, list(deps[k])) for k in deps.keys()])

        # return sorted order
        order = self.toposort(deps, cost)
        return order

    def getStartOrder(self):
        ## determine the order in which tasks must be started
        ## This is determined by tasks having called Task.addStartDependency()
        ## when they were initialized.
        deps = {devName: set() for devName in self.devNames}
        for devName, task in self.tasks.items():
            before, after = task.getStartOrder()
            deps[devName] |= set(map(Task.getDevName, before))
            for t in map(self.getDevName, after):
                if t not in deps:
                    # device is not in task; don't worry about its start order
                    # (this happens, for example, with Trigger devices that do not need to be started by acq4)
                    continue
                deps[t].add(devName)

        deps = dict([(k, list(deps[k])) for k in deps.keys()])

        # return sorted order
        order = self.toposort(deps)
        return order

    def execute(self, block=True, processEvents=True):
        """Start the task; a Task runs once, so a second call raises RuntimeError.

        If block is true, then the function blocks until the task is complete.
        if processEvents is true, then Qt events are processed while waiting for the task to complete.
        """
        # Panic Lock guard, before taskLock: abortAllTasks() needs that lock to halt this task.
        self.dm.globalHalt.check()
        # taskLock covers setup and start only; it is dropped again before the
        # wait loop below (see there).
        self.taskLock.lock()
        holdingTaskLock = True
        try:
            if self._executed:
                raise RuntimeError(f"Task[{self.id}] was already executed; create a new Task to run again.")
            self._executed = True

            # Make this task reachable from Manager.abortAllTasks(). Removed
            # again in stop(), which every exit path from here goes through
            # (the except: clause below calls abort() -> stop()).
            self.dm._taskStarted(self)

            ## We need to make sure devices are stopped and unlocked properly if anything goes wrong..
            prof = Profiler('Manager.Task.execute', disabled=True)
            try:

                ## Reserve all hardware
                self.reserveDevices(reserver=f"Task[{self.id}].execute")

                prof.mark('reserve')

                ## Determine order of device configuration.
                configOrder = self.getConfigOrder()

                ## Configure all subtasks. Some devices may need access to other tasks, so we make all available here.
                ## This is how we allow multiple devices to communicate and decide how to operate together.
                ## Each task may modify the startOrder list to suit its needs.
                for devName in configOrder:
                    self.tasks[devName].configure()
                    prof.mark(f'configure {devName}')

                startOrder = self.getStartOrder()

                if 'leadTime' in self.cfg:
                    time.sleep(self.cfg['leadTime'])

                prof.mark('leadSleep')

                self.result = None

                ## Start tasks in specific order
                for devName in startOrder:
                    try:
                        self.startedDevs.append(devName)
                        self.tasks[devName].start()
                    except:
                        self.startedDevs.remove(devName)
                        logger.error(f"Error starting device '{devName}'; aborting task.")
                        raise
                    prof.mark(f'start {devName}')
                self.startTime = ptime.time()

                if self.updateInterval is not None:
                    self._partialEmitter.start(
                        self._partialHandlers,
                        self._protocolResult(),
                        self.updateInterval,
                        f"Task[{self.id}]",
                    )

                if not block:
                    prof.finish()
                    return

                ## Everything past here only watches the task run, and the wait
                ## loop can last as long as the task does. Task.stop() takes
                ## taskLock and is how Manager.abortAllTasks() halts this task
                ## from the fan-out thread, so holding the lock across the wait
                ## would make a blocking task the one thing a panic cannot stop.
                self.taskLock.unlock()
                holdingTaskLock = False

                ## Wait until all tasks are done
                lastProcess = ptime.time()
                # checked only when needed, so processEvents=False works without a QApplication
                processGuiEvents = (
                    processEvents
                    and Qt.QThread.currentThread() == Qt.QCoreApplication.instance().thread()
                )
                while not self.isDone():
                    now = ptime.time()
                    elapsed = now - self.startTime
                    if processGuiEvents and now - lastProcess > 20e-3:  ## only process Qt events every 20ms
                        Qt.QApplication.processEvents()
                        lastProcess = ptime.time()

                    ## If the task duration has not elapsed yet, only wake up every 10ms, and attempt to wake up 5ms before the end
                    if elapsed < self.cfg['duration'] - 10e-3:
                        sleep = min(10e-3, self.cfg['duration'] - elapsed - 5e-3)
                    else:
                        sleep = 1.0e-3  ## afterward, wake up more quickly so we can respond as soon as the task finishes
                    time.sleep(sleep)

                self.stop()
            except:
                logger.exception("==========  Error in task execution:  ==============")
                # stop() must not run with taskLock held (it waits for the emitter)
                if holdingTaskLock:
                    self.taskLock.unlock()
                    holdingTaskLock = False
                self.abort()
                self.releaseDevices()
                raise
            finally:
                prof.finish()
        finally:
            if holdingTaskLock:
                self.taskLock.unlock()

    def isDone(self):
        """Return True if all tasks are completed and ready to return results.

        If the task run time exceeds the timeout duration, then raise RuntimeError.
        """
        with self.taskLock:
            # If we previously returned True or raised an exception, then
            # just repeat that result.
            if self._done is True:
                return True
            elif self._done is not False:
                raise self._done

            timeout = self._timeoutIfExceeded()
            if timeout is None:
                return self._updateDone()
            self._done = RuntimeError("Task timed out (>%0.2fs)." % timeout)
        self.stop(abort=True)  # not under taskLock: stop() joins the emitter thread first
        raise self._done

    def _timeoutIfExceeded(self):
        """Return the task's timeout in seconds if the running task has exceeded it, else None.

        By default, timeout occurs 10 sec after the requested duration has elapsed; the protocol's
        'timeout' = None disables it.
        """
        if self.startTime is None:
            return None
        timeout = self.cfg.get('timeout', self.cfg['duration'] + 10.0)
        if timeout is not None and ptime.time() - self.startTime > timeout:
            return timeout
        return None

    def _updateDone(self):
        """Return whether the task is done, remembering True for isDone().

        Done means the duration has elapsed (or abort was requested) and every device task is
        done. Call with taskLock held.
        """
        # For testing tasks that fail to complete
        if getattr(self, 'test_endless', False):
            return False
        if not self.abortRequested and self._earlyStopInfo is None:
            if self.startTime is None or ptime.time() - self.startTime < self.cfg['duration']:
                return False
        self._done = self._tasksDone()
        return self._done

    def _tasksDone(self):
        for t in self.tasks:
            if not self.tasks[t].isDone():
                return False
        if self.stopTime is None:
            self.stopTime = ptime.time()
        return True

    def duration(self):
        """Return the requested task duration, or None if it was not given."""
        return self.command.get('protocol', {}).get('duration', None)

    def runTime(self):
        """Return the length of time since this task began running.
        If the task has already finished, return the length of time the task ran for.
        If the task has not started yet, return None.
        """
        if self.startTime is None:
            return None
        if self.stopTime is None:
            return ptime.time() - self.startTime
        return self.stopTime - self.startTime

    def stop(self, abort=False):
        """Stop all tasks and read data. If abort is True, do not attempt to collect results from the task.

        Must not be called with taskLock held: it first stops partial results and waits for a
        handler or device call in progress, which may itself take taskLock.
        """
        self._partialEmitter.stop()
        with self.taskLock:

            prof = Profiler("Manager.Task.stop", disabled=True)
            self.abortRequested = abort
            try:
                if not self.stopped:
                    ## Stop all device tasks
                    while len(self.startedDevs) > 0:
                        t = self.startedDevs.pop()
                        try:
                            self.tasks[t].stop(abort=abort)
                        except:
                            logger.exception(f"Error while stopping task {t}")
                        prof.mark("   ..task " + t + " stopped")
                    self.stopped = True

                if not abort and not self._tasksDone():
                    raise RuntimeError("Cannot get result; task is still running.")

                if not abort and self.result is None:
                    ## Let each device generate its own output structure.
                    result = {'protocol': self._protocolResult()}
                    for devName in self.tasks:
                        try:
                            result[devName] = self.tasks[devName].getResult()
                        except:
                            logger.exception(
                                f"Error getting result for task {devName} (will set result=None for"
                                " this task)"
                            )
                            result[devName] = None
                        prof.mark("get result: " + devName)
                    self.result = result

                    ## Store data if requested
                    if 'storeData' in self.cfg and self.cfg['storeData'] is True:
                        self.cfg['storageDir'].setInfo(result['protocol'])
                        for t in self.tasks:
                            self.tasks[t].storeResult(self.cfg['storageDir'])
                    prof.mark("store data")
            finally:
                ## Regardless of any other problems, at least make sure we
                ## release hardware for future use
                if self.stopTime is None:
                    self.stopTime = ptime.time()

                self.releaseDevices()
                self.dm._taskFinished(self)
                prof.mark("release all")
                prof.finish()

            if abort:
                gc.collect()  ## it is often the case that now is a good time to garbage-collect.

    def getResult(self):
        """Stop the device tasks and return the result: {devName: device result, ...}.

        Call once isDone() is True; calling earlier is not supported (it stops the device tasks).
        Use abort() to end a run early. Must not be called with taskLock held (see stop()).

        Raises
        ------
        RuntimeError
            If a device task has not finished once stopped.
        """
        self.stop()
        return self.result

    def stopEarly(self):
        """Stop the running task now and keep the data acquired so far.

        Every device result is cut to the samples acquired before the stop: all channels, outputs
        included, have the same length per DAQ device. The result is stored as usual if storeData,
        outputs return to holding as on a normal stop, and getResult() returns it. Values that
        partial-result handlers saw as settled are unchanged in it.

        result['protocol'] gets 'stoppedEarly' (bool), and if True also 'stopTime' and
        'numPtsAcquired' ({DAQ device name: samples acquired}). 'stopTime' (ptime seconds) is when
        the stimulus ended: the earliest 'stopTime' reported by a device that truncated its data
        (for a DAQ, just after its outputs stopped, before the last samples were read); runTime()
        ends there too. A task that has already finished is stopped normally, with 'stoppedEarly'
        False; one already stopped stays as it is.

        Every device task must have supportsEarlyStop True. Partial results end first, as in
        stop(); then each started device's DeviceTask.stopEarly() is called before any device's
        stop(); tasks that own acquisition timing (NiDAQ) override it. May be called from any
        thread except the partial-result emitter's (a handler), and must not be called with
        taskLock held (see stop()).

        Returns
        -------
        bool
            True if the data were truncated.

        Raises
        ------
        RuntimeError
            If called from a partial-result handler, if the task has not been started, or if a
            device task does not support early stop (checked before anything is stopped); as
            isDone(), if the task timed out.
        """
        if self._partialEmitter.isEmitterThread():
            raise RuntimeError("Task.stopEarly() cannot be called from a partial-result handler")
        unsupported = [name for name, task in self.tasks.items() if not task.supportsEarlyStop]
        if unsupported:
            raise RuntimeError(
                f"Task.stopEarly(): device(s) {unsupported} cannot truncate their results; "
                "use abort() to discard the run"
            )
        if self.startTime is None:
            raise RuntimeError("Task.stopEarly(): the task has not been started")
        self._partialEmitter.stop()
        # outside taskLock: a timed-out task's isDone() aborts it, and stop() must not hold taskLock
        if self.isDone():
            with self.taskLock:
                if self.stopped:
                    return self._stoppedEarly()
                self._earlyStopInfo = {'stoppedEarly': False}
            self.stop()
            return False

        with self.taskLock:
            if self.stopped:  # stopped by another thread since isDone()
                return self._stoppedEarly()
            # from here on _updateDone() no longer waits for the requested duration
            self._earlyStopInfo = {'stoppedEarly': False}
            acquired = {}
            stopTimes = []
            try:
                for devName in self.startedDevs:
                    info = self.tasks[devName].stopEarly()
                    if info is not None:
                        acquired[devName] = info['numPtsAcquired']
                        stopTimes.append(info['stopTime'])
            except BaseException:
                self.stop(abort=True)  # the emitter is stopped, so this may hold taskLock
                raise
            if acquired:
                self.stopTime = min(stopTimes)
                self._earlyStopInfo = {
                    'stoppedEarly': True,
                    'stopTime': self.stopTime,
                    'numPtsAcquired': acquired,
                }
            else:
                self.stopTime = ptime.time()
        self.stop()
        return bool(acquired)

    def _stoppedEarly(self):
        """Return whether an earlier stopEarly() truncated this task's data."""
        return self._earlyStopInfo is not None and self._earlyStopInfo['stoppedEarly']

    def addPartialResultHandler(self, fn):
        """Register a handler to receive partial results while this task runs.

        Register before execute(); registering later raises RuntimeError. Partial results are on
        only when the task's protocol has an
        ``updateInterval``, in seconds; absent or None turns them off, and a value that is not
        positive raises ValueError when the task is created. While the task runs, its devices are
        polled every updateInterval, and the handlers are called after each poll in which some
        device's partial result changed, so at most that often, one at a time, on a non-GUI
        thread. Handlers must return quickly and must not wait on other threads: stopping or
        aborting the task, including a Panic abort, waits for a handler call in progress. A
        handler may call isDone(), stop() and abort() of this task, but no other method (stopEarly()
        raises RuntimeError there). An
        exception from a handler, or from a device's partialResult(), is logged and ends partial
        results for the rest of the run; the final result is unaffected.

        What a partial result is, and how it may be used, is defined by DeviceTask.partialResult.
        The final result stays writable, so code that writes to it changes the partial results
        kept from that run.

        Parameters
        ----------
        fn : callable
            Called as ``fn(result, changed)``. *result* has getResult()'s shape,
            ``{'protocol': {'startTime': ...}, devName: partial, ...}``, with every device whose
            partialResult() returned one (see DeviceTask.partialResult); a device in one call's
            *result* is in every later call's. *changed* is a non-empty
            frozenset of the names of the devices whose partial result's settlement differs from
            the one at the previous poll; at a device's first poll, it is changed only if some
            component has settled values.
        """
        if self._executed:
            raise RuntimeError(f"Task[{self.id}] was already executed; register handlers before execute().")
        self._partialHandlers.append(fn)

    def _protocolResult(self):
        """Return a new dict for the 'protocol' entry of a result, final or partial."""
        protocol = {'startTime': self.startTime}
        if self._earlyStopInfo is not None:
            protocol.update(self._earlyStopInfo)
        return protocol

    def reserveDevices(self, reserver: str = None):
        if reserver is None:
            reserver = f"Task[{self.id}]"
        if self.deviceLock is None:
            try:
                self.deviceLock = self.dm.reserveDevices(list(self.tasks.keys()), reserver=reserver)
                self.deviceLock.lock()
            except Exception:
                self.deviceLock = None
                raise

    def releaseDevices(self):
        if self.deviceLock is None:
            return
        self.deviceLock.unlock()
        self.deviceLock = None

    def abort(self):
        """Stop all tasks, to not attempt to get data."""
        self.stop(abort=True)

    @staticmethod
    def toposort(deps, cost=None):
        """Topological sort. Arguments are:
        deps       Dictionary describing dependencies where a:[b,c] means "a
                    depends on b and c"
        cost       Optional dictionary of per-node cost values. This will be used
                    to sort independent graph branches by total cost.

        Examples::

            # Sort the following graph:
            #
            #   B ──┬─────> C <── D
            #       │       │
            #   E <─┴─> A <─┘
            #
            deps = {'a': ['b', 'c'], 'c': ['b', 'd'], 'e': ['b']}
            toposort(deps)
            => ['b', 'e', 'd', 'c', 'a']

            # This example is underspecified; there are several orders
            # that correctly satisfy the graph. However, we may use the
            # 'cost' argument to impose more constraints on the sort order.

            # Let each node have the following cost:
            cost = {'a': 0, 'b': 0, 'c': 1, 'e': 1, 'd': 3}

            # Then the total cost of following any node is its own cost plus
            # the cost of all nodes that follow it:
            #   A = cost[a]
            #   B = cost[b] + cost[c] + cost[e] + cost[a]
            #   C = cost[c] + cost[a]
            #   D = cost[d] + cost[c] + cost[a]
            #   E = cost[e]
            # If we sort independent branches such that the highest cost comes
            # first, the output is:
            toposort(deps, cost=cost)
            => ['d', 'b', 'c', 'e', 'a']
        """
        # copy deps and make sure all nodes have a key in deps
        deps0 = deps
        deps = {}
        for k, v in deps0.items():
            deps[k] = v[:]
            for k2 in v:
                if k2 not in deps:
                    deps[k2] = []

        # Compute total branch cost for each node
        key = None
        if cost is not None:
            order = Task.toposort(deps)
            allDeps = {n: set(n) for n in order}
            for n in order[::-1]:
                for n2 in deps.get(n, []):
                    allDeps[n2] |= allDeps.get(n, set())

            totalCost = {n: sum([cost.get(x, 0) for x in allDeps[n]]) for n in allDeps}
            key = lambda x: totalCost.get(x, 0)

        # compute weighted order
        order = []
        while len(deps) > 0:
            # find all nodes with no remaining dependencies
            ready = [k for k in deps if len(deps[k]) == 0]

            # If no nodes are ready, then there must be a cycle in the graph
            if len(ready) == 0:
                logger.error(f"Cyclic graph of dependencies: {deps}")
                raise HelpfulException(
                    "Cannot resolve requested device configure/start order.",
                    docs=["userGuide/configuration.html#devices-configuration"],
                )

            # sort by branch cost
            if key is not None:
                ready.sort(key=key, reverse=True)

            # add the highest-cost node to the order, then remove it from the
            # entire set of dependencies
            order.append(ready[0])
            del deps[ready[0]]
            for v in deps.values():
                try:
                    v.remove(ready[0])
                except ValueError:
                    pass

        return order


DOC_ROOT = 'http://acq4.org/documentation/'


class Documentation(Qt.QObject):
    def __init__(self):
        Qt.QObject.__init__(self)

    def show(self, label=None):
        if label is None:
            url = DOC_ROOT
        else:
            url = DOC_ROOT + label
        Qt.QDesktopServices.openUrl(Qt.QUrl(url))

    def quit(self):
        pass


class QtDocumentation(Qt.QObject):
    """Encapsulates documentation functionality.

    Note: this class is currently out of service in favor of 
    referencing online documentation instead.
    """

    def __init__(self):
        Qt.QObject.__init__(self)
        path = os.path.abspath(os.path.dirname(__file__))
        self.docFile = os.path.normpath(os.path.join(path, '..', 'documentation', 'build', 'qthelp', 'ACQ4.qhc'))

        self.process = Qt.QProcess()
        self.process.finished.connect(self.processFinished)

    def show(self, label=None):
        if self.process.state() == self.process.NotRunning:
            self.startProcess()
            if label is not None:
                Qt.QTimer.singleShot(2000, lambda: self.activateId(label))
                return
        if label is not None:
            self.activateId(label)

    def expandToc(self, n=2):
        self.write('expandToc %d\n' % n)

    def startProcess(self):
        self.process.start('assistant', ['-collectionFile', self.docFile, '-enableRemoteControl'])
        if not self.process.waitForStarted():
            output = str(self.process.readAllStandardError())
            raise Exception("Error starting documentation viewer:  " + output)
        Qt.QTimer.singleShot(1000, self.expandToc)

    def activateId(self, id):
        logger.info("activate:", id)
        self.show()
        self.write('activateIdentifier %s\n' % id)

    def activateKeyword(self, kwd):
        self.show()
        self.write('activateKeyword %s\n' % kwd)

    def write(self, data):
        ba = Qt.QByteArray(data)
        return self.process.write(ba)

    def quit(self):
        self.process.close()

    def processFinished(self):
        logger.info(f"Doc viewer exited: {self.process.exitCode()}")
        logger.info(str(self.process.readAllStandardError()))
