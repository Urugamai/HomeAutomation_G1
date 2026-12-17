import datetime

from libraries.chart_history import climate_samples, power_samples
from libraries.history_log import HistoryLog, aggregate, read_records


def _range(now, hours=24):
    return now - datetime.timedelta(hours=hours), now + datetime.timedelta(minutes=1)


def test_record_rate_limits_per_key_unless_forced(tmp_path):
    log = HistoryLog("power", tmp_path, min_interval=60)

    assert log.record({"power_kw": 1.0}, timestamp=1_000_000)
    assert not log.record({"power_kw": 2.0}, timestamp=1_000_030)
    assert log.record({"power_kw": 3.0}, timestamp=1_000_031, force=True)
    assert log.record({"temperature": 20.0}, key="living", timestamp=1_000_032)


def test_history_is_kept_beyond_a_day_and_none_values_are_dropped(tmp_path):
    log = HistoryLog("power", tmp_path, min_interval=0)
    now = datetime.datetime.now().replace(microsecond=0)
    old = now - datetime.timedelta(days=400)
    log.record({"power_kw": 1.0, "solar_kw": None}, timestamp=old.timestamp())
    log.record({"power_kw": 2.0}, timestamp=now.timestamp())

    everything = read_records("power", old - datetime.timedelta(days=1), now, tmp_path)

    assert [record["power_kw"] for record in everything] == [1.0, 2.0]
    assert "solar_kw" not in everything[0]
    assert len(read_records("power", *_range(now), tmp_path)) == 1


def test_read_skips_partial_trailing_line(tmp_path):
    log = HistoryLog("power", tmp_path, min_interval=0)
    now = datetime.datetime.now()
    log.record({"power_kw": 1.0}, timestamp=now.timestamp())
    with next(log.directory.glob("*.jsonl")).open("a", encoding="utf-8") as handle:
        handle.write('{"t": 12')

    assert len(read_records("power", *_range(now), tmp_path)) == 1


def test_power_samples_use_chart_tuple_layout(tmp_path):
    now = datetime.datetime.now().replace(microsecond=0)
    HistoryLog("power", tmp_path).record(
        {"power_kw": 2.0, "solar_kw": 1.25, "grid_kw": 0.5, "battery_kw": -0.75},
        timestamp=now.timestamp(),
    )

    assert power_samples(*_range(now), tmp_path) == [(now, 2.0, 1.25, 0.5, -0.75)]


def test_climate_samples_merge_sensors_with_held_hvac_state(tmp_path):
    now = datetime.datetime.now().replace(microsecond=0)
    base = now.timestamp() - 600
    environment = HistoryLog("environment", tmp_path, min_interval=0)
    hvac = HistoryLog("hvac", tmp_path, min_interval=0)
    environment.record({"source": "living", "temperature": 21.5}, timestamp=base)
    environment.record({"source": "Ecowitt", "temperature": 14.2}, timestamp=base)
    hvac.record(
        {"heating_setpoint": 20.0, "cooling_setpoint": 24.0, "cooler_on": True},
        timestamp=base + 1,
    )
    environment.record({"source": "living", "temperature": 22.0}, timestamp=base + 300)

    first, second = climate_samples(*_range(now), tmp_path)

    assert first["indoor_temperatures"] == {"living": 21.5}
    assert first["outdoor_temperature"] == 14.2
    assert (first["heating_setpoint"], first["cooling_setpoint"]) == (20.0, 24.0)
    assert first["cooler_on"] and not first["heater_on"]
    assert second["indoor_temperatures"] == {"living": 22.0}
    assert second["cooler_on"]


def test_aggregate_averages_numbers_per_bucket_and_source():
    records = [
        {"t": 0.0, "source": "a", "temperature": 10.0, "fan": True},
        {"t": 30.0, "source": "a", "temperature": 20.0, "fan": False},
        {"t": 30.0, "source": "b", "temperature": 30.0},
        {"t": 3600.0, "source": "a", "temperature": 40.0},
    ]

    result = aggregate(records, 3600)

    assert [(r["t"], r["source"], r["temperature"]) for r in result] == [
        (0.0, "a", 15.0),
        (0.0, "b", 30.0),
        (3600.0, "a", 40.0),
    ]
    assert result[0]["fan"] is False
