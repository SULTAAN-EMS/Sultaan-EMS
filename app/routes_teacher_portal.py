import io
import json
import re
import secrets
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, current_app, flash, g, jsonify, make_response, redirect, render_template, request, session, url_for
from flask_login import current_user, login_user, logout_user
from openpyxl import Workbook
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import joinedload, selectinload

from . import db
from .models import (
    AcademicClass, AcademicLevel, AcademicYear, AcademicYearClass, AcademicYearLevel, ClubTeamLeaderAssignment,
    AcademicYearClassSubjectExclusion, AcademicYearSubject, ClubTeamMembership, Exam, Result, Student, StudentEnrollment, Subject, TeacherResultAssignment,
    TeacherResultMark, TeacherResultMissingMarkReport, TeacherResultSubmission,
)
from .ssn_exam_models import (
    SsnAuditEvent,
    SsnCandidateCoreMap,
    SsnCandidateResult,
    SsnExamCandidate,
    SsnExamSubject,
    SsnJointExam,
    SsnOrganization,
    SsnResultChangeRequest,
    SsnTeacherAssignment,
)
from .teacher_result_history import record_teacher_result_event, record_teacher_result_mark_revision
from .teacher_analytics import (
    classes_cards,
    comparison_data,
    examinations_list_data,
    exam_analysis_data,
    fallanqeyn_data,
    filter_options,
    generate_ai_insights,
    grade_distribution_data,
    pass_fail_analysis_data,
    performance_trends_data,
    report_summary,
    _prime_year_classes_for_assignments,
    results_list_data,
    _year_class_for_assignment,
    _filter_cache_key,
    scoped_teacher_result_assignments,
    student_analysis_data,
    students_list_data,
    subject_analysis_data,
    subjects_cards,
    top_performers_data,
    validate_filter_ids,
    weak_students_data,
)
from .teacher_portal import (
    TEACHER_PUBLIC_ENDPOINTS,
    get_current_teacher,
    is_teacher_account,
    parse_teacher_filters,
    record_teacher_visit,
    safe_teacher_next_url,
    teacher_can,
    teacher_login_required,
    teacher_permission_required,
    teacher_requires_password_change,
    teacher_theme,
)
from .teacher_services import (
    authenticate_teacher_login,
    get_teacher_settings,
    log_teacher_activity,
    record_teacher_login,
    record_teacher_logout,
    request_teacher_password_reset,
    teacher_activity_summary,
    validate_teacher_password,
)
from .teacher_scope import exclude_ssn_mapped_students, is_ssn_mapped_student
from .teacher_audit import record_failed_teacher_login, record_teacher_gps, record_teacher_page_exit, teacher_audit_event
from .services import get_exam_marking_configuration, get_settings, load_grade_scale_cache, resolve_subject_max_score
from .routes_advanced_results import students_for_scope_query, _year_scope_ids_from_legacy
from .exam_attendance_guard import attendance_score_block_message, exam_attendance_for_students
from .teacher_notifications import (
    TeacherAnnouncement,
    TeacherAnnouncementDelivery,
    TeacherAnnouncementRead,
    TeacherAnnouncementTarget,
)
from .workspace_context import WORKSPACE_SESSION_KEY, WORKSPACE_SSN, WORKSPACE_TAYSIIR
from .ssn_exam_service import ssn_class_scope_key, ssn_grade_details, ssn_grade_scale_rows, ssn_parse_score_input, ssn_rescale_score, ssn_subject_level_key, ssn_subject_max_score, ssn_subjects_for_level

teacher_portal_bp = Blueprint("teacher_portal", __name__)

_PORTAL_WEEKDAYS_SO = ("Isniin", "Talaada", "Arbaca", "Khamiis", "Jumca", "Sabti", "Axad")
_PORTAL_MONTHS_EN = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def _format_teacher_deadline(value):
    return (
        f"{_PORTAL_WEEKDAYS_SO[value.weekday()]}, "
        f"{_PORTAL_MONTHS_EN[value.month - 1]} {value.day}, {value.year} · {value.strftime('%I:%M %p')}"
    )

RESULT_ENTRY_FILTER_KEYS = (
    "academic_year_id", "exam_id", "academic_level_id", "class_id", "subject_id", "status",
)

SSN_RESULT_MAX_SUBMISSIONS = 5


