# Marks nodes offline once they stop reporting.
#
# A node is "online" because it set status="active" when it last sent a reading,
# diagnostic or heartbeat (see the ingest endpoints in main.py and
# mqtt_listener.py). If it goes quiet, nothing flips it back, so this watchdog
# runs in a background thread (started from the app lifespan, same pattern as
# the mqtt listener) and every NODE_OFFLINE_CHECK_INTERVAL_SECONDS marks any
# node whose last_seen is older than NODE_OFFLINE_TIMEOUT_SECONDS as "offline".
#
# This is also what makes the "Station Back Online" notification reachable: the
# next heartbeat from an offline node flips it back to active and pushes.

import os
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

import models
from database import SessionLocal
from notifications import notify_node_offline

# how long a node may stay quiet before it is considered offline (default 5 min)
NODE_OFFLINE_TIMEOUT_SECONDS = int(os.getenv("NODE_OFFLINE_TIMEOUT_SECONDS", "300"))
# how often the watchdog checks (shorter = closer to the timeout, more queries)
NODE_OFFLINE_CHECK_INTERVAL_SECONDS = int(
    os.getenv("NODE_OFFLINE_CHECK_INTERVAL_SECONDS", "30")
)

_stop = threading.Event()


def mark_stale_nodes_offline(
    db, timeout_seconds: int = NODE_OFFLINE_TIMEOUT_SECONDS
) -> int:
    """Flip every seen-but-quiet node to "offline". Returns how many changed."""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
        seconds=timeout_seconds
    )
    stale_nodes = db.scalars(
        select(models.Node).where(
            models.Node.status != "offline",
            models.Node.last_seen.is_not(None),
            models.Node.last_seen < cutoff,
        )
    ).all()
    for node in stale_nodes:
        node.status = "offline"
    if stale_nodes:
        db.commit()
    # notify only on the actual transition (query already excludes "offline")
    for node in stale_nodes:
        notify_node_offline(db, node)
    return len(stale_nodes)


def _run() -> None:
    # wait first, so the app can finish starting up before the first check
    while not _stop.wait(NODE_OFFLINE_CHECK_INTERVAL_SECONDS):
        try:
            with SessionLocal() as db:
                count = mark_stale_nodes_offline(db)
            if count:
                print(
                    f"node watchdog: marked {count} node(s) offline "
                    f"(no update in {NODE_OFFLINE_TIMEOUT_SECONDS}s)"
                )
        except Exception as error:
            # never let one bad pass kill the loop
            print(f"node watchdog error: {error}")


def start_node_watchdog() -> None:
    _stop.clear()
    thread = threading.Thread(target=_run, name="node-watchdog", daemon=True)
    thread.start()


def stop_node_watchdog() -> None:
    _stop.set()
