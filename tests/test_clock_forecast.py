import json
from types import SimpleNamespace

import pytest

from libraries.mqtt_engine import MqttTelemetryListener
from ui.Clock.Clock import ClockWindow


def test_clock_forecast_titles_use_the_forecast_date():
    assert ClockWindow._forecast_title(
        {"day_index": 0, "utc_timestamp": "2026-10-11T00:00:00Z"}
    ) == "2026-10-11"
    assert ClockWindow._forecast_title(
        {"day_index": 1, "utc_timestamp": "2026-10-12T00:00:00Z"}
    ) == "2026-10-12"


class Label:
    def setText(self, text):
        self.text = text


@pytest.mark.parametrize(
    "solar,battery,grid,expected_house,expected_grid",
    [
        (5.0, 16.0, 20.0, 9.0, -20.0),
        (8.0, 0.0, -3.0, 5.0, 3.0),
        (2.0, 1.0, 0.0, 1.0, 0.0),
    ],
)
def test_clock_power_uses_import_positive_telemetry_but_displays_export_positive(
    solar, battery, grid, expected_house, expected_grid
):
    class PowerBar:
        def set_percentage(self, *args):
            self.value = args

        def set_battery_soc(self, *args):
            self.value = args

        def set_flow(self, *args):
            self.value = args

    clock = SimpleNamespace(
        solar_power_bar=PowerBar(),
        battery_power_bar=PowerBar(),
        grid_power_bar=PowerBar(),
    )
    ClockWindow._update_power(clock, {
        "solar_power": solar, "battery_flow": battery, "grid_flow": grid,
        "battery_soc": 50,
    })
    assert f"House: {expected_house:.1f}kW" in clock.solar_power_bar.value[1]
    assert clock.grid_power_bar.value == (expected_grid, f"Grid: {expected_grid:+.2f}kW")


def test_clock_switches_between_house_average_and_local_mqtt_temperature():
    listener = MqttTelemetryListener(location="bathroom-clock")
    clock = SimpleNamespace(
        mqtt_listener=listener,
        label_room=Label(),
        label_room_temp=Label(),
        label_room_humidity=Label(),
        label_room_pressure=Label(),
        label_out_temp=Label(),
    )

    def update(topic, payload):
        message = SimpleNamespace(topic=topic, payload=json.dumps(payload).encode())
        listener._on_message(None, None, message)
        ClockWindow._update_environment(clock, listener.cached_data)

    update("home/environment/inside", {"temperature": 21.75})
    assert (clock.label_room.text, clock.label_room_temp.text) == ("H.Avg:", "21.8°C")

    update("home/environment/living/other", {"hostname": "other", "temperature": 25})
    assert (clock.label_room.text, clock.label_room_temp.text) == ("H.Avg:", "21.8°C")

    topic = "home/environment/living/bathroom-clock"
    update(topic, {"hostname": "bathroom-clock", "temperature": 0.0})
    assert (clock.label_room.text, clock.label_room_temp.text) == ("Room:", "0.0°C")

    update(topic, {"hostname": "bathroom-clock", "temperature": None})
    assert (clock.label_room.text, clock.label_room_temp.text) == ("H.Avg:", "21.8°C")

    update("home/environment/inside", {"temperature": None})
    assert (clock.label_room.text, clock.label_room_temp.text) == ("H.Avg:", "--")

    update(topic, {"hostname": "bathroom-clock", "temperature": 23.2})
    assert (clock.label_room.text, clock.label_room_temp.text) == ("Room:", "23.2°C")