def _parse_result_entry_score(raw_value):
    try:
        score = Decimal(str(raw_value).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return None, "invalid"
    if not score.is_finite() or score < 0:
        return None, "invalid"
    try:
        normalized = score.quantize(Decimal("0.01"))
    except InvalidOperation:
        return None, "invalid"
    if score != normalized:
        return None, "precision"
    return normalized, None


def _set_result_mark_action(mark, previous_score, next_score, occurred_at):
    if previous_score is None and next_score is not None:
        action = "entered"
    elif previous_score is not None and next_score is None:
        action = "cleared"
    elif previous_score != next_score:
        action = "edited"
    else:
        return None
    mark.last_action = action
    mark.last_action_at = occurred_at
    mark.last_action_by_id = current_user.id if current_user.is_authenticated else None
    return action


def _next_result_submission_attempt(submission):
    if submission.status in {"submitted", "reopened"}:
        return submission.submission_count + 1
    return submission.submission_count or None


MISSING_MARK_REASON_LABELS = {
    "absent": "Ardeygan imtixaanka uma uusan fadhiisan.",
    "paper_lost": "Warqadihii Imtixaanka/Jawaabaha way lumeen.",
    "paper_damaged": "Warqadihii Imtixaanka/Jawaabaha way wax-yeelloobeen.",
    "paper_unreadable": "Qoraalka warqaddaha Imtixaanka/Jawaabta lama akhrin karo.",
    "other": "Sabab kale",
}


def _missing_mark_reason_label(reason, gender=None):
    if reason == "absent" and str(gender or "").strip().lower() == "female":
        return "Ardeyaddan imtixaanka uma aysan fadhiisan."
    return MISSING_MARK_REASON_LABELS.get(reason, MISSING_MARK_REASON_LABELS["other"])


def _sync_missing_mark_report(assignment, student_id, *, has_score, now, submission=None, mark=None, report=None):
    if report is None:
        report = TeacherResultMissingMarkReport.query.filter_by(
            assignment_id=assignment.id, student_id=student_id
        ).first()
    if not report:
        return None

    next_status = "resolved" if has_score else "open"
    if report.status == next_status:
        return report

    previous_status = report.status
    report.status = next_status
    report.resolved_at = now if has_score else None
    report.resolved_by_id = current_user.id if has_score and current_user.is_authenticated else None
    report.resolved_by_mark_id = mark.id if has_score and mark else None
    action = "missing_mark_resolved" if has_score else "missing_mark_reopened"
    reason_label = _missing_mark_reason_label(report.reason, report.student.gender)
    note = f"{report.student.student_code or report.student.full_name}: {reason_label}"
    record_teacher_result_event(
        assignment,
        action,
        submission=submission,
        status_from=previous_status,
        status_to=next_status,
        marks_count=1 if has_score else 0,
        note=note,
    )
    return report


def _unique_assignments(items, key):
    relationship = {"exam_id": "exam", "class_id": "school_class", "subject_id": "subject"}[key]
    unique = {getattr(item, key): getattr(item, relationship) for item in items}
    return sorted(unique.values(), key=lambda item: (getattr(item, "sort_order", 0), item.name.casefold()))


def _assignment_is_open_for_default(assignment, now=None):
    """Return whether an assignment is eligible for the teacher's default scope.

    Expired sheets remain available through history and explicit filters.  A
    reopened submission is the deliberate exception because an administrator
    has explicitly made that sheet writable again.
    """
    if (
        not assignment
        or not assignment.is_active
        or assignment.deleted_at
        or not assignment.exam
        or not assignment.exam.is_active
    ):
        return False
    now = now or datetime.utcnow()
    deadline = assignment.deadline_at
    if deadline is None or deadline >= now:
        return True
    submission = next(iter(assignment.submissions or ()), None)
    return bool(submission and submission.status == "reopened")


def _assignment_priority_key(assignment):
    """Sort newer released exams and assignments ahead of older work."""
    exam = assignment.exam
    exam_created = getattr(exam, "created_at", None) or datetime.min
    assignment_created = getattr(assignment, "created_at", None) or datetime.min
    return (
        1 if exam and exam.is_active and exam.is_published else 0,
        exam_created,
        assignment_created,
        getattr(exam, "sort_order", 0) or 0,
        assignment.id,
    )


def _latest_teacher_default_exam_id(assignments, academic_year_id=None):
    """Resolve the newest open exam assigned to this teacher.

    The current academic year wins when it has open assignments.  The admin
    default is only a fallback when no teacher-specific open assignment exists;
    this prevents an old global setting from hiding a newly released exam.
    """
    if academic_year_id is not None:
        candidates = [
            item for item in assignments
            if item.academic_year_id == academic_year_id
            and _assignment_is_open_for_default(item)
        ]
    else:
        current_year_candidates = [
            item for item in assignments
            if getattr(item.academic_year, "is_current", False)
            and _assignment_is_open_for_default(item)
        ]
        candidates = current_year_candidates or [
            item for item in assignments
            if _assignment_is_open_for_default(item)
        ]
    if candidates:
        return max(candidates, key=_assignment_priority_key).exam_id

    configured_value = str(get_settings().get("teacher_portal_default_exam_id") or "").strip()
    try:
        configured_exam_id = int(configured_value) if configured_value else None
    except (TypeError, ValueError):
        configured_exam_id = None
    if configured_exam_id and any(
        item.exam_id == configured_exam_id
        and (academic_year_id is None or item.academic_year_id == academic_year_id)
        and _assignment_is_open_for_default(item)
        for item in assignments
    ):
        return configured_exam_id
    return None


def _assignment_subject_available(assignment, year_level, year_class):
    if not assignment or not year_level or not year_class:
        return False
    return db.session.query(AcademicYearSubject.id).join(
        AcademicYearClass,
        and_(
            AcademicYearClass.id == year_class.id,
            AcademicYearClass.academic_year_level_id == AcademicYearSubject.academic_year_level_id,
            AcademicYearClass.is_active.is_(True),
        ),
    ).outerjoin(
        AcademicYearClassSubjectExclusion,
        and_(
            AcademicYearClassSubjectExclusion.academic_year_subject_id == AcademicYearSubject.id,
            AcademicYearClassSubjectExclusion.academic_year_class_id == year_class.id,
        ),
    ).filter(
        AcademicYearSubject.academic_year_id == assignment.academic_year_id,
        AcademicYearSubject.academic_year_level_id == year_level.id,
        AcademicYearSubject.legacy_subject_id == assignment.subject_id,
        AcademicYearSubject.subject_kind == "exam",
        AcademicYearSubject.is_active.is_(True),
        AcademicYearClassSubjectExclusion.id.is_(None),
    ).first() is not None


def _assignment_year_scope_map(assignments):
    assignments = list(assignments or [])
    if not assignments:
        return {}

    year_ids = {item.academic_year_id for item in assignments}
    class_ids = {item.class_id for item in assignments}
    # Older assignments can outlive a deleted class row when the database was
    # created without foreign-key cascading.  They must not break the teacher
    # portal or be allowed to contribute a fake level option.
    valid_scope_assignments = [item for item in assignments if item.school_class is not None]
    legacy_level_ids = {
        item.school_class.academic_level_id
        for item in valid_scope_assignments
        if item.school_class.academic_level_id is not None
    }
    scope_rows = (
        db.session.query(AcademicYearLevel, AcademicYearClass)
        .outerjoin(
            AcademicYearClass,
            and_(
                AcademicYearClass.academic_year_level_id == AcademicYearLevel.id,
                AcademicYearClass.legacy_class_id.in_(class_ids),
            ),
        )
        .options(joinedload(AcademicYearLevel.legacy_level))
        .filter(AcademicYearLevel.academic_year_id.in_(year_ids))
        .order_by(AcademicYearLevel.id, AcademicYearClass.id)
        .all()
    )
    by_scope = {}
    levels_by_legacy_scope = {}
    seen_levels = set()
    for year_level, year_class in scope_rows:
        if year_level.legacy_level_id in legacy_level_ids:
            level_key = (year_level.academic_year_id, year_level.legacy_level_id)
            if (level_key, year_level.id) not in seen_levels:
                levels_by_legacy_scope.setdefault(level_key, []).append(year_level)
                seen_levels.add((level_key, year_level.id))
        if year_class is None:
            continue
        by_scope.setdefault((year_level.academic_year_id, year_class.legacy_class_id), []).append(
            (year_level, year_class)
        )

    scopes = {}
    for assignment in assignments:
        if assignment.school_class is None:
            scopes[assignment.id] = None
            continue
        candidates = by_scope.get((assignment.academic_year_id, assignment.class_id), [])
        if len(candidates) == 1:
            scopes[assignment.id] = candidates[0]
            continue
        if len(candidates) > 1:
            matching_legacy_level = [
                pair for pair in candidates
                if pair[0].legacy_level_id == assignment.school_class.academic_level_id
            ]
            if len(matching_legacy_level) == 1:
                scopes[assignment.id] = matching_legacy_level[0]
            elif len({pair[0].legacy_level_id for pair in candidates}) == 1:
                scopes[assignment.id] = candidates[0]
            else:
                # Conflicting year mappings are ambiguous; do not guess a level.
                scopes[assignment.id] = None
            continue

        legacy_level_matches = levels_by_legacy_scope.get(
            (assignment.academic_year_id, assignment.school_class.academic_level_id), []
        )
        scopes[assignment.id] = (
            (legacy_level_matches[0], None) if len(legacy_level_matches) == 1 else (None, None)
        )
    return scopes


def _assignment_year_scope(assignment, scope_map=None):
    if not assignment or assignment.school_class is None:
        return None, None, None
    scopes = scope_map if scope_map is not None else _assignment_year_scope_map([assignment])
    scope = scopes.get(assignment.id)
    if scope is None:
        return None, None, None
    year_level, year_class = scope
    level_id = (
        year_level.legacy_level_id
        if year_level and year_level.legacy_level_id
        else assignment.school_class.academic_level_id
    )
    return year_level, year_class, level_id


def _result_entry_scope(teacher):
    assignments = (
        TeacherResultAssignment.query
        .options(
            joinedload(TeacherResultAssignment.academic_year),
            joinedload(TeacherResultAssignment.exam),
            joinedload(TeacherResultAssignment.school_class).joinedload(AcademicClass.academic_level),
            joinedload(TeacherResultAssignment.subject),
            joinedload(TeacherResultAssignment.submissions),
        )
        .filter_by(teacher_id=teacher.id, is_active=True)
        .order_by(
            TeacherResultAssignment.deadline_at.is_(None),
            TeacherResultAssignment.deadline_at,
            TeacherResultAssignment.id,
        )
        .all()
    )
    # Keep orphaned legacy assignments in the database for audit/history, but
    # exclude them from the active teacher UI.  A deleted class/subject/year
    # cannot produce a trustworthy result-entry scope.
    invalid_assignments = [
        item for item in assignments
        if not item.academic_year or not item.exam or not item.school_class or not item.subject
    ]
    if invalid_assignments:
        invalid_assignment_ids = {item.id for item in invalid_assignments}
        current_app.logger.warning(
            "Skipped %s orphaned teacher result assignments for teacher_id=%s: %s",
            len(invalid_assignments),
            teacher.id,
            ",".join(str(item.id) for item in invalid_assignments),
        )
        assignments = [item for item in assignments if item.id not in invalid_assignment_ids]
    assignment_scopes = _assignment_year_scope_map(assignments)

    raw_filters = {key: request.args.get(key, type=int) for key in RESULT_ENTRY_FILTER_KEYS if key != "status"}
    raw_filters["status"] = (request.args.get("status") or "all").strip()
    filters = {key: None for key in RESULT_ENTRY_FILTER_KEYS}
    filters["status"] = raw_filters["status"] if raw_filters["status"] in {"all", "not_started", "draft", "submitted", "approved", "reopened"} else "all"

    years = sorted(
        {item.academic_year_id: item.academic_year for item in assignments}.values(),
        key=lambda year: (not year.is_current, year.name),
    )
    if raw_filters["academic_year_id"] in {item.id for item in years}:
        filters["academic_year_id"] = raw_filters["academic_year_id"]
    scoped = [item for item in assignments if not filters["academic_year_id"] or item.academic_year_id == filters["academic_year_id"]]

    exams = _unique_assignments(scoped, "exam_id")
    requested_exam_id = raw_filters["exam_id"]
    if requested_exam_id is None:
        requested_exam_id = _latest_teacher_default_exam_id(
            scoped,
            academic_year_id=filters["academic_year_id"],
        )
    if requested_exam_id in {item.id for item in exams}:
        filters["exam_id"] = requested_exam_id
    scoped = [item for item in scoped if not filters["exam_id"] or item.exam_id == filters["exam_id"]]

    level_options_by_id = {}
    assignment_level_ids = {}
    for item in scoped:
        scope = assignment_scopes.get(item.id)
        if scope is None:
            assignment_level_ids[item.id] = None
            continue
        year_level, _year_class = scope
        level_id = (
            year_level.legacy_level_id
            if year_level and year_level.legacy_level_id
            else item.school_class.academic_level_id
        )
        assignment_level_ids[item.id] = level_id
        legacy_level = year_level.legacy_level if year_level else item.school_class.academic_level
        name = (year_level.name if year_level and year_level.name else None) or legacy_level.name
        sort_order = year_level.sort_order if year_level else legacy_level.sort_order
        existing = level_options_by_id.get(level_id)
        if existing is None or (year_level and not existing[1]):
            level_options_by_id[level_id] = (
                SimpleNamespace(id=level_id, name=name, sort_order=sort_order),
                bool(year_level),
            )
    levels = sorted(
        (item[0] for item in level_options_by_id.values()),
        key=lambda level: (level.sort_order, level.name.casefold()),
    )
    if raw_filters["academic_level_id"] in {item.id for item in levels}:
        filters["academic_level_id"] = raw_filters["academic_level_id"]
    scoped = [item for item in scoped if not filters["academic_level_id"] or assignment_level_ids[item.id] == filters["academic_level_id"]]

    classes = _unique_assignments(scoped, "class_id")
    if raw_filters["class_id"] in {item.id for item in classes}:
        filters["class_id"] = raw_filters["class_id"]
    scoped = [item for item in scoped if not filters["class_id"] or item.class_id == filters["class_id"]]

    subjects = _unique_assignments(scoped, "subject_id")
    if raw_filters["subject_id"] in {item.id for item in subjects}:
        filters["subject_id"] = raw_filters["subject_id"]
    scoped = [item for item in scoped if not filters["subject_id"] or item.subject_id == filters["subject_id"]]
    status_options = [
        ("all", "Dhammaan xaaladaha"),
        ("not_started", "Aan la bilaabin"),
        ("draft", "Qabyo"),
        ("reopened", "Dib loo furay"),
        ("submitted", "La gudbiyey"),
        ("approved", "La ansixiyey"),
    ]
    if filters["status"] != "all":
        scoped = [
            item for item in scoped
            if (next(iter(item.submissions), None).status if item.submissions else "not_started") == filters["status"]
        ]

    selected_id = request.args.get("assignment_id", type=int)
    assignment = next((item for item in scoped if item.id == selected_id), None)
    if assignment is None and scoped:
        assignment = scoped[0]
    filter_options = {
        "academic_years": years,
        "exams": exams,
        "levels": levels,
        "classes": classes,
        "subjects": subjects,
        "statuses": status_options,
    }
    return assignments, filter_options, filters, scoped, assignment, assignment_scopes


def _redirect_result_entry(assignment_id, preserve_status=True):
    arguments = {"assignment_id": assignment_id}
    for key in RESULT_ENTRY_FILTER_KEYS:
        if key == "status" and not preserve_status:
            continue
        value = request.form.get(key)
        if value:
            arguments[key] = value
    return redirect(url_for("teacher_portal.result_entry", **arguments))


def _ssn_teacher_result_kind(status):
    status = str(status or "")
    if "absent" in status:
        return "absent"
    if "withheld" in status:
        return "withheld"
    return "present"


def _ssn_teacher_result_phase(status):
    status = str(status or "")
    if status in {"absent", "withheld"}:
        return "draft"
    for phase in ("locked", "approved", "submitted", "draft"):
        if status == phase or status.endswith(f"_{phase}"):
            return phase
    return "draft"


def _ssn_teacher_result_status(kind, phase):
    return phase if kind == "present" else f"{kind}_{phase}"


def _ssn_teacher_submission_count(result):
    """Return the durable number of SSN submissions for the current row."""
    if not result:
        return 0
    count = int(result.submission_count or 0)
    if count:
        return count
    # Compatibility for a row created before phase 68 was applied.
    return 1 if _ssn_teacher_result_phase(result.status) in {"submitted", "approved", "locked"} else 0


def _ssn_teacher_assignments_for(teacher):
    return (
        SsnTeacherAssignment.query
        .join(SsnJointExam, SsnJointExam.id == SsnTeacherAssignment.exam_id)
        .filter(
            SsnTeacherAssignment.teacher_id == teacher.id,
            SsnTeacherAssignment.is_active.is_(True),
            SsnJointExam.status != "archived",
        )
        .options(
            joinedload(SsnTeacherAssignment.exam),
            joinedload(SsnTeacherAssignment.exam_school),
            joinedload(SsnTeacherAssignment.ssn_subject),
            joinedload(SsnTeacherAssignment.academic_year_level),
            joinedload(SsnTeacherAssignment.academic_year_class),
        )
        .order_by(SsnJointExam.official_date.desc(), SsnTeacherAssignment.id.desc())
        .all()
    )


def _ssn_compact_scope_label(value):
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _ssn_teacher_assignment_matches_candidate(assignment, candidate):
    """Check the stored SSN assignment scope against the immutable candidate snapshot."""
    if not assignment or not candidate:
        return False
    if assignment.exam_school_id and assignment.exam_school_id != candidate.exam_school_id:
        return False

    if assignment.academic_year_level_id:
        year_level = assignment.academic_year_level
        candidate_level_key = ssn_subject_level_key(candidate.level_label)
        assignment_level_key = ssn_subject_level_key(
            " ".join(
                str(value or "")
                for value in (
                    getattr(year_level, "name", None),
                    getattr(year_level, "school_stage", None),
                )
            )
        ) if year_level else None
        if candidate_level_key and assignment_level_key:
            if candidate_level_key != assignment_level_key:
                return False
        elif year_level and _ssn_compact_scope_label(candidate.level_label) != _ssn_compact_scope_label(year_level.name):
            return False

    if assignment.academic_year_class_id:
        year_class = assignment.academic_year_class
        candidate_class_key = ssn_class_scope_key(candidate.class_label)
        assignment_class_key = ssn_class_scope_key(getattr(year_class, "name", None)) if year_class else None
        if candidate_class_key and assignment_class_key:
            if candidate_class_key != assignment_class_key:
                return False
        elif year_class and _ssn_compact_scope_label(candidate.class_label) != _ssn_compact_scope_label(year_class.name):
            return False
    return True


def _ssn_teacher_assignment_priority(assignment, subject_id=None):
    """Prefer a subject-specific, class-specific assignment for one candidate."""
    return (
        1 if subject_id is not None and assignment.ssn_subject_id == subject_id else 0,
        1 if assignment.academic_year_class_id else 0,
        1 if assignment.academic_year_level_id else 0,
        1 if assignment.exam_school_id else 0,
        assignment.id or 0,
    )


def _ssn_teacher_assignments_for_candidate(assignments, candidate):
    return [
        item for item in (assignments or [])
        if item.exam_id == candidate.exam_id
        and _ssn_teacher_assignment_matches_candidate(item, candidate)
    ]


def _ssn_teacher_subjects_for_assignment(assignment, candidate):
    """Return only subjects this teacher may enter for this candidate."""
    if not assignment or not candidate or not _ssn_teacher_assignment_matches_candidate(assignment, candidate):
        return []
    subjects = ssn_subjects_for_level(assignment.exam_id, candidate.level_label)
    if assignment.ssn_subject_id is None:
        return subjects
    return [subject for subject in subjects if subject.id == assignment.ssn_subject_id]


def _ssn_teacher_assignment_or_404(teacher, assignment_id):
    return (
        SsnTeacherAssignment.query
        .filter_by(id=assignment_id, teacher_id=teacher.id, is_active=True)
        .first_or_404()
    )


def _compact_ssn_reference_code(value):
    """Compare legacy and current SSN code formatting without changing codes."""
    return re.sub(r"[\s\-/]+", "", str(value or "")).upper()


def _ssn_teacher_candidates_for(assignment):
    """Return the SSN exam roster; the teacher normally selects one by scan/ID."""
    query = (
        SsnExamCandidate.query
        .filter(
            SsnExamCandidate.exam_id == assignment.exam_id,
            SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
        )
    )
    return query.order_by(SsnExamCandidate.full_name_snapshot.asc(), SsnExamCandidate.id.asc()).all()


def _record_ssn_teacher_audit(exam, assignment, action, details):
    db.session.add(SsnAuditEvent(
        exam_id=exam.id,
        school_id=None,
        user_id=current_user.id if current_user.is_authenticated else None,
        event_type="result_workflow",
        module="SSN Teacher Result Entry",
        action=action,
        details_json=json.dumps(details, ensure_ascii=True, default=str),
        ip_address=request.remote_addr,
        user_agent=(request.user_agent.string or "")[:500],
    ))


def _ssn_teacher_result_rows(assignment, candidates, subject_id=None):
    subject_id = subject_id or assignment.ssn_subject_id
    results = {
        result.candidate_id: result
        for result in SsnCandidateResult.query.filter_by(
            exam_id=assignment.exam_id,
            subject_id=subject_id,
        ).filter(SsnCandidateResult.candidate_id.in_([item.id for item in candidates])).all()
    } if candidates and subject_id else {}
    rows = []
    for candidate in candidates:
        result = results.get(candidate.id)
        current_max_score = (
            ssn_subject_max_score(
                assignment.exam_id,
                result.subject if result else None,
                candidate.level_label,
                subject_id=subject_id,
            )
            if result
            else None
        )
        display_points = (
            ssn_rescale_score(result.points, result.max_score, current_max_score)
            if result and result.points is not None and current_max_score is not None
            else result.points if result else None
        )
        grade_details = (
            ssn_grade_details(
                assignment.exam_id,
                display_points,
                current_max_score,
                level_label=candidate.level_label,
            )
            if result and display_points is not None and current_max_score and _ssn_teacher_result_kind(result.status) == "present"
            else {"percentage": None, "grade": None}
        )
        rows.append({
            "candidate": candidate,
            "result": result,
            "display_points": display_points,
            "kind": _ssn_teacher_result_kind(result.status) if result else "present",
            "phase": _ssn_teacher_result_phase(result.status) if result else "draft",
            "percentage": grade_details["percentage"],
            "grade": grade_details["grade"],
            "submission_count": _ssn_teacher_submission_count(result),
            "submission_limit": SSN_RESULT_MAX_SUBMISSIONS,
        })
    return rows


@teacher_portal_bp.before_request
def protect_teacher_portal():
    if not request.endpoint or not request.endpoint.startswith("teacher_portal."):
        return None
    if request.endpoint in TEACHER_PUBLIC_ENDPOINTS:
        return None
    return None


def _ssn_result_login_requested(next_url):
    normalized = str(next_url or "").lower()
    return "ssn-result-entry" in normalized or "/ssn/results/scan" in normalized


def _teacher_login_brand(next_url):
    is_ssn_login = _ssn_result_login_requested(next_url)
    organization = None
    if is_ssn_login:
        try:
            organization = SsnOrganization.query.filter_by(code="SSN", is_active=True).first()
        except SQLAlchemyError:
            # Isolated test/minimal databases may not have SSN branding tables yet.
            # The template has a stable SSN fallback and login must remain available.
            db.session.rollback()
    return is_ssn_login, organization


def _ctx(teacher, filters, page_title, active_endpoint):
    options = filter_options(teacher, filters)
    today = date.today()
    has_club_assignment = ClubTeamLeaderAssignment.query.filter(
        ClubTeamLeaderAssignment.teacher_id == teacher.id,
        ClubTeamLeaderAssignment.start_date <= today,
        db.or_(ClubTeamLeaderAssignment.end_date.is_(None), ClubTeamLeaderAssignment.end_date > today),
    ).first() is not None
    return {
        "teacher": teacher,
        "filters": filters,
        "filter_options": options,
        "page_title": page_title,
        "active_endpoint": active_endpoint,
        "teacher_can": teacher_can,
        "teacher_theme": teacher_theme(),
        "teacher_settings": get_teacher_settings(),
    }


@teacher_portal_bp.route("/login", methods=["GET", "POST"])
def login():
    ssn_login, ssn_organization = _teacher_login_brand(request.args.get("next"))
    if current_user.is_authenticated and is_teacher_account():
        return redirect(safe_teacher_next_url(request.args.get("next")))
    if request.method == "POST":
        session.pop("teacher_login_username", None)
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user, teacher, error = authenticate_teacher_login(username, password)
        if error:
            record_failed_teacher_login(username, error)
            db.session.commit()
            flash(error, "danger")
            return render_template(
                "teacher/login.html",
                login_username=username,
                ssn_login=ssn_login,
                ssn_organization=ssn_organization,
            )
        else:
            login_user(user)
            session[WORKSPACE_SESSION_KEY] = WORKSPACE_SSN if ssn_login else WORKSPACE_TAYSIIR
            session["teacher_audit_session_id"] = secrets.token_urlsafe(18)
            session.pop("admin_last_activity", None)
            session.pop("admin_session_timeout_minutes", None)
            session["teacher_last_activity"] = datetime.utcnow().isoformat()
            record_teacher_login(teacher)
            db.session.commit()
            return redirect(safe_teacher_next_url(request.args.get("next")))
    login_username = session.pop("teacher_login_username", "")
    return render_template(
        "teacher/login.html",
        login_username=login_username,
        ssn_login=ssn_login,
        ssn_organization=ssn_organization,
    )


@teacher_portal_bp.route("/logout", methods=["POST"])
def logout():
    if not current_user.is_authenticated or not is_teacher_account():
        return redirect(url_for("teacher_portal.login"))
    teacher = get_current_teacher()
    if teacher and teacher.user:
        session["teacher_login_username"] = teacher.user.username
    record_teacher_logout(teacher)
    db.session.commit()
    session.pop("teacher_last_activity", None)
    session.pop("teacher_audit_session_id", None)
    session.pop(WORKSPACE_SESSION_KEY, None)
    logout_user()
    flash("You have been logged out.", "success")
    return redirect(url_for("teacher_portal.login"))


@teacher_portal_bp.route("/audit/activity", methods=["POST"])
@teacher_login_required
def audit_activity():
    """Receive one lightweight page-exit beacon for duration tracking."""
    teacher = get_current_teacher()
    payload = request.get_json(silent=True) or request.form
    try:
        duration_ms = max(0, min(86400000, int(payload.get("duration_ms", 0))))
    except (TypeError, ValueError):
        duration_ms = 0
    record_teacher_page_exit(teacher, duration_ms, payload.get("page"))
    return ("", 204)


@teacher_portal_bp.route("/audit/location", methods=["POST"])
@teacher_login_required
def audit_location():
    """Receive one explicit browser GPS permission/capture result per session."""
    teacher = get_current_teacher()
    payload = request.get_json(silent=True) or request.form
    status = str(payload.get("status") or "unavailable").strip().lower()
    try:
        event = record_teacher_gps(
            teacher,
            status,
            payload.get("latitude"),
            payload.get("longitude"),
            payload.get("accuracy_m"),
            str(payload.get("details") or "")[:400],
            str(payload.get("source") or "browser")[:24],
        )
        return jsonify({"ok": True, "status": event.gps_status or status}), 200
    except Exception:
        # GPS is optional audit evidence; a storage problem must never break the portal.
        db.session.rollback()
        current_app.logger.warning("Teacher GPS audit capture was skipped", exc_info=True)
        return jsonify({"ok": False, "status": status, "recorded": False}), 202


@teacher_portal_bp.route("/session-expired", methods=["GET"])
def session_expired():
    """End an expired browser session without posting to the logout route."""
    next_url = safe_teacher_next_url(request.args.get("next"))
    if current_user.is_authenticated:
        logout_user()
        session.clear()
    flash("Fadhiga macallinka wuu dhammaaday. Fadlan mar kale gal.", "warning")
    return redirect(url_for("teacher_portal.login", next=next_url))


@teacher_portal_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if current_user.is_authenticated and is_teacher_account():
        return redirect(url_for("teacher_portal.dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        teacher_id = request.form.get("teacher_id", "").strip()
        request_teacher_password_reset(username, teacher_id)
        db.session.commit()
        flash("Haddii xogtu sax tahay, codsiga dib-u-dejinta waa la diiwaangeliyey. La xiriir maamulka dugsiga.", "success")
        return redirect(url_for("teacher_portal.login"))
    return render_template("teacher/forgot_password.html")


@teacher_portal_bp.route("/change-password", methods=["GET", "POST"])
@teacher_login_required
def change_password():
    teacher = get_current_teacher()
    if request.method == "POST":
        current = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        if not current_user.check_password(current):
            flash("Current password is incorrect.", "danger")
        else:
            error = validate_teacher_password(new_password)
            if error:
                flash(error, "danger")
            elif new_password != confirm:
                flash("Passwords do not match.", "danger")
            else:
                current_user.set_password(new_password)
                teacher.force_password_change = False
                log_teacher_activity(teacher, "Password Changed by Teacher", "Macallinku wuxuu beddelay furaha gelitaanka.")
                db.session.commit()
                flash("Password changed successfully.", "success")
                return redirect(safe_teacher_next_url(None))
    return render_template(
        "teacher/change_password.html",
        forced=teacher_requires_password_change(),
        teacher_theme=teacher_theme(),
    )


@teacher_portal_bp.route("/", strict_slashes=False)
def dashboard():
    if not (current_user.is_authenticated and is_teacher_account()):
        return render_template("teacher/login.html", login_username=session.pop("teacher_login_username", ""))
    if teacher_requires_password_change():
        return redirect(url_for("teacher_portal.change_password"))
    return redirect(url_for("teacher_portal.result_entry", **request.args))


def _teacher_notification_school_id(teacher):
    return getattr(teacher, "school_id", None)


def _teacher_announcement_scope_clause(school_id):
    """Keep single-school announcements visible without weakening future scoping."""
    return (
        TeacherAnnouncement.school_id.is_(None)
        if school_id is None
        else TeacherAnnouncement.school_id == school_id
    )


def _teacher_can_receive_announcement(announcement, teacher_id):
    if not announcement or announcement.audience == "all":
        return announcement is not None
    return db.session.query(TeacherAnnouncementTarget.id).filter(
        TeacherAnnouncementTarget.announcement_id == announcement.id,
        TeacherAnnouncementTarget.teacher_id == teacher_id,
    ).first() is not None


def _teacher_announcement_visit_id():
    """Return a stable browser-tab visit id, with a server fallback for old clients."""
    candidate = (request.headers.get("X-Teacher-Visit-Id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._~-]{8,96}", candidate):
        candidate = (session.get("teacher_announcement_visit_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._~-]{8,96}", candidate):
        candidate = secrets.token_urlsafe(24)[:96]
        session["teacher_announcement_visit_id"] = candidate
    return candidate


def _teacher_announcement_visit_day():
    return datetime.now(ZoneInfo("Africa/Mogadishu")).date()


def _find_teacher_announcement_delivery(announcement, teacher_id, visit_id, visit_day):
    revision = int(announcement.revision or 1)
    query = TeacherAnnouncementDelivery.query.filter_by(
        announcement_id=announcement.id,
        teacher_id=teacher_id,
        revision=revision,
    )
    if announcement.repeat_policy == "visit":
        return query.filter_by(visit_id=visit_id).first()
    if announcement.repeat_policy == "daily":
        return query.filter_by(visit_day=visit_day).order_by(TeacherAnnouncementDelivery.shown_at.desc()).first()
    return query.order_by(TeacherAnnouncementDelivery.shown_at.desc()).first()


def _teacher_announcement_delivery_map(announcements, teacher_id, visit_id, visit_day):
    """Load delivery history for the feed in one query instead of one per announcement."""
    if not announcements:
        return {}

    announcements_by_id = {item.id: item for item in announcements}
    delivery_scopes = []
    for item in announcements:
        conditions = [
            TeacherAnnouncementDelivery.announcement_id == item.id,
            TeacherAnnouncementDelivery.revision == int(item.revision or 1),
        ]
        if item.repeat_policy == "visit":
            conditions.append(TeacherAnnouncementDelivery.visit_id == visit_id)
        elif item.repeat_policy == "daily":
            conditions.append(TeacherAnnouncementDelivery.visit_day == visit_day)
        delivery_scopes.append(and_(*conditions))

    rows = TeacherAnnouncementDelivery.query.filter(
        TeacherAnnouncementDelivery.teacher_id == teacher_id,
        or_(*delivery_scopes),
    ).order_by(TeacherAnnouncementDelivery.shown_at.desc()).all()
    deliveries = {}
    for row in rows:
        announcement = announcements_by_id.get(row.announcement_id)
        if announcement is None or row.announcement_id in deliveries:
            continue
        deliveries[row.announcement_id] = row
    return deliveries


def _teacher_visible_announcements(teacher):
    school_id = _teacher_notification_school_id(teacher)
    now = datetime.utcnow()
    announcements = TeacherAnnouncement.query.filter(
        _teacher_announcement_scope_clause(school_id),
        TeacherAnnouncement.is_active.is_(True),
        or_(TeacherAnnouncement.starts_at.is_(None), TeacherAnnouncement.starts_at <= now),
        or_(TeacherAnnouncement.expires_at.is_(None), TeacherAnnouncement.expires_at > now),
    ).order_by(TeacherAnnouncement.created_at.desc()).limit(25).all()
    if not announcements:
        return []
    announcement_ids = [item.id for item in announcements]
    targeted_ids = {
        row[0]
        for row in db.session.query(TeacherAnnouncementTarget.announcement_id)
        .filter(
            TeacherAnnouncementTarget.teacher_id == teacher.id,
            TeacherAnnouncementTarget.announcement_id.in_(announcement_ids),
        )
        .all()
    }
    visible = []
    visit_id = _teacher_announcement_visit_id()
    visit_day = _teacher_announcement_visit_day()
    existing_deliveries = _teacher_announcement_delivery_map(
        announcements,
        teacher.id,
        visit_id,
        visit_day,
    )
    deliveries_created = False
    for item in announcements:
        if item.audience == "selected" and item.id not in targeted_ids:
            continue
        if item.id in existing_deliveries:
            continue
        delivery = TeacherAnnouncementDelivery(
            announcement_id=item.id,
            teacher_id=teacher.id,
            revision=int(item.revision or 1),
            visit_id=visit_id,
            visit_day=visit_day,
            shown_at=now,
        )
        db.session.add(delivery)
        teacher_audit_event(
            teacher=teacher,
            event_type="notification_shown",
            action="Notification shown",
            status="shown",
            details=f"Ogeysiis: {str(item.title or '')[:240]}",
        )
        deliveries_created = True
        visible.append({
            "id": item.id,
            "title": item.title,
            "message": item.message,
            "show_popup": bool(item.show_popup),
            "send_device": bool(item.send_device),
            "created_at": (item.created_at or now).replace(tzinfo=ZoneInfo("UTC")).isoformat(),
            "repeat_policy": item.repeat_policy or "visit",
            "revision": int(item.revision or 1),
        })
    if deliveries_created:
        db.session.commit()
    return visible


@teacher_portal_bp.get("/notifications/feed")
@teacher_login_required
def teacher_notifications_feed():
    teacher = get_current_teacher()
    response = jsonify({"announcements": _teacher_visible_announcements(teacher)})
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    return response


def _notification_duration_seconds():
    payload = request.get_json(silent=True) or {}
    raw_value = payload.get("duration_seconds") if isinstance(payload, dict) else None
    if raw_value is None:
        raw_value = request.form.get("duration_seconds")
    try:
        value = int(float(raw_value))
    except (TypeError, ValueError):
        return None
    return max(0, min(value, 86400))


def _record_teacher_notification_read(announcement_id, *, dismissed=False):
    teacher = get_current_teacher()
    school_id = _teacher_notification_school_id(teacher)
    announcement = TeacherAnnouncement.query.filter(
        TeacherAnnouncement.id == announcement_id,
        _teacher_announcement_scope_clause(school_id),
    ).first_or_404()
    if not _teacher_can_receive_announcement(announcement, teacher.id):
        abort(404)
    visit_id = _teacher_announcement_visit_id()
    visit_day = _teacher_announcement_visit_day()
    delivery = _find_teacher_announcement_delivery(announcement, teacher.id, visit_id, visit_day)
    if not delivery:
        delivery = TeacherAnnouncementDelivery(
            announcement_id=announcement.id,
            teacher_id=teacher.id,
            revision=int(announcement.revision or 1),
            visit_id=visit_id,
            visit_day=visit_day,
            shown_at=datetime.utcnow(),
        )
        db.session.add(delivery)
    record = TeacherAnnouncementRead.query.filter_by(
        announcement_id=announcement.id,
        teacher_id=teacher.id,
    ).first()
    if not record:
        record = TeacherAnnouncementRead(
            announcement_id=announcement.id,
            teacher_id=teacher.id,
        )
        db.session.add(record)
    now = datetime.utcnow()
    duration = _notification_duration_seconds()
    if dismissed:
        delivery.dismissed_at = now
        delivery.closed_at = now
        record.dismissed_at = now
    else:
        delivery.read_at = delivery.read_at or now
        record.read_at = record.read_at or now
    if duration is not None:
        delivery.duration_seconds = duration
    record.interaction_revision = int(announcement.revision or 1)
    if dismissed:
        record.dismissed_at = record.dismissed_at or now
    teacher_audit_event(
        teacher=teacher,
        event_type="notification_dismissed" if dismissed else "notification_read",
        action="Notification dismissed" if dismissed else "Notification read",
        status="completed",
        duration_ms=(duration * 1000 if duration is not None else None),
        details=(
            f"Ogeysiis: {str(announcement.title or '')[:220]}"
            + (f"; duration_seconds={duration}" if duration is not None else "")
        ),
    )
    db.session.commit()
    return jsonify({"ok": True})


@teacher_portal_bp.post("/notifications/<int:announcement_id>/read")
@teacher_login_required
def mark_teacher_notification_read(announcement_id):
    return _record_teacher_notification_read(announcement_id)


@teacher_portal_bp.post("/notifications/<int:announcement_id>/dismiss")
@teacher_login_required
def dismiss_teacher_notification(announcement_id):
    return _record_teacher_notification_read(announcement_id, dismissed=True)


@teacher_portal_bp.post("/notifications/<int:announcement_id>/device-notified")
@teacher_login_required
def mark_teacher_notification_device_notified(announcement_id):
    teacher = get_current_teacher()
    school_id = _teacher_notification_school_id(teacher)
    announcement = TeacherAnnouncement.query.filter(
        TeacherAnnouncement.id == announcement_id,
        _teacher_announcement_scope_clause(school_id),
    ).first_or_404()
    if not _teacher_can_receive_announcement(announcement, teacher.id):
        abort(404)
    visit_id = _teacher_announcement_visit_id()
    delivery = _find_teacher_announcement_delivery(
        announcement,
        teacher.id,
        visit_id,
        _teacher_announcement_visit_day(),
    )
    if not delivery:
        delivery = TeacherAnnouncementDelivery(
            announcement_id=announcement.id,
            teacher_id=teacher.id,
            revision=int(announcement.revision or 1),
            visit_id=visit_id,
            visit_day=_teacher_announcement_visit_day(),
            shown_at=datetime.utcnow(),
        )
        db.session.add(delivery)
    delivery.device_notified_at = delivery.device_notified_at or datetime.utcnow()
    record = TeacherAnnouncementRead.query.filter_by(
        announcement_id=announcement.id,
        teacher_id=teacher.id,
    ).first()
    if not record:
        record = TeacherAnnouncementRead(
            announcement_id=announcement.id,
            teacher_id=teacher.id,
        )
        db.session.add(record)
    record.device_notified_at = record.device_notified_at or delivery.device_notified_at
    record.interaction_revision = int(announcement.revision or 1)
    teacher_audit_event(
        teacher=teacher,
        event_type="notification_device",
        action="Device notification sent",
        status="completed",
        details=f"Ogeysiis: {str(announcement.title or '')[:240]}",
    )
    db.session.commit()
    return jsonify({"ok": True})


@teacher_portal_bp.route("/result-entry")
@teacher_login_required
def result_entry():
    teacher = get_current_teacher()
    record_teacher_visit(teacher, "Result Entry")
    db.session.commit()
    ssn_teacher_assignments = _ssn_teacher_assignments_for(teacher)
    assignments, entry_filter_options, filters, visible_assignments, assignment, assignment_scopes = _result_entry_scope(teacher)
    deadline_labels = {
        item.id: item.deadline_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Africa/Mogadishu"))
        for item in assignments if item.deadline_at
    }
    deadline_display_labels = {
        assignment_id: _format_teacher_deadline(deadline)
        for assignment_id, deadline in deadline_labels.items()
    }

    rows = []
    submission = None
    max_score = None
    locked = False
    class_subject_unavailable = False
    grade_scales = {"exam": [], "global": [], "fallback": []}
    assignment_level_name = None
    assignment_shift_name = "Gelin aan la cayimin"
    if assignment:
        year_level, year_class, assignment_level_id = _assignment_year_scope(assignment, assignment_scopes)
        assignment_level_name = (
            year_level.name if year_level and year_level.name
            else (
                "Heerka lama xaqiijin"
                if assignment_scopes.get(assignment.id) is None
                else assignment.school_class.academic_level.name
            )
        )
        assignment_shift_name = {
            "morning": "Gelin Hore",
            "afternoon": "Gelin Dambe",
        }.get(
            str(getattr(year_class, "school_shift", None) or "").strip().lower(),
            "Gelin aan la cayimin",
        )
        class_subject_unavailable = not _assignment_subject_available(assignment, year_level, year_class)
        students = []
        if year_level and year_class and assignment.exam.academic_year_id == assignment.academic_year_id:
            students = exclude_ssn_mapped_students(students_for_scope_query(
                assignment.academic_year_id,
                level_id=assignment_level_id,
                class_id=assignment.class_id,
                exam=assignment.exam,
            )).order_by(Student.full_name).all()
        submission = TeacherResultSubmission.query.filter_by(assignment_id=assignment.id).first()
        remaining_submissions = max(
            0,
            (assignment.max_submissions or 0) - (submission.submission_count if submission else 0),
        )
        attempts_exhausted = bool(
            submission
            and submission.status in {"submitted", "reopened"}
            and remaining_submissions == 0
        )
        missing_reports = {
            report.student_id: report
            for report in TeacherResultMissingMarkReport.query.filter_by(
                assignment_id=assignment.id
            ).all()
        }
        saved_marks = {mark.student_id: mark for mark in submission.marks} if submission else {}
        official_marks = {
            result.student_id: result
            for result in Result.query.filter_by(exam_id=assignment.exam_id, subject_id=assignment.subject_id)
            .filter(Result.student_id.in_([student.id for student in students])).all()
        } if students else {}
        attendance_by_student = exam_attendance_for_students(
            assignment, [student.id for student in students]
        )
        for student in students:
            draft = saved_marks.get(student.id)
            existing = official_marks.get(student.id)
            current_score = draft.score if draft else (existing.score if existing else None)
            attendance = attendance_by_student.get(student.id)
            rows.append({
                "student": student,
                "score": current_score,
                "previous_score": draft.score if draft and draft.score is not None else (existing.score if existing else None),
                "is_existing": bool(existing),
                "has_draft_mark": bool(draft),
                "mark_status": draft.status if draft else "draft",
                "is_locked": bool(
                    (draft and draft.status == "approved")
                    or attempts_exhausted
                ),
                "attendance": attendance,
                "attendance_status_key": attendance.get("key") if attendance else None,
                "attendance_status_label": attendance.get("label") if attendance else None,
                "attendance_status_icon": attendance.get("icon") if attendance else None,
                "attendance_blocks_score": bool(attendance and attendance.get("blocks_score")),
                "attendance_review_required": bool(
                    attendance and attendance.get("blocks_score") and current_score is not None
                ),
                "missing_report": missing_reports.get(student.id),
                "action_type": (draft.last_action if draft and draft.last_action else None)
                or ("legacy" if current_score is not None else None),
            })
        max_score = resolve_subject_max_score(
            assignment.subject,
            exam=assignment.exam,
            academic_year_level_id=year_level.id if year_level else None,
            academic_level_id=assignment_level_id,
        )
        marking_configuration = get_exam_marking_configuration(
            assignment.exam,
            academic_year_level_id=year_level.id,
        ) if year_level else None
        grade_scale_cache = load_grade_scale_cache(
            assignment.exam_id,
            full_marks=marking_configuration.default_full_marks if marking_configuration else None,
        )
        grade_scales = {
            bucket: [
                {
                    "min_score": float(row["min_score"]),
                    "max_score": float(row["max_score"]),
                    **row["payload"],
                }
                for row in grade_scale_cache.get(bucket, [])
            ]
            for bucket in ("exam", "global", "fallback")
        }
        deadline_passed = bool(assignment.deadline_at and datetime.utcnow() > assignment.deadline_at)
        reopened = bool(submission and submission.status == "reopened")
        locked = (
            class_subject_unavailable
            or (deadline_passed and not reopened)
            or bool(submission and submission.status == "approved")
            or attempts_exhausted
        )

    approved_mark_count = sum(mark.status == "approved" for mark in submission.marks) if submission else 0
    pending_mark_count = sum(mark.status == "submitted" for mark in submission.marks) if submission else 0

    response = make_response(render_template(
        "teacher/result_entry.html",
        teacher=teacher,
        page_title="Gelinta natiijooyinka",
        active_endpoint="teacher_portal.result_entry",
        teacher_can=teacher_can,
        teacher_theme=teacher_theme(),
        teacher_settings=get_teacher_settings(),
        assignments=assignments,
        visible_assignments=visible_assignments,
        entry_filter_options=entry_filter_options,
        entry_filters=filters,
        deadline_labels=deadline_labels,
        deadline_display_labels=deadline_display_labels,
        assignment=assignment,
        assignment_level_name=assignment_level_name,
        assignment_shift_name=assignment_shift_name,
        submission=submission,
        rows=rows,
        missing_mark_reason_labels=MISSING_MARK_REASON_LABELS,
        missing_mark_reason_label=_missing_mark_reason_label,
        max_score=max_score,
        grade_scales=grade_scales,
        locked=locked,
        class_subject_unavailable=class_subject_unavailable,
        approved_mark_count=approved_mark_count,
        pending_mark_count=pending_mark_count,
        remaining_submissions=remaining_submissions if assignment else 0,
        ssn_teacher_assignments=ssn_teacher_assignments,
        now=datetime.utcnow(),
    ))
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    return response


@teacher_portal_bp.route("/ssn-result-entry")
@teacher_login_required
def ssn_result_entry():
    """SSN teacher console; one candidate is selected by QR or manual SSN ID."""
    session[WORKSPACE_SESSION_KEY] = WORKSPACE_SSN
    teacher = get_current_teacher()
    _, ssn_organization = _teacher_login_brand("/teacher/ssn-result-entry")
    assignments = _ssn_teacher_assignments_for(teacher)
    selected_id = request.args.get("assignment_id", type=int)
    explicit_assignment = bool(selected_id)
    assignment = None
    if selected_id:
        assignment = next((item for item in assignments if item.id == selected_id), None)
        if assignment is None:
            abort(404)

    candidate_id = request.args.get("candidate_id", type=int)
    candidate_code = (request.args.get("candidate_code") or "").strip()
    qr_token = (request.args.get("qr_token") or "").strip()
    candidate = None
    lookup_error = None
    # A QR sticker identifies the candidate, not a subject.  When the scan
    # arrives without an explicit assignment, resolve the exam first and then
    # combine all subject assignments that belong to this teacher.
    if not explicit_assignment and assignments and (candidate_id or qr_token or candidate_code):
        exam_ids = {item.exam_id for item in assignments}
        candidate_query = SsnExamCandidate.query.filter(
            SsnExamCandidate.exam_id.in_(exam_ids),
            SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
        )
        if candidate_id:
            candidate = candidate_query.filter(SsnExamCandidate.id == candidate_id).first()
        elif qr_token:
            candidate = candidate_query.filter(SsnExamCandidate.qr_token == qr_token).first()
        elif candidate_code:
            candidate = candidate_query.filter(
                func.upper(SsnExamCandidate.candidate_code) == candidate_code.upper()
            ).first()
        if candidate:
            candidate_assignments = _ssn_teacher_assignments_for_candidate(assignments, candidate)
            if candidate_assignments:
                assignment = max(candidate_assignments, key=_ssn_teacher_assignment_priority)
            else:
                assignment = next((item for item in assignments if item.exam_id == candidate.exam_id), None)
        elif assignments:
            assignment = assignments[0]
    elif assignments:
        assignment = assignments[0]

    if assignment and candidate_id and candidate is None:
        candidate = SsnExamCandidate.query.filter_by(
            id=candidate_id,
            exam_id=assignment.exam_id,
        ).filter(SsnExamCandidate.status.notin_(("withdrawn", "deleted"))).first()
        if not candidate:
            lookup_error = "Ardaygaas kuma jiro SSN exam-kan."
    elif assignment and qr_token and candidate is None:
        candidate = SsnExamCandidate.query.filter_by(
            qr_token=qr_token,
            exam_id=assignment.exam_id,
        ).filter(SsnExamCandidate.status.notin_(("withdrawn", "deleted"))).first()
        if not candidate:
            lookup_error = "QR-gaasi kuma xirna imtixaan-gale SSN-kan."
    elif assignment and candidate_code and candidate is None:
        # Prefer the immutable SSN reference code. A name is only a fallback,
        # and ambiguous names must never silently select the wrong candidate.
        active_candidate_query = SsnExamCandidate.query.filter(
            SsnExamCandidate.exam_id == assignment.exam_id,
            SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
        )
        compact_code = _compact_ssn_reference_code(candidate_code)
        compact_candidate_code = func.upper(SsnExamCandidate.candidate_code)
        for separator in ("-", "/", " "):
            compact_candidate_code = func.replace(compact_candidate_code, separator, "")
        candidate = active_candidate_query.filter(
            or_(
                SsnExamCandidate.candidate_code.ilike(candidate_code),
                compact_candidate_code == compact_code,
            ),
        ).first()
        if not candidate:
            organization = getattr(assignment.exam, "organization", None)
            constant = str(getattr(organization, "reference_code_constant", None) or "SSN").strip().upper()
            separator = getattr(organization, "reference_code_separator", "")
            current_prefix = _compact_ssn_reference_code(f"{constant}{separator}")
            try:
                reference_length = int(getattr(organization, "reference_code_length", 4) or 4)
            except (TypeError, ValueError):
                reference_length = 4
            code_tail = ""
            if current_prefix and compact_code.startswith(current_prefix):
                code_tail = compact_code[len(current_prefix):]
            elif len(compact_code) == reference_length:
                code_tail = compact_code
            elif len(compact_code) > reference_length and any(
                character.isalpha() for character in compact_code[:-reference_length]
            ):
                # The admin may have changed the constant; keep old sticker
                # codes usable by matching their immutable body once.
                code_tail = compact_code[-reference_length:]
            if len(code_tail) == reference_length:
                suffix_matches = active_candidate_query.filter(
                    func.substr(compact_candidate_code, -len(code_tail)) == code_tail,
                ).limit(2).all()
                if len(suffix_matches) == 1:
                    candidate = suffix_matches[0]
                elif len(suffix_matches) > 1:
                    lookup_error = "Code-kan wuxuu la jaanqaadayaa arday badan; geli CODE-ka Sticker-ka oo buuxa."
        if not candidate:
            name_matches = (
                active_candidate_query
                .filter(SsnExamCandidate.full_name_snapshot.ilike(f"%{candidate_code}%"))
                .order_by(SsnExamCandidate.id.asc())
                .limit(2)
                .all()
            )
            if len(name_matches) == 1:
                candidate = name_matches[0]
            elif len(name_matches) > 1:
                lookup_error = "Magacan waxaa ku jira arday badan; fadlan geli CODE-ka Sticker-ka."
        if not candidate and not lookup_error:
            lookup_error = "Code-ka maaha mid jira!"

    candidates = [candidate] if candidate else []
    selected_subject_id = request.args.get("subject_id", type=int)
    subject_assignment_ids = {}
    if candidate:
        matching_assignments = _ssn_teacher_assignments_for_candidate(assignments, candidate)
        if matching_assignments:
            # assignment_id selects the SSN exam context only.  A teacher can
            # have several scoped rows, so always aggregate every matching
            # level/class/subject assignment for the scanned candidate.
            assignment = max(matching_assignments, key=_ssn_teacher_assignment_priority)

        subjects_by_id = {}
        for subject_assignment in matching_assignments:
            for subject in _ssn_teacher_subjects_for_assignment(subject_assignment, candidate):
                subjects_by_id.setdefault(subject.id, subject)
        subjects = sorted(
            subjects_by_id.values(),
            key=lambda item: (item.sort_order or 0, (item.name or "").casefold(), item.id),
        )
        for subject in subjects:
            eligible_assignments = [
                item for item in matching_assignments
                if subject in _ssn_teacher_subjects_for_assignment(item, candidate)
            ]
            if eligible_assignments:
                subject_assignment_ids[subject.id] = max(
                    eligible_assignments,
                    key=lambda item: _ssn_teacher_assignment_priority(item, subject.id),
                ).id
        if not subjects and not lookup_error:
            lookup_error = "Macallinkan maaddo SSN ah looma xilsaarin heerka ardaygan."
    else:
        subjects = []
    if selected_subject_id and not any(subject.id == selected_subject_id for subject in subjects):
        selected_subject_id = None
    subject_max_scores = {
        subject.id: ssn_subject_max_score(assignment.exam_id, subject, candidate.level_label)
        for subject in subjects
    } if assignment and candidate else {}
    rows = _ssn_teacher_result_rows(assignment, candidates, selected_subject_id) if assignment else []
    selected_row = rows[0] if rows else None
    selected_result = selected_row.get("result") if selected_row else None
    # Grade Management is the live source of truth. Do not let an older
    # result snapshot (often /100) widen the current entry field when the
    # configured maximum is /10.
    entry_max_score = subject_max_scores.get(selected_subject_id)
    ssn_grade_scales = ssn_grade_scale_rows(
        assignment.exam_id,
        candidate.level_label if candidate else None,
    ) if assignment else []
    subject_scope_label = {
        "secondary": "Dugsi Sare · Form 4",
        "middle": "Dugsi Dhexe · 8aad",
    }.get(ssn_subject_level_key(candidate.level_label) if candidate else None, "Heerka ardayga")
    editing_locked = bool(
        assignment and assignment.exam.status not in {"draft", "registration", "marking"}
    )
    response = make_response(render_template(
        "teacher/ssn_result_entry.html",
        teacher=teacher,
        page_title="SSN · Gelinta natiijooyinka",
        active_endpoint="teacher_portal.ssn_result_entry",
        ssn_organization=ssn_organization,
        teacher_can=teacher_can,
        teacher_theme=teacher_theme(),
        teacher_settings=get_teacher_settings(),
        assignments=assignments,
        assignment=assignment,
        rows=rows,
        subjects=subjects,
        subject_scope_label=subject_scope_label,
        selected_subject_id=selected_subject_id,
        subject_assignment_ids=subject_assignment_ids,
        ssn_grade_scales=ssn_grade_scales,
        subject_max_scores=subject_max_scores,
        entry_max_score=entry_max_score,
        lookup_error=lookup_error,
        editing_locked=editing_locked,
        now=datetime.utcnow(),
    ))
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    return response


@teacher_portal_bp.route("/ssn-result-entry/scanner")
@teacher_login_required
def ssn_qr_scanner():
    """Open the teacher-only SSN camera scanner, not the school submission portal."""
    session[WORKSPACE_SESSION_KEY] = WORKSPACE_SSN
    teacher = get_current_teacher()
    _, ssn_organization = _teacher_login_brand("/teacher/ssn-result-entry/scanner")
    assignments = _ssn_teacher_assignments_for(teacher)
    selected_id = request.args.get("assignment_id", type=int)
    assignment = None
    if selected_id:
        assignment = next((item for item in assignments if item.id == selected_id), None)
        if assignment is None:
            abort(404)
    elif assignments:
        assignment = assignments[0]
    response = make_response(render_template(
        "teacher/ssn_qr_scanner.html",
        teacher=teacher,
        page_title="SSN · QR Scanner",
        active_endpoint="teacher_portal.ssn_qr_scanner",
        ssn_organization=ssn_organization,
        teacher_can=teacher_can,
        teacher_theme=teacher_theme(),
        teacher_settings=get_teacher_settings(),
        assignments=assignments,
        assignment=assignment,
    ))
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    return response


@teacher_portal_bp.post("/ssn-result-entry/save")
@teacher_login_required
def ssn_result_entry_save():
    """Save one scanned/manual SSN mark without touching legacy TeacherResult* records."""
    session[WORKSPACE_SESSION_KEY] = WORKSPACE_SSN
    teacher = get_current_teacher()
    assignment_id = request.form.get("assignment_id", type=int)
    if not assignment_id:
        flash("Xilsaarista SSN lama helin.", "warning")
        return redirect(url_for("teacher_portal.ssn_result_entry"))
    assignment = _ssn_teacher_assignment_or_404(teacher, assignment_id)
    if assignment.exam.status not in {"draft", "registration", "marking"}:
        flash("Imtixaankan SSN wuu xiran yahay; natiijo cusub lama kaydin karo.", "warning")
        return redirect(url_for("teacher_portal.ssn_result_entry", assignment_id=assignment.id))

    action = (request.form.get("action") or "draft").strip().lower()
    if action not in {"draft", "submit"}:
        abort(400)
    candidate_id = request.form.get("candidate_id", type=int)
    candidate = SsnExamCandidate.query.filter_by(
        id=candidate_id,
        exam_id=assignment.exam_id,
    ).filter(SsnExamCandidate.status.notin_(("withdrawn", "deleted"))).first() if candidate_id else None
    if not candidate:
        flash("Marka hore QR scan garee ama geli SSN ID-ga ardayga.", "warning")
        return redirect(url_for("teacher_portal.ssn_result_entry", assignment_id=assignment.id))
    subject_id = request.form.get("subject_id", type=int)
    subject = SsnExamSubject.query.filter_by(
        id=subject_id,
        exam_id=assignment.exam_id,
        is_active=True,
    ).first() if subject_id else None
    allowed_subjects = _ssn_teacher_subjects_for_assignment(assignment, candidate)
    allowed_subject_ids = {item.id for item in allowed_subjects}
    if not subject:
        flash("Dooro maaddada SSN ee natiijada.", "warning")
        return redirect(url_for("teacher_portal.ssn_result_entry", assignment_id=assignment.id, candidate_id=candidate.id))
    if subject.id not in allowed_subject_ids:
        flash("Maaddadan kuma xirna heerka ardaygan. Dooro maadada heerka saxda ah.", "warning")
        return redirect(url_for("teacher_portal.ssn_result_entry", assignment_id=assignment.id, candidate_id=candidate.id))
    candidates = [candidate]
    candidate_by_id = {candidate.id: candidate for candidate in candidates}
    existing_by_candidate = {
        result.candidate_id: result
        for result in SsnCandidateResult.query.filter_by(
            exam_id=assignment.exam_id,
            subject_id=subject.id,
        ).filter(SsnCandidateResult.candidate_id.in_(list(candidate_by_id))).all()
    } if candidate_by_id else {}
    configured_max_score = ssn_subject_max_score(
        assignment.exam_id,
        subject,
        candidate.level_label,
    )
    errors = []
    changed = 0
    now = datetime.utcnow()

    for candidate in candidates:
        result = existing_by_candidate.get(candidate.id)
        # Always validate against the live Grade Management maximum. A
        # historical result snapshot must never make a current /10 field
        # accept /100 values.
        row_max_score = configured_max_score
        phase = _ssn_teacher_result_phase(result.status) if result else "draft"
        if (
            result
            and result.entered_by_id
            and result.entered_by_id != current_user.id
            and phase not in {"approved", "locked"}
        ):
            errors.append(
                f"{candidate.full_name_snapshot} · {subject.name} waxaa hadda haya macallin kale; "
                "admin-ku ha dib u furo ama ha beddelo xilsaarista ka hor sixid."
            )
            continue
        raw_state = request.form.get(f"state_{candidate.id}")
        raw_points = request.form.get(f"points_{candidate.id}")
        # A published/locked result remains protected. A submitted result may
        # be revised and sent again, up to the SSN five-submission limit.
        if raw_state is None and result:
            continue
        if raw_state is None:
            raw_state = "present"
        raw_state = raw_state.strip().lower()
        if raw_state not in {"present", "absent", "withheld"}:
            errors.append(f"Xaalad aan la aqbalin: {candidate.full_name_snapshot}.")
            continue
        if phase in {"approved", "locked"}:
            errors.append(f"{candidate.full_name_snapshot} waa la ansixiyey/la xiray; admin ha dib u furo ka hor sixid.")
            continue
        current_submission_count = _ssn_teacher_submission_count(result)
        next_submission_count = current_submission_count + (1 if action == "submit" else 0)
        if action == "submit" and next_submission_count > SSN_RESULT_MAX_SUBMISSIONS:
            errors.append(
                f"{candidate.full_name_snapshot} wuxuu gaaray {SSN_RESULT_MAX_SUBMISSIONS} gudbin; "
                "natiijada ugu dambeysa ayaa hadda la isticmaalayaa."
            )
            continue

        points = None
        if raw_state == "present":
            if not str(raw_points or "").strip():
                if action == "submit":
                    errors.append(f"Dhibcaha {candidate.full_name_snapshot} waa ka maqan yihiin.")
                else:
                    # A draft may be created before the marker has entered a score.
                    points = None
            else:
                points, error = ssn_parse_score_input(raw_points, row_max_score)
                if error:
                    if error == "over_max":
                        errors.append(f"Dhibcaha {candidate.full_name_snapshot} kama badnaan karaan {row_max_score}.")
                    else:
                        errors.append(f"Dhibcaha {candidate.full_name_snapshot} waa khaldan yihiin.")
                    continue
                if points > row_max_score:
                    errors.append(f"Dhibcaha {candidate.full_name_snapshot} kama badnaan karaan {row_max_score}.")
                    continue

        if result is None:
            result = SsnCandidateResult(
                exam_id=assignment.exam_id,
                candidate_id=candidate.id,
                subject_id=subject.id,
                max_score=row_max_score,
                submission_count=1 if action == "submit" else 0,
            )
            db.session.add(result)
        else:
            # Keep the old value before replacing the current row. The admin
            # sees the latest row only, while this immutable entry preserves
            # every prior score/state for audit and comparison.
            db.session.add(SsnResultChangeRequest(
                result=result,
                old_points=result.points,
                new_points=points,
                reason=(
                    f"Teacher {'resubmission' if action == 'submit' else 'draft update'} "
                    f"({next_submission_count if action == 'submit' else current_submission_count}/"
                    f"{SSN_RESULT_MAX_SUBMISSIONS}); "
                    f"xaalad {result.status} -> {_ssn_teacher_result_status(_ssn_teacher_result_kind(raw_state), 'submitted' if action == 'submit' else 'draft')}"
                ),
                status="teacher_revision",
                requested_by_id=current_user.id,
                decided_by_id=current_user.id,
                decided_at=now,
            ))
            if action == "submit":
                result.submission_count = next_submission_count
        result.points = points
        result.max_score = row_max_score
        result.status = _ssn_teacher_result_status(raw_state, "submitted" if action == "submit" else "draft")
        result.entered_by_id = current_user.id
        result.submitted_at = now if action == "submit" else None
        result.approved_by_id = None
        result.approved_at = None
        result.published_at = None
        changed += 1

    if errors:
        db.session.rollback()
        preview = "Gudbin lama samayn. " + " ".join(errors[:3])
        if len(errors) > 3:
            preview += f" Iyo {len(errors) - 3} kale."
        flash(preview, "danger")
        return redirect(url_for("teacher_portal.ssn_result_entry", assignment_id=assignment.id, candidate_id=candidate.id, subject_id=subject.id))

    if changed:
        _record_ssn_teacher_audit(
            assignment.exam,
            assignment,
            "teacher_submitted_for_review" if action == "submit" else "teacher_saved_draft",
            {
                "assignment_id": assignment.id,
                "subject_id": subject.id,
                "candidate_count": changed,
                "phase": "submitted" if action == "submit" else "draft",
                "submission_count": next_submission_count if action == "submit" else current_submission_count,
                "submission_limit": SSN_RESULT_MAX_SUBMISSIONS,
            },
        )
        try:
            db.session.commit()
        except IntegrityError:
            # Two teachers can submit at the same moment.  The SSN
            # candidate/subject unique key wins atomically; never create a
            # second result or leak a legacy Taysiir record.
            db.session.rollback()
            flash(
                "Natiijadan waxaa isla waqtigaas gelinaya macallin kale. "
                "Fadlan dib u akhri xaaladda oo isku day mar kale.",
                "warning",
            )
            return redirect(url_for(
                "teacher_portal.ssn_result_entry",
                assignment_id=assignment.id,
                candidate_id=candidate.id,
                subject_id=subject.id,
            ))
        if action == "submit":
            flash(
                f"Guul: {candidate.full_name_snapshot} · {subject.name} waxaa loo gudbiyey Review. "
                f"Gudbin {next_submission_count}/{SSN_RESULT_MAX_SUBMISSIONS}; admin-ku wuxuu arkayaa nooca ugu dambeeya, "
                "noocyadii horena history-ga ayaa lagu hayaa.",
                "success",
            )
        else:
            flash(
                f"Qabyo waa la kaydiyey: {candidate.full_name_snapshot} · {subject.name}. "
                f"Gudbin la isticmaalay {current_submission_count}/{SSN_RESULT_MAX_SUBMISSIONS}.",
                "success",
            )
    else:
        flash("Wax cusub oo la kaydiyo lama helin; hubi dhibcaha iyo maaddada.", "info")
    return redirect(url_for("teacher_portal.ssn_result_entry", assignment_id=assignment.id, candidate_id=candidate.id, subject_id=subject.id))


@teacher_portal_bp.route("/result-entry/missing-mark-report", methods=["POST"])
@teacher_login_required
def result_entry_missing_mark_report():
    teacher = get_current_teacher()
    payload = request.get_json(silent=True) or {}
    assignment = TeacherResultAssignment.query.filter_by(
        id=payload.get("assignment_id"),
        teacher_id=teacher.id,
        is_active=True,
        deleted_at=None,
    ).first_or_404()
    submission = TeacherResultSubmission.query.filter_by(assignment_id=assignment.id).first()

    def failure(message, status=400):
        return jsonify(success=False, message=message), status

    if submission and submission.status == "approved":
        return failure("Xaashidan waa la ansixiyey oo way xiran tahay.", 409)
    year_level, year_class, assignment_level_id = _assignment_year_scope(assignment)
    if not year_level or not year_class or assignment.exam.academic_year_id != assignment.academic_year_id:
        return failure("Xilsaaristan hadda ma shaqaynayso. Dib u cusboonaysii bogga.", 409)
    if not _assignment_subject_available(assignment, year_level, year_class):
        return failure("Maamulka ayaa maaddadan fasalkan ka reebay. Xogtii hore way sii jirtaa, balse gelin cusub lama samayn karo.", 409)
    try:
        student_id = int(payload.get("student_id"))
    except (TypeError, ValueError):
        return failure("Ardayga lama aqoonsan. Dib u cusboonaysii bogga.")
    # This single-student endpoint already has the exact year-aware scope.
    # Validate the enrollment directly instead of rebuilding the full roster
    # query for one student.
    enrollment = (
        StudentEnrollment.query
        .options(joinedload(StudentEnrollment.student))
        .filter(
            StudentEnrollment.student_id == student_id,
            StudentEnrollment.academic_year_id == assignment.academic_year_id,
            StudentEnrollment.academic_year_level_id == year_level.id,
            StudentEnrollment.academic_year_class_id == year_class.id,
            StudentEnrollment.status.in_(("active", "completed")),
        )
        .first()
    )
    student = enrollment.student if enrollment else None
    if not student or is_ssn_mapped_student(student.id):
        return failure("Ardaygani kuma jiro fasalka xilsaaran.", 403)

    mark = TeacherResultMark.query.join(TeacherResultSubmission).filter(
        TeacherResultSubmission.assignment_id == assignment.id,
        TeacherResultMark.student_id == student.id,
    ).first()
    official = Result.query.filter_by(
        exam_id=assignment.exam_id,
        subject_id=assignment.subject_id,
        student_id=student.id,
    ).first()
    if (mark and (mark.score is not None or mark.status in {"submitted", "approved"})) or (official and official.score is not None):
        return failure("Ardaygan dhibic ayuu leeyahay; marka hore hubi dhibcaha ka hor warbixinta.", 409)

    reason = str(payload.get("reason") or "").strip()
    if reason not in MISSING_MARK_REASON_LABELS:
        return failure("Xulo sababta saxda ah ee dhibcuhu u maqan yihiin.", 422)
    note = str(payload.get("note") or "").strip()
    if len(note) > 500:
        return failure("Faalladu kama badnaan karto 500 xaraf.", 422)
    if reason == "other" and not note:
        return failure("Faallo ku dar markaad doorato sabab kale.", 422)

    report = TeacherResultMissingMarkReport.query.filter_by(
        assignment_id=assignment.id, student_id=student.id
    ).first()
    created = report is None
    previous_status = report.status if report else None
    changed = bool(
        created
        or report.reason != reason
        or (report.note or "") != note
        or report.status != "open"
    )
    if not report:
        report = TeacherResultMissingMarkReport(
            assignment_id=assignment.id,
            student_id=student.id,
            teacher_id=teacher.id,
            reported_by_id=current_user.id,
        )
        db.session.add(report)
    report.reason = reason
    report.note = note or None
    report.status = "open"
    report.resolved_at = None
    report.resolved_by_id = None
    report.resolved_by_mark_id = None

    if changed:
        reason_text = _missing_mark_reason_label(reason, student.gender)
        event_note = f"{student.student_code or student.full_name}: {reason_text}"
        if note:
            event_note = f"{event_note} · {note}"
        record_teacher_result_event(
            assignment,
            "missing_mark_reported" if created or previous_status == "resolved" else "missing_mark_report_updated",
            submission=submission,
            status_from=previous_status,
            status_to="open",
            note=event_note,
        )
    db.session.commit()
    return jsonify(
        success=True,
        student_id=student.id,
        reason=report.reason,
        reason_label=_missing_mark_reason_label(report.reason, student.gender),
        note=report.note or "",
        status=report.status,
        message="Sababta dhibcaha maqan waa la gudbiyey.",
    )


@teacher_portal_bp.route("/result-entry/autosave", methods=["POST"])
@teacher_login_required
def result_entry_autosave():
    teacher = get_current_teacher()
    payload = request.get_json(silent=True) or {}
    assignment = TeacherResultAssignment.query.filter_by(
        id=payload.get("assignment_id"), teacher_id=teacher.id, is_active=True
    ).first_or_404()
    now = datetime.utcnow()
    submission = TeacherResultSubmission.query.filter_by(assignment_id=assignment.id).first()

    def failure(message, status=400):
        return jsonify(success=False, message=message), status

    if submission and submission.status == "approved":
        return failure("Xaashida oo dhan waa la ansixiyey oo way xiran tahay. Maamulka ayaa dib u furi kara.", 409)
    remaining_submissions = max(
        0,
        (assignment.max_submissions or 0) - (submission.submission_count if submission else 0),
    )
    if (
        submission
        and submission.status in {"submitted", "reopened"}
        and remaining_submissions == 0
    ):
        return failure("Isku-dayadii gudbinta way dhammaadeen. La xiriir maamulka.", 409)
    if assignment.deadline_at and now > assignment.deadline_at and not (submission and submission.status == "reopened"):
        return failure("Waqtigii gudbinta natiijadan wuu dhammaaday.", 409)

    year_level, year_class, assignment_level_id = _assignment_year_scope(assignment)
    if not year_level or not year_class or assignment.exam.academic_year_id != assignment.academic_year_id:
        return failure("Xilsaarista natiijadu hadda ma shaqaynayso. Dib u cusboonaysii bogga.", 409)
    if not _assignment_subject_available(assignment, year_level, year_class):
        return failure("Maamulka ayaa maaddadan fasalkan ka reebay. Xogtii hore way sii jirtaa, balse gelin cusub lama samayn karo.", 409)
    try:
        student_id = int(payload.get("student_id"))
    except (TypeError, ValueError):
        return failure("Ardayga lama aqoonsan. Dib u cusboonaysii bogga.", 400)
    # Autosave is called repeatedly while a teacher enters a class.  Keep the
    # lookup bounded to the indexed enrollment key for this one student.
    enrollment = (
        StudentEnrollment.query
        .options(joinedload(StudentEnrollment.student))
        .filter(
            StudentEnrollment.student_id == student_id,
            StudentEnrollment.academic_year_id == assignment.academic_year_id,
            StudentEnrollment.academic_year_level_id == year_level.id,
            StudentEnrollment.academic_year_class_id == year_class.id,
            StudentEnrollment.status.in_(("active", "completed")),
        )
        .first()
    )
    student = enrollment.student if enrollment else None
    if not student or is_ssn_mapped_student(student.id):
        return failure("Ardaygani kuma jiro fasalka xilsaaran.", 403)

    marks = {mark.student_id: mark for mark in submission.marks} if submission else {}
    mark = marks.get(student.id)
    if mark and mark.status == "approved":
        return failure("Dhibcahan hore ayaa maamulka loogu gudbiyey, mana la beddeli karo.", 409)
    if mark and mark.status == "submitted" and remaining_submissions <= 0:
        return failure("Isku-dayadii gudbinta way dhammaadeen. La xiriir maamulka.", 409)

    attendance = exam_attendance_for_students(assignment, [student.id]).get(student.id)
    official = Result.query.filter_by(
        exam_id=assignment.exam_id, subject_id=assignment.subject_id, student_id=student.id
    ).first()

    raw_score = payload.get("score", "")
    raw_score = "" if raw_score is None else str(raw_score).strip()
    if attendance and attendance.get("blocks_score") and raw_score:
        return failure(attendance_score_block_message(attendance), 409)
    score = None
    if raw_score:
        configured_maximum = resolve_subject_max_score(
            assignment.subject,
            exam=assignment.exam,
            academic_year_level_id=year_level.id,
            academic_level_id=assignment_level_id,
        )
        if configured_maximum is None:
            return failure("Xadka dhibcaha maaddadan lama dejin. La xiriir maamulka.", 409)
        score, score_error = _parse_result_entry_score(raw_score)
        if score_error == "precision":
            return failure("Geli dhibcaha ugu badnaan laba meelood oo jajab ah.", 422)
        if score_error:
            return failure("Darajada ma saxna. Geli nambar sax ah.", 422)
        maximum = Decimal(str(configured_maximum))
        if score > maximum:
            return failure("Darajadu waxay dhaaftay %s. Hubi nambarka." % maximum, 422)

    if not raw_score:
        if attendance and attendance.get("blocks_score"):
            display_score = mark.score if mark else (official.score if official else None)
            return jsonify(
                success=True,
                student_id=student.id,
                score=str(display_score) if display_score is not None else None,
                mark_status=mark.status if mark else "draft",
                has_draft=bool(mark),
                attendance_status=attendance.get("key"),
                attendance_status_label=attendance.get("label"),
                attendance_blocks_score=True,
                saved_at=now.isoformat(),
            )
        if mark and mark.status in {"draft", "submitted"}:
            previous_score = mark.score
            had_previous_action = bool(mark.last_action)
            action_type = _set_result_mark_action(mark, previous_score, None, now)
            if action_type:
                record_teacher_result_mark_revision(
                    mark, previous_score, None, action_type,
                    is_change=previous_score is not None or had_previous_action,
                    entry_status="draft",
                    submission_attempt=_next_result_submission_attempt(submission),
                )
            mark.score = None
            mark.status = "draft"
        report = _sync_missing_mark_report(
            assignment,
            student.id,
            has_score=bool((mark.score if mark else None) is not None or (official and official.score is not None)),
            now=now,
            submission=submission,
            mark=mark,
        )
        db.session.commit()
        display_score = mark.score if mark else (official.score if official else None)
        return jsonify(
            success=True,
            student_id=student.id,
            score=str(display_score) if display_score is not None else None,
            mark_status=mark.status if mark else "draft",
            has_draft=bool(mark),
            missing_report_status=report.status if report else None,
            missing_report_reason=report.reason if report else None,
            missing_report_note=(report.note or "") if report else "",
            action_type=(mark.last_action if mark and mark.last_action else None)
            or ("legacy" if display_score is not None else None),
            saved_at=now.isoformat(),
        )

    if not submission:
        submission = TeacherResultSubmission(assignment=assignment)
        db.session.add(submission)
        db.session.flush()
    previous_score = mark.score if mark else (official.score if official else None)
    had_previous_action = bool(mark and mark.last_action)
    if not mark:
        mark = TeacherResultMark(submission=submission, student_id=student.id)
        db.session.add(mark)
    action_type = _set_result_mark_action(mark, previous_score, score, now)
    mark.score = score
    mark.status = "draft"
    report = _sync_missing_mark_report(
        assignment,
        student.id,
        has_score=True,
        now=now,
        submission=submission,
        mark=mark,
    )
    if submission.status not in {"submitted", "reopened"}:
        submission.status = "draft"
    if action_type:
        record_teacher_result_mark_revision(
            mark, previous_score, score, action_type,
            is_change=previous_score is not None or had_previous_action,
            entry_status="draft",
            submission_attempt=_next_result_submission_attempt(submission),
        )
    db.session.commit()
    return jsonify(
        success=True,
        student_id=student.id,
        score=str(score),
        mark_status=mark.status,
        has_draft=True,
        missing_report_status=report.status if report else None,
        missing_report_reason=report.reason if report else None,
        missing_report_note=(report.note or "") if report else "",
        action_type=mark.last_action or "legacy",
        saved_at=now.isoformat(),
    )


@teacher_portal_bp.route("/result-entry/save", methods=["POST"])
@teacher_login_required
def result_entry_save():
    teacher = get_current_teacher()
    wants_json = request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.accept_mimetypes.best == "application/json"

    def failure(message, category="danger", status=422):
        if wants_json:
            return jsonify(success=False, message=message), status
        flash(message, category)
        return _redirect_result_entry(assignment.id)

    assignment = TeacherResultAssignment.query.filter_by(
        id=request.form.get("assignment_id", type=int), teacher_id=teacher.id, is_active=True
    ).first_or_404()
    now = datetime.utcnow()
    submission = TeacherResultSubmission.query.filter_by(assignment_id=assignment.id).first()
    action = request.form.get("action")
    if submission and submission.status == "approved":
        return failure("Xaashida oo dhan waa la ansixiyey oo way xiran tahay. Maamulka ayaa dib u furi kara.", "warning", 409)
    if assignment.deadline_at and now > assignment.deadline_at and not (submission and submission.status == "reopened"):
        return failure("Waqtigii gudbinta natiijadan wuu dhammaaday.", "danger", 409)
    if (
        action == "submit"
        and submission
        and submission.status in {"submitted", "reopened"}
        and submission.submission_count >= assignment.max_submissions
    ):
        return failure("Tirada gudbinta ee laguu oggolaaday way dhammaatay. La xiriir maamulka.", "danger", 409)

    year_level, year_class, assignment_level_id = _assignment_year_scope(assignment)
    if not year_level or not year_class or assignment.exam.academic_year_id != assignment.academic_year_id:
        abort(409, "The academic assignment is no longer valid.")
    if not _assignment_subject_available(assignment, year_level, year_class):
        return failure("Maamulka ayaa maaddadan fasalkan ka reebay. Xogtii hore way sii jirtaa, balse gelin cusub lama samayn karo.", "warning", 409)
    students = exclude_ssn_mapped_students(students_for_scope_query(
        assignment.academic_year_id,
        level_id=assignment_level_id,
        class_id=assignment.class_id,
        exam=assignment.exam,
    )).order_by(Student.full_name).all()
    official_scores = {
        result.student_id: result.score
        for result in Result.query.filter_by(exam_id=assignment.exam_id, subject_id=assignment.subject_id)
        .filter(Result.student_id.in_([student.id for student in students])).all()
    } if students else {}
    max_score = Decimal(str(resolve_subject_max_score(
        assignment.subject,
        exam=assignment.exam,
        academic_year_level_id=year_level.id,
        academic_level_id=assignment_level_id,
    )))
    errors = []
    precision_errors = []
    submit_now = action == "submit"
    existing_marks = {
        mark.student_id: mark for mark in submission.marks
    } if submission else {}
    missing_reports_by_student = {
        report.student_id: report
        for report in TeacherResultMissingMarkReport.query.filter(
            TeacherResultMissingMarkReport.assignment_id == assignment.id,
            TeacherResultMissingMarkReport.student_id.in_([student.id for student in students]),
        ).all()
    } if students else {}
    attendance_by_student = exam_attendance_for_students(
        assignment, [student.id for student in students]
    )
    previous_submission_status = submission.status if submission else None
    remaining_submissions = max(
        0,
        (assignment.max_submissions or 0) - (submission.submission_count if submission else 0),
    )
    revision_changes = []
    score_by_student = {}
    attendance_errors = []
    for student in students:
        mark = existing_marks.get(student.id)
        if mark and mark.status == "approved":
            continue
        raw = (request.form.get(f"score_{student.id}") or "").strip()
        attendance = attendance_by_student.get(student.id)
        if attendance and attendance.get("blocks_score"):
            if raw:
                attendance_errors.append(
                    f"{student.full_name} ({attendance.get('label')})"
                )
            # Keep any previous score untouched until the attendance record is
            # corrected or explicitly reviewed by the school.
            continue
        if not raw:
            if mark and mark.status == "submitted":
                if remaining_submissions <= 0:
                    return failure("Isku-dayadii gudbinta way dhammaadeen. La xiriir maamulka.", "danger", 409)
                previous_score = mark.score
                had_previous_action = bool(mark.last_action)
                action_type = _set_result_mark_action(mark, previous_score, None, now)
                if action_type:
                    revision_changes.append((
                        mark, previous_score, None, action_type,
                        previous_score is not None or had_previous_action,
                    ))
                mark.score = None
                mark.status = "draft"
            continue
        score, score_error = _parse_result_entry_score(raw)
        if score_error == "precision":
            precision_errors.append(student.full_name)
            continue
        if score_error:
            errors.append(student.full_name)
            continue
        if score > max_score:
            errors.append(student.full_name)
            continue
        if mark and mark.status == "submitted":
            if mark.score is not None and score == Decimal(str(mark.score)):
                continue
            if remaining_submissions <= 0:
                return failure("Isku-dayadii gudbinta way dhammaadeen. La xiriir maamulka.", "danger", 409)
        score_by_student[student.id] = score
    if attendance_errors:
        db.session.rollback()
        return failure(
            "Dhibco lama gelin karo ardaydan maadaama xaadirintoodu tahay "
            "Maqan, Cudur-daar, La fasaxay ama Xaalad deg-deg ah: %s."
            % ", ".join(attendance_errors[:6]),
            "warning",
            409,
        )
    if precision_errors:
        return failure("Geli ugu badnaan laba meelood oo jajab ah: %s" % ", ".join(precision_errors[:6]))
    if errors:
        return failure("Dhibcaha ardaydan kama dhex jiraan 0 iyo %s: %s" % (max_score, ", ".join(errors[:6])))

    if not submission:
        submission = TeacherResultSubmission(assignment=assignment)
        db.session.add(submission)
        db.session.flush()
    mark_by_student = {mark.student_id: mark for mark in submission.marks}
    if not submit_now:
        for student in students:
            attendance = attendance_by_student.get(student.id)
            if attendance and attendance.get("blocks_score"):
                continue
            existing_mark = mark_by_student.get(student.id)
            if existing_mark and existing_mark.status in {"draft", "submitted"} and not (request.form.get(f"score_{student.id}") or "").strip():
                if existing_mark.status == "submitted" and remaining_submissions <= 0:
                    db.session.rollback()
                    return failure("Isku-dayadii gudbinta way dhammaadeen. La xiriir maamulka.", "danger", 409)
                previous_score = existing_mark.score
                had_previous_action = bool(existing_mark.last_action)
                action_type = _set_result_mark_action(existing_mark, previous_score, None, now)
                if action_type:
                    revision_changes.append((
                        existing_mark, previous_score, None, action_type,
                        previous_score is not None or had_previous_action,
                    ))
                existing_mark.score = None
                existing_mark.status = "draft"
                _sync_missing_mark_report(
                    assignment,
                    student.id,
                    has_score=official_scores.get(student.id) is not None,
                    now=now,
                    submission=submission,
                    mark=existing_mark,
                    report=missing_reports_by_student.get(student.id),
                )
    for student_id, score in score_by_student.items():
        mark = mark_by_student.get(student_id)
        previous_score = mark.score if mark else official_scores.get(student_id)
        had_previous_action = bool(mark and mark.last_action)
        if not mark:
            mark = TeacherResultMark(submission=submission, student_id=student_id)
            db.session.add(mark)
        action_type = _set_result_mark_action(mark, previous_score, score, now)
        if action_type:
            revision_changes.append((
                mark, previous_score, score, action_type,
                previous_score is not None or had_previous_action,
            ))
        mark.score = score
        mark.status = "submitted" if submit_now else "draft"
        _sync_missing_mark_report(
            assignment,
            student_id,
            has_score=True,
            now=now,
            submission=submission,
            mark=mark,
            report=missing_reports_by_student.get(student_id),
        )
    submit_message = None
    if submit_now:
        pending_marks = [mark for mark in submission.marks if mark.status == "submitted" and mark.score is not None]
        newly_submitted_ids = set(score_by_student)
        if not newly_submitted_ids:
            db.session.rollback()
            return failure("Wax ka beddel ama geli ugu yaraan hal dhibcood ka hor gudbinta.", "warning", 422)
        is_resubmission = submission.status in {"submitted", "reopened"}
        if is_resubmission:
            if submission.submission_count >= assignment.max_submissions:
                db.session.rollback()
                return failure("Tirada gudbinta ee laguu oggolaaday way dhammaatay.", "danger", 409)
            submission.submission_count += 1
        elif submission.submission_count == 0:
            submission.submission_count = 1
        submission.status = "submitted"
        submission.submitted_at = now
        record_teacher_result_event(
            assignment,
            "resubmitted" if is_resubmission else "submitted",
            submission=submission,
            status_from=previous_submission_status or "draft",
            status_to="submitted",
            marks_count=len(pending_marks),
            note=f"{len(pending_marks)} arday ayaa lagu gudbiyey isku-dayga {submission.submission_count}.",
        )
        submit_message = "Dhibcaha waa la gudbiyey; isku-dayga %s / %s ayaa la isticmaalay." % (
            submission.submission_count, assignment.max_submissions,
        )
    else:
        if submission.status not in {"submitted", "reopened"}:
            submission.status = "draft"
        record_teacher_result_event(
            assignment,
            "draft_saved",
            submission=submission,
            status_from=previous_submission_status,
            status_to=submission.status,
            marks_count=sum(mark.score is not None and mark.status == "draft" for mark in submission.marks),
            note="Qabyada dhibcaha waa la kaydiyey.",
        )
        submit_message = "Qabyada natiijada waa la kaydiyey."
    for mark, previous_score, next_score, action_type, is_change in revision_changes:
        record_teacher_result_mark_revision(
            mark, previous_score, next_score, action_type,
            is_change=is_change,
            entry_status="submitted" if submit_now else "draft",
            submission_attempt=(
                submission.submission_count
                if submit_now else _next_result_submission_attempt(submission)
            ),
        )
    db.session.commit()
    if wants_json:
        response = _redirect_result_entry(assignment.id, preserve_status=False)
        return jsonify(
            success=True,
            message=submit_message,
            redirect_url=response.headers.get("Location"),
        )
    flash(submit_message, "success")
    return _redirect_result_entry(assignment.id, preserve_status=False)


@teacher_portal_bp.route("/clubs")
@teacher_login_required
def clubs():
    """Show only the current club assignments and rosters of this leader."""
    teacher = get_current_teacher()
    today = date.today()
    assignments = ClubTeamLeaderAssignment.query.filter(
        ClubTeamLeaderAssignment.teacher_id == teacher.id,
        ClubTeamLeaderAssignment.start_date <= today,
        db.or_(ClubTeamLeaderAssignment.end_date.is_(None), ClubTeamLeaderAssignment.end_date > today),
    ).options(
        joinedload(ClubTeamLeaderAssignment.team),
        joinedload(ClubTeamLeaderAssignment.club),
    ).order_by(ClubTeamLeaderAssignment.start_date.desc()).all()
    team_ids = {assignment.team_id for assignment in assignments}
    memberships_by_team = defaultdict(list)
    if team_ids:
        memberships = ClubTeamMembership.query.filter(
            ClubTeamMembership.team_id.in_(team_ids),
            ClubTeamMembership.start_date <= today,
            db.or_(ClubTeamMembership.end_date.is_(None), ClubTeamMembership.end_date > today),
        ).options(
            joinedload(ClubTeamMembership.enrollment),
        ).order_by(ClubTeamMembership.team_id, ClubTeamMembership.id).all()
        for membership in memberships:
            memberships_by_team[membership.team_id].append(membership)
    teams = [
        {"assignment": assignment, "memberships": memberships_by_team[assignment.team_id]}
        for assignment in assignments
    ]
    record_teacher_visit(teacher, "My Club Teams")
    ctx = _ctx(teacher, {}, "Kooxaha Naadiga", "teacher_portal.clubs")
    ctx["teams"] = teams
    db.session.commit()
    return render_template("teacher/clubs.html", **ctx)


@teacher_portal_bp.route("/subjects")
@teacher_login_required
@teacher_permission_required("view_assigned_subjects")
def subjects():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "My Subjects")
    ctx = _ctx(teacher, filters, "My Subjects", "teacher_portal.subjects")
    ctx["cards"] = subjects_cards(teacher, filters)
    db.session.commit()
    return render_template("teacher/subjects.html", **ctx)


@teacher_portal_bp.route("/classes")
@teacher_login_required
@teacher_permission_required("view_assigned_classes")
def classes():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "My Classes")
    ctx = _ctx(teacher, filters, "My Classes", "teacher_portal.classes")
    ctx["cards"] = classes_cards(teacher, filters)
    db.session.commit()
    return render_template("teacher/classes.html", **ctx)


@teacher_portal_bp.route("/profile")
@teacher_login_required
def profile():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "My Profile")
    ctx = _ctx(teacher, filters, "My Profile", "teacher_portal.profile")
    ctx["activity"] = teacher_activity_summary(teacher)
    db.session.commit()
    return render_template("teacher/profile.html", **ctx)


@teacher_portal_bp.route("/my-students")
@teacher_login_required
@teacher_permission_required("view_students")
def my_students():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "My Students")
    ctx = _ctx(teacher, filters, "My Students", "teacher_portal.my_students")
    ctx["rows"] = students_list_data(teacher, filters)
    db.session.commit()
    return render_template("teacher/my_students.html", **ctx)


@teacher_portal_bp.route("/examinations")
@teacher_login_required
@teacher_permission_required("view_examinations")
def examinations():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Examinations")
    ctx = _ctx(teacher, filters, "Examinations", "teacher_portal.examinations")
    ctx["rows"] = examinations_list_data(teacher, filters)
    db.session.commit()
    return render_template("teacher/examinations.html", **ctx)


@teacher_portal_bp.route("/results")
@teacher_login_required
@teacher_permission_required("view_student_results")
def results():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Results")
    ctx = _ctx(teacher, filters, "Results", "teacher_portal.results")
    ctx["rows"] = results_list_data(teacher, filters)
    db.session.commit()
    return render_template("teacher/results.html", **ctx)


@teacher_portal_bp.route("/exam-analysis")
@teacher_login_required
@teacher_permission_required("future_analysis_features")
def exam_analysis():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Exam Analysis")
    ctx = _ctx(teacher, filters, "Exam Analysis", "teacher_portal.exam_analysis")
    ctx["analysis"] = exam_analysis_data(teacher, filters)
    db.session.commit()
    return render_template("teacher/exam_analysis.html", **ctx)


@teacher_portal_bp.route("/analytics")
@teacher_login_required
@teacher_permission_required("future_analysis_features")
def analytics():
    teacher = get_current_teacher()
    record_teacher_visit(teacher, "Fallanqeyn")
    # This page loads its filter choices and report payload through the two
    # analytics APIs below. Building the generic portal context here would
    # query assignments and students a second time before the page is shown.
    api = url_for("teacher_portal.analytics_api_filters").rsplit("/", 1)[0]
    db.session.commit()
    return render_template("teacher/analytics.html", api=api)


def _analytics_filter_rows(teacher):
    """Return only real teacher-assignment combinations for the HTML template."""
    assignments = (
        TeacherResultAssignment.query
        .filter(
            TeacherResultAssignment.teacher_id == teacher.id,
            TeacherResultAssignment.deleted_at.is_(None),
            TeacherResultAssignment.is_active.is_(True),
        )
        .options(
            joinedload(TeacherResultAssignment.academic_year),
            joinedload(TeacherResultAssignment.exam),
            joinedload(TeacherResultAssignment.school_class).joinedload(AcademicClass.academic_level),
            joinedload(TeacherResultAssignment.subject),
        )
        .all()
    )
    _prime_year_classes_for_assignments(assignments)
    rows = []
    seen = set()
    for assignment in assignments:
        year = assignment.academic_year
        exam = assignment.exam
        school_class = assignment.school_class
        subject = assignment.subject
        level = getattr(school_class, "academic_level", None) if school_class else None
        if not year or not exam or not school_class or not subject or not level:
            continue
        if exam.academic_year_id != year.id:
            continue
        year_class = getattr(assignment, "_analytics_year_class", None)
        shift_key = getattr(year_class, "school_shift", None) if year_class else None
        shift_label = {
            "morning": "Gelin Hore",
            "afternoon": "Gelin Dambe",
        }.get(str(shift_key or "").strip().lower(), "Gelin aan la cayimin")
        key = (year.id, exam.id, level.id, shift_label, school_class.id, subject.id)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "year": year.name,
                "exam": exam.name,
                "level": level.name,
                "shift": shift_label,
                "cls": school_class.name,
                "subject": subject.name,
            }
        )
    # Keep the initial selector deterministic.  The shift is deliberately
    # ordered before exam/class so the browser never builds a mixed-shift
    # option list from database insertion order.
    shift_order = {"Gelin Hore": 0, "Gelin Dambe": 1, "Gelin aan la cayimin": 2}
    rows.sort(
        key=lambda row: (
            shift_order.get(row["shift"], 9),
            row["exam"].casefold(),
            row["level"].casefold(),
            row["cls"].casefold(),
            row["subject"].casefold(),
        )
    )
    rows.sort(key=lambda row: row["year"], reverse=True)
    return rows


