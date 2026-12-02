import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

os.environ["DATABASE_URL"] = "sqlite://"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import models
import main
import weather_conditions
from database import Base
from weather_conditions import build_conditions, resolve_conditions, sample_at


engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(name="client")
def client_fixture():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    def override_get_db():
        try:
            yield db
        finally:
            db.close()

    main.app.dependency_overrides[main.get_db] = override_get_db
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)


def register_and_login(client: TestClient) -> str:
    client.post(
        "/api/user",
        json={"username": "pijus", "email": "pijus@example.com", "password": "S3curePass!"},
    )
    response = client.post(
        "/api/auth/login",
        json={"email": "pijus@example.com", "password": "S3curePass!"},
    )
    return response.json()["access_token"]


def make_reading(**overrides):
    values = {
        "temperature": Decimal("21.5"),
        "humidity": Decimal("48.0"),
        "pressure": Decimal("1013.2"),
        "light_level": Decimal("540.0"),
    }
    values.update(overrides)
    return models.WeatherReading(node_id=1, **values)


def make_node():
    return models.Node(node_id=1, user_id=1, node_name="Pi 5")


def make_sample(observed_at, **overrides):
    values = {
        "observed_at": observed_at,
        "temperature": 21.6,
        "humidity": 49.0,
        "pressure": 1013.5,
        "cloud_cover": 95,
        "precipitation": 0.0,
        "weather_code": 3,
        "is_day": False,
        "wind_speed": 4.2,
    }
    values.update(overrides)
    return values


# ---------- reconciliation ----------

def test_node_values_are_primary():
    result = resolve_conditions(make_node(), make_reading(), make_sample(datetime(2026, 12, 2, 3, 0)))

    assert result["node"]["temperature"] == Decimal("21.5")
    assert result["api"]["temperature"] == 21.6
    assert result["differences"] == []
    assert result["matches"] is True


def test_api_fills_missing_node_values():
    reading = make_reading(humidity=None)
    result = resolve_conditions(make_node(), reading, make_sample(datetime(2026, 12, 2, 3, 0)))

    assert result["node"]["humidity"] is None
    assert result["api"]["humidity"] == 49.0
    assert result["api_filled"] == ["humidity"]


def test_difference_is_flagged():
    reading = make_reading(temperature=Decimal("5.0"))
    result = resolve_conditions(make_node(), reading, make_sample(datetime(2026, 12, 2, 3, 0), temperature=20.0))

    assert result["differences"] == ["temperature"]
    assert result["matches"] is False
    assert any("disagree on temperature" in note for note in result["notes"])


def test_precipitation_taken_from_api():
    external = make_sample(datetime(2026, 12, 2, 3, 0), weather_code=61, cloud_cover=100)
    result = resolve_conditions(make_node(), make_reading(), external)

    assert result["node_condition"] == "cloudy"
    assert result["api_condition"] == "rainy"
    assert result["condition"] == "rainy"
    assert result["condition_source"] == "api"


def test_node_condition_comes_from_light():
    reading = make_reading(light_level=Decimal("800"))
    external = make_sample(datetime(2026, 12, 2, 12, 0), is_day=True, weather_code=0, cloud_cover=0)
    result = resolve_conditions(make_node(), reading, external)

    assert result["node_condition"] == "cloudy"
    assert result["api_condition"] == "sunny"
    assert result["condition"] == "cloudy"
    assert result["condition_source"] == "node"
    assert result["matches"] is False
    assert any("node reads cloudy but the API reports sunny" in note for note in result["notes"])


def test_condition_mismatch_sets_matches_false():
    reading = make_reading(light_level=Decimal("30000"))
    external = make_sample(datetime(2026, 12, 2, 12, 0), is_day=True, weather_code=3, cloud_cover=100)
    result = resolve_conditions(make_node(), reading, external)

    assert result["node_condition"] == "sunny"
    assert result["api_condition"] == "cloudy"
    assert result["matches"] is False


def test_night_condition_uses_humidity():
    reading = make_reading(light_level=Decimal("0"), humidity=Decimal("90.0"))
    external = make_sample(datetime(2026, 12, 2, 3, 0), is_day=False, weather_code=3, cloud_cover=100, humidity=90.0)
    result = resolve_conditions(make_node(), reading, external)

    assert result["node_condition"] == "cloudy"
    assert result["condition"] == "cloudy"
    assert result["condition_source"] == "node"
    assert result["matches"] is True


