import os
from datetime import datetime, timedelta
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

def test_node_reading_is_primary_source():
    reading = make_reading(temperature=Decimal("21.5"))
    external = make_sample(datetime(2026, 12, 2, 3, 0), temperature=22.0, humidity=50.0, pressure=1015.0)
    result = resolve_conditions(make_node(), reading, external)

    assert result["resolved"]["temperature"]["value"] == Decimal("21.5")
    assert result["resolved"]["temperature"]["source"] == "node"
    assert result["resolved"]["temperature"]["agrees"] is True


def test_api_fills_missing_node_values():
    reading = make_reading(humidity=None)
    external = make_sample(datetime(2026, 12, 2, 3, 0), humidity=48.0)
    result = resolve_conditions(make_node(), reading, external)

    assert result["resolved"]["humidity"]["value"] == 48.0
    assert result["resolved"]["humidity"]["source"] == "api"
    assert result["resolved"]["humidity"]["agrees"] is None


def test_disagreement_with_api_is_flagged():
    reading = make_reading(temperature=Decimal("5.0"))
    external = make_sample(datetime(2026, 12, 2, 3, 0), temperature=20.0)
    result = resolve_conditions(make_node(), reading, external)

    assert result["resolved"]["temperature"]["agrees"] is False
    assert any("temperature disagrees" in note for note in result["notes"])


def test_precipitation_taken_from_api():
    reading = make_reading()
    external = make_sample(datetime(2026, 12, 2, 3, 0), weather_code=61, cloud_cover=100)
    result = resolve_conditions(make_node(), reading, external)

    assert result["condition"] == "rain"
    assert result["condition_source"] == "api"
    assert result["api_condition"] == "rain"
    assert result["conditions_match"] is None


def test_node_condition_prefers_node_light():
    reading = make_reading(light_level=Decimal("800"))
    external = make_sample(datetime(2026, 12, 2, 12, 0), is_day=True, cloud_cover=0, weather_code=0)
    result = resolve_conditions(make_node(), reading, external)

    assert result["node_condition"] == "overcast"
    assert result["api_condition"] == "clear"
    assert result["condition"] == "overcast"
    assert result["condition_source"] == "node"


def test_condition_mismatch_is_flagged():
    reading = make_reading(light_level=Decimal("30000"))
    external = make_sample(datetime(2026, 12, 2, 12, 0), is_day=True, weather_code=3, cloud_cover=100)
    result = resolve_conditions(make_node(), reading, external)

    assert result["node_condition"] == "clear"
    assert result["api_condition"] == "overcast"
    assert result["conditions_match"] is False
    assert result["data_matches"] is False
    assert any("node reads clear but the API reports overcast" in note for note in result["notes"])


def test_data_matches_true_when_sources_agree():
    reading = make_reading(light_level=Decimal("30000"), temperature=Decimal("21.5"))
    external = make_sample(datetime(2026, 12, 2, 12, 0), is_day=True, weather_code=0, cloud_cover=5, temperature=21.6)
    result = resolve_conditions(make_node(), reading, external)

    assert result["conditions_match"] is True
    assert result["data_matches"] is True


def test_night_condition_falls_back_to_api():
    reading = make_reading(light_level=Decimal("0"))
    external = make_sample(datetime(2026, 12, 2, 3, 0), is_day=False, weather_code=3, cloud_cover=100)
    result = resolve_conditions(make_node(), reading, external)

    assert result["node_condition"] is None
    assert result["condition"] == "overcast"
    assert result["conditions_match"] is None


def test_without_api_uses_node_only():
    reading = make_reading()
    result = resolve_conditions(make_node(), reading, None)

    assert result["external"] is None
    assert result["resolved"]["temperature"]["source"] == "node"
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
        make_sample(base + timedelta(hours=1), weather_code=0, cloud_cover=5, is_day=True, temperature=20.1),
    ]
    monkeypatch.setattr(weather_conditions, "fetch_weather_series", lambda lat, lon, past_days: series)

    result = build_conditions(node, [clear, rainy], 24)

    assert result["count"] == 2
    assert result["readings"][0]["condition"] == "clear"
    assert result["readings"][0]["external"]["observed_at"] == base + timedelta(hours=1)
    assert result["readings"][1]["condition"] == "rain"
    assert result["readings"][1]["external"]["observed_at"] == base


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
    assert body["history_hours"] == 24
    assert body["count"] == 1
    item = body["readings"][0]
    assert item["condition"] == "overcast"
    assert item["condition_source"] == "node"
    assert item["node_condition"] == "overcast"
    assert item["api_condition"] == "overcast"
    assert item["conditions_match"] is True
    assert item["data_matches"] is True
    assert item["resolved"]["temperature"]["source"] == "node"
    assert item["resolved"]["temperature"]["agrees"] is True
    assert item["external"]["weather_code"] == 3
    assert float(item["node_reading"]["temperature"]) == 21.5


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
    assert body["readings"][0]["external"] is None
    assert body["readings"][0]["resolved"]["temperature"]["source"] == "node"


def test_conditions_endpoint_node_not_found(client):
    response = client.get("/api/node/999/conditions")
    assert response.status_code == 404
