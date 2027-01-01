"""Administrator dashboard for the Student Portal full audit."""

from datetime import datetime
from io import BytesIO
import re
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user
from openpyxl import Workbook
from sqlalchemy import case, func, or_
from sqlalchemy.orm import joinedload

from . import db
from .audit import audit
from .permissions import permission_required
from .student_audit import (
    query_student_audit_events,
    run_full_student_audit,
    student_audit_filters,
    student_audit_summary,
)
from .student_audit_models import (
    StudentAuditEvent,
    StudentAuditFinding,
    StudentAuditRun,
    ensure_student_audit_schema,
)
from .models import AcademicClass, AcademicLevel, AcademicYear, AcademicYearClass, AcademicYearLevel, Student, StudentEnrollment
from .tenant_context import current_school_id


student_audit_bp = Blueprint("admin_student_audit", __name__)
AUDIT_TIMEZONE = ZoneInfo("Africa/Mogadishu")
EVENT_TYPES = (
    "page_visit", "result_lookup", "result_view", "behavior_view", "attendance_view",
    "report_download", "access_verification", "api_access", "analytics_view",
    "feedback_action", "gps_permission",
)

DEVICE_LABELS = {
    "desktop": "Desktop",
    "mobile": "Mobile",
    "tablet": "Tablet",
}

DEVICE_VISUALS = {
    "desktop": ("fa-solid fa-desktop", "device-blue"),
    "laptop": ("fa-solid fa-laptop", "device-indigo"),
    "tablet": ("fa-solid fa-tablet-screen-button", "device-purple"),
    "mobile": ("fa-solid fa-mobile-screen-button", "device-emerald"),
}

STATUS_VISUALS = {
    "success": ("fa-solid fa-circle-check", "status-green"),
    "submitted": ("fa-solid fa-paper-plane", "status-blue"),
    "granted": ("fa-solid fa-circle-check", "status-emerald"),
    "approved": ("fa-solid fa-circle-check", "status-emerald"),
    "failed": ("fa-solid fa-circle-xmark", "status-red"),
    "error": ("fa-solid fa-triangle-exclamation", "status-orange"),
    "denied": ("fa-solid fa-ban", "status-red"),
    "timeout": ("fa-solid fa-hourglass-end", "status-amber"),
    "unavailable": ("fa-solid fa-circle-minus", "status-slate"),
    "unsupported": ("fa-solid fa-circle-question", "status-slate"),
    "closed": ("fa-solid fa-lock", "status-amber"),
}

STATUS_LABELS = {
    "closed": "Xiran",
}

EVENT_TYPE_LABELS = {
    "page_visit": "Booqashada bogga",
    "result_lookup": "Raadinta natiijada",
    "result_view": "Daawashada natiijada",
    "behavior_view": "Daawashada anshaxa",
    "attendance_view": "Daawashada xaadirka",
    "report_download": "Soo dejinta warbixinta",
    "access_verification": "Xaqiijinta gelitaanka",
    "api_access": "Helitaanka xogta",
    "analytics_view": "Daawashada falanqaynta",
    "feedback_action": "Falcelinta ardayga",
    "gps_permission": "Oggolaanshaha GPS",
}

ACTION_LABELS = {
    "Student Portal opened": "Portalka ardayda ayaa la furay",
    "Student result portal viewed": "Portalka natiijooyinka ayaa la daawaday",
    "Student result lookup submitted": "Raadinta natiijada ayaa la diray",
    "Student access code submitted": "Lambarka gelitaanka ayaa la gudbiyey",
    "Published result viewed": "Natiijada la daabacay ayaa la daawaday",
    "Result report print view opened": "Aragtida daabacaadda warbixinta ayaa la furay",
    "Result PDF downloaded": "PDF-ga natiijada ayaa la soo dejiyey",
    "GPS location captured": "Goobta GPS-ka ayaa la helay",
    "GPS permission result": "Natiijada oggolaanshaha GPS-ka ayaa la kaydiyey",
    "Student feedback submitted": "Falcelin cusub ayaa la gudbiyey",
    "Student complaint submitted": "Cabasho cusub ayaa la gudbiyey",
    "Student complaint signature saved": "Saxeexa cabashada ayaa la kaydiyey",
    "Student feedback replies marked read": "Jawaabaha feedback-ka waa la akhriyey",
    "Feedback widget data viewed": "Xogta widget-ka feedback-ka ayaa la akhriyey",
    "Student result portal closed": "Portalka natiijooyinka waa xiran yahay",
    "Student ID not found": "Lambarka ardayga lama helin",
    "Student access code failed": "Lambar-sireedku waa khaldan yahay",
}

