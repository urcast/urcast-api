# Domain-level notification helpers.
#
# The low-level FCM send lives in firebase_service.py. These wrap it with the
# node/owner lookup so the HTTP ingest handlers (main.py), the mqtt listener and
# the offline watchdog all send the same connectivity notifications. The
# recipient is always the node owner's registered device token.

import models
from firebase_service import send_push_notification

# Both connectivity events share the app's single "node_offline" settings toggle
# (see the Android NotificationSettings mapping used elsewhere in main.py).
CONNECTIVITY_KEY = "node_offline"
CONNECTIVITY_NOTIFICATION_ID = 2004


def _owner_fcm_token(db, node: models.Node) -> str | None:
    user = db.get(models.User, node.user_id)
    return user.fcm_token if user else None


def notify_node_online(db, node: models.Node) -> bool:
    """Push "back online" to the node owner. Returns False if not deliverable."""
    token = _owner_fcm_token(db, node)
    if not token:
        return False
    return send_push_notification(
        fcm_token=token,
        title="Station Back Online",
        body=f"Your weather station '{node.node_name}' has reconnected.",
        key=CONNECTIVITY_KEY,
        notification_id=CONNECTIVITY_NOTIFICATION_ID,
    )


def notify_node_offline(db, node: models.Node) -> bool:
    """Push "gone offline" to the node owner. Returns False if not deliverable."""
    token = _owner_fcm_token(db, node)
    if not token:
        return False
    return send_push_notification(
        fcm_token=token,
        title="Station Offline",
        body=f"Your weather station '{node.node_name}' has gone offline.",
        key=CONNECTIVITY_KEY,
        notification_id=CONNECTIVITY_NOTIFICATION_ID,
    )
