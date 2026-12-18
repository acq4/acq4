.. _userDevicesWaterSensor:

Water Sensor
============

.. currentmodule:: acq4.devices.WaterSensor

.. autoclass:: WaterSensor
    :members:
    :show-inheritance:

Detects water contact from an analog input channel. Water acts as a ground, so the 60 Hz line noise
on the channel disappears when the sensor is wet.

Configuration
-------------

Example configuration::

    WaterSensor:
        driver: 'WaterSensor'
        channel:
            device: 'NiDAQ'
            channel: '/Dev1/ai0'
            type: 'ai'
            mode: 'nrse'
        interval: 5.0
        threshold: 2.5

* ``channel``: DAQ analog input configuration (required).
* ``interval``: polling interval in seconds (default 5.0).
* ``threshold``: voltage in volts (default 2.5); water is detected when the measured voltage is below it.

Features
--------

* Checks once at startup, then periodically in a background thread.
* ``waterDetected(refresh=False)`` returns the last result (True, False, or None if never checked);
  ``refresh=True`` re-runs detection.
* ``sigWaterDetectionChanged(device, waterDetected)`` is emitted when the state changes.
* Device rack widget with a status display and a live signal window.

Dependencies
------------

* A :doc:`DAQ device <NiDAQDevice>` with an analog input
