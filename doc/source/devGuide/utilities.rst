Key Utilities and Patterns
===========================

Interface System
----------------

Component discovery and capability declaration using ``acq4/Interfaces.py``:

.. code-block:: python

    # Register a component:
    self.dm.declareInterface(name, ['device'], self)

    # Discover components:
    if hasattr(obj, 'implements') and obj.implements('my_api'):
        # Safe to use API methods

DataManager
-----------

Handle-based file/directory access (thread-safe) using ``acq4/util/DataManager/``:

.. code-block:: python

    from acq4.util.DataManager import getDataManager, getDirHandle

    dm = getDataManager()
    dirHandle = dm.getDirHandle('/path/to/data')
    fileHandle = dirHandle['filename.ext']
    data = fileHandle.read()
    dirHandle.writeFile(data, 'output.ma')

Resource Locking
----------------

Prevent device conflicts using mutex locks (``acq4/util/Mutex.py``):

.. code-block:: python

    # Recommended context manager pattern:
    with device.reserved():
        device.doSomething()

    # Multiple device reservation:
    with manager.reserveDevices(['dev1', 'dev2'], block=True, timeout=20):
        # Safe to operate on dev1 and dev2

Manager Access
--------------

.. code-block:: python

    from acq4.Manager import getManager

    manager = getManager()  # Get current manager singleton
    # or often instances will keep a reference at `self.dm`

Task Execution
--------------

Tasks coordinate multi-device operations:

.. code-block:: python

    # Task creation:
    task = manager.createTask(cmd)
    task.execute()  # Run all device tasks
    result = task.getResult()

A task can also deliver partial results while it runs: give its protocol an ``'updateInterval'``
(seconds, e.g. ``cmd['protocol']['updateInterval'] = 0.1``) and register a handler with
``task.addPartialResultHandler(fn)`` before ``execute()``. Each handler is called as
``fn(result, changed)`` on a non-GUI thread with each device's partial result, whose
``settlement`` attribute says how much of it is settled; values past that are undefined. See
``Task.addPartialResultHandler`` for the handler rules and ``DeviceTask.partialResult`` for what a
partial result holds and how a device provides one. A ``Task`` runs once; create a new one for each
run.

A running task can be cut short and keep what it acquired with ``task.stopEarly()`` (from any
thread except a partial-result handler's). Every device result is cut to the samples acquired
before the stop, the same length for all channels of a DAQ device, outputs included; outputs return
to holding, the result is stored as usual, and ``getResult()`` returns it. ``result['protocol']``
gets ``'stoppedEarly'``, and when data were truncated also ``'stopTime'`` (when the stimulus
ended, as reported by the DAQ) and ``'numPtsAcquired'`` (``{DAQ device name: samples}``). A task
that has already finished is stopped normally. ``stopEarly()`` raises, before stopping anything,
unless every device task has ``supportsEarlyStop = True``, which says its ``getResult()`` stays
valid on a truncated run. ``DeviceTask`` defaults it to False; ``DAQGenericTask`` sets it, but turns
it off again in every subclass that does not set it in its own class body, so a subclass that adds
result data must opt in explicitly. Tasks that own acquisition timing (``NiDAQ``) also override
``DeviceTask.stopEarly()``, which the manager calls before any device's ``stop()``.

Dependency management relies on ``getConfigOrder()`` and ``getStartOrder()`` to declare task sequencing.

Data Formats and I/O
====================

MetaArray (Primary Data Format)
--------------------------------

.. code-block:: python

    from MetaArray import MetaArray as MA

    # Create with metadata:
    data = MA(array_data, info=[
        {'name': 'Time', 'units': 's', 'values': time_array},
        {'name': 'Channel', 'values': ['Voltage', 'Current']},
    ])

    # Access with named indexing:
    voltage = data['Channel', 'Voltage']

File Type System
----------------

Custom file handlers in ``acq4/filetypes/``:

* Each FileType declares ``extensions``, ``dataTypes``, and ``priority``
* Implements ``read(fileHandle)`` and ``write(data, dirHandle, fileName)``
* The system automatically selects appropriate handlers based on priority

Common Development Tasks
========================

When working with this codebase:

1. Follow existing patterns for adding new devices or modules.
2. Use the Interface system for component discovery.
3. For UI work, check existing modules for patterns and conventions.
4. Use device locking when extended operations require continuous hardware control.
5. Keep heavy processing off the Qt GUI thread; otherwise call ``Qt.QApplication.processEvents()`` in
   long loops.
6. Access data files through DataManager handles, not direct file operations.
7. Use unit constants from ``pyqtgraph.units``; store values in unscaled SI units.
8. DeviceTask lifecycle: configure → start → isDone → getResult (with partialResult while running,
   if the protocol has an updateInterval; ``Task.stopEarly()`` calls stopEarly, then stop, before
   getResult).