def _analytics_find(items, label, *, year_id=None):
    label = (label or "").strip()
    for item in items:
        if item.name == label and (year_id is None or getattr(item, "academic_year_id", None) == year_id):
            return item
    return None


@teacher_portal_bp.route("/api/analytics/filters")
@teacher_login_required
@teacher_permission_required("future_analysis_features")
def analytics_api_filters():
    teacher = get_current_teacher()
    return jsonify(_analytics_filter_rows(teacher))


@teacher_portal_bp.route("/api/analytics/data")
@teacher_login_required
@teacher_permission_required("future_analysis_features")
def analytics_api_data():
    teacher = get_current_teacher()
    labels = {
        "year": (request.args.get("year") or "").strip(),
        "exam": (request.args.get("exam") or "").strip(),
        "level": (request.args.get("level") or "").strip(),
        "shift": (request.args.get("shift") or "").strip(),
        "cls": (request.args.get("cls") or "").strip(),
        "subject": (request.args.get("subject") or "").strip(),
    }
    # Analytics is always a single-shift report.  The UI selects the first
    # real shift automatically, while this guard prevents a hand-crafted or
    # stale URL from silently combining morning and afternoon assignments.
    if not labels["shift"]:
        return jsonify({"empty": True, "message": "Dooro gelinka si loo kala saaro xogta imtixaanka."})
    assignment_query = (
        TeacherResultAssignment.query
        .filter(
            TeacherResultAssignment.teacher_id == teacher.id,
            TeacherResultAssignment.deleted_at.is_(None),
            TeacherResultAssignment.is_active.is_(True),
        )
    )
    # Filter before loading submissions and marks.  A teacher can have many
    # historic assignments, while the analytics screen needs only the scope
    # currently selected by its filters.
    if labels["year"]:
        assignment_query = assignment_query.filter(
            TeacherResultAssignment.academic_year.has(AcademicYear.name == labels["year"])
        )
    if labels["exam"]:
        assignment_query = assignment_query.filter(
            TeacherResultAssignment.exam.has(Exam.name == labels["exam"])
        )
    if labels["level"]:
        assignment_query = assignment_query.filter(
            TeacherResultAssignment.school_class.has(
                AcademicClass.academic_level.has(AcademicLevel.name == labels["level"])
            )
        )
    if labels["cls"] and labels["cls"] != "Dhammaan":
        assignment_query = assignment_query.filter(
            TeacherResultAssignment.school_class.has(AcademicClass.name == labels["cls"])
        )
    if labels["subject"] and labels["subject"] != "Dhammaan":
        assignment_query = assignment_query.filter(
            TeacherResultAssignment.subject.has(Subject.name == labels["subject"])
        )

    assignments = (
        assignment_query
        .options(
            joinedload(TeacherResultAssignment.academic_year),
            joinedload(TeacherResultAssignment.exam),
            joinedload(TeacherResultAssignment.school_class).joinedload(AcademicClass.academic_level),
            joinedload(TeacherResultAssignment.subject),
            selectinload(TeacherResultAssignment.submissions).selectinload(
                TeacherResultSubmission.marks
            ),
        )
        .all()
    )
    _prime_year_classes_for_assignments(assignments)
    matching = []
    for item in assignments:
        year = item.academic_year
        exam = item.exam
        school_class = item.school_class
        level = getattr(school_class, "academic_level", None) if school_class else None
        year_class = getattr(item, "_analytics_year_class", None)
        shift_label = {"morning": "Gelin Hore", "afternoon": "Gelin Dambe"}.get(
            str(getattr(year_class, "school_shift", None) or "").strip().lower(),
            "Gelin aan la cayimin",
        )
        if (
            not year or not exam or not school_class or not level
            or exam.academic_year_id != year.id
            or year.name != labels["year"]
            or exam.name != labels["exam"]
            or level.name != labels["level"]
            or (labels["shift"] and labels["shift"] != shift_label)
            or (labels["cls"] and labels["cls"] != "Dhammaan" and school_class.name != labels["cls"])
            or (labels["subject"] and labels["subject"] != "Dhammaan" and item.subject.name != labels["subject"])
        ):
            continue
        matching.append(item)

    if not matching:
        return jsonify({"empty": True})
    year = matching[0].academic_year
    exam = matching[0].exam
    level = matching[0].school_class.academic_level
    selected_class_ids = {item.class_id for item in matching}
    selected_subject_ids = {item.subject_id for item in matching}
    filters = {
        "academic_year_id": year.id,
        "exam_id": exam.id,
        "academic_level_id": level.id,
        "class_id": next(iter(selected_class_ids)) if labels["cls"] and labels["cls"] != "Dhammaan" else None,
        "subject_id": next(iter(selected_subject_ids)) if labels["subject"] and labels["subject"] != "Dhammaan" else None,
        "shift": labels["shift"],
    }
    request_cache = getattr(g, "_teacher_result_assignments_cache", None)
    if request_cache is None:
        request_cache = {}
        g._teacher_result_assignments_cache = request_cache
    request_cache[(teacher.id, _filter_cache_key(filters))] = matching
    mode = (request.args.get("mode") or "preview").strip().lower()
    if mode not in {"preview", "official"}:
        mode = "preview"
    return jsonify(fallanqeyn_data(teacher, filters, analytics_mode=mode))


