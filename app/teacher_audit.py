"""Teacher activity capture and full audit reporting helpers.

The event logger is deliberately small and append-only. It records meaningful
actions and page visits, never individual keystrokes or submitted passwords.
"""

import json
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta
from time import perf_counter
from zoneinfo import ZoneInfo

from flask import g, has_request_context, request, session
from flask_login import current_user
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from . import db
from .teacher_audit_models import TeacherAuditEvent, TeacherAuditFinding, TeacherAuditRun
from .models import (
    AcademicClass,
    AcademicLevel,
    AcademicYear,
    Exam,
    Subject,
    Teacher,
    TeacherResultAssignment,
    TeacherResultSubmission,
)


_TEACHER_AUDIT_TIMEZONE = ZoneInfo("Africa/Mogadishu")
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
    """Use trusted proxy headers when supplied; never call a geo API in a request."""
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


def _latest_session_gps(teacher):
    """Return the latest browser GPS decision for this teacher session."""
    if not has_request_context() or not teacher:
        return None
    session_id = str(session.get("teacher_audit_session_id") or "").strip()
    if not session_id:
        return None
    event = (
        TeacherAuditEvent.query
        .filter(
            TeacherAuditEvent.teacher_id == getattr(teacher, "id", None),
            TeacherAuditEvent.session_id == session_id,
            TeacherAuditEvent.gps_status.isnot(None),
        )
        .order_by(TeacherAuditEvent.created_at.desc(), TeacherAuditEvent.id.desc())
        .first()
    )
    if not event:
        return None
    return {
        "status": event.gps_status,
        "latitude": event.gps_latitude,
        "longitude": event.gps_longitude,
        "accuracy_m": event.gps_accuracy_m,
        "captured_at": event.gps_captured_at,
        "source": event.gps_source,
    }


