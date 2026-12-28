"""Local Sigen Modbus connection and scheduled battery reserve."""

import datetime
import json
import logging
import math
import os
import sys
from pathlib import Path

import yaml
from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusException


ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "sigen-battery.yml"
STATE_PATH = Path.home() / ".local" / "state" / "homeautomation" / "sigen-battery.json"
SOC = 30014
EMS_ENABLE = 40029
EMS_MODE = 40031
CHARGE_CUTOFF = 40047
DISCHARGE_CUTOFF = 40048
GRID_FIRST = 3
PV_FIRST = 4
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def load_config(path=CONFIG_PATH):
    with Path(path).open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if not isinstance(config, dict):
        raise ValueError("configuration must be a mapping")
    modbus, reserve = config.get("modbus"), config.get("reserve")
    if not isinstance(config.get("enabled"), bool):
        raise ValueError("enabled must be true or false")
    if not isinstance(modbus, dict) or not isinstance(reserve, dict):
        raise ValueError("modbus and reserve must be mappings")
    host = modbus.get("host")
    if not isinstance(host, str) or not host.strip():
        raise ValueError("modbus host must be provided")
    port, device = int(modbus["port"]), int(modbus["device-id"])
    start = datetime.time.fromisoformat(str(reserve["start"]))
    end = datetime.time.fromisoformat(str(reserve["end"]))
    target, poll = float(reserve["target-soc"]), float(reserve["poll-seconds"])
    days = reserve.get("grid-charge-days", list(WEEKDAYS))
    if not isinstance(days, list) or any(
        not isinstance(day, str) or day.strip().lower() not in WEEKDAYS for day in days
    ):
        logging.getLogger(__name__).error(
            "Invalid reserve.grid-charge-days; scheduled charging is disabled. "
            "Use a list of weekday names."
        )
        days = []
    if (
        not 1 <= port <= 65535 or not 1 <= device <= 247
        or start == end or start.second or end.second
        or start.microsecond or end.microsecond or start.tzinfo or end.tzinfo
        or not math.isfinite(target) or not 0 < target < 100
        or not math.isclose(target * 10, round(target * 10), abs_tol=1e-8)
        or not math.isfinite(poll) or not 1 <= poll <= 300
    ):
        raise ValueError("invalid Modbus, schedule, SOC or polling settings")
    return {
        "enabled": config["enabled"], "host": host.strip(), "port": port,
        "device": device, "start": start, "end": end,
        "target": round(target * 10), "poll": poll,
        "grid_charge_days": frozenset(WEEKDAYS.index(day.strip().lower()) for day in days),
    }


def in_window(now, start, end):
    current = now.time().replace(tzinfo=None)
    return start <= current < end if start < end else current >= start or current < end


class RegisterClient:
    def __init__(self, config):
        self.client = ModbusTcpClient(config["host"], port=config["port"], timeout=5)
        self.device = config["device"]

    def _call(self, method, **kwargs):
        # pymodbus 3.10 renamed slave to device_id.
        try:
            response = method(device_id=self.device, **kwargs)
        except TypeError:
            response = method(slave=self.device, **kwargs)
        if response is None or response.isError():
            raise RuntimeError(f"Modbus request failed: {response}")
        return response

    def read(self, address, input_register=False):
        return self.read_registers(address, 1, input_register)[0]

    def read_registers(self, address, count, input_register=False):
        if not self.client.connected and not self.client.connect():
            raise ConnectionError("Sigen Modbus connection failed")
        method = (
            self.client.read_input_registers if input_register
            else self.client.read_holding_registers
        )
        response = self._call(method, address=address, count=count)
        if len(response.registers) != count:
            raise RuntimeError(f"Invalid response for register {address}")
        return response.registers

    def write(self, address, value):
        self._call(self.client.write_register, address=address, value=value)
        if self.read(address) != value:
            raise RuntimeError(f"Register {address} did not confirm value {value}")
        print(f"[SIGEN RESERVE] Register {address} set to {value}.", flush=True)

    def close(self):
        self.client.close()


