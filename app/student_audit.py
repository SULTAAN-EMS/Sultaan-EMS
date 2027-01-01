"""Student Portal activity capture and administrator audit helpers.

The portal is public rather than login-based, so the student code is kept as a
snapshot and the browser session is the activity boundary. Passwords, access
codes and keystrokes are never written to the audit trail.
"""

import json
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta
from time import perf_counter
from zoneinfo import ZoneInfo

from flask import current_app, g, has_request_context, request, session
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from . import db
from .models import AcademicClass, AcademicLevel, AcademicYear, Exam, Student, Subject
from .student_audit_models import StudentAuditEvent, StudentAuditFinding, StudentAuditRun
from .student_identity import find_student_by_code
from .tenant_context import current_school_id


STUDENT_AUDIT_ENDPOINTS = frozenset({
    "public.portal",
    "public.result",
    "public.result_view",
    "public.behavior_reading_view",
    "public.attendance_reading_view",
    "public.print_report",
    "public.download_report",
    "public.download_report_image",
    "public.api_result",
    "public.api_top_students",
    "public.feedback_result_summary",
    "public.feedback_mg_details",
    "public.feedback_subjects",
    "public.get_feedback_signature",
    "public.save_feedback_signature",
    "public.submit_feedback",
    "public.submit_complaint",
    "public.feedback_replies",
    "public.mark_feedback_replies_read",
})

_FEEDBACK_AUDIT_ENDPOINTS = frozenset({
    "public.feedback_result_summary",
    "public.feedback_mg_details",
    "public.feedback_subjects",
    "public.get_feedback_signature",
    "public.save_feedback_signature",
    "public.submit_feedback",
    "public.submit_complaint",
    "public.feedback_replies",
    "public.mark_feedback_replies_read",
})

_AUDIT_TIMEZONE = ZoneInfo("Africa/Mogadishu")
_UTC = ZoneInfo("UTC")
_BROWSER_PATTERNS = (
    ("Edge", r"Edg(?:e|A|iOS)?/"),
    ("Opera", r"(?:OPR|Opera)/"),
    ("Chrome", r"(?:Chrome|CriOS)/"),
    ("Firefox", r"(?:Firefox|FxiOS)/"),
    ("Safari", r"Safari/"),
)


def _request_ip():
    if not has_request_context():
        return ""
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",", 1)[0].strip() or (request.remote_addr or "")


def _client_fingerprint():
    user_agent = (request.headers.get("User-Agent", "") if has_request_context() else "")[:500]
    lower = user_agent.lower()
    if "tablet" in lower or "ipad" in lower:
        device = "tablet"
    elif any(token in lower for token in ("mobile", "android", "iphone", "ipod")):
        device = "mobile"
    else:
        device = "desktop"
    browser = "Other"
    for name, pattern in _BROWSER_PATTERNS:
        if re.search(pattern, user_agent, re.I):
            browser = name
            break
    if "windows" in lower:
        os_name = "Windows"
    elif "android" in lower:
        os_name = "Android"
    elif "iphone" in lower or "ipad" in lower or "ios" in lower:
        os_name = "iOS"
    elif "mac os" in lower or "macintosh" in lower:
        os_name = "macOS"
    elif "linux" in lower:
        os_name = "Linux"
    else:
        os_name = "Other"
    return device, browser, os_name, user_agent


def _network_location():
    if not has_request_context():
        return ""
    city = request.headers.get("X-City") or request.headers.get("CF-IPCity")
    country = request.headers.get("X-Country") or request.headers.get("CF-IPCountry")
    if city and country:
        return f"{city}, {country}"[:160]
    if country:
        return str(country)[:160]
    return "IP location only"


def _gps_number(value, minimum, maximum):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < minimum or number > maximum:
        return None
    return number


def _request_value(key):
    if not has_request_context():
        return None
    return request.values.get(key) or (request.view_args or {}).get(key)


def _normalise_shift(value):
    raw = str(value or "").strip().lower()
    aliases = {
        "morning": "morning",
        "subax": "morning",
        "gelin hore": "morning",
        "afternoon": "afternoon",
        "galab": "afternoon",
        "gelin dambe": "afternoon",
    }
    return aliases.get(raw) if raw else None


