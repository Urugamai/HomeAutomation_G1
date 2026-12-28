import datetime
import json
from types import SimpleNamespace

import pytest
import yaml

from controllers.blind_daemon import BlindAutomationDaemon
from libraries.cbus_cover import COVER_POSITIONS_TOPIC, CoverPositionTracker


class RecordingMqttClient:
    def __init__(self):
        self.messages = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.messages.append((topic, json.loads(payload), qos, retain))
        return SimpleNamespace(rc=0)

    def subscribe(self, topic, qos=0):
        pass


def summer_time(hour):
    return datetime.datetime(2026, 12, 21, hour, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=11)))


def write_settings(path, delay=0):
    path.write_text(
        yaml.safe_dump(
            {
                "location": {"latitude": -37.868, "longitude": 144.832},
                "defaults": {
                    "close_below_w_m2": 50,
                    "open_above_w_m2": 100,
                    "open_after": "00:00",
                    "sunset_delay_minutes": delay,
                    "manual_hold_minutes": 60,
                    "automated_hold_minutes": 60,
                    "closed_state": "OFF",
                },
                "devices": {"G_STDY_B_W": {"address": 31}},
            }
        ),
        encoding="utf-8",
    )


def test_cover_tracker_calibrates_then_estimates_stop_and_reverse():
    clock = [0.0]
    tracker = CoverPositionTracker(
        {31: {"closed_state": "OFF", "open_travel_seconds": 60, "close_travel_seconds": 120}},
        clock=lambda: clock[0],
    )
    tracker.command(31, {"state": "ON", "brightness": 255})
    clock[0] = 30
    assert tracker.snapshot()["31"]["percent_open"] is None
    tracker.command(31, {"state": "ON", "brightness": 5})
    assert tracker.snapshot()["31"]["percent_open"] is None

    tracker.command(31, {"state": "ON", "brightness": 255})
    clock[0] = 90
    assert tracker.snapshot()["31"]["percent_open"] == 100
    tracker.command(31, {"state": "OFF", "brightness": 0})
    clock[0] = 120
    assert tracker.snapshot()["31"]["percent_open"] == 75
    tracker.command(31, {"state": "ON", "brightness": 5})
    clock[0] = 150
    assert tracker.snapshot()["31"]["percent_open"] == 75
    tracker.command(31, {"state": "ON", "brightness": 255})
    clock[0] = 165
    assert tracker.snapshot()["31"]["percent_open"] == 100
    tracker.command(31, {"state": "ON", "brightness": 120})
    assert tracker.snapshot()["31"]["percent_open"] is None


def test_cover_tracker_handles_reversed_polarity_and_duplicate_events():
    clock = [0.0]
    tracker = CoverPositionTracker(
        {31: {"closed_state": "ON", "open_travel_seconds": 60, "close_travel_seconds": 60}},
        clock=lambda: clock[0],
    )
    tracker.command(31, {"state": "OFF", "brightness": 0})
    clock[0] = 30
    tracker.command(31, {"state": "OFF", "brightness": 0})
    clock[0] = 60
    assert tracker.snapshot()["31"]["percent_open"] == 100
    tracker.command(31, {"state": "ON", "brightness": 255})
    clock[0] = 75
    tracker.command(31, {"state": "ON", "brightness": 5})
    assert tracker.snapshot()["31"]["percent_open"] == 75


def test_cover_tracker_observes_dispatched_and_wall_commands_not_retained_feedback(tmp_path):
    settings_path = tmp_path / "blind-settings.yml"
    write_settings(settings_path)
    daemon = BlindAutomationDaemon(settings_path, tmp_path / "blind-state.json")
    assert daemon.devices[31]["open_travel_seconds"] == 60
    assert daemon.devices[31]["close_travel_seconds"] == 60
    daemon.client = RecordingMqttClient()
    clock = [0.0]
    daemon.cover_tracker.clock = lambda: clock[0]
    daemon._on_connect(daemon.client, None, None, 0)
    daemon._publish_cover_positions(force=True)
    assert daemon.client.messages[-1][0] == COVER_POSITIONS_TOPIC
    assert daemon.client.messages[-1][1]["devices"]["31"]["percent_open"] is None
    assert daemon.client.messages[-1][2:] == (1, True)

    def message(topic, payload, retain=False):
        return SimpleNamespace(topic=topic, payload=json.dumps(payload).encode(), retain=retain)

    daemon._on_message(None, None, message(
        "homeassistant/light/cbus_31/state",
        {"state": "ON", "brightness": 255, "cbus_source_addr": 10},
        retain=True,
    ))
    clock[0] = 100
    assert daemon.cover_tracker.snapshot()["31"]["percent_open"] is None
    daemon._on_message(None, None, message(
        "homeassistant/light/cbus_31/set", {"state": "ON", "brightness": 255},
    ))
    daemon._on_message(None, None, message(
        "homeassistant/light/cbus_31/state",
        {"state": "OFF", "brightness": 0, "cbus_source_addr": None},
    ))
    clock[0] = 160
    assert daemon.cover_tracker.snapshot()["31"]["percent_open"] == 100
    daemon._on_message(None, None, message(
        "homeassistant/light/cbus_31/state",
        {"state": "OFF", "brightness": 0, "cbus_source_addr": 10},
    ))
    clock[0] = 190
    daemon._on_message(None, None, message(
        "homeassistant/light/cbus_31/state",
        {"state": "ON", "brightness": 5, "cbus_source_addr": 10},
    ))
    assert daemon.cover_tracker.snapshot()["31"]["percent_open"] == 50
    daemon._on_disconnect(None, None)
    assert daemon.cover_tracker.snapshot()["31"]["percent_open"] is None


