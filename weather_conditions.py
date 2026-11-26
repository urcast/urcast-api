"""Resolve the actual weather conditions for a node.

The node's own sensors are the primary source. The Open-Meteo API is used to
verify those readings and to fill in the values a node cannot measure
(precipitation, cloud cover, day/night). If the API is unreachable the
node-only result is still returned, so a node never depends on the API.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

import httpx

import models

OPEN_METEO_URL = os.getenv("WEATHER_API_URL", "https://api.open-meteo.com/v1/forecast")
WEATHER_API_TIMEOUT = float(os.getenv("WEATHER_API_TIMEOUT", "5"))
WEATHER_API_CACHE_TTL = int(os.getenv("WEATHER_API_CACHE_TTL", "600"))

CURRENT_FIELDS = (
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

_cache: dict[tuple[float, float], tuple[float, dict[str, Any]]] = {}
_cache_lock = threading.Lock()


def fetch_external_weather(latitude: float, longitude: float) -> dict[str, Any] | None:
    """Return the current Open-Meteo conditions for a coordinate, or None.

    Responses are cached for WEATHER_API_CACHE_TTL seconds so a busy node does
    not hammer the API. Any network or parsing error degrades to None and the
    caller falls back to node-only data.
    """
    key = (round(latitude, 3), round(longitude, 3))
    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(key)
        if cached and cached[0] > now:
            return cached[1]

    try:
        response = httpx.get(
            OPEN_METEO_URL,
            params={
                "latitude": latitude,
                "longitude": longitude,
                "current": ",".join(CURRENT_FIELDS),
                "timezone": "UTC",
            },
            timeout=WEATHER_API_TIMEOUT,
        )
        response.raise_for_status()
        current = response.json().get("current") or {}
    except (httpx.HTTPError, ValueError) as error:
        print(f"could not fetch external weather for ({latitude}, {longitude}): {error}")
        return None

    weather = {
        "temperature": current.get("temperature_2m"),
        "humidity": current.get("relative_humidity_2m"),
        "pressure": current.get("surface_pressure"),
        "cloud_cover": current.get("cloud_cover"),
        "precipitation": current.get("precipitation"),
        "weather_code": current.get("weather_code"),
        "is_day": None if current.get("is_day") is None else bool(current["is_day"]),
        "wind_speed": current.get("wind_speed_10m"),
        "observed_at": current.get("time"),
    }
    with _cache_lock:
        _cache[key] = (now + WEATHER_API_CACHE_TTL, weather)
    return weather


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
    """Reconcile a node reading with external API data into a condition result."""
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
        notes.append("external weather API unavailable, using node data only")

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
