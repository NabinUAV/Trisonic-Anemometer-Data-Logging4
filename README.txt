TriSonica anemometer CSV logger
==============================

Start recording on this laptop:

    cd "/home/nabin/Downloads/Wind DATA collection"
    python3 collect_trisonic.py

Press Ctrl+C to stop, finish saving, and restore the sensor's original output
selection. Each run creates a NEW CSV and matching .metadata.json in the data
folder beside the script. Existing output files are never overwritten.

Record for a specified time (seconds):

    python3 collect_trisonic.py --duration 60

Choose a port and filename:

    python3 collect_trisonic.py --port /dev/ttyUSB0 --output data/experiment_01.csv

See connected serial ports:

    python3 collect_trisonic.py --list-ports

The connected instrument was identified on 9 December 2026 as an LI-COR LI-550
TriSonica Mini Weather Station EIA232, serial F01321, firmware 3.1.2. It streams
at 5 Hz using 115200 baud, 8 data bits, no parity, one stop bit, no flow control.
USB adapter: FTDI USB-RS232 Cable, serial AV0L2LFN, currently /dev/ttyUSB0.
Python 3 and pyserial are already installed on this laptop.

What is recorded
----------------

The logger asks the instrument for its actual available fields and units. By
default it enables and tags every available output field for this recording.
On this instrument the 27 environmental and orientation fields are:

  - 3D and horizontal (2D) wind speeds; horizontal and vertical wind directions
  - U, V and W wind components
  - Sonic temperature and speed of sound
  - Humidity sensor temperature and humidity; reported humidity and dew point
  - Pressure sensor temperature, pressure and air density
  - Accelerometer X/Y/Z, pitch and roll
  - Compass temperature, magnetometer X/Y/Z, magnetic and true headings

The logger also reads the expert display list and includes sensor status,
rain gauge count and checksum. The additional U1, U2, V1, V2, W1, W2 and CT
diagnostic outputs have separate diagnostic_* columns.
Their units are not supplied by the device table and are left unspecified.
The status string itself is preserved, including its flags and codes.

An actual 10-second recording is saved as data/trisonic_sample.csv. It contains
49 complete samples with all 37 values, plus preserved startup/partial records.
Timed stopping and Ctrl+C were both checked against this connected instrument,
including return to its original 11-field stream. Recording is not left running.

Additional fields exposed by another compatible firmware's display table are
included automatically. The user-configured sensor ID is included if set.
The factory serial number, firmware, output rate, initial diagnostic report,
and field definitions/units are in the matching .metadata.json file.

Each CSV row includes a record number, UTC and Australia/Sydney receive times,
elapsed seconds, all available measurement columns, and:

  record_type          measurement, measurement_with_extra_text, partial,
                       incomplete_or_malformed, or unparsed
  sensor_error_fields  Fields containing a transmitted -99.xx error code
  missing_fields       Expected fields not found in this record
  unparsed_text        Text not interpreted as a known measurement
  raw_text             Original message, without its final line ending
  raw_hex              Exact received bytes, including the line ending, in hex

raw_hex preserves every byte read during the recording, even when a message
cannot be parsed. Command responses before and after recording are saved in
the metadata transcript. Startup text, incomplete records at stop, and error
values remain visible; they are never silently discarded or replaced by zero.
Filter record_type to measurement/measurement_with_extra_text for analysis,
and check sensor_error_fields before treating measurements as valid.

Column unit suffixes come from the instrument's current configuration; values
are not converted or rounded by the logger. Blank fields mean no value was
provided. Units absent from the device's table are left unspecified. An error
code is preserved verbatim. A checksum, if emitted, is recorded but not verified.
True heading depends on the sensor's configured magnetic declination.

Times are laptop receive times, not sensor-generated sample timestamps. USB
buffering can deliver multiple measurements together. The laptop's clock must
be correct for accurate absolute time. The sensor's output rate is unchanged.

Configuration and saving
------------------------

At startup the logger briefly pauses sampling to read device information and
enable the outputs. On normal completion, Ctrl+C, or a handled error, it
restores the original enabled/tagged flags, restores basic/expert command mode,
and resumes the original stream.
It does not change units, calibration, baud rate or output rate, and never
sends nvwrite. An abrupt kill, unplugging or power loss can prevent restoration;
power cycling the instrument reloads its previously saved flash configuration.

Use --keep-current-fields to retain the existing selection of measurements
during recording. Tags are temporarily enabled so values can be identified.
This version expects the TriSonica text command interface and tagged output
using spaces or colon/comma separators. Other text is preserved as raw data.
Restoration of the seven additional diagnostic outputs uses their standard tags
in the initial stream; custom or untagged diagnostic layouts are not supported
for automatic restoration. The connected sensor uses the standard tags.

CSV data is flushed after each row and synced to disk about once per second.
The laptop must stay awake while recording. Only one program should access
the serial port at a time. If unplugged, the logger stops with an error and
preserves already saved data; reconnect and start a new recording. The default
silence timeout is 30 seconds; use --silence-timeout for a slower stream.

Installing elsewhere
--------------------

Requires Python 3.10 or newer. Install the dependency in a virtual environment:

    python3 -m venv .venv
    .venv/bin/python -m pip install -r requirements.txt
    .venv/bin/python collect_trisonic.py

On Windows, use the corresponding Python executable and --port COM3 (replace
COM3 with the actual port). If timezone data is missing, install tzdata too.
On Linux, the user needs serial-device access (normally the dialout group).
The account on this laptop already has that access.

Manufacturer references
-----------------------

Serial settings, fields, error codes and data formats:
https://www.licor.com/support/LI-550/topics/connecting.html

Device configuration commands and volatile versus saved settings:
https://www.licor.com/support/LI-550/topics/configuring-command-line.html
