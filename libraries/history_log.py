"""Long-term, append-only history kept on the NAS by the daemon that owns each value.

Every series is a directory of one-JSON-object-per-line files, one file per local
day (``<root>/<series>/YYYY-MM-DD.jsonl``). Records are never pruned, so charts and
the future analytics page can look back over weeks, months, years or all time.
Each record has an epoch-seconds ``t`` plus the series' own fields; ``None`` values
are omitted.

Daemons write with ``HistoryLog.record``; displays read with ``read_records`` and
shrink long ranges with ``aggregate``.
"""
import datetime
import json
import logging
import threading
import time
from pathlib import Path

LOGGER = logging.getLogger(__name__)

HISTORY_ROOT = Path("/mnt/WatsonHome/history")
DEFAULT_MIN_INTERVAL = 60.0
FILE_SUFFIX = ".jsonl"
DAY_FORMAT = "%Y-%m-%d"


class HistoryLog:
    """Appends rate-limited records for one series."""

    def __init__(self, series, root=None, min_interval=DEFAULT_MIN_INTERVAL):
        self.series = series
        self.root = Path(root or HISTORY_ROOT)
        self.min_interval = float(min_interval)
        self._last_written = {}
        self._lock = threading.Lock()
        self._warned = False

    @property
    def directory(self):
        return self.root / self.series

    def record(self, fields, key=None, force=False, timestamp=None):
        """Appends ``fields``; returns True when written.

        Writes are skipped until ``min_interval`` has passed since the last write for
        the same ``key`` (e.g. a sensor name) unless ``force`` is set, so daemons can
        call this from every tick and use ``force`` to capture state changes.
        """
        timestamp = time.time() if timestamp is None else float(timestamp)
        with self._lock:
            last = self._last_written.get(key)
            if not force and last is not None and 0 <= timestamp - last < self.min_interval:
                return False
            if not self.root.parent.is_dir():
                if not self._warned:
                    LOGGER.warning("History storage is unavailable: %s", self.root)
                    self._warned = True
                return False
            record = {"t": round(timestamp, 1)}
            record.update(
                (name, value) for name, value in fields.items() if value is not None
            )
            day = datetime.datetime.fromtimestamp(timestamp).strftime(DAY_FORMAT)
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                with (self.directory / f"{day}{FILE_SUFFIX}").open(
                    "a", encoding="utf-8"
                ) as handle:
                    handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            except (OSError, TypeError, ValueError) as exc:
                LOGGER.warning("Unable to append %s history: %s", self.series, exc)
                return False
            self._last_written[key] = timestamp
            return True


def read_records(series, start, end, root=None):
    """Records of ``series`` with start <= time <= end (naive local datetimes), oldest first."""
    directory = Path(root or HISTORY_ROOT) / series
    start_ts, end_ts = start.timestamp(), end.timestamp()
    records = []
    day = start.date() - datetime.timedelta(days=1)  # files are named by local date
    while day <= end.date() + datetime.timedelta(days=1):
        path = directory / f"{day.strftime(DAY_FORMAT)}{FILE_SUFFIX}"
        day += datetime.timedelta(days=1)
        try:
            handle = path.open("r", encoding="utf-8")
        except OSError:
            continue
        with handle:
            for line in handle:
                try:
                    record = json.loads(line)
                    timestamp = float(record["t"])
                except (ValueError, KeyError, TypeError):
                    continue  # a crash can leave a partial last line
                if start_ts <= timestamp <= end_ts:
                    records.append(record)
    records.sort(key=lambda record: record["t"])
    return records


def aggregate(records, bucket_seconds):
    """Downsamples records into time buckets for long chart ranges.

    Numbers are averaged, anything else keeps its latest value. Records that differ
    in ``source`` are never mixed.
    """
    buckets = {}
    for record in records:
        key = (int(record["t"] // bucket_seconds) * bucket_seconds, record.get("source"))
        buckets.setdefault(key, []).append(record)
    result = []
    for (bucket_start, _source), group in sorted(
        buckets.items(), key=lambda item: item[0][0]
    ):
        merged = {}
        for name in {name for record in group for name in record}:
            values = [record[name] for record in group if name in record]
            numbers = [
                value for value in values
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            ]
            merged[name] = (
                sum(numbers) / len(numbers) if len(numbers) == len(values) else values[-1]
            )
        merged["t"] = float(bucket_start)
        result.append(merged)
    return result
