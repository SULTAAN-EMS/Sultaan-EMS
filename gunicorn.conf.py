"""Production-safe Gunicorn defaults for Render and Railway.

Long-running PDF and spreadsheet exports must never monopolise the only web
worker.  The conservative defaults below keep ordinary admin, teacher, and
student requests responsive while an export is being prepared.  Hosting can
override every capacity value through environment variables.
"""

import os


bind = f"0.0.0.0:{os.getenv('PORT', '5000')}"
sendfile = False


def _positive_int(name, default):
    try:
        return max(1, int(os.getenv(name, default)))
    except (TypeError, ValueError):
        return default


# Two workers with eight threads keep bursty portal requests concurrent while
# remaining conservative for Render/Railway memory limits. PDF/Excel requests
# still cannot monopolise every request slot; hosting can tune both values.
workers = _positive_int("WEB_CONCURRENCY", 2)
worker_class = os.getenv("GUNICORN_WORKER_CLASS", "gthread")
threads = _positive_int("GUNICORN_THREADS", 8)
timeout = _positive_int("GUNICORN_TIMEOUT", 120)
graceful_timeout = _positive_int("GUNICORN_GRACEFUL_TIMEOUT", 30)
keepalive = _positive_int("GUNICORN_KEEPALIVE", 5)

# Recycling limits long-lived memory growth without interrupting users.
max_requests = _positive_int("GUNICORN_MAX_REQUESTS", 1200)
max_requests_jitter = _positive_int("GUNICORN_MAX_REQUESTS_JITTER", 120)
