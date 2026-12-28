import datetime
import json

import pytest
import yaml

from libraries.sigen_modbus import (
    BatteryReserveController,
    CHARGE_CUTOFF,
    DISCHARGE_CUTOFF,
    EMS_ENABLE,
    EMS_MODE,
    GRID_FIRST,
    PV_FIRST,
    RegisterClient,
    SOC,
    in_window,
    load_config,
)


class Registers:
    def __init__(self, soc=430):
        self.values = {
            SOC: soc, EMS_ENABLE: 0, EMS_MODE: 0,
            CHARGE_CUTOFF: 1000, DISCHARGE_CUTOFF: 0,
        }
        self.writes = []

    def read(self, address, input_register=False):
        return self.values[address]

    def write(self, address, value):
        self.values[address] = value
        self.writes.append((address, value))


def config():
    return {
        "enabled": True, "host": "192.168.2.32", "port": 502, "device": 247,
        "start": datetime.time(11), "end": datetime.time(15), "target": 400, "poll": 15,
        "grid_charge_days": frozenset(range(7)),
    }


def at(hour, minute=0):
    return datetime.datetime(2026, 12, 28, hour, minute)


def test_scheduled_reserve_solar_first_and_restore(tmp_path):
    registers = Registers(soc=390)
    state = tmp_path / "state.json"
    controller = BatteryReserveController(config(), registers, state)

    controller.tick(at(10, 59))
    assert registers.writes == []
    controller.tick(at(11))
    assert registers.values[DISCHARGE_CUTOFF] == 400
    assert registers.values[CHARGE_CUTOFF] == 400
    assert registers.values[EMS_ENABLE] == 1
    assert registers.values[EMS_MODE] == PV_FIRST
    assert registers.writes.index((EMS_MODE, PV_FIRST)) < registers.writes.index((EMS_ENABLE, 1))
    assert state.exists()

    registers.values[SOC] = 400
    controller.tick(at(12))
    assert registers.values[EMS_ENABLE] == 0
    assert registers.values[CHARGE_CUTOFF] == 1000
    assert registers.values[DISCHARGE_CUTOFF] == 400
    assert registers.values[EMS_MODE] == 0

    controller.tick(at(15))
    assert registers.values[DISCHARGE_CUTOFF] == 0
    assert not state.exists()


def test_restart_recovers_if_window_ended(tmp_path):
    registers = Registers(soc=390)
    state = tmp_path / "state.json"
    BatteryReserveController(config(), registers, state).tick(at(11))

    BatteryReserveController(config(), registers, state).tick(at(16))
    assert registers.values[EMS_ENABLE] == 0
    assert registers.values[EMS_MODE] == 0
    assert registers.values[CHARGE_CUTOFF] == 1000
    assert registers.values[DISCHARGE_CUTOFF] == 0
    assert not state.exists()


def test_external_change_is_not_overwritten(tmp_path):
    registers = Registers(soc=390)
    state = tmp_path / "state.json"
    controller = BatteryReserveController(config(), registers, state)
    controller.tick(at(11))
    registers.values[DISCHARGE_CUTOFF] = 500
    with pytest.raises(RuntimeError, match="changed externally"):
        controller.tick(at(15))
    assert registers.values[DISCHARGE_CUTOFF] == 500
    assert registers.values[EMS_ENABLE] == 0
    assert state.exists()


def test_invalid_soc_stops_grid_charging(tmp_path):
    registers = Registers(soc=390)
    controller = BatteryReserveController(config(), registers, tmp_path / "state.json")
    controller.tick(at(11))
    registers.values[SOC] = 65535
    with pytest.raises(ValueError, match="Invalid battery SOC"):
        controller.tick(at(12))
    assert registers.values[EMS_ENABLE] == 0
    assert registers.values[CHARGE_CUTOFF] == 1000


def test_soc_read_failure_stops_grid_charging_when_possible(tmp_path):
    class ReadFailure(Registers):
        fail = False

        def read(self, address, input_register=False):
            if address == SOC and self.fail:
                raise ConnectionError("SOC unavailable")
            return super().read(address, input_register)

    registers = ReadFailure(soc=390)
    controller = BatteryReserveController(config(), registers, tmp_path / "state.json")
    controller.tick(at(11))
    registers.fail = True
    with pytest.raises(ConnectionError, match="SOC unavailable"):
        controller.tick(at(12))
    assert registers.values[EMS_ENABLE] == 0


