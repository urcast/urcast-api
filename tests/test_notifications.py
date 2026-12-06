import os
from datetime import datetime, timedelta, timezone

os.environ["DATABASE_URL"] = "sqlite://"

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
import models
import notifications
from node_watchdog import mark_stale_nodes_offline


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

    def fake_send(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(notifications, "send_push_notification", fake_send)
    return calls


def make_owner(db, fcm_token):
    user = models.User(
        username="owner", email="owner@example.com", password_hash="x", fcm_token=fcm_token
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def make_node(db, owner, status, seconds_since_seen):
    last_seen = None
    if seconds_since_seen is not None:
        last_seen = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=seconds_since_seen
        )
    node = models.Node(
        user_id=owner.user_id, node_name="Pi", status=status, last_seen=last_seen
    )
    db.add(node)
    db.commit()
    db.refresh(node)
    return node


def test_notify_node_offline_uses_owner_token(db, sent):
    owner = make_owner(db, "device-token")
    node = make_node(db, owner, "active", 0)
    assert notifications.notify_node_offline(db, node) is True
    assert sent[0]["fcm_token"] == "device-token"
    assert sent[0]["key"] == "node_offline"
    assert sent[0]["title"] == "Station Offline"


def test_notify_node_online_uses_owner_token(db, sent):
    owner = make_owner(db, "device-token")
    node = make_node(db, owner, "offline", 0)
    assert notifications.notify_node_online(db, node) is True
    assert sent[0]["title"] == "Station Back Online"


def test_notify_skips_when_user_has_no_token(db, sent):
    owner = make_owner(db, None)
    node = make_node(db, owner, "active", 0)
    assert notifications.notify_node_offline(db, node) is False
    assert sent == []


def test_watchdog_sends_offline_notification_on_transition(db, sent):
    owner = make_owner(db, "device-token")
    node = make_node(db, owner, "active", 301)
    assert mark_stale_nodes_offline(db, timeout_seconds=300) == 1
    db.refresh(node)
    assert node.status == "offline"
    assert len(sent) == 1
    assert sent[0]["title"] == "Station Offline"
