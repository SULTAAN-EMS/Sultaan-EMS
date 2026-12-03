# Central Notifications

SULTAAN EMS now has a portal-agnostic notification foundation. It stores one
browser subscription per push endpoint and records the principal as a
teacher, student, invigilator, admin user, or anonymous books installation.
The existing teacher announcement screen is mirrored into this engine, so the
current popup/tracking workflow remains unchanged while Web Push becomes
available in the background.

## Production setup

1. Generate one stable key pair:

   `python scripts/generate_vapid_keys.py`

2. Add the three printed values to the production environment. Keep the
   private key secret and use the same pair in every worker:

   `WEB_PUSH_VAPID_PUBLIC_KEY`

   `WEB_PUSH_VAPID_PRIVATE_KEY`

   `WEB_PUSH_VAPID_SUBJECT`

3. Install dependencies from `requirements.txt`. The `phase_49` migration is
   included in the startup migration path and creates the subscription,
   notification, receipt, and durable push-outbox tables.

4. Run `python scripts/dispatch_notifications.py` from a small cron or worker
   every minute. Admin saves also start a bounded best-effort drain, but the
   outbox worker is what guarantees delivery after the recipient has gone
   offline or a process has restarted.

The browser only asks for permission after the user clicks the existing
device-notification action. No permission prompt is shown on page load. The
service worker is served at `/notification-sw.js` with root scope, so the same
subscription can be used by all current and future portals.
