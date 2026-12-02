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
from datetime import datetime, timezone
from typing import Any

import httpx

import models

OPEN_METEO_URL = os.getenv("WEATHER_API_URL", "https://api.open-meteo.com/v1/forecast")
WEATHER_API_TIMEOUT = float(os.getenv("WEATHER_API_TIMEOUT", "5"))
WEATHER_API_CACHE_TTL = int(os.getenv("WEATHER_API_CACHE_TTL", "600"))
WEATHER_HISTORY_HOURS = int(os.getenv("WEATHER_HISTORY_HOURS", "24"))
WEATHER_HISTORY_LIMIT = int(os.getenv("WEATHER_HISTORY_LIMIT", "500"))
WEATHER_FORECAST_HOURS = int(os.getenv("WEATHER_FORECAST_HOURS", "7"))
WEATHER_FORECAST_DAYS = int(os.getenv("WEATHER_FORECAST_DAYS", "7"))

# how far a reading may sit from an API hourly sample before it has no match
MATCH_WINDOW_MINUTES = 90

MEASUREMENTS = ("temperature", "humidity", "pressure")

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

# daily aggregates Open-Meteo returns for the outlook endpoint
DAILY_FIELDS = (
    "weather_code",
    "temperature_2m_max",
    "temperature_2m_min",
    "precipitation_sum",
    "wind_speed_10m_max",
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

# conditions that describe the same kind of sky, used to compare node vs API
CONDITION_GROUP = {
    "clear": "sunny",
    "mainly_clear": "sunny",
    "partly_cloudy": "cloudy",
    "overcast": "cloudy",
    "fog": "foggy",
}

# internal conditions are collapsed into the simple weather words the client shows
DISPLAY_CONDITION = {
    "clear": "sunny",
    "mainly_clear": "sunny",
    "partly_cloudy": "cloudy",
    "overcast": "cloudy",
    "fog": "foggy",
    "drizzle": "rainy",
    "freezing_drizzle": "rainy",
    "rain": "rainy",
    "heavy_rain": "rainy",
    "freezing_rain": "rainy",
    "snow": "snowy",
    "thunderstorm": "stormy",
}

_series_cache: dict[tuple[float, float, int], tuple[float, list[dict[str, Any]]]] = {}
_forecast_cache: dict[tuple[float, float, int], tuple[float, dict[str, list[dict[str, Any]]]]] = {}
_cache_lock = threading.Lock()


def _series_value(hourly: dict, key: str, index: int):
    values = hourly.get(key) or []
    return values[index] if index < len(values) else None


def _parse_hourly(hourly: dict) -> list[dict[str, Any]]:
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
    return series


def _parse_daily(daily: dict) -> list[dict[str, Any]]:
    outlook: list[dict[str, Any]] = []
    for index, day in enumerate(daily.get("time") or []):
        try:
            observed_on = datetime.fromisoformat(day).date()
        except ValueError:
            continue
        outlook.append(
            {
                "date": observed_on,
                "weather_code": _series_value(daily, "weather_code", index),
                "temperature_max": _series_value(daily, "temperature_2m_max", index),
                "temperature_min": _series_value(daily, "temperature_2m_min", index),
                "precipitation": _series_value(daily, "precipitation_sum", index),
                "wind_speed": _series_value(daily, "wind_speed_10m_max", index),
            }
        )
    return outlook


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

    series = _parse_hourly(hourly)

    with _cache_lock:
        _series_cache[key] = (now + WEATHER_API_CACHE_TTL, series)
    return series


def fetch_forecast(latitude: float, longitude: float, forecast_days: int) -> dict[str, list[dict[str, Any]]]:
    """Return the upcoming Open-Meteo hourly and daily outlook for a coordinate.

    One call returns both the next hours and the next days, so the two forecast
    endpoints share a single cached response per coordinate. Any network or
    parsing error degrades to empty lists, so a forecast request never fails
    because of the third party.
    """
    key = (round(latitude, 3), round(longitude, 3), forecast_days)
    now = time.monotonic()
    with _cache_lock:
        cached = _forecast_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]

    try:
        response = httpx.get(
            OPEN_METEO_URL,
            params={
                "latitude": latitude,
                "longitude": longitude,
                "hourly": ",".join(HOURLY_FIELDS),
                "daily": ",".join(DAILY_FIELDS),
                "timezone": "UTC",
                "forecast_days": forecast_days,
            },
            timeout=WEATHER_API_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as error:
        print(f"could not fetch forecast for ({latitude}, {longitude}): {error}")
        return {"hourly": [], "daily": []}

    result = {
        "hourly": _parse_hourly(payload.get("hourly") or {}),
        "daily": _parse_daily(payload.get("daily") or {}),
    }
    with _cache_lock:
        _forecast_cache[key] = (now + WEATHER_API_CACHE_TTL, result)
    return result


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


def _dew_point(temperature: float, humidity: float) -> float:
    """Magnus formula dew point, used to spot fog/mist."""
    humidity = max(humidity, 1.0)
    alpha = (17.27 * temperature) / (237.7 + temperature) + math.log(humidity / 100)
    return (237.7 * alpha) / (17.27 - alpha)


def _node_condition(temperature, humidity, pressure, light_level) -> str | None:
    """Derive a condition from the node alone, day or night.

    Fog is detected from a dew point within 1 C of the air temperature (or near
    saturated humidity). In daylight the light level gives the cloud cover. At
    night light carries no cloud information, so humidity (backed by low
    pressure) is the best the node can do. Returns None only when the node has
    no usable data at all.
    """
    if humidity is not None:
        if temperature is not None and humidity >= 90:
            if _dew_point(float(temperature), float(humidity)) >= float(temperature) - 1.0:
                return "fog"
        if float(humidity) >= 97:
            return "fog"

    if light_level is not None and float(light_level) > 100:
        lux = float(light_level)
        if lux >= 20000:
            return "clear"
        if lux >= 5000:
            return "partly_cloudy"
        return "overcast"

    if humidity is not None:
        return "overcast" if float(humidity) >= 85 else "clear"
    if pressure is not None:
        return "overcast" if float(pressure) <= 1000 else "clear"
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


def _api_condition(weather_code, cloud_cover) -> str | None:
    if weather_code is not None:
        return WMO_CONDITIONS.get(weather_code)
    return _cloud_from_api(cloud_cover)


def _display(condition: str | None) -> str | None:
    if condition is None:
        return None
    return DISPLAY_CONDITION.get(condition, condition)


def _forecast_condition(weather_code, cloud_cover=None) -> str | None:
    """Display word for an Open-Meteo sample, from its WMO code or cloud cover."""
    condition = WMO_CONDITIONS.get(weather_code) if weather_code is not None else None
    if condition is None:
        condition = _cloud_from_api(cloud_cover)
    return _display(condition)


def _conditions_match(node_condition, api_condition) -> bool | None:
    """True/False when both sides describe the sky, None when not comparable.

    Precipitation is not comparable because a node has no rain sensor, so the
    API reporting rain does not contradict a node sky reading.
    """
    if node_condition is None or api_condition is None:
        return None
    if api_condition in PRECIPITATION_CONDITIONS:
        return None
    node_group = CONDITION_GROUP.get(node_condition)
    api_group = CONDITION_GROUP.get(api_condition)
    if node_group is None or api_group is None:
        return None
    return node_group == api_group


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

    node_condition = _node_condition(node_temperature, node_humidity, node_pressure, node_light)
    api_condition = _api_condition(api.get("weather_code"), api.get("cloud_cover"))

    if api_condition in PRECIPITATION_CONDITIONS:
        condition, condition_source = api_condition, "api"
    elif node_condition is not None:
        condition, condition_source = node_condition, "node"
    elif api_condition is not None:
        condition, condition_source = api_condition, "api"
    else:
        condition, condition_source = "unknown", "unknown"

    node_values = {
        "temperature": node_temperature,
        "humidity": node_humidity,
        "pressure": node_pressure,
        "light_level": node_light,
    }
    differences: list[str] = []
    api_filled: list[str] = []
    comparable = False
    for name in MEASUREMENTS:
        node_value = node_values[name]
        api_value = api.get(name)
        if node_value is None:
            if api_value is not None:
                api_filled.append(name)
            continue
        if api_value is None:
            continue
        comparable = True
        if abs(float(node_value) - float(api_value)) > TOLERANCE[name]:
            differences.append(name)

    conditions_match = _conditions_match(node_condition, api_condition)
    if conditions_match is not None:
        comparable = True
    if differences or conditions_match is False:
        matches: bool | None = False
    elif comparable:
        matches = True
    else:
        matches = None

    notes: list[str] = []
    if reading is None:
        notes.append("no node reading available, values fall back to the weather API")
    if not external:
        notes.append("no external weather sample for this timestamp, using node data only")
    if api_condition in PRECIPITATION_CONDITIONS:
        notes.append("node has no precipitation sensor, condition taken from the weather API")
    if conditions_match is False:
        notes.append(f"node reads {_display(node_condition)} but the API reports {_display(api_condition)}")
    if differences:
        notes.append(f"node and API disagree on {', '.join(differences)}")

    return {
        "reading_id": reading.reading_id if reading else None,
        "recorded_at": reading.recorded_at if reading else None,
        "condition": _display(condition),
        "condition_source": condition_source,
        "node_condition": _display(node_condition),
        "api_condition": _display(api_condition),
        "matches": matches,
        "node": node_values,
        "api": {
            "temperature": api.get("temperature"),
            "humidity": api.get("humidity"),
            "pressure": api.get("pressure"),
            "cloud_cover": api.get("cloud_cover"),
            "precipitation": api.get("precipitation"),
            "weather_code": api.get("weather_code"),
            "is_day": api.get("is_day"),
            "wind_speed": api.get("wind_speed"),
        } if external else None,
        "differences": differences,
        "api_filled": api_filled,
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


def build_hourly_forecast(node: models.Node, hours: int, forecast_days: int) -> dict[str, Any]:
    """The next `hours` hours from Open-Meteo, ready for the client to display."""
    forecast: dict[str, Any] = {"node_id": node.node_id, "hours": hours, "count": 0, "items": []}
    if node.latitude is None or node.longitude is None:
        return forecast
    data = fetch_forecast(float(node.latitude), float(node.longitude), forecast_days)
    current_hour = datetime.now(timezone.utc).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    upcoming = [sample for sample in data["hourly"] if sample["observed_at"] >= current_hour][:hours]
    items = [
        {
            "time": sample["observed_at"],
            "condition": _forecast_condition(sample["weather_code"], sample["cloud_cover"]),
            "weather_code": sample["weather_code"],
            "temperature": sample["temperature"],
            "humidity": sample["humidity"],
            "pressure": sample["pressure"],
            "precipitation": sample["precipitation"],
            "cloud_cover": sample["cloud_cover"],
            "wind_speed": sample["wind_speed"],
            "is_day": sample["is_day"],
        }
        for sample in upcoming
    ]
    forecast["count"] = len(items)
    forecast["items"] = items
    return forecast


def build_daily_forecast(node: models.Node, days: int, forecast_days: int) -> dict[str, Any]:
    """The next `days` days from Open-Meteo, ready for the client to display."""
    forecast: dict[str, Any] = {"node_id": node.node_id, "days": days, "count": 0, "items": []}
    if node.latitude is None or node.longitude is None:
        return forecast
    data = fetch_forecast(float(node.latitude), float(node.longitude), forecast_days)
    today = datetime.now(timezone.utc).date()
    upcoming = [day for day in data["daily"] if day["date"] >= today][:days]
    items = [
        {
            "date": day["date"],
            "condition": _forecast_condition(day["weather_code"]),
            "weather_code": day["weather_code"],
            "temperature_max": day["temperature_max"],
            "temperature_min": day["temperature_min"],
            "precipitation": day["precipitation"],
            "wind_speed": day["wind_speed"],
        }
        for day in upcoming
    ]
    forecast["count"] = len(items)
    forecast["items"] = items
    return forecast
