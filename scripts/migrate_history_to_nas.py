#!/usr/bin/env python3
"""Copy the old UI-owned 24 hour chart files into the NAS history series.

Converts ``home_power_history.json`` to the ``power`` series and
``home_climate_history.json`` to the ``environment`` and ``hvac`` series, using the
same daily JSONL layout the daemons write. The old files are left untouched and
samples already present are skipped, so the script is safe to run more than once.
Run it before starting the new daemons.

Usage: python scripts/migrate_history_to_nas.py [--source-dir /mnt/WatsonHome]
           [--root /mnt/WatsonHome/history] [--dry-run]
"""
import argparse
import datetime
import json
import sys
from pathlib import Path

project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from libraries.history_log import HISTORY_ROOT, HistoryLog, read_records

SOURCE_DIR = Path("/mnt/WatsonHome")
POWER_FILE = "home_power_history.json"
CLIMATE_FILE = "home_climate_history.json"
OUTDOOR_SOURCE = "Ecowitt"


def _load_samples(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"{path}: not found, skipped")
        return []
    except (OSError, ValueError) as exc:
        print(f"{path}: unreadable ({exc}), skipped")
        return []
    samples = payload.get("samples") if isinstance(payload, dict) else None
    return samples if isinstance(samples, list) else []


def _timestamp(sample):
    try:
        return datetime.datetime.fromisoformat(sample["timestamp"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def power_records(samples):
    for sample in samples:
        timestamp = _timestamp(sample) if isinstance(sample, dict) else None
        power = _number(sample.get("power_kw")) if timestamp is not None else None
        if power is None:
            continue
        fields = {"power_kw": power}
        for name in ("solar_kw", "grid_kw", "battery_kw"):
            fields[name] = _number(sample.get(name))
        yield "power", timestamp, fields


def climate_records(samples):
    for sample in samples:
        timestamp = _timestamp(sample) if isinstance(sample, dict) else None
        if timestamp is None:
            continue
        indoor = sample.get("indoor_temperatures")
        for source, value in (indoor if isinstance(indoor, dict) else {}).items():
            if _number(value) is not None:
                yield "environment", timestamp, {"source": source, "temperature": float(value)}
        outdoor = _number(sample.get("outdoor_temperature"))
        if outdoor is not None:
            yield "environment", timestamp, {"source": OUTDOOR_SOURCE, "outside_temp": outdoor}
        heating = _number(sample.get("heating_setpoint"))
        cooling = _number(sample.get("cooling_setpoint"))
        if heating is not None and cooling is not None:
            yield "hvac", timestamp, {
                "heating_setpoint": heating,
                "cooling_setpoint": cooling,
                "heater_on": bool(sample.get("heater_on")),
                "cooler_on": bool(sample.get("cooler_on")),
                "fan_on": bool(sample.get("fan_on")),
            }


def migrate(source_dir, root, dry_run=False):
    """Returns {series: records written}."""
    records = list(power_records(_load_samples(Path(source_dir) / POWER_FILE)))
    records += climate_records(_load_samples(Path(source_dir) / CLIMATE_FILE))

    existing = {}
    for series in {series for series, _, _ in records}:
        times = [timestamp for name, timestamp, _ in records if name == series]
        pad = datetime.timedelta(seconds=1)  # stored times are rounded to 0.1s
        found = read_records(
            series,
            datetime.datetime.fromtimestamp(min(times)) - pad,
            datetime.datetime.fromtimestamp(max(times)) + pad,
            root,
        )
        existing[series] = {(round(r["t"], 1), r.get("source")) for r in found}

    logs = {}
    written = {}
    for series, timestamp, fields in sorted(records, key=lambda item: item[1]):
        key = (round(timestamp, 1), fields.get("source"))
        if key in existing[series]:
            continue
        existing[series].add(key)
        if not dry_run:
            log = logs.setdefault(series, HistoryLog(series, root))
            if not log.record(fields, force=True, timestamp=timestamp):
                raise SystemExit(f"Could not write to {root}; is the NAS mounted?")
        written[series] = written.get(series, 0) + 1
    return written


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source-dir", default=str(SOURCE_DIR))
    parser.add_argument("--root", default=str(HISTORY_ROOT))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    written = migrate(args.source_dir, args.root, args.dry_run)
    verb = "would write" if args.dry_run else "wrote"
    for series, count in sorted(written.items()):
        print(f"{series}: {verb} {count} records")
    if not written:
        print("Nothing to migrate")


if __name__ == "__main__":
    main()
