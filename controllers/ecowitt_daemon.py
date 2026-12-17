import datetime
import sys
import socket
import json
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from pathlib import Path
import configparser

project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

try:
    import paho.mqtt.client as mqtt
except ImportError:
    print("[CRITICAL] 'paho-mqtt' library missing from active environment.")
    sys.exit(1)

from libraries.environment_metrics import OUTDOOR_ECOWITT_SOURCE
from libraries.history_log import HistoryLog
from libraries.paho_compat import create_client
from libraries.rain_history import RainHistoryStore
from libraries.soil_names import load_soil_names


class EcowittLanIngestionDaemon:
    """
    Headless background supervisor pulling real-time outdoor AND indoor metrics
    from a local Ecowitt GW2000 gateway device using low-latency LAN socket queries.
    Routes indoor details explicitly as a distinct Ecowitt source.
    """

    def __init__(self):
        print("[INIT] Launching Local Ecowitt Gateway LAN Daemon...")

        # Load centralized configuration parameters
        self.broker_ip = self._get_config_str("MQTT", "broker", "localhost")
        self.gateway_ip = self._get_config_str("ECOWITT", "gateway_ip", "192.168.2.10")
        self.gateway_port = int(self._get_config_str("ECOWITT", "gateway_port", "45000"))
        self.api_url = self._get_config_str("ECOWITT", "api_url", "").rstrip("/")
        if self.api_url == "https://ecowitt.net":
            self.api_url = "https://api.ecowitt.net"
        self.application_key = self._get_config_str("ECOWITT", "application_key", "")
        self.user_key = self._get_config_str("ECOWITT", "user_key", "")
        self.mac_address = self._get_config_str("ECOWITT", "mac_address", "")
        self.api_interval = 60.0
        self._last_api_poll = 0.0
        self.lan_poll_enabled = self._get_config_bool(
            "ECOWITT", "lan_poll", not self._api_enabled()
        )

        self.mqtt_client = None
        self.rain_history = RainHistoryStore()
        self.history = HistoryLog("environment")
        self._local_soil = {}
        self._local_soil_failures = 0
        print(
            f"[CONFIG] Ecowitt API telemetry: "
            f"{'enabled' if self._api_enabled() else 'disabled'} "
            f"(interval {self.api_interval:.0f}s); "
            f"LAN polling {'enabled' if self.lan_poll_enabled else 'disabled'}"
        )

    def _get_config_str(self, section, key, fallback) -> str:
        config_path = Path(__file__).resolve().parent.parent / "config.ini"
        if config_path.exists():
            try:
                config = configparser.ConfigParser()
                config.read(str(config_path))
                return config.get(section, key, fallback=fallback)
            except Exception:
                pass
        return fallback

    def _get_config_bool(self, section, key, fallback) -> bool:
        value = self._get_config_str(section, key, str(fallback))
        return value.strip().lower() in ("1", "true", "yes", "on")

    def init_mqtt(self):
        self.mqtt_client = create_client()
        try:
            print(f"[MQTT] Connecting Ecowitt daemon to broker at {self.broker_ip}...")
            self.mqtt_client.connect(self.broker_ip, 1883, keepalive=60)
            self.mqtt_client.loop_start()
        except Exception as e:
            print(f"[NETWORK ERROR] Ecowitt Daemon failed connecting to broker: {e}")
            sys.exit(1)

    def start_polling_loop(self):
        if self.lan_poll_enabled:
            print(
                f"[ARMED] Querying Ecowitt station at "
                f"{self.gateway_ip}:{self.gateway_port} every 10 seconds."
            )
        lan_command = bytes([0xBB, 0x00, 0x06, 0x03, 0x04, 0x3D])

        while True:
            self._poll_local_soil()
            if self.lan_poll_enabled:
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.settimeout(4.0)
                    sock.connect((self.gateway_ip, self.gateway_port))

                    sock.sendall(lan_command)
                    response_bytes = sock.recv(1024)
                    sock.close()

                    if response_bytes:
                        self._parse_and_publish_payload(response_bytes)
                    else:
                        print("[WARN] Received an empty byte array frame from Ecowitt gateway.")

                except Exception as e:
                    # Windows Desktop Testing Fallback Simulation Mode
                    if sys.platform == "win32":
                        self._generate_simulated_dual_telemetry()
                    else:
                        print(f"[GATEWAY ERROR] Failed to fetch data from hardware link: {e}")

            if self._api_enabled() and time.monotonic() - self._last_api_poll >= self.api_interval:
                try:
                    api_payload = self._fetch_api_payload()
                    if api_payload:
                        outdoor_payload, indoor_payload = api_payload
                        self._publish_payloads(indoor_payload, outdoor_payload)
                        print(
                            "[ECOWITT API] Published "
                            f"{len(outdoor_payload) - 1} outdoor measurements."
                        )
                    self._last_api_poll = time.monotonic()
                except Exception as e:
                    print(f"[API ERROR] Failed to fetch Ecowitt real-time data: {e}")

            time.sleep(10.0)

    def _parse_and_publish_payload(self, raw_bytes):
        """Decodes incoming byte arrays into high-resolution metrics."""
        try:
            # 1. Decode Outdoor Array Offsets
            out_temp_raw = (raw_bytes[14] << 8) | raw_bytes[15] if len(raw_bytes) > 16 else 0xFFFF
            out_temp_c = round((out_temp_raw - 400) / 10.0, 1) if out_temp_raw != 0xFFFF else 14.5

            out_humidity = int(raw_bytes[16]) if len(raw_bytes) > 17 and raw_bytes[16] != 0xFF else 65
            wind_speed_ms = ((raw_bytes[19] << 8) | raw_bytes[20]) / 10.0 if len(raw_bytes) > 20 else 0.0
            wind_speed_kmh = round(wind_speed_ms * 3.6, 1)

            # 2. Decode GW2000 Indoor Sensor Subtree Blocks (Physical Gateway is in the Rumpus Room)
            in_temp_raw = (raw_bytes[7] << 8) | raw_bytes[8] if len(raw_bytes) > 9 else 0xFFFF
            in_temp_c = round((in_temp_raw - 400) / 10.0, 1) if in_temp_raw != 0xFFFF else 21.5

            in_humidity = int(raw_bytes[9]) if len(raw_bytes) > 10 and raw_bytes[9] != 0xFF else 45

            pressure_raw = (raw_bytes[11] << 8) | raw_bytes[12] if len(raw_bytes) > 13 else 0xFFFF
            pressure_hpa = (
                round(pressure_raw / 10.0, 1)
                if pressure_raw != 0xFFFF and 8000 <= pressure_raw <= 11000
                else None
            )

            outdoor_payload = {
                "temperature": out_temp_c,
                "outside_temp": out_temp_c,
                "humidity": out_humidity,
                "wind_speed": wind_speed_kmh,
                "wind_speed_kmh": wind_speed_kmh,
                "timestamp": time.time()
            }

            indoor_payload = {
                "device_name": "ecowitt-indoor",
                "temperature": in_temp_c,
                "humidity": in_humidity,
                "pressure": pressure_hpa,
                "timestamp": time.time()
            }

            self._publish_payloads(indoor_payload, outdoor_payload)

        except Exception as e:
            print(f"[DECODE ERROR] Failed to segment byte map array fields: {e}")

    def _fetch_local_soil(self):
        """Read WH51 soil sensors straight from the gateway's local HTTP API."""
        request = Request(
            f"http://{self.gateway_ip}/get_livedata_info",
            headers={"Accept": "application/json", "User-Agent": "HomeAutomation_G1"},
        )
        with urlopen(request, timeout=4) as response:
            document = json.loads(response.read().decode("utf-8"))
        return self._parse_local_soil(document)

    @classmethod
    def _parse_local_soil(cls, document):
        """Convert the gateway's ch_soil list into soil_moisture/battery channel fields."""
        result = {}
        items = document.get("ch_soil") if isinstance(document, dict) else None
        for item in items or []:
            if not isinstance(item, dict):
                continue
            try:
                channel = int(item.get("channel"))
            except (TypeError, ValueError):
                continue
            moisture = cls._as_float(str(item.get("humidity", "")).replace("%", "").strip())
            if moisture is not None and 0.0 <= moisture <= 100.0:
                result[f"soil_moisture_ch{channel}"] = moisture
            battery = cls._as_float(item.get("voltage"))
            if battery is None:
                # Gateways without a voltage report a 0-5 battery level.
                level = cls._as_float(item.get("battery"))
                battery = level * 20.0 if level is not None and level <= 5 else None
            if battery is not None:
                result[f"soil_battery_ch{channel}"] = battery
        return result

    def _poll_local_soil(self):
        try:
            self._local_soil = self._fetch_local_soil()
            self._local_soil_failures = 0
        except Exception as e:
            self._local_soil_failures += 1
            if self._local_soil_failures in (1, 30):
                print(f"[GATEWAY WARN] Local soil sensor query failed: {e}")
            return
        if self._local_soil and not self.lan_poll_enabled and not self._api_enabled():
            self._publish_payloads({}, {"timestamp": time.time()})

    def _api_enabled(self):
        return bool(self.api_url and self.application_key and self.user_key and self.mac_address)

    def _fetch_api_payload(self):
        """Fetch normalized outdoor fields from the Ecowitt cloud API.

        The LAN query format differs between gateway firmware versions and does
        not reliably include solar/rain fields. The API response has stable
        logical names, so it is used when the optional MAC address is configured.
        """
        query = urlencode({
            "application_key": self.application_key,
            "api_key": self.user_key,
            "mac": self.mac_address,
            "call_back": "all",
        })
        request = Request(
            f"{self.api_url}/api/v3/device/real_time?{query}",
            headers={"Accept": "application/json", "User-Agent": "HomeAutomation_G1"},
        )
        with urlopen(request, timeout=8) as response:
            document = json.loads(response.read().decode("utf-8"))
        if document.get("code") not in (None, 0, "0"):
            raise RuntimeError(document.get("msg", f"API returned code {document.get('code')}"))
        return self._normalise_api_payload(document.get("data", document))

    @classmethod
    def _normalise_api_payload(cls, payload):
        def measurement_in(section_names, value_names):
            section = cls._find_section(payload, section_names)
            measurement = cls._find_measurement(section, value_names)
            if measurement is None:
                measurement = cls._find_measurement(payload, value_names)
            if measurement is None:
                return None, ""
            return cls._as_float(measurement[0]), measurement[1]

        temperature, temperature_unit = measurement_in(
            ("outdoor", "outdoor_temperature"), ("temperature", "temp", "temp_c"))
        humidity, _ = measurement_in(("outdoor",), ("humidity", "humidity_pct"))
        indoor_temperature, indoor_temperature_unit = measurement_in(
            ("indoor", "indoor_temperature"), ("temperature", "temp", "temp_c")
        )
        indoor_humidity, _ = measurement_in(
            ("indoor", "indoor_temperature"), ("humidity", "humidity_pct")
        )
        indoor_pressure, _ = measurement_in(
            ("indoor", "indoor_temperature"), ("pressure", "barom", "barometer")
        )
        solar, _ = measurement_in(
            ("solar_and_uvi", "solar", "light"),
            ("solar", "solarradiation", "solar_radiation", "light", "lux"))
        rain_rate, rain_rate_unit = measurement_in(
            ("rainfall_piezo", "rain", "rainfall"),
            ("rain_rate", "rainrate", "rain_rate_mm"))
        rain_daily, rain_daily_unit = measurement_in(
            ("rainfall_piezo", "rain", "rainfall"),
            ("daily", "dailyrain", "daily_rain", "daily_mm"))
        rain_event, rain_event_unit = measurement_in(
            ("rainfall_piezo", "rain", "rainfall"),
            ("event", "eventrain", "event_rain"))
        rain_week, rain_week_unit = measurement_in(
            ("rainfall_piezo", "rain", "rainfall"),
            ("weekly", "weeklyrain", "weekly_rain"))
        rain_month, rain_month_unit = measurement_in(
            ("rainfall_piezo", "rain", "rainfall"),
            ("monthly", "monthlyrain", "monthly_rain"))
        rain_year, rain_year_unit = measurement_in(
            ("rainfall_piezo", "rain", "rainfall"),
            ("yearly", "yearlyrain", "yearly_rain"))
        rain_total, rain_total_unit = measurement_in(
            ("rainfall_piezo", "rain", "rainfall"),
            ("total", "totalrain", "total_rain"))
        wind_speed, wind_speed_unit = measurement_in(
            ("wind",), ("wind_speed", "windspeed", "speed"))
        wind_gust, wind_gust_unit = measurement_in(("wind",), ("wind_gust", "windgust", "gust"))
        wind_direction, _ = measurement_in(
            ("wind",), ("wind_direction", "winddir", "direction"))

        temperature = cls._fahrenheit_to_celsius(temperature, temperature_unit)
        indoor_temperature = cls._fahrenheit_to_celsius(
            indoor_temperature, indoor_temperature_unit
        )
        if indoor_pressure is not None and not 800.0 <= indoor_pressure <= 1100.0:
            indoor_pressure = None
        rain_rate = cls._inches_to_mm(rain_rate, rain_rate_unit)
        rain_daily = cls._inches_to_mm(rain_daily, rain_daily_unit)
        rain_event = cls._inches_to_mm(rain_event, rain_event_unit)
        rain_week = cls._inches_to_mm(rain_week, rain_week_unit)
        rain_month = cls._inches_to_mm(rain_month, rain_month_unit)
        rain_year = cls._inches_to_mm(rain_year, rain_year_unit)
        rain_total = cls._inches_to_mm(rain_total, rain_total_unit)
        wind_speed = cls._mph_to_kmh(wind_speed, wind_speed_unit)
        wind_gust = cls._mph_to_kmh(wind_gust, wind_gust_unit)

        result = {"timestamp": time.time()}
        cls._set_if_number(result, "temperature", temperature)
        cls._set_if_number(result, "outside_temp", temperature)
        cls._set_if_number(result, "humidity", humidity)
        cls._set_if_number(result, "solar_radiation", solar)
        cls._set_if_number(result, "outside_light_w_m2", solar)
        cls._set_if_number(result, "rain_rate", rain_rate)
        cls._set_if_number(result, "rain_today", rain_daily)
        cls._set_if_number(result, "rain_event", rain_event)
        cls._set_if_number(result, "rain_week", rain_week)
        cls._set_if_number(result, "rain_month", rain_month)
        cls._set_if_number(result, "rain_year", rain_year)
        cls._set_if_number(result, "rain_total", rain_total)
        cls._set_if_number(result, "wind_speed", wind_speed)
        cls._set_if_number(result, "wind_speed_kmh", wind_speed)
        cls._set_if_number(result, "wind_gust", wind_gust)
        cls._set_if_number(result, "wind_direction", wind_direction)
        result.update(cls._extract_soil_moisture(payload))
        indoor_result = {"device_name": "ecowitt-indoor", "timestamp": time.time()}
        cls._set_if_number(indoor_result, "temperature", indoor_temperature)
        cls._set_if_number(indoor_result, "humidity", indoor_humidity)
        cls._set_if_number(indoor_result, "pressure", indoor_pressure)
        return result, indoor_result if len(indoor_result) > 2 else {}

    @classmethod
    def _extract_soil_moisture(cls, payload):
        """Collect WH51 soil moisture channels (soil_ch1..soil_ch16) as percentages."""
        result = {}
        for channel in range(1, 17):
            section = cls._find_section(payload, (f"soil_ch{channel}",))
            if not isinstance(section, dict):
                continue
            measurement = cls._find_measurement(
                section, ("soilmoisture", "soil_moisture", "moisture"))
            if measurement is not None:
                value = cls._as_float(measurement[0])
                if value is not None and 0.0 <= value <= 100.0:
                    result[f"soil_moisture_ch{channel}"] = value
            battery = cls._find_measurement(section, ("battery", "soilbatt", "batt"))
            if battery is not None:
                value = cls._as_float(battery[0])
                if value is not None:
                    result[f"soil_battery_ch{channel}"] = value
        return result

    @staticmethod
    def _find_section(value, names):
        if isinstance(value, dict):
            for key, child in value.items():
                if key.lower() in names:
                    return child
                found = EcowittLanIngestionDaemon._find_section(child, names)
                if found is not None:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = EcowittLanIngestionDaemon._find_section(child, names)
                if found is not None:
                    return found
        return None

    @staticmethod
    def _find_value(value, names):
        measurement = EcowittLanIngestionDaemon._find_measurement(value, names)
        return measurement[0] if measurement else None

    @staticmethod
    def _find_measurement(value, names):
        if isinstance(value, dict):
            for key, child in value.items():
                if key.lower() in names:
                    if isinstance(child, dict):
                        measured_value = child.get("value", child.get("val"))
                        if measured_value is not None:
                            return measured_value, str(child.get("unit", ""))
                    elif not isinstance(child, list):
                        return child, ""
            for child in value.values():
                found = EcowittLanIngestionDaemon._find_measurement(child, names)
                if found is not None:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = EcowittLanIngestionDaemon._find_measurement(child, names)
                if found is not None:
                    return found
        return None

    @staticmethod
    def _as_float(value):
        try:
            return float(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _set_if_number(target, key, value):
        if value is not None:
            target[key] = value

    @staticmethod
    def _fahrenheit_to_celsius(value, unit):
        if value is not None and "f" in unit.lower():
            return round((value - 32.0) * 5.0 / 9.0, 1)
        return value

    @staticmethod
    def _inches_to_mm(value, unit):
        if value is not None and "in" in unit.lower():
            return round(value * 25.4, 2)
        return value

    @staticmethod
    def _mph_to_kmh(value, unit):
        if value is not None and "mph" in unit.lower():
            return round(value * 1.60934, 1)
        return value

    def _generate_simulated_dual_telemetry(self):
        """Generates realistic changing indoor and outdoor trends for local PC testing."""
        import random
        simulated_outdoor_temp = round(14.5 + random.uniform(-0.1, 0.1), 1)
        outdoor_payload = {
            "temperature": simulated_outdoor_temp,
            "outside_temp": simulated_outdoor_temp,
            "humidity": random.randint(62, 70),
            "outside_light_w_m2": round(random.uniform(12, 200), 1),
            "solar_radiation": round(random.uniform(12, 200), 1),
            "rain_rate": 0.0,
            "rain_today": round(random.uniform(0, 4), 1),
            "rain_event": 0.0,
            "wind_speed": round(16.5 + random.uniform(-1.0, 2.0), 1),
            "wind_speed_kmh": round(16.5 + random.uniform(-1.0, 2.0), 1),
            "wind_gust": round(random.uniform(20, 35), 1),
            "wind_direction": random.randint(0, 359),
            "soil_moisture_ch1": random.randint(30, 60),
            "soil_battery_ch1": round(random.uniform(1.4, 1.6), 2),
            "timestamp": time.time()
        }

        indoor_payload = {
            "device_name": "ecowitt-indoor",
            "temperature": round(21.8 + random.uniform(-0.05, 0.05), 1),
            "humidity": random.randint(45, 50),
            "pressure": round(1014.5 + random.uniform(-0.2, 0.2), 1),
            "timestamp": time.time()
        }
        self._publish_payloads(indoor_payload, outdoor_payload)

    def _record_history(self, source, payload):
        """Keeps every numeric reading (weather, soil moisture, ...) for long-term charts."""
        if not payload:
            return
        fields = {
            key: value
            for key, value in payload.items()
            if key != "timestamp"
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        }
        if fields:
            self.history.record({"source": source, **fields}, key=source)

    def _publish_payloads(self, indoor_dict, outdoor_dict):
        # Soil readings read directly from the gateway take precedence over cloud values.
        if self._local_soil:
            outdoor_dict = {**outdoor_dict, **self._local_soil}
        names = load_soil_names()
        for key in list(outdoor_dict):
            if key.startswith("soil_moisture_ch") and key[16:].isdigit():
                name = names.get(int(key[16:]))
                if name:
                    outdoor_dict[f"soil_name_ch{key[16:]}"] = name
        rain_today = outdoor_dict.get("rain_today")
        if isinstance(rain_today, (int, float)) and not isinstance(rain_today, bool):
            self.rain_history.record(datetime.datetime.now(), rain_today)
        # 1. Standard outdoor metrics
        self._record_history(OUTDOOR_ECOWITT_SOURCE, outdoor_dict)
        self._record_history(indoor_dict.get("device_name", "ecowitt-indoor"), indoor_dict)
        self.mqtt_client.publish("home/environment/ecowitt", json.dumps(outdoor_dict), retain=True)

        if indoor_dict:
            self.mqtt_client.publish(
                "home/environment/ecowitt-indoor",
                json.dumps(indoor_dict),
                retain=True,
            )
        print("[ECOWITT SYNC] Dispatched outdoor and indoor telemetry parameters.")


if __name__ == "__main__":
    daemon = EcowittLanIngestionDaemon()
    daemon.init_mqtt()
    try:
        daemon.start_polling_loop()
    except KeyboardInterrupt:
        print("\n[SHUTDOWN] Halting Ecowitt weather ingestion loops safely.")
        if daemon.mqtt_client:
            daemon.mqtt_client.loop_stop()
