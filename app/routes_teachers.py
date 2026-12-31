from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, current_app, flash, jsonify, make_response, redirect, render_template, request, send_file, session, url_for
from flask_login import current_user, login_required
from openpyxl import Workbook
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import joinedload, selectinload

from . import db
from .audit import audit
from .cloudinary_service import upload_image
from .enrollment_service import EnrollmentValidationError
from .models import AcademicClass, AcademicLevel, AcademicSection, AcademicYear, AcademicYearClass, AcademicYearClassSubjectExclusion, AcademicYearLevel, AcademicYearSubject, ClubTeam, ClubTeamLeaderAssignment, ClubTeamMembership, Exam, Result, Setting, Student, StudentClub, StudentEnrollment, Subject, Teacher, TeacherActivity, TeacherResultAssignment, TeacherResultEvent, TeacherResultMark, TeacherResultMarkRevision, TeacherResultMissingMarkReport, TeacherResultSubmission, User
from .permissions import enforce_endpoint_permission, permission_required
from .security import ALLOWED_PHOTOS, allowed_file
from .teacher_services import (
    TEACHER_PERMISSIONS,
    create_or_update_teacher_user,
    default_teacher_username,
    generate_teacher_code,
    get_teacher_settings,
    log_teacher_activity,
    parse_teacher_form_dates,
    seed_teacher_settings,
    set_teacher_permissions,
    teacher_activity_summary,
    teacher_list_query,
    teacher_performance_data,
    teacher_permission_set,
)
from .routes_advanced_results import stored_asset_url, students_for_scope_query, _year_scope_ids_from_legacy
from .academic_hierarchy import is_year_subject_available_for_class
from .services import resolve_subject_max_score
from .teacher_result_history import record_teacher_result_event
from .teacher_audit import audit_summary, query_teacher_audit_events, run_full_teacher_audit, teacher_performance_from_events
from .teacher_audit_models import TeacherAuditFinding, TeacherAuditRun
from .exam_attendance_guard import exam_attendance_for_students
from .tenant_context import current_school_id
from .teacher_notifications import (
    TeacherAnnouncement,
    TeacherAnnouncementDelivery,
    TeacherAnnouncementRead,
    TeacherAnnouncementTarget,
)
from .central_notifications import (
    NotificationPushOutbox,
    PortalNotification,
    PortalNotificationReceipt,
    PortalNotificationTarget,
    cancel_notification_pushes,
    enqueue_notification_push,
    schedule_push_dispatch,
    upsert_teacher_announcement_notification,
)

teachers_bp = Blueprint("admin_teachers", __name__)

ADMIN_TEACHER_RESULT_SCOPE_SESSION_KEY = "admin_teacher_result_entry_scope"
TEACHER_AUDIT_FILTER_SESSION_KEY = "admin_teacher_audit_filters"
TEACHER_AUDIT_FILTER_KEYS = (
    "teacher_id", "event_type", "action", "academic_year_id", "exam_id",
    "level_id", "class_id", "subject_id", "device_type", "date_from", "date_to",
)

TEACHER_AUDIT_TIMEZONE = ZoneInfo("Africa/Mogadishu")


def _teacher_audit_time_label(value, include_seconds=False):
    """Render audit timestamps in the school's local 12-hour clock."""
    if value is None:
        return "-"
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo("UTC"))
    local_value = value.astimezone(TEACHER_AUDIT_TIMEZONE)
    clock_format = "%I:%M:%S %p" if include_seconds else "%I:%M %p"
    clock = local_value.strftime(clock_format).lstrip("0")
    return f"{local_value.strftime('%b %d, %Y')} {clock} EAT"


def _safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _teacher_list_return_url(value):
    fallback = url_for("admin_teachers.teacher_list")
    if not value or "\\" in value or any(ord(char) < 32 for char in value):
        return fallback
    try:
        parsed = urlsplit(value)
    except ValueError:
        return fallback
    if parsed.scheme or parsed.netloc or parsed.path != fallback:
        return fallback
    return value


def _submission_time_label(submitted_at):
    if submitted_at is None:
        return None
    if submitted_at.tzinfo is None:
        submitted_at = submitted_at.replace(tzinfo=ZoneInfo("UTC"))
    local_time = submitted_at.astimezone(ZoneInfo("Africa/Mogadishu"))
    weekdays = ("Isniin", "Talaado", "Arbaca", "Khamiis", "Jimco", "Sabti", "Axad")
    months = (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    )
    return (
        f"{weekdays[local_time.weekday()]}, {months[local_time.month - 1]} "
        f"{local_time.day}, {local_time.year} {local_time.strftime('%I:%M %p')} EAT"
    )


RESULT_EVENT_LABELS = {
    "assignment_created": "Xilsaaris la sameeyey",
    "assignment_updated": "Xilsaaris la cusboonaysiiyey",
    "assignment_paused": "Xilsaaris la hakiyey",
    "assignment_activated": "Xilsaaris dib loo hawlgeliyey",
    "assignment_deleted": "Xilsaaris kayd ahaan loo tirtiray",
    "assignment_restored": "Xilsaaris dib loo soo celiyey",
    "draft_saved": "Qabyo la kaydiyey",
    "submitted": "Natiijo loo gudbiyey maamulka",
    "resubmitted": "Natiijo dib loo gudbiyey",
    "approved": "La ansixiyey oo la daabacay",
    "partially_approved": "Qayb ahaan la ansixiyey",
    "returned_for_correction": "Sixitaan loo celiyey",
    "student_mark_returned_for_correction": "Hal arday sixitaan loo celiyey",
    "missing_mark_reported": "Sababta dhibcaha maqan la gudbiyey",
    "missing_mark_report_updated": "Sababta dhibcaha maqan la cusboonaysiiyey",
    "missing_mark_resolved": "Dhibic ayaa lagu xalliyey warbixinta maqan",
    "missing_mark_reopened": "Warbixinta dhibcaha maqan dib loo furay",
    "baseline": "Xaaladdii hore ee la diiwaangeliyey",
}
RESULT_STATUS_LABELS = {
    "draft": "Qabyo",
    "submitted": "Sugaysa dib-u-eegis",
    "approved": "La ansixiyey",
    "reopened": "Sixitaan loo furay",
    "active": "Firfircoon",
    "paused": "La hakiyey",
    "deleted": "La tirtiray (kayd ah)",
}
RESULT_EVENT_ICONS = {
    "assignment_created": "fa-circle-plus",
    "assignment_updated": "fa-sliders",
    "assignment_paused": "fa-pause",
    "assignment_activated": "fa-play",
    "assignment_deleted": "fa-trash-can",
    "assignment_restored": "fa-trash-arrow-up",
    "draft_saved": "fa-floppy-disk",
    "submitted": "fa-paper-plane",
    "resubmitted": "fa-rotate",
    "approved": "fa-circle-check",
    "partially_approved": "fa-circle-half-stroke",
    "returned_for_correction": "fa-rotate-left",
    "student_mark_returned_for_correction": "fa-user-pen",
    "missing_mark_reported": "fa-clipboard-question",
    "missing_mark_report_updated": "fa-pen-to-square",
    "missing_mark_resolved": "fa-circle-check",
    "missing_mark_reopened": "fa-rotate-left",
    "baseline": "fa-clock-rotate-left",
}


def _teacher_result_history_query():
    filters = {
        "q": request.args.get("q", "").strip()[:120],
        "teacher": request.args.get("teacher", "").strip()[:150],
        "year": request.args.get("year", "").strip()[:40],
        "exam": request.args.get("exam", "").strip()[:150],
        "event_type": request.args.get("event_type", "").strip(),
        "from_date": request.args.get("from_date", "").strip(),
        "to_date": request.args.get("to_date", "").strip(),
    }
    if filters["event_type"] not in RESULT_EVENT_LABELS:
        filters["event_type"] = ""

    query = TeacherResultEvent.query
    if filters["teacher"]:
        query = query.filter(TeacherResultEvent.teacher_name == filters["teacher"])
    if filters["year"]:
        query = query.filter(TeacherResultEvent.academic_year_name == filters["year"])
    if filters["exam"]:
        query = query.filter(TeacherResultEvent.exam_name == filters["exam"])
    if filters["event_type"]:
        query = query.filter(TeacherResultEvent.event_type == filters["event_type"])
    if filters["q"]:
        pattern = f"%{filters['q']}%"
        query = query.filter(or_(
            TeacherResultEvent.teacher_name.ilike(pattern),
            TeacherResultEvent.teacher_code.ilike(pattern),
            TeacherResultEvent.actor_name.ilike(pattern),
            TeacherResultEvent.exam_name.ilike(pattern),
            TeacherResultEvent.class_name.ilike(pattern),
            TeacherResultEvent.subject_name.ilike(pattern),
            TeacherResultEvent.note.ilike(pattern),
        ))

    date_error = None
    timezone = ZoneInfo("Africa/Mogadishu")
    for key, is_end in (("from_date", False), ("to_date", True)):
        raw_value = filters[key]
        if not raw_value:
            continue
        try:
            parsed = date.fromisoformat(raw_value)
        except ValueError:
            date_error = "Taariikhda shaandhaynta sax ma aha."
            continue
        boundary_date = parsed + timedelta(days=1) if is_end else parsed
        boundary = datetime.combine(boundary_date, time.min, tzinfo=timezone).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        query = query.filter(
            TeacherResultEvent.created_at < boundary if is_end else TeacherResultEvent.created_at >= boundary
        )
    return query, filters, date_error


def _teacher_profile_scopes(teacher):
    """Build teacher profile choices from the current year's configured catalog."""
    years = AcademicYear.query.order_by(AcademicYear.is_current.desc(), AcademicYear.name.desc()).all()
    year = next((item for item in years if item.is_current), years[0] if years else None)
    year_levels = []
    if year:
        year_levels = (
            AcademicYearLevel.query
            .filter_by(academic_year_id=year.id, is_active=True)
            .order_by(AcademicYearLevel.sort_order, AcademicYearLevel.name)
            .all()
        )
        year_levels = [
            item for item in year_levels
            if item.legacy_level and item.legacy_level.is_active
        ]

    groups = []
    current_level_ids = set()
    current_class_ids = set()
    current_section_ids = set()
    current_subject_ids = set()
    level_groups = {}

    for year_level in year_levels:
        level = year_level.legacy_level
        level_id = level.id
        current_level_ids.add(level_id)
        group = level_groups.get(level_id)
        if group is None:
            group = {
                "level": level,
                "label": year_level.name,
                "is_legacy": False,
                "classes": [],
                "subjects": [],
            }
            level_groups[level_id] = group
            groups.append(group)

        year_classes = (
            AcademicYearClass.query
            .filter_by(academic_year_level_id=year_level.id, is_active=True)
            .order_by(AcademicYearClass.sort_order, AcademicYearClass.name)
            .all()
        )
        for year_class in year_classes:
            school_class = year_class.legacy_class
            assignable = bool(
                school_class and school_class.is_active
                and school_class.academic_level_id == level_id
            )
            if assignable:
                current_class_ids.add(school_class.id)
            linked_sections = [
                section for section in teacher.sections
                if assignable and section.academic_class_id == school_class.id
            ]
            sections = (
                AcademicSection.query
                .filter(AcademicSection.academic_class_id == school_class.id)
                .filter(db.or_(AcademicSection.is_active.is_(True), AcademicSection.id.in_([s.id for s in linked_sections])))
                .order_by(AcademicSection.sort_order, AcademicSection.name)
                .all()
            ) if assignable else []
            current_section_ids.update(section.id for section in sections if section.is_active)
            group["classes"].append({
                "record": school_class,
                "label": year_class.name,
                "sections": sections,
                "assignable": assignable,
                "is_legacy": False,
                "missing_bridge": school_class is None,
                "inactive_bridge": bool(school_class and not school_class.is_active),
                "wrong_level_bridge": bool(school_class and school_class.academic_level_id != level_id),
            })

        year_subjects = (
            AcademicYearSubject.query
            .filter_by(
                academic_year_id=year.id,
                academic_year_level_id=year_level.id,
                is_active=True,
                subject_kind="exam",
            )
            .order_by(AcademicYearSubject.sort_order, AcademicYearSubject.name)
            .all()
        )
        for year_subject in year_subjects:
            subject = year_subject.legacy_subject
            assignable = bool(
                subject and subject.is_active
                and (subject.academic_level_id is None or subject.academic_level_id == level_id)
            )
            if assignable:
                current_subject_ids.add(subject.id)
            group["subjects"].append({
                "record": subject,
                "label": year_subject.name,
                "assignable": assignable,
                "is_legacy": False,
                "missing_bridge": subject is None,
                "inactive_bridge": bool(subject and not subject.is_active),
                "wrong_level_bridge": bool(
                    subject and subject.academic_level_id not in (None, level_id)
                ),
            })

    linked_level_ids = {item.id for item in teacher.academic_levels}
    linked_class_ids = {item.id for item in teacher.classes}
    linked_section_ids = {item.id for item in teacher.sections}
    linked_subject_ids = {item.id for item in teacher.subjects}
    linked_level_ids.update(item.academic_level_id for item in teacher.classes)
    linked_level_ids.update(item.academic_level_id for item in teacher.subjects if item.academic_level_id)

    # Keep explicitly assigned historic scopes visible while excluding unrelated legacy catalog rows.
    for group in groups:
        level_id = group["level"].id
        known_class_ids = {
            item["record"].id for item in group["classes"] if item["record"]
        }
        for school_class in teacher.classes:
            if school_class.academic_level_id == level_id and school_class.id not in known_class_ids:
                group["classes"].append({
                    "record": school_class,
                    "label": school_class.name,
                    "sections": [section for section in teacher.sections if section.academic_class_id == school_class.id],
                    "assignable": True,
                    "is_legacy": True,
                })
        known_subject_ids = {
            item["record"].id for item in group["subjects"] if item["record"]
        }
        for subject in teacher.subjects:
            if subject.academic_level_id == level_id and subject.id not in known_subject_ids:
                group["subjects"].append({
                    "record": subject,
                    "label": subject.name,
                    "assignable": True,
                    "is_legacy": True,
                })

    historic_level_ids = linked_level_ids - current_level_ids
    for level_id in sorted(historic_level_ids):
        level = db.session.get(AcademicLevel, level_id)
        if not level:
            continue
        historic_classes = [item for item in teacher.classes if item.academic_level_id == level_id]
        historic_subjects = [item for item in teacher.subjects if item.academic_level_id == level_id]
        if not historic_classes and not historic_subjects and level not in teacher.academic_levels:
            continue
        groups.append({
            "level": level,
            "label": level.name,
            "is_legacy": True,
            "classes": [{
                "record": school_class,
                "label": school_class.name,
                "sections": [section for section in teacher.sections if section.academic_class_id == school_class.id],
                "assignable": True,
                "is_legacy": True,
            } for school_class in historic_classes],
            "subjects": [{
                "record": subject,
                "label": subject.name,
                "assignable": True,
                "is_legacy": True,
            } for subject in historic_subjects],
        })

    current_subject_ids.update(
        item["record"].id
        for group in groups if not group["is_legacy"]
        for item in group["subjects"]
        if item["record"] and item["assignable"] and not item["is_legacy"]
    )
    shared_subjects = [
        subject for subject in teacher.subjects
        if subject.academic_level_id is None and subject.id not in current_subject_ids
    ]
    return {
        "year": year,
        "groups": groups,
        "shared_subjects": shared_subjects,
        "linked_level_ids": linked_level_ids,
        "linked_class_ids": linked_class_ids,
        "linked_section_ids": linked_section_ids,
        "linked_subject_ids": linked_subject_ids,
        "current_level_ids": current_level_ids,
        "current_class_ids": current_class_ids,
        "current_section_ids": current_section_ids,
        "current_subject_ids": current_subject_ids,
    }


@teachers_bp.before_request
@login_required
def require_login():
    enforce_endpoint_permission()


def _parse_teacher_announcement_datetime(raw_value):
    """Convert the admin's local datetime input to the app's UTC-naive format."""
    raw_value = (raw_value or "").strip()
    if not raw_value:
        return None
    try:
        value = datetime.fromisoformat(raw_value)
    except ValueError:
        return False
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo("Africa/Mogadishu"))
    return value.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def _teacher_announcement_scope_filter(query, school_id):
    return query.filter(
        TeacherAnnouncement.school_id.is_(None)
        if school_id is None
        else TeacherAnnouncement.school_id == school_id
    )


