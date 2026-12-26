import datetime
import sys
import time
import json
import math
import threading
from pathlib import Path
import configparser
import yaml

project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

try:
    import RPi.GPIO as GPIO
except ImportError:
    GPIO = None

try:
    import lgpio
except ImportError:
    lgpio = None

IS_RASPI = GPIO is not None or lgpio is not None
RELAY_ON = 0
RELAY_OFF = 1
SETPOINT_HYSTERESIS_C = 0.5
VACATION_EXERCISE_SECONDS = 300
SETTINGS_SAVE_DELAY_SECONDS = 10
FORECAST_START_MARGIN_C = 2.0
BLIND_RELEASE_DELAY_SECONDS = 1800

try:
    import paho.mqtt.client as mqtt
except ImportError:
    print("[CRITICAL] 'paho-mqtt' library missing. Run 'pip install paho-mqtt'.")
    sys.exit(1)

from libraries.paho_compat import create_client
from libraries.environment_metrics import (
    OUTDOOR_ECOWITT_SOURCE,
    indoor_temperature_average,
    temperature_value,
)
from libraries.hvac_settings import HvacSettingsStore
from libraries.duct_valves import DuctValveController
from libraries.history_log import HistoryLog
from libraries.solar import load_location


class HvacHardwareDaemon:
    """
    Independent background loop driving real-time Raspberry Pi GPIO relays
    from temperature telemetry published by the living-area environment daemon.
    """
    RELAY_HEAT = 26  # Waveshare RPi Relay Board CH1, physical pin 37
    RELAY_COOL = 20  # Waveshare RPi Relay Board CH2, physical pin 38
    RELAY_FAN = 21  # Waveshare RPi Relay Board CH3, physical pin 40

    def __init__(self):
        print(f"[INIT] Launching HVAC Daemon Subsystem. Platform Native Pi = {IS_RASPI}")

        # Load configuration values
        self.broker_ip = self._load_broker_config()

        # Operational Boundaries (Synchronised via UI / Retained Broker Messages)
        self._settings_lock = threading.RLock()
        self._settings_dirty_since = None
        self.t_min = 20.0
        self.t_max = 24.0
        self.fan_preheat_seconds = 60.0
        self.fan_postrun_seconds = 120.0
        self.min_run_seconds = 300.0
        self.max_run_seconds = 600.0
        self.rest_seconds = 300.0
        self.vacation_start = None
        self.vacation_end = None
        self.vacation_start_time = datetime.time(hour=18)
        self.vacation_end_time = datetime.time(hour=9)
        self.vacation_last_exercise_date = None
        self.vacation_exercise_target = None
        self.empty_house_date = None
        self.empty_house_start_time = None
        self.empty_house_end_time = None
        self.settings_store = HvacSettingsStore()
        self._load_persisted_settings()

        # Run State Machine Flags
        self.current_state = "OFF"  # Expected options: OFF, HEATING, COOLING
        self.sequence_state = "OFF"
        self.pending_state = None
        self.sequence_started_at = time.time()
        self.active_run_started_at = None
        self.in_rest_period = False
        self.rest_start_time = 0.0
        self.blind_pre_close_triggered = False
        self.blind_release_due = None
        self.blind_reset_date = None
        self.latest_inside_temperature = None
        self.indoor_sensor_count = 0
        self.environment_sources = {}
        self.manual_target = None
        self.manual_fan_requested = False
        self.forecast_high = None
        self.forecast_low = None
        self.heater_relay_on = False
        self.cooler_relay_on = False
        self.fan_relay_on = False
        self.history = HistoryLog("hvac")
        self._last_history_state = None
        self.gpio_ready = False
        self.client = None
        self._gpio_backend = None
        self._lgpio_chip = None
        self.actuator_backend, self.matter_command_topic = self._load_actuator_config()
        (
            self.blind_normal_margin_c,
            self.blind_away_margin_c,
        ) = self._load_blind_close_margins()
        self.duct_valves = DuctValveController(
            lambda: self.client, load_location(), self._load_duct_valve_settings()
        )
        if self.actuator_backend == "matter":
            print("[HVAC] Matter thermostat actuator selected; GPIO relay outputs are disabled.")
        elif IS_RASPI:
            if GPIO is not None:
                try:
                    GPIO.setmode(GPIO.BCM)
                    GPIO.setwarnings(False)
                    for pin in (self.RELAY_HEAT, self.RELAY_COOL, self.RELAY_FAN):
                        GPIO.setup(pin, GPIO.OUT, initial=GPIO.HIGH)
                    self._gpio_backend = "rpi_gpio"
                    self.gpio_ready = True
                    self._write_relays("OFF")
                except Exception as error:
                    print(f"[GPIO WARN] RPi.GPIO initialization failed: {error}")
            if not self.gpio_ready and lgpio is not None:
                try:
                    self._lgpio_chip = lgpio.gpiochip_open(0)
                    for pin in (self.RELAY_HEAT, self.RELAY_COOL, self.RELAY_FAN):
                        lgpio.gpio_claim_output(self._lgpio_chip, pin, RELAY_OFF)
                    self._gpio_backend = "lgpio"
                    self.gpio_ready = True
                    self._write_relays("OFF")
                    print("[GPIO] Using lgpio relay backend.")
                except Exception as error:
                    if self._lgpio_chip is not None:
                        lgpio.gpiochip_close(self._lgpio_chip)
                        self._lgpio_chip = None
                    print(f"[GPIO ERROR] Could not configure lgpio relay outputs: {error}")
            if not self.gpio_ready:
                print(
                    "[GPIO ERROR] Relay outputs are unavailable. Install python3-lgpio "
                    "on newer Raspberry Pi hardware."
                )
        else:
            print("[GPIO ERROR] No supported GPIO library is available; relay outputs are disabled.")

    def _load_actuator_config(self):
        config_path = project_root / "config" / "hvac-actuator.yml"
        try:
            with config_path.open(encoding="utf-8") as config_file:
                config = yaml.safe_load(config_file) or {}
            backend = str(config.get("backend", "relay")).lower()
            if backend not in ("relay", "matter"):
                raise ValueError("backend must be relay or matter")
            matter = config.get("matter", {})
            if not isinstance(matter, dict):
                raise ValueError("matter must be a mapping")
            return backend, str(
                matter.get("command-topic", "home/hvac/matter/command")
            )
        except (OSError, TypeError, ValueError, yaml.YAMLError) as error:
            raise RuntimeError(f"Invalid HVAC actuator configuration: {error}") from error

    @staticmethod
    def _load_blind_close_margins(settings_path=None):
        path = settings_path or project_root / "config" / "blind-settings.yml"
        defaults = (0.5, 3.0)
        try:
            with Path(path).open(encoding="utf-8") as settings_file:
                settings = yaml.safe_load(settings_file) or {}
            if not isinstance(settings, dict):
                raise ValueError("configuration must be a mapping")
            solar = settings.get("solar_closing", {})
            if not isinstance(solar, dict):
                raise ValueError("solar_closing must be a mapping")
            values = (
                solar.get("normal_margin_c", defaults[0]),
                solar.get("away_margin_c", defaults[1]),
            )
            if any(isinstance(value, bool) for value in values):
                raise ValueError("solar closing margins must be non-negative finite numbers")
            margins = tuple(float(value) for value in values)
            if any(not math.isfinite(value) or value < 0 for value in margins):
                raise ValueError("solar closing margins must be non-negative finite numbers")
            return margins
        except (OSError, TypeError, ValueError, OverflowError, yaml.YAMLError) as error:
            print(f"[CONFIG ERROR] Invalid solar blind settings in {path}: {error}; "
                  f"using margins {defaults[0]}°C and {defaults[1]}°C.")
            return defaults

    def _write_relays(self, mode: str):
        """
        Commands the active-low Waveshare RPi Relay Board while enforcing
        mutually exclusive heating and cooling outputs.
        """
        self.heater_relay_on = mode == "HEATING"
        self.cooler_relay_on = mode == "COOLING"
        self.fan_relay_on = mode in ("HEATING", "COOLING", "FAN")

        if self.actuator_backend == "matter":
            if self.client is not None:
                self.client.publish(
                    self.matter_command_topic,
                    json.dumps({"mode": mode}),
                    qos=1,
                    retain=False,
                )
            return

        if not self.gpio_ready:
            return

        try:
            if self._gpio_backend == "lgpio":
                write = lambda pin, value: lgpio.gpio_write(
                    self._lgpio_chip, pin, value
                )
            else:
                write = GPIO.output

            # The Waveshare inputs are active-low. Drop both appliances first
            # so no transition can briefly energize heating and cooling together.
            write(self.RELAY_HEAT, RELAY_OFF)
            write(self.RELAY_COOL, RELAY_OFF)

            if mode == "HEATING":
                write(self.RELAY_FAN, RELAY_ON)
                write(self.RELAY_HEAT, RELAY_ON)
            elif mode == "COOLING":
                write(self.RELAY_FAN, RELAY_ON)
                write(self.RELAY_COOL, RELAY_ON)
            elif mode == "FAN":
                write(self.RELAY_FAN, RELAY_ON)
            else:
                write(self.RELAY_FAN, RELAY_OFF)
        except Exception as e:
            print(f"[GPIO ERROR] Failed writing Waveshare relay outputs: {e}")


    def _load_broker_config(self) -> str:
        config_path = Path(__file__).resolve().parent.parent / "config.ini"
        if config_path.exists():
            try:
                config = configparser.ConfigParser()
                config.read(str(config_path))
                return config.get("MQTT", "broker", fallback="localhost")
            except Exception:
                pass
        return "localhost"

    def start(self):
        """Initializes network broker pipelines and core processing timers."""
        self.client = create_client()
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

        try:
            self.client.connect(self.broker_ip, 1883, keepalive=60)
            self.client.loop_start()
        except Exception as e:
            print(f"[NETWORK ERROR] Broker handshake failed: {e}")

        # Primary Core Execution Loop
        print("[RUNNING] Safety management matrix armed. Processing cycles active.")
        try:
            while True:
                self._process_control_tick()
                self._persist_settings_if_stable()
                time.sleep(5.0)  # Evaluate state transformations every 5 seconds
        except KeyboardInterrupt:
            print("[SHUTDOWN] Terminating background daemons. Isolating contactors.")
            self._persist_settings_if_stable(force=True)
            self._write_relays("OFF")
            self.client.loop_stop()

    def _persist_settings_if_stable(self, force=False):
        """Writes settings once they have not changed for SETTINGS_SAVE_DELAY_SECONDS."""
        with self._settings_lock:
            if self._settings_dirty_since is None:
                return
            if not force and time.time() - self._settings_dirty_since < SETTINGS_SAVE_DELAY_SECONDS:
                return
            try:
                self.settings_store.save(self._settings_payload())
                self._settings_dirty_since = None
            except OSError as error:
                # Keep the pending save and retry after another stable interval.
                self._settings_dirty_since = time.time()
                print(f"[SETTINGS ERROR] Unable to persist HVAC settings: {error}")

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        print(f"[MQTT] Connected successfully to broker ({self.broker_ip}). Listening for adjustments...")
        # Subscribe to dynamic UI targets
        self.client.subscribe("home/hvac/settings")
        self.client.subscribe("home/hvac/command")
        self.client.subscribe("home/environment/#")
        self.client.publish(
            "home/blinds/command",
            json.dumps({"action": "RELEASE_HVAC_LOCKS"}),
        )
        print("[AUTOMATION] Released any stale HVAC blind locks at startup.")

    def _on_message(self, client, userdata, msg):
        try:
            if msg.topic == "home/hvac/settings":
                payload = json.loads(msg.payload.decode("utf-8"))
                settings = self.settings_store.normalize(
                    {**self._settings_payload(), **payload}
                )
                with self._settings_lock:
                    self._apply_settings(settings)
                    self._settings_dirty_since = time.time()
                print(
                    f"[SETTINGS UPDATED] Min: {self.t_min}°C | Max: {self.t_max}°C | "
                    f"Preheat: {self.fan_preheat_seconds}s | Postrun: {self.fan_postrun_seconds}s"
                )
            elif msg.topic == "home/hvac/command":
                payload = json.loads(msg.payload.decode("utf-8"))
                self._handle_manual_command(payload.get("action"))
            elif msg.topic == "home/environment/forecast":
                payload = json.loads(msg.payload.decode("utf-8"))
                self._record_forecast(payload)
            elif (
                msg.topic.startswith("home/environment/")
                and msg.topic != "home/environment/inside"
            ):
                payload = json.loads(msg.payload.decode("utf-8"))
                self._record_environment_source(msg.topic, payload)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as e:
            print(f"[PARSE EXCEPTION] Bad configuration update payload structure: {e}")

    def _record_forecast(self, payload):
        days = payload.get("forecast_set") if isinstance(payload, dict) else None
        if not isinstance(days, list) or not days:
            return
        today = min(
            (day for day in days if isinstance(day, dict) and "day_index" in day),
            key=lambda day: day["day_index"],
            default=None,
        )
        if today is None:
            return
        with self._settings_lock:
            self.forecast_high = self._optional_float(today.get("expected_max"))
            self.forecast_low = self._optional_float(today.get("expected_min"))

    @staticmethod
    def _optional_float(value):
        try:
            return None if value is None else float(value)
        except (TypeError, ValueError):
            return None

    def _handle_manual_command(self, action):
        action = str(action or "").upper()
        if action not in ("HEATING", "COOLING", "FAN", "AUTO"):
            raise ValueError(f"Unsupported HVAC command: {action}")

        with self._settings_lock:
            if action == "AUTO":
                self.manual_target = None
                self.manual_fan_requested = False
                if self.sequence_state.startswith("MANUAL_"):
                    self.current_state = "OFF"
                    self.sequence_state = "OFF"
                    self.pending_state = None
                    self.active_run_started_at = None
                    self._write_relays("OFF")
                self.client.publish(
                    "home/blinds/command",
                    json.dumps(
                        {
                            "action": "RESET_AUTOMATION_HOLDS",
                            "reason": "HVAC_AUTO",
                        }
                    ),
                )
                print("[MANUAL CONTROL] Returned HVAC control to automatic mode.")
            elif action == "FAN":
                if self.sequence_state in (
                    "PREHEAT",
                    "HEATING",
                    "COOLING",
                    "MANUAL_PREHEAT",
                    "MANUAL_HEATING",
                    "MANUAL_COOLING",
                ):
                    self.manual_fan_requested = False
                    self._start_manual_postrun(time.time())
                else:
                    self.manual_fan_requested = not self.manual_fan_requested
            elif (
                self.manual_target == action
                and self.sequence_state in ("MANUAL_PREHEAT", f"MANUAL_{action}")
            ):
                self._start_manual_postrun(time.time())
            else:
                if self._rest_active(time.time()):
                    print(f"[MANUAL CONTROL] Ignored {action}; HVAC is in its mandatory rest period.")
                    self._process_control_tick_locked()
                    return
                self.manual_target = action
                self.current_state = "OFF"
                self.active_run_started_at = None
                self.sequence_state = "MANUAL_PREHEAT"
                self.sequence_started_at = time.time()
                self._write_relays("FAN")
                if self.fan_preheat_seconds == 0:
                    self._start_manual_active_run(action)

            self._process_control_tick_locked()
            print(
                f"[MANUAL CONTROL] Requested {action}; "
                f"sequence is {self.sequence_state}."
            )

    def _record_environment_source(self, topic, payload):
        if topic == "home/environment/ecowitt":
            source_key = OUTDOOR_ECOWITT_SOURCE
        else:
            source_key = (
                payload.get("hostname")
                or payload.get("device_name")
                or topic.rsplit("/", 1)[-1]
            )
        self.environment_sources[source_key] = payload
        (
            self.latest_inside_temperature,
            self.indoor_sensor_count,
        ) = indoor_temperature_average(self.environment_sources)

    @staticmethod
    def _settings_are_valid(settings: dict) -> bool:
        values = tuple(settings.values())
        return (
            all(math.isfinite(value) for value in values)
            and settings["t_min"] < settings["t_max"]
            and settings["min_run_seconds"] > 0
            and settings["max_run_seconds"] >= settings["min_run_seconds"]
            and settings["fan_preheat_seconds"] >= 0
            and settings["fan_postrun_seconds"] >= 0
            and settings["rest_seconds"] >= 0
        )

    def _load_persisted_settings(self):
        settings = self.settings_store.load()
        if not settings:
            return
        self._apply_settings(settings)

    def _apply_settings(self, settings):
        self.t_min = settings["target_min"]
        self.t_max = settings["target_max"]
        self.fan_preheat_seconds = settings["fan_preheat_seconds"]
        self.fan_postrun_seconds = settings["fan_postrun_seconds"]
        self.min_run_seconds = settings["min_run_seconds"]
        self.max_run_seconds = settings["max_run_seconds"]
        self.rest_seconds = settings["rest_seconds"]
        self.vacation_start = self._date_from_settings(settings["vacation_start"])
        self.vacation_end = self._date_from_settings(settings["vacation_end"])
        self.vacation_start_time = self._time_from_settings(
            settings["vacation_start_time"]
        )
        self.vacation_end_time = self._time_from_settings(
            settings["vacation_end_time"]
        )
        self.vacation_last_exercise_date = self._date_from_settings(
            settings["vacation_last_exercise_date"]
        )
        self.empty_house_date = self._date_from_settings(settings["empty_house_date"])
        self.empty_house_start_time = self._optional_time_from_settings(
            settings["empty_house_start_time"]
        )
        self.empty_house_end_time = self._optional_time_from_settings(
            settings["empty_house_end_time"]
        )

    @staticmethod
    def _date_from_settings(value):
        return datetime.date.fromisoformat(value) if value else None

    @staticmethod
    def _time_from_settings(value):
        return datetime.time.fromisoformat(value)

    @staticmethod
    def _optional_time_from_settings(value):
        return datetime.time.fromisoformat(value) if value else None

    def _settings_payload(self):
        return {
            "target_min": self.t_min,
            "target_max": self.t_max,
            "fan_preheat_seconds": self.fan_preheat_seconds,
            "fan_postrun_seconds": self.fan_postrun_seconds,
            "min_run_seconds": self.min_run_seconds,
            "max_run_seconds": self.max_run_seconds,
            "rest_seconds": self.rest_seconds,
            "vacation_start": (
                self.vacation_start.isoformat() if self.vacation_start else None
            ),
            "vacation_end": self.vacation_end.isoformat() if self.vacation_end else None,
            "vacation_start_time": self.vacation_start_time.strftime("%H:%M"),
            "vacation_end_time": self.vacation_end_time.strftime("%H:%M"),
            "vacation_last_exercise_date": (
                self.vacation_last_exercise_date.isoformat()
                if self.vacation_last_exercise_date
                else None
            ),
            "empty_house_date": (
                self.empty_house_date.isoformat() if self.empty_house_date else None
            ),
            "empty_house_start_time": (
                self.empty_house_start_time.strftime("%H:%M")
                if self.empty_house_start_time
                else None
            ),
            "empty_house_end_time": (
                self.empty_house_end_time.strftime("%H:%M")
                if self.empty_house_end_time
                else None
            ),
        }

    def _load_duct_valve_settings(self):
        try:
            with (project_root / "config" / "hvac-actuator.yml").open(
                "r", encoding="utf-8"
            ) as config_file:
                settings = (yaml.safe_load(config_file) or {}).get("duct-valves") or {}
            return settings if isinstance(settings, dict) else {}
        except (OSError, yaml.YAMLError):
            return {}

    def _process_control_tick(self):
        with self._settings_lock:
            self._process_control_tick_locked()
            self._process_blind_release(time.time())
            self.duct_valves.update(
                datetime.datetime.now().astimezone(),
                self.current_state in ("HEATING", "COOLING"),
            )

    def _process_control_tick_locked(self):
        """Evaluates HVAC safety rules, time tracking metrics, and structural thresholds."""
        current_temp = self.latest_inside_temperature
        now = time.time()
        if self._process_vacation_control(now, current_temp):
            self._blinds_for_overheat_while_away(current_temp)
            self._broadcast_status_telemetry(current_temp)
            return
        if self._process_empty_house_control(now):
            self._blinds_for_overheat_while_away(current_temp)
            self._broadcast_status_telemetry(current_temp)
            return

        if self.sequence_state.startswith("MANUAL_") or self.manual_fan_requested:
            self._process_manual_control_tick(now)
            self._broadcast_status_telemetry(current_temp)
            return

        if current_temp is None:
            if self.current_state != "OFF" or self.sequence_state != "OFF":
                print("[SAFETY] No valid indoor temperature is available. Turning HVAC outputs off.")
                self.current_state = "OFF"
                self.sequence_state = "OFF"
                self.pending_state = None
                self.active_run_started_at = None
                self._write_relays("OFF")
                self._release_hvac_blind_locks()
            self._broadcast_status_telemetry(current_temp)
            return

        if self.sequence_state == "POSTRUN":
            if now - self.sequence_started_at >= self.fan_postrun_seconds:
                self.sequence_state = "OFF"
                self.pending_state = None
                self._write_relays("OFF")
                self._release_hvac_blind_locks()
            self._broadcast_status_telemetry(current_temp)
            return

        if self.in_rest_period:
            if now - self.rest_start_time >= self.rest_seconds:
                print("[SAFETY] Mandatory runtime rest interval cleared. Resuming control access.")
                self.in_rest_period = False
            else:
                self._broadcast_status_telemetry(current_temp)
                return

        target_state = self._requested_state(current_temp)

        if self.sequence_state == "PREHEAT":
            if target_state != self.pending_state:
                if target_state == "OFF":
                    self.sequence_state = "OFF"
                    self.pending_state = None
                    self._write_relays("OFF")
                    self._release_hvac_blind_locks()
                else:
                    self.pending_state = target_state
                    self.sequence_started_at = now
            elif now - self.sequence_started_at >= self.fan_preheat_seconds:
                self._start_active_run(self.pending_state, now)
            self._broadcast_status_telemetry(current_temp)
            return

        if self.current_state in ("HEATING", "COOLING"):
            active_duration = now - self.active_run_started_at
            if active_duration >= self.max_run_seconds:
                print(f"[SAFETY] Maximum active run reached during {self.current_state}. Entering rest.")
                self._end_active_run(now, start_rest=True)
            elif target_state != self.current_state and active_duration >= self.min_run_seconds:
                print(f"[STATE TRANSITION] Ending {self.current_state} after minimum run period.")
                self._end_active_run(now)
            self._broadcast_status_telemetry(current_temp)
            return

        if target_state != "OFF":
            self._start_preheat(target_state, now)
        else:
            self._maybe_close_blinds(current_temp)
        self._broadcast_status_telemetry(current_temp)

    def _process_empty_house_control(self, now):
        if not self._is_empty_house_active(datetime.datetime.fromtimestamp(now)):
            return False

        if (
            self.current_state in ("HEATING", "COOLING")
            or self.sequence_state in ("PREHEAT", "MANUAL_PREHEAT", "MANUAL_HEATING", "MANUAL_COOLING")
        ):
            self.manual_target = None
            self.manual_fan_requested = False
            self._end_active_run(now)
            return True

        if self.sequence_state == "POSTRUN":
            if now - self.sequence_started_at >= self.fan_postrun_seconds:
                self.sequence_state = "OFF"
                self.pending_state = None
                self._write_relays("OFF")
                self._release_hvac_blind_locks()
            return True

        self.manual_target = None
        self.manual_fan_requested = False
        self.pending_state = None
        self.sequence_state = "OFF"
        if self.heater_relay_on or self.cooler_relay_on or self.fan_relay_on:
            self._write_relays("OFF")
        return True

    def _is_empty_house_active(self, current_datetime):
        if (
            self.empty_house_date != current_datetime.date()
            or self.empty_house_start_time is None
            or self.empty_house_end_time is None
        ):
            return False
        start = datetime.datetime.combine(
            self.empty_house_date,
            self.empty_house_start_time,
        ) + datetime.timedelta(minutes=30)
        end = datetime.datetime.combine(
            self.empty_house_date,
            self.empty_house_end_time,
        ) - datetime.timedelta(hours=1)
        return start <= current_datetime < end

    def _process_vacation_control(self, now, current_temp):
        current_datetime = datetime.datetime.fromtimestamp(now)
        today = current_datetime.date()
        self._clear_expired_vacation(current_datetime)
        if not self._is_vacation_active(current_datetime):
            return False

        if (
            self.manual_target is not None
            or self.manual_fan_requested
            or self.sequence_state.startswith("MANUAL_")
        ):
            self.manual_target = None
            self.manual_fan_requested = False
            if self.current_state in ("HEATING", "COOLING") or self.sequence_state in (
                "MANUAL_PREHEAT",
                "MANUAL_HEATING",
                "MANUAL_COOLING",
            ):
                self._end_active_run(now)
            else:
                self.current_state = "OFF"
                self.pending_state = None
                self.sequence_state = "OFF"
                self._write_relays("OFF")
            return True

        if self.sequence_state == "POSTRUN":
            if now - self.sequence_started_at >= self.fan_postrun_seconds:
                self.sequence_state = "OFF"
                self.pending_state = None
                self._write_relays("OFF")
                self._release_hvac_blind_locks()
            return True

        if self.vacation_exercise_target is not None:
            if self.sequence_state == "PREHEAT":
                if now - self.sequence_started_at >= self.fan_preheat_seconds:
                    self._start_active_run(self.vacation_exercise_target, now)
            elif self.current_state == self.vacation_exercise_target:
                if now - self.active_run_started_at >= VACATION_EXERCISE_SECONDS:
                    self._end_active_run(now)
                    self.vacation_exercise_target = None
            return True

        if self.current_state in ("HEATING", "COOLING") or self.sequence_state == "PREHEAT":
            self._end_active_run(now)
            return True

        if self._vacation_exercise_due(today):
            self.vacation_exercise_target = self._vacation_exercise_mode(current_temp)
            self.vacation_last_exercise_date = today
            self._save_vacation_progress()
            self._start_preheat(self.vacation_exercise_target, now)
        else:
            self.current_state = "OFF"
            self.pending_state = None
            if self.sequence_state != "OFF":
                self.sequence_state = "OFF"
            if self.heater_relay_on or self.cooler_relay_on or self.fan_relay_on:
                self._write_relays("OFF")
        return True

    def _clear_expired_vacation(self, current_datetime):
        if self.vacation_start is None or self.vacation_end is None:
            return
        expiry = datetime.datetime.combine(self.vacation_end, self.vacation_end_time)
        if current_datetime < expiry:
            return
        print("[VACATION] End date/time reached; clearing the vacation setting.")
        self.vacation_start = None
        self.vacation_end = None
        self.vacation_last_exercise_date = None
        self.vacation_exercise_target = None
        self._save_vacation_progress()
        self._publish_settings()

    def _publish_settings(self):
        # Displays take their settings from the retained broker message, so it must be refreshed.
        if self.client is None:
            return
        self.client.publish(
            "home/hvac/settings",
            json.dumps(self._settings_payload()),
            qos=1,
            retain=True,
        )

    def _is_vacation_active(self, current_datetime):
        if self.vacation_start is None or self.vacation_end is None:
            return False
        vacation_start = datetime.datetime.combine(
            self.vacation_start,
            self.vacation_start_time,
        )
        vacation_end = datetime.datetime.combine(
            self.vacation_end,
            self.vacation_end_time,
        )
        return vacation_start <= current_datetime < vacation_end

    def _vacation_exercise_due(self, today):
        return (
            (today - self.vacation_start).days % 7 == 0
            and self.vacation_last_exercise_date != today
        )

    def _vacation_exercise_mode(self, current_temp):
        midpoint = (self.t_min + self.t_max) / 2
        return "HEATING" if current_temp is None or current_temp <= midpoint else "COOLING"

    def _save_vacation_progress(self):
        try:
            self.settings_store.save(self._settings_payload())
            self._settings_dirty_since = None
        except OSError as error:
            print(f"[SETTINGS ERROR] Unable to persist vacation exercise: {error}")

    def _requested_state(self, current_temp: float) -> str:
        if self.manual_target in ("HEATING", "COOLING", "OFF"):
            return self.manual_target
        outdoor_temp = self._outdoor_temperature()
        midpoint = (self.t_min + self.t_max) / 2
        heating_active = self.current_state == "HEATING" or (
            self.sequence_state == "PREHEAT" and self.pending_state == "HEATING"
        )
        cooling_active = self.current_state == "COOLING" or (
            self.sequence_state == "PREHEAT" and self.pending_state == "COOLING"
        )
        heating_allowed = outdoor_temp is None or outdoor_temp <= midpoint
        cooling_allowed = outdoor_temp is None or outdoor_temp >= midpoint

        # A forecast that will reach the other set point means the house will warm
        # (or cool) by itself, so only start running when well outside the band.
        heat_start = self.t_min
        if self.forecast_high is not None and self.forecast_high > self.t_max:
            heat_start = self.t_min - FORECAST_START_MARGIN_C
        cool_start = self.t_max
        if self.forecast_low is not None and self.forecast_low < self.t_min:
            cool_start = self.t_max + FORECAST_START_MARGIN_C

        if heating_allowed and current_temp < (
            self.t_min + SETPOINT_HYSTERESIS_C
            if heating_active
            else heat_start
        ):
            return "HEATING"
        if cooling_allowed and current_temp > (
            self.t_max - SETPOINT_HYSTERESIS_C
            if cooling_active
            else cool_start
        ):
            return "COOLING"
        return "OFF"

    def _outdoor_temperature(self):
        outdoor_source = self.environment_sources.get(OUTDOOR_ECOWITT_SOURCE, {})
        return (
            temperature_value(outdoor_source)
            if isinstance(outdoor_source, dict)
            else None
        )

    def _process_manual_control_tick(self, now: float):
        if self.sequence_state == "MANUAL_PREHEAT":
            if now - self.sequence_started_at >= self.fan_preheat_seconds:
                self._start_manual_active_run(self.manual_target)
            return

        if self.sequence_state == "MANUAL_POSTRUN":
            if now - self.sequence_started_at >= self.fan_postrun_seconds:
                self.current_state = "OFF"
                self.sequence_state = (
                    "MANUAL_FAN" if self.manual_fan_requested else "MANUAL_OFF"
                )
                self._write_relays("FAN" if self.manual_fan_requested else "OFF")
            return

        if self.sequence_state in ("MANUAL_HEATING", "MANUAL_COOLING"):
            if (
                self.active_run_started_at is not None
                and now - self.active_run_started_at >= self.max_run_seconds
            ):
                print(f"[SAFETY] Maximum run reached during manual {self.current_state}. Entering rest.")
                self._start_manual_postrun(now, start_rest=True)
            return

        if self.manual_fan_requested:
            self.current_state = "OFF"
            self.sequence_state = "MANUAL_FAN"
            if not self.fan_relay_on:
                self._write_relays("FAN")
            return

        if self.sequence_state == "MANUAL_OFF":
            return

        self.current_state = "OFF"
        self.sequence_state = "OFF"
        self._write_relays("OFF")

    def _start_manual_active_run(self, target_state: str):
        self.current_state = target_state
        self.sequence_state = f"MANUAL_{target_state}"
        self.active_run_started_at = time.time()
        self._write_relays(target_state)

    def _start_manual_postrun(self, now: float, start_rest: bool = False):
        self.manual_target = "OFF"
        self.current_state = "OFF"
        self.active_run_started_at = None
        self.sequence_state = "MANUAL_POSTRUN"
        self.sequence_started_at = now
        if start_rest:
            self.in_rest_period = True
            self.rest_start_time = now
        self._write_relays("FAN")
        if self.fan_postrun_seconds == 0:
            self._process_manual_control_tick(now)

    def _rest_active(self, now: float) -> bool:
        if self.in_rest_period and now - self.rest_start_time >= self.rest_seconds:
            print("[SAFETY] Mandatory runtime rest interval cleared. Resuming control access.")
            self.in_rest_period = False
        return self.in_rest_period

    def _start_preheat(self, target_state: str, now: float):
        self.pending_state = target_state
        self.sequence_state = "PREHEAT"
        self.sequence_started_at = now
        self._write_relays("FAN")
        if target_state == "COOLING":
            self._maybe_close_blinds_for_state(target_state)
        if self.fan_preheat_seconds == 0:
            self._start_active_run(target_state, now)

    def _start_active_run(self, target_state: str, now: float):
        self.current_state = target_state
        self.pending_state = None
        self.sequence_state = target_state
        self.active_run_started_at = now
        self._write_relays(target_state)
        print(f"[STATE TRANSITION] Active {target_state} run started.")

    def _end_active_run(self, now: float, start_rest: bool = False):
        self.current_state = "OFF"
        self.active_run_started_at = None
        self.sequence_state = "POSTRUN"
        self.sequence_started_at = now
        self._write_relays("FAN" if self.fan_postrun_seconds > 0 else "OFF")
        if self.fan_postrun_seconds == 0:
            self.sequence_state = "OFF"
        if start_rest:
            self.in_rest_period = True
            self.rest_start_time = now

    def _blinds_for_overheat_while_away(self, current_temp):
        # Vacation and empty-house modes pause HVAC but blinds must still close when hot.
        if current_temp is None or self.current_state in ("HEATING", "COOLING"):
            return
        if self.sequence_state != "OFF":
            return
        self._maybe_close_blinds(current_temp, self.blind_away_margin_c)

    def _maybe_close_blinds(self, current_temp: float, margin_c: float | None = None):
        if margin_c is None:
            margin_c = self.blind_normal_margin_c
        if current_temp >= self.t_max - margin_c:
            self._maybe_close_blinds_for_state("COOLING")
        else:
            self._release_hvac_blind_locks()

    def _maybe_close_blinds_for_state(self, target_state: str):
        self.blind_release_due = None
        if not self.blind_pre_close_triggered:
            reason = "HVAC_PREHEAT" if target_state == "HEATING" else "HVAC_PRECOOL"
            print("[AUTOMATION] Issuing anticipatory blind close command.")
            self.client.publish("home/blinds/command", json.dumps({"action": "CLOSE", "reason": reason}))
            self.blind_pre_close_triggered = True

    def _release_hvac_blind_locks(self):
        """Schedules the unlock; blinds stay down until the HVAC has been idle for the delay."""
        if not self.blind_pre_close_triggered or self.blind_release_due is not None:
            return
        self.blind_release_due = time.time() + BLIND_RELEASE_DELAY_SECONDS
        print(
            f"[AUTOMATION] HVAC blind locks will release after "
            f"{BLIND_RELEASE_DELAY_SECONDS / 60:.0f} minutes of inactivity."
        )

    def _process_blind_release(self, now):
        today = datetime.date.fromtimestamp(now)
        if self.blind_reset_date != today:
            if self.blind_reset_date is not None:
                # The blind controller clears its own locks at midnight; drop ours to match.
                self.blind_pre_close_triggered = False
                self.blind_release_due = None
            self.blind_reset_date = today
        if not self.blind_pre_close_triggered or self.blind_release_due is None:
            return
        if self.current_state in ("HEATING", "COOLING") or self.sequence_state in (
            "PREHEAT",
            "MANUAL_PREHEAT",
            "MANUAL_HEATING",
            "MANUAL_COOLING",
        ):
            self.blind_release_due = None
            return
        if now < self.blind_release_due:
            return
        print("[AUTOMATION] Releasing HVAC blind locks.")
        self.client.publish(
            "home/blinds/command",
            json.dumps({"action": "RELEASE_HVAC_LOCKS"}),
        )
        self.blind_pre_close_triggered = False
        self.blind_release_due = None

    def _broadcast_status_telemetry(self, current_temp):
        """Pushes health data updates back out over the broker line to feed adaptive layouts."""
        telemetry_packet = {
            "temperature": current_temp,
            "indoor_sensor_count": self.indoor_sensor_count,
            "hvac_control_mode": (
                "MANUAL"
                if self.manual_target is not None or self.manual_fan_requested
                else "AUTO"
            ),
            "hvac_state": self.current_state,
            "hvac_in_rest": self.in_rest_period,
            "hvac_sequence_state": self.sequence_state,
            "hvac_pending_state": self._pending_display_state(),
            "hvac_transition_ends_at": self._transition_ends_at(),
            "heater_relay_on": self.heater_relay_on,
            "cooler_relay_on": self.cooler_relay_on,
            "fan_relay_on": self.fan_relay_on,
        }
        # Publish to separate sensor node trace targets to ensure clean modular consumption loops
        self.client.publish("home/environment/inside", json.dumps(telemetry_packet))
        self._record_history(current_temp)

    def _record_history(self, current_temp):
        state = (
            self.heater_relay_on,
            self.cooler_relay_on,
            self.fan_relay_on,
            self.t_min,
            self.t_max,
        )
        self.history.record(
            {
                "heating_setpoint": self.t_min,
                "cooling_setpoint": self.t_max,
                "heater_on": self.heater_relay_on,
                "cooler_on": self.cooler_relay_on,
                "fan_on": self.fan_relay_on,
                "hvac_state": self.current_state,
                "control_mode": (
                    "MANUAL"
                    if self.manual_target is not None or self.manual_fan_requested
                    else "AUTO"
                ),
                "indoor_temperature": current_temp,
            },
            force=state != self._last_history_state,
        )
        self._last_history_state = state

    def _pending_display_state(self):
        if self.sequence_state == "PREHEAT":
            return self.pending_state
        if self.sequence_state == "MANUAL_PREHEAT":
            return self.manual_target
        return None

    def _transition_ends_at(self):
        if self.sequence_state in ("PREHEAT", "MANUAL_PREHEAT"):
            return self.sequence_started_at + self.fan_preheat_seconds
        if self.sequence_state in ("POSTRUN", "MANUAL_POSTRUN"):
            return self.sequence_started_at + self.fan_postrun_seconds
        return None


if __name__ == "__main__":
    daemon = HvacHardwareDaemon()
    daemon.start()
