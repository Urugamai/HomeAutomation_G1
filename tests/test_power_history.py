import datetime

from PyQt6.QtWidgets import QApplication

from libraries.history_log import HistoryLog
from ui.adaptive_ui import EnvironmentSourcesPage, PowerConsumptionChart, PowerHistoryStore
from ui.battery_indicator import (
    CHARGING_COLOR,
    DRAINING_COLOR,
    LOW_SOC_COLOR,
    battery_flow_color,
    battery_soc_fill_color,
)


def test_power_history_store_reads_only_last_24_hours(tmp_path):
    now = datetime.datetime.now().replace(microsecond=0)
    log = HistoryLog("power", tmp_path, min_interval=0)
    log.record({"power_kw": 1.0}, timestamp=(now - datetime.timedelta(hours=24, seconds=5)).timestamp())
    log.record(
        {"power_kw": 2.0, "solar_kw": 1.25, "grid_kw": 0.5, "battery_kw": -0.75},
        timestamp=(now - datetime.timedelta(hours=23)).timestamp(),
    )

    history = PowerHistoryStore(tmp_path)

    assert history.samples == [
        (now - datetime.timedelta(hours=23), 2.0, 1.25, 0.5, -0.75)
    ]


def test_consumption_line_color_prioritizes_grid_then_battery_then_solar():
    assert (
        PowerConsumptionChart.consumption_source_color(
            (-0.1, 0.0), (-1.0, -1.0), (2.0, 2.0)
        ).name()
        == "#d62728"
    )
    assert (
        PowerConsumptionChart.consumption_source_color(
            (0.0, 0.0), (-1.0, 0.0), (2.0, 2.0)
        ).name()
        == "#1f5fbf"
    )
    assert (
        PowerConsumptionChart.consumption_source_color(
            (0.0, 0.0), (0.0, 0.0), (2.0, 2.0)
        ).name()
        == "#2ca02c"
    )


def test_chart_normalizes_legacy_samples_without_battery_flow():
    timestamp = datetime.datetime.now()
    app = QApplication.instance() or QApplication([])
    chart = PowerConsumptionChart()

    chart.set_samples([(timestamp, 2.0, 1.5, 0.5)])

    assert chart.samples == [(timestamp, 2.0, 1.5, 0.5, None)]
    chart.deleteLater()
    app.processEvents()


def test_battery_soc_color_reflects_flow_and_preserves_deadband_color():
    assert battery_flow_color(-0.101) == DRAINING_COLOR
    assert battery_flow_color(0.101) == CHARGING_COLOR
    assert battery_flow_color(0.1, DRAINING_COLOR) == DRAINING_COLOR


def test_low_battery_soc_overrides_battery_flow_color():
    assert battery_soc_fill_color(9.9, CHARGING_COLOR) == LOW_SOC_COLOR
    assert battery_soc_fill_color(100, CHARGING_COLOR) == CHARGING_COLOR


def test_environment_timestamp_is_formatted_as_local_datetime():
    source = {"timestamp": 1_726_000_000}

    row = EnvironmentSourcesPage._source_row("Living", source)

    assert row[-1] == datetime.datetime.fromtimestamp(1_726_000_000).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    assert row[4] == "--"


def test_environment_light_irradiance_is_displayed_without_conversion():
    row = EnvironmentSourcesPage._source_row("living", {"light_w_m2": 320})

    assert row[6] == "320.0 W/m²"


def test_environment_gas_resistance_is_displayed_in_kilohms():
    row = EnvironmentSourcesPage._source_row("living", {"gas_resistance_ohms": 52300})
    assert row[5] == "52.3 kΩ"
    assert EnvironmentSourcesPage._source_row("living", {})[5] == "--"


def test_environment_indoor_average_excludes_ecowitt_outdoor_source():
    average, sensor_count = EnvironmentSourcesPage._indoor_temperature_average(
        {
            "Ecowitt": {"temperature": 12.0},
            "living": {"temperature": 21.0},
            "ecowitt-indoor": {"temperature": 22.0},
            "offline": {},
        }
    )

    assert average == 21.5
    assert sensor_count == 2
