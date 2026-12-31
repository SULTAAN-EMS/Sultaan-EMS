import os
import logging
import sys
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
logger = logging.getLogger(__name__)

def _is_production_environment():
    """Return True only for an explicitly production-like process."""
    explicit = (os.getenv("APP_ENV") or os.getenv("ENVIRONMENT") or os.getenv("FLASK_ENV") or os.getenv("ENV") or "").strip().lower()
    if explicit in {"production", "prod"}:
        return True
    # Render/Railway set service identifiers in deployed processes. These are
    # only deployment markers; DATABASE_URL itself remains the source of truth.
    # `RENDER_SERVICE_ID` is Render's stable service-level marker. The shorter
    # `RENDER` flag is not guaranteed to be present on every Render runtime.
    if any(os.getenv(marker) for marker in (
        "RENDER",
        "RENDER_SERVICE_ID",
        "RENDER_SERVICE_NAME",
        "RENDER_EXTERNAL_URL",
        "RAILWAY_ENVIRONMENT",
        "RAILWAY_SERVICE_ID",
    )):
        return True
    # Render's service does not guarantee a RENDER marker. Gunicorn is the
    # production WSGI entrypoint in this project, while local development is
    # started through `python run.py` or the Flask CLI.
    executable = Path(sys.argv[0]).name.lower()
    return executable.startswith("gunicorn")


# `.env` is strictly a local-development convenience. A production process
# must never obtain its database configuration from a checked-out local file.
if not _is_production_environment():
    load_dotenv(BASE_DIR / ".env")


def _normalise_database_url(raw_url):
    """Convert supported provider URLs to installed SQLAlchemy drivers."""
    raw_url = (raw_url or "").strip()
    if (raw_url.startswith('"') and raw_url.endswith('"')) or (raw_url.startswith("'") and raw_url.endswith("'")):
        raw_url = raw_url[1:-1].strip()

    if raw_url.startswith("postgres://"):
        return raw_url.replace("postgres://", "postgresql+psycopg://", 1)
    if raw_url.startswith("postgresql://"):
        return raw_url.replace("postgresql://", "postgresql+psycopg://", 1)
    if raw_url.startswith("mysql://"):
        return raw_url.replace("mysql://", "mysql+pymysql://", 1)
    return raw_url


def _safe_database_diagnostic(raw_url, normalised_url):
    """Log database configuration without ever logging credentials."""
    if not raw_url:
        message = "DATABASE_URL detected: no; database configuration is absent"
        logger.error(message)
        # Config is imported before Flask/Gunicorn configures application
        # logging, so also write this safe, credential-free diagnostic to
        # stderr for the provider's startup log.
        print(message, file=sys.stderr, flush=True)
        return
    parsed = urlsplit(normalised_url)
    scheme = parsed.scheme or "unknown"
    dialect = scheme.split("+", 1)[0]
    message = "DATABASE_URL detected: yes; scheme: %s; host: configured; password: hidden" % dialect
    logger.info(message)
    # Do not print parsed host/user/query values. The message intentionally
    # confirms only presence and the selected SQLAlchemy dialect.
    print(message, file=sys.stderr, flush=True)


def _validate_database_uri(database_url):
    """Reject local-file database URLs in a deployed process.

    A configured ``DATABASE_URL`` must not be allowed to disguise a SQLite
    fallback in production. This also produces an actionable, credential-free
    message when a dashboard variable was accidentally saved with a local URL.
    """
    if not database_url or not _is_production_environment():
        return database_url

    scheme = urlsplit(database_url).scheme.lower()
    dialect = scheme.split("+", 1)[0]
    if dialect not in {"postgresql", "mysql"}:
        raise RuntimeError(
            "CRITICAL CONFIGURATION ERROR: DATABASE_URL in production must use a PostgreSQL or MySQL URL "
            "(postgresql://, postgres://, or mysql://). Local SQLite URLs are not permitted on Render/Railway."
        )
    return database_url


