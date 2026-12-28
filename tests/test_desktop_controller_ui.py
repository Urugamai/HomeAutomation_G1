import datetime
import json
import time
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QApplication

from desk_controller import DeskControllerWindow
from libraries.cbus_cover import COVER_POSITIONS_TOPIC
from libraries.mqtt_engine import MqttTelemetryListener
from ui.adaptive_ui import DesktopDashboard
from ui.cbus_floor_page import CbusFloorPage


def _application():
    return QApplication.instance() or QApplication([])


def test_desktop_dashboard_keeps_both_charts_without_clock():
    app = _application()
    dashboard = DesktopDashboard()

    dashboard.apply_hardware_profile(800, 480)
    dashboard.set_climate_samples(
        [
            {
                "timestamp": datetime.datetime.now(),
                "indoor_temperatures": {"living": 21.0},
                "outdoor_temperature": 15.0,
                "heating_setpoint": 20.0,
                "cooling_setpoint": 24.0,
                "heater_on": False,
                "cooler_on": False,
                "fan_on": False,
            }
        ]
    )

    assert dashboard.current_profile == "DESKTOP_CONTROLLER"
    assert dashboard.time_lbl.isHidden()
    assert not dashboard.power_chart.isHidden()
    assert not dashboard.climate_chart.isHidden()
    assert not dashboard.climate_chart.show_title
    assert dashboard.power_chart.minimumHeight() == 100
    assert not dashboard.soc_bar.isHidden()
    assert len(dashboard.climate_chart.samples) == 1
    dashboard._update_forecast_labels(
        [
            {
                "day_index": 0,
                "expected_min": 15.0,
                "expected_max": 23.0,
                "rain_probability": 20,
                "summary": "Partly cloudy",
            },
            {
                "day_index": 1,
                "expected_min": 14.0,
                "expected_max": 21.0,
                "rain_probability": 10,
                "summary": "Sunny",
            },
        ]
    )
    assert "<br>" not in dashboard.today_forecast_lbl.text()
    assert "<br>" not in dashboard.tomorrow_forecast_lbl.text()
    assert ":</b>" in dashboard.today_forecast_lbl.text()
    assert ":</b>" in dashboard.tomorrow_forecast_lbl.text()
    assert "Today" not in dashboard.today_forecast_lbl.text()
    assert "Tomorrow" not in dashboard.tomorrow_forecast_lbl.text()
    dashboard.refresh_telemetry_ui({"battery_soc": 76.4})
    assert dashboard.solar_widget.lbl.isHidden()
    assert dashboard.battery_widget.meter.minimumHeight() == 28
    assert "SOC 76%" in dashboard.battery_widget.meter.overlay_text
    dashboard.deleteLater()
    app.processEvents()


def test_desktop_grid_sign_and_house_power_during_grid_battery_charging():
    app = _application()
    dashboard = DesktopDashboard()
    dashboard.apply_hardware_profile(800, 480)
    dashboard.show()
    app.processEvents()
    dashboard.refresh_telemetry_ui(
        {"solar_power": 5.0, "battery_flow": 16.0, "grid_flow": 20.0}
    )
    assert dashboard.power_chart.latest_power_kw == pytest.approx(9.0)
    assert "Grid Flow: -20.00 kW" in dashboard.grid_widget.meter.overlay_text
    dashboard.refresh_telemetry_ui(
        {"solar_power": 8.0, "battery_flow": 0.0, "grid_flow": -3.0}
    )
    assert dashboard.power_chart.latest_power_kw == pytest.approx(5.0)
    assert "Grid Flow: 3.00 kW" in dashboard.grid_widget.meter.overlay_text
    dashboard.close()
    dashboard.deleteLater()
    app.processEvents()


