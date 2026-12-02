"""Seed demo nodes and readings so the weather conditions endpoint can be tested.

Creates a demo contributor, two nodes in Dundalk and 25 hourly readings covering
the last 24 hours (aligned to the hour so they match the Open-Meteo samples). The
readings are generated from the live Open-Meteo series for Dundalk so the node and
API data are coherent; one reading is deliberately skewed so the mismatch warning
can be demonstrated. If the API is unreachable the readings fall back to a simple
diurnal curve.

Run it against the running stack:

    docker compose exec -T api uv run --no-sync python - < seed_demo.py

Or locally, with the database reachable:

    uv run python seed_demo.py

It is safe to run more than once; the demo nodes' readings are replaced each run.
"""

import math
import random
from datetime import datetime, timedelta, timezone

import models
from auth import hash_password
from database import SessionLocal
from weather_conditions import fetch_weather_series

DEMO_USERNAME = "dundalk-demo"
DEMO_EMAIL = "dundalk@urcast.local"
DEMO_PASSWORD = "Dundalk123!"

DUNDALK_NODES = [
    {"node_name": "Dundalk Town Centre", "latitude": 53.9980, "longitude": -6.4053, "location_name": "Dundalk, Co. Louth"},
    {"node_name": "Dundalk Marshes", "latitude": 53.9995, "longitude": -6.4130, "location_name": "The Marshes, Dundalk"},
]

HISTORY_HOURS = 24

# node light level (lux) that matches each API cloud band, so the derived node
# condition lines up with the API category when the sky is what drives it
LIGHT_BY_CLOUD = [(12, 30000.0), (38, 25000.0), (63, 9000.0)]
LIGHT_OVERCAST = 1200.0


def get_or_create_demo_user(db) -> models.User:
    user = db.query(models.User).filter(models.User.email == DEMO_EMAIL).first()
    if user:
        return user
    user = models.User(
        username=DEMO_USERNAME,
        email=DEMO_EMAIL,
        password_hash=hash_password(DEMO_PASSWORD),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _light_for(cloud_cover, is_day) -> float:
    if not is_day:
        return 0.0
    for ceiling, lux in LIGHT_BY_CLOUD:
        if cloud_cover < ceiling:
            return lux
    return LIGHT_OVERCAST


def build_readings(node_id: int, now: datetime, series: list[dict]) -> list[models.WeatherReading]:
    sample_by_hour = {sample["observed_at"]: sample for sample in series}
    readings = []
    for hour in range(-HISTORY_HOURS, 1):
        recorded_at = now + timedelta(hours=hour)
        hour_of_day = recorded_at.hour
        daylight = max(0.0, math.sin((hour_of_day - 6) / 12 * math.pi))
        sample = sample_by_hour.get(recorded_at)
        if sample and sample.get("temperature") is not None:
            cloud = float(sample.get("cloud_cover") or 0)
            temperature = round(float(sample["temperature"]) + random.uniform(-0.4, 0.4), 2)
            humidity = round(min(100.0, max(0.0, float(sample["humidity"]) + random.uniform(-0.4, 0.4))), 2)
            pressure = round(float(sample["pressure"]) + random.uniform(-0.4, 0.4), 2)
            light = round(_light_for(cloud, sample.get("is_day")), 2)
        else:
            diurnal = math.sin((hour_of_day - 9) / 24 * 2 * math.pi)
            noise = random.uniform(-0.6, 0.6)
            temperature = round(7 + 3 * diurnal + noise, 2)
            humidity = round(min(100.0, max(30.0, 78 - 15 * diurnal + noise)), 2)
            pressure = round(1016 + 3 * math.sin(hour / 6) + noise, 2)
            light = round(max(0.0, 32000 * daylight), 2)
        readings.append(
            models.WeatherReading(
                node_id=node_id,
                temperature=temperature,
                humidity=humidity,
                pressure=pressure,
                light_level=light,
                recorded_at=recorded_at,
            )
        )

    # skew one reading so the client's "sensor vs API" warning is visible
    if len(readings) > 1:
        skewed = readings[len(readings) // 2]
        skewed.temperature = round(float(skewed.temperature) + 12, 2)
        skewed.light_level = round(float(skewed.light_level) / 10, 2)
    return readings


def seed() -> None:
    random.seed(42)
    now = datetime.now(timezone.utc).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    series = fetch_weather_series(DUNDALK_NODES[0]["latitude"], DUNDALK_NODES[0]["longitude"], 1)
    print(f"fetched {len(series)} Open-Meteo samples for Dundalk")
    db = SessionLocal()
    try:
        user = get_or_create_demo_user(db)
        for spec in DUNDALK_NODES:
            node = (
                db.query(models.Node)
                .filter(models.Node.user_id == user.user_id, models.Node.node_name == spec["node_name"])
                .first()
            )
            if node is None:
                node = models.Node(user_id=user.user_id, **spec)
                db.add(node)
                db.commit()
                db.refresh(node)
            else:
                node.latitude = spec["latitude"]
                node.longitude = spec["longitude"]
                node.location_name = spec["location_name"]
            node.status = "active"
            node.last_seen = now
            db.query(models.WeatherReading).filter(models.WeatherReading.node_id == node.node_id).delete()
            readings = build_readings(node.node_id, now, series)
            db.add_all(readings)
            db.commit()
            print(f"seeded node {node.node_id} ({node.node_name}) with {len(readings)} readings")
        print(f"demo login: {DEMO_EMAIL} / {DEMO_PASSWORD}")
    finally:
        db.close()


if __name__ == "__main__":
    seed()
