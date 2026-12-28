"""Optional, isolated cloud enrichment for Sigen telemetry."""

import asyncio
import math
import sys
import threading
import time


POLL_SECONDS = 60
MAX_AGE_SECONDS = 180
REQUEST_TIMEOUT_SECONDS = 10
ENERGY_FIELDS = {
    "load_power": ("loadPower", float),
    "ev_power": ("evPower", float),
    "aircon_power": ("acPower", float),
    "station_status": ("stationStatus", int),
}
STATION_FIELDS = {
    "status": ("status", int),
    "shutdown_reason": ("shutdownReason", int),
}


def _extract_fields(data, fields):
    if not isinstance(data, dict):
        raise ValueError("Cloud response is not an object")
    values = {}
    for name, (source, convert) in fields.items():
        value = data.get(source)
        if value is None:
            continue
        try:
            if isinstance(value, bool):
                raise ValueError("boolean value")
            value = convert(value)
            if not math.isfinite(value):
                raise ValueError("non-finite value")
        except (TypeError, ValueError, OverflowError):
            print(f"[SIGEN CLOUD] Invalid field: {source}", file=sys.stderr, flush=True)
            continue
        values[name] = value
    return values


class CloudTelemetry:
    def __init__(self, username, password, region="au", clock=time.monotonic):
        self.username = username
        self.password = password
        self.region = region
        self.clock = clock
        self._lock = threading.Lock()
        self._sources = {}
        self._stop = threading.Event()
        self._thread = None

    def _save(self, source, values):
        with self._lock:
            self._sources[source] = (self.clock(), values)

    def snapshot(self):
        now = self.clock()
        values = {}
        with self._lock:
            for timestamp, source_values in self._sources.values():
                if 0 <= now - timestamp <= MAX_AGE_SECONDS:
                    values.update(source_values)
        return values

    async def _poll(self, client, authenticate):
        if authenticate:
            await asyncio.wait_for(client.get_access_token(), REQUEST_TIMEOUT_SECONDS)

        failed = False
        sources = (
            ("station", client.fetch_station_info, lambda value: _extract_fields(value, STATION_FIELDS)),
            ("energy", client.get_energy_flow, lambda value: _extract_fields(value, ENERGY_FIELDS)),
            ("mode", client.get_operational_mode, self._mode_fields),
        )
        for name, fetch, extract in sources:
            try:
                data = await asyncio.wait_for(fetch(), REQUEST_TIMEOUT_SECONDS)
                self._save(name, extract(data))
            except Exception as error:
                # The existing cloud library also raises plain Exception for API errors.
                print(
                    f"[SIGEN CLOUD] {name} unavailable ({type(error).__name__}); retrying",
                    file=sys.stderr, flush=True,
                )
                failed = True
        return failed

    @staticmethod
    def _mode_fields(value):
        if value is None:
            return {}
        if not isinstance(value, str):
            raise ValueError("Invalid cloud operating mode")
        return {"operational_mode": value}

    def _run(self):
        try:
            from libraries.sigen_library import Sigen
        except ImportError as error:
            print(f"[SIGEN CLOUD] Dependency unavailable: {type(error).__name__}", file=sys.stderr)
            return

        client = None
        while not self._stop.is_set():
            try:
                authenticate = client is None
                if authenticate:
                    client = Sigen(username=self.username, password=self.password, region=self.region)
                if asyncio.run(self._poll(client, authenticate)):
                    client = None
            except Exception as error:
                print(
                    f"[SIGEN CLOUD] Connection unavailable ({type(error).__name__}); retrying",
                    file=sys.stderr, flush=True,
                )
                client = None
            self._stop.wait(POLL_SECONDS)

    def start(self):
        self._thread = threading.Thread(target=self._run, name="sigen-cloud", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