def test_compact_floor_controls_omit_dimmers_and_use_smaller_buttons():
    app = _application()
    commands = []
    page = CbusFloorPage(
        "Ground",
        lambda address, is_on, brightness: commands.append(
            (address, is_on, brightness)
        ),
        compact=True,
    )

    page.refresh_devices(
        {
            "56/1/1": {
                "address": "56/1/1",
                "name": "G_KITCHEN",
                "state": "ON",
                "brightness": 255,
            }
        }
    )

    button = page._buttons["56/1/1"]
    assert page._sliders == {}
    assert page.columns == 6
    assert button.minimumHeight() == 18
    assert button.text() == "ON"

    button.click()

    assert commands == [("56/1/1", False, 0)]
    page.deleteLater()
    app.processEvents()


def test_compact_floor_buttons_expand_to_fit_screen_and_resize(monkeypatch):
    app = _application()
    monkeypatch.setattr(MqttTelemetryListener, "start", lambda listener: None)
    window = DeskControllerWindow()
    window.resize(800, 480)
    window.show()
    page = window.ground_floor_page

    def devices(count):
        return {
            index: {
                "address": index,
                "name": f"G_ROOM{index:02d}_L",
                "state": "OFF",
                "brightness": 0,
            }
            for index in range(count)
        }

    page.refresh_devices(devices(42))
    window.tabs.setCurrentWidget(page)
    app.processEvents()
    app.processEvents()

    seven_row_height = page._buttons[0].height()
    assert seven_row_height > 18
    assert page.scroll.verticalScrollBar().maximum() == 0
    assert page.grid.itemAt(41).widget().geometry().bottom() < page.scroll.viewport().height()

    page.refresh_devices(devices(51))
    app.processEvents()
    app.processEvents()
    nine_row_height = page._buttons[0].height()
    assert 18 < nine_row_height < seven_row_height
    assert page.scroll.verticalScrollBar().maximum() == 0
    assert page.grid.itemAt(50).widget().geometry().bottom() < page.scroll.viewport().height()

    window.resize(800, 600)
    app.processEvents()
    app.processEvents()
    assert page._buttons[0].height() > nine_row_height
    assert page.scroll.verticalScrollBar().maximum() == 0
    window.close()
    window.deleteLater()
    app.processEvents()


def test_full_controller_ground_floor_uses_six_narrow_columns():
    app = _application()
    page = CbusFloorPage("Ground", lambda *_: None)

    assert page.columns == 6
    assert page.grid.horizontalSpacing() == 4

    page.refresh_devices(
        {
            "56/1/1": {
                "address": "56/1/1",
                "name": "G_KITCHEN",
                "state": "ON",
                "brightness": 255,
            }
        }
    )

    assert page._buttons["56/1/1"].minimumWidth() == 0
    page.deleteLater()
    app.processEvents()


@pytest.mark.parametrize("compact", [False, True])
def test_cover_buttons_cycle_with_delayed_feedback_and_independent_devices(compact):
    app = _application()
    commands = []
    page = CbusFloorPage("Ground", lambda *command: commands.append(command), compact=compact)
    devices = {
        31: {
            "address": 31, "name": "G_STDY_B_W", "state": "OFF", "brightness": 0,
            "cover_percent_open": 25, "cover_updated_at": time.time(),
            "cover_motion": "stopped",
        },
        32: {
            "address": 32, "name": "G_RMPS_S_EL", "state": "ON", "brightness": 255,
            "cover_percent_open": 60, "cover_updated_at": time.time(),
            "cover_motion": "stopped",
        },
        33: {"address": 33, "name": "G_KTCH_L", "state": "OFF", "brightness": 0},
    }
    page.refresh_devices(devices)
    blind = page._buttons[31]
    shutter = page._buttons[32]
    light = page._buttons[33]

    blind.click()
    shutter.click()
    for _ in range(3):
        page.refresh_devices(devices)
        blind.click()
    shutter.click()
    light.click()

    assert commands == [
        (31, True, 255), (32, False, 0), (31, True, 5),
        (31, False, 0), (31, True, 5), (32, True, 5), (33, True, 255),
    ]
    assert blind.text() == "~25%"
    assert shutter.text() == "~60%"
    assert light.isCheckable()

    for state, brightness in [("ON", 255), ("ON", 5), ("OFF", 0), ("ON", 5)]:
        devices[31] = {**devices[31], "state": state, "brightness": brightness}
        page.refresh_devices(devices)
        page.refresh_devices(devices)
        assert blind.text() == "~25%"
    blind.click()
    assert commands[-1] == (31, True, 255)
    page.deleteLater()
    app.processEvents()