EVENT_VISUALS = {
    "page_visit": ("fa-solid fa-arrow-up-right-from-square", "tone-blue"),
    "result_lookup": ("fa-solid fa-magnifying-glass", "tone-indigo"),
    "result_view": ("fa-solid fa-eye", "tone-cyan"),
    "behavior_view": ("fa-solid fa-shield-heart", "tone-green"),
    "attendance_view": ("fa-solid fa-calendar-check", "tone-emerald"),
    "report_download": ("fa-solid fa-file-arrow-down", "tone-orange"),
    "access_verification": ("fa-solid fa-key", "tone-purple"),
    "api_access": ("fa-solid fa-code", "tone-slate"),
    "analytics_view": ("fa-solid fa-chart-line", "tone-violet"),
    "feedback_action": ("fa-solid fa-comments", "tone-pink"),
    "gps_permission": ("fa-solid fa-location-dot", "tone-red"),
}

ACTION_VISUALS = {
    "Student Portal opened": ("fa-solid fa-house-chimney", "tone-blue"),
    "Student result portal viewed": ("fa-solid fa-eye", "tone-cyan"),
    "Student result lookup submitted": ("fa-solid fa-paper-plane", "tone-indigo"),
    "Student access code submitted": ("fa-solid fa-unlock-keyhole", "tone-purple"),
    "Published result viewed": ("fa-solid fa-file-circle-check", "tone-green"),
    "Result report print view opened": ("fa-solid fa-print", "tone-orange"),
    "Result PDF downloaded": ("fa-solid fa-download", "tone-amber"),
    "GPS location captured": ("fa-solid fa-location-crosshairs", "tone-red"),
    "GPS permission result": ("fa-solid fa-user-check", "tone-teal"),
    "Student feedback submitted": ("fa-solid fa-paper-plane", "tone-pink"),
    "Student complaint submitted": ("fa-solid fa-flag", "tone-red"),
    "Student complaint signature saved": ("fa-solid fa-signature", "tone-purple"),
    "Student feedback replies marked read": ("fa-solid fa-envelope-open", "tone-cyan"),
    "Feedback widget data viewed": ("fa-solid fa-comments", "tone-pink"),
    "Student result portal closed": ("fa-solid fa-lock", "tone-amber"),
    "Student ID not found": ("fa-solid fa-id-card-clip", "tone-red"),
    "Student access code failed": ("fa-solid fa-key", "tone-red"),
}

_EVENT_FALLBACKS = (
    ("fa-solid fa-bolt", "tone-amber"),
    ("fa-solid fa-circle-info", "tone-slate"),
    ("fa-solid fa-clock-rotate-left", "tone-violet"),
    ("fa-solid fa-shield-halved", "tone-green"),
)
_ACTION_FALLBACKS = (
    ("fa-solid fa-circle-check", "tone-emerald"),
    ("fa-solid fa-arrow-right", "tone-blue"),
    ("fa-solid fa-ellipsis", "tone-slate"),
    ("fa-solid fa-gear", "tone-indigo"),
)


def _normalise_shift(value):
    raw = str(value or "").strip().lower()
    return {"morning": "morning", "subax": "morning", "gelin hore": "morning", "afternoon": "afternoon", "galab": "afternoon", "gelin dambe": "afternoon"}.get(raw)