@teachers_bp.route("/notifications", methods=["GET", "POST"])
def teacher_notifications():
    """Manage school-scoped announcements delivered to the teacher portal."""
    # The current production deployment is single-school.  Keep the nullable
    # scope ready for a later multi-school rollout without requiring its models.
    school_id = current_school_id()

    if request.method == "POST":
        announcement_id = request.form.get("announcement_id", type=int)
        title = request.form.get("title", "").strip()[:180]
        message = request.form.get("message", "").strip()[:5000]
        audience = request.form.get("audience", "all").strip().lower()
        selected_ids = {
            int(value)
            for value in request.form.getlist("teacher_ids")
            if str(value).isdigit()
        }
        starts_at = _parse_teacher_announcement_datetime(request.form.get("starts_at"))
        expires_at = _parse_teacher_announcement_datetime(request.form.get("expires_at"))
        repeat_policy = request.form.get("repeat_policy", "visit").strip().lower()
        reopen_on_edit = request.form.get("reopen_on_edit") == "on"
        if not title or not message:
            flash("Geli cinwaanka iyo fariinta ogeysiiska.", "danger")
            return redirect(url_for("admin_teachers.teacher_notifications"))
        if audience not in {"all", "selected"}:
            flash("Doorashada cidda ogeysiiska loo dirayo ma saxna.", "danger")
            return redirect(url_for("admin_teachers.teacher_notifications"))
        if starts_at is False or expires_at is False:
            flash("Taariikhda bilowga ama dhammaadka ma saxna.", "danger")
            return redirect(url_for("admin_teachers.teacher_notifications"))
        if repeat_policy not in {"visit", "daily", "once"}:
            flash("Habka soo noqnoqoshada ogeysiiska ma saxna.", "danger")
            return redirect(url_for("admin_teachers.teacher_notifications"))
        if starts_at and expires_at and expires_at <= starts_at:
            flash("Waqtiga dhammaadku waa inuu ka dambeeyaa waqtiga bilowga.", "danger")
            return redirect(url_for("admin_teachers.teacher_notifications"))

        active_teachers = Teacher.query.filter(
            Teacher.is_active.is_(True),
            Teacher.employment_status == "Active",
        ).all()
        active_by_id = {teacher.id: teacher for teacher in active_teachers}
        if audience == "selected":
            selected_ids &= set(active_by_id)
            if not selected_ids:
                flash("Xulo ugu yaraan hal macallin marka ogeysiisku gaar yahay.", "danger")
                return redirect(url_for("admin_teachers.teacher_notifications"))
        else:
            selected_ids = set()

        is_active = request.form.get("is_active") == "on"
        if announcement_id:
            announcement = _teacher_announcement_scope_filter(
                TeacherAnnouncement.query,
                school_id,
            ).filter(TeacherAnnouncement.id == announcement_id).first_or_404()
            announcement.title = title
            announcement.message = message
            announcement.audience = audience
            announcement.show_popup = request.form.get("show_popup") == "on"
            announcement.send_device = request.form.get("send_device") == "on"
            announcement.is_active = is_active
            announcement.repeat_policy = repeat_policy
            if reopen_on_edit:
                announcement.revision = int(announcement.revision or 1) + 1
            announcement.reopen_on_edit = reopen_on_edit
            announcement.starts_at = starts_at
            announcement.expires_at = expires_at
            if is_active and not announcement.published_at:
                announcement.published_at = datetime.utcnow()
            db.session.query(TeacherAnnouncementTarget).filter(
                TeacherAnnouncementTarget.announcement_id == announcement.id
            ).delete(synchronize_session=False)
            audit(
                "Teacher Announcement",
                f"Updated announcement '{title}'",
            )
            success_message = "Ogeysiiska si guul leh ayaa loo cusboonaysiiyey."
        else:
            announcement = TeacherAnnouncement(
                school_id=school_id,
                created_by_id=current_user.id,
                title=title,
                message=message,
                audience=audience,
                show_popup=request.form.get("show_popup") == "on",
                send_device=request.form.get("send_device") == "on",
                is_active=is_active,
                repeat_policy=repeat_policy,
                reopen_on_edit=reopen_on_edit,
                starts_at=starts_at,
                expires_at=expires_at,
                published_at=datetime.utcnow() if is_active else None,
            )
            db.session.add(announcement)
            audit(
                "Teacher Announcement",
                f"Created announcement '{title}' for {'all active teachers' if audience == 'all' else f'{len(selected_ids)} selected teachers'}",
            )
        db.session.flush()
        db.session.add_all(
            TeacherAnnouncementTarget(announcement_id=announcement.id, teacher_id=teacher_id)
            for teacher_id in sorted(selected_ids)
        )
        portal_notification = upsert_teacher_announcement_notification(announcement, selected_ids)
        if not portal_notification.send_push or not portal_notification.is_active:
            cancel_notification_pushes(portal_notification)
        db.session.commit()
        if portal_notification.send_push and portal_notification.is_active:
            queued = enqueue_notification_push(portal_notification)
            if queued:
                db.session.commit()
                schedule_push_dispatch()
        flash(success_message if announcement_id else "Ogeysiiska si guul leh ayaa loo kaydiyey.", "success")
        return redirect(url_for("admin_teachers.teacher_notifications"))

    teachers = Teacher.query.filter(
        Teacher.is_active.is_(True),
        Teacher.employment_status == "Active",
    ).order_by(Teacher.full_name.asc()).all()
    editing_announcement = None
    editing_teacher_ids = set()
    editing_starts_at = ""
    editing_expires_at = ""
    editing_id = request.args.get("edit_id", type=int)
    if editing_id:
        editing_announcement = _teacher_announcement_scope_filter(
            TeacherAnnouncement.query,
            school_id,
        ).filter(TeacherAnnouncement.id == editing_id).first_or_404()
        editing_teacher_ids = {
            row.teacher_id
            for row in TeacherAnnouncementTarget.query.filter_by(
                announcement_id=editing_announcement.id,
            ).all()
        }
        for field_name, value in (
            ("starts_at", editing_announcement.starts_at),
            ("expires_at", editing_announcement.expires_at),
        ):
            if value:
                local_value = value.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Africa/Mogadishu"))
                if field_name == "starts_at":
                    editing_starts_at = local_value.strftime("%Y-%m-%dT%H:%M")
                else:
                    editing_expires_at = local_value.strftime("%Y-%m-%dT%H:%M")
    announcements = _teacher_announcement_scope_filter(
        TeacherAnnouncement.query,
        school_id,
    ).order_by(TeacherAnnouncement.created_at.desc()).limit(100).all()
    announcement_ids = [item.id for item in announcements]
    target_counts = {}
    if announcement_ids:
        target_counts = dict(
            db.session.query(
                TeacherAnnouncementTarget.announcement_id,
                func.count(TeacherAnnouncementTarget.id),
            )
            .filter(TeacherAnnouncementTarget.announcement_id.in_(announcement_ids))
            .group_by(TeacherAnnouncementTarget.announcement_id)
            .all()
        )
    target_ids_by_announcement = {item.id: set() for item in announcements}
    if announcement_ids:
        for announcement_id, teacher_id in db.session.query(
            TeacherAnnouncementTarget.announcement_id,
            TeacherAnnouncementTarget.teacher_id,
        ).filter(TeacherAnnouncementTarget.announcement_id.in_(announcement_ids)).all():
            target_ids_by_announcement.setdefault(announcement_id, set()).add(teacher_id)
    announcement_time_labels = {}
    for item in announcements:
        local_time = (item.created_at or datetime.utcnow()).replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Africa/Mogadishu"))
        announcement_time_labels[item.id] = local_time.strftime("%B %d, %Y · %I:%M %p")

    announcement_metrics = {
        item.id: {"seen": 0, "read": 0, "closed": 0, "open": 0, "unseen": 0, "avg_duration": None}
        for item in announcements
    }
    announcement_delivery_rows = {item.id: [] for item in announcements}
    duration_values = {item.id: [] for item in announcements}
    delivered_teacher_ids = {item.id: set() for item in announcements}
    if announcement_ids:
        delivery_rows = (
            db.session.query(TeacherAnnouncementDelivery, Teacher)
            .join(Teacher, Teacher.id == TeacherAnnouncementDelivery.teacher_id)
            .filter(TeacherAnnouncementDelivery.announcement_id.in_(announcement_ids))
            .order_by(TeacherAnnouncementDelivery.shown_at.desc())
            .limit(5000)
            .all()
        )
        for delivery, teacher in delivery_rows:
            metrics = announcement_metrics.setdefault(
                delivery.announcement_id,
                {"seen": 0, "read": 0, "closed": 0, "open": 0, "unseen": 0, "avg_duration": None},
            )
            metrics["seen"] += 1
            delivered_teacher_ids.setdefault(delivery.announcement_id, set()).add(delivery.teacher_id)
            if delivery.read_at:
                metrics["read"] += 1
                status = "Akhriyey"
                status_class = "read"
                action_at = delivery.read_at
            elif delivery.dismissed_at or delivery.closed_at:
                metrics["closed"] += 1
                status = "Xiray"
                status_class = "closed"
                action_at = delivery.closed_at or delivery.dismissed_at
            else:
                metrics["open"] += 1
                status = "La tusay, weli jawaab ma bixin"
                status_class = "open"
                action_at = None
            local_shown = (delivery.shown_at or datetime.utcnow()).replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Africa/Mogadishu"))
            local_action = action_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Africa/Mogadishu")) if action_at else None
            duration = delivery.duration_seconds
            if duration is not None:
                duration_values.setdefault(delivery.announcement_id, []).append(duration)
            if duration is None:
                duration_label = "--"
            elif duration < 60:
                duration_label = f"{duration}s"
            else:
                duration_label = f"{duration // 60}m {duration % 60}s"
            announcement_delivery_rows[delivery.announcement_id].append({
                "delivery_id": delivery.id,
                "teacher_id": delivery.teacher_id,
                "teacher_name": teacher.full_name,
                "teacher_code": teacher.teacher_code,
                "photo_url": stored_asset_url(teacher.photo_path),
                "status": status,
                "status_class": status_class,
                "shown_at": local_shown.strftime("%b %d, %Y · %I:%M %p"),
                "action_at": local_action.strftime("%b %d, %Y · %I:%M %p") if local_action else "--",
                "duration": duration_label,
                "visit_day": delivery.visit_day.strftime("%b %d, %Y") if delivery.visit_day else "--",
            })
        active_teacher_ids = {teacher.id for teacher in teachers}
        teachers_by_id = {teacher.id: teacher for teacher in teachers}
        for item in announcements:
            recipient_ids = (
                active_teacher_ids
                if item.audience == "all"
                else target_ids_by_announcement.get(item.id, set())
            )
            unseen_ids = recipient_ids - delivered_teacher_ids.get(item.id, set())
            announcement_metrics[item.id]["unseen"] = len(unseen_ids)
            for teacher_id in sorted(unseen_ids, key=lambda value: (teachers_by_id.get(value).full_name if teachers_by_id.get(value) else "")):
                teacher = teachers_by_id.get(teacher_id)
                if not teacher:
                    continue
                announcement_delivery_rows[item.id].append({
                    "delivery_id": None,
                    "teacher_id": teacher.id,
                    "teacher_name": teacher.full_name,
                    "teacher_code": teacher.teacher_code,
                    "photo_url": stored_asset_url(teacher.photo_path),
                    "status": "Weli ma arag",
                    "status_class": "pending",
                    "shown_at": "--",
                    "action_at": "--",
                    "duration": "--",
                    "visit_day": "--",
                })
        for announcement_id, durations in duration_values.items():
            if durations:
                announcement_metrics[announcement_id]["avg_duration"] = round(sum(durations) / len(durations))

    if request.args.get("tracking") == "1":
        tracking = {
            str(item.id): {
                "metrics": announcement_metrics.get(item.id, {}),
                "rows": announcement_delivery_rows.get(item.id, []),
            }
            for item in announcements
        }
        response = jsonify({"announcements": tracking})
        # This endpoint is polled only by the open admin tracking page. It must
        # always reflect the teacher's most recent read/close action.
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    now = datetime.utcnow()
    active_count = sum(
        1 for item in announcements
        if item.is_active and (not item.starts_at or item.starts_at <= now) and (not item.expires_at or item.expires_at > now)
    )
    page = render_template(
        "admin/teachers/notifications.html",
        teachers=teachers,
        announcements=announcements,
        target_counts=target_counts,
        announcement_time_labels=announcement_time_labels,
        active_count=active_count,
        total_count=len(announcements),
        editing_announcement=editing_announcement,
        editing_teacher_ids=editing_teacher_ids,
        editing_starts_at=editing_starts_at,
        editing_expires_at=editing_expires_at,
        announcement_metrics=announcement_metrics,
        announcement_delivery_rows=announcement_delivery_rows,
        repeat_policy_labels={
            "visit": "Visit cusub kasta",
            "daily": "Hal mar maalintii",
            "once": "Hal mar oo keliya",
        },
    )
    response = make_response(page)
    # Delivery metrics can change immediately after a teacher responds. Do not
    # let browser or intermediary caches serve the previous rendered table.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@teachers_bp.post("/notifications/<int:announcement_id>/toggle")
def toggle_teacher_notification(announcement_id):
    school_id = current_school_id()
    announcement = _teacher_announcement_scope_filter(
        TeacherAnnouncement.query,
        school_id,
    ).filter(TeacherAnnouncement.id == announcement_id).first_or_404()
    announcement.is_active = not announcement.is_active
    if announcement.is_active and not announcement.published_at:
        announcement.published_at = datetime.utcnow()
    selected_ids = [row.teacher_id for row in TeacherAnnouncementTarget.query.filter_by(
        announcement_id=announcement.id,
    ).all()]
    portal_notification = upsert_teacher_announcement_notification(announcement, selected_ids)
    audit(
        "Teacher Announcement",
        f"{'Activated' if announcement.is_active else 'Deactivated'} announcement '{announcement.title}'",
    )
    db.session.commit()
    if portal_notification.send_push and portal_notification.is_active:
        queued = enqueue_notification_push(portal_notification)
        if queued:
            db.session.commit()
            schedule_push_dispatch()
    else:
        cancel_notification_pushes(portal_notification)
        db.session.commit()
    flash("Xaaladda ogeysiiska waa la cusboonaysiiyey.", "success")
    return redirect(url_for("admin_teachers.teacher_notifications"))


@teachers_bp.post("/notifications/<int:announcement_id>/delete")
def delete_teacher_notification(announcement_id):
    """Permanently delete a teacher announcement and its delivery history."""
    school_id = current_school_id()
    announcement = _teacher_announcement_scope_filter(
        TeacherAnnouncement.query,
        school_id,
    ).filter(TeacherAnnouncement.id == announcement_id).first_or_404()

    # Remove all legacy delivery rows explicitly for older databases where
    # foreign-key cascades may not be enabled consistently.
    db.session.query(TeacherAnnouncementTarget).filter_by(
        announcement_id=announcement.id,
    ).delete(synchronize_session=False)
    db.session.query(TeacherAnnouncementRead).filter_by(
        announcement_id=announcement.id,
    ).delete(synchronize_session=False)
    db.session.query(TeacherAnnouncementDelivery).filter_by(
        announcement_id=announcement.id,
    ).delete(synchronize_session=False)

    # Remove the central mirror and its push/delivery history as well, so the
    # deleted message cannot be recreated in the teacher portal or device queue.
    portal_notification = PortalNotification.query.filter_by(
        source_type="teacher_announcement",
        source_id=announcement.id,
    ).first()
    if portal_notification is not None:
        db.session.query(PortalNotificationTarget).filter_by(
            notification_id=portal_notification.id,
        ).delete(synchronize_session=False)
        db.session.query(PortalNotificationReceipt).filter_by(
            notification_id=portal_notification.id,
        ).delete(synchronize_session=False)
        db.session.query(NotificationPushOutbox).filter_by(
            notification_id=portal_notification.id,
        ).delete(synchronize_session=False)
        db.session.delete(portal_notification)

    title = announcement.title
    audit("Teacher Announcement Deleted", f"Deleted announcement {announcement.id}: {title}")
    db.session.delete(announcement)
    db.session.commit()
    flash(f'Ogeysiiska macallimiinta "{title}" si guul leh ayaa loo tirtiray.', "success")
    return redirect(url_for("admin_teachers.teacher_notifications"))


@teachers_bp.post("/notifications/<int:announcement_id>/deliveries/delete")
def delete_teacher_notification_deliveries(announcement_id):
    """Delete only the selected per-visit delivery history rows."""
    school_id = current_school_id()
    announcement = _teacher_announcement_scope_filter(
        TeacherAnnouncement.query,
        school_id,
    ).filter(TeacherAnnouncement.id == announcement_id).first_or_404()

    delivery_ids = {
        value
        for value in request.form.getlist("delivery_ids", type=int)
        if value and value > 0
    }
    if not delivery_ids:
        flash("Xulo ugu yaraan hal history row si loo tirtiro.", "warning")
        return redirect(url_for("admin_teachers.teacher_notifications"))

    deleted_count = db.session.query(TeacherAnnouncementDelivery).filter(
        TeacherAnnouncementDelivery.announcement_id == announcement.id,
        TeacherAnnouncementDelivery.id.in_(delivery_ids),
    ).delete(synchronize_session=False)
    audit(
        "Teacher Announcement Delivery History Deleted",
        f"Deleted {deleted_count} selected delivery row(s) from announcement {announcement.id}",
    )
    db.session.commit()
    flash(f"{deleted_count} history row si guul leh ayaa loo tirtiray.", "success")
    return redirect(url_for("admin_teachers.teacher_notifications"))


@teachers_bp.route("/")
def dashboard():
    return redirect(url_for("admin_teachers.result_entry_setup"))


def _teacher_result_year_subject_for_class(assignment, year_level, year_class):
    """Resolve an active year subject offering valid for the exact class."""
    if not year_level or not year_class:
        return None
    candidates = (
        AcademicYearSubject.query
        .filter_by(
            academic_year_id=assignment.academic_year_id,
            academic_year_level_id=year_level.id,
            legacy_subject_id=assignment.subject_id,
            subject_kind="exam",
            is_active=True,
        )
        .order_by(AcademicYearSubject.id)
        .all()
    )
    return next(
        (candidate for candidate in candidates
         if is_year_subject_available_for_class(candidate, year_class.id)),
        None,
    )


def _teacher_result_approval_failure(assignment, reason, message, **details):
    """Log a safe, actionable rejection and preserve the UI message."""
    current_app.logger.warning(
        "Teacher Result Approval blocked assignment_id=%s scope=%s reason=%s details=%s",
        getattr(assignment, "id", None),
        f"{getattr(assignment, 'academic_year_id', None)}/"
        f"{getattr(assignment, 'exam_id', None)}/"
        f"{getattr(assignment, 'class_id', None)}/"
        f"{getattr(assignment, 'subject_id', None)}",
        reason,
        details or {},
    )
    return False, message, None