def test_register_write_requires_matching_readback():
    class Response:
        def isError(self):
            return False

    client = RegisterClient(config())
    client._call = lambda method, **kwargs: Response()
    client.read = lambda address: 0
    with pytest.raises(RuntimeError, match="did not confirm"):
        client.write(CHARGE_CUTOFF, 400)
    client.close()


def test_register_client_reads_two_input_words():
    class Client:
        connected = True

        def read_input_registers(self, **kwargs):
            self.kwargs = kwargs
            return type("Response", (), {
                "registers": [0x1234, 0x5678], "isError": lambda self: False
            })()

        def close(self):
            pass

    client = RegisterClient(config())
    client.client = Client()
    assert client.read_registers(30005, 2, input_register=True) == [0x1234, 0x5678]
    assert client.client.kwargs["address"] == 30005
    assert client.client.kwargs["count"] == 2
    assert client.client.kwargs["device_id"] == 247


def test_existing_remote_control_is_not_taken_over(tmp_path):
    registers = Registers()
    registers.values[EMS_ENABLE] = 1
    controller = BatteryReserveController(config(), registers, tmp_path / "state.json")
    with pytest.raises(RuntimeError, match="refusing takeover"):
        controller.tick(at(11))
    assert not registers.writes


def test_externally_enabled_other_mode_is_not_disabled(tmp_path):
    registers = Registers(soc=390)
    state = tmp_path / "state.json"
    controller = BatteryReserveController(config(), registers, state)
    controller.tick(at(11))
    registers.values[EMS_MODE] = 0
    with pytest.raises(RuntimeError, match="changed externally"):
        controller.tick(at(12))
    assert registers.values[EMS_ENABLE] == 1
    assert registers.values[EMS_MODE] == 0


def test_disabled_recovers_pending_session(tmp_path):
    registers = Registers(soc=390)
    state = tmp_path / "state.json"
    BatteryReserveController(config(), registers, state).tick(at(11))
    disabled = dict(config(), enabled=False)
    BatteryReserveController(disabled, registers, state).tick(at(12))
    assert registers.values[EMS_ENABLE] == 0
    assert registers.values[DISCHARGE_CUTOFF] == 0
    assert not state.exists()


def test_grid_charging_is_restricted_but_reserve_remains(tmp_path):
    registers = Registers(soc=390)
    state = tmp_path / "state.json"
    settings = dict(config(), grid_charge_days=frozenset({1}))
    controller = BatteryReserveController(settings, registers, state)

    controller.tick(at(11))  # Monday
    assert registers.values[DISCHARGE_CUTOFF] == 400
    assert registers.values[CHARGE_CUTOFF] == 1000
    assert registers.values[EMS_ENABLE] == 0
    assert state.exists()

    controller.tick(datetime.datetime(2026, 12, 29, 11))  # Tuesday
    assert registers.values[EMS_ENABLE] == 1
    assert registers.values[EMS_MODE] == PV_FIRST


def test_midnight_and_schedule_change_stop_grid_charge(tmp_path):
    registers = Registers(soc=390)
    state = tmp_path / "state.json"
    settings = dict(
        config(), start=datetime.time(22), end=datetime.time(6),
        grid_charge_days=frozenset({0}),
    )
    controller = BatteryReserveController(settings, registers, state)
    controller.tick(datetime.datetime(2026, 12, 28, 23, 59))
    assert registers.values[EMS_ENABLE] == 1

    controller.tick(datetime.datetime(2026, 12, 29, 0))
    assert registers.values[EMS_ENABLE] == 0
    assert registers.values[CHARGE_CUTOFF] == 1000
    assert registers.values[DISCHARGE_CUTOFF] == 400
    assert state.exists()

    controller.tick(datetime.datetime(2026, 12, 29, 6))
    assert registers.values[DISCHARGE_CUTOFF] == 0
    assert not state.exists()


def test_changed_allowed_days_stop_existing_charge_after_restart(tmp_path):
    registers = Registers(soc=390)
    state = tmp_path / "state.json"
    BatteryReserveController(config(), registers, state).tick(at(11))
    restricted = dict(config(), grid_charge_days=frozenset())
    BatteryReserveController(restricted, registers, state).tick(at(11))
    assert registers.values[EMS_ENABLE] == 0
    assert registers.values[CHARGE_CUTOFF] == 1000
    assert registers.values[DISCHARGE_CUTOFF] == 400