def test_node_condition_clear_on_dry_night():
    reading = make_reading(light_level=Decimal("0"), humidity=Decimal("60.0"))
    external = make_sample(datetime(2026, 12, 2, 3, 0), is_day=False, weather_code=0, cloud_cover=0)
    result = resolve_conditions(make_node(), reading, external)

    assert result["node_condition"] == "sunny"
    assert result["matches"] is True


def test_fog_detected_from_dew_point():
    reading = make_reading(light_level=Decimal("0"), temperature=Decimal("10.0"), humidity=Decimal("95.0"))
    external = make_sample(datetime(2026, 12, 2, 3, 0), is_day=False, weather_code=45, cloud_cover=100, temperature=10.0, humidity=95.0)
    result = resolve_conditions(make_node(), reading, external)

    assert result["node_condition"] == "foggy"
    assert result["api_condition"] == "foggy"
    assert result["matches"] is True


def test_without_api_uses_node_only():
    result = resolve_conditions(make_node(), make_reading(), None)

    assert result["api"] is None
    assert result["matches"] is None
    assert result["node"]["temperature"] == Decimal("21.5")
    assert any("no external weather sample" in note for note in result["notes"])


# ---------- time matching ----------

def test_sample_at_picks_nearest_hour():
    series = [make_sample(datetime(2026, 12, 2, 3, 0))]
    assert sample_at(series, datetime(2026, 12, 2, 3, 20)) is series[0]
    assert sample_at(series, datetime(2026, 12, 2, 9, 0)) is None
    assert sample_at([], datetime(2026, 12, 2, 3, 0)) is None


def test_build_conditions_matches_each_reading_to_its_hour(monkeypatch):
    node = models.Node(node_id=1, user_id=1, node_name="Pi 5", latitude=53.35, longitude=-6.26)
    base = datetime(2026, 12, 2, 3, 0)
    rainy = models.WeatherReading(
        node_id=1, temperature=Decimal("5.0"), humidity=Decimal("90.0"),
        pressure=Decimal("1010.0"), light_level=Decimal("100.0"), recorded_at=base,
    )
    clear = models.WeatherReading(
        node_id=1, temperature=Decimal("20.0"), humidity=Decimal("40.0"),
        pressure=Decimal("1015.0"), light_level=Decimal("50000.0"), recorded_at=base + timedelta(hours=1),
    )
    series = [
        make_sample(base, weather_code=61, precipitation=0.5, cloud_cover=100),
        make_sample(base + timedelta(hours=1), weather_code=0, cloud_cover=5, is_day=True),
    ]
    monkeypatch.setattr(weather_conditions, "fetch_weather_series", lambda lat, lon, past_days: series)

    result = build_conditions(node, [clear, rainy], 24)

    assert result["count"] == 2
    assert result["readings"][0]["recorded_at"] == base + timedelta(hours=1)
    assert result["readings"][0]["condition"] == "sunny"
    assert result["readings"][0]["api"]["weather_code"] == 0
    assert result["readings"][1]["recorded_at"] == base
    assert result["readings"][1]["condition"] == "rainy"


def test_fetch_weather_series_parses_hourly(monkeypatch):
    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "hourly": {
                    "time": ["2026-12-02T03:00", "2026-12-02T04:00"],
                    "temperature_2m": [5.0, 5.5],
                    "relative_humidity_2m": [90, 88],
                    "surface_pressure": [1010.0, 1010.5],
                    "cloud_cover": [100, 90],
                    "precipitation": [0.5, 0.0],
                    "weather_code": [61, 3],
                    "is_day": [0, 0],
                    "wind_speed_10m": [3.0, 3.5],
                }
            }

    monkeypatch.setattr(weather_conditions.httpx, "get", lambda *a, **k: FakeResponse())
    weather_conditions._series_cache.clear()

    series = weather_conditions.fetch_weather_series(53.35, -6.26, 1)

    assert len(series) == 2
    assert series[0]["observed_at"] == datetime(2026, 12, 2, 3, 0)
    assert series[0]["temperature"] == 5.0
    assert series[0]["is_day"] is False
    assert series[1]["weather_code"] == 3


# ---------- endpoint ----------

