import os
from decimal import Decimal

os.environ["DATABASE_URL"] = "sqlite://"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import models
import main
from database import Base
from weather_conditions import resolve_conditions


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


def test_node_reading_is_primary_source():
    reading = make_reading(temperature=Decimal("21.5"))
    external = {"temperature": 22.0, "humidity": 50.0, "pressure": 1015.0}
    result = resolve_conditions(make_node(), reading, external)

    assert result["resolved"]["temperature"]["value"] == Decimal("21.5")
    assert result["resolved"]["temperature"]["source"] == "node"
    assert result["resolved"]["temperature"]["agrees"] is True


def test_api_fills_missing_node_values():
    reading = make_reading(humidity=None)
    external = {"temperature": 21.5, "humidity": 48.0, "pressure": 1013.2}
    result = resolve_conditions(make_node(), reading, external)

    assert result["resolved"]["humidity"]["value"] == 48.0
    assert result["resolved"]["humidity"]["source"] == "api"
    assert result["resolved"]["humidity"]["agrees"] is None


def test_disagreement_with_api_is_flagged():
    reading = make_reading(temperature=Decimal("5.0"))
    external = {"temperature": 20.0}
    result = resolve_conditions(make_node(), reading, external)

    assert result["resolved"]["temperature"]["agrees"] is False
    assert any("temperature disagrees" in note for note in result["notes"])


def test_precipitation_taken_from_api():
    reading = make_reading()
    external = {"weather_code": 61, "cloud_cover": 100, "temperature": 21.5}
    result = resolve_conditions(make_node(), reading, external)

    assert result["condition"] == "rain"
    assert result["condition_source"] == "api"


def test_cloud_condition_uses_node_light_over_api():
    reading = make_reading(light_level=Decimal("400"))
    external = {"is_day": True, "cloud_cover": 0, "weather_code": 0}
    result = resolve_conditions(make_node(), reading, external)

    assert result["condition"] == "overcast"
    assert result["condition_source"] == "node"
    assert any("API cloud cover suggests" in note for note in result["notes"])


def test_without_api_uses_node_only():
    reading = make_reading()
    result = resolve_conditions(make_node(), reading, None)

    assert result["external"] is None
    assert result["resolved"]["temperature"]["source"] == "node"
    assert any("API unavailable" in note for note in result["notes"])


def test_conditions_endpoint_merges_api(client, monkeypatch):
    fake = {
        "temperature": 21.6,
        "humidity": 49.0,
        "pressure": 1013.5,
        "cloud_cover": 95,
        "precipitation": 0.0,
        "weather_code": 3,
        "is_day": False,
        "wind_speed": 4.2,
        "observed_at": "2026-12-02T03:00",
    }
    monkeypatch.setattr(main, "fetch_external_weather", lambda lat, lon: fake)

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
    assert body["condition"] == "overcast"
    assert body["resolved"]["temperature"]["source"] == "node"
    assert body["resolved"]["temperature"]["agrees"] is True
    assert body["external"]["weather_code"] == 3
    assert float(body["node_reading"]["temperature"]) == 21.5


def test_conditions_endpoint_without_api(client, monkeypatch):
    monkeypatch.setattr(main, "fetch_external_weather", lambda lat, lon: None)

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
    assert body["external"] is None
    assert body["resolved"]["temperature"]["source"] == "node"


def test_conditions_endpoint_node_not_found(client):
    response = client.get("/api/node/999/conditions")
    assert response.status_code == 404