class BatteryReserveController:
    def __init__(self, config, registers, state_path=STATE_PATH):
        self.config = config
        self.registers = registers
        self.state_path = Path(state_path)

    def _load_state(self):
        try:
            with self.state_path.open(encoding="utf-8") as handle:
                state = json.load(handle)
        except FileNotFoundError:
            return None
        if (
            not isinstance(state, dict) or state.get("version") not in (1, 2)
            or state.get("host") != self.config["host"]
            or state.get("port") != self.config["port"]
            or state.get("device") != self.config["device"]
            or any(
                not isinstance(state.get(key), int) or isinstance(state[key], bool)
                or not 0 <= state[key] <= 1000
                for key in ("charge", "discharge", "target")
            )
            or not 0 < state["target"] < 1000
            or state.get("mode") not in range(9)
            or (
                state.get("version") == 2
                and state.get("charge_mode") not in (GRID_FIRST, PV_FIRST)
            )
        ):
            raise ValueError(f"Invalid or mismatched recovery state: {self.state_path}")
        if state["version"] == 1:
            state["charge_mode"] = GRID_FIRST
        return state

    def _save_state(self, state):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.state_path)

    def _set_if_expected(self, address, value, allowed):
        current = self.registers.read(address)
        if current not in allowed:
            raise RuntimeError(
                f"Register {address} changed externally to {current}; refusing to overwrite"
            )
        if current != value:
            self.registers.write(address, value)

    def _stop_charge(self, state):
        enabled = self.registers.read(EMS_ENABLE)
        mode = self.registers.read(EMS_MODE)
        charge_mode = state["charge_mode"]
        if (
            enabled not in (0, 1)
            or mode not in (state["mode"], charge_mode)
            or (enabled and mode != charge_mode)
        ):
            raise RuntimeError("Remote EMS changed externally; manual intervention required")
        if enabled:
            self.registers.write(EMS_ENABLE, 0)
        self._set_if_expected(EMS_MODE, state["mode"], {state["mode"], charge_mode})
        self._set_if_expected(
            CHARGE_CUTOFF, state["charge"], {state["charge"], state["target"]}
        )

    def _restore(self, state):
        self._stop_charge(state)
        self._set_if_expected(
            DISCHARGE_CUTOFF, state["discharge"],
            {state["discharge"], max(state["discharge"], state["target"])},
        )
        self.state_path.unlink()
        print("[SIGEN RESERVE] Original inverter settings restored.")

    def tick(self, now):
        try:
            self._tick(now)
        except (OSError, RuntimeError, ValueError, ModbusException):
            try:
                state = self._load_state()
                if state:
                    self._stop_charge(state)
            except (OSError, RuntimeError, ValueError, ModbusException) as error:
                print(
                    f"[SIGEN RESERVE ERROR] Unable to stop scheduled charging: {error}",
                    file=sys.stderr, flush=True,
                )
            raise

    def _tick(self, now):
        state = self._load_state()
        active = self.config["enabled"] and in_window(
            now, self.config["start"], self.config["end"]
        )
        if state and (
            not active or state["target"] != self.config["target"]
            or state["charge_mode"] != PV_FIRST
        ):
            self._restore(state)
            state = None
        if not active:
            return

        soc = self.registers.read(SOC, input_register=True)
        if not 0 <= soc <= 1000:
            raise ValueError("Invalid battery SOC")
        if state is None:
            enabled = self.registers.read(EMS_ENABLE)
            mode = self.registers.read(EMS_MODE)
            charge = self.registers.read(CHARGE_CUTOFF)
            discharge = self.registers.read(DISCHARGE_CUTOFF)
            if enabled != 0 or mode not in range(9):
                raise RuntimeError("Remote EMS already enabled or invalid; refusing takeover")
            if not self.config["target"] <= charge <= 1000 or not 0 <= discharge <= 1000:
                raise ValueError("Existing SOC limits are invalid or below the requested target")
            state = {
                "version": 2, "host": self.config["host"], "port": self.config["port"],
                "device": self.config["device"], "target": self.config["target"],
                "charge": charge, "discharge": discharge, "mode": mode,
                "charge_mode": PV_FIRST,
            }
            self._save_state(state)

        self._set_if_expected(
            DISCHARGE_CUTOFF, max(state["discharge"], state["target"]),
            {state["discharge"], max(state["discharge"], state["target"])},
        )
        if soc >= state["target"] or now.weekday() not in self.config["grid_charge_days"]:
            self._stop_charge(state)
            return

        self._set_if_expected(
            CHARGE_CUTOFF, state["target"], {state["charge"], state["target"]}
        )
        mode = self.registers.read(EMS_MODE)
        enabled = self.registers.read(EMS_ENABLE)
        if (
            enabled not in (0, 1)
            or mode not in (state["mode"], PV_FIRST)
            or (enabled and mode != PV_FIRST)
        ):
            raise RuntimeError("Remote EMS changed externally; refusing scheduled charge")
        self._set_if_expected(EMS_MODE, PV_FIRST, {state["mode"], PV_FIRST})
        if not enabled:
            self.registers.write(EMS_ENABLE, 1)

