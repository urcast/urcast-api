import os
from datetime import datetime, timedelta, timezone

os.environ["DATABASE_URL"] = "sqlite://"

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base
import models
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


def make_node(db, status: str, seconds_since_seen: int | None) -> models.Node:
    user = models.User(username="owner", email="owner@example.com", password_hash="x")
    db.add(user)
    db.commit()
    db.refresh(user)
    last_seen = None
    if seconds_since_seen is not None:
        last_seen = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            seconds=seconds_since_seen
        )
    node = models.Node(user_id=user.user_id, node_name="Pi", status=status, last_seen=last_seen)
    db.add(node)
    db.commit()
    db.refresh(node)
    return node


def test_quiet_node_is_marked_offline(db):
    node = make_node(db, status="active", seconds_since_seen=301)
    assert mark_stale_nodes_offline(db, timeout_seconds=300) == 1
    db.refresh(node)
    assert node.status == "offline"


def test_recent_node_stays_active(db):
    node = make_node(db, status="active", seconds_since_seen=299)
    assert mark_stale_nodes_offline(db, timeout_seconds=300) == 0
    db.refresh(node)
    assert node.status == "active"


def test_never_seen_node_is_left_alone(db):
    node = make_node(db, status="inactive", seconds_since_seen=None)
    assert mark_stale_nodes_offline(db, timeout_seconds=300) == 0
    db.refresh(node)
    assert node.status == "inactive"


def test_already_offline_node_is_not_recounted(db):
    make_node(db, status="offline", seconds_since_seen=999)
    assert mark_stale_nodes_offline(db, timeout_seconds=300) == 0