def _approve_teacher_result_assignment(assignment, submission, reviewer_id, reviewer_note="", confirm_replace=False):
    """Approve one submitted teacher sheet using the same guards as single approval."""
    if not submission or submission.status != "submitted":
        return _teacher_result_approval_failure(
            assignment,
            "submission_not_reviewable",
            "Submission-ku waa inuu ku jiraa xaaladda dib-u-eegis.",
            submission_status=getattr(submission, "status", None),
        )

    pending_marks = [
        mark for mark in submission.marks
        if mark.status == "submitted" and mark.score is not None
    ]
    if not pending_marks:
        return _teacher_result_approval_failure(
            assignment,
            "no_pending_marks",
            "Ma jiraan dhibco cusub oo sugaya ansixin.",
        )

    marks = {mark.student_id: mark for mark in pending_marks}
    year_level, year_class = _year_scope_ids_from_legacy(
        assignment.academic_year_id,
        assignment.school_class.academic_level_id,
        assignment.class_id,
    )
    year_subject = _teacher_result_year_subject_for_class(
        assignment, year_level, year_class
    )
    assignment_scope_valid = bool(
        year_level and year_class
        and assignment.exam
        and assignment.exam.academic_year_id == assignment.academic_year_id
        and year_class.legacy_class_id == assignment.class_id
        and year_class.academic_year_level_id == year_level.id
        and year_subject
        and is_year_subject_available_for_class(year_subject, year_class.id)
        and assignment.subject
        and assignment.subject.is_active
        and (
            assignment.subject.academic_level_id is None
            or assignment.subject.academic_level_id == assignment.school_class.academic_level_id
        )
    )
    students = students_for_scope_query(
        assignment.academic_year_id,
        level_id=assignment.school_class.academic_level_id,
        class_id=assignment.class_id,
        exam=assignment.exam,
    ).all()
    roster_ids = {student.id for student in students}
    if not assignment_scope_valid or any(student_id not in roster_ids for student_id in marks):
        return _teacher_result_approval_failure(
            assignment,
            "invalid_scope_or_roster",
            "Xogta ardayda ama fasalka/sanadku sax ma aha; lama ansixin.",
            year_level_id=getattr(year_level, "id", None),
            year_class_id=getattr(year_class, "id", None),
            year_subject_id=getattr(year_subject, "id", None),
            roster_count=len(roster_ids),
            mark_count=len(marks),
        )

    pending_students = [student for student in students if student.id in marks]
    attendance_by_student = exam_attendance_for_students(
        assignment, [student.id for student in pending_students]
    )
    blocked_attendance = [
        (student, attendance_by_student[student.id])
        for student in pending_students
        if student.id in attendance_by_student
        and attendance_by_student[student.id].get("blocks_score")
    ]
    if blocked_attendance:
        details = ", ".join(
            f"{student.full_name} ({attendance['label']})"
            for student, attendance in blocked_attendance[:6]
        )
        return _teacher_result_approval_failure(
            assignment,
            "attendance_blocks_score",
            "Ansixinta waa la joojiyey: dhibco looma daabici karo arday aan imtixaanka u fariisan. "
            "Marka hore hubi xaadirinta: " + details,
            blocked_count=len(blocked_attendance),
        )
    if any(student.is_result_locked for student in pending_students):
        return _teacher_result_approval_failure(
            assignment,
            "student_result_locked",
            "Fasalka waxaa ku jira arday natiijooyinkoodu xiran yihiin. Furitaanka natiijooyinkaas ayaa loo baahan yahay ka hor ansixinta.",
        )

    maximum = Decimal(str(resolve_subject_max_score(
        assignment.subject,
        exam=assignment.exam,
        academic_year_level_id=year_level.id,
        academic_level_id=assignment.school_class.academic_level_id,
    )))
    if (
        not maximum.is_finite()
        or maximum <= 0
        or any(
            not Decimal(str(mark.score)).is_finite()
            or mark.score < 0
            or mark.score > maximum
            for mark in pending_marks
        )
    ):
        return _teacher_result_approval_failure(
            assignment,
            "score_outside_subject_limit",
            "Dhibco ka baxsan xadka maaddada ayaa jira; submission-ka lama ansixin.",
            maximum=str(maximum),
            marks_count=len(pending_marks),
        )

    pending_ids = [student.id for student in pending_students]
    existing_result_count = Result.query.filter(
        Result.exam_id == assignment.exam_id,
        Result.subject_id == assignment.subject_id,
        Result.student_id.in_(pending_ids),
    ).count() if pending_ids else 0
    if existing_result_count and not confirm_replace:
        return _teacher_result_approval_failure(
            assignment,
            "existing_official_results",
            "Dhibco rasmi ah ayaa hore u jira. Calaamadee oggolaanshaha beddelidda natiijooyinkaas.",
            existing_result_count=existing_result_count,
        )

    for student in pending_students:
        result = Result.query.filter_by(
            student_id=student.id, exam_id=assignment.exam_id, subject_id=assignment.subject_id
        ).first()
        if result is None:
            result = Result(
                student_id=student.id,
                exam_id=assignment.exam_id,
                subject_id=assignment.subject_id,
                score=marks[student.id].score,
            )
            db.session.add(result)
        else:
            result.score = marks[student.id].score
        result.is_published = True
        marks[student.id].status = "approved"

    already_published_ids = {
        student_id for (student_id,) in db.session.query(Result.student_id).filter(
            Result.exam_id == assignment.exam_id,
            Result.subject_id == assignment.subject_id,
            Result.is_published.is_(True),
            Result.student_id.in_(roster_ids),
        ).all()
    } if roster_ids else set()
    has_unsubmitted_draft_scores = any(
        mark.status == "draft" and mark.score is not None
        for mark in submission.marks
    )
    complete_roster = (
        roster_ids.issubset(already_published_ids | set(pending_ids))
        and not has_unsubmitted_draft_scores
    )
    submission.status = "approved" if complete_roster else "draft"
    submission.reviewed_at = datetime.utcnow()
    submission.reviewed_by_id = reviewer_id
    submission.reviewer_note = (reviewer_note or "Approved and published.").strip()[:500]
    record_teacher_result_event(
        assignment,
        "approved" if complete_roster else "partially_approved",
        submission=submission,
        status_from="submitted",
        status_to=submission.status,
        marks_count=len(pending_marks),
        note=submission.reviewer_note,
    )
    audit(
        "Teacher Result Approval",
        f"Approved submission {submission.id} ({len(pending_marks)} submitted marks; "
        f"{existing_result_count} existing scores replaced): {assignment.exam.name} / "
        f"{assignment.school_class.name} / {assignment.subject.name}",
    )
    message = (
        "Dhammaan dhibcaha xaashidan waa la ansixiyey oo la daabacay."
        if complete_roster
        else "Qaybta dhibcaha la gudbiyey waa la ansixiyey; inta harsan macallinku wuu sii gelin karaa."
    )
    return True, message, {
        "marks_count": len(pending_marks),
        "complete_roster": complete_roster,
        "assignment_label": f"{assignment.teacher.full_name} · {assignment.subject.name}",
    }