def test_cover_waits_for_state_and_does_not_advance_when_publish_fails():
    app = _application()
    commands = []

    def reject(*command):
        commands.append(command)
        return False

    page = CbusFloorPage("Ground", reject)
    device = {"address": 31, "name": "G_STDY_B_W"}
    page.refresh_devices({31: device})
    button = page._buttons[31]
    assert not button.isEnabled()
    device = {**device, "state": "OFF", "brightness": 0}
    page.refresh_devices({31: device})
    button.click()
    button.click()
    assert commands == [(31, True, 255), (31, True, 255)]
    assert button.text() == "--%"
    assert "failed" in page.status_label.text()
    page.deleteLater()
    app.processEvents()


def test_cover_timeout_resynchronises_before_another_command(monkeypatch):
    app = _application()
    clock = [0.0]
    monkeypatch.setattr("ui.cbus_floor_page.time.monotonic", lambda: clock[0])
    commands = []
    page = CbusFloorPage("Ground", lambda *command: commands.append(command))
    device = {"address": 31, "name": "G_STDY_B_W", "state": "OFF", "brightness": 0}
    page.refresh_devices({31: device})
    button = page._buttons[31]
    button.click()
    clock[0] = 31.0
    button.click()
    assert commands == [(31, True, 255)]
    assert button.text() == "--%"
    assert "not confirmed" in page.status_label.text()
    button.click()
    assert commands[-1] == (31, True, 255)
    page.deleteLater()
    app.processEvents()


def test_cover_external_stop_and_unknown_starting_direction():
    app = _application()
    commands = []
    page = CbusFloorPage("Ground", lambda *command: commands.append(command))
    device = {"address": 31, "name": "G_STDY_B_W", "state": "ON", "brightness": 5}
    page.refresh_devices({31: device})
    button = page._buttons[31]
    assert button.text() == "--%"
    button.click()
    assert commands[-1] == (31, True, 255)
    page.refresh_devices({31: {**device, "brightness": 255}})
    page.refresh_devices({31: device})
    assert button.text() == "--%"
    button.click()
    assert commands[-1] == (31, False, 0)
    page.deleteLater()
    app.processEvents()


def test_cbus_telemetry_keeps_previous_device_snapshots():
    listener = MqttTelemetryListener()
    listener._process_cbus_message(
        "homeassistant/light/cbus_31/state", {"state": "ON", "brightness": 255}
    )
    previous = listener.cached_data["cbus_devices"]
    listener._process_cbus_message(
        "homeassistant/light/cbus_31/state", {"state": "ON", "brightness": 5}
    )
    assert previous[31]["brightness"] == 255
    assert listener.cached_data["cbus_devices"][31]["brightness"] == 5


def test_cover_percentage_snapshot_reaches_screen_and_expires():
    app = _application()
    listener = MqttTelemetryListener()
    listener._process_cbus_message(
        "homeassistant/light/cbus_31/config", {"name": "G_STDY_B_W"}
    )
    listener._process_cbus_message(
        "homeassistant/light/cbus_31/state", {"state": "ON", "brightness": 5}
    )
    original = listener.cached_data["cbus_devices"]
    payload = {"updated_at": time.time(), "devices": {
            "31": {"percent_open": 42.6, "motion": "stopped"},
        }}
    listener._on_message(
        None, None,
        SimpleNamespace(topic=COVER_POSITIONS_TOPIC, payload=json.dumps(payload).encode()),
    )
    assert "cover_percent_open" not in original[31]
    page = CbusFloorPage("Ground", lambda *_: None)
    page.refresh_devices(listener.cached_data["cbus_devices"])
    assert page._buttons[31].text() == "~43%"
    assert "Estimated" in page._buttons[31].toolTip()
    page._devices[31] = {**page._devices[31], "cover_updated_at": time.time() - 16}
    page._refresh_cover_labels()
    assert page._buttons[31].text() == "--%"
    page.deleteLater()
    app.processEvents()


