#!/usr/bin/env python3
"""Record a TriSonica serial stream and its device metadata without losing raw data.

Default: temporarily enable every available output field, log until Ctrl+C,
then restore the original output selection. No settings are written to flash.
Requires Python 3.10+ and pyserial. See README.txt for usage and CSV details.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    raise SystemExit("Install the serial library first: python3 -m pip install pyserial")


DEFAULT_BAUD = 115200
BASE_DIRECTORY = Path(__file__).resolve().parent
DESCRIPTIONS = {
    "IDTag": "sensor_id", "S": "wind_speed_3d", "S2D": "wind_speed_2d",
    "D": "wind_direction_horizontal", "DV": "wind_direction_vertical",
    "U": "wind_u", "V": "wind_v", "W": "wind_w", "T": "sonic_temperature",
    "Cs": "speed_of_sound", "RHTemp": "humidity_sensor_temperature",
    "RH": "humidity_sensor_relative_humidity", "H": "relative_humidity",
    "DP": "dew_point", "PTemp": "pressure_sensor_temperature", "P": "pressure",
    "Density": "air_density", "LevelX": "accelerometer_x",
    "LevelY": "accelerometer_y", "LevelZ": "accelerometer_z",
    "Pitch": "pitch", "Roll": "roll", "CTemp": "compass_temperature",
    "MagX": "magnetometer_x", "MagY": "magnetometer_y", "MagZ": "magnetometer_z",
    "Heading": "magnetic_heading", "TrueHead": "true_heading",
    "Status": "sensor_status", "RG": "rain_gauge_count", "CSum": "checksum",
}
UNIT_SUFFIXES = {"m/s": "m_s", "C": "degC", "F": "degF", "Degrees": "deg",
                 "%": "percent", "kg/m^3": "kg_m3", "lb/ft^3": "lb_ft3"}
HOST_COLUMNS = ["record_number", "received_at_utc", "received_at_local",
                "elapsed_seconds", "record_type"]
AUDIT_COLUMNS = ["sensor_error_fields", "missing_fields", "unparsed_text",
                 "raw_text", "raw_hex"]
# LI-550 3.1.2 has extra outputs that even expert display omits. Their units
# are not reported, so retain the sensor labels without unit assumptions.
DIAGNOSTIC_TAGS = ("U1", "U2", "V1", "V2", "W1", "W2", "CT")
PROMPT = re.compile(rb"(?:^|[\r\n])>\s*$")
NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")


def parse_display(response: str) -> list[dict]:
    """Use the device's actual names, tags, enabled flags and units."""
    fields = []
    for line in response.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 7 or cells[0] == "Name":
            continue
        name, description, tagged, tag, decimals, enabled, unit = cells
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
            continue
        column = DESCRIPTIONS.get(name, slug(name).lower())
        if unit:
            column += "_" + UNIT_SUFFIXES.get(unit, slug(unit))
        fields.append(dict(name=name, description=description, tagged=tagged.lower() == "yes",
                           tag=tag, decimals=decimals, enabled=enabled.lower() == "yes",
                           unit=unit, column=column))
    if len(fields) < 6 or not {"U", "V", "W"}.issubset(f["name"] for f in fields):
        raise RuntimeError("Could not read a TriSonica display table; see the metadata transcript.")
    if len({f["column"] for f in fields}) != len(fields):
        raise RuntimeError("The sensor reported duplicate CSV column names.")
    return fields