def _scope_from_request(scope=None, student=None, resolve_objects=True):
    values = dict(scope or {})
    if has_request_context():
        for key in ("academic_year_id", "exam_id", "level_id", "academic_level_id", "class_id", "subject_id"):
            if values.get(key) in (None, "") and _request_value(key):
                values[key] = _request_value(key)
        if values.get("school_shift") in (None, ""):
            values["school_shift"] = _request_value("school_shift") or _request_value("shift")
    if not values.get("level_id") and values.get("academic_level_id"):
        values["level_id"] = values["academic_level_id"]
    objects = {
        "academic_year": (AcademicYear, "academic_year_id"),
        "exam": (Exam, "exam_id"),
        "level": (AcademicLevel, "level_id"),
        "class": (AcademicClass, "class_id"),
        "subject": (Subject, "subject_id"),
    }
    result = {"school_shift": _normalise_shift(values.get("school_shift"))}
    for label, (model, key) in objects.items():
        raw = values.get(key)
        try:
            object_id = int(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            object_id = None
        row = db.session.get(model, object_id) if resolve_objects and object_id else None
        result[f"{label}_id"] = object_id
        result[f"{label}_name"] = getattr(row, "name", None) if row else None
        if label == "exam" and row and not result.get("academic_year_id"):
            result["academic_year_id"] = row.academic_year_id
            result["academic_year_name"] = row.academic_year.name if row.academic_year else None

    if student and result.get("academic_year_id"):
        cache = getattr(g, "_student_audit_scope_cache", None)
        if cache is None:
            cache = {}
            g._student_audit_scope_cache = cache
        cache_key = (student.id, result["academic_year_id"])
        placement = cache.get(cache_key)
        if placement is None:
            try:
                from .enrollment_service import enrollment_placement_for_student

                placement = enrollment_placement_for_student(student, result["academic_year_id"]) or {}
            except Exception:
                placement = {}
            cache[cache_key] = placement
        if placement:
            result["level_id"] = result.get("level_id") or placement.get("academic_level_id")
            result["class_id"] = result.get("class_id") or placement.get("academic_class_id")
            result["level_name"] = result.get("level_name") or placement.get("level_name")
            result["class_name"] = result.get("class_name") or placement.get("class_name")
            enrollment = placement.get("enrollment")
            placement_shift = placement.get("school_shift")
            if not placement_shift and enrollment and enrollment.academic_year_class:
                placement_shift = enrollment.academic_year_class.school_shift
            result["school_shift"] = result.get("school_shift") or _normalise_shift(placement_shift)
    return result


def _student_from_request():
    if not has_request_context():
        return None

    # Feedback and complaint calls carry a signed result token. Resolve that
    # token before falling back to the browser session so an iframe opened in
    # a fresh tab, or after a session rotation, is still attributed to the
    # correct student in the audit trail.
    if request.endpoint in _FEEDBACK_AUDIT_ENDPOINTS:
        try:
            token = request.args.get("token")
            if not token:
                payload = request.get_json(silent=True) or {}
                token = payload.get("token")
            if token:
                from .routes_public import _feedback_serializer

                signed = _feedback_serializer().loads(str(token), max_age=60 * 60 * 4)
                student_id = int(signed.get("student_id"))
                student = db.session.get(Student, student_id)
                if student:
                    return student
        except Exception:
            # The route itself remains the authority for token validation. A
            # malformed or expired token must never break audit logging.
            pass

    view_args = request.view_args or {}
    code = (
        view_args.get("student_code")
        or request.values.get("student_id")
        or request.values.get("student_code")
        or ""
    ).strip()
    student = find_student_by_code(code) if code else None
    if student:
        return student
    session_student_id = session.get("student_portal_notification_student_id")
    try:
        if session_student_id:
            return db.session.get(Student, int(session_student_id))
    except (TypeError, ValueError):
        pass
    return None


def begin_student_audit_request():
    """Start lightweight request timing for a portal endpoint."""
    if request.endpoint not in STUDENT_AUDIT_ENDPOINTS:
        return
    g._student_audit_started_at = perf_counter()
    g._student_audit_lookup_code = (
        (request.view_args or {}).get("student_code")
        or request.values.get("student_id")
        or request.values.get("student_code")
        or ""
    ).strip()[:80]

    result_portal_endpoint = request.endpoint in {
        "public.portal",
        "public.result",
        "public.result_view",
        "public.api_result",
        "public.behavior_reading_view",
        "public.attendance_reading_view",
        "public.print_report",
        "public.download_report",
        "public.download_report_image",
    }
    # When the global result portal is closed, the request will be rejected by
    # the visibility guard. Skip even the initial student lookup in that case;
    # there is no reason to resolve a student, exam, or enrollment to render a
    # shared closed-state page. The request is still audited as closed below.
    portal_settings = None
    if result_portal_endpoint:
        try:
            from .routes_public import _student_result_portal_is_enabled
            from .services import get_settings

            portal_settings = get_settings()
            if not _student_result_portal_is_enabled(None, None, portal_settings):
                g._student_audit_student = None
                g._student_audit_student_resolved = True
                g._student_result_portal_closed = True
                return
        except Exception:
            # Never let audit optimization change the authoritative visibility
            # decision made by the public route guard.
            pass

    g._student_audit_student = _student_from_request()
    g._student_audit_student_resolved = True
    # An explicitly submitted ID must take precedence over the previous
    # browser session. Otherwise a bad ID could be attached to an old student
    # and incorrectly appear as a successful portal view.
    explicit_student = None
    if request.endpoint == "public.result" and g._student_audit_lookup_code:
        # _student_from_request() already resolved this exact code above.
        # Reuse it instead of issuing the same student lookup a second time.
        explicit_student = g._student_audit_student
        g._student_audit_student = explicit_student
        if explicit_student is None:
            g._student_audit_failure = "student_id"
    if request.endpoint == "public.result" and request.method == "POST" and request.form.get("access_code_form") == "1":
        if explicit_student is None:
            g._student_audit_failure = "student_id"
        else:
            try:
                from .student_portal_access import access_code_record, verify_code

                if not verify_code(access_code_record(explicit_student), request.form.get("access_code")):
                    g._student_audit_failure = "access_code"
            except Exception:
                g._student_audit_failure = "access_code"
    if result_portal_endpoint:
        try:
            # Avoid resolving student/exam/enrollment for a globally closed
            # portal. The visibility guard will make the same authoritative
            # decision, while the audit event still records the closed state.
            from .routes_public import _student_result_portal_is_enabled, _student_result_visibility_context
            settings = portal_settings
            if settings is None:
                from .services import get_settings
                settings = get_settings()
            if _student_result_portal_is_enabled(None, None, settings):
                visibility_student, visibility_exam = _student_result_visibility_context()
                if not _student_result_portal_is_enabled(
                    visibility_student,
                    visibility_exam,
                    settings,
                ):
                    g._student_result_portal_closed = True
        except Exception:
            # Audit capture must never prevent the portal visibility guard from
            # making its own authoritative decision.
            pass
    if g._student_audit_student and not session.get("student_audit_session_id"):
        import secrets

        session["student_audit_session_id"] = secrets.token_urlsafe(18)
        session.modified = True


def _event_descriptor():
    endpoint = request.endpoint or "unknown"
    method = request.method
    if getattr(g, "_student_result_portal_closed", False):
        return "page_visit", "Student result portal closed"
    failure = getattr(g, "_student_audit_failure", None)
    if failure == "student_id":
        return "access_verification", "Student ID not found"
    if failure == "access_code":
        return "access_verification", "Student access code failed"
    if endpoint == "public.portal":
        return "page_visit", "Student Portal opened"
    if endpoint == "public.result" and method == "POST":
        if request.form.get("access_code_form") == "1":
            return "access_verification", "Student access code submitted"
        return "result_lookup", "Student result lookup submitted"
    if endpoint == "public.result":
        return "page_visit", "Student result portal viewed"
    if endpoint == "public.result_view":
        return "result_view", "Published result viewed"
    if endpoint == "public.behavior_reading_view":
        return "behavior_view", "Behavior report viewed"
    if endpoint == "public.attendance_reading_view":
        return "attendance_view", "Attendance report viewed"
    if endpoint == "public.print_report":
        return "report_download", "Result report print view opened"
    if endpoint == "public.download_report":
        return "report_download", "Result PDF downloaded"
    if endpoint == "public.download_report_image":
        return "report_download", "Result PNG downloaded"
    if endpoint == "public.api_result":
        return "api_access", "Result data API accessed"
    if endpoint == "public.api_top_students":
        return "analytics_view", "Top students data viewed"
    if endpoint == "public.submit_feedback":
        return "feedback_action", "Student feedback submitted"
    if endpoint == "public.submit_complaint":
        return "feedback_action", "Student complaint submitted"
    if endpoint == "public.save_feedback_signature":
        return "feedback_action", "Student complaint signature saved"
    if endpoint == "public.mark_feedback_replies_read":
        return "feedback_action", "Student feedback replies marked read"
    if endpoint.startswith("public.feedback_") or endpoint == "public.get_feedback_signature":
        return "api_access", "Feedback widget data viewed"
    return "page_visit", "Student Portal activity"


def finish_student_audit_request(response):
    """Append one page/action event without allowing audit failure to break the portal."""
    if request.endpoint not in STUDENT_AUDIT_ENDPOINTS:
        return response
    student = getattr(g, "_student_audit_student", None)
    if not getattr(g, "_student_audit_student_resolved", False):
        student = _student_from_request()
    event_type, action = _event_descriptor()
    status = "success" if response.status_code < 400 else "failed"
    if getattr(g, "_student_result_portal_closed", False):
        status = "closed"
    if getattr(g, "_student_audit_failure", None):
        status = "failed"
    elif event_type == "access_verification" and response.status_code < 400:
        status = "submitted"
    started_at = getattr(g, "_student_audit_started_at", None)
    duration_ms = int(max(0, (perf_counter() - started_at) * 1000)) if started_at else None
    details = {
        "endpoint": request.endpoint,
        "http_status": response.status_code,
        "exam_id": request.values.get("exam_id") or (request.view_args or {}).get("exam_id"),
        "download": request.args.get("download"),
    }
    submission = getattr(g, "_student_audit_submission", None)
    if submission:
        details.update(submission)
    if not student and getattr(g, "_student_audit_lookup_code", ""):
        details["lookup_code"] = g._student_audit_lookup_code
    try:
        student_audit_event(
            student=student,
            event_type=event_type,
            action=action,
            status=status,
            duration_ms=duration_ms,
            scope={"exam_id": details.get("exam_id")},
            details=json.dumps(details, ensure_ascii=False, separators=(",", ":")),
            commit=True,
        )
    except Exception:
        db.session.rollback()
        current_app.logger.exception("student_audit_event_failed endpoint=%s", request.endpoint)
    return response


def student_audit_event(*, student=None, event_type="action", action="Activity", details="", status=None, duration_ms=None, scope=None, gps=None, commit=False):
    """Create one append-only event. This intentionally never records secrets."""
    device, browser, os_name, user_agent = _client_fingerprint() if has_request_context() else ("unknown", "unknown", "unknown", "")
    scope_values = _scope_from_request(
        scope,
        student=student,
        resolve_objects=not getattr(g, "_student_result_portal_closed", False),
    )
    gps_context = gps or {}
    gps_status = str(gps_context.get("status") or "")[:20] or None
    event = StudentAuditEvent(
        school_id=getattr(student, "school_id", None) or getattr(g, "active_school_id", None) or current_school_id(),
        student_id=getattr(student, "id", None),
        event_type=str(event_type or "action")[:40],
        action=str(action or "Activity")[:160],
        route=(request.path if has_request_context() else "")[:255],
        method=(request.method if has_request_context() else "")[:12],
        status=(str(status)[:32] if status else None),
        duration_ms=max(0, int(duration_ms)) if duration_ms not in (None, "") else None,
        student_code=getattr(student, "student_code", None) or getattr(g, "_student_audit_lookup_code", None),
        student_name=getattr(student, "full_name", None),
        academic_year_id=scope_values["academic_year_id"],
        exam_id=scope_values["exam_id"],
        level_id=scope_values["level_id"],
        class_id=scope_values["class_id"],
        subject_id=scope_values["subject_id"],
        academic_year_name=scope_values["academic_year_name"],
        exam_name=scope_values["exam_name"],
        level_name=scope_values["level_name"],
        class_name=scope_values["class_name"],
        subject_name=scope_values["subject_name"],
        school_shift=scope_values["school_shift"],
        ip_address=_request_ip(),
        location_label=_network_location(),
        gps_status=gps_status,
        gps_latitude=_gps_number(gps_context.get("latitude"), -90, 90),
        gps_longitude=_gps_number(gps_context.get("longitude"), -180, 180),
        gps_accuracy_m=_gps_number(gps_context.get("accuracy_m"), 0, 1_000_000),
        gps_captured_at=datetime.utcnow() if gps_status == "granted" else None,
        gps_source=str(gps_context.get("source") or "browser")[:24] if gps_status else None,
        device_type=device,
        browser=browser,
        os_name=os_name,
        user_agent=user_agent,
        session_id=str(session.get("student_audit_session_id") or "")[:120] if has_request_context() else None,
        details=str(details or "")[:4000],
    )
    db.session.add(event)
    if commit:
        db.session.commit()
    return event


def record_student_gps(student, status, latitude=None, longitude=None, accuracy_m=None, details="", source="browser"):
    normalized = str(status or "unavailable").strip().lower()
    if normalized not in {"granted", "denied", "unavailable", "unsupported", "timeout", "invalid", "error"}:
        normalized = "error"
    gps = {
        "status": normalized,
        "latitude": _gps_number(latitude, -90, 90) if normalized == "granted" else None,
        "longitude": _gps_number(longitude, -180, 180) if normalized == "granted" else None,
        "accuracy_m": _gps_number(accuracy_m, 0, 1_000_000) if normalized == "granted" else None,
        "source": str(source or "browser")[:24],
    }
    if normalized == "granted" and (gps["latitude"] is None or gps["longitude"] is None):
        gps["status"] = "invalid"
    return student_audit_event(
        student=student,
        event_type="gps_permission",
        action="GPS location captured" if gps["status"] == "granted" else "GPS permission result",
        status=gps["status"],
        details=details or f"Browser GPS status: {gps['status']}",
        gps=gps,
        commit=True,
    )


def _date_filter(value, end=False):
    if not value:
        return None
    try:
        parsed = datetime.strptime(str(value), "%Y-%m-%d").replace(tzinfo=_AUDIT_TIMEZONE)
        if end:
            parsed += timedelta(days=1)
        return parsed.astimezone(_UTC).replace(tzinfo=None)
    except ValueError:
        return None


def _int_filter(filters, key):
    try:
        value = int(filters.get(key)) if filters.get(key) else None
        return value if value and value > 0 else None
    except (TypeError, ValueError):
        return None


def student_audit_filters(values):
    result = {}
    for key in ("academic_year_id", "school_shift", "level_id", "class_id", "student_id", "event_type", "action", "device_type", "date_from", "date_to"):
        value = values.get(key, "")
        if value not in (None, ""):
            result[key] = str(value).strip()
    return result


def query_student_audit_events(filters, school_id=None, limit=300):
    query = StudentAuditEvent.query.options(joinedload(StudentAuditEvent.student)).order_by(StudentAuditEvent.created_at.desc())
    if school_id:
        query = query.filter(StudentAuditEvent.school_id == school_id)
    student_id = _int_filter(filters, "student_id")
    academic_year_id = _int_filter(filters, "academic_year_id")
    level_id = _int_filter(filters, "level_id")
    class_id = _int_filter(filters, "class_id")
    if academic_year_id:
        query = query.filter(StudentAuditEvent.academic_year_id == academic_year_id)
    if level_id:
        query = query.filter(StudentAuditEvent.level_id == level_id)
    if class_id:
        query = query.filter(StudentAuditEvent.class_id == class_id)
    if filters.get("school_shift"):
        query = query.filter(StudentAuditEvent.school_shift == _normalise_shift(filters["school_shift"]))
    if student_id:
        query = query.filter(StudentAuditEvent.student_id == student_id)
    if filters.get("event_type"):
        query = query.filter(StudentAuditEvent.event_type == filters["event_type"])
    if filters.get("action"):
        query = query.filter(StudentAuditEvent.action.ilike(f"%{filters['action']}%"))
    if filters.get("device_type"):
        query = query.filter(StudentAuditEvent.device_type == filters["device_type"])
    start = _date_filter(filters.get("date_from"))
    end = _date_filter(filters.get("date_to"), end=True)
    if start:
        query = query.filter(StudentAuditEvent.created_at >= start)
    if end:
        query = query.filter(StudentAuditEvent.created_at < end)
    return query.limit(max(1, min(int(limit or 300), 10_000))).all()


def student_audit_summary(events, run=None):
    student_keys = {event.student_id or f"code:{event.student_code}" for event in events if event.student_id or event.student_code}
    return {
        "events": len(events),
        "students": len(student_keys),
        "page_views": sum(1 for event in events if event.event_type in {"page_visit", "result_view", "behavior_view", "attendance_view"}),
        "failed": sum(1 for event in events if event.status in {"failed", "error"} or (event.status or "").startswith("http_5")),
        "desktop": sum(1 for event in events if event.device_type == "desktop"),
        "mobile": sum(1 for event in events if event.device_type == "mobile"),
        "tablet": sum(1 for event in events if event.device_type == "tablet"),
        "gps_granted": sum(1 for event in events if event.gps_status == "granted"),
        "open_findings": sum(1 for finding in (run.findings if run else []) if finding.status == "open"),
    }


def run_full_student_audit(filters, school_id, actor_id):
    started = perf_counter()
    events = query_student_audit_events(filters, school_id, limit=10_000)
    run = StudentAuditRun(
        school_id=school_id,
        run_by_id=actor_id,
        filters_json=json.dumps(filters, ensure_ascii=False, sort_keys=True),
        total_events=len(events),
        total_students=len({event.student_id or f"code:{event.student_code}" for event in events if event.student_id or event.student_code}),
    )
    db.session.add(run)
    db.session.flush()
    grouped = defaultdict(list)
    for event in events:
        key = event.student_id or f"code:{event.student_code or 'unknown'}"
        grouped[key].append(event)

    def add_finding(severity, category, title, description, student_events=None, expected=None, actual=None, evidence=None):
        first = (student_events or [None])[0]
        finding = StudentAuditFinding(
            audit_run_id=run.id,
            school_id=school_id,
            student_id=first.student_id if first else None,
            severity=severity,
            category=category,
            title=title,
            description=description,
            expected_value=expected,
            actual_value=actual,
            evidence=evidence,
            student_name=first.student_name if first else None,
            student_code=first.student_code if first else None,
        )
        db.session.add(finding)
        return finding

    if not events:
        add_finding("informational", "Usage", "No portal activity in this scope", "Audit-ku ma helin events ku jira filter-ka la doortay.", expected="At least one recorded event", actual="0 events")
    for student_events in grouped.values():
        access_failures = [item for item in student_events if item.event_type == "access_verification" and item.status == "failed"]
        if len(access_failures) >= 3:
            add_finding("high", "Security", "Repeated access verification failures", "Ardaygu wuxuu sameeyey isku-dayo badan oo access-code ah oo fashilmay.", student_events, expected="Fewer than 3 failed attempts", actual=f"{len(access_failures)} failed attempts", evidence="; ".join(item.created_at.isoformat() for item in access_failures[:5]))
        ips = {item.ip_address for item in student_events if item.ip_address}
        if len(ips) >= 3:
            add_finding("medium", "Security", "Multiple network locations", "Hal session/student record waxaa laga arkay IP-yo badan.", student_events, expected="1–2 network locations", actual=f"{len(ips)} IPs", evidence=", ".join(sorted(ips)[:8]))
        slow = [item for item in student_events if (item.duration_ms or 0) >= 3000]
        if slow:
            add_finding("medium", "Performance", "Slow portal requests detected", "Waxaa jira page/API requests ka dheeraaday 3 seconds.", student_events, expected="Under 3000 ms", actual=f"{len(slow)} slow requests", evidence=", ".join(f"{item.action}: {item.duration_ms}ms" for item in slow[:6]))
        devices = {item.device_type for item in student_events if item.device_type}
        if len(devices) > 1:
            add_finding("informational", "Usage", "Portal used from multiple device types", "Ardaygu portalka wuxuu ka isticmaalay in ka badan hal nooc device.", student_events, expected="Single device type", actual=", ".join(sorted(devices)))

    findings = StudentAuditFinding.query.filter_by(audit_run_id=run.id).all()
    weights = {"critical": 30, "high": 20, "medium": 10, "low": 3, "informational": 0}
    counts = defaultdict(int)
    for finding in findings:
        counts[finding.severity] += 1
    penalty = sum(counts[key] * weights[key] for key in counts)
    run.total_findings = len(findings)
    run.critical_count = counts["critical"]
    run.high_count = counts["high"]
    run.medium_count = counts["medium"]
    run.low_count = counts["low"]
    run.informational_count = counts["informational"]
    run.completion_score = max(0, min(100, 100 - penalty))
    run.completed_at = datetime.utcnow()
    run.duration_ms = int((perf_counter() - started) * 1000)
    db.session.commit()
    return run
