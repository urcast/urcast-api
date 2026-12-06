# Keeps each node's stored `status` in sync with how recently it sent a reading,
# and pushes an online/offline notification on the transition.
#
# A node is "active" while its newest weather_reading is no older than
# NODE_OFFLINE_TIMEOUT_SECONDS; otherwise it is "offline". Nodes that have never
# sent a reading keep whatever status they already have (there is nothing to
# compare against, and we don't want to notify about nodes that were never up).
#
# This is the single source of truth for node status: readings arriving over
# HTTP (either ingest endpoint) or MQTT all land in weather_reading, so the
# watchdog reconciles status the same way regardless of how the data arrived.
#
# Runs in a background thread started from the app lifespan (same pattern as the
# mqtt listener).

import os
import threading
from datetime import datetime

from sqlalchemy import func, select

import models
from database import SessionLocal
from notifications import notify_node_offline, notify_node_online

# a node is online while its newest reading is within this many seconds
NODE_OFFLINE_TIMEOUT_SECONDS = int(os.getenv("NODE_OFFLINE_TIMEOUT_SECONDS", "300"))
# how often the watchdog reconciles status
NODE_OFFLINE_CHECK_INTERVAL_SECONDS = int(
    os.getenv("NODE_OFFLINE_CHECK_INTERVAL_SECONDS", "30")
)

_stop = threading.Event()


def _latest_reading_by_node(db) -> dict[int, datetime]:
    rows = db.execute(
        select(
            models.WeatherReading.node_id,
            func.max(models.WeatherReading.recorded_at),
        ).group_by(models.WeatherReading.node_id)
    ).all()
    return {node_id: last_reading for node_id, last_reading in rows}


def reconcile_node_statuses(db, timeout_seconds=None, now=None) -> int:
    """Set node.status from reading freshness; push on online/offline changes.

    Returns the number of nodes whose status changed. `now` is taken from the
    database clock by default so it lines up with recorded_at regardless of the
    server timezone.
    """
    timeout_seconds = (
        timeout_seconds if timeout_seconds is not None else NODE_OFFLINE_TIMEOUT_SECONDS
    )
    if now is None:
        now = db.scalar(select(func.now()))

    latest = _latest_reading_by_node(db)
    came_online: list[models.Node] = []
    went_offline: list[models.Node] = []
    changed_count = 0

    for node in db.scalars(select(models.Node)).all():
        last_reading = latest.get(node.node_id)
        if last_reading is None:
            continue  # never reported a reading; leave its status alone

        online = (now - last_reading).total_seconds() <= timeout_seconds
        desired = "active" if online else "offline"
        previous = node.status
        if previous == desired:
            continue

        node.status = desired
        changed_count += 1
        # push "online" whenever a node becomes active; push "offline" only when
        # it drops from active (never for nodes that were never up)
        if desired == "active":
            came_online.append(node)
        elif previous == "active":
            went_offline.append(node)

    if changed_count:
        db.commit()

    # only a real offline<->active flip is worth a push
    for node in came_online:
        notify_node_online(db, node)
    for node in went_offline:
        notify_node_offline(db, node)
    return changed_count


def _run() -> None:
    print(
        f"node watchdog started: online window={NODE_OFFLINE_TIMEOUT_SECONDS}s "
        f"interval={NODE_OFFLINE_CHECK_INTERVAL_SECONDS}s"
    )
    # reconcile once at startup, then on every interval; wait() returns True only
    # when stop is requested, so this exits promptly on shutdown
    while True:
        try:
            with SessionLocal() as db:
                changed = reconcile_node_statuses(db)
            if changed:
                print(f"node watchdog: updated {changed} node status(es)")
        except Exception as error:
            # never let one bad pass kill the loop
            print(f"node watchdog error: {error}")
        if _stop.wait(NODE_OFFLINE_CHECK_INTERVAL_SECONDS):
            break


def start_node_watchdog() -> None:
    _stop.clear()
    threading.Thread(target=_run, name="node-watchdog", daemon=True).start()


def stop_node_watchdog() -> None:
    _stop.set()
