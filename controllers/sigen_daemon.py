"""Local Sigen telemetry and scheduled battery reserve."""

import configparser
import datetime
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import paho.mqtt.client as mqtt
import yaml
from pymodbus.exceptions import ModbusException

from libraries.history_log import HistoryLog
from libraries.paho_compat import create_client
from libraries.sigen_cloud import CloudTelemetry
from libraries.sigen_modbus import BatteryReserveController, RegisterClient, SOC, load_config

GRID_POWER = 30005
PV_POWER = 30035
BATTERY_POWER = 30037
DAILY_PV = 30272
MODBUS_ERRORS = (OSError, RuntimeError, ValueError, ModbusException)


def read_32(registers, address, signed=False):
    words = registers.read_registers(address, 2, input_register=True)
    raw = (words[0] << 16) | words[1]
    if (not signed and raw == 0xFFFFFFFF) or (
        signed and raw in (0x7FFFFFFF, 0x80000000)
    ):
        raise ValueError(f"Register {address} reports an unavailable value")
    return raw - 0x100000000 if signed and raw & 0x80000000 else raw


def read_telemetry(registers):
    soc = registers.read(SOC, input_register=True)
    if not 0 <= soc <= 1000:
        raise ValueError("Invalid battery SOC")
    grid = read_32(registers, GRID_POWER, signed=True) / 1000
    pv = read_32(registers, PV_POWER, signed=True) / 1000
    battery = read_32(registers, BATTERY_POWER, signed=True) / 1000
    try:
        daily_pv = read_32(registers, DAILY_PV) / 100
    except MODBUS_ERRORS as error:
        print(f"[SIGEN TELEMETRY] Daily PV unavailable: {error}", file=sys.stderr, flush=True)
        daily_pv = None
    return {
        "battery_soc": soc / 10,
        "battery_flow": battery,
        "grid_flow": grid,
        "solar_power": pv,
        "solar_kwh_today": daily_pv,
        "load_power": None,
        "ev_power": None,
        "aircon_power": None,
        "station_status": None,
        "status": None,
        "shutdown_reason": None,
        "operational_mode": "UNKNOWN",
    }


class SigenPowerAutomationDaemon:
    def __init__(self, config, registers, mqtt_client, history, cloud=None):
        self.config = config
        self.registers = registers
        self.mqtt_client = mqtt_client
        self.history = history
        self.cloud = cloud
        self.reserve = BatteryReserveController(config, registers)

    def tick(self, now):
        try:
            self.reserve.tick(now)
        except MODBUS_ERRORS as error:
            print(f"[SIGEN RESERVE ERROR] {error}", file=sys.stderr, flush=True)
            self.registers.close()

        try:
            payload = read_telemetry(self.registers)
        except MODBUS_ERRORS as error:
            print(f"[SIGEN TELEMETRY ERROR] {error}", file=sys.stderr, flush=True)
            self.registers.close()
            return

        if self.cloud:
            payload.update(self.cloud.snapshot())

        try:
            result = self.mqtt_client.publish(
                "home/power/sigen", json.dumps(payload), retain=True
            )
            if result.rc != mqtt.MQTT_ERR_SUCCESS:
                print(f"[SIGEN MQTT ERROR] Publish failed: {result.rc}", file=sys.stderr, flush=True)
        except (OSError, RuntimeError, ValueError) as error:
            print(f"[SIGEN MQTT ERROR] Publish failed: {error}", file=sys.stderr, flush=True)
        self.history.record({
            "power_kw": payload["solar_power"] - payload["battery_flow"] + payload["grid_flow"],
            "solar_kw": payload["solar_power"],
            "grid_kw": payload["grid_flow"],
            "battery_kw": payload["battery_flow"],
            "battery_soc": payload["battery_soc"],
            "solar_kwh_today": payload["solar_kwh_today"],
            "load_kw": payload["load_power"],
            "ev_kw": payload["ev_power"],
            "aircon_kw": payload["aircon_power"],
        })


def create_cloud(settings):
    try:
        enabled = settings.getboolean("SIGEN", "cloud_enabled", fallback=True)
    except ValueError:
        print("[SIGEN CLOUD] Invalid cloud_enabled setting; cloud disabled", file=sys.stderr)
        return None
    if not enabled:
        return None
    username = settings.get("SIGEN", "username", fallback="").strip()
    password = settings.get("SIGEN", "password", fallback="")
    if not username or not password:
        print("[SIGEN CLOUD] Credentials not configured; cloud disabled", file=sys.stderr)
        return None
    return CloudTelemetry(username, password, settings.get("SIGEN", "region", fallback="au"))


def main():
    try:
        config = load_config()
        settings = configparser.ConfigParser(interpolation=None)
        settings.read(ROOT / "config.ini")
        broker = settings.get("MQTT", "broker", fallback="localhost")
    except (OSError, KeyError, TypeError, ValueError, configparser.Error, yaml.YAMLError) as error:
        print(f"[SIGEN ERROR] Invalid configuration: {error}", file=sys.stderr)
        return 1

    registers = RegisterClient(config)
    client = create_client()
    client.connect_async(broker, 1883, keepalive=60)
    client.loop_start()
    cloud = create_cloud(settings)
    if cloud:
        try:
            cloud.start()
        except RuntimeError as error:
            print(f"[SIGEN CLOUD] Unable to start: {type(error).__name__}", file=sys.stderr)
            cloud = None
    daemon = SigenPowerAutomationDaemon(config, registers, client, HistoryLog("power"), cloud)
    print(f"[SIGEN] Local Modbus started; reserve enabled: {config['enabled']}", flush=True)
    try:
        while True:
            daemon.tick(datetime.datetime.now().astimezone())
            time.sleep(config["poll"])
    except KeyboardInterrupt:
        print("[SIGEN] Stopped. Any pending reserve recovery state is retained.")
    finally:
        registers.close()
        if cloud:
            cloud.stop()
        client.loop_stop()
        client.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
