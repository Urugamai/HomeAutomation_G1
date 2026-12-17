"""Turns the NAS history written by the daemons into the samples the charts draw."""
import datetime

from libraries.environment_metrics import OUTDOOR_ECOWITT_SOURCE, temperature_value
from libraries.history_log import read_records

POWER_SERIES = "power"
ENVIRONMENT_SERIES = "environment"
HVAC_SERIES = "hvac"
CHARGER_SERIES = "charger"
CLIMATE_BUCKET_SECONDS = 60


def _local(timestamp):
    return datetime.datetime.fromtimestamp(timestamp)


def power_samples(start, end, root=None):
    """[(time, house_kw, solar_kw, grid_kw, battery_kw)] written by the Sigen daemon."""
    return [
        (
            _local(record["t"]),
            float(record["power_kw"]),
            record.get("solar_kw"),
            record.get("grid_kw"),
            record.get("battery_kw"),
        )
        for record in read_records(POWER_SERIES, start, end, root)
        if "power_kw" in record
    ]


def climate_samples(start, end, root=None):
    """Merges sensor readings and HVAC state into one sample per minute.

    Sensors are logged by the environment and Ecowitt daemons, setpoints and relay
    states by the HVAC daemon. HVAC state is held until the next change.
    """
    records = read_records(ENVIRONMENT_SERIES, start, end, root) + read_records(
        HVAC_SERIES, start, end, root
    )
    records.sort(key=lambda record: record["t"])
    buckets = {}
    for record in records:
        bucket = buckets.setdefault(
            int(record["t"] // CLIMATE_BUCKET_SECONDS) * CLIMATE_BUCKET_SECONDS,
            {"indoor_temperatures": {}, "outdoor_temperature": None, "hvac": {}},
        )
        if "heating_setpoint" in record:
            bucket["hvac"] = record
            continue
        temperature = temperature_value(record)
        if temperature is None:
            continue
        if record.get("source") == OUTDOOR_ECOWITT_SOURCE:
            bucket["outdoor_temperature"] = float(temperature)
        elif record.get("source"):
            bucket["indoor_temperatures"][record["source"]] = float(temperature)

    samples = []
    hvac = None
    for bucket_start in sorted(buckets):
        bucket = buckets[bucket_start]
        hvac = bucket["hvac"] or hvac
        if hvac is None:
            continue
        samples.append(
            {
                "timestamp": _local(bucket_start),
                "indoor_temperatures": bucket["indoor_temperatures"],
                "outdoor_temperature": bucket["outdoor_temperature"],
                "heating_setpoint": float(hvac["heating_setpoint"]),
                "cooling_setpoint": float(hvac["cooling_setpoint"]),
                "heater_on": bool(hvac.get("heater_on")),
                "cooler_on": bool(hvac.get("cooler_on")),
                "fan_on": bool(hvac.get("fan_on")),
            }
        )
    return samples


def charger_samples(start, end, root=None):
    """[(epoch, grid_flow_w, battery_soc, target_amps, vehicle_soc)] from the charger daemon."""
    return [
        (
            record["t"],
            float(record["grid_flow_watts"]),
            float(record["battery_soc"]),
            int(record.get("target_amps", 0)),
            record.get("vehicle_soc"),
        )
        for record in read_records(CHARGER_SERIES, start, end, root)
        if "grid_flow_watts" in record and "battery_soc" in record
    ]