def _get_database_uri():
    # Read the current process environment after dotenv has loaded local-only
    # values. Render/Railway values win because load_dotenv does not override.
    raw_url = os.getenv("DATABASE_URL", "")
    database_url = _normalise_database_url(raw_url)
    _safe_database_diagnostic(raw_url.strip(), database_url)
    if database_url:
        return _validate_database_uri(database_url)

    if _is_production_environment():
        raise RuntimeError(
            "CRITICAL CONFIGURATION ERROR: DATABASE_URL environment variable is missing in production. "
            "Production deployments (Render / Railway) require a valid PostgreSQL or MySQL DATABASE_URL. "
            "Fallback to local SQLite is disabled in production to prevent read-only filesystem errors."
        )

    instance_dir = BASE_DIR / "instance"
    instance_dir.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{instance_dir / 'visual_review.db'}"


class Config:
    SECRET_KEY = os.getenv("SECRET_KEY", "dev-change-me")

    # Database schema/bootstrap work is explicit in deployed environments.
    # Local development keeps the existing convenience behavior.
    AUTO_INIT_DB = not _is_production_environment()

    SQLALCHEMY_DATABASE_URI = _get_database_uri()

    SQLALCHEMY_TRACK_MODIFICATIONS = False
    
    # Default SQLite / MySQL / PostgreSQL options for production (Railway + Render).
    # Pool capacity is configurable because the right value depends on the
    # provider's connection limit and the number of Gunicorn workers. Defaults
    # are sized for the current 2-worker/8-thread WSGI profile.
    try:
        db_pool_size = max(1, int(os.getenv("DB_POOL_SIZE", "10")))
    except (TypeError, ValueError):
        db_pool_size = 10
    try:
        db_max_overflow = max(0, int(os.getenv("DB_MAX_OVERFLOW", "20")))
    except (TypeError, ValueError):
        db_max_overflow = 20

    if SQLALCHEMY_DATABASE_URI.startswith("sqlite"):
        SQLALCHEMY_ENGINE_OPTIONS = {
            "pool_pre_ping": True,
            "pool_recycle": 1800,
        }
    elif SQLALCHEMY_DATABASE_URI.startswith("mysql"):
        # MySQL options for production (Render + Railway)
        SQLALCHEMY_ENGINE_OPTIONS = {
            "pool_pre_ping": True,
            "pool_recycle": 600,  # Recycle connections every 10 minutes to handle Railway MySQL timeouts
            "pool_use_lifo": True,
            "pool_size": db_pool_size,
            "max_overflow": db_max_overflow,
            "pool_timeout": 30,
            "pool_reset_on_return": "rollback",
            "connect_args": {
                "connect_timeout": 10,
                "read_timeout": 30,
                "write_timeout": 30,
                "charset": "utf8mb4",
            },
        }
    else:
        # PostgreSQL / default options
        SQLALCHEMY_ENGINE_OPTIONS = {
            "pool_pre_ping": True,
            "pool_recycle": 300,
            "pool_use_lifo": True,
            "pool_size": db_pool_size,
            "max_overflow": db_max_overflow,
            "pool_timeout": 15,
            "pool_reset_on_return": "rollback",
            "connect_args": {
                # Railway's public PostgreSQL endpoint can close idle TCP
                # sessions.  Keep the pool from handing stale sockets to a
                # request and fail quickly when a new connection is unavailable.
                "connect_timeout": 10,
                # Keep a stalled public-proxy query from consuming the whole
                # Gunicorn worker. These are session-local safety limits and
                # do not change schema or application data.
                "options": "-c statement_timeout=15000 -c lock_timeout=5000",
                "tcp_user_timeout": 15000,
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 3,
            },
        }

    WTF_CSRF_TIME_LIMIT = None

    UPLOAD_FOLDER = str(
        BASE_DIR / os.getenv("UPLOAD_FOLDER", "app/static/uploads")
    )
    BOOKS_STORAGE_FOLDER = os.getenv("BOOKS_STORAGE_FOLDER")
    BOOKS_STORAGE_BACKEND = os.getenv("BOOKS_STORAGE_BACKEND", "local").strip().lower()
    # Exam papers are independent from the books storage switch. ``auto``
    # selects Cloudflare R2 whenever its credentials exist, preventing a
    # multi-megabyte paper from being written inside the PostgreSQL row.
    EXAM_PAPER_STORAGE_BACKEND = os.getenv("EXAM_PAPER_STORAGE_BACKEND", "auto").strip().lower()
    BOOKS_MAX_UPLOAD_BYTES = int(os.getenv("BOOKS_MAX_UPLOAD_BYTES", str(1024 * 1024 * 1024)))
    BOOKS_MAX_COVER_BYTES = int(os.getenv("BOOKS_MAX_COVER_BYTES", str(5 * 1024 * 1024)))
    R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID")
    R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID")
    R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY")
    R2_BUCKET_NAME = os.getenv("R2_BUCKET_NAME", "sultaan-media-prod")
    R2_ENDPOINT_URL = os.getenv("R2_ENDPOINT_URL")

    MAX_CONTENT_LENGTH = int(
        os.getenv("MAX_CONTENT_LENGTH", str(5 * 1024 * 1024))
    )
    # Exam submissions allow several attachments with a 50 MB total payload;
    # keep a small multipart overhead above that route-specific limit.
    EXAM_UPLOAD_REQUEST_BYTES = int(
        os.getenv("EXAM_UPLOAD_REQUEST_BYTES", str(60 * 1024 * 1024))
    )

    # Keep each authenticated portal in its own signed session cookie. This
    # prevents an Admin login from replacing the Teacher/Reviewer session in
    # another tab and also gives each portal its own CSRF token store.
    SESSION_COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME", "sultaan_public_session")
    ADMIN_SESSION_COOKIE_NAME = os.getenv("ADMIN_SESSION_COOKIE_NAME", "sultaan_admin_session")
    TEACHER_SESSION_COOKIE_NAME = os.getenv("TEACHER_SESSION_COOKIE_NAME", "sultaan_teacher_session")
    REVIEWER_SESSION_COOKIE_NAME = os.getenv("REVIEWER_SESSION_COOKIE_NAME", "sultaan_reviewer_session")
    PRINTER_SESSION_COOKIE_NAME = os.getenv("PRINTER_SESSION_COOKIE_NAME", "sultaan_printer_session")
    SSN_SESSION_COOKIE_NAME = os.getenv("SSN_SESSION_COOKIE_NAME", "sultaan_ssn_session")
    INVIGILATOR_SESSION_COOKIE_NAME = os.getenv("INVIGILATOR_SESSION_COOKIE_NAME", "sultaan_invigilator_session")
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    # Remember-me is used by the Admin login. Scope it to Admin so that an
    # Admin remember cookie cannot auto-authenticate the Teacher portal.
    REMEMBER_COOKIE_NAME = os.getenv("REMEMBER_COOKIE_NAME", "sultaan_admin_remember")
    REMEMBER_COOKIE_PATH = "/admin"
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_DURATION = timedelta(days=30)
    JSON_SORT_KEYS = False

    # Web Push is opt-in. Keep the private VAPID key server-side and configure
    # the same key pair in every production worker so subscriptions survive
    # restarts and can be used by every portal.
    WEB_PUSH_VAPID_PUBLIC_KEY = os.getenv("WEB_PUSH_VAPID_PUBLIC_KEY", "").strip()
    WEB_PUSH_VAPID_PRIVATE_KEY = os.getenv("WEB_PUSH_VAPID_PRIVATE_KEY", "").strip()
    WEB_PUSH_VAPID_SUBJECT = os.getenv("WEB_PUSH_VAPID_SUBJECT", "mailto:admin@sultaan-ems.com").strip()
    WEB_PUSH_INLINE_DISPATCH_LIMIT = max(1, int(os.getenv("WEB_PUSH_INLINE_DISPATCH_LIMIT", "50")))

    # Cloudinary
    CLOUDINARY_CLOUD_NAME = os.getenv("CLOUDINARY_CLOUD_NAME")
    CLOUDINARY_API_KEY = os.getenv("CLOUDINARY_API_KEY")
    CLOUDINARY_API_SECRET = os.getenv("CLOUDINARY_API_SECRET")
