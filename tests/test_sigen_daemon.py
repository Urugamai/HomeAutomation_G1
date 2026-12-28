import datetime
import json
from types import SimpleNamespace

import pytest

from controllers.sigen_daemon import (
    BATTERY_POWER,
    DAILY_PV,
    GRID_POWER,
    PV_POWER,
    SigenPowerAutomationDaemon,
    read_telemetry,
)
from libraries.sigen_modbus import SOC


class Registers:
    def __init__(self):
        self.values = {
            SOC: 430,
            GRID_POWER: -1250,
            PV_POWER: 4100,
            BATTERY_POWER: 1500,
            DAILY_PV: 1234,
        }

    def read(self, address, input_register=False):
        return self.values[address]

    def read_registers(self, address, count, input_register=False):
        value = self.values[address]
        if isinstance(value, Exception):
            raise value
        value &= 0xFFFFFFFF
        return [value >> 16, value & 0xFFFF]

    def close(self):
        pass


def test_modbus_telemetry_signs_units_and_unavailable_cloud_fields():
    payload = read_telemetry(Registers())
    assert payload["battery_soc"] == 43
    assert payload["grid_flow"] == -1.25
    assert payload["solar_power"] == 4.1
    assert payload["battery_flow"] == 1.5
    assert payload["solar_kwh_today"] == 12.34
    assert payload["ev_power"] is None
    assert payload["station_status"] is None


def test_grid_import_keeps_vendor_sign_for_mqtt_consumers():
    registers = Registers()
    registers.values[GRID_POWER] = 20_000
    assert read_telemetry(registers)["grid_flow"] == 20.0


def test_unavailable_daily_pv_does_not_block_live_power():
    registers = Registers()
    registers.values[DAILY_PV] = RuntimeError("unsupported")
    payload = read_telemetry(registers)
    assert payload["solar_kwh_today"] is None
    assert payload["solar_power"] == 4.1


@pytest.mark.parametrize("address,value", [(SOC, 65535), (GRID_POWER, 0x80000000)])
def test_invalid_essential_reading_is_rejected(address, value):
    registers = Registers()
    registers.values[address] = value
    with pytest.raises(ValueError):
        read_telemetry(registers)


def test_reserve_runs_despite_telemetry_failure():
    registers = Registers()
    registers.values[GRID_POWER] = RuntimeError("offline")
    daemon = SigenPowerAutomationDaemon({}, registers, None, None)
    calls = []
    daemon.reserve = SimpleNamespace(tick=calls.append)
    now = datetime.datetime(2026, 12, 28, 11)
    daemon.tick(now)
    assert calls == [now]


def test_reserve_failure_does_not_prevent_publication_and_history():
    class Publisher:
        def publish(self, topic, payload, retain):
            self.topic, self.payload, self.retain = topic, json.loads(payload), retain
            return SimpleNamespace(rc=0)

    class History:
        def record(self, record):
            self.recorded = record

    def fail(_now):
        raise RuntimeError("reserve unavailable")

    publisher, history = Publisher(), History()
    daemon = SigenPowerAutomationDaemon({}, Registers(), publisher, history)
    daemon.reserve = SimpleNamespace(tick=fail)
    daemon.tick(datetime.datetime(2026, 12, 28, 11))
    assert publisher.topic == "home/power/sigen"
    assert publisher.retain is True
    assert publisher.payload["grid_flow"] == -1.25
    assert history.recorded["power_kw"] == pytest.approx(1.35)


def test_mqtt_failure_does_not_stop_reserve_or_history():
    class Publisher:
        def publish(self, *args, **kwargs):
            raise RuntimeError("broker unavailable")

    records, calls = [], []
    daemon = SigenPowerAutomationDaemon(
        {}, Registers(), Publisher(), SimpleNamespace(record=records.append)
    )
    daemon.reserve = SimpleNamespace(tick=calls.append)
    now = datetime.datetime(2026, 12, 28, 11)
    daemon.tick(now)
    daemon.tick(now)
    assert calls == [now, now]
    assert len(records) == 2
