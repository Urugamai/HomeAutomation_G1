import datetime
import json
from unittest.mock import Mock

from controllers import matter_thermostat_daemon
from libraries.chart_history import climate_samples
from libraries.history_log import HistoryLog, read_records


def test_thermostat_publishes_and_records_climate_history(tmp_path, monkeypatch):
    root = tmp_path / "history"
    client = Mock()
    monkeypatch.setattr(matter_thermostat_daemon, "create_client", lambda: client)
    monkeypatch.setattr(
        matter_thermostat_daemon.MatterThermostatDaemon,
        "_load_config",
        lambda self: {"room-name": "Study thermostat"},
    )
    monkeypatch.setattr(
        matter_thermostat_daemon,
        "HistoryLog",
        lambda series: HistoryLog(series, root),
    )
    timestamp = datetime.datetime.now().replace(microsecond=0).timestamp()
    monkeypatch.setattr(matter_thermostat_daemon.time, "time", lambda: timestamp)
    daemon = matter_thermostat_daemon.MatterThermostatDaemon()

    daemon._publish_temperature(21.26, 48.34)

    topic, message = client.publish.call_args.args
    payload = json.loads(message)
    assert topic == "home/environment/thermostat"
    assert client.publish.call_args.kwargs == {"retain": True}
    assert payload["hostname"] == "Study thermostat"
    assert payload["temperature"] == 21.3
    assert payload["humidity"] == 48.3
    start = datetime.datetime.fromtimestamp(timestamp - 60)
    end = datetime.datetime.fromtimestamp(timestamp + 60)
    assert read_records("environment", start, end, root) == [{
        "t": timestamp,
        "source": "Study thermostat",
        "temperature": 21.3,
        "humidity": 48.3,
    }]
    HistoryLog("hvac", root).record(
        {"heating_setpoint": 20, "cooling_setpoint": 24},
        timestamp=timestamp,
    )
    assert climate_samples(start, end, root)[0]["indoor_temperatures"] == {
        "Study thermostat": 21.3,
    }

    monkeypatch.setattr(matter_thermostat_daemon.time, "time", lambda: timestamp + 61)
    daemon._publish_temperature(22.0)
    records = read_records("environment", start, end + datetime.timedelta(seconds=1), root)
    assert records[-1] == {
        "t": timestamp + 61,
        "source": "Study thermostat",
        "temperature": 22.0,
    }
    assert "humidity" not in json.loads(client.publish.call_args.args[1])