@teacher_portal_bp.route("/subject-analysis")
@teacher_login_required
@teacher_permission_required("future_analysis_features")
def subject_analysis():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Subject Analysis")
    ctx = _ctx(teacher, filters, "Subject Analysis", "teacher_portal.subject_analysis")
    ctx["analysis"] = subject_analysis_data(teacher, filters)
    db.session.commit()
    return render_template("teacher/subject_analysis.html", **ctx)


@teacher_portal_bp.route("/students")
@teacher_login_required
@teacher_permission_required("view_student_profiles")
def student_analysis():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Student Analysis")
    ctx = _ctx(teacher, filters, "Student Analysis", "teacher_portal.student_analysis")
    if filters.get("student_id"):
        ctx["analysis"] = student_analysis_data(teacher, filters["student_id"], filters)
        if ctx["analysis"] is None:
            abort(403)
    else:
        ctx["analysis"] = None
    db.session.commit()
    return render_template("teacher/student_analysis.html", **ctx)


@teacher_portal_bp.route("/trends")
@teacher_login_required
@teacher_permission_required("future_analysis_features")
def trends():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Performance Trends")
    ctx = _ctx(teacher, filters, "Performance Trends", "teacher_portal.trends")
    ctx["trends"] = performance_trends_data(teacher, filters)
    db.session.commit()
    return render_template("teacher/trends.html", **ctx)