def test_cbus_stop_publishes_existing_queue_envelope_and_reports_failure():
    listener = MqttTelemetryListener()
    messages = []

    def publish(topic, payload, qos, retain):
        messages.append((topic, json.loads(payload), qos, retain))
        return SimpleNamespace(rc=0)

    listener.client = SimpleNamespace(publish=publish)
    assert listener.set_cbus_device(31, True, 5) is True
    assert messages == [
        (
            "home/cbus/queued-command",
            {
                "topic": "homeassistant/light/cbus_31/set",
                "payload": {"state": "ON", "brightness": 5, "transition": 0},
                "reason": "touchscreen control",
                "source": "home-controller",
            },
            1,
            False,
        )
    ]
    listener.client = SimpleNamespace(
        publish=lambda *args, **kwargs: SimpleNamespace(rc=4)
    )
    assert listener.set_cbus_device(31, True, 5) is False


def test_cbus_name_mapping_and_floor_override():
    from libraries.cbus_names import CbusNameMapper

    names = CbusNameMapper.load()
    assert names.display_name("G_KTCH_BD2") == "Kitchen Bedroom 2"
    assert names.display_name("1_WIR") == "Walk-in-Robe"
    assert names.floor_for("G_BCNY_L_W") == "First"
    assert names.display_name("G_BCNY_L_W") == "Balcony Light West"
    assert names.floor_for("1_BCNY_L_W") == "First"
    assert names.floor_for("G_DIN") == "Ground"
    assert names.color_for("G_KTCH_L") == "#ADD8E6"
    assert names.color_for("G_LNG_UPLIGHT") == "#ADD8E6"
    assert names.color_for("G_LNG_LIGHT_N") == "#ADD8E6"
    assert names.display_name("G_LNG_UPLIGHT") == "Lounge Uplight"
    assert names.display_name("G_KTCH_L_SINK") == "Kitchen Light Sink"
    assert names.color_for("G_STDY_B_W") == "#D3D3D3"
    assert names.color_for("G_RMPS_S_EL") == "#BEBEBE"
    assert names.color_for("G_FAN") == "#FFFFE0"


def test_desktop_window_uses_top_tabs_and_shared_telemetry(monkeypatch):
    app = _application()
    monkeypatch.setattr(MqttTelemetryListener, "start", lambda listener: None)
    window = DeskControllerWindow()

    assert window.tabs.tabPosition().name == "North"
    assert [
        window.tabs.tabText(index) for index in range(window.tabs.count())
    ] == ["Home", "Sensors", "Soil", "Ground", "First", "Charger", "Climate"]

    window._handle_telemetry_routing(
        {
            "environment_sources": {},
            "cbus_devices": {},
            "hvac_state": "OFF",
            "hvac_in_rest": False,
            "hvac_sequence_state": "OFF",
            "hvac_settings": {},
        }
    )

    assert window.ground_floor_page.compact
    assert window.first_floor_page.compact
    assert window.climate_page.climate_chart is None
    assert window._idle_timer.interval() == 5 * 60 * 1000
    display_power_calls = []
    monkeypatch.setattr(
        window,
        "_set_display_power",
        lambda enabled: display_power_calls.append(enabled),
    )
    window._sleep_display()
    assert window._display_is_sleeping
    assert not window._sleep_overlay.isHidden()
    assert window.eventFilter(None, QEvent(QEvent.Type.MouseButtonPress))
    assert not window._display_is_sleeping
    assert window._sleep_overlay.isHidden()
    assert display_power_calls == [False, True]
    window.close()
    app.processEvents()
