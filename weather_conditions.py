"""Resolve the actual weather conditions for a node.

The node's own sensors are the primary source. The Open-Meteo API is used to
verify each reading and to fill in the values a node cannot measure
(precipitation, cloud cover, day/night). Readings are matched to the API sample
for the same hour, so a reading is always compared against the weather that was
actually happening at its timestamp. If the API is unreachable the node-only
result is still returned, so a node never depends on the API.
"""

from __future__ import annotations

import math
import os
import threading
import time
from datetime import datetime
from typing import Any

import httpx

import models

OPEN_METEO_URL = os.getenv("WEATHER_API_URL", "https://api.open-meteo.com/v1/forecast")
WEATHER_API_TIMEOUT = float(os.getenv("WEATHER_API_TIMEOUT", "5"))
WEATHER_API_CACHE_TTL = int(os.getenv("WEATHER_API_CACHE_TTL", "600"))
WEATHER_HISTORY_HOURS = int(os.getenv("WEATHER_HISTORY_HOURS", "24"))
WEATHER_HISTORY_LIMIT = int(os.getenv("WEATHER_HISTORY_LIMIT", "500"))

# how far a reading may sit from an API hourly sample before it has no match
MATCH_WINDOW_MINUTES = 90

HOURLY_FIELDS = (
    "temperature_2m",
    "relative_humidity_2m",
    "surface_pressure",
    "cloud_cover",
    "precipitation",
    "weather_code",
    "is_day",
    "wind_speed_10m",
)

# how far a node reading may drift from the API before it counts as a disagreement
TOLERANCE = {
    "temperature": 3.0,
    "humidity": 15.0,
    "pressure": 5.0,
}

# WMO 4677 weather codes used by Open-Meteo
WMO_CONDITIONS = {
    0: "clear",
    1: "mainly_clear",
    2: "partly_cloudy",
    3: "overcast",
    45: "fog",
    48: "fog",
    51: "drizzle",
    53: "drizzle",
    55: "drizzle",
    56: "freezing_drizzle",
    57: "freezing_drizzle",
    61: "rain",
    63: "rain",
    65: "heavy_rain",
    66: "freezing_rain",
    67: "freezing_rain",
    71: "snow",
    73: "snow",
    75: "snow",
    77: "snow",
    80: "rain",
    81: "rain",
    82: "heavy_rain",
    85: "snow",
    86: "snow",
    95: "thunderstorm",
    96: "thunderstorm",
    99: "thunderstorm",
}

PRECIPITATION_CONDITIONS = {
    "drizzle",
    "freezing_drizzle",
    "rain",
    "heavy_rain",
    "freezing_rain",
    "snow",
    "thunderstorm",
}

_series_cache: dict[tuple[float, float, int], tuple[float, list[dict[str, Any]]]] = {}
_cache_lock = threading.Lock()


def _series_value(hourly: dict, key: str, index: int):
    values = hourly.get(key) or []
    return values[index] if index < len(values) else None


def fetch_weather_series(latitude: float, longitude: float, past_days: int) -> list[dict[str, Any]]:
    """Return hourly Open-Meteo samples for a coordinate, or an empty list.

    The whole series is fetched once and cached for WEATHER_API_CACHE_TTL
    seconds, so a history request only ever makes a single API call. Any
    network or parsing error degrades to an empty list.
    """
    key = (round(latitude, 3), round(longitude, 3), past_days)
    now = time.monotonic()
    with _cache_lock:
        cached = _series_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]

    try:
        response = httpx.get(
            OPEN_METEO_URL,
            params={
                "latitude": latitude,
                "longitude": longitude,
                "hourly": ",".join(HOURLY_FIELDS),
                "timezone": "UTC",
                "past_days": past_days,
                "forecast_days": 1,
            },
            timeout=WEATHER_API_TIMEOUT,
        )
        response.raise_for_status()
        hourly = response.json().get("hourly") or {}
    except (httpx.HTTPError, ValueError) as error:
        print(f"could not fetch external weather for ({latitude}, {longitude}): {error}")
        return []

    series: list[dict[str, Any]] = []
    for index, timestamp in enumerate(hourly.get("time") or []):
        try:
            observed_at = datetime.fromisoformat(timestamp)
        except ValueError:
            continue
        is_day = _series_value(hourly, "is_day", index)
        series.append(
            {
                "observed_at": observed_at,
                "temperature": _series_value(hourly, "temperature_2m", index),
                "humidity": _series_value(hourly, "relative_humidity_2m", index),
                "pressure": _series_value(hourly, "surface_pressure", index),
                "cloud_cover": _series_value(hourly, "cloud_cover", index),
                "precipitation": _series_value(hourly, "precipitation", index),
                "weather_code": _series_value(hourly, "weather_code", index),
                "is_day": None if is_day is None else bool(is_day),
                "wind_speed": _series_value(hourly, "wind_speed_10m", index),
            }
        )

    with _cache_lock:
        _series_cache[key] = (now + WEATHER_API_CACHE_TTL, series)
    return series