def _event_type_label(value):
    return EVENT_TYPE_LABELS.get(value, str(value or "Event").replace("_", " ").title())


def _event_action_label(value):
    return ACTION_LABELS.get(value, str(value or "Ficil aan la magacaabin"))


def _device_visual(value):
    key = str(value or "unknown").strip().lower()
    icon, tone = DEVICE_VISUALS.get(key, ("fa-solid fa-circle-question", "device-slate"))
    return {"icon": icon, "tone": tone, "label": DEVICE_LABELS.get(key, key.replace("_", " ").title() or "Unknown")}


def _status_visual(value):
    key = str(value or "unknown").strip().lower()
    icon, tone = STATUS_VISUALS.get(key, ("fa-solid fa-circle-info", "status-blue"))
    return {"icon": icon, "tone": tone, "label": STATUS_LABELS.get(key, str(value or "Unknown").replace("_", " ").title())}


def _student_photo_url(student):
    """Return a short-lived official photo URL for an admin audit row."""
    if not student or not getattr(student, "photo_path", None):
        return ""
    try:
        # Imported lazily because routes_public imports the student audit
        # recorder during application setup.
        from .routes_public import _protected_student_photo_url

        return _protected_student_photo_url(student, context="scan", variant="thumbnail")
    except Exception:
        return ""


def _student_class_label(student, snapshot=None):
    """Prefer the audit-time class, then fall back to official placement."""
    snapshot = str(snapshot or "").strip()
    if snapshot:
        return snapshot
    if not student:
        return ""
    academic_class = getattr(student, "academic_class", None)
    school_class = getattr(student, "school_class", None)
    return getattr(academic_class, "name", None) or getattr(school_class, "name", None) or ""


def _event_visual(event_type, action=None):
    """Return stable event/action icons, including a safe future-event fallback."""
    event_key = str(event_type or "action")
    action_key = str(action or "action")
    event_icon, event_tone = EVENT_VISUALS.get(
        event_key,
        _EVENT_FALLBACKS[sum(ord(char) for char in event_key) % len(_EVENT_FALLBACKS)],
    )
    action_icon, action_tone = ACTION_VISUALS.get(
        action_key,
        _ACTION_FALLBACKS[sum(ord(char) for char in action_key) % len(_ACTION_FALLBACKS)],
    )
    return {
        "event_icon": event_icon,
        "event_tone": event_tone,
        "action_icon": action_icon,
        "action_tone": action_tone,
    }


def _time_label(value, include_seconds=False):
    if value is None:
        return "-"
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo("UTC"))
    local_value = value.astimezone(AUDIT_TIMEZONE)
    clock = local_value.strftime("%I:%M:%S %p" if include_seconds else "%I:%M %p").lstrip("0")
    return f"{local_value.strftime('%b %d, %Y')} {clock} EAT"


def _scoped_run(run_id):
    run = StudentAuditRun.query.filter_by(id=run_id).first() if run_id else None
    if run is None:
        run = StudentAuditRun.query.order_by(StudentAuditRun.created_at.desc()).first()
    school_id = current_school_id()
    if run and school_id and run.school_id not in {None, school_id}:
        return None
    return run


def _scoped_events(filters, limit=300):
    return query_student_audit_events(filters, current_school_id(), limit=limit)


def _positive_int(value):
    try:
        number = int(value)
        return number if number > 0 else None
    except (TypeError, ValueError):
        return None


def _is_placeholder_academic_label(value):
    """Keep test/demo labels out of official audit filter options."""
    normalized = re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()
    return any(token in normalized.split() for token in {"demo", "test", "sample", "dummy", "fixture"})