@teacher_portal_bp.route("/grades")
@teacher_login_required
@teacher_permission_required("future_analysis_features")
def grades():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Grade Distribution")
    ctx = _ctx(teacher, filters, "Grade Distribution", "teacher_portal.grades")
    ctx["distribution"] = grade_distribution_data(teacher, filters)
    db.session.commit()
    return render_template("teacher/grades.html", **ctx)


@teacher_portal_bp.route("/pass-fail")
@teacher_login_required
@teacher_permission_required("future_analysis_features")
def pass_fail():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Pass / Fail Analysis")
    ctx = _ctx(teacher, filters, "Pass / Fail Analysis", "teacher_portal.pass_fail")
    ctx["analysis"] = pass_fail_analysis_data(teacher, filters)
    db.session.commit()
    return render_template("teacher/pass_fail.html", **ctx)


@teacher_portal_bp.route("/top-performers")
@teacher_login_required
@teacher_permission_required("future_analysis_features")
def top_performers():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Top Performers")
    ctx = _ctx(teacher, filters, "Top Performers", "teacher_portal.top_performers")
    ctx["data"] = top_performers_data(teacher, filters)
    db.session.commit()
    return render_template("teacher/top_performers.html", **ctx)


@teacher_portal_bp.route("/weak-students")
@teacher_login_required
@teacher_permission_required("future_analysis_features")
def weak_students():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Weak Students")
    ctx = _ctx(teacher, filters, "Weak Students", "teacher_portal.weak_students")
    ctx["data"] = weak_students_data(teacher, filters)
    db.session.commit()
    return render_template("teacher/weak_students.html", **ctx)


