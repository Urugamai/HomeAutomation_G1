import asyncio
import configparser
import datetime
import json
import sys
import threading
from types import SimpleNamespace

from controllers import sigen_daemon
from controllers.sigen_daemon import SigenPowerAutomationDaemon, create_cloud
from libraries import sigen_cloud
from libraries.sigen_cloud import CloudTelemetry, MAX_AGE_SECONDS


class CloudClient:
    def __init__(self):
        self.authenticated = False
        self.energy_fails = False

    async def get_access_token(self):
        self.authenticated = True

    async def fetch_station_info(self):
        return {"status": 1, "shutdownReason": 2}

    async def get_energy_flow(self):
        if self.energy_fails:
            raise RuntimeError("sensitive cloud error")
        return {
            "loadPower": "4.5", "evPower": 2, "acPower": 0.3,
            "stationStatus": "1", "batterySoc": 99,
        }

    async def get_operational_mode(self):
        return "Maximum Self Consumption"


def test_cloud_refresh_maps_fields_and_expires():
    now = [100.0]
    cloud = CloudTelemetry("user", "password", clock=lambda: now[0])
    client = CloudClient()
    assert not asyncio.run(cloud._poll(client, True))
    assert client.authenticated
    assert cloud.snapshot() == {
        "status": 1, "shutdown_reason": 2, "station_status": 1,
        "load_power": 4.5, "ev_power": 2.0, "aircon_power": 0.3,
        "operational_mode": "Maximum Self Consumption",
    }
    now[0] += MAX_AGE_SECONDS + 1
    assert cloud.snapshot() == {}


def test_cloud_partial_failure_expires_only_failed_source(capsys):
    now = [100.0]
    cloud = CloudTelemetry("user", "password", clock=lambda: now[0])
    client = CloudClient()
    asyncio.run(cloud._poll(client, True))
    now[0] += MAX_AGE_SECONDS + 1
    client.energy_fails = True
    assert asyncio.run(cloud._poll(client, False))
    assert cloud.snapshot() == {
        "status": 1, "shutdown_reason": 2,
        "operational_mode": "Maximum Self Consumption",
    }
    assert "sensitive cloud error" not in capsys.readouterr().err


def test_cloud_missing_and_invalid_fields_replace_old_values():
    cloud = CloudTelemetry("user", "password")
    client = CloudClient()
    asyncio.run(cloud._poll(client, True))

    async def new_energy():
        return {"loadPower": "nan", "evPower": None, "acPower": 0}

    client.get_energy_flow = new_energy
    assert not asyncio.run(cloud._poll(client, False))
    values = cloud.snapshot()
    assert "load_power" not in values
    assert "ev_power" not in values
    assert values["aircon_power"] == 0


def test_cloud_fields_enrich_but_do_not_replace_local_power(monkeypatch):
    now = [100.0]
    cloud = CloudTelemetry("user", "password", clock=lambda: now[0])
    asyncio.run(cloud._poll(CloudClient(), True))
    published, history = [], []
    local_payload = {
        "battery_soc": 43, "battery_flow": 1.5, "grid_flow": -1.25,
        "solar_power": 4.1, "solar_kwh_today": 12.34,
        "load_power": None, "ev_power": None, "aircon_power": None,
        "station_status": None, "status": None, "shutdown_reason": None,
        "operational_mode": "UNKNOWN",
    }
    monkeypatch.setattr(sigen_daemon, "read_telemetry", lambda registers: local_payload.copy())

    def publish(topic, payload, retain):
        published.append((topic, json.loads(payload), retain))
        return SimpleNamespace(rc=0)

    daemon = SigenPowerAutomationDaemon(
        {}, SimpleNamespace(), SimpleNamespace(publish=publish),
        SimpleNamespace(record=history.append), cloud,
    )
    daemon.reserve = SimpleNamespace(tick=lambda now: None)
    daemon.tick(datetime.datetime(2026, 12, 28, 11))
    payload = published[0][1]
    assert payload["battery_soc"] == 43
    assert payload["load_power"] == 4.5
    assert payload["operational_mode"] == "Maximum Self Consumption"
    assert history[0]["load_kw"] == 4.5
    now[0] += MAX_AGE_SECONDS + 1
    daemon.tick(datetime.datetime(2026, 12, 28, 11, 3))
    assert published[1][1]["load_power"] is None
    assert published[1][1]["operational_mode"] == "UNKNOWN"
    assert published[1][1]["battery_soc"] == 43


def test_cloud_is_optional_and_uses_configured_credentials():
    settings = configparser.ConfigParser(interpolation=None)
    assert create_cloud(settings) is None
    settings.read_dict({"SIGEN": {
        "username": "user", "password": "p%ss", "cloud_enabled": "true",
    }})
    cloud = create_cloud(settings)
    assert cloud.password == "p%ss"
    assert cloud.region == "au"
    settings.set("SIGEN", "cloud_enabled", "false")
    assert create_cloud(settings) is None


def test_background_cloud_retries_failed_authentication(monkeypatch):
    attempts = []
    ready = threading.Event()

    class RetryClient(CloudClient):
        async def get_access_token(self):
            attempts.append(1)
            if len(attempts) == 1:
                raise OSError("offline")

    monkeypatch.setitem(
        sys.modules, "libraries.sigen_library",
        SimpleNamespace(Sigen=lambda **kwargs: RetryClient()),
    )
    monkeypatch.setattr(sigen_cloud, "POLL_SECONDS", 0.01)
    cloud = CloudTelemetry("user", "password")
    save = cloud._save

    def save_and_signal(source, values):
        save(source, values)
        if source == "mode":
            ready.set()

    monkeypatch.setattr(cloud, "_save", save_and_signal)
    cloud.start()
    try:
        assert ready.wait(2)
        assert len(attempts) >= 2
        assert cloud.snapshot()["load_power"] == 4.5
    finally:
        cloud.stop()