def _academic_filter_options(filters):
    selected_year_id = _positive_int(filters.get("academic_year_id"))
    selected_level_id = _positive_int(filters.get("level_id"))
    # These filters must come from the active year-scoped academic structure.
    # Querying the legacy level/class tables alone also returns retired/demo
    # records that cannot represent a valid student-portal audit scope.
    academic_years = (
        AcademicYear.query
        .join(AcademicYearLevel, AcademicYearLevel.academic_year_id == AcademicYear.id)
        .filter(
            AcademicYearLevel.is_active.is_(True),
            AcademicYearLevel.legacy_level_id.isnot(None),
        )
        .distinct()
        .order_by(AcademicYear.is_current.desc(), AcademicYear.name.desc())
        .all()
    )

    level_query = (
        AcademicLevel.query
        .join(AcademicYearLevel, AcademicYearLevel.legacy_level_id == AcademicLevel.id)
        .filter(
            AcademicLevel.is_active.is_(True),
            AcademicYearLevel.is_active.is_(True),
        )
        .distinct()
        .order_by(AcademicLevel.sort_order.asc(), AcademicLevel.name.asc())
    )
    if selected_year_id:
        level_query = level_query.filter(AcademicYearLevel.academic_year_id == selected_year_id)
    levels = [level for level in level_query.all() if not _is_placeholder_academic_label(level.name)]

    class_query = (
        AcademicClass.query
        .join(AcademicLevel, AcademicLevel.id == AcademicClass.academic_level_id)
        .join(AcademicYearClass, AcademicYearClass.legacy_class_id == AcademicClass.id)
        .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
        .filter(
            AcademicClass.is_active.is_(True),
            AcademicYearClass.is_active.is_(True),
            AcademicYearLevel.is_active.is_(True),
        )
        # PostgreSQL requires every DISTINCT/ORDER BY expression to be in the
        # select list. Include the level sort key while retaining class objects.
        .with_entities(AcademicClass, AcademicLevel.sort_order.label("_level_sort_order"))
        .distinct()
        .order_by(AcademicLevel.sort_order.asc(), AcademicClass.sort_order.asc(), AcademicClass.name.asc())
    )
    if selected_level_id:
        class_query = class_query.filter(AcademicClass.academic_level_id == selected_level_id)
    if selected_year_id:
        class_query = class_query.filter(AcademicYearLevel.academic_year_id == selected_year_id)
    classes = []
    seen_class_ids = set()
    for school_class, _level_sort_order in class_query.all():
        if school_class.id in seen_class_ids or _is_placeholder_academic_label(school_class.name):
            continue
        seen_class_ids.add(school_class.id)
        classes.append(school_class)
    return academic_years, levels, classes


@student_audit_bp.route("/student-search", methods=["GET"])
@permission_required("students")
def student_search():
    """Search official active student identities without loading the whole roster."""
    query_text = (request.args.get("q") or "").strip()
    if len(query_text) < 2:
        return jsonify(ok=True, students=[])

    query = Student.query.filter(Student.is_active.is_(True)).filter(
        or_(Student.full_name.ilike(f"%{query_text}%"), Student.student_code.ilike(f"%{query_text}%"))
    )
    year_id = _positive_int(request.args.get("academic_year_id"))
    level_id = _positive_int(request.args.get("level_id"))
    class_id = _positive_int(request.args.get("class_id"))
    school_shift = _normalise_shift(request.args.get("school_shift"))
    if year_id or level_id or class_id or school_shift:
        query = (
            query.join(StudentEnrollment, StudentEnrollment.student_id == Student.id)
            .join(AcademicYearLevel, AcademicYearLevel.id == StudentEnrollment.academic_year_level_id)
            .join(AcademicYearClass, AcademicYearClass.id == StudentEnrollment.academic_year_class_id)
            .filter(StudentEnrollment.status.in_(("active", "completed")))
        )
        if year_id:
            query = query.filter(StudentEnrollment.academic_year_id == year_id)
        if level_id:
            query = query.filter(AcademicYearLevel.legacy_level_id == level_id)
        if class_id:
            query = query.filter(AcademicYearClass.legacy_class_id == class_id)
        if school_shift:
            query = query.filter(AcademicYearClass.school_shift == school_shift)
    # Fetch a small buffer before the placeholder guard so demo rows cannot
    # crowd real students out of the autocomplete results.
    students = query.order_by(Student.full_name.asc()).distinct().limit(100).all()
    students = [
        student for student in students
        if not _is_placeholder_academic_label(student.full_name)
        and not _is_placeholder_academic_label(student.student_code)
    ][:20]
    return jsonify(ok=True, students=[
        {"id": student.id, "name": student.full_name, "code": student.student_code}
        for student in students
    ])