@teacher_portal_bp.route("/comparison")
@teacher_login_required
@teacher_permission_required("future_analysis_features")
def comparison():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Comparison")
    ctx = _ctx(teacher, filters, "Comparison", "teacher_portal.comparison")
    ctx["comparison"] = comparison_data(teacher, filters)
    db.session.commit()
    return render_template("teacher/comparison.html", **ctx)


@teacher_portal_bp.route("/reports")
@teacher_login_required
@teacher_permission_required("generate_reports")
def reports():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "Reports")
    ctx = _ctx(teacher, filters, "Reports", "teacher_portal.reports")
    ctx["report"] = report_summary(teacher, filters)
    db.session.commit()
    return render_template("teacher/reports.html", **ctx)


@teacher_portal_bp.route("/ai-insights")
@teacher_login_required
@teacher_permission_required("future_ai_features")
def ai_insights():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    record_teacher_visit(teacher, "AI Insights")
    ctx = _ctx(teacher, filters, "AI Insights", "teacher_portal.ai_insights")
    ctx["insights"] = generate_ai_insights(teacher, filters)
    db.session.commit()
    return render_template("teacher/ai_insights.html", **ctx)


@teacher_portal_bp.route("/settings", methods=["GET", "POST"])
@teacher_login_required
def settings():
    from .models import Setting

    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    settings_data = get_teacher_settings()
    if request.method == "POST":
        theme = request.form.get("teacher_theme", "light")
        if theme in ("light", "dark"):
            row = db.session.get(Setting, "teacher_theme")
            if not row:
                row = Setting(key="teacher_theme", value=theme)
                db.session.add(row)
            else:
                row.value = theme
            log_teacher_activity(teacher, "Settings", f"Updated theme to {theme}")
            db.session.commit()
            flash("Settings saved.", "success")
            return redirect(url_for("teacher_portal.settings"))
    ctx = _ctx(teacher, filters, "Settings", "teacher_portal.settings")
    ctx["settings_data"] = settings_data
    return render_template("teacher/settings.html", **ctx)