def sample_at(series: list[dict[str, Any]], when: datetime) -> dict[str, Any] | None:
    """Return the API sample closest to a reading's timestamp, or None."""
    if not series:
        return None
    reference = when.replace(tzinfo=None) if when.tzinfo else when
    closest = min(series, key=lambda sample: abs((sample["observed_at"] - reference).total_seconds()))
    gap_minutes = abs((closest["observed_at"] - reference).total_seconds()) / 60
    if gap_minutes > MATCH_WINDOW_MINUTES:
        return None
    return closest


def _resolved_value(node_value, api_value, tolerance: float) -> dict[str, Any]:
    if node_value is not None:
        agrees = None
        if api_value is not None:
            agrees = abs(float(node_value) - float(api_value)) <= tolerance
        return {"value": node_value, "source": "node", "agrees": agrees}
    if api_value is not None:
        return {"value": api_value, "source": "api", "agrees": None}
    return {"value": None, "source": "missing", "agrees": None}


def _cloud_from_light(is_day: bool | None, light_level) -> str | None:
    if is_day is not True or light_level is None:
        return None
    lux = float(light_level)
    if lux <= 500:
        return "overcast"
    if lux <= 5000:
        return "partly_cloudy"
    if lux >= 20000:
        return "clear"
    return None


def _cloud_from_api(cloud_cover) -> str | None:
    if cloud_cover is None:
        return None
    percent = float(cloud_cover)
    if percent < 12:
        return "clear"
    if percent < 38:
        return "mainly_clear"
    if percent < 63:
        return "partly_cloudy"
    return "overcast"


def _resolve_cloud(node_condition, api_condition, notes: list[str]) -> tuple[str, str]:
    if node_condition is not None:
        if api_condition is not None and api_condition != node_condition:
            notes.append(
                f"node light suggests {node_condition}, API cloud cover suggests {api_condition}"
            )
        return node_condition, "node"
    if api_condition is not None:
        return api_condition, "api"
    return "unknown", "unknown"


def resolve_conditions(
    node: models.Node,
    reading: models.WeatherReading | None,
    external: dict[str, Any] | None,
) -> dict[str, Any]:
    """Reconcile one node reading with its time-matched API sample."""
    api = external or {}
    node_temperature = reading.temperature if reading else None
    node_humidity = reading.humidity if reading else None
    node_pressure = reading.pressure if reading else None
    node_light = reading.light_level if reading else None

    resolved = {
        "temperature": _resolved_value(node_temperature, api.get("temperature"), TOLERANCE["temperature"]),
        "humidity": _resolved_value(node_humidity, api.get("humidity"), TOLERANCE["humidity"]),
        "pressure": _resolved_value(node_pressure, api.get("pressure"), TOLERANCE["pressure"]),
        "light_level": _resolved_value(node_light, None, 0.0),
    }

    notes: list[str] = []

    if reading is None:
        notes.append("no node reading available, values fall back to the weather API")
    if not external:
        notes.append("no external weather sample for this timestamp, using node data only")

    weather_code = api.get("weather_code")
    is_day = api.get("is_day")
    code_condition = WMO_CONDITIONS.get(weather_code) if weather_code is not None else None

    if code_condition in PRECIPITATION_CONDITIONS:
        condition, condition_source = code_condition, "api"
        notes.append("node has no precipitation sensor, condition taken from the weather API")
    elif code_condition == "fog" or (
        node_humidity is not None and float(node_humidity) >= 96
    ):
        condition = "fog"
        condition_source = "node" if node_humidity is not None and float(node_humidity) >= 96 else "api"
    else:
        node_cloud = _cloud_from_light(is_day, node_light)
        api_cloud = _cloud_from_api(api.get("cloud_cover"))
        condition, condition_source = _resolve_cloud(node_cloud, api_cloud, notes)

    for name, value in resolved.items():
        if value["agrees"] is False:
            notes.append(f"node {name} disagrees with the weather API")

    return {
        "node_id": node.node_id,
        "condition": condition,
        "condition_source": condition_source,
        "is_day": is_day,
        "resolved": resolved,
        "node_reading": reading,
        "external": {
            "temperature": api.get("temperature"),
            "humidity": api.get("humidity"),
            "pressure": api.get("pressure"),
            "cloud_cover": api.get("cloud_cover"),
            "precipitation": api.get("precipitation"),
            "weather_code": api.get("weather_code"),
            "is_day": is_day,
            "wind_speed": api.get("wind_speed"),
            "observed_at": api.get("observed_at"),
        } if external else None,
        "notes": notes,
    }


def build_conditions(
    node: models.Node,
    readings: list[models.WeatherReading],
    history_hours: int,
) -> dict[str, Any]:
    """Resolve every reading in the window, fetching the API series once."""
    series: list[dict[str, Any]] = []
    if readings and node.latitude is not None and node.longitude is not None:
        past_days = max(1, min(92, math.ceil(history_hours / 24)))
        series = fetch_weather_series(float(node.latitude), float(node.longitude), past_days)
    items = [
        resolve_conditions(node, reading, sample_at(series, reading.recorded_at))
        for reading in readings
    ]
    return {
        "node_id": node.node_id,
        "history_hours": history_hours,
        "count": len(items),
        "readings": items,
    }
