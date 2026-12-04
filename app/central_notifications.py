"""Central, portal-agnostic notification and Web Push foundation.

The existing teacher announcement tables remain the source of truth for the
teacher portal UI.  These tables provide a shared delivery layer that can be
used by teachers, students, invigilators, administrators, and future portals
without making any portal depend on another portal's session model.
"""

from __future__ import annotations

import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import or_

from . import db
from .audit import audit


class NotificationSubscription(db.Model):
    __tablename__ = "notification_subscriptions"

    id = db.Column(db.Integer, primary_key=True)
    # Keep this as an optional scalar for the legacy production schema. Some
    # deployments do not have the multi-school ``schools`` table yet; tenant
    # validation still happens in the delivery queries and can be upgraded to
    # a foreign key when that shared table is present everywhere.
    school_id = db.Column(db.Integer, nullable=True, index=True)
    principal_type = db.Column(db.String(32), nullable=False, index=True)
    principal_id = db.Column(db.String(80), nullable=False, index=True)
    portal = db.Column(db.String(32), nullable=False, default="unknown", index=True)
    # Push service endpoints are short in practice. Keeping this at 512 also
    # stays below MySQL's utf8mb4 index-size limit for the unique key.
    endpoint = db.Column(db.String(512), nullable=False, unique=True)
    p256dh = db.Column(db.String(255), nullable=False)
    auth = db.Column(db.String(255), nullable=False)
    user_agent = db.Column(db.String(500), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    last_seen_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.Index("idx_notification_subscription_principal", "principal_type", "principal_id", "is_active"),
        db.Index("idx_notification_subscription_school_portal", "school_id", "portal", "is_active"),
    )