@teacher_portal_bp.route("/api/filter-options")
@teacher_login_required
def api_filter_options():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    options = filter_options(teacher, filters)
    return jsonify(
        {
            "academic_years": [{"id": year.id, "name": year.name} for year in options["academic_years"]],
            "exams": [{"id": exam.id, "name": exam.name} for exam in options["exams"]],
            "subjects": [{"id": subject.id, "name": subject.name} for subject in options["subjects"]],
            "classes": [{"id": school_class.id, "name": school_class.name} for school_class in options["classes"]],
            "sections": options["sections"],
            "students": [{"id": student.id, "name": student.full_name, "code": student.student_code} for student in options["students"]],
        }
    )


@teacher_portal_bp.route("/reports/export/excel")
@teacher_login_required
@teacher_permission_required("export_excel")
def export_excel():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    report = report_summary(teacher, filters)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Teacher Summary"
    sheet.append(["Teacher Analysis Report", teacher.full_name, datetime.utcnow().strftime("%Y-%m-%d %H:%M")])
    sheet.append([])
    sheet.append(["Metric", "Value"])
    for key, value in report["dashboard"].items():
        if key not in ("trends", "chart_labels", "chart_values"):
            sheet.append([key.replace("_", " ").title(), value])
    sheet.append([])
    sheet.append(["Subject", "Average", "Pass Rate"])
    for card in report["subjects"]:
        sheet.append([card["subject"].name, card["average"], card["pass_rate"]])
    log_teacher_activity(teacher, "Download", "Exported Excel report")
    db.session.commit()
    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    response = make_response(output.read())
    response.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    response.headers["Content-Disposition"] = f'attachment; filename=teacher-report-{teacher.teacher_code}.xlsx'
    return response