@teachers_bp.route("/result-entry", methods=["GET", "POST"])
def result_entry_setup():
    """Assign exam/class/subject scopes, set deadlines, and review submissions."""
    stored_scope = session.get(ADMIN_TEACHER_RESULT_SCOPE_SESSION_KEY)
    if not isinstance(stored_scope, dict):
        stored_scope = {}
    stored_exam_ids = stored_scope.get("exam_ids")
    if not isinstance(stored_exam_ids, dict):
        stored_exam_ids = {}
    filter_years = AcademicYear.query.order_by(
        AcademicYear.is_current.desc(), AcademicYear.name.desc()
    ).all()
    requested_filter_year_id = _safe_int(
        request.form.get("return_academic_year_id")
        or request.args.get("academic_year_id")
        or stored_scope.get("year_id")
    )
    filter_year_ids = {item.id for item in filter_years}
    selected_filter_year_id = (
        requested_filter_year_id
        if requested_filter_year_id in filter_year_ids
        else next(
            (item.id for item in filter_years if item.is_current),
            filter_years[0].id if filter_years else None,
        )
    )
    filter_exams = (
        Exam.query
        .options(joinedload(Exam.academic_year))
        .filter(
            Exam.academic_year_id == selected_filter_year_id,
        )
        .order_by(Exam.id.desc(), Exam.sort_order, Exam.name)
        .all()
        if selected_filter_year_id
        else []
    )
    requested_filter_exam_id = _safe_int(
        request.form.get("return_exam_id") or request.args.get("exam_id")
    )
    if requested_filter_exam_id is None and selected_filter_year_id:
        requested_filter_exam_id = _safe_int(stored_exam_ids.get(str(selected_filter_year_id)))
    filter_exam_ids = {item.id for item in filter_exams}
    selected_filter_exam_id = (
        requested_filter_exam_id
        if requested_filter_exam_id in filter_exam_ids
        else (filter_exams[0].id if filter_exams else None)
    )
    selected_filter_year = next(
        (item for item in filter_years if item.id == selected_filter_year_id),
        None,
    )
    selected_filter_exam = next(
        (item for item in filter_exams if item.id == selected_filter_exam_id),
        None,
    )
    if selected_filter_year_id:
        stored_exam_ids[str(selected_filter_year_id)] = selected_filter_exam_id
    session[ADMIN_TEACHER_RESULT_SCOPE_SESSION_KEY] = {
        "year_id": selected_filter_year_id,
        "exam_ids": stored_exam_ids,
    }
    filter_scope_ready = bool(selected_filter_year_id and selected_filter_exam_id)

    def apply_filter_scope(query):
        if not filter_scope_ready:
            return query.filter(TeacherResultAssignment.id == -1)
        return query.filter(
            TeacherResultAssignment.academic_year_id == selected_filter_year_id,
            TeacherResultAssignment.exam_id == selected_filter_exam_id,
        )

    def redirect_to_assignment_list(**overrides):
        status_value = request.form.get("return_status", request.args.get("status", "all"))
        sort_value = request.form.get("return_sort", request.args.get("sort", "newest"))
        teacher_value = request.form.get("return_teacher_id", request.args.get("teacher_id", ""))
        page_value = request.form.get("return_page", request.args.get("page", 1))
        year_value = request.form.get("return_academic_year_id") or request.args.get("academic_year_id")
        exam_value = request.form.get("return_exam_id") or request.args.get("exam_id")
        allowed_statuses = {
            "all", "review", "approved", "draft", "paused", "missing-reports",
            "deleted", "completed", "due-soon", "not-started",
        }
        params = {
            "status": status_value if status_value in allowed_statuses else "all",
            "sort": sort_value if sort_value in {"newest", "teacher", "class", "subject", "deadline"} else "newest",
            "page": max(_safe_int(page_value) or 1, 1),
        }
        teacher_id = _safe_int(teacher_value)
        if teacher_id:
            params["teacher_id"] = teacher_id
        year_id = _safe_int(year_value)
        exam_id = _safe_int(exam_value)
        if year_id:
            params["academic_year_id"] = year_id
        if exam_id:
            params["exam_id"] = exam_id
        params.update(overrides)
        return redirect(url_for("admin_teachers.result_entry_setup", **params))

    # POST actions, including bulk approval, need the active teacher filter
    # before they query the selected assignments.  The filter is carried by
    # the hidden return field when the action is submitted from the page.
    teacher_filter = _safe_int(
        request.form.get("return_teacher_id") or request.args.get("teacher_id")
    )

    if request.method == "POST":
        action = request.form.get("action")
        if action in {"create", "update"}:
            edit_assignment = None
            if action == "update":
                edit_assignment = db.session.get(
                    TeacherResultAssignment, request.form.get("assignment_id", type=int)
                )
                if not edit_assignment:
                    abort(404)
                if edit_assignment.deleted_at:
                    flash("Xilsaaristan waa la tirtiray. Marka hore dib uga soo celi diiwaanka tirtiridda.", "warning")
                    return redirect_to_assignment_list(status="deleted")
                existing_submission = next(iter(edit_assignment.submissions), None)
                if existing_submission and existing_submission.status == "approved":
                    flash(
                        "Xaashidan si kama dambays ah ayaa loo ansixiyey. Si macallinku mar kale u sixi karo, marka hore isticmaal 'Reopen for correction' oo qor sababta; dabadeed kordhi attempts-ka ama waqtiga.",
                        "warning",
                    )
                    return redirect_to_assignment_list(status="approved")

            teacher = db.session.get(Teacher, request.form.get("teacher_id", type=int))
            row_fields = (
                "academic_year_id", "exam_id", "academic_year_level_id",
                "academic_year_class_id", "academic_year_subject_id",
            )
            row_values = {field: request.form.getlist(field) for field in row_fields}
            row_count = max((len(values) for values in row_values.values()), default=0)
            deadline_values = request.form.getlist("deadline_at") or [""] * row_count
            max_values = request.form.getlist("max_submissions") or ["1"] * row_count
            if not teacher or not teacher.is_active or teacher.employment_status != "Active":
                flash("Dooro macallin firfircoon oo sax ah.", "danger")
                return redirect_to_assignment_list()
            if (
                not 1 <= row_count <= 30
                or (action == "update" and row_count != 1)
                or any(len(values) != row_count for values in row_values.values())
            ):
                flash("Ku dar ugu yaraan hal scope oo dhammeystiran; ugu badnaan 30 ayaa hal mar la kaydin karaa.", "danger")
                return redirect_to_assignment_list()
            if len(deadline_values) != row_count or len(max_values) != row_count:
                flash("Hubi in deadline-ka iyo tirada gudbintu scope kasta la socdaan.", "danger")
                return redirect_to_assignment_list()

            prepared = []
            seen_scopes = set()
            for index in range(row_count):
                year = db.session.get(AcademicYear, _safe_int(row_values["academic_year_id"][index]))
                exam = db.session.get(Exam, _safe_int(row_values["exam_id"][index]))
                year_level = db.session.get(AcademicYearLevel, _safe_int(row_values["academic_year_level_id"][index]))
                year_class = db.session.get(AcademicYearClass, _safe_int(row_values["academic_year_class_id"][index]))
                year_subject = db.session.get(AcademicYearSubject, _safe_int(row_values["academic_year_subject_id"][index]))
                school_class = year_class.legacy_class if year_class else None
                subject = year_subject.legacy_subject if year_subject else None
                deadline_raw = (deadline_values[index] or "").strip()
                try:
                    deadline = (
                        datetime.fromisoformat(deadline_raw)
                        .replace(tzinfo=ZoneInfo("Africa/Mogadishu"))
                        .astimezone(ZoneInfo("UTC"))
                        .replace(tzinfo=None)
                        if deadline_raw else None
                    )
                    max_submissions = max(1, min(10, int(max_values[index] or "1")))
                except (TypeError, ValueError):
                    flash("Fadlan hubi deadline-ka iyo tirada gudbinta scope kasta.", "danger")
                    return redirect_to_assignment_list()

                year_scope_matches = bool(
                    year and year_level and year_level.is_active
                    and year_level.academic_year_id == year.id
                    and year_level.legacy_level and year_level.legacy_level.is_active
                    and year_class and year_class.is_active
                    and year_class.academic_year_level_id == year_level.id
                    and school_class and school_class.is_active
                    and school_class.academic_level_id == year_level.legacy_level_id
                )
                subject_is_offered = bool(
                    year_scope_matches and year_subject and year_subject.is_active
                    and year_subject.subject_kind == "exam"
                    and year_subject.academic_year_id == year.id
                    and year_subject.academic_year_level_id == year_level.id
                    and subject and subject.is_active
                    and (subject.academic_level_id is None or subject.academic_level_id == year_level.legacy_level_id)
                    and is_year_subject_available_for_class(year_subject, year_class.id)
                )
                exam_matches = bool(
                    exam and exam.is_active and year_scope_matches
                    and exam.academic_year_id == year.id
                    and (exam.academic_level_id is None or exam.academic_level_id == year_level.legacy_level_id)
                    and (exam.academic_class_id is None or exam.academic_class_id == school_class.id)
                )
                if not all((year_scope_matches, subject_is_offered, exam_matches)):
                    flash("Scope kasta waa inuu si sax ah isugu waafaqaa sannadka, heerka, fasalka, maaddada iyo imtixaanka.", "danger")
                    return redirect_to_assignment_list()

                old_scope = (
                    edit_assignment.teacher_id,
                    edit_assignment.academic_year_id,
                    edit_assignment.exam_id,
                    edit_assignment.class_id,
                    edit_assignment.subject_id,
                ) if edit_assignment else None
                new_scope = (teacher.id, year.id, exam.id, school_class.id, subject.id)
                scope_changed = old_scope != new_scope

                scope_key = (year.id, exam.id, school_class.id, subject.id)
                if scope_key in seen_scopes:
                    flash("Scope isku mid ah laba jeer ayaa lagu daray. Ka saar nuqulka ka hor kaydinta.", "warning")
                    return redirect_to_assignment_list()
                seen_scopes.add(scope_key)
                prepared.append((year, exam, school_class, subject, deadline, max_submissions))

            if action == "update":
                year, exam, school_class, subject, deadline, max_submissions = prepared[0]
                submission = edit_assignment.submissions[0] if edit_assignment.submissions else None

                duplicate = TeacherResultAssignment.query.filter_by(
                    teacher_id=teacher.id,
                    academic_year_id=year.id,
                    exam_id=exam.id,
                    class_id=school_class.id,
                    subject_id=subject.id,
                ).filter(TeacherResultAssignment.id != edit_assignment.id).first()
                if duplicate:
                    if duplicate.deleted_at:
                        flash("Scope-kan hore ayaa ugu jiray diiwaanka tirtiridda. Ka soo celi xilsaaristaas ka hor intaadan sii wadin.", "warning")
                        return redirect_to_assignment_list(status="deleted")
                    flash("Macallinkan scope-kan hore ayaa loogu xilsaaray. Dooro scope kale ama tafatir xilsaaristii jirtay.", "warning")
                    return redirect_to_assignment_list()

                assigned_to_other_teacher = TeacherResultAssignment.query.filter_by(
                    academic_year_id=year.id,
                    exam_id=exam.id,
                    class_id=school_class.id,
                    subject_id=subject.id,
                ).filter(
                    TeacherResultAssignment.id != edit_assignment.id,
                    TeacherResultAssignment.teacher_id != teacher.id,
                    TeacherResultAssignment.deleted_at.is_(None),
                ).first()
                if scope_changed and assigned_to_other_teacher:
                    flash("Maaddadan fasalkan iyo imtixaankan macallin kale ayaa hore loogu xilsaaray.", "warning")
                    return redirect_to_assignment_list()

                if scope_changed and submission:
                    flash("Xaashida natiijadu way jirtaa; macallinka, sannadka, imtixaanka, fasalka iyo maaddada lama beddeli karo si dhibcaha iyo history-gu u sii ahaadaan kuwo sax ku xidhan. Deadline-ka iyo tirada gudbinta waad beddeli kartaa.", "warning")
                    return redirect_to_assignment_list()

                previous_state = "active" if edit_assignment.is_active else "paused"
                edit_assignment.teacher = teacher
                edit_assignment.academic_year = year
                edit_assignment.exam = exam
                edit_assignment.school_class = school_class
                edit_assignment.subject = subject
                edit_assignment.deadline_at = deadline
                edit_assignment.max_submissions = max(
                    max_submissions, submission.submission_count if submission else 1
                )
                record_teacher_result_event(
                    edit_assignment,
                    "assignment_updated",
                    submission=submission,
                    status_from=previous_state,
                    status_to=previous_state,
                    note="Admin-ku wuxuu tafatiray scope-ka iyo xeerarka xilsaarista.",
                )
                audit(
                    "Teacher Result Assignment Updated",
                    f"Updated {teacher.full_name}: {exam.name} / {school_class.name} / {subject.name}",
                )
                db.session.commit()
                flash("Xilsaarista waa la tafatiray, xogta xaashida natiijadana waa la ilaaliyey.", "success")
                return redirect_to_assignment_list()

            created_count = 0
            updated_count = 0
            audit_scopes = []
            for year, exam, school_class, subject, deadline, max_submissions in prepared:
                duplicate = TeacherResultAssignment.query.filter_by(
                    teacher_id=teacher.id, academic_year_id=year.id, exam_id=exam.id,
                    class_id=school_class.id, subject_id=subject.id,
                ).first()
                if duplicate and duplicate.deleted_at:
                    flash("Xilsaaristan hore ayaa loo tirtiray. Ka soo celi liiska 'La tirtiray' ka hor intaadan dib u qoondayn.", "warning")
                    return redirect_to_assignment_list(status="deleted")
                if duplicate:
                    previous_state = "active" if duplicate.is_active else "paused"
                    duplicate.deadline_at = deadline
                    duplicate.max_submissions = max(max_submissions, duplicate.submissions[0].submission_count if duplicate.submissions else 1)
                    duplicate.is_active = True
                    updated_count += 1
                    record_teacher_result_event(
                        duplicate, "assignment_updated", status_from=previous_state,
                        status_to="active", note="Scope-ka iyo xeerarkiisa waa la cusboonaysiiyey.",
                    )
                else:
                    assigned_scope = TeacherResultAssignment.query.filter_by(
                        academic_year_id=year.id,
                        exam_id=exam.id,
                        class_id=school_class.id,
                        subject_id=subject.id,
                    ).filter(
                        TeacherResultAssignment.deleted_at.is_(None),
                    ).first()
                    if assigned_scope:
                        flash("Maaddadan fasalkan iyo imtixaankan macallin kale ayaa hore loogu xilsaaray.", "warning")
                        return redirect_to_assignment_list()
                    assignment = TeacherResultAssignment(
                        teacher=teacher, academic_year=year, exam=exam,
                        school_class=school_class, subject=subject,
                        deadline_at=deadline, max_submissions=max_submissions,
                    )
                    db.session.add(assignment)
                    created_count += 1
                    record_teacher_result_event(
                        assignment, "assignment_created", status_to="active",
                        note="Xilsaarista gelinta natiijada waa la sameeyey.",
                    )
                audit_scopes.append(f"{exam.name} / {school_class.name} / {subject.name}")
            audit("Teacher Result Assignment", f"Configured {teacher.full_name}: {', '.join(audit_scopes)}")
            db.session.commit()
            flash(f"{created_count} xilsaaris cusub iyo {updated_count} xilsaaris oo la cusboonaysiiyey ayaa la kaydiyey.", "success")
            return redirect_to_assignment_list()

        if action == "bulk_approve":
            selected_ids = list(dict.fromkeys(
                assignment_id
                for assignment_id in request.form.getlist("selected_assignment_ids", type=int)
                if assignment_id and assignment_id > 0
            ))
            if not selected_ids:
                flash("Xulo ugu yaraan hal xaashi oo ku jirta dib-u-eegista ka hor ansixinta jamaaciga ah.", "warning")
                return redirect_to_assignment_list()
            if len(selected_ids) > 100:
                flash("Hal mar ugu badnaan 100 xaashi ayaa la ansixin karaa.", "warning")
                return redirect_to_assignment_list()

            bulk_assignment_query = TeacherResultAssignment.query.filter(
                TeacherResultAssignment.id.in_(selected_ids),
                TeacherResultAssignment.academic_year_id == selected_filter_year_id,
                TeacherResultAssignment.exam_id == selected_filter_exam_id,
                TeacherResultAssignment.deleted_at.is_(None),
            )
            if teacher_filter:
                bulk_assignment_query = bulk_assignment_query.filter(
                    TeacherResultAssignment.teacher_id == teacher_filter
                )
            assignments_by_id = {
                item.id: item
                for item in bulk_assignment_query.all()
            }
            reviewer_note = (request.form.get("reviewer_note") or "").strip()
            confirm_replace = request.form.get("confirm_replace") == "yes"
            # Do not partially approve a bulk selection when one of its sheets
            # would overwrite official marks. The UI warns before submit, but
            # this server-side guard is the final safety check.
            if not confirm_replace:
                existing_result_labels = []
                for assignment_id in selected_ids:
                    assignment = assignments_by_id.get(assignment_id)
                    if not assignment:
                        continue
                    submission = TeacherResultSubmission.query.filter_by(
                        assignment_id=assignment.id
                    ).first()
                    pending_ids = [
                        mark.student_id
                        for mark in (submission.marks if submission else [])
                        if mark.status == "submitted" and mark.score is not None
                    ]
                    if pending_ids and Result.query.filter(
                        Result.exam_id == assignment.exam_id,
                        Result.subject_id == assignment.subject_id,
                        Result.student_id.in_(pending_ids),
                    ).first():
                        existing_result_labels.append(
                            f"{assignment.teacher.full_name} · {assignment.subject.name}"
                        )
                if existing_result_labels:
                    preview = " | ".join(existing_result_labels[:3])
                    suffix = " ..." if len(existing_result_labels) > 3 else ""
                    flash(
                        "Ansixinta lama bilaabin. Xaashiyaha la xulay waxay leeyihiin "
                        "dhibco rasmi ah oo hore u jira; calaamadee oggolaanshaha beddelidda "
                        f"natiijooyinkaas. {preview}{suffix}",
                        "warning",
                    )
                    return redirect_to_assignment_list()
            approved_count = 0
            skipped = []
            total_marks = 0
            for assignment_id in selected_ids:
                assignment = assignments_by_id.get(assignment_id)
                if not assignment:
                    skipped.append(f"Xilsaarista #{assignment_id}: kuma jirto exam-ka iyo sannadka la doortay.")
                    continue
                assignment_label = f"{assignment.teacher.full_name} · {assignment.subject.name}"
                submission = TeacherResultSubmission.query.filter_by(
                    assignment_id=assignment.id
                ).first()
                try:
                    # Isolate each selected sheet.  One malformed legacy row
                    # must be reported as skipped, not roll back every valid
                    # sheet in the same bulk action.
                    with db.session.begin_nested():
                        approved, message, details = _approve_teacher_result_assignment(
                            assignment,
                            submission,
                            current_user.id,
                            reviewer_note=reviewer_note,
                            confirm_replace=confirm_replace,
                        )
                except Exception:
                    current_app.logger.exception(
                        "Teacher Result Bulk Approval item failed assignment_id=%s",
                        assignment_id,
                    )
                    approved, message, details = False, "Xogtan waxaa ku jira cilad farsamo; maamulka ha baadho.", None
                if approved:
                    approved_count += 1
                    total_marks += details["marks_count"]
                else:
                    skipped.append(f"{assignment_label}: {message}")

            if approved_count:
                audit(
                    "Teacher Result Bulk Approval",
                    f"Approved {approved_count} teacher submission(s), {total_marks} mark(s); "
                    f"skipped {len(skipped)} selected submission(s).",
                )
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()
                    current_app.logger.exception(
                        "Teacher Result Bulk Approval commit failed selected_ids=%s",
                        selected_ids,
                    )
                    flash("Ansixinta jamaaciga ah lama kaydin. Fadlan mar kale isku day; haddii ay soo noqoto maamulka sii log-ga.", "danger")
                    return redirect_to_assignment_list()
                if skipped:
                    preview = " | ".join(skipped[:3])
                    suffix = " ..." if len(skipped) > 3 else ""
                    flash(
                        f"{approved_count} xaashi ayaa si jamaaci ah loo ansixiyey ({total_marks} dhibco). "
                        f"{len(skipped)} lama ansixin: {preview}{suffix}",
                        "warning",
                    )
                else:
                    flash(
                        f"{approved_count} xaashi iyo {total_marks} dhibco ayaa si jamaaci ah loo ansixiyey oo la daabacay.",
                        "success",
                    )
            else:
                db.session.rollback()
                preview = " | ".join(skipped[:3])
                suffix = " ..." if len(skipped) > 3 else ""
                flash(f"Wax xaashi ah lama ansixin. {preview}{suffix}", "danger")
            return redirect_to_assignment_list()

        assignment = db.session.get(TeacherResultAssignment, request.form.get("assignment_id", type=int))
        submission = TeacherResultSubmission.query.filter_by(assignment_id=assignment.id).first() if assignment else None
        if not assignment:
            abort(404)
        if action == "delete":
            if assignment.deleted_at:
                flash("Xilsaaristan hore ayaa loo tirtiray.", "warning")
                return redirect_to_assignment_list(status="deleted")
            previous_state = "active" if assignment.is_active else "paused"
            assignment.deleted_previous_is_active = assignment.is_active
            assignment.deleted_at = datetime.utcnow()
            assignment.is_active = False
            note = (request.form.get("deletion_note") or "").strip()[:500]
            record_teacher_result_event(
                assignment, "assignment_deleted", submission=submission,
                status_from=previous_state, status_to="deleted",
                note=note or "Xilsaarista waa laga saaray shaqada firfircoon; xaashida iyo dhibcaha waa la hayey.",
            )
            audit("Teacher Result Assignment Archived", f"Archived {assignment.teacher.full_name}: {assignment.exam.name} / {assignment.school_class.name} / {assignment.subject.name}")
            db.session.commit()
            flash("Xilsaarista waa laga saaray shaqada firfircoon; xaashida iyo dhibcihii hore waa la ilaaliyey. Tallaabada waxaa lagu daray history-ga.", "success")
            return redirect_to_assignment_list()
        if action == "restore":
            if not assignment.deleted_at:
                flash("Xilsaaristan kuma jirto diiwaanka tirtiridda.", "warning")
                return redirect_to_assignment_list()
            assignment.is_active = bool(assignment.deleted_previous_is_active)
            restored_state = "active" if assignment.is_active else "paused"
            assignment.deleted_at = None
            assignment.deleted_previous_is_active = None
            record_teacher_result_event(
                assignment, "assignment_restored", submission=submission,
                status_from="deleted", status_to=restored_state,
                note="Xilsaarista iyo xogteedii waa dib loo soo celiyey.",
            )
            audit("Teacher Result Assignment Restored", f"Restored {assignment.teacher.full_name}: {assignment.exam.name} / {assignment.school_class.name} / {assignment.subject.name}")
            db.session.commit()
            flash("Xilsaarista iyo xaashideedii waa la soo celiyey.", "success")
            return redirect_to_assignment_list()
        if assignment.deleted_at:
            flash("Xilsaaristan waa la tirtiray. Marka hore dib uga soo celi diiwaanka tirtiridda.", "warning")
            return redirect_to_assignment_list(status="deleted")
        if action == "toggle":
            previous_state = "active" if assignment.is_active else "paused"
            assignment.is_active = not assignment.is_active
            next_state = "active" if assignment.is_active else "paused"
            record_teacher_result_event(
                assignment,
                "assignment_activated" if assignment.is_active else "assignment_paused",
                submission=submission,
                status_from=previous_state,
                status_to=next_state,
                note="Xilsaarista gelinta natiijada waa la hawlgeliyey." if assignment.is_active else "Xilsaarista gelinta natiijada waa la hakiyey.",
            )
        elif action == "return_mark":
            if not submission or submission.status not in {"draft", "approved"}:
                flash("Arday keliya dib ayaa loogu celin karaa marka xaashidu qayb ahaan ama si buuxda u ansaxday.", "warning")
                return redirect_to_assignment_list()
            reviewer_note = (request.form.get("reviewer_note") or "").strip()
            if not reviewer_note:
                flash("Qor sababta ardaygan keliya loogu celinayo macallinka.", "warning")
                return redirect_to_assignment_list()
            mark = TeacherResultMark.query.filter_by(
                id=request.form.get("mark_id", type=int),
                submission_id=submission.id,
            ).first()
            if not mark or mark.status != "approved":
                flash("Dhibcaha ardaygan ma aha kuwo la ansixiyey ama xilsaaristan kuma jiraan.", "warning")
                return redirect_to_assignment_list()
            official_result = Result.query.filter_by(
                student_id=mark.student_id,
                exam_id=assignment.exam_id,
                subject_id=assignment.subject_id,
                is_published=True,
            ).first()
            if not official_result:
                flash("Natiijo rasmi ah oo la daabacay looma helin ardaygan; waxba lama beddelin.", "warning")
                return redirect_to_assignment_list()
            if mark.student.is_result_locked:
                flash("Natiijada ardaygan way xiran tahay. Marka hore ka fur ilaalinta natiijada.", "warning")
                return redirect_to_assignment_list()

            mark.status = "draft"
            submission.status = "reopened"
            submission.reviewed_at = datetime.utcnow()
            submission.reviewed_by_id = current_user.id
            assignment.max_submissions = max(
                assignment.max_submissions or 0,
                (submission.submission_count or 0) + 1,
            )
            student_label = f"{mark.student.student_code} · {mark.student.full_name}"
            event_note = f"{student_label} — {reviewer_note}"[:500]
            submission.reviewer_note = event_note
            record_teacher_result_event(
                assignment,
                "student_mark_returned_for_correction",
                submission=submission,
                status_from="approved",
                status_to="draft",
                marks_count=1,
                note=event_note,
            )
            audit(
                "Teacher Result Mark Returned",
                f"Returned approved mark for {student_label} to {assignment.teacher.full_name}: {reviewer_note}",
            )
            flash(f"Dhibcaha {student_label} oo keliya ayaa macallinka loogu celiyey sixitaan. Natiijada rasmiga ahi isma beddelin.", "success")
        elif action == "reopen":
            if not submission or submission.status not in {"submitted", "approved"}:
                flash("Kaliya submission la gudbiyey ama la ansixiyey ayaa dib loo furi karaa.", "warning")
                return redirect_to_assignment_list()
            reviewer_note = (request.form.get("reviewer_note") or "").strip()
            if not reviewer_note:
                flash("Qor sababta dib loogu furayo xaashida natiijada.", "warning")
                return redirect_to_assignment_list()
            reopen_status = "submitted" if submission.status == "submitted" else "approved"
            previous_status = submission.status
            reopened_mark_count = sum(mark.status == reopen_status for mark in submission.marks)
            submission.status = "reopened"
            for mark in submission.marks:
                if mark.status == reopen_status:
                    mark.status = "draft"
            assignment.max_submissions = max(assignment.max_submissions, submission.submission_count + 1)
            submission.reviewer_note = reviewer_note[:500]
            record_teacher_result_event(
                assignment, "returned_for_correction", submission=submission,
                status_from=previous_status, status_to="reopened",
                marks_count=reopened_mark_count, note=reviewer_note,
            )
        elif action == "approve":
            try:
                approved, message, _details = _approve_teacher_result_assignment(
                    assignment,
                    submission,
                    current_user.id,
                    reviewer_note=request.form.get("reviewer_note"),
                    confirm_replace=request.form.get("confirm_replace") == "yes",
                )
            except Exception:
                current_app.logger.exception(
                    "Teacher Result Approval item failed assignment_id=%s",
                    assignment.id,
                )
                approved = False
                message = "Xogtan waxaa ku jira cilad farsamo; maamulka ha baadho."
            flash(message, "success" if approved else "warning")
        else:
            abort(400)
        db.session.commit()
        if action not in {"approve", "return_mark"}:
            flash("Isbeddelka xilsaarista/submission-ka waa la kaydiyey.", "success")
        return redirect_to_assignment_list()

    sort_filter = request.args.get("sort", "newest")
    if sort_filter not in {"newest", "teacher", "class", "subject", "deadline"}:
        sort_filter = "newest"
    summary = {"total": 0, "review": 0, "approved": 0, "draft": 0, "paused": 0, "deleted": 0}

    # Keep dashboard counters aligned with the assignment filters below.  The
    # previous grouped outer join counted approved marks on a partially
    # approved sheet as an approved assignment, which made the card disagree
    # with the actual Approved filter (for example, 90 vs 52).  Counting from
    # the assignment query also keeps each assignment distinct.
    def operational_assignments_query():
        query = TeacherResultAssignment.query.filter(
            TeacherResultAssignment.deleted_at.is_(None)
        )
        query = apply_filter_scope(query)
        if teacher_filter:
            query = query.filter(TeacherResultAssignment.teacher_id == teacher_filter)
        return query

    summary["total"] = operational_assignments_query().count()
    summary["paused"] = operational_assignments_query().filter(
        TeacherResultAssignment.is_active.is_(False)
    ).count()

    has_submitted_submission = TeacherResultAssignment.submissions.any(
        TeacherResultSubmission.status == "submitted"
    )
    has_draft_submission = TeacherResultAssignment.submissions.any(
        TeacherResultSubmission.status.in_(("draft", "reopened"))
    )
    has_approved_submission = TeacherResultAssignment.submissions.any(
        TeacherResultSubmission.status == "approved"
    )
    summary["review"] = operational_assignments_query().filter(
        has_submitted_submission
    ).count()
    summary["draft"] = operational_assignments_query().filter(
        has_draft_submission
    ).count()
    summary["approved"] = operational_assignments_query().filter(
        has_approved_submission
    ).count()

    summary["deleted"] = db.session.query(
        func.count(TeacherResultAssignment.id)
    ).filter(
        TeacherResultAssignment.deleted_at.isnot(None),
        TeacherResultAssignment.academic_year_id == selected_filter_year_id,
        TeacherResultAssignment.exam_id == selected_filter_exam_id,
    ).scalar() or 0
    if teacher_filter:
        summary["deleted"] = db.session.query(
            func.count(TeacherResultAssignment.id)
        ).filter(
            TeacherResultAssignment.deleted_at.isnot(None),
            TeacherResultAssignment.academic_year_id == selected_filter_year_id,
            TeacherResultAssignment.exam_id == selected_filter_exam_id,
            TeacherResultAssignment.teacher_id == teacher_filter,
        ).scalar() or 0

    open_report_count_query = TeacherResultMissingMarkReport.query.join(
        TeacherResultAssignment,
        TeacherResultAssignment.id == TeacherResultMissingMarkReport.assignment_id,
    ).filter(
        TeacherResultMissingMarkReport.status == "open",
        TeacherResultAssignment.deleted_at.is_(None),
    )
    if teacher_filter:
        open_report_count_query = open_report_count_query.filter(
            TeacherResultAssignment.teacher_id == teacher_filter
        )
    open_report_count_query = apply_filter_scope(open_report_count_query)
    summary["missing_reports"] = open_report_count_query.count()

    completed_submission = TeacherResultAssignment.submissions.any(
        TeacherResultSubmission.status.in_(("submitted", "approved"))
    )
    has_mark_activity = TeacherResultAssignment.submissions.any(
        TeacherResultSubmission.marks.any(
            or_(TeacherResultMark.score.isnot(None), TeacherResultMark.last_action.isnot(None))
        )
    )
    has_missing_report = db.session.query(TeacherResultMissingMarkReport.id).filter(
        TeacherResultMissingMarkReport.assignment_id == TeacherResultAssignment.id
    ).exists()
    now = datetime.utcnow()
    soon = now + timedelta(hours=48)
    summary["completed"] = operational_assignments_query().filter(completed_submission).count()
    summary["due_soon"] = operational_assignments_query().filter(
        TeacherResultAssignment.is_active.is_(True),
        TeacherResultAssignment.deadline_at >= now,
        TeacherResultAssignment.deadline_at <= soon,
        ~completed_submission,
    ).count()
    summary["not_started"] = operational_assignments_query().filter(
        TeacherResultAssignment.is_active.is_(True),
        ~completed_submission,
        ~has_mark_activity,
        ~has_missing_report,
    ).count()

    status_filter = request.args.get("status", "all")
    if status_filter not in {
        "all", "review", "approved", "draft", "paused", "missing-reports",
        "deleted", "completed", "due-soon", "not-started",
    }:
        status_filter = "all"
    page = max(request.args.get("page", 1, type=int), 1)
    assignment_query = TeacherResultAssignment.query.options(
        joinedload(TeacherResultAssignment.teacher),
        joinedload(TeacherResultAssignment.academic_year),
        joinedload(TeacherResultAssignment.exam),
        joinedload(TeacherResultAssignment.school_class).joinedload(AcademicClass.academic_level),
        joinedload(TeacherResultAssignment.subject),
        selectinload(TeacherResultAssignment.submissions).joinedload(TeacherResultSubmission.reviewed_by),
        selectinload(TeacherResultAssignment.submissions)
        .selectinload(TeacherResultSubmission.marks)
        .joinedload(TeacherResultMark.student),
    )
    if status_filter == "deleted":
        assignment_query = assignment_query.filter(TeacherResultAssignment.deleted_at.isnot(None))
    else:
        assignment_query = assignment_query.filter(TeacherResultAssignment.deleted_at.is_(None))
    assignment_query = apply_filter_scope(assignment_query)
    if teacher_filter:
        assignment_query = assignment_query.filter(TeacherResultAssignment.teacher_id == teacher_filter)
    if status_filter == "review":
        assignment_query = assignment_query.join(TeacherResultAssignment.submissions).filter(
            TeacherResultSubmission.status == "submitted"
        )
    elif status_filter == "approved":
        assignment_query = assignment_query.join(TeacherResultAssignment.submissions).filter(
            TeacherResultSubmission.status == "approved"
        )
    elif status_filter == "draft":
        assignment_query = assignment_query.join(TeacherResultAssignment.submissions).filter(
            TeacherResultSubmission.status.in_(("draft", "reopened"))
        )
    elif status_filter == "paused":
        assignment_query = assignment_query.filter(TeacherResultAssignment.is_active.is_(False))
    elif status_filter == "missing-reports":
        assignment_query = assignment_query.filter(TeacherResultAssignment.id.in_(
            db.session.query(TeacherResultMissingMarkReport.assignment_id).filter(
                TeacherResultMissingMarkReport.status == "open"
            )
        ))
    elif status_filter == "completed":
        assignment_query = assignment_query.filter(completed_submission)
    elif status_filter == "due-soon":
        assignment_query = assignment_query.filter(
            TeacherResultAssignment.is_active.is_(True),
            TeacherResultAssignment.deadline_at >= now,
            TeacherResultAssignment.deadline_at <= soon,
            ~completed_submission,
        )
    elif status_filter == "not-started":
        assignment_query = assignment_query.filter(
            TeacherResultAssignment.is_active.is_(True),
            ~completed_submission,
            ~has_mark_activity,
            ~has_missing_report,
        )

    if sort_filter == "teacher":
        assignment_query = assignment_query.join(TeacherResultAssignment.teacher).order_by(
            func.lower(Teacher.full_name), TeacherResultAssignment.id.desc()
        )
    elif sort_filter == "class":
        assignment_query = assignment_query.join(TeacherResultAssignment.school_class).order_by(
            func.lower(AcademicClass.name), TeacherResultAssignment.id.desc()
        )
    elif sort_filter == "subject":
        assignment_query = assignment_query.join(TeacherResultAssignment.subject).order_by(
            func.lower(Subject.name), TeacherResultAssignment.id.desc()
        )
    elif sort_filter == "deadline":
        assignment_query = assignment_query.order_by(
            TeacherResultAssignment.deadline_at.is_(None),
            TeacherResultAssignment.deadline_at.asc(),
            TeacherResultAssignment.id.desc(),
        )
    else:
        assignment_query = assignment_query.order_by(
            TeacherResultAssignment.created_at.desc(), TeacherResultAssignment.id.desc()
        )
    pagination = assignment_query.paginate(page=page, per_page=20, error_out=False)
    assignments = pagination.items
    missing_mark_reports = {}
    missing_mark_report_times = {}
    missing_mark_reason_labels = {
        "absent": "Ardeygan imtixaanka uma uusan fadhiisan.",
        "paper_lost": "Warqadihii Imtixaanka/Jawaabaha way lumeen.",
        "paper_damaged": "Warqadihii Imtixaanka/Jawaabaha way wax-yeelloobeen.",
        "paper_unreadable": "Qoraalka warqaddaha Imtixaanka/Jawaabta lama akhrin karo.",
        "other": "Sabab kale",
    }
    missing_mark_reason_icons = {
        "absent": "fa-user-clock",
        "paper_lost": "fa-file-circle-question",
        "paper_damaged": "fa-file-circle-exclamation",
        "paper_unreadable": "fa-file-lines",
        "other": "fa-ellipsis",
    }
    assignment_ids = [item.id for item in assignments]
    if assignment_ids:
        reports = TeacherResultMissingMarkReport.query.options(
            joinedload(TeacherResultMissingMarkReport.student),
            joinedload(TeacherResultMissingMarkReport.teacher),
            joinedload(TeacherResultMissingMarkReport.reported_by),
            joinedload(TeacherResultMissingMarkReport.resolved_by),
            joinedload(TeacherResultMissingMarkReport.resolved_by_mark),
        ).filter(
            TeacherResultMissingMarkReport.assignment_id.in_(assignment_ids)
        ).order_by(
            TeacherResultMissingMarkReport.status,
            TeacherResultMissingMarkReport.created_at.desc(),
            TeacherResultMissingMarkReport.id.desc(),
        ).all()
        for report in reports:
            missing_mark_reports.setdefault(report.assignment_id, []).append(report)
            missing_mark_report_times[report.id] = _submission_time_label(report.created_at)

    reservation_rows = db.session.query(
        TeacherResultAssignment.id,
        TeacherResultAssignment.academic_year_id,
        TeacherResultAssignment.exam_id,
        TeacherResultAssignment.class_id,
        TeacherResultAssignment.subject_id,
    ).all()
    assignment_scope_reservations = [
        {
            "assignment_id": row.id,
            "academic_year_id": row.academic_year_id,
            "exam_id": row.exam_id,
            "class_id": row.class_id,
            "subject_id": row.subject_id,
        }
        for row in reservation_rows
    ]

    review_rows = {}
    review_summaries = {}
    history_rows = {}
    assignments_with_existing_results = set()
    assignment_progress = {}
    submission_time_labels = {}
    history_marks_by_assignment = {}
    result_lookup_keys = set()
    review_rosters = {}
    review_roster_cache = {}
    review_roster_errors = set()
    for assignment in assignments:
        submission = next(iter(assignment.submissions), None)
        if not submission:
            continue
        if submission.submitted_at is not None or submission.status == "submitted":
            submission_time_labels[assignment.id] = _submission_time_label(submission.submitted_at)
        assignment_progress[assignment.id] = {
            "approved": sum(mark.status == "approved" for mark in submission.marks),
            "pending": sum(mark.status == "submitted" for mark in submission.marks),
            "draft": sum(mark.status == "draft" and mark.score is not None for mark in submission.marks),
        }
        history_marks = [mark for mark in submission.marks if mark.score is not None or mark.last_action]
        history_marks_by_assignment[assignment.id] = history_marks
        result_lookup_keys.update(
            (assignment.exam_id, assignment.subject_id, mark.student_id)
            for mark in history_marks
        )
        if submission.status == "submitted":
            roster_key = (
                assignment.academic_year_id,
                assignment.school_class.academic_level_id,
                assignment.class_id,
                assignment.exam_id,
            )
            if roster_key not in review_roster_cache:
                try:
                    review_roster_cache[roster_key] = students_for_scope_query(
                        assignment.academic_year_id,
                        level_id=assignment.school_class.academic_level_id,
                        class_id=assignment.class_id,
                        exam=assignment.exam,
                    ).order_by(Student.full_name, Student.id).all()
                except EnrollmentValidationError:
                    review_roster_cache[roster_key] = None
            students = review_roster_cache[roster_key]
            if students is None:
                review_roster_errors.add(assignment.id)
                students = []
            review_rosters[assignment.id] = students
            result_lookup_keys.update(
                (assignment.exam_id, assignment.subject_id, student.id)
                for student in students
            )

    official_results_by_key = {}
    result_keys = sorted(result_lookup_keys)
    for offset in range(0, len(result_keys), 150):
        key_batch = result_keys[offset:offset + 150]
        key_filters = [
            and_(
                Result.exam_id == exam_id,
                Result.subject_id == subject_id,
                Result.student_id == student_id,
            )
            for exam_id, subject_id, student_id in key_batch
        ]
        for result in Result.query.filter(or_(*key_filters)).all():
            official_results_by_key[(result.exam_id, result.subject_id, result.student_id)] = result

    for assignment in assignments:
        submission = next(iter(assignment.submissions), None)
        if not submission:
            continue
        history_marks = history_marks_by_assignment.get(assignment.id, [])
        history_rows[assignment.id] = []
        for mark in history_marks:
            official_result = official_results_by_key.get(
                (assignment.exam_id, assignment.subject_id, mark.student_id)
            )
            history_rows[assignment.id].append({
                "mark": mark,
                "official_score": official_result.score if official_result else None,
                "can_return": bool(
                    mark.status == "approved"
                    and official_result
                    and official_result.is_published
                    and not mark.student.is_result_locked
                ),
            })
        if submission.status != "submitted":
            continue
        submitted_marks = [mark for mark in submission.marks if mark.status == "submitted" and mark.score is not None]
        if any(
            (assignment.exam_id, assignment.subject_id, mark.student_id) in official_results_by_key
            for mark in submitted_marks
        ):
            assignments_with_existing_results.add(assignment.id)
        marks_by_student = {mark.student_id: mark for mark in submission.marks}
        review_items = []
        for student in review_rosters.get(assignment.id, []):
            mark = marks_by_student.get(student.id)
            official_result = official_results_by_key.get(
                (assignment.exam_id, assignment.subject_id, student.id)
            )
            if mark and mark.score is not None and mark.status in {"submitted", "approved"}:
                review_state = mark.status
            elif mark and mark.score is not None and mark.status == "draft":
                review_state = "draft"
            else:
                review_state = "missing"
            review_items.append({
                "student": student,
                "mark": mark,
                "official_score": official_result.score if official_result else None,
                "review_state": review_state,
                "revisions": [],
                "edit_count": 0,
            })
        review_rows[assignment.id] = review_items
        review_summaries[assignment.id] = {
            "total": len(review_items),
            "submitted": sum(item["review_state"] == "submitted" for item in review_items),
            "approved": sum(item["review_state"] == "approved" for item in review_items),
            "draft": sum(item["review_state"] == "draft" for item in review_items),
            "missing": sum(item["review_state"] == "missing" for item in review_items),
            "roster_error": assignment.id in review_roster_errors,
        }
    history_mark_ids = [
        item["mark"].id
        for rows in history_rows.values()
        for item in rows
    ]
    revisions_by_mark = {}
    if history_mark_ids:
        revisions = TeacherResultMarkRevision.query.filter(
            TeacherResultMarkRevision.mark_id.in_(history_mark_ids)
        ).order_by(TeacherResultMarkRevision.created_at, TeacherResultMarkRevision.id).all()
        for revision in revisions:
            occurred_at = revision.created_at
            if occurred_at.tzinfo is None:
                occurred_at = occurred_at.replace(tzinfo=ZoneInfo("UTC"))
            revisions_by_mark.setdefault(revision.mark_id, []).append({
                "record": revision,
                "time_label": occurred_at.astimezone(ZoneInfo("Africa/Mogadishu")).strftime("%d/%m/%Y · %I:%M %p"),
            })
    for rows in history_rows.values():
        for item in rows:
            item["revisions"] = revisions_by_mark.get(item["mark"].id, [])
            item["edit_count"] = sum(
                revision["record"].is_change for revision in item["revisions"]
            )
    for rows in review_rows.values():
        for item in rows:
            mark = item["mark"]
            if mark:
                item["revisions"] = revisions_by_mark.get(mark.id, [])
                item["edit_count"] = sum(
                    revision["record"].is_change for revision in item["revisions"]
                )
    deadline_labels = {
        item.id: item.deadline_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Africa/Mogadishu"))
        for item in assignments if item.deadline_at
    }
    teachers = Teacher.query.filter_by(is_active=True, employment_status="Active").order_by(Teacher.full_name).all()
    unlinked_staff_users = (
        User.query
        .filter(User.role == "staff", ~User.teacher_profile.has())
        .order_by(User.full_name, User.username)
        .all()
    )
    years = filter_years
    year_levels = (
        AcademicYearLevel.query
        .join(AcademicYear, AcademicYear.id == AcademicYearLevel.academic_year_id)
        .options(joinedload(AcademicYearLevel.legacy_level))
        .filter(AcademicYearLevel.is_active.is_(True), AcademicYearLevel.legacy_level_id.isnot(None))
        .order_by(AcademicYear.is_current.desc(), AcademicYear.name.desc(), AcademicYearLevel.sort_order, AcademicYearLevel.name)
        .all()
    )
    year_levels = [item for item in year_levels if item.legacy_level and item.legacy_level.is_active]
    year_level_ids = {item.id for item in year_levels}
    year_classes = (
        AcademicYearClass.query
        .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
        .options(
            joinedload(AcademicYearClass.legacy_class),
            joinedload(AcademicYearClass.academic_year_level),
        )
        .filter(AcademicYearClass.is_active.is_(True), AcademicYearClass.legacy_class_id.isnot(None))
        .order_by(AcademicYearClass.sort_order, AcademicYearClass.name)
        .all()
    )
    year_classes = [
        item for item in year_classes
        if item.legacy_class and item.legacy_class.is_active
        and item.academic_year_level and item.academic_year_level.is_active
        and item.academic_year_level_id in year_level_ids
        and item.academic_year_level.legacy_level_id == item.legacy_class.academic_level_id
    ]
    year_subjects = (
        AcademicYearSubject.query
        .options(
            joinedload(AcademicYearSubject.legacy_subject),
            joinedload(AcademicYearSubject.academic_year_level),
        )
        .filter_by(is_active=True, subject_kind="exam")
        .filter(AcademicYearSubject.legacy_subject_id.isnot(None))
        .order_by(AcademicYearSubject.sort_order, AcademicYearSubject.name)
        .all()
    )
    subject_exclusions = AcademicYearClassSubjectExclusion.query.filter(
        AcademicYearClassSubjectExclusion.academic_year_class_id.in_([item.id for item in year_classes] or {-1}),
        AcademicYearClassSubjectExclusion.academic_year_subject_id.in_([item.id for item in year_subjects] or {-1}),
    ).all()
    excluded_classes_by_subject = {}
    for exclusion in subject_exclusions:
        excluded_classes_by_subject.setdefault(exclusion.academic_year_subject_id, set()).add(
            exclusion.academic_year_class_id
        )
    year_subjects = [
        item for item in year_subjects
        if item.legacy_subject and item.legacy_subject.is_active
        and item.academic_year_level and item.academic_year_level.is_active
        and item.academic_year_level_id in year_level_ids
        and item.academic_year_level.academic_year_id == item.academic_year_id
        and item.academic_year_level.legacy_level_id
        and (item.legacy_subject.academic_level_id is None
             or item.legacy_subject.academic_level_id == item.academic_year_level.legacy_level_id)
    ]
    exams = (
        Exam.query
        .options(joinedload(Exam.academic_year))
        .filter_by(is_active=True)
        .order_by(Exam.academic_year_id.desc(), Exam.sort_order, Exam.name)
        .all()
    )
    selected_year_id = request.args.get("setup_year_id", type=int)
    if selected_year_id not in {item.id for item in years}:
        selected_year_id = next((item.id for item in years if item.is_current), years[0].id if years else None)
    available_levels = [item for item in year_levels if item.academic_year_id == selected_year_id]
    selected_year_level_id = request.args.get("setup_level_id", type=int)
    if selected_year_level_id not in {item.id for item in available_levels}:
        selected_year_level_id = available_levels[0].id if len(available_levels) == 1 else None
    available_year_ids = {item.id for item in years}
    active_exam_ids = {item.id for item in exams}
    active_class_ids = {item.id for item in year_classes}
    active_subject_ids = {item.id for item in year_subjects}
    assignment_year_ids = {assignment.academic_year_id for assignment in assignments}
    assignment_level_ids = {assignment.school_class.academic_level_id for assignment in assignments}
    assignment_class_ids = {assignment.class_id for assignment in assignments}
    assignment_subject_ids = {assignment.subject_id for assignment in assignments}
    scope_year_levels = []
    scope_year_classes = []
    scope_year_subjects = []
    if assignment_year_ids and assignment_level_ids:
        scope_year_levels = (
            AcademicYearLevel.query
            .filter(
                AcademicYearLevel.academic_year_id.in_(assignment_year_ids),
                AcademicYearLevel.legacy_level_id.in_(assignment_level_ids),
            )
            .order_by(AcademicYearLevel.id)
            .all()
        )
    if assignment_year_ids and assignment_class_ids:
        scope_year_classes = (
            AcademicYearClass.query
            .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
            .options(joinedload(AcademicYearClass.academic_year_level))
            .filter(
                AcademicYearLevel.academic_year_id.in_(assignment_year_ids),
                AcademicYearClass.legacy_class_id.in_(assignment_class_ids),
            )
            .order_by(AcademicYearClass.id)
            .all()
        )
    scope_level_ids = {item.id for item in scope_year_levels}
    if assignment_year_ids and scope_level_ids and assignment_subject_ids:
        scope_year_subjects = (
            AcademicYearSubject.query
            .filter(
                AcademicYearSubject.academic_year_id.in_(assignment_year_ids),
                AcademicYearSubject.academic_year_level_id.in_(scope_level_ids),
                AcademicYearSubject.legacy_subject_id.in_(assignment_subject_ids),
                AcademicYearSubject.subject_kind == "exam",
                AcademicYearSubject.is_active.is_(True),
            )
            .order_by(AcademicYearSubject.id)
            .all()
        )
    year_level_by_scope = {}
    for item in scope_year_levels:
        year_level_by_scope.setdefault((item.academic_year_id, item.legacy_level_id), item)
    year_class_by_scope = {}
    year_class_by_year_scope = {}
    for item in scope_year_classes:
        year_class_by_scope.setdefault((item.academic_year_level_id, item.legacy_class_id), item)
        year_class_by_year_scope.setdefault(
            (item.academic_year_level.academic_year_id, item.legacy_class_id), item
        )
    year_subject_by_scope = {}
    for item in scope_year_subjects:
        year_subject_by_scope.setdefault(
            (item.academic_year_id, item.academic_year_level_id, item.legacy_subject_id), item
        )
    assignment_scope_details = {}
    for assignment in assignments:
        year_level = year_level_by_scope.get(
            (assignment.academic_year_id, assignment.school_class.academic_level_id)
        )
        year_class = (
            year_class_by_scope.get((year_level.id, assignment.class_id))
            if year_level else year_class_by_year_scope.get((assignment.academic_year_id, assignment.class_id))
        )
        if year_level is None and year_class:
            year_level = year_class.academic_year_level
        year_subject = year_subject_by_scope.get(
            (assignment.academic_year_id, year_level.id, assignment.subject_id)
        ) if year_level else None
        subject_available = bool(
            year_subject and year_class
            and year_class.id not in excluded_classes_by_subject.get(year_subject.id, set())
        )
        assignment_scope_details[assignment.id] = {
            "level_name": year_level.name if year_level else (assignment.school_class.academic_level.name if assignment.school_class.academic_level else ""),
            "class_name": year_class.name if year_class else assignment.school_class.name,
            "subject_name": year_subject.name if year_subject else assignment.subject.name,
            "academic_year_level_id": year_level.id if year_level else None,
            "academic_year_class_id": year_class.id if year_class else None,
            "academic_year_subject_id": year_subject.id if year_subject else None,
            "subject_available": subject_available,
            "editable": bool(
                assignment.teacher.is_active
                and assignment.teacher.employment_status == "Active"
                and assignment.academic_year_id in available_year_ids
                and assignment.exam_id in active_exam_ids
                and year_level and year_level.id in year_level_ids
                and year_class and year_class.id in active_class_ids
                and year_subject and year_subject.id in active_subject_ids
                and subject_available
            ),
        }
    announcement_school_id = None
    announcement_now = datetime.utcnow()
    announcement_scope = (
        TeacherAnnouncement.school_id.is_(None)
        if announcement_school_id is None
        else TeacherAnnouncement.school_id == announcement_school_id
    )
    teacher_announcement_summary = {
        "active": TeacherAnnouncement.query.filter(
            announcement_scope,
            TeacherAnnouncement.is_active.is_(True),
            or_(TeacherAnnouncement.starts_at.is_(None), TeacherAnnouncement.starts_at <= announcement_now),
            or_(TeacherAnnouncement.expires_at.is_(None), TeacherAnnouncement.expires_at > announcement_now),
        ).count(),
    }
    return render_template(
        "admin/teachers/result_entry_setup.html",
        assignments=assignments, teachers=teachers, unlinked_staff_users=unlinked_staff_users,
        years=years, exams=exams,
        year_levels=year_levels, year_classes=year_classes, year_subjects=year_subjects,
        selected_year_id=selected_year_id, selected_year_level_id=selected_year_level_id,
        assignment_scope_reservations=assignment_scope_reservations,
        assignment_scope_details=assignment_scope_details,
        excluded_classes_by_subject=excluded_classes_by_subject,
        pagination=pagination,
        deadline_labels=deadline_labels,
        review_rows=review_rows,
        review_summaries=review_summaries,
        missing_mark_reports=missing_mark_reports,
        missing_mark_report_times=missing_mark_report_times,
        missing_mark_reason_labels=missing_mark_reason_labels,
        missing_mark_reason_icons=missing_mark_reason_icons,
        missing_mark_reason_label=lambda reason, gender=None: (
            "Ardeyaddan imtixaanka uma aysan fadhiisan."
            if reason == "absent" and str(gender or "").strip().lower() == "female"
            else missing_mark_reason_labels.get(reason, missing_mark_reason_labels["other"])
        ),
        submission_time_labels=submission_time_labels,
        history_rows=history_rows,
        assignment_progress=assignment_progress,
        assignments_with_existing_results=assignments_with_existing_results,
        summary=summary, status_filter=status_filter, teacher_filter=teacher_filter,
        sort_filter=sort_filter,
        filter_years=filter_years,
        filter_exams=filter_exams,
        selected_filter_year=selected_filter_year,
        selected_filter_exam=selected_filter_exam,
        selected_filter_year_id=selected_filter_year_id,
        selected_filter_exam_id=selected_filter_exam_id,
        teacher_announcement_summary=teacher_announcement_summary,
    )


