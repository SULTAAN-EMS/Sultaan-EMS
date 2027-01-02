"""Controlled admin-to-student portal handoff.

The admin session and the public student portal use different cookies. A
single-use database-backed bridge is therefore used instead of copying an
admin session into the public portal or exposing a student's credentials.
"""

from datetime import datetime, timedelta
import hashlib
import secrets

from flask import session

from . import db
from .models import StudentPortalStaffAccess


STAFF_ACCESS_SESSION_KEY = "student_portal_staff_access"
STAFF_ACCESS_TOKEN_TTL = timedelta(minutes=2)
STAFF_ACCESS_SESSION_TTL = timedelta(minutes=30)


def _now():
    return datetime.utcnow()


def _token_hash(token):
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def issue_staff_access(*, student_id, granted_by_id, source_ip=None):
    """Create a one-time bridge token and return its raw value."""
    raw_token = secrets.token_urlsafe(32)
    record = StudentPortalStaffAccess(
        token_hash=_token_hash(raw_token),
        student_id=student_id,
        granted_by_id=granted_by_id,
        expires_at=_now() + STAFF_ACCESS_TOKEN_TTL,
        source_ip=str(source_ip or "")[:80] or None,
    )
    db.session.add(record)
    db.session.flush()
    return raw_token, record


def consume_staff_access(raw_token):
    """Consume a valid bridge token exactly once."""
    record = StudentPortalStaffAccess.query.filter_by(token_hash=_token_hash(raw_token)).first()
    now = _now()
    if not record or record.used_at or record.revoked_at or record.expires_at <= now:
        return None
    record.used_at = now
    db.session.commit()
    return record


def start_staff_portal_session(record):
    """Bind the consumed bridge to one student in the public portal cookie."""
    student = record.student
    if not student:
        return None
    session[STAFF_ACCESS_SESSION_KEY] = {
        "access_id": record.id,
        "student_id": student.id,
        "student_code": student.student_code,
        "student_name": student.full_name,
        "actor_id": record.granted_by_id,
        "actor_name": record.granted_by.full_name if record.granted_by else "Maamulka",
        "started_at": _now().isoformat(),
        "expires_at": (_now() + STAFF_ACCESS_SESSION_TTL).isoformat(),
    }
    session["student_portal_notification_student_id"] = str(student.id)
    session.modified = True
    return student


def current_staff_portal_access():
    """Return the active marker, clearing an expired or malformed marker."""
    marker = session.get(STAFF_ACCESS_SESSION_KEY)
    if not isinstance(marker, dict):
        return None
    try:
        expires_at = datetime.fromisoformat(marker.get("expires_at", ""))
        student_id = int(marker.get("student_id"))
    except (TypeError, ValueError):
        session.pop(STAFF_ACCESS_SESSION_KEY, None)
        session.modified = True
        return None
    if expires_at <= _now() or student_id <= 0:
        session.pop(STAFF_ACCESS_SESSION_KEY, None)
        session.modified = True
        return None
    return marker


def staff_access_for_student(student):
    marker = current_staff_portal_access()
    if not marker or not student:
        return False
    try:
        return int(marker.get("student_id")) == int(student.id)
    except (TypeError, ValueError):
        return False


def end_staff_portal_session():
    marker = current_staff_portal_access()
    session.pop(STAFF_ACCESS_SESSION_KEY, None)
    session.pop("student_portal_notification_student_id", None)
    session.modified = True
    return marker
