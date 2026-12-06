import os
from datetime import datetime, timedelta

os.environ["DATABASE_URL"] = "sqlite://"

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
import models
import notifications
from node_watchdog import reconcile_node_statuses


engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(name="db")
def db_fixture():
    Base.metadata.create_all(bind=engine)
    session = TestingSessionLocal()
    yield session
    session.close()
    Base.metadata.drop_all(bind=engine)


@pytest.fixture(name="sent")
def sent_fixture(monkeypatch):
    calls = []
    monkeypatch.setattr(
        notifications, "send_push_notification", lambda **kw: calls.append(kw) or True
    )
    return calls


def make_node(db, status) -> models.Node:
    user = models.User(username="owner", email="owner@example.com", password_hash="x", fcm_token="tok")
    db.add(user)
    db.commit()
    db.refresh(user)
    node = models.Node(user_id=user.user_id, node_name="Pi", status=status)
    db.add(node)
    db.commit()
    db.refresh(node)
    return node


def add_reading(db, node, age_seconds, now):
    db.add(
        models.WeatherReading(
            node_id=node.node_id, temperature=20, recorded_at=now - timedelta(seconds=age_seconds)
        )
    )
    db.commit()


def test_active_node_with_stale_reading_goes_offline(db, sent):
    node = make_node(db, "active")
    now = datetime(2026, 12, 6, 12, 0, 0)
    add_reading(db, node, age_seconds=301, now=now)

    assert reconcile_node_statuses(db, timeout_seconds=300, now=now) == 1
    db.refresh(node)
    assert node.status == "offline"
    assert [c["title"] for c in sent] == ["Station Offline"]


def test_active_node_with_fresh_reading_stays_active(db, sent):
    node = make_node(db, "active")
    now = datetime(2026, 12, 6, 12, 0, 0)
    add_reading(db, node, age_seconds=10, now=now)

    assert reconcile_node_statuses(db, timeout_seconds=300, now=now) == 0
    db.refresh(node)
    assert node.status == "active"
    assert sent == []


def test_offline_node_with_fresh_reading_comes_online(db, sent):
    node = make_node(db, "offline")
    now = datetime(2026, 12, 6, 12, 0, 0)
    add_reading(db, node, age_seconds=10, now=now)

    assert reconcile_node_statuses(db, timeout_seconds=300, now=now) == 1
    db.refresh(node)
    assert node.status == "active"
    assert [c["title"] for c in sent] == ["Station Back Online"]


def test_first_reading_brings_inactive_node_online(db, sent):
    node = make_node(db, "inactive")
    now = datetime(2026, 12, 6, 12, 0, 0)
    add_reading(db, node, age_seconds=10, now=now)

    reconcile_node_statuses(db, timeout_seconds=300, now=now)
    db.refresh(node)
    assert node.status == "active"
    assert [c["title"] for c in sent] == ["Station Back Online"]


def test_node_without_readings_is_left_alone(db, sent):
    node = make_node(db, "inactive")
    now = datetime(2026, 12, 6, 12, 0, 0)

    assert reconcile_node_statuses(db, timeout_seconds=300, now=now) == 0
    db.refresh(node)
    assert node.status == "inactive"
    assert sent == []