@teachers_bp.route("/result-entry/<int:assignment_id>/print")
def print_result_entry_assignment(assignment_id):
    """Render a printable, class-specific marks roster for an assignment."""
    assignment = TeacherResultAssignment.query.filter_by(id=assignment_id).first_or_404()
    if assignment.deleted_at:
        abort(404)
    if (
        not assignment.teacher
        or not assignment.academic_year
        or not assignment.exam
        or not assignment.school_class
        or not assignment.subject
        or assignment.exam.academic_year_id != assignment.academic_year_id
    ):
        abort(409, "The assignment no longer matches a valid academic scope.")

    year_level, year_class = _year_scope_ids_from_legacy(
        assignment.academic_year_id,
        assignment.school_class.academic_level_id,
        assignment.class_id,
    )
    if (
        not year_level
        or not year_class
        or year_class.academic_year_level_id != year_level.id
        or year_class.legacy_class_id != assignment.class_id
    ):
        abort(409, "The assignment's academic-year class scope is no longer valid.")

    grouped_assignments = (
        TeacherResultAssignment.query
        .filter_by(
            teacher_id=assignment.teacher_id,
            academic_year_id=assignment.academic_year_id,
            exam_id=assignment.exam_id,
            class_id=assignment.class_id,
        )
        .filter(TeacherResultAssignment.deleted_at.is_(None))
        .all()
    )
    subject_ids = {item.subject_id for item in grouped_assignments}
    year_subjects = (
        AcademicYearSubject.query
        .filter_by(
            academic_year_id=assignment.academic_year_id,
            academic_year_level_id=year_level.id,
            subject_kind="exam",
        )
        .filter(AcademicYearSubject.legacy_subject_id.in_(subject_ids))
        .order_by(AcademicYearSubject.sort_order, AcademicYearSubject.name, AcademicYearSubject.id)
        .all()
    )
    year_subject_by_legacy_id = {}
    for item in year_subjects:
        year_subject_by_legacy_id.setdefault(item.legacy_subject_id, item)

    subject_rows = []
    for item in grouped_assignments:
        subject = item.subject
        year_subject = year_subject_by_legacy_id.get(item.subject_id)
        maximum = resolve_subject_max_score(
            subject,
            exam=assignment.exam,
            academic_year_level_id=year_level.id,
            academic_level_id=assignment.school_class.academic_level_id,
        )
        subject_rows.append({
            "assignment": item,
            "name": year_subject.name if year_subject else subject.name,
            "sort_order": year_subject.sort_order if year_subject else 10**9,
            "max_score": format(maximum.normalize(), "f") if maximum else "0",
        })
    subject_rows.sort(key=lambda row: (row["sort_order"], row["name"].casefold(), row["assignment"].id))

    students = (
        students_for_scope_query(
            assignment.academic_year_id,
            level_id=assignment.school_class.academic_level_id,
            class_id=assignment.class_id,
            exam=assignment.exam,
        )
        .order_by(Student.full_name)
        .all()
    )
    male_count = sum(
        str(student.gender or "").strip().casefold() in {"male", "m", "lab"}
        for student in students
    )
    female_count = sum(
        str(student.gender or "").strip().casefold() in {"female", "f", "dhedig"}
        for student in students
    )
    students_per_page = 19
    student_pages = [
        students[index:index + students_per_page]
        for index in range(0, len(students), students_per_page)
    ] or [[]]
    subject_groups = [subject_rows[index:index + 4] for index in range(0, len(subject_rows), 4)]
    pages = []
    total_pages = len(student_pages) * len(subject_groups)
    for subjects in subject_groups:
        for student_index, student_page in enumerate(student_pages):
            first_student_number = student_index * students_per_page + 1
            pages.append({
                "subjects": subjects,
                "students": student_page,
                "page_number": len(pages) + 1,
                "total_pages": total_pages,
                "student_range": (
                    first_student_number,
                    min((student_index + 1) * students_per_page, len(students)),
                ),
            })

    printed_at = datetime.now(ZoneInfo("Africa/Mogadishu"))
    somali_weekdays = ("Isniin", "Talaado", "Arbaco", "Khamiis", "Jumca", "Sabti", "Axad")
    english_months = (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    )
    printed_date = (
        f"{somali_weekdays[printed_at.weekday()]}, "
        f"{english_months[printed_at.month - 1]} {printed_at.day}, {printed_at.year}"
    )

    return render_template(
        "admin/teachers/result_entry_print.html",
        assignment=assignment,
        year_level=year_level,
        year_class=year_class,
        pages=pages,
        student_count=len(students),
        male_count=male_count,
        female_count=female_count,
        printed_date=printed_date,
        printed_time=printed_at.strftime("%I:%M %p"),
    )