class CommandSession:
    """Bounded command exchanges, with the full response retained for the log."""

    def __init__(self, port, metadata):
        self.port = port
        self.metadata = metadata
        self.in_command_mode = False

    def until_prompt(self, label: str, timeout: float = 4) -> str:
        received = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            received.extend(self.port.read(min(self.port.in_waiting or 1, 65536)))
            if PROMPT.search(received):
                break
        text = received.decode("ascii", errors="backslashreplace")
        self.metadata["command_transcript"].append({"time_utc": utc_now(),
                                                    "command": label, "response": text})
        if not PROMPT.search(received):
            raise RuntimeError(f"Sensor did not return a command prompt for {label!r}.")
        return text

    def enter(self):
        # Mark first so cleanup attempts to resume sampling even after a timeout.
        self.in_command_mode = True
        self.port.write(b"\x03")
        self.port.flush()
        self.until_prompt("<enter command mode>")

    def command(self, text: str) -> str:
        # This firmware treats LF as a literal CTRL+J in command mode.
        self.port.write((text + "\r").encode("ascii"))
        self.port.flush()
        return self.until_prompt(text)

    def resume(self):
        self.port.write(b"exit\r")
        self.port.flush()
        self.in_command_mode = False


class RecordParser:
    def __init__(self, fields: list[dict]):
        self.active = [f for f in fields if f["enabled"] and f["name"] != "IDTag"]
        self.extra_fields = []
        if any(f["name"] == "Status" for f in self.active):
            existing_tags = {f["tag"] for f in self.active}
            self.extra_fields = [dict(name=f"diagnostic_{tag}", tag=tag,
                                      column=f"diagnostic_{tag}", unit="",
                                      description="Additional value in status output; units unspecified",
                                      enabled=True, tagged=True, optional=True)
                                 for tag in DIAGNOSTIC_TAGS if tag not in existing_tags]
        self.active += self.extra_fields
        if any(not f["tagged"] or not f["tag"] for f in self.active):
            raise RuntimeError("Some enabled measurements have no usable tags.")
        self.by_tag = {f["tag"]: f for f in self.active}
        if len(self.by_tag) != len(self.active):
            raise RuntimeError("Sensor tags are not unique; give each measurement a unique tag.")
        tags = "|".join(re.escape(tag) for tag in sorted(self.by_tag, key=len, reverse=True))
        # Supports the documented space and colon/comma formats. Unexpected text
        # remains visible in unparsed_text and the exact bytes remain in raw_hex.
        self.pattern = re.compile(r"(?<![A-Za-z0-9_])(?P<tag>" + tags +
                                  r")(?=[\s:=])[\s:=]*")

    def parse(self, raw: bytes, complete: bool = True) -> dict:
        text = raw.rstrip(b"\r\n").decode("ascii", errors="backslashreplace")
        row = {"raw_text": text, "raw_hex": raw.hex()}
        errors, duplicate, nonnumeric, seen = [], False, False, set()
        matches = list(self.pattern.finditer(text))
        leftovers = [text[:matches[0].start()]] if matches else [text]
        for index, match in enumerate(matches):
            tag = match["tag"]
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            value = text[match.end():end].strip(" \t\r\n,;|")
            field = self.by_tag[tag]
            duplicate |= tag in seen
            seen.add(tag)
            row[field["column"]] = value  # Preserve transmitted precision and error codes.
            if field["name"] not in {"Status", "CSum"} and not NUMBER.fullmatch(value):
                nonnumeric = True
                leftovers.append(tag + " " + value)
            if field["name"] == "CSum" and not re.fullmatch(r"(?:0[xX])?[0-9A-Fa-f]+", value):
                nonnumeric = True
                leftovers.append(tag + " " + value)
            if field["name"] in {"S", "S2D", "U", "V", "W", "T", "Cs", "RHTemp",
                                  "RH", "H", "DP", "PTemp", "P", "Density"} and re.fullmatch(r"-99\.\d+", value):
                errors.append(field["column"])
        row["unparsed_text"] = " ".join(s.strip(" \t,;|:=") for s in leftovers
                                           if s.strip(" \t,;|:="))
        missing = [f["column"] for f in self.active if f["tag"] not in seen and not f.get("optional")]
        row["missing_fields"] = ";".join(missing)
        row["sensor_error_fields"] = ";".join(errors)
        if not complete:
            row["record_type"] = "partial"
        elif not seen:
            row["record_type"] = "unparsed"
        elif missing or duplicate or nonnumeric:
            row["record_type"] = "incomplete_or_malformed"
        else:
            row["record_type"] = "measurement_with_extra_text" if row["unparsed_text"] else "measurement"
        return row


