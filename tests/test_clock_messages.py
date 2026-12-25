import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication

from libraries.clock_messages import load_clock_messages, select_clock_message
from libraries.mqtt_engine import MqttTelemetryListener
from ui.Clock.Clock import ClockWindow


CONFIG = Path(__file__).resolve().parents[1] / "config" / "clock-messages.yml"


def _data(house=22.5, outside=20.4, target=24):
    return {
        "hvac_temperature": house,
        "hvac_settings": {"target_max": target},
        "environment_sources": {"Ecowitt": {"outside_temp": outside}},
    }


def test_window_rule_thresholds_and_missing_readings():
    config = load_clock_messages(CONFIG)
    assert select_clock_message(config, _data()) == "Open a window"
    assert select_clock_message(config, _data(house=22.49)) == "Have wonderful day"
    assert select_clock_message(config, _data(house=25.5, outside=23.4)) == "Open a window"
    assert select_clock_message(config, _data(house=25.51, outside=23.4)) == "Have wonderful day"
    assert select_clock_message(config, _data(outside=20.5)) == "Have wonderful day"
    assert select_clock_message(config, _data(outside=None)) == "Have wonderful day"
    assert select_clock_message(config, _data(target=None)) == "Have wonderful day"
    assert select_clock_message(config, {"outside_temp": 0.0, **_data(outside=None)}) == "Have wonderful day"


def test_ordered_rules_support_forecast_and_fixed_values(tmp_path):
    path = tmp_path / "messages.yml"
    path.write_text(
        "default: Normal\nrules:\n"
        "  - message: Warm later\n    conditions:\n"
        "      - {field: forecast_today_max, op: ge, value: 30}\n"
        "      - {field: outside_temperature, op: lt, value: 15}\n"
        "  - message: Later rule\n    conditions:\n"
        "      - {field: forecast_today_max, op: gt, value: 20}\n",
        encoding="utf-8",
    )
    config = load_clock_messages(path)
    data = _data(outside=14)
    data["forecast_set"] = [{"day_index": 0, "expected_max": 32}]
    assert select_clock_message(config, data) == "Warm later"
    data["environment_sources"]["Ecowitt"]["outside_temp"] = 16
    assert select_clock_message(config, data) == "Later rule"
    data["forecast_set"] = []
    assert select_clock_message(config, data) == "Normal"


@pytest.mark.parametrize(
    "condition",
    [
        "{field: wrong, op: ge, value: 10}",
        "{field: house_temperature, op: bad, value: 10}",
        "{field: house_temperature, op: ge, other: target_max, value: 10}",
        "{field: house_temperature, op: ge, other: target_max, offset: .nan}",
        "{field: [house_temperature], op: ge, value: 10}",
    ],
)
def test_invalid_rules_are_rejected(tmp_path, condition):
    path = tmp_path / "messages.yml"
    path.write_text(
        f"default: Normal\nrules:\n  - message: Test\n    conditions:\n      - {condition}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_clock_messages(path)


@pytest.mark.parametrize("height", [320, 400, 480])
def test_banner_is_visible_and_updates_from_mqtt(monkeypatch, height):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(MqttTelemetryListener, "start", lambda self: None)
    monkeypatch.setattr(MqttTelemetryListener, "stop", lambda self: None)
    monkeypatch.setattr(ClockWindow, "_write_heartbeat", lambda self: None)
    app = QApplication.instance() or QApplication([])
    window = ClockWindow("localhost", location="bathroom-clock")
    try:
        window.configure_screen(800, height)
        window.show()
        app.processEvents()
        assert window.message_banner.isVisible()
        assert window.message_banner.text() == "Have wonderful day"
        assert window.message_banner.y() == 0
        assert window.message_banner.y() < window.label_clock_display.y()
        for topic, data in (
            ("home/environment/inside", {"temperature": 22.5}),
            ("home/hvac/settings", {"target_max": 24}),
            ("home/environment/ecowitt", {"outside_temp": 20.4}),
        ):
            window.mqtt_listener._on_message(
                None, None, SimpleNamespace(topic=topic, payload=json.dumps(data).encode())
            )
        app.processEvents()
        assert window.message_banner.text() == "Open a window"
        window.mqtt_listener._on_message(
            None,
            None,
            SimpleNamespace(
                topic="home/environment/ecowitt",
                payload=json.dumps({"outside_temp": 22.0}).encode(),
            ),
        )
        app.processEvents()
        assert window.message_banner.text() == "Have wonderful day"
    finally:
        window.close()
        app.processEvents()