@teachers_bp.route("/result-entry/<int:assignment_id>/change-request")
def result_entry_change_request(assignment_id):
    """Render a generic, manually completed score-change request form."""
    assignment = TeacherResultAssignment.query.filter_by(id=assignment_id).first_or_404()
    if assignment.deleted_at:
        abort(404)
    if (
        not assignment.teacher
        or not assignment.academic_year
        or not assignment.exam
        or not assignment.school_class
        or not assignment.subject
        or assignment.exam.academic_year_id != assignment.academic_year_id
    ):
        abort(409, "The assignment no longer matches a valid academic scope.")

    printed_at = datetime.now(ZoneInfo("Africa/Mogadishu"))
    return render_template(
        "admin/teachers/result_entry_change_request.html",
        assignment=assignment,
        row_numbers=range(1, 21),
        printed_date=printed_at.strftime("%B %d, %Y"),
        printed_time=printed_at.strftime("%I:%M:%S %p"),
    )


@teachers_bp.route("/result-entry/history")
def result_entry_history():
    query, filters, date_error = _teacher_result_history_query()
    total = query.count()
    page_size = 40
    page_count = max(1, (total + page_size - 1) // page_size)
    page = min(max(1, request.args.get("page", 1, type=int) or 1), page_count)
    events = query.order_by(TeacherResultEvent.created_at.desc(), TeacherResultEvent.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    event_counts = dict(query.with_entities(
        TeacherResultEvent.event_type, func.count(TeacherResultEvent.id)
    ).group_by(TeacherResultEvent.event_type).all())
    mogadishu = ZoneInfo("Africa/Mogadishu")
    event_times = {
        item.id: item.created_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(mogadishu)
        for item in events
    }
    filter_options = {
        "teachers": [row[0] for row in db.session.query(TeacherResultEvent.teacher_name).distinct().order_by(TeacherResultEvent.teacher_name).all() if row[0]],
        "years": [row[0] for row in db.session.query(TeacherResultEvent.academic_year_name).distinct().order_by(TeacherResultEvent.academic_year_name.desc()).all() if row[0]],
        "exams": [row[0] for row in db.session.query(TeacherResultEvent.exam_name).distinct().order_by(TeacherResultEvent.exam_name).all() if row[0]],
    }
    summary = {
        "total": total,
        "submitted": event_counts.get("submitted", 0) + event_counts.get("resubmitted", 0),
        "approved": event_counts.get("approved", 0) + event_counts.get("partially_approved", 0),
        "returned": event_counts.get("returned_for_correction", 0),
    }
    return render_template(
        "admin/teachers/result_entry_history.html",
        events=events,
        event_times=event_times,
        event_labels=RESULT_EVENT_LABELS,
        event_icons=RESULT_EVENT_ICONS,
        status_labels=RESULT_STATUS_LABELS,
        filters=filters,
        filter_options=filter_options,
        summary=summary,
        page=page,
        page_count=page_count,
        date_error=date_error,
    )


@teachers_bp.route("/result-entry/history/<int:event_id>/delete", methods=["POST"])
def delete_result_entry_history_event(event_id):
    event = db.session.get(TeacherResultEvent, event_id)
    if event is None:
        abort(404)
    if request.form.get("confirmation", "").strip() != "TIRTIR":
        flash("Dhacdada lama tirtirin. Ku qor TIRTIR si aad u xaqiijiso tallaabadan joogtada ah.", "warning")
    else:
        audit(
            "Teacher Result History Event Permanently Deleted",
            f"Deleted event #{event.id} ({event.event_type}) for {event.teacher_name}; "
            f"{event.academic_year_name} / {event.exam_name} / {event.class_name} / {event.subject_name}; "
            f"event date={event.created_at.isoformat() if event.created_at else 'unknown'}. "
            "Underlying marks, submissions, and official results were not changed.",
        )
        db.session.delete(event)
        db.session.commit()
        flash("Dhacdada taariikhda si joogto ah ayaa loo tirtiray; dhibcaha iyo natiijooyinka ardaydu ma isbeddelin.", "success")

    filter_args = {
        key: request.args.get(key, "").strip()
        for key in ("q", "teacher", "year", "exam", "event_type", "from_date", "to_date")
    }
    filter_args = {key: value for key, value in filter_args.items() if value}
    filter_args["page"] = max(request.args.get("page", 1, type=int) or 1, 1)
    return redirect(url_for("admin_teachers.result_entry_history", **filter_args))


@teachers_bp.route("/result-entry/history/export.xlsx")
def export_result_entry_history():
    query, filters, _ = _teacher_result_history_query()
    events = query.order_by(TeacherResultEvent.created_at.desc(), TeacherResultEvent.id.desc()).limit(20000).all()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Taariikhda Natiijooyinka"
    sheet.append([
        "Waqtiga (EAT)", "Dhacdada", "Macallinka", "Koodhka", "Sannad-dugsiyeedka",
        "Imtixaanka", "Heerka", "Fasalka", "Maaddada", "Xaaladdii hore",
        "Xaaladda cusub", "Tirada dhibcaha", "Maamulaha", "Faahfaahin",
    ])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:N{len(events) + 1}"
    mogadishu = ZoneInfo("Africa/Mogadishu")
    for event in events:
        local_time = event.created_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(mogadishu)
        sheet.append([
            local_time.strftime("%Y-%m-%d %I:%M %p"),
            RESULT_EVENT_LABELS.get(event.event_type, event.event_type),
            event.teacher_name, event.teacher_code or "", event.academic_year_name,
            event.exam_name, event.level_name or "", event.class_name, event.subject_name,
            RESULT_STATUS_LABELS.get(event.status_from, event.status_from or ""),
            RESULT_STATUS_LABELS.get(event.status_to, event.status_to or ""),
            event.marks_count, event.actor_name or "", event.note or "",
        ])
    for column, width in {"A": 22, "B": 30, "C": 28, "D": 14, "E": 18, "F": 25, "G": 18, "H": 18, "I": 22, "J": 20, "K": 20, "L": 16, "M": 24, "N": 52}.items():
        sheet.column_dimensions[column].width = width
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return send_file(
        output,
        as_attachment=True,
        download_name="teacher-result-entry-history.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@teachers_bp.route("/list")
def teacher_list():
    filters = {
        "q": request.args.get("q", "").strip(),
        "department": request.args.get("department", "").strip(),
        "academic_level_id": request.args.get("academic_level_id", "").strip(),
        "employment_status": request.args.get("employment_status", "").strip(),
        "subject_id": request.args.get("subject_id", "").strip(),
        "class_id": request.args.get("class_id", "").strip(),
        "account_status": request.args.get("account_status", "").strip(),
    }
    page = max(request.args.get("page", 1, type=int), 1)
    per_page = 15
    pagination = teacher_list_query(filters).options(
        selectinload(Teacher.user),
        selectinload(Teacher.academic_levels),
        selectinload(Teacher.classes).joinedload(AcademicClass.academic_level),
        selectinload(Teacher.subjects),
    ).paginate(page=page, per_page=per_page, error_out=False)
    departments = [
        row[0]
        for row in db.session.query(Teacher.department).filter(Teacher.department.isnot(None), Teacher.department != "").distinct().order_by(Teacher.department).all()
    ]
    teacher_scope_names = {}
    for item in pagination.items:
        levels_by_id = {level.id: level.name for level in item.academic_levels}
        levels_by_id.update({school_class.academic_level.id: school_class.academic_level.name for school_class in item.classes if school_class.academic_level})
        teacher_scope_names[item.id] = {
            "levels": sorted(levels_by_id.values(), key=str.casefold),
            "classes": [f"{school_class.name}" for school_class in sorted(item.classes, key=lambda value: (value.academic_level.sort_order, value.sort_order, value.name.casefold()))],
        }
    return render_template(
        "admin/teachers/list.html",
        teachers=pagination.items,
        pagination=pagination,
        filters=filters,
        teacher_scope_names=teacher_scope_names,
        departments=departments,
        subjects=Subject.query.filter_by(is_active=True).order_by(Subject.sort_order, Subject.name).all(),
        classes=AcademicClass.query.filter_by(is_active=True).order_by(AcademicClass.academic_level_id, AcademicClass.sort_order, AcademicClass.name).all(),
        academic_levels=AcademicLevel.query.filter_by(is_active=True).order_by(AcademicLevel.sort_order, AcademicLevel.name).all(),
        account_summary={
            "total": Teacher.query.count(),
            "linked": Teacher.query.filter(Teacher.user_id.isnot(None)).count(),
            "enabled": Teacher.query.filter(
                Teacher.is_active.is_(True),
                Teacher.employment_status == "Active",
                Teacher.user.has(User.is_active.is_(True)),
            ).count(),
            "missing": Teacher.query.filter(Teacher.user_id.is_(None)).count(),
        },
    )


@teachers_bp.route("/new", methods=["GET", "POST"])
@teachers_bp.route("/<int:teacher_id>/edit", methods=["GET", "POST"])
def teacher_form(teacher_id=None):
    teacher = (db.session.get(Teacher, teacher_id) or abort(404)) if teacher_id else Teacher()
    return_to = _teacher_list_return_url(
        request.form.get("return_to") if request.method == "POST" else request.args.get("return_to")
    )
    settings = get_teacher_settings()
    scope_data = _teacher_profile_scopes(teacher)
    selected_portal_user_id = request.args.get("user_id", type=int)
    if request.method == "POST":
        selected_portal_user_id = request.form.get("existing_user_id", type=int)
    linkable_staff_users = (
        User.query
        .filter(User.role == "staff", ~User.teacher_profile.has())
        .order_by(User.full_name, User.username)
        .all()
    ) if not teacher.user_id else []
    selected_portal_user = next(
        (item for item in linkable_staff_users if item.id == selected_portal_user_id), None
    )
    if selected_portal_user and not teacher.id:
        teacher.full_name = teacher.full_name or selected_portal_user.full_name

    if request.method == "POST":
        try:
            if selected_portal_user_id:
                if teacher.user_id:
                    raise ValueError("Macallinkan akoon ayuu hore ugu xiran yahay; akoon kale laguma beddeli karo form-kan.")
                selected_portal_user = db.session.get(User, selected_portal_user_id)
                linked_profile = Teacher.query.filter_by(user_id=selected_portal_user_id).first()
                if (
                    not selected_portal_user
                    or selected_portal_user.role != "staff"
                    or (linked_profile and linked_profile.id != teacher.id)
                ):
                    raise ValueError("Akoonka la doortay ma aha staff aan macallin kale ku xirnayn.")
                teacher.user_id = selected_portal_user.id

            teacher.teacher_id = request.form["teacher_id"].strip()
            if not teacher.teacher_id:
                raise ValueError("Teacher ID is required and must be entered manually.")
            existing_id = Teacher.query.filter(Teacher.teacher_id == teacher.teacher_id, Teacher.id != teacher.id).first()
            if existing_id:
                raise ValueError("Teacher ID already exists.")

            manual_code = request.form.get("teacher_code", "").strip()
            if manual_code:
                if manual_code != (teacher.teacher_code or ""):
                    teacher.teacher_code = generate_teacher_code(manual_code=manual_code)
            elif not teacher.teacher_code:
                teacher.teacher_code = generate_teacher_code()

            teacher.full_name = request.form["full_name"].strip()
            teacher.gender = request.form.get("gender") or None
            teacher.phone = request.form.get("phone", "").strip()
            teacher.email = request.form.get("email", "").strip()
            if "address" in request.form:
                teacher.address = request.form.get("address", "").strip()
            if "emergency_contact" in request.form:
                teacher.emergency_contact = request.form.get("emergency_contact", "").strip()
            if "employment_status" in request.form:
                teacher.employment_date = parse_teacher_form_dates(request.form.get("employment_date"))
                teacher.employment_type = request.form.get("employment_type") or "Full Time"
                teacher.qualification = request.form.get("qualification", "").strip()
                teacher.years_experience = int(request.form.get("years_experience") or 0)
                teacher.department = request.form.get("department", "").strip()
                teacher.employment_status = request.form.get("employment_status") or settings.get("teacher_default_status") or "Active"
                teacher.is_active = teacher.employment_status == "Active"

            photo = request.files.get("photo")
            if photo and photo.filename:
                if not allowed_file(photo.filename, ALLOWED_PHOTOS):
                    raise ValueError("Photo must be JPG, PNG, or WEBP.")
                teacher.photo_path = upload_image(photo, "school/teachers")

            def posted_ids(field):
                values = request.form.getlist(field)
                if any(not value.isdigit() or int(value) < 1 for value in values):
                    raise ValueError("Xulashada heerka, fasalka, qaybta ama maaddadu sax ma aha.")
                return list(dict.fromkeys(int(value) for value in values))

            def selected_records(model, ids, existing_ids):
                records = model.query.filter(model.id.in_(ids)).all() if ids else []
                if len(records) != len(ids) or any(
                    not record.is_active and record.id not in existing_ids for record in records
                ):
                    raise ValueError("Waxaa la doortay xog aan jirin ama aan hadda firfircoonayn.")
                return records

            existing_level_ids = scope_data["linked_level_ids"]
            existing_class_ids = scope_data["linked_class_ids"]
            existing_section_ids = scope_data["linked_section_ids"]
            existing_subject_ids = scope_data["linked_subject_ids"]
            selected_level_ids = posted_ids("academic_level_ids")
            selected_class_ids = posted_ids("academic_class_ids")
            selected_section_ids = posted_ids("academic_section_ids")
            selected_subject_ids = posted_ids("subject_ids")

            allowed_ids = (
                (selected_level_ids, scope_data["current_level_ids"] | existing_level_ids),
                (selected_class_ids, scope_data["current_class_ids"] | existing_class_ids),
                (selected_section_ids, scope_data["current_section_ids"] | existing_section_ids),
                (selected_subject_ids, scope_data["current_subject_ids"] | existing_subject_ids),
            )
            if any(set(ids) - allowed for ids, allowed in allowed_ids):
                raise ValueError("Heer, fasal, qayb ama maaddo laguma diiwaangelin qaab-dhismeedka sanad-dugsiyeedka hadda.")

            selected_levels = selected_records(AcademicLevel, selected_level_ids, existing_level_ids)
            selected_classes = selected_records(AcademicClass, selected_class_ids, existing_class_ids)
            selected_sections = selected_records(AcademicSection, selected_section_ids, existing_section_ids)
            selected_subjects = selected_records(Subject, selected_subject_ids, existing_subject_ids)
            selected_class_id_set = {item.id for item in selected_classes}
            if any(section.academic_class_id not in selected_class_id_set for section in selected_sections):
                raise ValueError("Qaybta ardaydu waxay u baahan tahay in fasalkeeda la doorto.")

            level_ids = {item.id for item in selected_levels}
            level_ids.update(item.academic_level_id for item in selected_classes)
            level_ids.update(item.academic_level_id for item in selected_subjects if item.academic_level_id)
            teacher.academic_levels = AcademicLevel.query.filter(AcademicLevel.id.in_(level_ids)).all() if level_ids else []
            teacher.classes = selected_classes
            teacher.sections = selected_sections
            teacher.subjects = selected_subjects

            db.session.add(teacher)
            db.session.flush()

            username = request.form.get("username", "").strip() or default_teacher_username(teacher)
            password = request.form.get("password", "")
            confirm = request.form.get("confirm_password", "")
            create_account = bool(request.form.get("create_account"))
            if selected_portal_user_id or create_account or teacher.user_id:
                if password and password != confirm:
                    raise ValueError("Passwords do not match.")
                had_portal_account = bool(teacher.user_id)
                create_or_update_teacher_user(
                    teacher,
                    username=username,
                    password=password,
                    account_active=request.form.get("account_active") == "on",
                    force_change=bool(request.form.get("force_password_change")),
                )
                if password:
                    actor = current_user.username if current_user.is_authenticated else "maamulka"
                    action = "Password Reset by Admin" if had_portal_account else "Password Set by Admin"
                    log_teacher_activity(
                        teacher,
                        action,
                        f"Maamulaha @{actor} ayaa dejiyey furaha gelitaanka. Qiimaha furaha lama kaydin.",
                    )

            log_teacher_activity(teacher, "Profile Updated", f"Saved teacher {teacher.teacher_id} / {teacher.teacher_code}")
            audit("Teacher Updates", f"Saved teacher {teacher.teacher_id} ({teacher.teacher_code})")
            db.session.commit()
            flash("Teacher saved successfully.", "success")
            return redirect(return_to)
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "danger")

    return render_template(
        "admin/teachers/form.html",
        teacher=teacher,
        current_academic_year=scope_data["year"],
        scope_groups=scope_data["groups"],
        shared_subjects=scope_data["shared_subjects"],
        linked_level_ids=scope_data["linked_level_ids"],
        settings=settings,
        default_username=default_teacher_username(teacher) if teacher.teacher_id else "",
        linkable_staff_users=linkable_staff_users,
        selected_portal_user=selected_portal_user,
        selected_portal_user_id=selected_portal_user_id,
        return_to=return_to,
    )


@teachers_bp.route("/<int:teacher_id>")
def teacher_view(teacher_id):
    teacher = db.session.get(Teacher, teacher_id) or abort(404)
    performance = teacher_performance_data(teacher)[0]
    activity = teacher_activity_summary(teacher)
    password_events = TeacherActivity.query.filter_by(teacher_id=teacher.id).filter(
        TeacherActivity.action.in_((
            "Password Set by Admin",
            "Password Reset by Admin",
            "Password Changed by Teacher",
            "Password Change",
            "Password Reset Requested",
            "Password Reset Request",
        ))
    ).order_by(TeacherActivity.created_at.desc(), TeacherActivity.id.desc()).limit(20).all()
    return render_template(
        "admin/teachers/view.html",
        teacher=teacher,
        performance=performance,
        activity=activity,
        password_events=password_events,
        permissions=teacher_permission_set(teacher),
    )


@teachers_bp.route("/<int:teacher_id>/delete", methods=["POST"])
def delete_teacher(teacher_id):
    teacher = db.session.get(Teacher, teacher_id) or abort(404)
    code = teacher.teacher_code
    teacher_id_value = teacher.teacher_id
    if teacher.user_id:
        user = teacher.user
        teacher.user_id = None
        db.session.flush()
        db.session.delete(user)
    db.session.delete(teacher)
    audit("Teacher Updates", f"Deleted teacher {teacher_id_value} ({code})")
    db.session.commit()
    flash("Teacher deleted.", "success")
    return redirect(url_for("admin_teachers.teacher_list"))


@teachers_bp.route("/<int:teacher_id>/permissions", methods=["GET", "POST"])
def teacher_permissions(teacher_id):
    teacher = db.session.get(Teacher, teacher_id) or abort(404)
    if request.method == "POST":
        posted = request.form.getlist("permissions")
        set_teacher_permissions(teacher, posted)
        log_teacher_activity(teacher, "Permissions Updated", ", ".join(posted))
        audit("Teacher Permissions", f"Updated permissions for {teacher.teacher_id}")
        db.session.commit()
        flash("Teacher permissions saved.", "success")
        return redirect(url_for("admin_teachers.teacher_permissions", teacher_id=teacher.id))
    return render_template(
        "admin/teachers/permissions.html",
        teacher=teacher,
        permissions=TEACHER_PERMISSIONS,
        active_permissions=teacher_permission_set(teacher),
    )


@teachers_bp.route("/performance")
def performance():
    selected_id = request.args.get("teacher_id", type=int)
    teacher = db.session.get(Teacher, selected_id) if selected_id else None
    payloads = teacher_performance_data(teacher)
    return render_template(
        "admin/teachers/performance.html",
        payloads=payloads,
        teachers=Teacher.query.order_by(Teacher.full_name).all(),
        selected_id=selected_id,
    )


@teachers_bp.route("/activity")
def activity():
    teacher_id = request.args.get("teacher_id", type=int)
    teachers = Teacher.query.order_by(Teacher.full_name).all()
    summaries = []
    if teacher_id:
        teacher = db.session.get(Teacher, teacher_id) or abort(404)
        summaries = [teacher_activity_summary(teacher)]
    else:
        summaries = [teacher_activity_summary(teacher) for teacher in teachers[:30]]
    recent = TeacherActivity.query.order_by(TeacherActivity.created_at.desc()).limit(100).all()
    return render_template(
        "admin/teachers/activity.html",
        summaries=summaries,
        teachers=teachers,
        teacher_id=teacher_id,
        recent=recent,
    )


def _teacher_audit_filter_values(source):
    return {key: (source.get(key) or "").strip() for key in TEACHER_AUDIT_FILTER_KEYS}


def _teacher_audit_persist_filters(filters, school_id):
    session[TEACHER_AUDIT_FILTER_SESSION_KEY] = {
        "school_id": school_id,
        "filters": {key: str(filters.get(key) or "") for key in TEACHER_AUDIT_FILTER_KEYS},
    }


def _teacher_audit_load_filters(source, school_id):
    """Keep the last audit scope through refresh, history and print navigation."""
    if any(key in source for key in TEACHER_AUDIT_FILTER_KEYS):
        filters = _teacher_audit_filter_values(source)
        _teacher_audit_persist_filters(filters, school_id)
        return filters
    stored = session.get(TEACHER_AUDIT_FILTER_SESSION_KEY) or {}
    if stored.get("school_id") == school_id and isinstance(stored.get("filters"), dict):
        return _teacher_audit_filter_values(stored["filters"])
    return _teacher_audit_filter_values(source)


def _teacher_audit_scope_assignments(school_id):
    """Return active assignments whose year-scoped hierarchy is still valid.

    TeacherResultAssignment keeps legacy IDs for backwards compatibility. The
    visible audit filters must use the current year-level/class/subject
    mappings, otherwise retired labels and unrelated legacy records leak into
    the selectors.
    """
    query = TeacherResultAssignment.query.options(
        joinedload(TeacherResultAssignment.teacher).joinedload(Teacher.user),
        joinedload(TeacherResultAssignment.academic_year),
        joinedload(TeacherResultAssignment.exam),
        joinedload(TeacherResultAssignment.school_class).joinedload(AcademicClass.academic_level),
        joinedload(TeacherResultAssignment.subject),
    ).filter(TeacherResultAssignment.is_active.is_(True))
    school_column = getattr(TeacherResultAssignment, "school_id", None)
    if school_id and school_column is not None:
        query = query.filter(school_column == school_id)
    deleted_column = getattr(TeacherResultAssignment, "deleted_at", None)
    if deleted_column is not None:
        query = query.filter(deleted_column.is_(None))
    assignments = query.order_by(TeacherResultAssignment.id.asc()).all()
    if not assignments:
        return []

    def school_matches(row):
        return not school_id or getattr(row, "school_id", None) in (None, school_id)

    year_ids = {assignment.academic_year_id for assignment in assignments}
    year_levels = (
        AcademicYearLevel.query
        .options(joinedload(AcademicYearLevel.legacy_level))
        .filter(
            AcademicYearLevel.academic_year_id.in_(year_ids),
            AcademicYearLevel.is_active.is_(True),
            AcademicYearLevel.legacy_level_id.isnot(None),
        )
        .order_by(AcademicYearLevel.sort_order, AcademicYearLevel.name, AcademicYearLevel.id)
        .all()
    )
    year_levels = [
        row for row in year_levels
        if school_matches(row)
        and row.legacy_level
        and row.legacy_level.is_active
    ]
    level_by_scope = {}
    for row in year_levels:
        level_by_scope.setdefault((row.academic_year_id, row.legacy_level_id), row)

    year_classes = (
        AcademicYearClass.query
        .options(
            joinedload(AcademicYearClass.legacy_class),
            joinedload(AcademicYearClass.academic_year_level).joinedload(AcademicYearLevel.legacy_level),
        )
        .filter(
            AcademicYearClass.is_active.is_(True),
            AcademicYearClass.legacy_class_id.isnot(None),
            AcademicYearClass.academic_year_level_id.in_([row.id for row in year_levels] or {-1}),
        )
        .order_by(AcademicYearClass.sort_order, AcademicYearClass.name, AcademicYearClass.id)
        .all()
    )
    year_classes = [
        row for row in year_classes
        if school_matches(row)
        and row.legacy_class
        and row.legacy_class.is_active
        and row.academic_year_level
        and row.academic_year_level.is_active
        and row.academic_year_level.legacy_level
        and row.academic_year_level.legacy_level.is_active
        and row.academic_year_level.legacy_level_id == row.legacy_class.academic_level_id
    ]
    class_by_scope = {}
    for row in year_classes:
        class_by_scope.setdefault((row.academic_year_level_id, row.legacy_class_id), row)

    year_subjects = (
        AcademicYearSubject.query
        .options(
            joinedload(AcademicYearSubject.legacy_subject),
            joinedload(AcademicYearSubject.academic_year_level).joinedload(AcademicYearLevel.legacy_level),
        )
        .filter(
            AcademicYearSubject.academic_year_id.in_(year_ids),
            AcademicYearSubject.is_active.is_(True),
            AcademicYearSubject.subject_kind == "exam",
            AcademicYearSubject.legacy_subject_id.isnot(None),
            AcademicYearSubject.academic_year_level_id.in_([row.id for row in year_levels] or {-1}),
        )
        .order_by(AcademicYearSubject.sort_order, AcademicYearSubject.name, AcademicYearSubject.id)
        .all()
    )
    year_subjects = [
        row for row in year_subjects
        if school_matches(row)
        and row.legacy_subject
        and row.legacy_subject.is_active
        and row.academic_year_level
        and row.academic_year_level.is_active
        and row.academic_year_level.legacy_level
        and row.academic_year_level.legacy_level.is_active
        and row.academic_year_level.legacy_level_id
        and (
            row.legacy_subject.academic_level_id is None
            or row.legacy_subject.academic_level_id == row.academic_year_level.legacy_level_id
        )
    ]
    subject_by_scope = {}
    for row in year_subjects:
        subject_by_scope.setdefault(
            (row.academic_year_id, row.academic_year_level_id, row.legacy_subject_id),
            row,
        )

    # Validate class-specific subject exclusions in one query. The previous
    # helper call performed a class join and exclusion lookup for every active
    # assignment, which made this read-only page degrade as assignments grew.
    excluded_pairs = {
        (row.academic_year_class_id, row.academic_year_subject_id)
        for row in AcademicYearClassSubjectExclusion.query.filter(
            AcademicYearClassSubjectExclusion.academic_year_class_id.in_([row.id for row in year_classes] or {-1}),
            AcademicYearClassSubjectExclusion.academic_year_subject_id.in_([row.id for row in year_subjects] or {-1}),
        ).all()
    }

    valid_assignments = []
    for assignment in assignments:
        year = assignment.academic_year
        exam = assignment.exam
        school_class = assignment.school_class
        subject = assignment.subject
        level = level_by_scope.get(
            (assignment.academic_year_id, getattr(school_class, "academic_level_id", None))
        )
        year_class = class_by_scope.get((level.id, assignment.class_id)) if level else None
        year_subject = (
            subject_by_scope.get((assignment.academic_year_id, level.id, assignment.subject_id))
            if level else None
        )
        valid = bool(
            assignment.teacher
            and assignment.teacher.is_active
            and assignment.teacher.employment_status == "Active"
            and year
            and exam
            and exam.is_active
            and exam.academic_year_id == assignment.academic_year_id
            and school_class
            and school_class.is_active
            and subject
            and subject.is_active
            and level
            and year_class
            and year_subject
            and (year_class.id, year_subject.id) not in excluded_pairs
            and (exam.academic_level_id is None or exam.academic_level_id == level.legacy_level_id)
            and (exam.academic_class_id is None or exam.academic_class_id == school_class.id)
        )
        if not valid:
            continue
        assignment._teacher_audit_year_level = level
        assignment._teacher_audit_year_class = year_class
        assignment._teacher_audit_year_subject = year_subject
        valid_assignments.append(assignment)
    return valid_assignments


def _teacher_audit_assignment_value(assignment, key):
    if key == "teacher_id":
        return assignment.teacher_id
    if key == "academic_year_id":
        return assignment.academic_year_id
    if key == "exam_id":
        return assignment.exam_id
    if key == "class_id":
        return assignment.class_id
    if key == "subject_id":
        return assignment.subject_id
    if key == "level_id":
        year_level = getattr(assignment, "_teacher_audit_year_level", None)
        return year_level.legacy_level_id if year_level else None
    return None


def _teacher_audit_matching_assignments(assignments, filters, ignore_key=None):
    scope_keys = ("teacher_id", "academic_year_id", "exam_id", "level_id", "class_id", "subject_id")
    expected = {key: filters.get(key) for key in scope_keys if key != ignore_key and filters.get(key)}
    if not expected:
        return assignments

    selected_subject_name = None
    if expected.get("subject_id"):
        for assignment in assignments:
            if str(assignment.subject_id) == str(expected["subject_id"]):
                year_subject = getattr(assignment, "_teacher_audit_year_subject", None)
                selected_subject_name = (year_subject.name if year_subject else assignment.subject.name).strip().casefold()
                break
    return [
        assignment
        for assignment in assignments
        if all(
            (
                selected_subject_name is not None
                and key == "subject_id"
                and (
                    (getattr(assignment, "_teacher_audit_year_subject", None).name
                     if getattr(assignment, "_teacher_audit_year_subject", None)
                     else assignment.subject.name).strip().casefold() == selected_subject_name
                )
            )
            or str(_teacher_audit_assignment_value(assignment, key)) == str(value)
            for key, value in expected.items()
        )
    ]


def _teacher_audit_unique_rows(assignments, key, name_getter, filters):
    rows = {}
    for assignment in _teacher_audit_matching_assignments(assignments, filters, ignore_key=key):
        row = name_getter(assignment)
        if row and getattr(row, "id", None) is not None:
            if key == "level_id":
                year_level = getattr(assignment, "_teacher_audit_year_level", None)
                row = SimpleNamespace(
                    id=year_level.legacy_level_id,
                    name=year_level.name or row.name,
                    sort_order=year_level.sort_order,
                )
            elif key == "class_id":
                year_class = getattr(assignment, "_teacher_audit_year_class", None)
                year_level = getattr(assignment, "_teacher_audit_year_level", None)
                row = SimpleNamespace(
                    id=row.id,
                    name=year_class.name if year_class else row.name,
                    sort_order=year_class.sort_order if year_class else 0,
                    level_sort_order=year_level.sort_order if year_level else 0,
                    level_name=year_level.name if year_level else "",
                )
            elif key == "subject_id":
                year_subject = getattr(assignment, "_teacher_audit_year_subject", None)
                row = SimpleNamespace(
                    id=row.id,
                    name=year_subject.name if year_subject else row.name,
                    sort_order=year_subject.sort_order if year_subject else 0,
                )
            dedupe_key = (
                key,
                str(row.name).strip().casefold() if key == "subject_id" else row.id,
            )
            rows.setdefault(dedupe_key, row)
    return sorted(
        rows.values(),
        key=lambda row: (
            getattr(row, "level_sort_order", 0) if key == "class_id" else 0,
            getattr(row, "sort_order", 0),
            str(getattr(row, "name", getattr(row, "full_name", ""))).casefold(),
            getattr(row, "id", 0),
        ),
    )


@teachers_bp.route("/audit")
@permission_required("teachers")
def teacher_audit():
    """Read-only full audit dashboard for the teacher department."""
    school_id = current_school_id()
    filters = _teacher_audit_load_filters(request.args, school_id)
    run_id = request.args.get("run_id", type=int)
    run = TeacherAuditRun.query.filter_by(id=run_id).first() if run_id else None
    if run is None:
        run = TeacherAuditRun.query.order_by(TeacherAuditRun.created_at.desc()).first()
    if run and school_id and run.school_id not in {None, school_id}:
        run = None
    assignments = _teacher_audit_scope_assignments(school_id)
    for key in ("teacher_id", "academic_year_id", "exam_id", "level_id", "class_id", "subject_id"):
        if filters.get(key) and not any(
            str(_teacher_audit_assignment_value(assignment, key)) == filters[key]
            for assignment in assignments
        ):
            filters[key] = ""
    _teacher_audit_persist_filters(filters, school_id)
    events = query_teacher_audit_events(filters, school_id)
    findings = []
    if run:
        findings = (
            TeacherAuditFinding.query
            .options(joinedload(TeacherAuditFinding.teacher).joinedload(Teacher.user))
            .filter(TeacherAuditFinding.audit_run_id == run.id)
            .order_by(
                case((TeacherAuditFinding.status == "open", 0), else_=1),
                case(
                    (TeacherAuditFinding.severity == "critical", 0),
                    (TeacherAuditFinding.severity == "high", 1),
                    (TeacherAuditFinding.severity == "medium", 2),
                    (TeacherAuditFinding.severity == "low", 3),
                    else_=4,
                ),
                TeacherAuditFinding.id.desc(),
            )
            .limit(300)
            .all()
        )
    teachers = [
        teacher for teacher in _teacher_audit_unique_rows(assignments, "teacher_id", lambda item: item.teacher, filters)
        if getattr(teacher, "is_active", True)
    ]
    years = _teacher_audit_unique_rows(assignments, "academic_year_id", lambda item: item.academic_year, filters)
    exams = _teacher_audit_unique_rows(assignments, "exam_id", lambda item: item.exam, filters)
    levels = _teacher_audit_unique_rows(
        assignments,
        "level_id",
        lambda item: item.school_class.academic_level if item.school_class else None,
        filters,
    )
    classes = _teacher_audit_unique_rows(assignments, "class_id", lambda item: item.school_class, filters)
    subjects = _teacher_audit_unique_rows(assignments, "subject_id", lambda item: item.subject, filters)
    teacher_photo_map = {}
    for source in [teachers, [event.teacher for event in events], [finding.teacher for finding in findings]]:
        for teacher in source:
            if not teacher:
                continue
            photo_path = teacher.photo_path or (teacher.user.photo_path if teacher.user else None)
            if not photo_path:
                continue
            photo_url = stored_asset_url(photo_path)
            teacher_photo_map[str(teacher.id)] = photo_url
            if teacher.teacher_code:
                teacher_photo_map[f"code:{teacher.teacher_code}"] = photo_url
            if teacher.full_name:
                teacher_photo_map[f"name:{teacher.full_name.strip().casefold()}"] = photo_url
    runs = TeacherAuditRun.query.order_by(TeacherAuditRun.created_at.desc()).limit(20).all()
    if school_id:
        runs = [row for row in runs if row.school_id in {None, school_id}]
    return render_template(
        "admin/teacher_audit.html",
        filters=filters,
        run=run,
        runs=runs,
        findings=findings,
        events=events,
        performance=teacher_performance_from_events(events),
        summary={
            **audit_summary(run, events),
            "open_findings": sum(1 for finding in findings if finding.status == "open"),
        },
        teachers=teachers,
        years=years,
        exams=exams,
        levels=levels,
        classes=classes,
        subjects=subjects,
        teacher_photo_map=teacher_photo_map,
        active_assignment_count=len(assignments),
        audit_time_label=_teacher_audit_time_label,
        print_mode=request.args.get("print") == "1",
    )


@teachers_bp.route("/audit/run", methods=["POST"])
@permission_required("teachers")
def run_teacher_audit():
    filters = _teacher_audit_filter_values(request.form)
    school_id = current_school_id()
    _teacher_audit_persist_filters(filters, school_id)
    run = run_full_teacher_audit(filters, school_id, current_user.id)
    audit("Teacher Full Audit Run", f"Run #{run.id}; findings={run.total_findings}; completion={run.completion_score}%")
    db.session.commit()
    flash(f"Hanti-dhawrka waa dhammaaday: {run.total_findings} findings ayaa la helay.", "success")
    return redirect(url_for("admin_teachers.teacher_audit", run_id=run.id))


@teachers_bp.route("/audit/findings/<int:finding_id>/resolve", methods=["POST"])
@permission_required("teachers")
def resolve_teacher_audit_finding(finding_id):
    finding = TeacherAuditFinding.query.get_or_404(finding_id)
    school_id = current_school_id()
    if school_id and finding.school_id not in {None, school_id}:
        abort(403)
    finding.status = "resolved"
    finding.resolved_at = datetime.utcnow()
    finding.resolved_by_id = current_user.id
    finding.resolution_note = (request.form.get("resolution_note") or "Resolved by administrator")[:2000]
    db.session.commit()
    flash("Finding-ka waa la calaamadeeyey inuu resolved yahay.", "success")
    return redirect(url_for("admin_teachers.teacher_audit", run_id=finding.audit_run_id))


@teachers_bp.route("/audit/findings/<int:finding_id>/reopen", methods=["POST"])
@permission_required("teachers")
def reopen_teacher_audit_finding(finding_id):
    finding = TeacherAuditFinding.query.get_or_404(finding_id)
    school_id = current_school_id()
    if school_id and finding.school_id not in {None, school_id}:
        abort(403)
    finding.status = "open"
    finding.resolved_at = None
    finding.resolved_by_id = None
    finding.resolution_note = None
    db.session.commit()
    flash("Finding-ka mar kale waa la furay.", "success")
    return redirect(url_for("admin_teachers.teacher_audit", run_id=finding.audit_run_id))


@teachers_bp.route("/audit/export.xlsx")
@permission_required("teachers")
def export_teacher_audit():
    run_id = request.args.get("run_id", type=int)
    run = TeacherAuditRun.query.filter_by(id=run_id).first() if run_id else TeacherAuditRun.query.order_by(TeacherAuditRun.created_at.desc()).first()
    if not run:
        flash("Audit run lama helin.", "warning")
        return redirect(url_for("admin_teachers.teacher_audit"))
    workbook = Workbook()
    summary_sheet = workbook.active
    summary_sheet.title = "Summary"
    summary_sheet.append(["Teacher Department Full Audit", ""])
    summary_sheet.append(["Run", run.id])
    summary_sheet.append(["Created", _teacher_audit_time_label(run.created_at, include_seconds=True)])
    summary_sheet.append(["Completion", f"{float(run.completion_score or 0):.2f}%"])
    summary_sheet.append(["Assignments", run.total_assignments])
    summary_sheet.append(["Submitted", run.submitted_count])
    summary_sheet.append(["Draft", run.draft_count])
    summary_sheet.append(["Missing", run.missing_count])
    findings_sheet = workbook.create_sheet("Findings")
    findings_sheet.append(["ID", "Category", "Title", "Severity", "Status", "Teacher", "Class", "Subject", "Exam", "Expected", "Actual", "Evidence"])
    for finding in TeacherAuditFinding.query.filter_by(audit_run_id=run.id).order_by(TeacherAuditFinding.id.asc()).all():
        findings_sheet.append([finding.id, finding.category, finding.title, finding.severity, finding.status, finding.teacher_name, finding.class_name, finding.subject_name, finding.exam_name, finding.expected_value, finding.actual_value, finding.evidence])
    events_sheet = workbook.create_sheet("Activity")
    events_sheet.append(["Date", "Teacher", "Event", "Action", "Route", "Device", "Browser", "OS", "IP", "Location", "GPS status", "GPS latitude", "GPS longitude", "GPS accuracy m", "Duration ms", "Academic year", "Exam", "Class", "Subject", "Details"])
    filters = _teacher_audit_filter_values(request.args)
    for event in query_teacher_audit_events(filters, current_school_id(), limit=5000):
        events_sheet.append([_teacher_audit_time_label(event.created_at, include_seconds=True), event.teacher.full_name if event.teacher else "Unknown", event.event_type, event.action, event.route, event.device_type, event.browser, event.os_name, event.ip_address, event.location_label, event.gps_status, event.gps_latitude, event.gps_longitude, event.gps_accuracy_m, event.duration_ms, event.academic_year_name, event.exam_name, event.class_name, event.subject_name, event.details])
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name=f"teacher-audit-{run.id}.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@teachers_bp.route("/settings", methods=["GET", "POST"])
def teacher_settings():
    if request.method == "POST":
        keys = [
            "teacher_code_auto_generate",
            "teacher_code_format",
            "teacher_default_username_format",
            "teacher_theme",
            "teacher_profile_photo_size",
            "teacher_max_upload_size",
            "teacher_default_status",
            "teacher_card_style",
        ]
        for key in keys:
            if key == "teacher_code_auto_generate":
                value = "on" if request.form.get(key) == "on" else "off"
            else:
                value = request.form.get(key, "").strip()
            setting = db.session.get(Setting, key) or Setting(key=key)
            setting.value = value
            db.session.add(setting)
        audit("Teacher Settings", "Updated teacher department settings")
        db.session.commit()
        flash("Teacher settings saved.", "success")
        return redirect(url_for("admin_teachers.teacher_settings"))
    return render_template("admin/teachers/settings.html", settings=get_teacher_settings())


@teachers_bp.route("/export")
def export_teachers():
    filters = {
        "q": request.args.get("q", "").strip(),
        "department": request.args.get("department", "").strip(),
        "academic_level_id": request.args.get("academic_level_id", "").strip(),
        "employment_status": request.args.get("employment_status", "").strip(),
        "subject_id": request.args.get("subject_id", "").strip(),
        "class_id": request.args.get("class_id", "").strip(),
        "account_status": request.args.get("account_status", "").strip(),
    }
    wb = Workbook()
    ws = wb.active
    ws.title = "Teachers"
    ws.append(
        [
            "Teacher ID",
            "Teacher Code",
            "Full Name",
            "Phone",
            "Email",
            "Department",
            "School Level",
            "Subjects",
            "Classes",
            "Employment Status",
            "Account Status",
        ]
    )
    for teacher in teacher_list_query(filters).all():
        ws.append(
            [
                teacher.teacher_id,
                teacher.teacher_code,
                teacher.full_name,
                teacher.phone,
                teacher.email,
                teacher.department,
                ", ".join(sorted({level.name for level in teacher.academic_levels} | {item.academic_level.name for item in teacher.classes if item.academic_level})),
                ", ".join(subject.name for subject in teacher.subjects),
                ", ".join(school_class.name for school_class in teacher.classes),
                teacher.employment_status,
                "Gelitaan shaqaynaya" if teacher.user and teacher.user.is_active and teacher.is_active and teacher.employment_status == "Active" else ("Gelitaan xiran" if teacher.user else "Akoon ma jiro"),
            ]
        )
    audit("Teacher Export", "Exported teacher list")
    db.session.commit()
    tmp = NamedTemporaryFile(delete=False, suffix=".xlsx")
    wb.save(tmp.name)
    tmp.close()
    return send_file(tmp.name, as_attachment=True, download_name="teachers.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@teachers_bp.route("/print")
def print_teachers():
    filters = {
        "q": request.args.get("q", "").strip(),
        "department": request.args.get("department", "").strip(),
        "academic_level_id": request.args.get("academic_level_id", "").strip(),
        "employment_status": request.args.get("employment_status", "").strip(),
        "subject_id": request.args.get("subject_id", "").strip(),
        "class_id": request.args.get("class_id", "").strip(),
        "account_status": request.args.get("account_status", "").strip(),
    }
    teachers = teacher_list_query(filters).all()
    return render_template("admin/teachers/print.html", teachers=teachers, generated_at=datetime.now())


@teachers_bp.route("/club-teams", methods=["GET", "POST"])
def club_teams():
    """Administer mixed-class club cohorts, rosters, and dated leader rotations."""
    if request.method == "POST":
        operation = request.form.get("operation", "")
        try:
            if operation == "create_club":
                name = request.form.get("name", "").strip()
                if not name:
                    raise ValueError("Magaca naadigu waa waajib.")
                if StudentClub.query.filter(db.func.lower(StudentClub.name) == name.lower()).first():
                    raise ValueError("Naadi magacan leh hore ayuu u jiraa.")
                db.session.add(StudentClub(name=name, description=request.form.get("description", "").strip() or None))
                audit("Club Teams", f"Created club {name}")
                flash("Naadiga waa la abuuray.", "success")
            elif operation == "create_team":
                year = db.session.get(AcademicYear, request.form.get("academic_year_id", type=int))
                name = request.form.get("name", "").strip()
                if not year or not name:
                    raise ValueError("Dooro sannad-dugsiyeed, kuna qor magaca kooxda.")
                if ClubTeam.query.filter_by(academic_year_id=year.id, name=name).first():
                    raise ValueError("Koox magacan leh sannad-dugsiyeedkan way jirtaa.")
                db.session.add(ClubTeam(academic_year=year, name=name))
                audit("Club Teams", f"Created team {name} for {year.name}")
                flash("Kooxda waa la abuuray.", "success")
            elif operation == "add_member":
                team = db.session.get(ClubTeam, request.form.get("team_id", type=int))
                enrollment = db.session.get(StudentEnrollment, request.form.get("enrollment_id", type=int))
                start_date = date.fromisoformat(request.form.get("start_date", ""))
                if not team or not enrollment or enrollment.academic_year_id != team.academic_year_id:
                    raise ValueError("Ardayga iyo kooxdu waa inay ka wada tirsanaadaan isla sannad-dugsiyeedka.")
                if start_date < date.today():
                    raise ValueError("Xubinnimada cusub dib looguma qori karo taariikh hore.")
                if enrollment.status != "active":
                    raise ValueError("Kaliya ardayda firfircoon ayaa lagu dari karaa kooxda.")
                overlapping = ClubTeamMembership.query.filter(
                    ClubTeamMembership.enrollment_id == enrollment.id,
                    db.or_(ClubTeamMembership.end_date.is_(None), ClubTeamMembership.end_date > start_date),
                ).order_by(ClubTeamMembership.start_date.desc()).first()
                if overlapping:
                    if overlapping.team_id == team.id:
                        raise ValueError("Ardaygani kooxdaas ayuu hore ugu jiraa.")
                    if start_date < overlapping.start_date:
                        raise ValueError("Wareejintu kama hor mari karto xubinnimada firfircoon ee hadda jirta.")
                    overlapping.end_date = start_date
                future_membership = ClubTeamMembership.query.filter(
                    ClubTeamMembership.enrollment_id == enrollment.id,
                    ClubTeamMembership.start_date > start_date,
                    db.or_(ClubTeamMembership.end_date.is_(None), ClubTeamMembership.end_date > start_date),
                ).first()
                if future_membership:
                    raise ValueError("Ardaygan wuxuu leeyahay wareejin mustaqbal ah; marka hore dib u eeg taariikhdaas.")
                db.session.add(ClubTeamMembership(
                    team=team, enrollment=enrollment, start_date=start_date,
                    assigned_by_user_id=getattr(current_user, "id", None),
                ))
                audit("Club Teams", f"Assigned enrollment {enrollment.id} to {team.name} effective {start_date.isoformat()}")
                flash("Xubinta kooxda waa la kaydiyey.", "success")
            elif operation == "assign_leader":
                team = db.session.get(ClubTeam, request.form.get("team_id", type=int))
                club = db.session.get(StudentClub, request.form.get("club_id", type=int))
                teacher = db.session.get(Teacher, request.form.get("teacher_id", type=int))
                start_date = date.fromisoformat(request.form.get("start_date", ""))
                if not team or not club or not club.is_active or not teacher or not teacher.is_active or teacher.employment_status != "Active":
                    raise ValueError("Koox, naadi firfircoon, iyo hoggaamiye firfircoon dooro.")
                if not teacher.user_id or not teacher.user or not teacher.user.is_active:
                    raise ValueError("Hoggaamiyahan weli akoon portal ma leh. Marka hore ka samee/ka hawlgeli akoonka bogga macallinka.")
                if start_date < date.today():
                    raise ValueError("Qoondeyn cusub dib looguma qori karo taariikh hore.")
                current = ClubTeamLeaderAssignment.query.filter(
                    ClubTeamLeaderAssignment.team_id == team.id,
                    ClubTeamLeaderAssignment.start_date <= start_date,
                    db.or_(ClubTeamLeaderAssignment.end_date.is_(None), ClubTeamLeaderAssignment.end_date > start_date),
                ).order_by(ClubTeamLeaderAssignment.start_date.desc()).first()
                if current and current.start_date > start_date:
                    raise ValueError("Wareejintu kama hor mari karto wareegga hadda la qorsheeyey.")
                if current and current.start_date == start_date and current.teacher_id == teacher.id and current.club_id == club.id:
                    raise ValueError("Kooxdan hore ayaa loogu qoondeeyey hoggaamiyahan iyo naadiga taariikhdaas.")
                future_assignment = ClubTeamLeaderAssignment.query.filter(
                    ClubTeamLeaderAssignment.team_id == team.id,
                    ClubTeamLeaderAssignment.start_date > start_date,
                    db.or_(ClubTeamLeaderAssignment.end_date.is_(None), ClubTeamLeaderAssignment.end_date > start_date),
                ).first()
                if future_assignment:
                    raise ValueError("Kooxdan waxay leedahay wareejin mustaqbal ah; marka hore dib u eeg taariikhdaas.")
                if current:
                    current.end_date = start_date
                db.session.add(ClubTeamLeaderAssignment(
                    team=team, club=club, teacher=teacher, start_date=start_date,
                    assigned_by_user_id=getattr(current_user, "id", None),
                    transfer_note=request.form.get("transfer_note", "").strip() or None,
                ))
                audit("Club Teams", f"Assigned {team.name} to {teacher.full_name} / {club.name} from {start_date.isoformat()}")
                flash("Hoggaamiyaha/naadiga waa la qoondeeyey; wareegyadii hore way kaydsan yihiin.", "success")
            else:
                raise ValueError("Ficil aan la aqoonsan.")
            db.session.commit()
        except (ValueError, TypeError) as exc:
            db.session.rollback()
            flash(str(exc), "danger")
        return redirect(url_for("admin_teachers.club_teams", team_id=request.form.get("team_id", "")))

    years = AcademicYear.query.order_by(AcademicYear.name.desc()).all()
    selected_year_id = request.args.get("year_id", type=int) or (years[0].id if years else None)
    teams_query = ClubTeam.query.filter_by(academic_year_id=selected_year_id) if selected_year_id else ClubTeam.query.filter(db.false())
    teams = teams_query.order_by(ClubTeam.name).all()
    selected_team_id = request.args.get("team_id", type=int)
    selected_team = next((item for item in teams if item.id == selected_team_id), None) or (teams[0] if teams else None)
    today = date.today()
    active_memberships = {}
    active_assignment = None
    if selected_team:
        active_memberships = {
            item.enrollment_id: item for item in ClubTeamMembership.query.filter(
                ClubTeamMembership.team_id == selected_team.id,
                ClubTeamMembership.start_date <= today,
                db.or_(ClubTeamMembership.end_date.is_(None), ClubTeamMembership.end_date > today),
            ).all()
        }
        active_assignment = ClubTeamLeaderAssignment.query.filter(
            ClubTeamLeaderAssignment.team_id == selected_team.id,
            ClubTeamLeaderAssignment.start_date <= today,
            db.or_(ClubTeamLeaderAssignment.end_date.is_(None), ClubTeamLeaderAssignment.end_date > today),
        ).order_by(ClubTeamLeaderAssignment.start_date.desc()).first()
    enrollments = StudentEnrollment.query.filter_by(
        academic_year_id=selected_team.academic_year_id, status="active",
    ).order_by(StudentEnrollment.academic_year_level_id, StudentEnrollment.academic_year_class_id, StudentEnrollment.id).all() if selected_team else []
    clubs = StudentClub.query.filter_by(is_active=True).order_by(StudentClub.name).all()
    teachers = Teacher.query.filter_by(is_active=True, employment_status="Active").order_by(Teacher.full_name).all()
    history = ClubTeamLeaderAssignment.query.filter_by(team_id=selected_team.id).order_by(ClubTeamLeaderAssignment.start_date.desc()).all() if selected_team else []
    membership_history = ClubTeamMembership.query.filter_by(team_id=selected_team.id).order_by(ClubTeamMembership.start_date.desc(), ClubTeamMembership.id.desc()).all() if selected_team else []
    return render_template(
        "admin/teachers/club_teams.html", years=years, selected_year_id=selected_year_id,
        teams=teams, selected_team=selected_team, active_memberships=active_memberships,
        active_assignment=active_assignment, enrollments=enrollments, clubs=clubs,
        teachers=teachers, history=history, membership_history=membership_history, today=today,
    )