def choose_port(requested: str | None) -> str:
    if requested:
        return requested
    candidates = [p for p in list_ports.comports() if p.vid is not None]
    if len(candidates) != 1:
        raise RuntimeError("Specify --port: found " + str(len(candidates)) +
                           " USB serial ports. Use --list-ports to see them.")
    # Prefer the stable cable identifier on Linux, where available.
    for path in sorted(Path("/dev/serial/by-id").glob("*")):
        if path.resolve() == Path(candidates[0].device).resolve():
            return str(path)
    return candidates[0].device


def save_metadata(path: Path, metadata: dict):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(metadata, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def restore_settings(session: CommandSession, original: list[dict], hidden_flags: dict):
    if not session.in_command_mode:
        session.enter()
    current = {f["name"]: f for f in parse_display(session.command("display"))}
    for previous in original:
        now = current.get(previous["name"])
        if now is None:
            raise RuntimeError("A field disappeared from the display table during recording.")
        for key, on, off in (("enabled", "show", "hide"), ("tagged", "tag", "untag")):
            if now[key] != previous[key]:
                session.command(f"{on if previous[key] else off} {previous['name']}")
    # show all also changes outputs absent from the display table. Their names
    # match the tags on this instrument. Restore their initial stream presence.
    for name, enabled in hidden_flags.items():
        session.command(f"{'show' if enabled else 'hide'} {name}")
    restored = parse_display(session.command("display"))
    flags = lambda fields: {f["name"]: (f["enabled"], f["tagged"]) for f in fields}
    if flags(restored) != flags(original):
        raise RuntimeError("The sensor did not restore every original display setting.")


def collect(args) -> int:
    port_name = choose_port(args.port)
    local_zone = ZoneInfo(args.timezone)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    output = (args.output or BASE_DIRECTORY / "data" / f"trisonic_{stamp}.csv").resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    metadata_path = output.with_suffix(".metadata.json")
    if output.exists() or metadata_path.exists():
        raise RuntimeError("Output already exists; choose a new filename to protect existing data.")
    metadata = {"logger_version": "1.0", "started_at_utc": utc_now(),
                "csv_file": str(output), "port": port_name, "baud": args.baud,
                "serial_format": "8N1, no flow control", "local_timezone": args.timezone,
                "requested_duration_seconds": args.duration,
                "all_fields_requested": not args.keep_current_fields,
                "timestamp_meaning": "Laptop receive time; not sensor measurement time.",
                "command_transcript": [], "status": "starting"}
    # Reserve the metadata name, just as CSV uses exclusive creation below.
    with metadata_path.open("x", encoding="utf-8") as handle:
        json.dump(metadata, handle, indent=2)
    sensor = None
    session = None
    original = []
    hidden_flags = {}
    changed = False
    expert_changed = False
    count = measurements = error_count = 0
    stop = False
    exit_code = 0

    def request_stop(signum, frame):
        nonlocal stop
        stop = True

    old_handlers = {sig: signal.signal(sig, request_stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        options = {"exclusive": True} if os.name == "posix" else {}
        sensor = serial.Serial(port_name, args.baud, timeout=0.2, write_timeout=2,
                               bytesize=serial.EIGHTBITS, parity=serial.PARITY_NONE,
                               stopbits=serial.STOPBITS_ONE, xonxoff=False,
                               rtscts=False, dsrdtr=False, **options)
        initial = bytearray()
        initial_deadline = time.monotonic() + args.silence_timeout
        while initial.count(b"\n") < 2 and time.monotonic() < initial_deadline and not stop:
            initial.extend(sensor.read(min(sensor.in_waiting or 1, 65536)))
            if len(initial) > 131072:
                break
        metadata["initial_stream_hex"] = initial.hex()
        if initial.count(b"\n") < 2:
            raise RuntimeError("Could not read two initial sensor lines; check baud rate and sampling mode.")
        initial_sample = bytes(initial).split(b"\n")[1].decode("ascii", errors="backslashreplace")
        metadata["initial_sample"] = initial_sample
        hidden_flags = {tag: bool(re.search(r"(?<![A-Za-z0-9_])" + tag + r"(?=[\s:=])", initial_sample))
                        for tag in DIAGNOSTIC_TAGS}
        metadata["original_extra_output_flags"] = hidden_flags
        session = CommandSession(sensor, metadata)
        session.enter()
        version = session.command("version")
        if "trisonica" not in version.lower():
            raise RuntimeError("The connected device did not identify itself as a TriSonica.")
        metadata["device_version"] = version
        # Expert display exposes Status, RG and CSum, which show all also enables.
        # Read their original flags BEFORE changing the output selection.
        help_text = session.command("help")
        metadata["expert_mode_originally_enabled"] = bool(re.search(r"(?m)^\s*paramdelim\b", help_text))
        if not metadata["expert_mode_originally_enabled"]:
            expert_changed = True
            session.command("expert enable")
        original = parse_display(session.command("display"))
        metadata["original_fields"] = original
        for command in ("outputrate", "trisonicaid", "diagnostic"):
            metadata[command] = session.command(command)
        save_metadata(metadata_path, metadata)
        changed = True  # Restore even if a configuration command is interrupted.
        if not args.keep_current_fields:
            session.command("show all")
        # Tag only listed fields: tag all would also change undocumented flags.
        for field in original:
            if not field["tagged"]:
                session.command(f"tag {field['name']}")
        fields = parse_display(session.command("display"))
        if not args.keep_current_fields and any(not f["enabled"] for f in fields if f["name"] != "IDTag"):
            raise RuntimeError("The sensor did not enable every available measurement.")
        metadata["recorded_fields"] = fields
        parser = RecordParser(fields)
        metadata["additional_status_fields"] = parser.extra_fields
        columns = HOST_COLUMNS + [f["column"] for f in fields + parser.extra_fields] + AUDIT_COLUMNS
        metadata["csv_columns"] = columns
        metadata["status"] = "recording"
        save_metadata(metadata_path, metadata)
        print(f"Connected: {port_name} at {args.baud} baud")
        print(f"Recording {len(parser.active)} measurement fields.")
        print(f"CSV: {output}\nDevice details: {metadata_path}")
        print("Press Ctrl+C to stop and save. Original output settings are restored on exit.", flush=True)
        with output.open("x", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            handle.flush()
            buffer = bytearray()
            start = last_data = last_sync = last_report = time.monotonic()
            deadline = start + args.duration if args.duration else math.inf

            def write_record(raw: bytes, complete: bool = True):
                nonlocal count, measurements, error_count
                count += 1
                now = datetime.now(timezone.utc)
                row = parser.parse(raw, complete)
                row.update(record_number=count, received_at_utc=now.isoformat(timespec="microseconds"),
                           received_at_local=now.astimezone(local_zone).isoformat(timespec="microseconds"),
                           elapsed_seconds=f"{time.monotonic() - start:.6f}")
                # IDTag is user text, often empty, and is also saved in metadata.
                id_match = re.search(r"TriSonica User ID is ([^\r\n]*)", metadata["trisonicaid"])
                if id_match and id_match[1].strip():
                    row["sensor_id"] = id_match[1].strip()
                writer.writerow(row)
                handle.flush()
                measurements += row["record_type"].startswith("measurement")
                error_count += bool(row["sensor_error_fields"])

            session.resume()
            try:
                while not stop and time.monotonic() < deadline:
                    data = sensor.read(min(sensor.in_waiting or 1, 65536))
                    if data:
                        last_data = time.monotonic()
                        buffer.extend(data)
                        while b"\n" in buffer:
                            end = buffer.index(b"\n") + 1
                            write_record(bytes(buffer[:end]))
                            del buffer[:end]
                        if len(buffer) >= 65536:
                            write_record(bytes(buffer), complete=False)
                            buffer.clear()
                    now = time.monotonic()
                    if now - last_sync >= 1:
                        os.fsync(handle.fileno())
                        last_sync = now
                    if now - last_report >= 5:
                        print(f"Saved {measurements} complete measurements; {count} total records.", flush=True)
                        last_report = now
                    if now - last_data > args.silence_timeout:
                        raise RuntimeError(f"No serial data for {args.silence_timeout:g} seconds; check sensor power/cable.")
            finally:
                if buffer:
                    write_record(bytes(buffer), complete=False)
                handle.flush()
                os.fsync(handle.fileno())
        metadata["status"] = "stopped" if stop else "completed"
        if measurements == 0:
            raise RuntimeError("No complete measurements parsed. Original received bytes are saved in the CSV.")
    except (serial.SerialException, OSError, RuntimeError, ValueError) as exc:
        metadata["status"] = "error"
        metadata["error"] = str(exc)
        print(f"Recording error: {exc}", file=sys.stderr)
        exit_code = 1
    finally:
        if session and sensor and sensor.is_open:
            try:
                if changed and original:
                    restore_settings(session, original, hidden_flags)
                    metadata["original_settings_restored"] = True
                if expert_changed:
                    if not session.in_command_mode:
                        session.enter()
                    session.command("expert disable")
            except (serial.SerialException, OSError, RuntimeError) as exc:
                metadata["original_settings_restored"] = False
                metadata["restore_error"] = str(exc)
                print(f"Could not restore output settings: {exc}", file=sys.stderr)
                print("No settings were written to flash. Reconnect power to reload saved settings.", file=sys.stderr)
                exit_code = 1
            finally:
                try:
                    if session.in_command_mode:
                        session.resume()
                except (serial.SerialException, OSError) as exc:
                    metadata["resume_error"] = str(exc)
                    exit_code = 1
                sensor.close()
        elif sensor and sensor.is_open:
            sensor.close()
        metadata.update(ended_at_utc=utc_now(), records=count, complete_measurements=measurements,
                        records_with_sensor_errors=error_count, exit_code=exit_code)
        try:
            save_metadata(metadata_path, metadata)
        finally:
            for sig, handler in old_handlers.items():
                signal.signal(sig, handler)
        print(f"Saved {measurements} complete measurements ({count} total records).")
        if output.exists():
            print(f"CSV: {output}")
    return exit_code


def positive_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return number


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", help="Serial port, e.g. /dev/ttyUSB0 or COM3; auto-detects a single USB adapter")
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUD, help="Sensor baud rate (default: 115200)")
    parser.add_argument("--duration", type=positive_number, help="Recording time in seconds; default: until Ctrl+C")
    parser.add_argument("--output", type=Path, help="New CSV filename; default: data/trisonic_<UTC timestamp>.csv")
    parser.add_argument("--timezone", default="Australia/Sydney", help="Timezone for local timestamps")
    parser.add_argument("--silence-timeout", type=positive_number, default=30, help="Stop after this many seconds with no bytes")
    parser.add_argument("--keep-current-fields", action="store_true", help="Record only currently enabled measurements")
    parser.add_argument("--list-ports", action="store_true", help="List serial ports and exit")
    args = parser.parse_args()
    if args.list_ports:
        for port in sorted(list_ports.comports(), key=lambda p: p.device):
            print(f"{port.device}: {port.description} [{port.hwid}]")
        return 0
    try:
        return collect(args)
    except (OSError, RuntimeError, ValueError, ZoneInfoNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