def test_cover_travel_time_defaults_and_device_overrides(tmp_path):
    settings_path = tmp_path / "blind-settings.yml"
    write_settings(settings_path)
    settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    settings["defaults"]["open_travel_seconds"] = 70
    settings["devices"]["G_STDY_B_W"]["close_travel_seconds"] = 90
    settings_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    daemon = BlindAutomationDaemon(settings_path, tmp_path / "blind-state.json")
    assert daemon.devices[31]["open_travel_seconds"] == 70
    assert daemon.devices[31]["close_travel_seconds"] == 90


@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf")])
def test_cover_travel_time_must_be_positive_and_finite(tmp_path, value):
    settings_path = tmp_path / "blind-settings.yml"
    write_settings(settings_path)
    settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    settings["devices"]["G_STDY_B_W"]["open_travel_seconds"] = value
    settings_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    with pytest.raises(RuntimeError, match="open_travel_seconds"):
        BlindAutomationDaemon(settings_path, tmp_path / "blind-state.json")


def test_low_light_closes_configured_blind_via_cbus_mqtt(tmp_path, capsys, monkeypatch):
    settings_path = tmp_path / "blind-settings.yml"
    state_path = tmp_path / "blind-state.json"
    write_settings(settings_path)
    daemon = BlindAutomationDaemon(settings_path, state_path)
    daemon.client = RecordingMqttClient()
    monkeypatch.setattr(daemon, "_now", lambda: summer_time(22))

    daemon._handle_environment({"light_w_m2": 49})

    assert daemon.client.messages == [
        (
            "home/cbus/queued-command",
            {
                "topic": "homeassistant/light/cbus_31/set",
                "payload": {"state": "OFF", "brightness": 0, "transition": 0},
                "reason": (
                    "outside_w_m2=49.0 below close_below_w_m2=50.0; "
                    "no dusk delay; light level decides"
                ),
            },
            1,
            False,
        )
    ]
    assert daemon.states["31"]["position"] == "CLOSED"
    assert (
        "reason=outside_w_m2=49.0 below close_below_w_m2=50.0; "
        "no dusk delay; light level decides" in capsys.readouterr().out
    )


def test_low_light_before_dusk_does_not_close_blind_with_dusk_delay(tmp_path, monkeypatch):
    settings_path = tmp_path / "blind-settings.yml"
    write_settings(settings_path, delay=30)
    daemon = BlindAutomationDaemon(settings_path, tmp_path / "blind-state.json")
    daemon.client = RecordingMqttClient()
    monkeypatch.setattr(daemon, "_now", lambda: summer_time(20))

    daemon._handle_environment({"light_w_m2": 49})

    assert daemon.client.messages == []


def test_zero_dusk_delay_lets_light_level_close_blind_before_dusk(tmp_path, monkeypatch):
    settings_path = tmp_path / "blind-settings.yml"
    write_settings(settings_path, delay=0)
    daemon = BlindAutomationDaemon(settings_path, tmp_path / "blind-state.json")
    daemon.client = RecordingMqttClient()
    monkeypatch.setattr(daemon, "_now", lambda: summer_time(14))

    daemon._handle_environment({"light_w_m2": 49})

    assert daemon.states["31"]["position"] == "CLOSED"