def test_legacy_grid_first_session_is_restored_before_solar_first(tmp_path):
    registers = Registers(soc=390)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "version": 1, "host": "192.168.2.32", "port": 502, "device": 247,
        "target": 400, "charge": 1000, "discharge": 0, "mode": 0,
    }), encoding="utf-8")
    registers.values.update({
        EMS_ENABLE: 1, EMS_MODE: GRID_FIRST,
        CHARGE_CUTOFF: 400, DISCHARGE_CUTOFF: 400,
    })

    BatteryReserveController(config(), registers, state).tick(at(11))

    assert registers.values[EMS_ENABLE] == 1
    assert registers.values[EMS_MODE] == PV_FIRST
    assert registers.values[DISCHARGE_CUTOFF] == 400
    assert registers.writes[0] == (EMS_ENABLE, 0)
    assert registers.writes.index((EMS_MODE, PV_FIRST)) < registers.writes.index((EMS_ENABLE, 1))
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["version"] == 2
    assert saved["charge_mode"] == PV_FIRST
    assert (saved["mode"], saved["charge"], saved["discharge"]) == (0, 1000, 0)


def test_legacy_session_does_not_take_over_external_solar_mode(tmp_path):
    registers = Registers(soc=390)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "version": 1, "host": "192.168.2.32", "port": 502, "device": 247,
        "target": 400, "charge": 1000, "discharge": 0, "mode": 0,
    }), encoding="utf-8")
    registers.values.update({
        EMS_ENABLE: 1, EMS_MODE: PV_FIRST,
        CHARGE_CUTOFF: 400, DISCHARGE_CUTOFF: 400,
    })
    with pytest.raises(RuntimeError, match="changed externally"):
        BatteryReserveController(config(), registers, state).tick(at(11))
    assert registers.writes == []
    assert state.exists()


def test_legacy_session_above_target_is_stopped_not_restarted(tmp_path):
    registers = Registers(soc=450)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "version": 1, "host": "192.168.2.32", "port": 502, "device": 247,
        "target": 400, "charge": 1000, "discharge": 0, "mode": 0,
    }), encoding="utf-8")
    registers.values.update({
        EMS_ENABLE: 1, EMS_MODE: GRID_FIRST,
        CHARGE_CUTOFF: 400, DISCHARGE_CUTOFF: 400,
    })
    BatteryReserveController(config(), registers, state).tick(at(11))
    assert registers.values[EMS_ENABLE] == 0
    assert registers.values[EMS_MODE] == 0
    assert registers.values[CHARGE_CUTOFF] == 1000
    assert registers.values[DISCHARGE_CUTOFF] == 400
    assert (EMS_ENABLE, 1) not in registers.writes


def test_partial_write_is_recovered(tmp_path):
    class InterruptedRegisters(Registers):
        def write(self, address, value):
            super().write(address, value)
            if address == EMS_ENABLE and value == 1:
                raise RuntimeError("write confirmation lost")

    registers = InterruptedRegisters(soc=390)
    state = tmp_path / "state.json"
    with pytest.raises(RuntimeError, match="write confirmation lost"):
        BatteryReserveController(config(), registers, state).tick(at(11))
    assert registers.values[EMS_ENABLE] == 0
    assert state.exists()
    BatteryReserveController(config(), registers, state).tick(at(15))
    assert registers.values[CHARGE_CUTOFF] == 1000
    assert registers.values[DISCHARGE_CUTOFF] == 0
    assert not state.exists()


def test_config_and_midnight_window(tmp_path, caplog):
    path = tmp_path / "sigen.yml"
    data = {
        "enabled": True,
        "modbus": {"host": "192.168.2.32", "port": 502, "device-id": 247},
        "reserve": {"start": "11:00", "end": "15:00", "target-soc": 40,
                    "poll-seconds": 15},
    }

    def load_with_days(days):
        data["reserve"]["grid-charge-days"] = days
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return load_config(path)

    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    actual = load_config(path)
    assert actual["grid_charge_days"] == frozenset(range(7))
    assert load_with_days(["Monday", " friday "])["grid_charge_days"] == frozenset({0, 4})
    assert load_with_days([])["grid_charge_days"] == frozenset()
    assert load_with_days(["monday", "typo"])["grid_charge_days"] == frozenset()
    assert "scheduled charging is disabled" in caplog.text
    assert load_with_days("monday")["grid_charge_days"] == frozenset()
    assert not in_window(at(10, 59), actual["start"], actual["end"])
    assert in_window(at(11), actual["start"], actual["end"])
    assert not in_window(at(15), actual["start"], actual["end"])
    assert in_window(at(23), datetime.time(22), datetime.time(6))
    assert in_window(at(5), datetime.time(22), datetime.time(6))
    assert not in_window(at(6), datetime.time(22), datetime.time(6))
