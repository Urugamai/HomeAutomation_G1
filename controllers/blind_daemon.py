import datetime
import json
import math
import os
import re
import sys
import threading
import time
from pathlib import Path
import configparser

project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

try:
    import yaml
except ImportError:
    yaml = None

try:
    import paho.mqtt.client as mqtt
except ImportError:
    print("[CRITICAL] 'paho-mqtt' library missing. Run 'pip install paho-mqtt'.")
    sys.exit(1)

from libraries.cbus_cover import COVER_POSITIONS_TOPIC, CoverPositionTracker, is_stop_command
from libraries.paho_compat import create_client
from libraries.solar import sun_on_facing, sun_position


CBUS_SET_TOPIC_PATTERN = re.compile(r"^homeassistant/light/cbus_(\d{1,3})/set$")


class BlindAutomationDaemon:
    """Applies persistent, per-device blind and shutter automation policies."""

    SETTINGS_PATH = project_root / "config" / "blind-settings.yml"
    STATE_PATH = Path("/mnt/WatsonHome/blind_automation_state.json")
    STATE_VERSION = 2

    def __init__(self, settings_path=None, state_path=None):
        print("[INIT] Launching Autonomous Blind Controller Daemon...")
        self.broker_ip = self._load_broker_config()
        self.settings_path = Path(settings_path or self.SETTINGS_PATH)
        self.state_path = Path(state_path or self.STATE_PATH)
        self.devices = self._load_settings()
        self.lights_off = self._load_lights_off()
        self.light_names = {}
        self.light_states = {}
        self.lights_off_date = None
        self.always_on_checked = {}
        self.states, self.dark_since = self._load_state()
        self.latest_outside_w_m2 = None
        self.hvac_close_reason = None
        self.reset_date = None
        self.client = None
        self.cover_tracker = CoverPositionTracker(self.devices)
        self._cover_lock = threading.Lock()
        self._cover_connected = False
        self._cover_last_publish = 0.0

    def _load_broker_config(self) -> str:
        config_path = project_root / "config.ini"
        if config_path.exists():
            try:
                config = configparser.ConfigParser()
                config.read(str(config_path))
                return config.get("MQTT", "broker", fallback="localhost")
            except configparser.Error as error:
                print(f"[CONFIG ERROR] Unable to read MQTT configuration: {error}")
        return "localhost"

    def _load_settings(self):
        if yaml is None:
            raise RuntimeError("PyYAML is required for blind-settings.yml")
        try:
            with self.settings_path.open("r", encoding="utf-8") as settings_file:
                settings = yaml.safe_load(settings_file) or {}
        except OSError as error:
            raise RuntimeError(
                f"Unable to load blind settings from {self.settings_path}: {error}"
            ) from error
        except yaml.YAMLError as error:
            raise RuntimeError(
                f"Invalid blind settings in {self.settings_path}: {error}"
            ) from error

        defaults = settings.get("defaults", {})
        configured_devices = settings.get("devices", {})
        if not isinstance(defaults, dict) or not isinstance(configured_devices, dict):
            raise RuntimeError("blind-settings.yml requires defaults and devices mappings")

        devices = {}
        for label, configured_policy in configured_devices.items():
            if not isinstance(label, str) or not isinstance(configured_policy, dict):
                raise RuntimeError("Each blind settings entry must be a label and mapping")
            policy = {**defaults, **configured_policy}
            for legacy_name, irradiance_name in (
                ("close_below_lux", "close_below_w_m2"),
                ("open_above_lux", "open_above_w_m2"),
            ):
                if irradiance_name not in policy and legacy_name in policy:
                    policy[irradiance_name] = policy[legacy_name]
            parts = label.upper().split("_")
            if len(parts) < 3 or parts[2] not in ("B", "S"):
                raise RuntimeError(
                    f"{label} is not a blind or shutter C-Bus group label"
                )
            try:
                address = int(policy["address"])
                open_after = datetime.time.fromisoformat(str(policy["open_after"]))
                for setting in (
                    "close_below_w_m2",
                    "open_above_w_m2",
                    "sunset_delay_minutes",
                    "manual_hold_minutes",
                    "automated_hold_minutes",
                ):
                    policy[setting] = float(policy[setting])
                for setting in ("open_travel_seconds", "close_travel_seconds"):
                    policy[setting] = float(policy.get(setting, 60))
                policy["closed_state"] = str(policy["closed_state"]).upper()
            except (KeyError, TypeError, ValueError) as error:
                raise RuntimeError(f"Invalid settings for {label}: {error}") from error
            if not 0 <= address <= 255:
                raise RuntimeError(f"{label} has an invalid C-Bus group address: {address}")
            for setting in ("open_travel_seconds", "close_travel_seconds"):
                if not math.isfinite(policy[setting]) or policy[setting] <= 0:
                    raise RuntimeError(f"{label} {setting} must be a positive finite number")
            if any(
                value < 0
                for key, value in policy.items()
                if isinstance(value, float) and key != "sunset_delay_minutes"
            ):
                raise RuntimeError(
                    f"{label} has a negative automation duration or irradiance value"
                )
            if policy["closed_state"] not in ("ON", "OFF"):
                raise RuntimeError(f"{label} closed_state must be ON or OFF")
            try:
                policy["hvac_sun_window"] = self._parse_sun_window(
                    policy.get("hvac_sun_window", "DEFAULT"), parts
                )
            except (TypeError, ValueError) as error:
                raise RuntimeError(f"Invalid hvac_sun_window for {label}: {error}") from error
            if address in devices:
                raise RuntimeError(f"Duplicate C-Bus group address in blind settings: {address}")
            policy["label"] = label
            policy["open_after"] = open_after
            devices[address] = policy
        if not devices:
            raise RuntimeError("blind-settings.yml does not configure any blind or shutter")
        location = settings.get("location") or {}
        try:
            self.location = {
                "latitude": float(location["latitude"]),
                "longitude": float(location["longitude"]),
            }
            self.dusk_elevation = float(settings.get("dusk_elevation_degrees", -6.0))
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError(
                "blind-settings.yml requires location latitude and longitude"
            ) from error
        return devices

    COMPASS_DEGREES = {"N": 0.0, "E": 90.0, "S": 180.0, "W": 270.0}

    @staticmethod
    def _name_key(name):
        return re.sub(r"[\s_]+", "_", str(name).strip()).upper()

    def _load_lights_off(self):
        try:
            with self.settings_path.open("r", encoding="utf-8") as settings_file:
                section = (yaml.safe_load(settings_file) or {}).get("lights_off") or {}
            return {
                "time": datetime.time.fromisoformat(str(section.get("time", "01:00"))),
                "window_minutes": float(section.get("window_minutes", 15)),
                "always_on": {
                    self._name_key(name) for name in section.get("always_on") or []
                },
                "exclude": {
                    self._name_key(name) for name in section.get("exclude") or []
                },
                "light_types": {
                    str(t).upper()
                    for t in section.get("light_types") or ["L", "LIGHT", "UPLIGHT"]
                },
                "protected_addresses": self._load_duct_valve_addresses(),
            }
        except (TypeError, ValueError, AttributeError) as error:
            raise RuntimeError(f"Invalid lights_off settings: {error}") from error

    @staticmethod
    def _load_duct_valve_addresses():
        """Duct valves are C-Bus groups too; closing them overnight starves the HVAC fans."""
        addresses = {35, 42}
        try:
            with (project_root / "config" / "hvac-actuator.yml").open(
                "r", encoding="utf-8"
            ) as actuator_file:
                valves = (yaml.safe_load(actuator_file) or {}).get("duct-valves") or {}
            for key in ("main-address", "bedrooms-address"):
                if key in valves:
                    addresses.add(int(valves[key]))
        except (OSError, TypeError, ValueError, yaml.YAMLError):
            pass
        return addresses

    def _light_key(self, address):
        return self._name_key(self.light_names.get(address, ""))

    def _publish_light(self, address, on, reason):
        self.client.publish(
            "home/cbus/queued-command",
            json.dumps(
                {
                    "topic": f"homeassistant/light/cbus_{address}/set",
                    "payload": {
                        "state": "ON" if on else "OFF",
                        "brightness": 255 if on else 0,
                        "transition": 0,
                    },
                    "reason": reason,
                }
            ),
            qos=1,
            retain=False,
        )
        print(
            f"[LIGHTS] {self.light_names.get(address, address)} "
            f"address={address} -> {'ON' if on else 'OFF'} ({reason})"
        )

    def _lights_tick(self):
        """Keep always-on lights on, and switch off forgotten lights once nightly."""
        now = self._now()
        monotonic_now = time.time()
        settings = self.lights_off
        for address, state in self.light_states.items():
            if self._light_key(address) not in settings["always_on"]:
                continue
            if state == "ON" or monotonic_now - self.always_on_checked.get(address, 0) < 30:
                continue
            self.always_on_checked[address] = monotonic_now
            self._publish_light(address, True, "always-on light found off")

        start = datetime.datetime.combine(now.date(), settings["time"], now.tzinfo)
        elapsed = (now - start).total_seconds()
        if (
            self.lights_off_date == now.date()
            or not 0 <= elapsed < settings["window_minutes"] * 60
        ):
            return
        self.lights_off_date = now.date()
        for address, state in sorted(self.light_states.items()):
            key = self._light_key(address)
            parts = key.split("_")
            if (
                state != "ON"
                or not key
                or len(parts) < 3
                or parts[2] not in settings["light_types"]
                or address in self.devices
                or address in settings["protected_addresses"]
                or key in settings["always_on"]
                or key in settings["exclude"]
            ):
                continue
            self._publish_light(address, False, "nightly lights-off")

    @classmethod
    def _parse_sun_window(cls, value, label_parts):
        """Return "AUTO" (compute from sun position), None (never) or a local time window."""
        if isinstance(value, str) and value.upper() == "DEFAULT":
            return "AUTO"
        if value is None:
            return None
        start, end = value
        return (
            datetime.time.fromisoformat(str(start)),
            datetime.time.fromisoformat(str(end)),
        )

    @staticmethod
    def _now():
        return datetime.datetime.now().astimezone()

    def _sun_on_window(self, policy):
        window = policy["hvac_sun_window"]
        if window is None:
            return False
        now = self._now()
        if window != "AUTO":
            return window[0] <= now.time() < window[1]
        label_parts = policy["label"].upper().split("_")
        facing = self.COMPASS_DEGREES.get(label_parts[3][:1]) if len(label_parts) > 3 else None
        if facing is None:
            return False
        return sun_on_facing(
            self.location["latitude"], self.location["longitude"], facing, now
        )

    def _load_state(self):
        if not self.state_path.is_file():
            return {}, None
        try:
            with self.state_path.open("r", encoding="utf-8") as state_file:
                payload = json.load(state_file)
            if payload.get("version") != self.STATE_VERSION:
                print("[STATE] Resetting stale blind state after relay polarity update.")
                return {}, None
            states = payload.get("devices", {})
            if not isinstance(states, dict):
                raise ValueError("devices must be a mapping")
            dark_since = payload.get("dark_since")
            return states, float(dark_since) if dark_since is not None else None
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
            print(f"[STATE ERROR] Ignoring invalid blind state file: {error}")
            return {}, None

    def _save_state(self):
        payload = {
            "version": self.STATE_VERSION,
            "devices": self.states,
            "dark_since": self.dark_since,
        }
        temporary_path = self.state_path.with_suffix(".tmp")
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            with temporary_path.open("w", encoding="utf-8") as state_file:
                json.dump(payload, state_file, separators=(",", ":"))
                state_file.flush()
                os.fsync(state_file.fileno())
            os.replace(temporary_path, self.state_path)
        except OSError as error:
            print(f"[STATE ERROR] Unable to save blind automation state: {error}")
            try:
                temporary_path.unlink()
            except OSError:
                pass

    def _state_for(self, address):
        return self.states.setdefault(
            str(address),
            {
                "position": "UNKNOWN",
                "manual_hold_until": 0.0,
                "automated_hold_until": 0.0,
                "hvac_locked": False,
            },
        )

    def start(self):
        self.client = create_client()
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.on_disconnect = self._on_disconnect

        connected = False
        while not connected:
            try:
                self.client.connect(self.broker_ip, 1883, keepalive=60)
                self.client.loop_start()
                connected = True
                print(f"[MQTT] Blind Daemon connected to broker ({self.broker_ip}).")
            except Exception as error:
                print(
                    f"[NETWORK DELAY] Blind Daemon broker unavailable: {error}. "
                    "Retrying in 5 seconds..."
                )
                time.sleep(5.0)

        print("[RUNNING] Per-device blind automation is armed.")
        try:
            while True:
                time.sleep(1.0)
                self._lights_tick()
                self._publish_cover_positions()
        except KeyboardInterrupt:
            print("[SHUTDOWN] Terminating Blind Automation Daemon.")
            self.client.loop_stop()

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        if rc != 0:
            print(f"[MQTT ERROR] Blind Daemon connection rejected: {rc}")
            return
        print(f"[MQTT] Blind Daemon bound to broker ({self.broker_ip}).")
        with self._cover_lock:
            self.cover_tracker.reset()
            self._cover_connected = True
            self._cover_last_publish = 0.0
        self.client.subscribe("home/blinds/command")
        self.client.subscribe("home/cbus/queued-command")
        self.client.subscribe("home/environment/ecowitt")
        self.client.subscribe("homeassistant/light/+/state")
        self.client.subscribe("homeassistant/light/+/config")
        self.client.subscribe("homeassistant/light/+/set")

    def _on_disconnect(self, client, userdata, *args):
        with self._cover_lock:
            self._cover_connected = False
            self.cover_tracker.reset()

    def _publish_cover_positions(self, force=False):
        with self._cover_lock:
            if not self._cover_connected:
                return
            devices = self.cover_tracker.snapshot()
            now = time.monotonic()
            moving = any(item["motion"] != "stopped" for item in devices.values())
            if not force and now - self._cover_last_publish < (1 if moving else 5):
                return
            payload = {"updated_at": time.time(), "devices": devices}
            self._cover_last_publish = now
        result = self.client.publish(
            COVER_POSITIONS_TOPIC, json.dumps(payload), qos=1, retain=True
        )
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            print(f"[MQTT ERROR] Failed to publish cover positions: {result.rc}")
            with self._cover_lock:
                self._cover_last_publish = 0.0

    def _track_cover_command(self, address, payload):
        with self._cover_lock:
            self.cover_tracker.command(address, payload)
            self._cover_last_publish = 0.0

    def _on_message(self, client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Blind daemon MQTT payload must be an object")
            if msg.topic == "home/blinds/command":
                self._handle_blind_command(payload)
            elif msg.topic == "home/cbus/queued-command":
                self._handle_queued_command(payload)
            elif msg.topic == "home/environment/ecowitt":
                self._handle_environment(payload)
            elif msg.topic.startswith("homeassistant/light/cbus_") and msg.topic.endswith(
                "/set"
            ):
                if not getattr(msg, "retain", False):
                    address = self._topic_address(msg.topic)
                    if address in self.devices:
                        self._track_cover_command(address, payload)
            elif msg.topic.startswith("homeassistant/light/cbus_") and msg.topic.endswith(
                "/config"
            ):
                self._track_light_config(msg.topic, payload)
            elif msg.topic.startswith("homeassistant/light/cbus_") and msg.topic.endswith(
                "/state"
            ):
                self._track_light_state(msg.topic, payload)
                address = self._topic_address(msg.topic)
                if (
                    address in self.devices
                    and not getattr(msg, "retain", False)
                    and payload.get("cbus_source_addr") is not None
                ):
                    self._track_cover_command(address, payload)
                self._handle_cbus_state(msg.topic, payload)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as error:
            print(f"[PARSE ERROR] Blind Daemon rejected MQTT message: {error}")

    def _apply_hvac_close(self):
        """Close and lock only blinds the sun is on now; others join as the sun reaches them."""
        reason = self.hvac_close_reason
        if reason is None:
            return
        closed_any = False
        for address, policy in self.devices.items():
            # Shutters sit under verandahs and get no direct sun, so HVAC never closes them.
            if policy["label"].upper().split("_")[2] == "S":
                continue
            state = self._state_for(address)
            sunlit = self._sun_on_window(policy)
            if state["hvac_locked"] and not sunlit:
                # Sun has left this window, so hand the blind back to normal automation.
                state["hvac_locked"] = False
                closed_any = True
                continue
            if state["hvac_locked"] or not sunlit:
                continue
            state["hvac_locked"] = True
            self._move(
                address,
                "CLOSED",
                automated=False,
                reason=f"HVAC override ({reason})",
                force=True,
            )
            closed_any = True
        if closed_any:
            self._save_state()

    def _reset_daily_if_new_day(self):
        today = self._now().date()
        if self.reset_date is None:
            self.reset_date = today
            return
        if today == self.reset_date:
            return
        print("[RESET] New day: clearing all blind holds and HVAC locks.")
        self.reset_date = today
        self.hvac_close_reason = None
        for address in self.devices:
            state = self._state_for(address)
            state["manual_hold_until"] = 0.0
            state["automated_hold_until"] = 0.0
            state["hvac_locked"] = False
        self._save_state()

    def _handle_blind_command(self, payload):
        action = str(payload.get("action", "")).upper()
        if action == "CLOSE":
            reason = str(payload.get("reason", "UNKNOWN"))
            print(f"[COMMAND] HVAC requested blind close: {reason}")
            self.hvac_close_reason = reason
            self._apply_hvac_close()
        elif action == "RESET_AUTOMATION_HOLDS":
            print("[COMMAND] Clearing blind automation holds at HVAC AUTO request.")
            self.hvac_close_reason = None
            for address in self.devices:
                state = self._state_for(address)
                state["manual_hold_until"] = 0.0
                state["automated_hold_until"] = 0.0
                state["hvac_locked"] = False
            self._save_state()
            if self.latest_outside_w_m2 is not None:
                self._evaluate_irradiance(self.latest_outside_w_m2)
        elif action == "RELEASE_HVAC_LOCKS":
            print("[COMMAND] Releasing HVAC blind locks after the HVAC cycle.")
            self.hvac_close_reason = None
            for address in self.devices:
                self._state_for(address)["hvac_locked"] = False
            self._save_state()
            if self.latest_outside_w_m2 is not None:
                self._evaluate_irradiance(self.latest_outside_w_m2)
        else:
            raise ValueError(f"Unsupported blind command action: {action}")

    def _handle_queued_command(self, payload):
        if payload.get("source") != "home-controller":
            return
        topic = payload.get("topic")
        command = payload.get("payload")
        if not isinstance(topic, str) or not isinstance(command, dict):
            raise ValueError("Invalid home-controller C-Bus command")
        match = CBUS_SET_TOPIC_PATTERN.fullmatch(topic)
        if match is None:
            raise ValueError("Home-controller command must target a C-Bus light")
        address = int(match.group(1))
        if address not in self.devices:
            return
        target_state = str(command.get("state", "")).upper()
        if target_state not in ("ON", "OFF"):
            raise ValueError("Home-controller command must contain an ON or OFF state")
        position = self._position_for_cbus(address, command)
        self._record_manual_change(address, position)

    def _handle_environment(self, payload):
        outside_w_m2 = payload.get(
            "solar_radiation",
            payload.get(
                "outside_light_w_m2",
                payload.get(
                    "light_w_m2", payload.get("outside_lux", payload.get("light_lux"))
                ),
            ),
        )
        if outside_w_m2 is None:
            return
        self.latest_outside_w_m2 = float(outside_w_m2)
        self._reset_daily_if_new_day()
        self._apply_hvac_close()
        self._evaluate_irradiance(self.latest_outside_w_m2)

    @staticmethod
    def _topic_address(topic):
        text = topic.split("/")[2].removeprefix("cbus_")
        return int(text) if text.isdigit() else None

    def _track_light_config(self, topic, payload):
        address = self._topic_address(topic)
        if address is not None and isinstance(payload, dict) and payload.get("name"):
            self.light_names[address] = str(payload["name"])

    def _track_light_state(self, topic, payload):
        address = self._topic_address(topic)
        if address is not None and isinstance(payload, dict):
            self.light_states[address] = str(payload.get("state", "")).upper()

    def _handle_cbus_state(self, topic, payload):
        address_text = topic.removeprefix("homeassistant/light/cbus_").removesuffix(
            "/state"
        )
        if not address_text.isdigit():
            return
        address = int(address_text)
        if address not in self.devices:
            return
        position = self._position_for_cbus(address, payload)
        if payload.get("cbus_source_addr") is not None:
            self._record_manual_change(address, position)
            return
        if self._state_for(address)["position"] == "STOPPED" and position != "STOPPED":
            # A status poll or a delayed bridge echo does not prove a new movement.
            return
        self._state_for(address)["position"] = position
        self._save_state()

    def _position_for_cbus(self, address, payload):
        if is_stop_command(payload):
            return "STOPPED"
        return (
            "CLOSED"
            if str(payload.get("state", "")).upper()
            == self.devices[address]["closed_state"]
            else "OPEN"
        )

    def _record_manual_change(self, address, position):
        state = self._state_for(address)
        policy = self.devices[address]
        state["position"] = position
        state["manual_hold_until"] = time.time() + policy["manual_hold_minutes"] * 60
        print(
            f"[MANUAL] {policy['label']} moved to {position}; "
            f"holding automation for {policy['manual_hold_minutes']:.0f} minutes."
        )
        self._save_state()

    def _after_dusk(self):
        """True once the sun is below dusk_elevation_degrees (civil dusk by default)."""
        _, elevation = sun_position(
            self.location["latitude"], self.location["longitude"], self._now()
        )
        return elevation < self.dusk_elevation

    def _evaluate_irradiance(self, outside_w_m2):
        now = time.time()
        after_dusk = self._after_dusk()
        is_dark_for_any_device = after_dusk and any(
            outside_w_m2 < policy["close_below_w_m2"]
            and policy["sunset_delay_minutes"] > 0
            for policy in self.devices.values()
        )
        if is_dark_for_any_device and self.dark_since is None:
            self.dark_since = now
        elif not is_dark_for_any_device:
            self.dark_since = None

        for address, policy in self.devices.items():
            state = self._state_for(address)
            if (
                state["hvac_locked"]
                or now < state["manual_hold_until"]
                or now < state["automated_hold_until"]
            ):
                continue

            if outside_w_m2 < policy["close_below_w_m2"]:
                delay_seconds = policy["sunset_delay_minutes"] * 60
                if delay_seconds > 0:
                    if not after_dusk or self.dark_since is None:
                        continue
                    if now - self.dark_since < delay_seconds:
                        continue
                    reason_tail = f"dusk delay={policy['sunset_delay_minutes']:.0f}m elapsed"
                else:
                    reason_tail = "no dusk delay; light level decides"
                self._move(
                    address,
                    "CLOSED",
                    automated=True,
                    reason=(
                        f"outside_w_m2={outside_w_m2:.1f} below "
                        f"close_below_w_m2={policy['close_below_w_m2']:.1f}; "
                        f"{reason_tail}"
                    ),
                )
                continue

            if (
                outside_w_m2 >= policy["open_above_w_m2"]
                and datetime.datetime.now().time() >= policy["open_after"]
            ):
                self._move(
                    address,
                    "OPEN",
                    automated=True,
                    reason=(
                        f"outside_w_m2={outside_w_m2:.1f} above "
                        f"open_above_w_m2={policy['open_above_w_m2']:.1f}; "
                        f"opening allowed after {policy['open_after'].isoformat(timespec='minutes')}"
                    ),
                )
        self._save_state()

    def _move(self, address, target_position, automated, reason, force=False):
        state = self._state_for(address)
        if not force and state["position"] == target_position:
            return
        policy = self.devices[address]
        payload = {
            "state": (
                policy["closed_state"]
                if target_position == "CLOSED"
                else "OFF" if policy["closed_state"] == "ON" else "ON"
            ),
            "brightness": (
                255
                if (
                    target_position == "CLOSED" and policy["closed_state"] == "ON"
                )
                or (
                    target_position == "OPEN" and policy["closed_state"] == "OFF"
                )
                else 0
            ),
            "transition": 0,
        }
        self.client.publish(
            "home/cbus/queued-command",
            json.dumps(
                {
                    "topic": f"homeassistant/light/cbus_{address}/set",
                    "payload": payload,
                    "reason": reason,
                }
            ),
            qos=1,
            retain=False,
        )
        state["position"] = target_position
        if automated:
            state["automated_hold_until"] = (
                time.time() + policy["automated_hold_minutes"] * 60
            )
        print(
            f"[AUTOMATION] device={policy['label']} address={address} "
            f"action={target_position} cbus_state={payload['state']} reason={reason}"
        )


if __name__ == "__main__":
    BlindAutomationDaemon().start()