def test_manual_hold_persists_and_blocks_automation_after_restart(tmp_path, monkeypatch):
    settings_path = tmp_path / "blind-settings.yml"
    state_path = tmp_path / "blind-state.json"
    write_settings(settings_path)
    clock = [1_000.0]
    monkeypatch.setattr("controllers.blind_daemon.time.time", lambda: clock[0])
    daemon = BlindAutomationDaemon(settings_path, state_path)
    daemon.client = RecordingMqttClient()

    daemon._handle_cbus_state(
        "homeassistant/light/cbus_31/state",
        {"state": "OFF", "cbus_source_addr": 10},
    )

    restarted_daemon = BlindAutomationDaemon(settings_path, state_path)
    restarted_daemon.client = RecordingMqttClient()
    restarted_daemon._handle_environment({"light_w_m2": 49})

    assert restarted_daemon.states["31"]["manual_hold_until"] == 4_600.0
    assert restarted_daemon.client.messages == []


def test_home_controller_command_uses_manual_hold(tmp_path, monkeypatch):
    settings_path = tmp_path / "blind-settings.yml"
    state_path = tmp_path / "blind-state.json"
    write_settings(settings_path)
    clock = [1_000.0]
    monkeypatch.setattr("controllers.blind_daemon.time.time", lambda: clock[0])
    daemon = BlindAutomationDaemon(settings_path, state_path)
    daemon.client = RecordingMqttClient()
    daemon._state_for(31)["automated_hold_until"] = 1_100.0

    daemon._handle_queued_command(
        {
            "source": "home-controller",
            "topic": "homeassistant/light/cbus_31/set",
            "payload": {"state": "OFF"},
        }
    )

    assert daemon.states["31"]["position"] == "CLOSED"
    assert daemon.states["31"]["manual_hold_until"] == 4_600.0

    clock[0] = 1_101.0
    daemon._handle_environment({"light_w_m2": 100})

    assert daemon.client.messages == []


def test_stop_command_and_bridge_feedback_preserve_unknown_position_and_hold(tmp_path, monkeypatch):
    settings_path = tmp_path / "blind-settings.yml"
    state_path = tmp_path / "blind-state.json"
    write_settings(settings_path)
    monkeypatch.setattr("controllers.blind_daemon.time.time", lambda: 1_000.0)
    daemon = BlindAutomationDaemon(settings_path, state_path)
    daemon.client = RecordingMqttClient()

    daemon._handle_queued_command(
        {
            "source": "home-controller",
            "topic": "homeassistant/light/cbus_31/set",
            "payload": {"state": "ON", "brightness": 5, "transition": 0},
        }
    )
    daemon._handle_cbus_state(
        "homeassistant/light/cbus_31/state",
        {"state": "ON", "brightness": 255, "cbus_source_addr": None},
    )
    assert daemon.states["31"]["position"] == "STOPPED"
    daemon._handle_cbus_state(
        "homeassistant/light/cbus_31/state",
        {"state": "ON", "brightness": 5, "cbus_source_addr": None},
    )
    daemon._handle_cbus_state(
        "homeassistant/light/cbus_31/state",
        {"state": "OFF", "brightness": 0, "cbus_source_addr": None},
    )
    restarted = BlindAutomationDaemon(settings_path, state_path)
    restarted.client = RecordingMqttClient()
    restarted._handle_environment({"light_w_m2": 49})
    assert restarted.states["31"]["position"] == "STOPPED"
    assert restarted.states["31"]["manual_hold_until"] == 4_600.0
    assert restarted.client.messages == []

    restarted._handle_cbus_state(
        "homeassistant/light/cbus_31/state",
        {"state": "ON", "brightness": 5, "cbus_source_addr": 10},
    )
    assert restarted.states["31"]["position"] == "STOPPED"
    assert restarted.states["31"]["manual_hold_until"] == 4_600.0

    restarted._handle_queued_command(
        {
            "source": "home-controller",
            "topic": "homeassistant/light/cbus_31/set",
            "payload": {"state": "ON", "brightness": 255},
        }
    )
    assert restarted.states["31"]["position"] == "OPEN"


def test_low_light_respects_manual_or_automated_hold(tmp_path):
    settings_path = tmp_path / "blind-settings.yml"
    state_path = tmp_path / "blind-state.json"
    write_settings(settings_path)
    daemon = BlindAutomationDaemon(settings_path, state_path)
    daemon.client = RecordingMqttClient()
    state = daemon._state_for(31)
    state["position"] = "OPEN"
    state["manual_hold_until"] = float("inf")
    state["automated_hold_until"] = float("inf")

    daemon._handle_environment({"light_w_m2": 0})

    assert daemon.client.messages == []
    assert state["position"] == "OPEN"