class PortalNotification(db.Model):
    __tablename__ = "portal_notifications"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, nullable=True, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    source_type = db.Column(db.String(48), nullable=True, index=True)
    source_id = db.Column(db.Integer, nullable=True, index=True)
    portal_scope = db.Column(db.String(32), nullable=False, default="all", index=True)
    audience = db.Column(db.String(16), nullable=False, default="all", index=True)
    target_role = db.Column(db.String(32), nullable=True, index=True)
    title = db.Column(db.String(180), nullable=False)
    message = db.Column(db.Text, nullable=False)
    data_json = db.Column(db.Text, nullable=True)
    show_popup = db.Column(db.Boolean, nullable=False, default=True)
    send_push = db.Column(db.Boolean, nullable=False, default=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    repeat_policy = db.Column(db.String(16), nullable=False, default="visit")
    reopen_on_edit = db.Column(db.Boolean, nullable=False, default=True)
    revision = db.Column(db.Integer, nullable=False, default=1)
    starts_at = db.Column(db.DateTime, nullable=True, index=True)
    expires_at = db.Column(db.DateTime, nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.Index("idx_portal_notification_source", "source_type", "source_id"),
        db.Index("idx_portal_notification_active_window", "is_active", "starts_at", "expires_at"),
        db.CheckConstraint("audience IN ('all', 'role', 'selected')", name="ck_portal_notification_audience"),
    )


class PortalNotificationTarget(db.Model):
    __tablename__ = "portal_notification_targets"

    id = db.Column(db.Integer, primary_key=True)
    notification_id = db.Column(
        db.Integer,
        db.ForeignKey("portal_notifications.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    principal_type = db.Column(db.String(32), nullable=False)
    principal_id = db.Column(db.String(80), nullable=False)

    __table_args__ = (
        db.UniqueConstraint(
            "notification_id",
            "principal_type",
            "principal_id",
            name="uq_portal_notification_target",
        ),
    )


class PortalNotificationReceipt(db.Model):
    __tablename__ = "portal_notification_receipts"

    id = db.Column(db.Integer, primary_key=True)
    notification_id = db.Column(
        db.Integer,
        db.ForeignKey("portal_notifications.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    principal_type = db.Column(db.String(32), nullable=False, index=True)
    principal_id = db.Column(db.String(80), nullable=False, index=True)
    revision = db.Column(db.Integer, nullable=False, default=1)
    shown_at = db.Column(db.DateTime, nullable=True)
    pushed_at = db.Column(db.DateTime, nullable=True)
    read_at = db.Column(db.DateTime, nullable=True)
    dismissed_at = db.Column(db.DateTime, nullable=True)
    closed_at = db.Column(db.DateTime, nullable=True)
    duration_seconds = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint(
            "notification_id",
            "principal_type",
            "principal_id",
            "revision",
            name="uq_portal_notification_receipt_revision",
        ),
    )


class NotificationPushOutbox(db.Model):
    __tablename__ = "notification_push_outbox"

    id = db.Column(db.Integer, primary_key=True)
    notification_id = db.Column(
        db.Integer,
        db.ForeignKey("portal_notifications.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    subscription_id = db.Column(
        db.Integer,
        db.ForeignKey("notification_subscriptions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    revision = db.Column(db.Integer, nullable=False, default=1)
    status = db.Column(db.String(16), nullable=False, default="pending", index=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    available_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint(
            "notification_id",
            "subscription_id",
            "revision",
            name="uq_notification_push_outbox_revision",
        ),
        db.Index("idx_notification_push_outbox_dispatch", "status", "available_at"),
    )


@dataclass(frozen=True)
class NotificationPrincipal:
    principal_type: str
    principal_id: str
    school_id: int | None
    portal: str


def _active_school_id():
    try:
        from .tenant_context import current_school_id

        return current_school_id()
    except Exception:
        return None


def _parse_notification_datetime(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo("Africa/Mogadishu"))
        return parsed.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    except ValueError:
        return False


def _central_admin_allowed():
    return bool(
        current_user.is_authenticated
        and str(getattr(current_user, "role", "") or "") in {"super_admin", "admin", "staff"}
    )


_RECIPIENT_ROLES = {"teacher", "student", "invigilator", "admin"}


def _recipient_principal_type(role):
    """Map the admin-facing role to the principal type used by delivery."""
    return "user" if role == "admin" else role


def _school_scoped_query(query, model, school_id):
    """Apply tenant filtering only when the deployed model supports it.

    The first production release is single-school and its legacy recipient
    tables do not have ``school_id`` columns. The multi-school release does,
    so the same notification picker must work safely in both schemas.
    """
    school_column = getattr(model, "school_id", None)
    if school_column is not None and school_id is not None:
        query = query.filter(school_column == school_id)
    return query


def _official_recipients(role, school_id, search="", limit=50, level_id=None, class_id=None):
    """Return active, school-scoped records that can receive a notification.

    The admin UI never needs to know or type database IDs. This helper is also
    used by POST validation so the API cannot be bypassed with arbitrary IDs.
    """
    role = str(role or "").strip().lower()
    search = str(search or "").strip()
    if role not in _RECIPIENT_ROLES:
        return []

    from . import models as model_registry

    ExamInvigilator = getattr(model_registry, "ExamInvigilator", None)
    School = getattr(model_registry, "School", None)
    SchoolMembership = getattr(model_registry, "SchoolMembership", None)
    Student = getattr(model_registry, "Student", None)
    Teacher = getattr(model_registry, "Teacher", None)
    User = getattr(model_registry, "User", None)

    pattern = f"%{search}%" if search else None
    results = []

    if role == "teacher":
        if Teacher is None:
            return []
        query = Teacher.query.filter(
            Teacher.is_active.is_(True),
            Teacher.employment_status == "Active",
        )
        query = _school_scoped_query(query, Teacher, school_id)
        if pattern:
            query = query.filter(
                or_(
                    Teacher.full_name.ilike(pattern),
                    Teacher.teacher_code.ilike(pattern),
                    Teacher.teacher_id.ilike(pattern),
                )
            )
        for item in query.order_by(Teacher.full_name.asc()).limit(limit).all():
            results.append({
                "type": "teacher",
                "id": str(item.id),
                "label": item.full_name,
                "meta": item.teacher_code or item.teacher_id,
                "photo_path": item.photo_path or "",
            })
    elif role == "student":
        if Student is None:
            return []
        query = Student.query.filter(Student.is_active.is_(True))
        query = _school_scoped_query(query, Student, school_id)
        if level_id:
            query = query.filter(Student.academic_level_id == int(level_id))
        if class_id:
            query = query.filter(Student.academic_class_id == int(class_id))
        if pattern:
            query = query.filter(or_(Student.full_name.ilike(pattern), Student.student_code.ilike(pattern)))
        for item in query.order_by(Student.full_name.asc()).limit(limit).all():
            results.append({
                "type": "student",
                "id": str(item.id),
                "label": item.full_name,
                "meta": item.student_code,
                "level_id": item.academic_level_id,
                "class_id": item.academic_class_id,
                "photo_path": item.photo_path or "",
            })
    elif role == "invigilator":
        if ExamInvigilator is None:
            return []
        # Invigilators predate the tenant FK and keep the school name as text.
        # Their active account is still the authoritative selectable record.
        school = db.session.get(School, school_id) if School is not None and school_id else None
        school_keys = {
            str(value).strip()
            for value in (
                getattr(school, "name", None),
                getattr(school, "slug", None),
                getattr(school, "code", None),
            )
            if value
        }
        query = ExamInvigilator.query.filter(
            ExamInvigilator.is_active.is_(True),
            ExamInvigilator.status == "Active",
        )
        if school_keys and getattr(ExamInvigilator, "school", None) is not None:
            query = query.filter(ExamInvigilator.school.in_(school_keys))
        if pattern:
            query = query.filter(
                or_(
                    ExamInvigilator.full_name.ilike(pattern),
                    ExamInvigilator.invigilator_id.ilike(pattern),
                    ExamInvigilator.username.ilike(pattern),
                )
            )
        for item in query.order_by(ExamInvigilator.full_name.asc()).limit(limit).all():
            results.append({
                "type": "invigilator",
                "id": str(item.id),
                "label": item.full_name,
                "meta": item.invigilator_id or item.username,
                "photo_path": item.photo_path or "",
            })
    else:
        if User is None:
            return []
        query = User.query.filter(
            User.is_active.is_(True),
            User.role.in_(("super_admin", "admin", "staff")),
        )
        if SchoolMembership is not None and school_id is not None:
            query = query.join(SchoolMembership, SchoolMembership.user_id == User.id).filter(
                SchoolMembership.school_id == school_id,
                SchoolMembership.is_active.is_(True),
            )
        if pattern:
            query = query.filter(or_(User.full_name.ilike(pattern), User.username.ilike(pattern)))
        for item in query.order_by(User.full_name.asc()).limit(limit).all():
            results.append({
                "type": "user",
                "id": str(item.id),
                "label": item.full_name,
                "meta": f"@{item.username} · {item.role}",
                "photo_path": item.photo_path or "",
            })
    return results


def _student_recipient_options(school_id, level_id=None, class_id=None):
    """Return the official student hierarchy for cascading recipient filters."""
    from . import models as model_registry

    AcademicClass = getattr(model_registry, "AcademicClass", None)
    AcademicLevel = getattr(model_registry, "AcademicLevel", None)
    Student = getattr(model_registry, "Student", None)
    if AcademicClass is None or AcademicLevel is None or Student is None:
        return {"levels": [], "classes": []}

    active_students = Student.is_active.is_(True)
    levels = AcademicLevel.query.join(
        Student, Student.academic_level_id == AcademicLevel.id
    ).filter(active_students, AcademicLevel.is_active.is_(True))
    levels = _school_scoped_query(levels, Student, school_id).distinct().order_by(
        AcademicLevel.sort_order.asc(), AcademicLevel.name.asc()
    ).all()

    classes_query = AcademicClass.query.join(
        Student, Student.academic_class_id == AcademicClass.id
    ).filter(active_students, AcademicClass.is_active.is_(True))
    classes_query = _school_scoped_query(classes_query, Student, school_id)
    if level_id:
        classes_query = classes_query.filter(AcademicClass.academic_level_id == int(level_id))
    classes = classes_query.distinct().order_by(AcademicClass.sort_order.asc(), AcademicClass.name.asc()).all()
    return {
        "levels": [{"id": item.id, "label": item.name} for item in levels],
        "classes": [
            {"id": item.id, "label": item.name, "level_id": item.academic_level_id}
            for item in classes
        ],
    }


def _official_recipient_by_id(role, school_id, principal_id):
    """Resolve one selected record for edit screens without trusting its ID."""
    role = str(role or "").strip().lower()
    try:
        principal_id = int(principal_id)
    except (TypeError, ValueError):
        return None
    if role not in _RECIPIENT_ROLES:
        return None
    from . import models as model_registry

    ExamInvigilator = getattr(model_registry, "ExamInvigilator", None)
    School = getattr(model_registry, "School", None)
    SchoolMembership = getattr(model_registry, "SchoolMembership", None)
    Student = getattr(model_registry, "Student", None)
    Teacher = getattr(model_registry, "Teacher", None)
    User = getattr(model_registry, "User", None)

    if role == "teacher":
        if Teacher is None:
            return None
        query = Teacher.query.filter_by(id=principal_id, is_active=True, employment_status="Active")
        item = _school_scoped_query(query, Teacher, school_id).first()
        return {"type": "teacher", "id": str(item.id), "label": item.full_name, "meta": item.teacher_code or item.teacher_id, "photo_path": item.photo_path or ""} if item else None
    if role == "student":
        if Student is None:
            return None
        query = Student.query.filter_by(id=principal_id, is_active=True)
        item = _school_scoped_query(query, Student, school_id).first()
        return {
            "type": "student", "id": str(item.id), "label": item.full_name, "meta": item.student_code,
            "level_id": item.academic_level_id, "class_id": item.academic_class_id, "photo_path": item.photo_path or "",
        } if item else None
    if role == "invigilator":
        if ExamInvigilator is None:
            return None
        school = db.session.get(School, school_id) if School is not None and school_id else None
        school_keys = {
            str(value).strip()
            for value in (getattr(school, "name", None), getattr(school, "slug", None), getattr(school, "code", None))
            if value
        }
        query = ExamInvigilator.query.filter(
            ExamInvigilator.id == principal_id,
            ExamInvigilator.is_active.is_(True),
            ExamInvigilator.status == "Active",
        )
        if school_keys and getattr(ExamInvigilator, "school", None) is not None:
            query = query.filter(ExamInvigilator.school.in_(school_keys))
        item = query.first()
        return {"type": "invigilator", "id": str(item.id), "label": item.full_name, "meta": item.invigilator_id or item.username, "photo_path": item.photo_path or ""} if item else None
    if User is None:
        return None
    query = User.query.filter(
        User.id == principal_id,
        User.is_active.is_(True),
        User.role.in_(("super_admin", "admin", "staff")),
    )
    if SchoolMembership is not None and school_id is not None:
        query = query.join(SchoolMembership, SchoolMembership.user_id == User.id).filter(
            SchoolMembership.school_id == school_id,
            SchoolMembership.is_active.is_(True),
        )
    item = query.first()
    return {"type": "user", "id": str(item.id), "label": item.full_name, "meta": f"@{item.username} · {item.role}", "photo_path": item.photo_path or ""} if item else None


def _validate_official_recipients(role, school_id, recipient_ids):
    """Return only IDs belonging to active official records in this school."""
    role = str(role or "").strip().lower()
    if role not in _RECIPIENT_ROLES:
        return set()
    requested = {str(value).strip() for value in recipient_ids if str(value).strip().isdigit()}
    if not requested:
        return set()
    principal_type = _recipient_principal_type(role)
    official = {item["id"] for item in _official_recipients(role, school_id, limit=100000)}
    return requested & official if principal_type in {"teacher", "student", "invigilator", "user"} else set()


def resolve_notification_principal(payload=None):
    """Resolve the logged-in principal without trusting a browser-supplied ID."""
    payload = payload if isinstance(payload, dict) else {}
    if current_user.is_authenticated:
        teacher = getattr(current_user, "teacher_profile", None)
        if teacher is not None:
            return NotificationPrincipal("teacher", str(teacher.id), getattr(teacher, "school_id", None), "teacher")
        return NotificationPrincipal("user", str(current_user.id), _active_school_id(), "admin")

    if session.get("invigilator_logged_in") and session.get("invigilator_id"):
        return NotificationPrincipal(
            "invigilator",
            str(session["invigilator_id"]),
            _active_school_id(),
            "invigilator",
        )

    requested_id = str(payload.get("student_id") or "").strip()
    current_student_id = str(session.get("student_portal_notification_student_id") or "").strip()
    if current_student_id:
        if requested_id and requested_id != current_student_id:
            return None
        try:
            from .models import Student

            student = db.session.get(Student, int(current_student_id))
            if student is not None:
                return NotificationPrincipal("student", str(student.id), getattr(student, "school_id", None), "student")
        except (TypeError, ValueError):
            pass

    verified = session.get("student_portal_verified_codes") or {}
    candidates = [requested_id] if requested_id else list(verified.keys())
    if len(candidates) == 1:
        student_id = candidates[0]
        marker = verified.get(student_id)
        if isinstance(marker, dict):
            try:
                from .models import Student
                from .student_portal_access import is_verified

                student = db.session.get(Student, int(student_id))
                if student is not None and is_verified(student):
                    return NotificationPrincipal("student", str(student.id), getattr(student, "school_id", None), "student")
            except (TypeError, ValueError):
                pass
    # Public books and the student landing page may not have an account. Keep
    # their push installation anonymous and portal-scoped; no student or staff
    # identity is inferred from a browser cookie. The portal value is supplied
    # by the server-rendered base template, never by a user identity field.
    guest_portal = str(payload.get("portal") or "").strip().lower()
    if guest_portal in {"books", "student"}:
        guest_id = str(request.cookies.get("sultaan_notification_guest") or "").strip()
        return NotificationPrincipal("guest", guest_id or secrets.token_urlsafe(24), _active_school_id(), guest_portal)
    return None


def _notification_matches_principal(notification, principal):
    if notification.portal_scope not in {"all", principal.portal}:
        return False
    if notification.school_id is not None and notification.school_id != principal.school_id:
        return False
    if notification.audience == "all":
        return True
    if notification.audience == "role":
        return notification.target_role in {principal.principal_type, principal.portal}
    return db.session.query(PortalNotificationTarget.id).filter_by(
        notification_id=notification.id,
        principal_type=principal.principal_type,
        principal_id=principal.principal_id,
    ).first() is not None


def _subscription_matches_notification(subscription, notification, target_keys=None):
    if not subscription.is_active:
        return False
    if notification.school_id is not None and subscription.school_id != notification.school_id:
        return False
    if notification.portal_scope not in {"all", subscription.portal}:
        return False
    if notification.audience == "all":
        return True
    if notification.audience == "role":
        return notification.target_role in {subscription.principal_type, subscription.portal}
    return (subscription.principal_type, subscription.principal_id) in (target_keys or set())


def enqueue_notification_push(notification):
    """Create durable outbox rows; sending never blocks the request itself."""
    if not notification or not notification.send_push or not notification.is_active:
        return 0
    target_keys = set()
    if notification.audience == "selected":
        target_keys = {
            (row.principal_type, row.principal_id)
            for row in PortalNotificationTarget.query.filter_by(notification_id=notification.id).all()
        }
    subscriptions_query = NotificationSubscription.query.filter_by(is_active=True)
    if notification.school_id is not None:
        subscriptions_query = subscriptions_query.filter(NotificationSubscription.school_id == notification.school_id)
    if notification.portal_scope != "all":
        subscriptions_query = subscriptions_query.filter(NotificationSubscription.portal == notification.portal_scope)
    if notification.audience == "role":
        subscriptions_query = subscriptions_query.filter(
            or_(
                NotificationSubscription.principal_type == notification.target_role,
                NotificationSubscription.portal == notification.target_role,
            )
        )
    subscriptions = subscriptions_query.all()
    created = 0
    revision = int(notification.revision or 1)
    for subscription in subscriptions:
        if not _subscription_matches_notification(subscription, notification, target_keys):
            continue
        exists = NotificationPushOutbox.query.filter_by(
            notification_id=notification.id,
            subscription_id=subscription.id,
            revision=revision,
        ).first()
        if exists:
            continue
        db.session.add(NotificationPushOutbox(
            notification_id=notification.id,
            subscription_id=subscription.id,
            revision=revision,
        ))
        created += 1
    if created:
        db.session.flush()
    return created


def enqueue_notification_push_for_subscription(notification, subscription):
    """Queue one active subscription without scanning or duplicating others."""
    if not notification or not subscription or not notification.send_push or not notification.is_active:
        return False
    target_keys = set()
    if notification.audience == "selected":
        target_keys = {
            (row.principal_type, row.principal_id)
            for row in PortalNotificationTarget.query.filter_by(notification_id=notification.id).all()
        }
    if not _subscription_matches_notification(subscription, notification, target_keys):
        return False
    revision = int(notification.revision or 1)
    exists = NotificationPushOutbox.query.filter_by(
        notification_id=notification.id,
        subscription_id=subscription.id,
        revision=revision,
    ).first()
    if exists:
        return False
    db.session.add(NotificationPushOutbox(
        notification_id=notification.id,
        subscription_id=subscription.id,
        revision=revision,
    ))
    return True


def cancel_notification_pushes(notification):
    if not notification:
        return 0
    return NotificationPushOutbox.query.filter(
        NotificationPushOutbox.notification_id == notification.id,
        NotificationPushOutbox.status.in_(("pending", "failed")),
    ).update({"status": "cancelled"}, synchronize_session=False)


def _vapid_config():
    return (
        str(current_app.config.get("WEB_PUSH_VAPID_PUBLIC_KEY") or "").strip(),
        str(current_app.config.get("WEB_PUSH_VAPID_PRIVATE_KEY") or "").strip(),
        str(current_app.config.get("WEB_PUSH_VAPID_SUBJECT") or "").strip(),
    )


def dispatch_pending_pushes(limit=50):
    """Send a bounded batch and keep failed rows for retry/inspection."""
    public_key, private_key, subject = _vapid_config()
    if not private_key or not subject:
        return {"sent": 0, "failed": 0, "skipped": True, "reason": "vapid_not_configured"}
    try:
        from pywebpush import WebPushException, webpush
    except ImportError:
        return {"sent": 0, "failed": 0, "skipped": True, "reason": "pywebpush_not_installed"}

    now = datetime.utcnow()
    rows = NotificationPushOutbox.query.filter(
        NotificationPushOutbox.status.in_(("pending", "failed")),
        NotificationPushOutbox.available_at <= now,
    ).order_by(NotificationPushOutbox.id.asc()).limit(max(1, min(int(limit or 50), 250))).all()
    sent = failed = 0
    for row in rows:
        notification = db.session.get(PortalNotification, row.notification_id)
        subscription = db.session.get(NotificationSubscription, row.subscription_id)
        if not notification or not subscription or not subscription.is_active:
            row.status = "failed"
            row.last_error = "Subscription or notification no longer exists."
            failed += 1
            continue
        payload = {
            "id": notification.id,
            "title": notification.title,
            "message": notification.message,
            "url": (json.loads(notification.data_json or "{}").get("url") if notification.data_json else None) or "/",
            "portal": notification.portal_scope,
            "revision": int(notification.revision or 1),
        }
        row.attempts = int(row.attempts or 0) + 1
        try:
            webpush(
                subscription_info={
                    "endpoint": subscription.endpoint,
                    "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
                },
                data=json.dumps(payload, ensure_ascii=False),
                vapid_private_key=private_key,
                vapid_claims={"sub": subject},
            )
            row.status = "sent"
            row.sent_at = now
            row.last_error = None
            receipt = PortalNotificationReceipt.query.filter_by(
                notification_id=notification.id,
                principal_type=subscription.principal_type,
                principal_id=subscription.principal_id,
                revision=int(notification.revision or 1),
            ).first()
            if not receipt:
                receipt = PortalNotificationReceipt(
                    notification_id=notification.id,
                    principal_type=subscription.principal_type,
                    principal_id=subscription.principal_id,
                    revision=int(notification.revision or 1),
                )
                db.session.add(receipt)
            receipt.pushed_at = receipt.pushed_at or now
            sent += 1
        except WebPushException as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            if status_code in {404, 410}:
                subscription.is_active = False
            row.status = "failed"
            row.last_error = str(exc)[:500]
            row.available_at = now.replace(microsecond=0)
            row.available_at = row.available_at + timedelta(
                minutes=min(60, 2 ** min(int(row.attempts or 1), 6))
            )
            failed += 1
        except Exception as exc:
            row.status = "failed"
            row.last_error = str(exc)[:500]
            row.available_at = now.replace(microsecond=0)
            row.available_at = row.available_at + timedelta(
                minutes=min(60, 2 ** min(int(row.attempts or 1), 6))
            )
            failed += 1
    if rows:
        db.session.commit()
    return {"sent": sent, "failed": failed, "skipped": False}


_dispatch_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sultaan-push")
_dispatch_lock = Lock()
_dispatch_queued = False


def schedule_push_dispatch(app=None):
    """Kick a durable outbox drain without holding up the admin response."""
    global _dispatch_queued
    app = app or current_app._get_current_object()
    with _dispatch_lock:
        if _dispatch_queued:
            return
        _dispatch_queued = True

    def run():
        global _dispatch_queued
        try:
            with app.app_context():
                dispatch_pending_pushes(app.config.get("WEB_PUSH_INLINE_DISPATCH_LIMIT", 50))
        finally:
            with _dispatch_lock:
                _dispatch_queued = False

    _dispatch_executor.submit(run)


def upsert_teacher_announcement_notification(announcement, teacher_ids):
    """Mirror the legacy teacher announcement into the central engine."""
    notification = PortalNotification.query.filter_by(
        source_type="teacher_announcement",
        source_id=announcement.id,
    ).first()
    if notification is None:
        notification = PortalNotification(
            source_type="teacher_announcement",
            source_id=announcement.id,
        )
        db.session.add(notification)
    notification.school_id = announcement.school_id
    notification.created_by_id = announcement.created_by_id
    notification.portal_scope = "teacher"
    notification.audience = "all" if announcement.audience == "all" else "selected"
    notification.target_role = "teacher"
    notification.title = announcement.title
    notification.message = announcement.message
    notification.show_popup = announcement.show_popup
    notification.send_push = announcement.send_device
    notification.is_active = announcement.is_active
    notification.repeat_policy = announcement.repeat_policy or "visit"
    notification.reopen_on_edit = announcement.reopen_on_edit
    notification.revision = int(announcement.revision or 1)
    notification.starts_at = announcement.starts_at
    notification.expires_at = announcement.expires_at
    notification.data_json = json.dumps({"url": "/teacher"}, ensure_ascii=False)
    db.session.flush()
    db.session.query(PortalNotificationTarget).filter_by(notification_id=notification.id).delete(synchronize_session=False)
    if announcement.audience == "selected":
        db.session.add_all(
            PortalNotificationTarget(
                notification_id=notification.id,
                principal_type="teacher",
                principal_id=str(teacher_id),
            )
            for teacher_id in sorted(set(teacher_ids or ()))
        )
    return notification


central_notifications_bp = Blueprint("central_notifications", __name__)


@central_notifications_bp.get("/admin/notifications/recipients")
@login_required
def central_notification_recipients():
    """Search official recipient records for the admin picker."""
    if not _central_admin_allowed():
        abort(403)
    role = str(request.args.get("role") or "").strip().lower()
    search = str(request.args.get("q") or "").strip()[:100]
    level_id = request.args.get("level_id", type=int)
    class_id = request.args.get("class_id", type=int)
    if role == "student" and not class_id:
        recipients = []
    else:
        recipients = _official_recipients(
            role,
            _active_school_id(),
            search=search,
            level_id=level_id,
            class_id=class_id,
        )
    return jsonify({
        "role": role,
        "recipients": recipients,
    })


@central_notifications_bp.get("/admin/notifications/recipient-options")
@login_required
def central_notification_recipient_options():
    if not _central_admin_allowed():
        abort(403)
    role = str(request.args.get("role") or "").strip().lower()
    if role != "student":
        return jsonify({"role": role, "levels": [], "classes": []})
    return jsonify({
        "role": role,
        **_student_recipient_options(
            _active_school_id(),
            level_id=request.args.get("level_id", type=int),
            class_id=request.args.get("class_id", type=int),
        ),
    })


@central_notifications_bp.route("/admin/notifications", methods=["GET", "POST"])
@login_required
def central_notification_admin():
    if not _central_admin_allowed():
        abort(403)
    school_id = _active_school_id()
    allowed_portals = {"all", "teacher", "student", "invigilator", "books", "admin"}
    allowed_audiences = {"all", "role", "selected"}
    if request.method == "POST":
        notification_id = request.form.get("notification_id", type=int)
        portal_scope = str(request.form.get("portal_scope") or "all").strip().lower()
        audience = str(request.form.get("audience") or "all").strip().lower()
        title = str(request.form.get("title") or "").strip()[:180]
        message = str(request.form.get("message") or "").strip()[:5000]
        target_role = str(request.form.get("target_role") or "").strip().lower() or None
        try:
            recipient_payload = json.loads(request.form.get("recipient_payload") or "[]")
        except (TypeError, ValueError):
            recipient_payload = []
        if not isinstance(recipient_payload, list):
            recipient_payload = []
        target_ids = {
            str(item.get("id") or "").strip()
            for item in recipient_payload
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        }
        starts_at = _parse_notification_datetime(request.form.get("starts_at"))
        expires_at = _parse_notification_datetime(request.form.get("expires_at"))
        repeat_policy = str(request.form.get("repeat_policy") or "visit").strip().lower()
        reopen_on_edit = request.form.get("reopen_on_edit") == "on"
        if not title or not message:
            flash("Geli cinwaanka iyo fariinta ogeysiiska.", "danger")
            return redirect(url_for("central_notifications.central_notification_admin"))
        if portal_scope not in allowed_portals or audience not in allowed_audiences:
            flash("Portal-ka ama cidda loo dirayo ma saxna.", "danger")
            return redirect(url_for("central_notifications.central_notification_admin"))
        if starts_at is False or expires_at is False or (starts_at and expires_at and expires_at <= starts_at):
            flash("Waqtiga bilowga ama dhammaadka ma saxna.", "danger")
            return redirect(url_for("central_notifications.central_notification_admin"))
        if audience == "role" and target_role not in _RECIPIENT_ROLES:
            flash("Dooro role sax ah.", "danger")
            return redirect(url_for("central_notifications.central_notification_admin"))
        if portal_scope != "all" and audience in {"role", "selected"} and target_role != portal_scope:
            flash("Portal-ka iyo nooca qofka la doortay waa inay is waafaqaan.", "danger")
            return redirect(url_for("central_notifications.central_notification_admin"))
        if audience == "selected" and target_role not in _RECIPIENT_ROLES:
            flash("Dooro nooca qofka rasmiga ah ee loo dirayo.", "danger")
            return redirect(url_for("central_notifications.central_notification_admin"))
        if audience == "selected":
            valid_ids = _validate_official_recipients(target_role, school_id, target_ids)
            payload_types = {
                str(item.get("type") or "").strip().lower()
                for item in recipient_payload
                if isinstance(item, dict) and str(item.get("id") or "").strip() in valid_ids
            }
            expected_type = _recipient_principal_type(target_role)
            if not valid_ids or payload_types != {expected_type}:
                flash("Dooro ugu yaraan hal qof oo ka mid ah xogta rasmiga ah.", "danger")
                return redirect(url_for("central_notifications.central_notification_admin"))
            target_ids = valid_ids

        if audience != "selected":
            target_ids = set()

        if audience == "selected" and len(target_ids) > 1000:
            flash("Hal ogeysiis kuma dari kartid wax ka badan 1000 qof.", "danger")
            return redirect(url_for("central_notifications.central_notification_admin"))

        notification = db.session.get(PortalNotification, notification_id) if notification_id else None
        if notification is not None and notification.school_id not in {None, school_id}:
            abort(404)
        if notification is None:
            notification = PortalNotification(created_by_id=current_user.id, school_id=school_id)
            db.session.add(notification)
        elif reopen_on_edit:
            notification.revision = int(notification.revision or 1) + 1
        notification.portal_scope = portal_scope
        notification.audience = audience
        notification.target_role = target_role if audience == "role" else None
        notification.title = title
        notification.message = message
        notification.data_json = json.dumps({"url": str(request.form.get("url") or "/").strip()[:500] or "/"})
        notification.show_popup = request.form.get("show_popup") == "on"
        notification.send_push = request.form.get("send_push") == "on"
        notification.is_active = request.form.get("is_active") == "on"
        notification.repeat_policy = repeat_policy if repeat_policy in {"visit", "daily", "once"} else "visit"
        notification.reopen_on_edit = reopen_on_edit
        notification.starts_at = starts_at
        notification.expires_at = expires_at
        db.session.flush()
        db.session.query(PortalNotificationTarget).filter_by(notification_id=notification.id).delete(synchronize_session=False)
        if audience == "selected":
            db.session.add_all(
                PortalNotificationTarget(
                    notification_id=notification.id,
                    principal_type=_recipient_principal_type(target_role),
                    principal_id=principal_id,
                )
                for principal_id in sorted(target_ids)
            )
        if not notification.send_push or not notification.is_active:
            cancel_notification_pushes(notification)
        db.session.commit()
        if notification.send_push and notification.is_active:
            if enqueue_notification_push(notification):
                db.session.commit()
                schedule_push_dispatch()
        flash("Ogeysiiska si guul leh ayaa loo kaydiyey.", "success")
        return redirect(url_for("central_notifications.central_notification_admin"))

    editing_id = request.args.get("edit_id", type=int)
    editing = db.session.get(PortalNotification, editing_id) if editing_id else None
    if editing is not None and editing.school_id not in {None, school_id}:
        abort(404)
    def local_datetime_value(value):
        if not value:
            return ""
        utc_value = value.replace(tzinfo=ZoneInfo("UTC"))
        return utc_value.astimezone(ZoneInfo("Africa/Mogadishu")).strftime("%Y-%m-%dT%H:%M")

    editing_starts_at = local_datetime_value(editing.starts_at if editing else None)
    editing_expires_at = local_datetime_value(editing.expires_at if editing else None)
    editing_url = "/"
    if editing and editing.data_json:
        try:
            editing_url = str(json.loads(editing.data_json).get("url") or "/")
        except (TypeError, ValueError):
            editing_url = "/"
    notifications = PortalNotification.query.filter(
        or_(PortalNotification.school_id == school_id, PortalNotification.school_id.is_(None))
        if school_id is not None else PortalNotification.school_id.is_(None)
    ).order_by(PortalNotification.created_at.desc()).limit(100).all()
    targets = []
    if editing:
        target_rows = PortalNotificationTarget.query.filter_by(notification_id=editing.id).all()
        for row in target_rows:
            role = "admin" if row.principal_type == "user" else row.principal_type
            match = _official_recipient_by_id(role, school_id, row.principal_id)
            targets.append({
                "type": row.principal_type,
                "id": row.principal_id,
                "role": role,
                "label": match["label"] if match else f"ID {row.principal_id}",
                "meta": match["meta"] if match else "Diiwaan hore",
                "level_id": match.get("level_id") if match else None,
                "class_id": match.get("class_id") if match else None,
                "photo_path": match.get("photo_path", "") if match else "",
            })
    return render_template(
        "admin/central_notifications.html",
        notifications=notifications,
        editing=editing,
        editing_targets=targets,
        editing_starts_at=editing_starts_at,
        editing_expires_at=editing_expires_at,
        editing_url=editing_url,
        active_count=sum(1 for item in notifications if item.is_active),
    )


@central_notifications_bp.post("/admin/notifications/<int:notification_id>/delete")
@login_required
def central_notification_delete(notification_id):
    """Delete one notification and its delivery history within the active school."""
    if not _central_admin_allowed():
        abort(403)

    school_id = _active_school_id()
    notification = db.session.get(PortalNotification, notification_id)
    if notification is None or notification.school_id not in {None, school_id}:
        abort(404)

    # Remove dependent rows explicitly because older production databases may
    # not have foreign-key cascades enabled consistently across all engines.
    db.session.query(PortalNotificationTarget).filter_by(
        notification_id=notification.id,
    ).delete(synchronize_session=False)
    db.session.query(PortalNotificationReceipt).filter_by(
        notification_id=notification.id,
    ).delete(synchronize_session=False)
    db.session.query(NotificationPushOutbox).filter_by(
        notification_id=notification.id,
    ).delete(synchronize_session=False)

    # Central teacher announcements are mirrors of the legacy teacher
    # announcement record. Delete that source too so the message cannot return
    # to the teacher portal during the next synchronization.
    if notification.source_type == "teacher_announcement" and notification.source_id:
        from .teacher_notifications import (
            TeacherAnnouncement,
            TeacherAnnouncementDelivery,
            TeacherAnnouncementRead,
            TeacherAnnouncementTarget,
        )

        announcement = db.session.get(TeacherAnnouncement, notification.source_id)
        if announcement is not None and announcement.school_id in {None, school_id}:
            db.session.query(TeacherAnnouncementTarget).filter_by(
                announcement_id=announcement.id,
            ).delete(synchronize_session=False)
            db.session.query(TeacherAnnouncementRead).filter_by(
                announcement_id=announcement.id,
            ).delete(synchronize_session=False)
            db.session.query(TeacherAnnouncementDelivery).filter_by(
                announcement_id=announcement.id,
            ).delete(synchronize_session=False)
            db.session.delete(announcement)

    title = notification.title
    audit("Central Notification Deleted", f"Deleted notification {notification.id}: {title}")
    db.session.delete(notification)
    db.session.commit()
    flash(f'Ogeysiiska "{title}" si guul leh ayaa loo tirtiray.', "success")
    return redirect(url_for("central_notifications.central_notification_admin"))


@central_notifications_bp.get("/notification-sw.js")
def notification_service_worker():
    response = send_from_directory(
        Path(current_app.static_folder) / "js",
        "notification-sw.js",
        mimetype="application/javascript",
        max_age=0,
    )
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-store"
    return response


@central_notifications_bp.get("/notifications/push/config")
def notification_push_config():
    public_key, private_key, subject = _vapid_config()
    return jsonify({
        "enabled": bool(public_key and private_key and subject),
        "public_key": public_key or None,
        "subscription_supported": bool(public_key),
    })


@central_notifications_bp.post("/notifications/push/subscribe")
def subscribe_notification_push():
    payload = request.get_json(silent=True) or {}
    principal = resolve_notification_principal(payload)
    if principal is None:
        return jsonify({"ok": False, "error": "login_required"}), 401
    subscription = payload.get("subscription") if isinstance(payload, dict) else None
    if not isinstance(subscription, dict):
        return jsonify({"ok": False, "error": "subscription_required"}), 400
    endpoint = str(subscription.get("endpoint") or "").strip()
    keys = subscription.get("keys") if isinstance(subscription.get("keys"), dict) else {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    if not endpoint or len(endpoint) > 512 or not p256dh or not auth:
        return jsonify({"ok": False, "error": "invalid_subscription"}), 400
    row = NotificationSubscription.query.filter_by(endpoint=endpoint).first()
    now = datetime.utcnow()
    if row is None:
        row = NotificationSubscription(endpoint=endpoint)
        db.session.add(row)
    row.school_id = principal.school_id
    row.principal_type = principal.principal_type
    row.principal_id = principal.principal_id
    row.portal = principal.portal
    row.p256dh = p256dh
    row.auth = auth
    row.user_agent = request.headers.get("User-Agent", "")[:500]
    row.is_active = True
    row.last_seen_at = now
    db.session.commit()
    active_notifications = PortalNotification.query.filter(
        PortalNotification.is_active.is_(True),
        PortalNotification.send_push.is_(True),
        or_(PortalNotification.starts_at.is_(None), PortalNotification.starts_at <= now),
        or_(PortalNotification.expires_at.is_(None), PortalNotification.expires_at > now),
    ).order_by(PortalNotification.created_at.desc()).limit(25).all()
    queued = sum(
        1
        for notification in active_notifications
        if enqueue_notification_push_for_subscription(notification, row)
    )
    if queued:
        db.session.commit()
        schedule_push_dispatch()
    response = jsonify({"ok": True, "subscription_id": row.id})
    if principal.principal_type == "guest" and not request.cookies.get("sultaan_notification_guest"):
        response.set_cookie(
            "sultaan_notification_guest",
            principal.principal_id,
            max_age=60 * 60 * 24 * 365,
            httponly=True,
            secure=request.is_secure,
            samesite="Lax",
        )
    return response


@central_notifications_bp.delete("/notifications/push/subscribe")
def unsubscribe_notification_push():
    payload = request.get_json(silent=True) or {}
    endpoint = str(payload.get("endpoint") or "").strip()
    principal = resolve_notification_principal(payload)
    if principal is None or not endpoint:
        return jsonify({"ok": False}), 400
    row = NotificationSubscription.query.filter_by(endpoint=endpoint).first()
    if row and row.principal_type == principal.principal_type and row.principal_id == principal.principal_id:
        row.is_active = False
        db.session.commit()
    return jsonify({"ok": True})


@central_notifications_bp.get("/notifications/feed")
def central_notification_feed():
    # ImmutableMultiDict is not a plain dict; preserve the portal scope for
    # anonymous portal surfaces such as books while keeping identity server-side.
    principal = resolve_notification_principal(request.args.to_dict())
    if principal is None:
        return jsonify({"notifications": []})
    now = datetime.utcnow()
    items = PortalNotification.query.filter(
        PortalNotification.is_active.is_(True),
        or_(PortalNotification.starts_at.is_(None), PortalNotification.starts_at <= now),
        or_(PortalNotification.expires_at.is_(None), PortalNotification.expires_at > now),
    ).order_by(PortalNotification.created_at.desc()).limit(25).all()
    visible = [item for item in items if _notification_matches_principal(item, principal)]
    def notification_url(item):
        try:
            return (json.loads(item.data_json or "{}").get("url") if item.data_json else "/") or "/"
        except (TypeError, ValueError):
            return "/"

    return jsonify({
        "notifications": [{
            "id": item.id,
            "title": item.title,
            "message": item.message,
            "show_popup": bool(item.show_popup),
            "send_push": bool(item.send_push),
            "revision": int(item.revision or 1),
            "repeat_policy": item.repeat_policy or "visit",
            "source_type": item.source_type or "central",
            "url": notification_url(item),
            "created_at": (item.created_at or now).replace(tzinfo=None).isoformat() + "Z",
        } for item in visible]
    })


@central_notifications_bp.post("/notifications/<int:notification_id>/event")
def record_central_notification_event(notification_id):
    payload = request.get_json(silent=True) or {}
    principal = resolve_notification_principal(payload)
    if principal is None:
        return jsonify({"ok": False, "error": "login_required"}), 401
    notification = db.session.get(PortalNotification, notification_id)
    if notification is None or not _notification_matches_principal(notification, principal):
        return jsonify({"ok": False}), 404
    event_name = str(payload.get("event") or "").strip().lower()
    if event_name not in {"shown", "read", "dismissed", "closed", "pushed"}:
        return jsonify({"ok": False, "error": "invalid_event"}), 400
    receipt = PortalNotificationReceipt.query.filter_by(
        notification_id=notification.id,
        principal_type=principal.principal_type,
        principal_id=principal.principal_id,
        revision=int(notification.revision or 1),
    ).first()
    if receipt is None:
        receipt = PortalNotificationReceipt(
            notification_id=notification.id,
            principal_type=principal.principal_type,
            principal_id=principal.principal_id,
            revision=int(notification.revision or 1),
        )
        db.session.add(receipt)
    now = datetime.utcnow()
    if event_name == "shown":
        receipt.shown_at = receipt.shown_at or now
    elif event_name == "read":
        receipt.read_at = receipt.read_at or now
    elif event_name == "pushed":
        receipt.pushed_at = receipt.pushed_at or now
    elif event_name == "dismissed":
        receipt.dismissed_at = receipt.dismissed_at or now
        receipt.closed_at = receipt.closed_at or now
    else:
        receipt.closed_at = receipt.closed_at or now
    if payload.get("duration_seconds") is not None:
        try:
            receipt.duration_seconds = max(0, min(int(float(payload["duration_seconds"])), 86400))
        except (TypeError, ValueError):
            pass
    db.session.commit()
    return jsonify({"ok": True})