def _lookup_scope(scope=None):
    scope = dict(scope or {})
    if has_request_context():
        for key in ("academic_year_id", "exam_id", "level_id", "academic_level_id", "class_id", "subject_id"):
            if scope.get(key) in (None, "") and request.values.get(key):
                scope[key] = request.values.get(key)
    aliases = {"academic_level_id": "level_id"}
    for source, target in aliases.items():
        if not scope.get(target) and scope.get(source):
            scope[target] = scope[source]
    objects = {
        "academic_year": (AcademicYear, "academic_year_id"),
        "exam": (Exam, "exam_id"),
        "level": (AcademicLevel, "level_id"),
        "class": (AcademicClass, "class_id"),
        "subject": (Subject, "subject_id"),
    }
    values = {}
    for label, (model, key) in objects.items():
        raw = scope.get(key)
        try:
            object_id = int(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            object_id = None
        values[f"{label}_id"] = object_id
        values[f"{label}_name"] = None
        if object_id:
            row = db.session.get(model, object_id)
            values[f"{label}_name"] = getattr(row, "name", None) if row else None
    return values


def teacher_audit_event(
    *,
    teacher=None,
    event_type="action",
    action="Activity",
    details="",
    status=None,
    duration_ms=None,
    scope=None,
    gps=None,
    commit=False,
):
    """Queue one structured audit event in the current transaction."""
    if teacher is None and current_user.is_authenticated:
        teacher = getattr(current_user, "teacher_profile", None)
    device, browser, os_name, user_agent = _client_fingerprint() if has_request_context() else ("unknown", "unknown", "unknown", "")
    scope_values = _lookup_scope(scope)
    gps_context = gps if gps is not None else _latest_session_gps(teacher)
    gps_context = gps_context or {}
    gps_status = str(gps_context.get("status") or "")[:20] or None
    gps_latitude = _gps_number(gps_context.get("latitude"), -90, 90)
    gps_longitude = _gps_number(gps_context.get("longitude"), -180, 180)
    gps_accuracy_m = _gps_number(gps_context.get("accuracy_m"), 0, 1000000)
    gps_captured_at = gps_context.get("captured_at") or (datetime.utcnow() if gps_status == "granted" else None)
    event = TeacherAuditEvent(
        school_id=getattr(teacher, "school_id", None) or getattr(g, "active_school_id", None),
        teacher_id=getattr(teacher, "id", None),
        actor_user_id=getattr(current_user, "id", None) if current_user.is_authenticated else None,
        event_type=str(event_type or "action")[:40],
        action=str(action or "Activity")[:140],
        route=(request.path if has_request_context() else "")[:255],
        method=(request.method if has_request_context() else "")[:12],
        status=(str(status)[:32] if status else None),
        duration_ms=max(0, int(duration_ms)) if duration_ms not in (None, "") else None,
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
        ip_address=_request_ip(),
        location_label=_network_location(),
        gps_status=gps_status,
        gps_latitude=gps_latitude,
        gps_longitude=gps_longitude,
        gps_accuracy_m=gps_accuracy_m,
        gps_captured_at=gps_captured_at,
        gps_source=str(gps_context.get("source") or "browser")[:24] if gps_status else None,
        device_type=device,
        browser=browser,
        os_name=os_name,
        user_agent=user_agent,
        session_id=str(session.get("teacher_audit_session_id") or "")[:120] if has_request_context() else None,
        details=str(details or "")[:4000],
    )
    db.session.add(event)
    if commit:
        db.session.commit()
    return event


def record_teacher_gps(teacher, status, latitude=None, longitude=None, accuracy_m=None, details="", source="browser"):
    """Persist one browser GPS permission/capture result for this session."""
    normalized_status = str(status or "unavailable").strip().lower()
    if normalized_status not in {"granted", "denied", "unavailable", "unsupported", "timeout", "invalid", "error"}:
        normalized_status = "error"
    gps = {
        "status": normalized_status,
        "latitude": _gps_number(latitude, -90, 90) if normalized_status == "granted" else None,
        "longitude": _gps_number(longitude, -180, 180) if normalized_status == "granted" else None,
        "accuracy_m": _gps_number(accuracy_m, 0, 1000000) if normalized_status == "granted" else None,
        "captured_at": datetime.utcnow() if normalized_status == "granted" else None,
        "source": str(source or "browser")[:24],
    }
    if normalized_status == "granted" and (gps["latitude"] is None or gps["longitude"] is None):
        normalized_status = "invalid"
        gps["status"] = normalized_status
    return teacher_audit_event(
        teacher=teacher,
        event_type="gps_permission",
        action="GPS location captured" if normalized_status == "granted" else "GPS permission result",
        status=normalized_status,
        details=details or f"Browser GPS status: {normalized_status}",
        gps=gps,
        commit=True,
    )


def record_failed_teacher_login(username, reason="Invalid credentials"):
    return teacher_audit_event(
        event_type="failed_login",
        action="Login failed",
        status="failed",
        details=f"Username: {str(username or '')[:120]}; Reason: {str(reason or '')[:240]}",
        commit=False,
    )


def record_teacher_page_exit(teacher, duration_ms, page=None):
    return teacher_audit_event(
        teacher=teacher,
        event_type="page_exit",
        action="Page closed",
        status="completed",
        duration_ms=duration_ms,
        details=f"Page: {str(page or (request.path if has_request_context() else ''))[:240]}",
        commit=True,
    )


def _filters_from_values(values):
    result = {}
    for key in ("teacher_id", "event_type", "action", "academic_year_id", "exam_id", "level_id", "class_id", "subject_id", "device_type", "date_from", "date_to"):
        value = values.get(key, "")
        if value not in (None, ""):
            result[key] = str(value).strip()
    return result


def _int_filter(filters, key):
    try:
        value = int(filters.get(key)) if filters.get(key) else None
        return value if value and value > 0 else None
    except (TypeError, ValueError):
        return None


def _date_filter(value, end=False):
    if not value:
        return None
    try:
        parsed = datetime.strptime(str(value), "%Y-%m-%d").replace(tzinfo=_TEACHER_AUDIT_TIMEZONE)
        if end:
            parsed += timedelta(days=1)
        return parsed.astimezone(_UTC).replace(tzinfo=None)
    except ValueError:
        return None


def query_teacher_audit_events(filters, school_id, limit=250):
    # The audit table renders teacher details twice (performance and activity).
    # Eager-load the relationship so a busy audit page does not issue one query
    # per event while Jinja builds the response.
    query = TeacherAuditEvent.query.options(
        joinedload(TeacherAuditEvent.teacher).joinedload(Teacher.user),
    ).order_by(TeacherAuditEvent.created_at.desc())
    if school_id:
        query = query.filter(TeacherAuditEvent.school_id == school_id)
    for key, column in (
        ("teacher_id", TeacherAuditEvent.teacher_id),
        ("academic_year_id", TeacherAuditEvent.academic_year_id),
        ("exam_id", TeacherAuditEvent.exam_id),
        ("level_id", TeacherAuditEvent.level_id),
        ("class_id", TeacherAuditEvent.class_id),
        ("subject_id", TeacherAuditEvent.subject_id),
    ):
        value = _int_filter(filters, key)
        if value:
            query = query.filter(column == value)
    if filters.get("event_type"):
        query = query.filter(TeacherAuditEvent.event_type == filters["event_type"])
    if filters.get("action"):
        query = query.filter(TeacherAuditEvent.action.ilike(f"%{filters['action']}%"))
    if filters.get("device_type"):
        query = query.filter(TeacherAuditEvent.device_type == filters["device_type"])
    start = _date_filter(filters.get("date_from"))
    end = _date_filter(filters.get("date_to"), end=True)
    if start:
        query = query.filter(TeacherAuditEvent.created_at >= start)
    if end:
        query = query.filter(TeacherAuditEvent.created_at < end)
    return query.limit(limit).all()


def teacher_performance_from_events(events):
    grouped = defaultdict(lambda: {"teacher": "Unknown", "code": "", "photo_path": "", "events": 0, "logins": 0, "actions": 0, "last_seen": None})
    for event in events:
        key = event.teacher_id or f"unknown:{event.id}"
        row = grouped[key]
        row["teacher"] = event.teacher.full_name if event.teacher else (event.details or "Unknown")[:80]
        row["code"] = event.teacher.teacher_code if event.teacher else ""
        row["photo_path"] = event.teacher.photo_path if event.teacher else ""
        row["events"] += 1
        if event.event_type == "login":
            row["logins"] += 1
        if event.event_type in {"action", "page_exit"}:
            row["actions"] += 1
        row["last_seen"] = max(row["last_seen"], event.created_at) if row["last_seen"] else event.created_at
    return sorted(grouped.values(), key=lambda row: (row["last_seen"] or datetime.min), reverse=True)[:100]


def run_full_teacher_audit(filters, school_id, actor_id):
    started = perf_counter()
    filters = _filters_from_values(filters)
    run = TeacherAuditRun(
        school_id=school_id,
        run_by_id=actor_id,
        status="running",
        filters_json=json.dumps(filters, ensure_ascii=True),
    )
    db.session.add(run)
    db.session.flush()

    query = TeacherResultAssignment.query.options(
        joinedload(TeacherResultAssignment.teacher),
        joinedload(TeacherResultAssignment.academic_year),
        joinedload(TeacherResultAssignment.exam),
        joinedload(TeacherResultAssignment.school_class),
        joinedload(TeacherResultAssignment.subject),
        joinedload(TeacherResultAssignment.submissions).selectinload(TeacherResultSubmission.marks),
    )
    if school_id:
        query = query.filter(TeacherResultAssignment.school_id == school_id)
    for key, column in (
        ("teacher_id", TeacherResultAssignment.teacher_id),
        ("academic_year_id", TeacherResultAssignment.academic_year_id),
        ("exam_id", TeacherResultAssignment.exam_id),
        ("class_id", TeacherResultAssignment.class_id),
        ("subject_id", TeacherResultAssignment.subject_id),
    ):
        value = _int_filter(filters, key)
        if value:
            query = query.filter(column == value)
    level_id = _int_filter(filters, "level_id")
    if level_id:
        query = query.join(AcademicClass, TeacherResultAssignment.class_id == AcademicClass.id).filter(
            AcademicClass.academic_level_id == level_id
        )
    assignments = query.order_by(TeacherResultAssignment.id.asc()).all()
    run.total_assignments = len(assignments)
    findings = []
    submitted = drafts = missing = 0
    now = datetime.utcnow()
    for assignment in assignments:
        submission = assignment.submissions[0] if assignment.submissions else None
        status = submission.status if submission else "missing"
        if status in {"submitted", "approved"}:
            submitted += 1
        elif status in {"draft", "reopened"}:
            drafts += 1
        else:
            missing += 1
        teacher = assignment.teacher
        names = {
            "teacher_name": teacher.full_name if teacher else "Unknown",
            "teacher_code": teacher.teacher_code if teacher else "",
            "academic_year_name": assignment.academic_year.name if assignment.academic_year else "",
            "exam_name": assignment.exam.name if assignment.exam else "",
            "class_name": assignment.school_class.name if assignment.school_class else "",
            "subject_name": assignment.subject.name if assignment.subject else "",
        }
        if not submission:
            findings.append(TeacherAuditFinding(
                run=run, school_id=school_id, teacher_id=assignment.teacher_id, assignment_id=assignment.id,
                severity="critical" if assignment.deadline_at and assignment.deadline_at < now else "high",
                category="Results completion", status="open", title="Natiijo lama bilaabin",
                description="Assignment-ku wuu jiraa, laakiin submission natiijo ah lama helin.",
                expected_value="Submission la gudbiyey", actual_value="Missing",
                evidence=f"Assignment #{assignment.id}; active={assignment.is_active}", **names,
            ))
        elif status in {"submitted", "approved"} and not submission.marks:
            findings.append(TeacherAuditFinding(
                run=run, school_id=school_id, teacher_id=assignment.teacher_id, assignment_id=assignment.id,
                severity="critical", category="Data consistency", status="open", title="Submission aan lahayn marks",
                description="Submission-ku wuxuu leeyahay status gudbin/ansixin, laakiin mark rows lama helin.",
                expected_value="Student marks", actual_value="0 marks", evidence=f"Submission #{submission.id}", **names,
            ))
        elif status in {"submitted", "approved"}:
            missing_mark_rows = sum(1 for mark in submission.marks if mark.score is None and str(mark.status or "").lower() not in {"absent", "excused", "sick", "emergency", "not_applicable"})
            if missing_mark_rows:
                findings.append(TeacherAuditFinding(
                    run=run, school_id=school_id, teacher_id=assignment.teacher_id, assignment_id=assignment.id,
                    severity="high", category="Results completion", status="open", title="Marks ardayeed ayaa ka maqan",
                    description="Submission-ku waa la gudbiyey, laakiin rows qaar score iyo attendance-status la aqoonsan karo ma leh.",
                    expected_value="0 missing rows", actual_value=f"{missing_mark_rows} missing rows",
                    evidence=f"Submission #{submission.id}", **names,
                ))
        elif status == "draft":
            findings.append(TeacherAuditFinding(
                run=run, school_id=school_id, teacher_id=assignment.teacher_id, assignment_id=assignment.id,
                severity="high", category="Workflow", status="open", title="Natiijo draft ah ayaa harsan",
                description="Macallinku wuu bilaabay gelinta, laakiin weli ma gudbin.",
                expected_value="Submitted/approved", actual_value="Draft", evidence=f"Submission #{submission.id}", **names,
            ))
        elif status == "reopened":
            findings.append(TeacherAuditFinding(
                run=run, school_id=school_id, teacher_id=assignment.teacher_id, assignment_id=assignment.id,
                severity="medium", category="Workflow", status="open", title="Natiijo dib loo furay",
                description="Submission hore loo gudbiyey ayaa dib loo furay; hubi sababta iyo ansixinta.",
                expected_value="Approved", actual_value="Reopened", evidence=f"Submission #{submission.id}", **names,
            ))
        if assignment.is_active and assignment.deadline_at and assignment.deadline_at < now and status not in {"approved", "submitted"}:
            findings.append(TeacherAuditFinding(
                run=run, school_id=school_id, teacher_id=assignment.teacher_id, assignment_id=assignment.id,
                severity="medium", category="Assignment", status="open", title="Assignment dhacay",
                description="Waqtigii assignment-ka wuu dhammaaday, laakiin hawshu weli ma dhammaystirna.",
                expected_value="Completed before deadline", actual_value=assignment.deadline_at.strftime("%Y-%m-%d %H:%M"),
                evidence=f"Assignment #{assignment.id}", **names,
            ))

    duplicate_groups = defaultdict(list)
    all_assignments = TeacherResultAssignment.query.options(
        joinedload(TeacherResultAssignment.teacher),
        joinedload(TeacherResultAssignment.academic_year),
        joinedload(TeacherResultAssignment.exam),
        joinedload(TeacherResultAssignment.school_class),
        joinedload(TeacherResultAssignment.subject),
    ).filter(
        TeacherResultAssignment.school_id == school_id if school_id else True
    ).all()
    for assignment in all_assignments:
        duplicate_groups[(assignment.teacher_id, assignment.academic_year_id, assignment.exam_id, assignment.class_id, assignment.subject_id)].append(assignment)
    for key, rows in duplicate_groups.items():
        if len(rows) > 1:
            assignment = rows[0]
            findings.append(TeacherAuditFinding(
                run=run, school_id=school_id, teacher_id=assignment.teacher_id, assignment_id=assignment.id,
                severity="medium", category="Assignment", status="open", title="Assignment duplicate ah ayaa jira",
                description="Scope isku mid ah wuxuu leeyahay in ka badan hal assignment record.",
                expected_value="1 assignment", actual_value=f"{len(rows)} records", evidence="IDs: " + ", ".join(str(row.id) for row in rows),
                teacher_name=assignment.teacher.full_name if assignment.teacher else "Unknown",
                teacher_code=assignment.teacher.teacher_code if assignment.teacher else "",
                academic_year_name=assignment.academic_year.name if assignment.academic_year else "",
                exam_name=assignment.exam.name if assignment.exam else "",
                class_name=assignment.school_class.name if assignment.school_class else "",
                subject_name=assignment.subject.name if assignment.subject else "",
            ))

    run.submitted_count = submitted
    run.draft_count = drafts
    run.missing_count = missing
    run.total_findings = len(findings)
    counts = defaultdict(int)
    for finding in findings:
        counts[finding.severity] += 1
        db.session.add(finding)
    complete = submitted + (drafts if not assignments else 0)
    run.completion_score = round((submitted / len(assignments) * 100) if assignments else 100, 2)
    run.critical_count = counts["critical"]
    run.high_count = counts["high"]
    run.medium_count = counts["medium"]
    run.low_count = counts["low"]
    run.informational_count = counts["informational"]
    run.status = "completed"
    run.completed_at = datetime.utcnow()
    run.duration_ms = int((perf_counter() - started) * 1000)
    db.session.commit()
    return run


def audit_summary(run=None, events=None):
    return {
        "completion": float(run.completion_score or 0) if run else 0,
        "assignments": run.total_assignments if run else 0,
        "submitted": run.submitted_count if run else 0,
        "draft": run.draft_count if run else 0,
        "missing": run.missing_count if run else 0,
        "findings": run.total_findings if run else 0,
        "critical": run.critical_count if run else 0,
        "high": run.high_count if run else 0,
        "medium": run.medium_count if run else 0,
        "events": len(events or []),
    }
