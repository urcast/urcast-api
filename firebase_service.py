import os
import firebase_admin
from firebase_admin import credentials, messaging

# Initialize Firebase Admin SDK (Only once)
if not firebase_admin._apps:
    # Option A: Load from service account JSON file
    # Download this key from Firebase Console -> Project Settings -> Service accounts
    service_account_path = os.getenv("FIREBASE_CREDENTIALS", "serviceAccountKey.json")
    
    if os.path.exists(service_account_path):
        cred = credentials.Certificate(service_account_path)
        firebase_admin.initialize_app(cred)
    else:
        print(f"Warning: Firebase credentials file '{service_account_path}' not found.")


def send_push_notification(fcm_token: str, title: str, body: str, key: str = "weather_warnings", notification_id: int = 1001) -> bool:
    """Sends a FCM notification to a specific user token.

    Includes both a `notification` block (so the OS shows it in the tray even
    when the app is backgrounded or killed) and a `data` block (so the running
    app can route it via `key`/`notificationId`). Sent high-priority so it is
    delivered promptly on a sleeping device.
    """
    if not fcm_token or not firebase_admin._apps:
        return False

    try:
        message = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            data={
                "title": title,
                "body": body,
                "key": key,
                "notificationId": str(notification_id),
            },
            token=fcm_token,
            android=messaging.AndroidConfig(priority="high"),
            apns=messaging.APNSConfig(headers={"apns-priority": "10"}),
        )
        response = messaging.send(message)
        print(f"FCM Notification sent successfully: {response}")
        return True
    except Exception as e:
        print(f"Failed to send FCM notification: {e}")
        return False
