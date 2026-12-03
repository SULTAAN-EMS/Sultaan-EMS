"""Drain pending central Web Push deliveries.

Run this from a small cron/worker process in production. Admin requests also
start a bounded best-effort drain, while this command guarantees retries for
subscriptions whose users were offline at send time.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app
from app.central_notifications import dispatch_pending_pushes


app = create_app()
with app.app_context():
    result = dispatch_pending_pushes(limit=int(os.getenv("WEB_PUSH_DISPATCH_LIMIT", "250")))
    print(result)
