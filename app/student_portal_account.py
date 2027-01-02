"""Session helpers for dedicated student portal credentials.

The account session is intentionally separate from Flask-Login and from the
administrator, teacher, reviewer, and printer sessions. It authorizes the
visitor account and stores the student selected during the current visit.
"""

from datetime import datetime, timedelta

from flask import session

from . import db
from .models import Student, StudentPortalAccount


STUDENT_ACCOUNT_SESSION_KEY = "student_portal_account"
STUDENT_ACCOUNT_SESSION_TTL = timedelta(hours=8)


def _now():
    return datetime.utcnow()


def start_student_account_session(account):
    if not account or not account.is_valid():
        return None
    now = _now()
    session[STUDENT_ACCOUNT_SESSION_KEY] = {
        "account_id": account.id,
        "selected_student_id": None,
        "account_name": account.full_name,
        "username": account.username,
        "started_at": now.isoformat(),
        "expires_at": (now + STUDENT_ACCOUNT_SESSION_TTL).isoformat(),
    }
    session.modified = True
    return account


def current_student_portal_account():
    marker = session.get(STUDENT_ACCOUNT_SESSION_KEY)
    if not isinstance(marker, dict):
        return None
    try:
        expires_at = datetime.fromisoformat(marker.get("expires_at", ""))
        account_id = int(marker.get("account_id"))
    except (TypeError, ValueError):
        end_student_account_session()
        return None
    if expires_at <= _now():
        end_student_account_session()
        return None
    account = db.session.get(StudentPortalAccount, account_id)
    if not account or not account.is_valid():
        end_student_account_session()
        return None
    return account


def select_student_for_account(student):
    account = current_student_portal_account()
    if not account or not student or not student.is_active:
        return None
    marker = session.get(STUDENT_ACCOUNT_SESSION_KEY) or {}
    marker["selected_student_id"] = student.id
    marker["selected_student_code"] = student.student_code
    marker["selected_student_name"] = student.full_name
    session[STUDENT_ACCOUNT_SESSION_KEY] = marker
    session["student_portal_notification_student_id"] = str(student.id)
    session.modified = True
    return student


def selected_student_for_account():
    account = current_student_portal_account()
    marker = session.get(STUDENT_ACCOUNT_SESSION_KEY) or {}
    try:
        student_id = int(marker.get("selected_student_id"))
    except (TypeError, ValueError):
        return None
    if not account or not student_id:
        return None
    student = db.session.get(Student, student_id)
    return student if student and student.is_active else None


def student_account_for_student(student):
    account = current_student_portal_account()
    if not account or not student:
        return False
    try:
        marker = session.get(STUDENT_ACCOUNT_SESSION_KEY) or {}
        return int(marker.get("selected_student_id")) == int(student.id)
    except (TypeError, ValueError):
        return False


def end_student_account_session():
    marker = session.get(STUDENT_ACCOUNT_SESSION_KEY)
    session.pop(STUDENT_ACCOUNT_SESSION_KEY, None)
    if marker:
        session.pop("student_portal_notification_student_id", None)
    session.modified = True
    return marker