@student_audit_bp.route("/", methods=["GET"])
@permission_required("students")
def dashboard():
    ensure_student_audit_schema()
    filters = student_audit_filters(request.args)
    events = _scoped_events(filters)
    run = _scoped_run(request.args.get("run_id", type=int))
    findings = []
    if run:
        findings = (
            StudentAuditFinding.query
            .options(joinedload(StudentAuditFinding.student))
            .filter(StudentAuditFinding.audit_run_id == run.id)
            .order_by(
                case((StudentAuditFinding.status == "open", 0), else_=1),
                case(
                    (StudentAuditFinding.severity == "critical", 0),
                    (StudentAuditFinding.severity == "high", 1),
                    (StudentAuditFinding.severity == "medium", 2),
                    (StudentAuditFinding.severity == "low", 3),
                    else_=4,
                ),
                StudentAuditFinding.id.desc(),
            )
            .limit(300)
            .all()
        )
    school_id = current_school_id()
    event_type_rows = (
        db.session.query(StudentAuditEvent.event_type)
        .filter(StudentAuditEvent.event_type.isnot(None))
        .distinct()
        .order_by(StudentAuditEvent.event_type.asc())
        .all()
    )
    device_query = db.session.query(
        StudentAuditEvent.device_type,
        func.count(StudentAuditEvent.id),
    ).filter(StudentAuditEvent.device_type.isnot(None))
    if school_id:
        device_query = device_query.filter(StudentAuditEvent.school_id == school_id)
    device_counts = {
        device_type: int(count or 0)
        for device_type, count in device_query.group_by(StudentAuditEvent.device_type).all()
    }
    device_values = set(DEVICE_LABELS).union(device_counts)
    devices = [
        (device_type, DEVICE_LABELS.get(device_type, device_type.replace("_", " ").title()), device_counts.get(device_type, 0))
        for device_type in sorted(device_values, key=lambda value: (value not in DEVICE_LABELS, value))
    ]
    runs_query = StudentAuditRun.query.order_by(StudentAuditRun.created_at.desc()).limit(20)
    runs = runs_query.all()
    if school_id:
        runs = [item for item in runs if item.school_id in {None, school_id}]
    academic_years, levels, classes = _academic_filter_options(filters)
    selected_student = None
    selected_student_id = _positive_int(filters.get("student_id"))
    if selected_student_id:
        selected_student = Student.query.filter_by(id=selected_student_id, is_active=True).first()
    return render_template(
        "admin/student_audit.html",
        filters=filters,
        run=run,
        runs=runs,
        findings=findings,
        events=events,
        summary=student_audit_summary(events, run),
        event_types=[row[0] for row in event_type_rows] or list(EVENT_TYPES),
        devices=devices,
        academic_years=academic_years,
        levels=levels,
        classes=classes,
        selected_student=selected_student,
        shift_options=(
            ("morning", "Gelin Hore"),
            ("afternoon", "Gelin Dambe"),
        ),
        event_type_label=_event_type_label,
        event_action_label=_event_action_label,
        event_visual=_event_visual,
        device_visual=_device_visual,
        status_visual=_status_visual,
        student_photo_url=_student_photo_url,
        student_class_label=_student_class_label,
        audit_time_label=_time_label,
        print_mode=request.args.get("print") == "1",
    )