def test_conditions_endpoint_returns_history(client, monkeypatch):
    monkeypatch.setattr(
        weather_conditions, "fetch_weather_series",
        lambda lat, lon, past_days: [
            make_sample(datetime.now().replace(minute=0, second=0, microsecond=0), weather_code=3, cloud_cover=95)
        ],
    )

    token = register_and_login(client)
    node_id = client.post(
        "/api/node",
        json={"node_name": "Pi 5", "latitude": 53.35, "longitude": -6.26},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["node_id"]
    client.post(
        f"/api/node/{node_id}/reading",
        json={"temperature": 21.5, "humidity": 48.0, "pressure": 1013.2, "light_level": 540.0},
        headers={"Authorization": f"Bearer {token}"},
    )

    response = client.get(f"/api/node/{node_id}/conditions")
    assert response.status_code == 200
    body = response.json()
    assert body["node_id"] == node_id
    assert body["count"] == 1
    item = body["readings"][0]
    assert item["condition"] == "cloudy"
    assert item["condition_source"] == "node"
    assert item["node_condition"] == "cloudy"
    assert item["api_condition"] == "cloudy"
    assert item["matches"] is True
    assert float(item["node"]["temperature"]) == 21.5
    assert item["api"]["weather_code"] == 3
    assert item["reading_id"] is not None
    assert item["recorded_at"] is not None


def test_conditions_endpoint_without_coordinates(client, monkeypatch):
    def fail(lat, lon, past_days):
        raise AssertionError("the API must not be called when the node has no coordinates")

    monkeypatch.setattr(weather_conditions, "fetch_weather_series", fail)

    token = register_and_login(client)
    node_id = client.post(
        "/api/node",
        json={"node_name": "Pi 5"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["node_id"]
    client.post(
        f"/api/node/{node_id}/reading",
        json={"temperature": 21.5, "humidity": 48.0},
        headers={"Authorization": f"Bearer {token}"},
    )

    body = client.get(f"/api/node/{node_id}/conditions").json()
    assert body["count"] == 1
    assert body["readings"][0]["api"] is None
    assert body["readings"][0]["matches"] is None
    assert body["readings"][0]["node"]["temperature"] == "21.50"


def test_conditions_endpoint_node_not_found(client):
    response = client.get("/api/node/999/conditions")
    assert response.status_code == 404


# ---------- forecast ----------

def test_fetch_forecast_parses_hourly_and_daily(monkeypatch):
    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "hourly": {
                    "time": ["2026-12-02T03:00", "2026-12-02T04:00"],
                    "temperature_2m": [5.0, 5.5],
                    "relative_humidity_2m": [90, 88],
                    "surface_pressure": [1010.0, 1010.5],
                    "cloud_cover": [100, 90],
                    "precipitation": [0.5, 0.0],
                    "weather_code": [61, 3],
                    "is_day": [0, 0],
                    "wind_speed_10m": [3.0, 3.5],
                },
                "daily": {
                    "time": ["2026-12-02", "2026-12-03"],
                    "weather_code": [61, 0],
                    "temperature_2m_max": [8.0, 9.0],
                    "temperature_2m_min": [2.0, 3.0],
                    "precipitation_sum": [4.0, 0.0],
                    "wind_speed_10m_max": [20.0, 12.0],
                },
            }

    monkeypatch.setattr(weather_conditions.httpx, "get", lambda *a, **k: FakeResponse())
    weather_conditions._forecast_cache.clear()

    data = weather_conditions.fetch_forecast(53.35, -6.26, 7)

    assert len(data["hourly"]) == 2
    assert data["hourly"][0]["observed_at"] == datetime(2026, 12, 2, 3, 0)
    assert data["hourly"][0]["weather_code"] == 61
    assert data["hourly"][1]["temperature"] == 5.5
    assert len(data["daily"]) == 2
    assert data["daily"][0]["date"].isoformat() == "2026-12-02"
    assert data["daily"][0]["temperature_max"] == 8.0
    assert data["daily"][0]["temperature_min"] == 2.0
    assert data["daily"][1]["wind_speed"] == 12.0


def test_build_hourly_forecast_returns_next_hours(monkeypatch):
    node = models.Node(node_id=1, user_id=1, node_name="Pi 5", latitude=53.35, longitude=-6.26)
    base = datetime.now(timezone.utc).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    series = [
        make_sample(base + timedelta(hours=offset), weather_code=3, cloud_cover=95)
        for offset in range(10)
    ]
    monkeypatch.setattr(weather_conditions, "fetch_forecast", lambda lat, lon, days: {"hourly": series, "daily": []})

    result = weather_conditions.build_hourly_forecast(node, 7, 7)

    assert result["node_id"] == 1
    assert result["hours"] == 7
    assert result["count"] == 7
    assert result["items"][0]["time"] == base
    assert result["items"][0]["condition"] == "cloudy"
    assert result["items"][0]["weather_code"] == 3
    assert result["items"][-1]["time"] == base + timedelta(hours=6)


def test_build_hourly_forecast_uses_cloud_when_code_missing(monkeypatch):
    node = models.Node(node_id=1, user_id=1, node_name="Pi 5", latitude=53.35, longitude=-6.26)
    base = datetime.now(timezone.utc).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    series = [make_sample(base, weather_code=None, cloud_cover=5)]
    monkeypatch.setattr(weather_conditions, "fetch_forecast", lambda lat, lon, days: {"hourly": series, "daily": []})

    result = weather_conditions.build_hourly_forecast(node, 7, 7)

    assert result["items"][0]["condition"] == "sunny"
    assert result["items"][0]["weather_code"] is None


def test_build_daily_forecast_returns_next_days(monkeypatch):
    node = models.Node(node_id=1, user_id=1, node_name="Pi 5", latitude=53.35, longitude=-6.26)
    today = datetime.now(timezone.utc).date()
    daily = [
        {
            "date": today + timedelta(days=offset),
            "weather_code": 61 if offset == 0 else 0,
            "temperature_max": 8.0,
            "temperature_min": 2.0,
            "precipitation": 4.0,
            "wind_speed": 20.0,
        }
        for offset in range(-1, 9)
    ]
    monkeypatch.setattr(weather_conditions, "fetch_forecast", lambda lat, lon, days: {"hourly": [], "daily": daily})

    result = weather_conditions.build_daily_forecast(node, 7, 7)

    assert result["days"] == 7
    assert result["count"] == 7
    # the past day is dropped and today is first
    assert result["items"][0]["date"] == today
    assert result["items"][0]["condition"] == "rainy"
    assert result["items"][0]["temperature_max"] == 8.0
    assert result["items"][1]["condition"] == "sunny"


def test_forecast_without_coordinates_returns_empty(monkeypatch):
    def fail(lat, lon, days):
        raise AssertionError("the API must not be called when the node has no coordinates")

    monkeypatch.setattr(weather_conditions, "fetch_forecast", fail)
    node = models.Node(node_id=1, user_id=1, node_name="Pi 5")

    hourly = weather_conditions.build_hourly_forecast(node, 7, 7)
    daily = weather_conditions.build_daily_forecast(node, 7, 7)

    assert hourly["count"] == 0 and hourly["items"] == []
    assert daily["count"] == 0 and daily["items"] == []


def test_hourly_forecast_endpoint(client, monkeypatch):
    base = datetime.now(timezone.utc).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    series = [make_sample(base + timedelta(hours=offset), weather_code=3, cloud_cover=95) for offset in range(10)]
    monkeypatch.setattr(weather_conditions, "fetch_forecast", lambda lat, lon, days: {"hourly": series, "daily": []})

    token = register_and_login(client)
    node_id = client.post(
        "/api/node",
        json={"node_name": "Pi 5", "latitude": 53.35, "longitude": -6.26},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["node_id"]

    response = client.get(f"/api/node/{node_id}/forecast/hourly")

    assert response.status_code == 200
    body = response.json()
    assert body["node_id"] == node_id
    assert body["hours"] == 7
    assert body["count"] == 7
    assert body["items"][0]["condition"] == "cloudy"
    assert float(body["items"][0]["temperature"]) == 21.6
    assert body["items"][0]["is_day"] is False


def test_daily_forecast_endpoint(client, monkeypatch):
    today = datetime.now(timezone.utc).date()
    daily = [
        {
            "date": today + timedelta(days=offset),
            "weather_code": 0,
            "temperature_max": 8.0,
            "temperature_min": 2.0,
            "precipitation": 0.0,
            "wind_speed": 12.0,
        }
        for offset in range(7)
    ]
    monkeypatch.setattr(weather_conditions, "fetch_forecast", lambda lat, lon, days: {"hourly": [], "daily": daily})

    token = register_and_login(client)
    node_id = client.post(
        "/api/node",
        json={"node_name": "Pi 5", "latitude": 53.35, "longitude": -6.26},
        headers={"Authorization": f"Bearer {token}"},
    ).json()["node_id"]

    response = client.get(f"/api/node/{node_id}/forecast/daily")

    assert response.status_code == 200
    body = response.json()
    assert body["days"] == 7
    assert body["count"] == 7
    assert body["items"][0]["date"] == today.isoformat()
    assert body["items"][0]["condition"] == "sunny"
    assert float(body["items"][0]["temperature_max"]) == 8.0


def test_forecast_endpoint_node_not_found(client):
    assert client.get("/api/node/999/forecast/hourly").status_code == 404
    assert client.get("/api/node/999/forecast/daily").status_code == 404
