import datetime
import json

from libraries.chart_history import climate_samples, power_samples
from scripts.migrate_history_to_nas import migrate


def _write_old_files(source, now):
    stamp = (now - datetime.timedelta(minutes=5)).isoformat()
    (source / "home_power_history.json").write_text(
        json.dumps({"samples": [
            {"timestamp": stamp, "power_kw": 2.5, "solar_kw": 1.0, "grid_kw": 0.5, "battery_kw": -1.0},
            {"timestamp": "bad", "power_kw": 1},
        ]}),
        encoding="utf-8",
    )
    (source / "home_climate_history.json").write_text(
        json.dumps({"samples": [{
            "timestamp": stamp,
            "indoor_temperatures": {"living": 21.5},
            "outdoor_temperature": 14.0,
            "heating_setpoint": 20.0,
            "cooling_setpoint": 24.0,
            "heater_on": False,
            "cooler_on": True,
            "fan_on": True,
        }]}),
        encoding="utf-8",
    )


def test_migration_converts_old_files_and_is_idempotent(tmp_path):
    now = datetime.datetime.now()
    source, root = tmp_path / "old", tmp_path / "history"
    source.mkdir()
    _write_old_files(source, now)
    start, end = now - datetime.timedelta(hours=1), now

    first = migrate(source, root)
    second = migrate(source, root)

    assert first == {"power": 1, "environment": 2, "hvac": 1}
    assert second == {}
    power = power_samples(start, end, root)
    assert [(round(s[1], 1), s[2], s[3], s[4]) for s in power] == [(2.5, 1.0, 0.5, -1.0)]
    climate = climate_samples(start, end, root)
    assert len(climate) == 1
    assert climate[0]["indoor_temperatures"] == {"living": 21.5}
    assert climate[0]["outdoor_temperature"] == 14.0
    assert climate[0]["cooler_on"] is True


def test_dry_run_writes_nothing_and_missing_files_are_skipped(tmp_path):
    source, root = tmp_path / "old", tmp_path / "history"
    source.mkdir()
    assert migrate(source, root) == {}
    _write_old_files(source, datetime.datetime.now())

    assert migrate(source, root, dry_run=True)["power"] == 1
    assert not root.exists()
