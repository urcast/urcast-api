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
from node_watchdog import reconcile_node_statuses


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


def setup_owner_and_node(client) -> tuple[dict, int]:
    client.post(
        "/api/user",
        json={"username": "pijus", "email": "pijus@example.com", "password": "S3curePass!"},
    )
    token = client.post(
        "/api/auth/login",
        json={"email": "pijus@example.com", "password": "S3curePass!"},
    ).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    client.post("/api/user/fcm-token", json={"fcm_token": "device-token"}, headers=headers)
    node_id = client.post(
        "/api/node", json={"node_name": "Pi 5"}, headers=headers
    ).json()["node_id"]
    return headers, node_id


def test_reading_via_node_endpoint_comes_online(ctx, sent):
    client, db = ctx
    headers, node_id = setup_owner_and_node(client)

    client.post(f"/api/node/{node_id}/reading", json={"temperature": 20}, headers=headers)
    reconcile_node_statuses(db)

    assert db.get(models.Node, node_id).status == "active"
    assert [c["title"] for c in sent] == ["Station Back Online"]


def test_reading_via_public_endpoint_comes_online(ctx, sent):
    # POST /api/reading does not touch the node row; the watchdog must still
    # notice the reading and bring the node online.
    client, db = ctx
    _, node_id = setup_owner_and_node(client)

    response = client.post("/api/reading", json={"node_id": node_id, "temperature": 20})
    assert response.status_code == 201
    reconcile_node_statuses(db)

    assert db.get(models.Node, node_id).status == "active"
    assert "Station Back Online" in [c["title"] for c in sent]
