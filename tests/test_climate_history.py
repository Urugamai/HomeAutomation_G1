import datetime

from libraries.history_log import HistoryLog
from ui.hvac_page import ClimateHistoryStore


def test_climate_history_store_reads_last_24_hours_written_by_daemons(tmp_path):
    now = datetime.datetime.now().replace(microsecond=0)
    hvac = HistoryLog("hvac", tmp_path, min_interval=0)
    environment = HistoryLog("environment", tmp_path, min_interval=0)
    for hours_ago, temperature in ((25, 18.0), (1, 21.5)):
        timestamp = (now - datetime.timedelta(hours=hours_ago)).timestamp()
        hvac.record({"heating_setpoint": 20.0, "cooling_setpoint": 24.0}, timestamp=timestamp)
        environment.record(
            {"source": "living", "temperature": temperature}, timestamp=timestamp
        )

    samples = ClimateHistoryStore(tmp_path).samples

    assert [sample["indoor_temperatures"] for sample in samples] == [{"living": 21.5}]
