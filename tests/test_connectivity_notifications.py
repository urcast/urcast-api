import os

os.environ["DATABASE_URL"] = "sqlite://"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
import main
import models
import notifications


engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(name="ctx")
def ctx_fixture():
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    def override_get_db():
        yield db

    main.app.dependency_overrides[main.get_db] = override_get_db
    yield TestClient(main.app), db
    main.app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)


@pytest.fixture(name="sent")
def sent_fixture(monkeypatch):
    calls = []
    monkeypatch.setattr(
        notifications, "send_push_notification", lambda **kw: calls.append(kw) or True
    )
    return calls


def setup_owner_and_node(client, fcm_token="device-token") -> tuple[dict, int]:
    client.post(
        "/api/user",
        json={"username": "pijus", "email": "pijus@example.com", "password": "S3curePass!"},
    )
    token = client.post(
        "/api/auth/login",
        json={"email": "pijus@example.com", "password": "S3curePass!"},
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    client.post("/api/user/fcm-token", json={"fcm_token": fcm_token}, headers=headers)
    node_id = client.post(
        "/api/node", json={"node_name": "Pi 5"}, headers=headers
    ).json()["node_id"]
    return headers, node_id


def force_offline(db, node_id):
    node = db.get(models.Node, node_id)
    node.status = "offline"
    db.commit()


def test_reading_brings_offline_node_online(ctx, sent):
    client, db = ctx
    headers, node_id = setup_owner_and_node(client)
    force_offline(db, node_id)

    response = client.post(
        f"/api/node/{node_id}/reading", json={"temperature": 20}, headers=headers
    )
    assert response.status_code == 201
    assert [c["title"] for c in sent] == ["Station Back Online"]
    assert sent[0]["fcm_token"] == "device-token"


def test_diagnostic_brings_offline_node_online(ctx, sent):
    client, db = ctx
    headers, node_id = setup_owner_and_node(client)
    force_offline(db, node_id)

    response = client.post(
        f"/api/node/{node_id}/diagnostic",
        json={"dht22_status": True},
        headers=headers,
    )
    assert response.status_code == 201
    assert "Station Back Online" in [c["title"] for c in sent]


def test_heartbeat_brings_offline_node_online(ctx, sent):
    client, db = ctx
    headers, node_id = setup_owner_and_node(client)
    force_offline(db, node_id)

    response = client.post(f"/api/node/{node_id}/heartbeat", headers=headers)
    assert response.status_code == 200
    assert "Station Back Online" in [c["title"] for c in sent]


def test_first_reading_does_not_notify_online(ctx, sent):
    client, db = ctx
    headers, node_id = setup_owner_and_node(client)

    client.post(f"/api/node/{node_id}/reading", json={"temperature": 20}, headers=headers)
    assert sent == []