@teacher_portal_bp.route("/reports/export/pdf")
@teacher_login_required
@teacher_permission_required("export_pdf")
def export_pdf():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    report = report_summary(teacher, filters)
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=36, leftMargin=36, topMargin=36, bottomMargin=24)
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("Title", parent=styles["Heading1"], textColor=colors.HexColor("#002060"))
    story = [
        Paragraph("Teacher Analysis Report", title_style),
        Paragraph(f"{teacher.full_name} ({teacher.teacher_code})", styles["Normal"]),
        Spacer(1, 0.2 * inch),
    ]
    rows = [["Metric", "Value"]]
    for key, value in report["dashboard"].items():
        if key not in ("trends", "chart_labels", "chart_values"):
            rows.append([key.replace("_", " ").title(), str(value)])
    table = Table(rows, colWidths=[3 * inch, 2 * inch])
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#002060")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ]
        )
    )
    story.append(table)
    story.append(Spacer(1, 0.2 * inch))
    story.append(Paragraph("AI Insights", styles["Heading2"]))
    for insight in report["insights"]:
        story.append(Paragraph(f"• {insight}", styles["Normal"]))
    doc.build(story)
    log_teacher_activity(teacher, "Report Generated", "Exported PDF report")
    db.session.commit()
    buffer.seek(0)
    response = make_response(buffer.read())
    response.headers["Content-Type"] = "application/pdf"
    response.headers["Content-Disposition"] = f'attachment; filename=teacher-report-{teacher.teacher_code}.pdf'
    return response


@teacher_portal_bp.route("/reports/print")
@teacher_login_required
@teacher_permission_required("print_reports")
def print_report():
    teacher = get_current_teacher()
    filters = validate_filter_ids(teacher, parse_teacher_filters(request.args))
    ctx = _ctx(teacher, filters, "Printable Report", "teacher_portal.reports")
    ctx["report"] = report_summary(teacher, filters)
    ctx["generated_at"] = datetime.utcnow()
    return render_template("teacher/print_report.html", **ctx)