def test_cbus_off_state_is_treated_as_closed_for_configured_relay_polarity(tmp_path):
    settings_path = tmp_path / "blind-settings.yml"
    state_path = tmp_path / "blind-state.json"
    write_settings(settings_path)
    daemon = BlindAutomationDaemon(settings_path, state_path)

    daemon._handle_cbus_state("homeassistant/light/cbus_31/state", {"state": "OFF"})

    assert daemon.states["31"]["position"] == "CLOSED"


def test_hvac_close_lock_prevents_open_until_auto_resets_holds(tmp_path, monkeypatch):
    monkeypatch.setattr(BlindAutomationDaemon, "_now", staticmethod(lambda: summer_time(15)))
    settings_path = tmp_path / "blind-settings.yml"
    state_path = tmp_path / "blind-state.json"
    write_settings(settings_path)
    clock = [1_000.0]
    monkeypatch.setattr("controllers.blind_daemon.time.time", lambda: clock[0])
    daemon = BlindAutomationDaemon(settings_path, state_path)
    daemon.client = RecordingMqttClient()

    daemon._handle_blind_command({"action": "CLOSE", "reason": "HVAC_PRECOOL"})
    daemon._handle_environment({"light_w_m2": 100})

    assert len(daemon.client.messages) == 1
    assert daemon.states["31"]["hvac_locked"] is True

    daemon._handle_blind_command({"action": "RESET_AUTOMATION_HOLDS"})

    assert daemon.states["31"]["hvac_locked"] is False
    assert daemon.client.messages[-1][1]["payload"]["state"] == "ON"


def test_hvac_close_skips_shutters(tmp_path, monkeypatch):
    monkeypatch.setattr(BlindAutomationDaemon, "_now", staticmethod(lambda: summer_time(15)))
    settings_path = tmp_path / "blind-settings.yml"
    write_settings(settings_path)
    settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    settings["devices"]["G_LIVNG_S_W"] = {"address": 32}
    settings_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    daemon = BlindAutomationDaemon(settings_path, tmp_path / "blind-state.json")
    daemon.client = RecordingMqttClient()

    daemon._handle_blind_command({"action": "CLOSE", "reason": "HVAC_PRECOOL"})

    topics = [m[1]["topic"] for m in daemon.client.messages]
    assert topics == ["homeassistant/light/cbus_31/set"]
    assert not daemon.states.get("32", {}).get("hvac_locked", False)


def test_hvac_close_only_closes_windows_the_sun_is_on(tmp_path, monkeypatch):
    settings_path = tmp_path / "blind-settings.yml"
    write_settings(settings_path)
    settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    settings["devices"] = {"1_SIT_B_N": {"address": 13}, "1_LNG_B_WL": {"address": 29}}
    settings_path.write_text(yaml.safe_dump(settings), encoding="utf-8")

    def closed_at(hour):
        monkeypatch.setattr(
            BlindAutomationDaemon, "_now", staticmethod(lambda: summer_time(hour))
        )
        daemon = BlindAutomationDaemon(settings_path, tmp_path / f"state{hour}.json")
        daemon.client = RecordingMqttClient()
        daemon._handle_blind_command({"action": "CLOSE", "reason": "HVAC_PRECOOL"})
        return sorted(m[1]["topic"] for m in daemon.client.messages)

    assert closed_at(10) == []
    assert closed_at(13) == ["homeassistant/light/cbus_13/set"]
    assert closed_at(15) == [
        "homeassistant/light/cbus_13/set",
        "homeassistant/light/cbus_29/set",
    ]
    assert closed_at(17) == ["homeassistant/light/cbus_29/set"]
    assert closed_at(21) == []


def test_hvac_lockout_applies_only_to_blinds_it_closed(tmp_path, monkeypatch):
    settings_path = tmp_path / "blind-settings.yml"
    write_settings(settings_path)
    settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    settings["devices"] = {"1_SIT_B_N": {"address": 13}, "1_LNG_B_WL": {"address": 29}}
    settings_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    hour = [13]
    monkeypatch.setattr(
        BlindAutomationDaemon, "_now", staticmethod(lambda: summer_time(hour[0]))
    )
    daemon = BlindAutomationDaemon(settings_path, tmp_path / "state.json")
    daemon.client = RecordingMqttClient()

    daemon._handle_blind_command({"action": "CLOSE", "reason": "HVAC_PRECOOL"})

    assert daemon.states["13"]["hvac_locked"] is True
    assert not daemon.states.get("29", {}).get("hvac_locked", False)
    assert len(daemon.client.messages) == 1

    hour[0] = 17
    daemon._handle_environment({"light_w_m2": 500})

    assert daemon.states["29"]["hvac_locked"] is True
    assert daemon.states["13"]["hvac_locked"] is False
    assert [m[1]["topic"] for m in daemon.client.messages[:2]] == [
        "homeassistant/light/cbus_13/set",
        "homeassistant/light/cbus_29/set",
    ]