@student_audit_bp.route("/run", methods=["POST"])
@permission_required("students")
def run_audit():
    filters = student_audit_filters(request.form)
    run = run_full_student_audit(filters, current_school_id(), current_user.id)
    audit("Student Portal Full Audit Run", f"Run #{run.id}; findings={run.total_findings}; events={run.total_events}")
    db.session.commit()
    flash(f"Hanti-dhowrka portalka ardayda waa dhammaaday: {run.total_findings} findings ayaa la helay.", "success")
    return redirect(url_for("admin_student_audit.dashboard", run_id=run.id, **filters))


@student_audit_bp.route("/findings/<int:finding_id>/resolve", methods=["POST"])
@permission_required("students")
def resolve_finding(finding_id):
    finding = StudentAuditFinding.query.get_or_404(finding_id)
    school_id = current_school_id()
    if school_id and finding.school_id not in {None, school_id}:
        abort(403)
    finding.status = "resolved"
    finding.resolved_at = datetime.utcnow()
    finding.resolved_by_id = current_user.id
    finding.resolution_note = (request.form.get("resolution_note") or "Resolved by administrator")[:2000]
    db.session.commit()
    flash("Finding-ka ardayga waa la xaliyey.", "success")
    return redirect(url_for("admin_student_audit.dashboard", run_id=finding.audit_run_id))


@student_audit_bp.route("/findings/<int:finding_id>/reopen", methods=["POST"])
@permission_required("students")
def reopen_finding(finding_id):
    finding = StudentAuditFinding.query.get_or_404(finding_id)
    school_id = current_school_id()
    if school_id and finding.school_id not in {None, school_id}:
        abort(403)
    finding.status = "open"
    finding.resolved_at = None
    finding.resolved_by_id = None
    finding.resolution_note = None
    db.session.commit()
    flash("Finding-ka mar kale waa la furay.", "success")
    return redirect(url_for("admin_student_audit.dashboard", run_id=finding.audit_run_id))


@student_audit_bp.route("/export.xlsx")
@permission_required("students")
def export_audit():
    run = _scoped_run(request.args.get("run_id", type=int))
    if not run:
        flash("Student audit run lama helin.", "warning")
        return redirect(url_for("admin_student_audit.dashboard"))
    filters = student_audit_filters(request.args)
    events = _scoped_events(filters, limit=10_000)
    workbook = Workbook()
    summary_sheet = workbook.active
    summary_sheet.title = "Summary"
    summary_sheet.append(["Student Portal Full Audit", ""])
    summary_sheet.append(["Run", run.id])
    summary_sheet.append(["Created", _time_label(run.created_at, include_seconds=True)])
    summary_sheet.append(["Completion", f"{float(run.completion_score or 0):.2f}%"])
    summary_sheet.append(["Events", run.total_events])
    summary_sheet.append(["Students", run.total_students])
    summary_sheet.append(["Findings", run.total_findings])

    findings_sheet = workbook.create_sheet("Findings")
    findings_sheet.append(["Student", "ID", "Category", "Severity", "Status", "Title", "Description", "Evidence"])
    for finding in StudentAuditFinding.query.filter_by(audit_run_id=run.id).order_by(StudentAuditFinding.id.asc()).all():
        findings_sheet.append([
            finding.student_name or "-", finding.student_code or "-", finding.category,
            finding.severity, finding.status, finding.title, finding.description or "", finding.evidence or "",
        ])

    events_sheet = workbook.create_sheet("Events")
    events_sheet.append(["Time", "Student", "ID", "Event", "Action", "Status", "Route", "Device", "Browser", "IP/Location", "GPS", "Duration ms", "Details"])
    for event in events:
        events_sheet.append([
            _time_label(event.created_at, include_seconds=True), event.student_name or "-", event.student_code or "-",
            event.event_type, event.action, event.status or "-", event.route or "-", event.device_type or "-",
            event.browser or "-", f"{event.ip_address or '-'} / {event.location_label or '-'}",
            event.gps_status or "-", event.duration_ms or "-", event.details or "",
        ])
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name=f"student-portal-audit-{run.id}.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
