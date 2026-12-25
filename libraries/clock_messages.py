"""Configurable, ordered rules for the clock message banner."""

import math
import operator
from pathlib import Path

import yaml


FIELDS = {
    "house_temperature",
    "outside_temperature",
    "target_min",
    "target_max",
    "forecast_today_min",
    "forecast_today_max",
    "forecast_tomorrow_min",
    "forecast_tomorrow_max",
}
OPERATORS = {
    "lt": operator.lt,
    "le": operator.le,
    "gt": operator.gt,
    "ge": operator.ge,
}


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def load_clock_messages(path):
    """Load and validate message rules; the first matching rule wins."""
    with Path(path).open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if not isinstance(config, dict):
        raise ValueError("clock message configuration must be a mapping")
    default = config.get("default")
    rules = config.get("rules")
    if not isinstance(default, str) or not default.strip() or "\n" in default:
        raise ValueError("default must be a non-empty single-line message")
    if not isinstance(rules, list):
        raise ValueError("rules must be a list")
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValueError("each rule must be a mapping")
        message = rule.get("message")
        conditions = rule.get("conditions")
        if not isinstance(message, str) or not message.strip() or "\n" in message:
            raise ValueError("each rule needs a non-empty single-line message")
        if not isinstance(conditions, list) or not conditions:
            raise ValueError(f"{message}: conditions must be a non-empty list")
        for condition in conditions:
            if not isinstance(condition, dict):
                raise ValueError(f"{message}: condition must be a mapping")
            if (
                not isinstance(condition.get("field"), str)
                or condition["field"] not in FIELDS
                or not isinstance(condition.get("op"), str)
                or condition["op"] not in OPERATORS
            ):
                raise ValueError(f"{message}: unknown field or comparison operator")
            if ("value" in condition) == ("other" in condition):
                raise ValueError(f"{message}: specify exactly one of value or other")
            if "other" in condition:
                if not isinstance(condition["other"], str) or condition["other"] not in FIELDS:
                    raise ValueError(f"{message}: unknown comparison field")
                if "offset" in condition and _number(condition["offset"]) is None:
                    raise ValueError(f"{message}: offset must be a finite number")
            elif _number(condition["value"]) is None or "offset" in condition:
                raise ValueError(f"{message}: value must be finite and cannot have an offset")
            if set(condition) - {"field", "op", "value", "other", "offset"}:
                raise ValueError(f"{message}: unknown condition keys")
    return config


def _telemetry_values(data):
    settings = data.get("hvac_settings") or {}
    sources = data.get("environment_sources") or {}
    outside = sources.get("Ecowitt") or {}
    outside_temperature = next(
        (outside[key] for key in ("outside_temp", "outdoor_temperature", "outdoor_temp", "temperature")
         if outside.get(key) is not None),
        None,
    )
    values = {
        "house_temperature": data.get("hvac_temperature"),
        "outside_temperature": outside_temperature,
        "target_min": settings.get("target_min"),
        "target_max": settings.get("target_max"),
    }
    for forecast in data.get("forecast_set") or []:
        if forecast.get("day_index") in (0, 1):
            day = "today" if forecast["day_index"] == 0 else "tomorrow"
            values[f"forecast_{day}_min"] = forecast.get("expected_min")
            values[f"forecast_{day}_max"] = forecast.get("expected_max")
    return {key: _number(value) for key, value in values.items()}


def select_clock_message(config, data):
    values = _telemetry_values(data)
    for rule in config["rules"]:
        matches = True
        for condition in rule["conditions"]:
            left = values.get(condition["field"])
            if "other" in condition:
                right = values.get(condition["other"])
                if right is not None:
                    right += float(condition.get("offset", 0))
            else:
                right = float(condition["value"])
            if left is None or right is None or not OPERATORS[condition["op"]](left, right):
                matches = False
                break
        if matches:
            return rule["message"]
    return config["default"]