def test_hvac_lock_released_when_sun_leaves_window(tmp_path, monkeypatch):
    settings_path = tmp_path / "blind-settings.yml"
    write_settings(settings_path)
    settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    settings["devices"] = {"1_SIT_B_N": {"address": 13}}
    settings_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    hour = [12]
    monkeypatch.setattr(
        BlindAutomationDaemon, "_now", staticmethod(lambda: summer_time(hour[0]))
    )
    daemon = BlindAutomationDaemon(settings_path, tmp_path / "state.json")
    daemon.client = RecordingMqttClient()
    daemon._handle_blind_command({"action": "CLOSE", "reason": "HVAC_PRECOOL"})
    assert daemon.states["13"]["hvac_locked"] is True

    hour[0] = 20
    daemon._handle_environment({"light_w_m2": 0})

    assert daemon.states["13"]["hvac_locked"] is False


def test_midnight_clears_all_holds_and_hvac_locks(tmp_path, monkeypatch):
    settings_path = tmp_path / "blind-settings.yml"
    write_settings(settings_path)
    day = [datetime.datetime(2026, 12, 21, 23, 0, tzinfo=datetime.timezone.utc)]
    monkeypatch.setattr(BlindAutomationDaemon, "_now", staticmethod(lambda: day[0]))
    daemon = BlindAutomationDaemon(settings_path, tmp_path / "state.json")
    daemon.client = RecordingMqttClient()
    daemon._handle_environment({"light_w_m2": 500})
    state = daemon._state_for(31)
    state.update(hvac_locked=True, manual_hold_until=9e12, automated_hold_until=9e12)
    daemon.hvac_close_reason = "HVAC_PRECOOL"

    day[0] = datetime.datetime(2026, 12, 22, 0, 1, tzinfo=datetime.timezone.utc)
    daemon._handle_environment({"light_w_m2": 500})

    assert state["hvac_locked"] is False
    assert state["manual_hold_until"] == 0.0
    assert state["automated_hold_until"] == 0.0
    assert daemon.hvac_close_reason is None


def test_releasing_hvac_locks_preserves_manual_hold(tmp_path, monkeypatch):
    settings_path = tmp_path / "blind-settings.yml"
    state_path = tmp_path / "blind-state.json"
    write_settings(settings_path)
    clock = [1_000.0]
    monkeypatch.setattr("controllers.blind_daemon.time.time", lambda: clock[0])
    daemon = BlindAutomationDaemon(settings_path, state_path)
    daemon.client = RecordingMqttClient()
    state = daemon._state_for(31)
    state["position"] = "CLOSED"
    state["hvac_locked"] = True
    state["manual_hold_until"] = 4_600.0
    daemon.latest_outside_w_m2 = 100

    daemon._handle_blind_command({"action": "RELEASE_HVAC_LOCKS"})

    assert state["hvac_locked"] is False
    assert state["manual_hold_until"] == 4_600.0
    assert daemon.client.messages == []

def test_nightly_lights_off_spares_blinds_and_alcove_steps(tmp_path):
    settings_path = tmp_path / "blind-settings.yml"
    write_settings(settings_path)
    settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    settings["lights_off"] = {"always_on": ["1_LNG_L_ALCOVESTEPS"]}
    settings_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    daemon = BlindAutomationDaemon(settings_path, tmp_path / "state.json")
    daemon.client = RecordingMqttClient()
    for address, name, state in (
        (5, "G_KTCH_L", "ON"),
        (6, "1 LNG L ALCOVESTEPS", "OFF"),
        (7, "1_BD1_L", "OFF"),
        (31, "G_STDY_B_W", "ON"),
        (35, "1_AC_V_MAIN", "ON"),
        (42, "1_AC_V_BEDROOMS", "ON"),
        (50, "G_PUMP", "ON"),
    ):
        daemon._track_light_config(f"homeassistant/light/cbus_{address}/config", {"name": name})
        daemon._track_light_state(f"homeassistant/light/cbus_{address}/state", {"state": state})
    daemon._now = lambda: datetime.datetime(
        2026, 12, 21, 1, 2, tzinfo=datetime.timezone(datetime.timedelta(hours=11))
    )

    daemon._lights_tick()
    daemon._lights_tick()

    sent = [(m[1]["topic"], m[1]["payload"]["state"]) for m in daemon.client.messages]
    assert sent == [
        ("homeassistant/light/cbus_6/set", "ON"),
        ("homeassistant/light/cbus_5/set", "OFF"),
    ]
