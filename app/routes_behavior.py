"""Dedicated Phase 2B Behavior administration routes."""

import json
import re
from copy import deepcopy
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from secrets import token_urlsafe
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from xml.etree import ElementTree

import html5lib
from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, literal, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import joinedload, selectinload

from . import db
from .academic_hierarchy import year_levels, year_subjects
from .audit import audit
from .behavior_service import (
    BEHAVIOR_RESPONSE_TYPES,
    BehaviorValidationError,
    CANONICAL_ATTENDANCE_STATUS_KEYS,
    SESSION_DAILY_POSITIVE_ATTENDANCE_KEYS,
    allocation_total,
    allocation_by_shift,
    configuration_allocation_is_complete,
    attendance_points_projection,
    behavior_summary,
    calculate_session_score,
    capture_attendance_session_policy,
    canonical_response_type,
    configuration_level_ids,
    configuration_for_scope,
    decimal_value,
    edit_event,
    ensure_configuration_editable,
    ensure_session_editable,
    find_event_by_idempotency_key,
    normalize_idempotency_key,
    record_event,
    restore_event,
    scoring_ledger_projection,
    session_applies_to_enrollment,
    session_has_date_window,
    session_allocation_projection,
    storage_response_type,
    validate_session_allocation_limit,
    validate_configuration_levels,
    validate_behavior_configuration,
    validate_enrollment_scope,
    validate_behavior_scope,
    validate_session_scope,
    validate_session_date,
    void_event,
    void_attendance_record,
    restore_attendance_record,
    delete_attendance_record,
)
from .behavior_grading import (
    BehaviorGradeValidationError,
    behavior_grade_for_score,
    behavior_grade_readiness,
    behavior_grade_scales,
    validate_behavior_grade_overlap,
    validate_behavior_grade_values,
)
from .behavior_reporting import build_behavior_report_categories, get_behavior_report_data
from .behavior_attendance import (
    ATTENDANCE_SHIFTS,
    attendance_allocation_reached,
    attendance_days,
    attendance_weekday_label,
    auto_attendance_note,
    attendance_status_label,
    ensure_status_level_points,
    attendance_statuses,
    attendance_status_points,
    validate_attendance_ledger_capacity,
    enrollments_for_class,
    ensure_attendance_defaults,
    ensure_shift_attendance_days,
    generate_daily_roster,
    mark_attendance,
    update_shift_attendance_active_days as apply_shift_attendance_active_days,
)
from .models import (
    AcademicYear,
    AcademicYearClass,
    AcademicYearLevel,
    AcademicYearLevelShiftAttendanceDay,
    AcademicYearLevelAttendanceDay,
    AcademicYearSubject,
    BehaviorAction,
    BehaviorActionChoice,
    BehaviorCategory,
    BehaviorConfiguration,
    BehaviorConfigurationLevel,
    BehaviorEvent,
    BehaviorAttendanceRecord,
    BehaviorAttendanceDeletion,
    BehaviorAttendanceClosure,
    BehaviorAttendanceStatus,
    BehaviorAttendanceStatusLevel,
    BehaviorAttendanceStatusShiftLevel,
    BehaviorGradeScale,
    BehaviorSession,
    BehaviorSessionRevision,
    BehaviorSubCategory,
    Exam,
    ExamType,
    Student,
    StudentEnrollment,
)
from .permissions import enforce_endpoint_permission
from .pdf_rendering import html_report_to_pdf
from .services import get_settings


behavior_bp = Blueprint("behavior", __name__)
SCHOOL_TIMEZONE = ZoneInfo("Africa/Mogadishu")
SCHOOL_CLOSURE_STATUS_KEY = "school_closure"
SCHOOL_CLOSURE_STATUS_LABEL = "Maalin Dugsi Xiran"


def _closure_target_enrollments(configuration, session, scope_type, *, school_shift=None, level_id=None, class_id=None):
    """Resolve a closure scope strictly inside its year/config/session."""
    allowed_levels = configuration_level_ids(configuration)
    if scope_type not in {"all", "shift", "level", "class"}:
        raise BehaviorValidationError("Dooro baaxadda fasaxa saxda ah.")
    if scope_type == "shift":
        if school_shift not in {"morning", "afternoon"}:
            raise BehaviorValidationError("Dooro gelinka fasaxu khuseeyo.")
        session_shift = (session.applicable_shift or "all").strip().lower()
        if session_shift not in {"all", school_shift}:
            raise BehaviorValidationError("Gelinka fasaxu doortay kuma jiro fadhigan Behavior-ka.")
    if scope_type == "level" and (not level_id or int(level_id) not in allowed_levels):
        raise BehaviorValidationError("Heerka la doortay kuma jiro Behavior configuration-kan.")
    if scope_type == "class":
        cls = db.session.get(AcademicYearClass, _int(class_id)) if class_id else None
        if not cls or cls.academic_year_level_id not in allowed_levels:
            raise BehaviorValidationError("Fasalka la doortay kuma jiro Behavior configuration-kan.")
        if cls.academic_year_level.academic_year_id != configuration.academic_year_id:
            raise BehaviorValidationError("Fasalku kuma jiro sannad-dugsiyeedka la doortay.")
        level_id = cls.academic_year_level_id

    enrollments = enrollments_for_class(
        configuration,
        _int(class_id) if scope_type == "class" else None,
        _int(level_id) if scope_type == "level" else None,
    )
    result = []
    for enrollment in enrollments:
        if not session_applies_to_enrollment(session, enrollment):
            continue
        if scope_type == "shift" and enrollment.academic_year_class.school_shift != school_shift:
            continue
        result.append(enrollment)
    return result


def _closure_scope_label(closure):
    if closure.scope_type == "class":
        return closure.school_class.name if closure.school_class else f"Fasal #{closure.academic_year_class_id or '-'}"
    if closure.scope_type == "level":
        return closure.level.name if closure.level else f"Heer #{closure.academic_year_level_id or '-'}"
    if closure.scope_type == "shift":
        return {"morning": "Gelin hore", "afternoon": "Gelin dambe"}.get(
            closure.school_shift, closure.school_shift or "Gelin aan la cayimin"
        )
    return "Dhammaan fasallada"


def _existing_closure_coverage(configuration, session, closures, target_enrollments):
    """Map students to one existing closure, allowing disjoint class closures."""
    target_ids = {enrollment.id for enrollment in target_enrollments}
    owners = {}
    conflicts = []
    for closure in closures:
        try:
            scoped_enrollments = _closure_target_enrollments(
                configuration,
                session,
                closure.scope_type,
                school_shift=closure.school_shift if closure.scope_type == "shift" else None,
                level_id=closure.academic_year_level_id if closure.scope_type == "level" else None,
                class_id=closure.academic_year_class_id if closure.scope_type == "class" else None,
            )
        except BehaviorValidationError as exc:
            conflicts.append({"closure": closure, "reason": str(exc)})
            continue
        covered_ids = {enrollment.id for enrollment in scoped_enrollments} & target_ids
        if not covered_ids:
            conflicts.append({
                "closure": closure,
                "reason": "Baaxadda fasaxani ma daboolayso arday ka tirsan xilligan.",
            })
            continue
        overlaps = covered_ids & owners.keys()
        if overlaps:
            prior_ids = sorted({owners[enrollment_id].id for enrollment_id in overlaps})
            conflicts.append({
                "closure": closure,
                "reason": "Baaxaddiisu waxay ku dul dhacaysaa fasax(yada) "
                + ", ".join(f"#{closure_id}" for closure_id in prior_ids)
                + " ee daboolaya isla ardayda.",
            })
            continue
        for enrollment_id in covered_ids:
            owners[enrollment_id] = closure
    return owners, conflicts


def _closure_redirect(closure, *, config=None, session=None, level_id=None, class_id=None):
    return redirect(url_for(
        "behavior.attendance",
        year_id=closure.academic_year_id if closure else (config.academic_year_id if config else None),
        config_id=closure.behavior_configuration_id if closure else (config.id if config else None),
        session_id=closure.behavior_session_id if closure else (session.id if session else None),
        level_id=level_id or (closure.academic_year_level_id if closure else None),
        class_id=class_id or (closure.academic_year_class_id if closure else None),
        attendance_date=closure.attendance_date.isoformat() if closure else None,
        attendance_view="closures",
    ))


def _academic_year_bounds(name):
    """Return the represented start/end years for common school-year labels."""
    label = str(name or "")
    four_digit_years = [int(value) for value in re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", label)]
    if len(four_digit_years) >= 2:
        return min(four_digit_years), max(four_digit_years)
    if four_digit_years:
        start = four_digit_years[0]
        suffix = re.search(r"(?:19|20)\d{2}\s*[-/]\s*(\d{2})(?!\d)", label)
        if suffix:
            end = (start // 100) * 100 + int(suffix.group(1))
            if end < start:
                end += 100
            return start, end
        return start, start
    return None


@behavior_bp.before_request
@login_required
def require_login():
    enforce_endpoint_permission()


def _int(value, default=None):
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_time(value):
    if value in (None, ""):
        return None
    try:
        return datetime.strptime(str(value).strip(), "%H:%M").time()
    except (TypeError, ValueError):
        raise ValueError("Arrival time must use HH:MM format")


def _late_by_minutes(arrival_time, school_start_time):
    if not arrival_time or not school_start_time:
        return None
    start = school_start_time
    if isinstance(start, datetime):
        start = start.time()
    elif not hasattr(start, "hour"):
        start = _parse_time(start)
    return max(0, (arrival_time.hour * 60 + arrival_time.minute) - (start.hour * 60 + start.minute))


def _wants_json_response():
    """Identify the lightweight autosave requests used by Behavior settings."""
    return (
        request.is_json
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    )


def _behavior_exam_options(year_id, configuration=None):
    """Return every active, year-scoped Exam Type from both registries.

    The Results Hub ``Exam`` table is the current source used for new records,
    while ``ExamType`` is retained for older Behavior sessions.  The previous
    implementation hid unreferenced legacy rows whenever *any* canonical Exam
    existed in the year, which made valid Exam Types disappear from Setup and
    Sessions.  Prefer canonical rows when the two compatibility registries
    contain the same name, but keep a legacy row visible when it is already
    referenced by a Behavior session.
    """
    if not year_id:
        return []
    canonical = (
        Exam.query
        .filter_by(academic_year_id=year_id, is_active=True)
        .order_by(Exam.sort_order, Exam.name, Exam.id)
        .all()
    )
    options = [
        {
            "id": item.id,
            "name": item.name,
            "sort_order": item.sort_order,
            "source": "exam",
            "value": f"exam:{item.id}",
            "is_final_evaluation": bool(item.is_final_evaluation),
        }
        for item in canonical
    ]
    canonical_names = {item.name.strip().casefold() for item in canonical}
    referenced_ids = {
        item.exam_type_id
        for item in (configuration.sessions if configuration else [])
        if item.exam_type_id is not None
    }
    legacy_rows = (
        ExamType.query
        .filter_by(academic_year_id=year_id, is_active=True)
        .order_by(ExamType.sort_order, ExamType.name, ExamType.id)
        .all()
    )
    options.extend(
        {
            "id": item.id,
            "name": item.name,
            "sort_order": item.sort_order,
            "source": "legacy",
            "value": f"legacy:{item.id}",
            "is_final_evaluation": False,
        }
        for item in legacy_rows
        if item.id in referenced_ids or item.name.strip().casefold() not in canonical_names
    )
    options.sort(key=lambda item: (item["sort_order"], item["name"].casefold(), item["source"], item["id"]))
    return options


def _session_exam_value(session):
    if session.exam_id is not None:
        return f"exam:{session.exam_id}"
    if session.exam_type_id is not None:
        return f"legacy:{session.exam_type_id}"
    return ""


def _resolve_behavior_exam(value, legacy_id=None):
    """Resolve a submitted exam reference without mixing registry IDs."""
    reference = (value or "").strip()
    if reference:
        try:
            source, raw_id = reference.split(":", 1)
            item_id = int(raw_id)
        except (TypeError, ValueError):
            source, item_id = "", None
        if source == "exam" and item_id:
            return source, db.session.get(Exam, item_id)
        if source == "legacy" and item_id:
            return source, db.session.get(ExamType, item_id)
    item_id = _int(legacy_id)
    return ("legacy", db.session.get(ExamType, item_id)) if item_id else ("", None)


def _selected_year(year_id=None):
    if year_id not in (None, ""):
        requested_id = _int(year_id)
        return db.session.get(AcademicYear, requested_id) if requested_id else None
    return AcademicYear.query.order_by(
        AcademicYear.is_current.desc(),
        AcademicYear.name.desc(),
        AcademicYear.id.desc(),
    ).first()


def _config_choices(selected_year_id=None, selected_config_id=None):
    years = AcademicYear.query.order_by(AcademicYear.name.desc(), AcademicYear.id.desc()).all()
    has_year_selection = selected_year_id not in (None, "")
    selected_config = (
        _behavior_configuration(_int(selected_config_id))
        if selected_config_id not in (None, "") else None
    )
    selected_year = _selected_year(selected_year_id)
    if selected_config and not has_year_selection:
        selected_year = selected_config.academic_year
    selected_year_id = selected_year.id if selected_year else None
    configurations = (
        BehaviorConfiguration.query
        .filter_by(academic_year_id=selected_year_id)
        .options(
            selectinload(BehaviorConfiguration.academic_year_levels).joinedload(
                BehaviorConfigurationLevel.academic_year_level
            )
        )
        .order_by(BehaviorConfiguration.id.desc())
        .all()
        if selected_year_id else []
    )
    if selected_config and selected_config.academic_year_id != selected_year_id:
        selected_config = None
    return years, selected_year, configurations, selected_config


def _selected_config(selected_config_id=None, year_id=None):
    has_config_selection = selected_config_id not in (None, "")
    requested_year_id = _int(year_id)
    selected_year = _selected_year(year_id)
    if has_config_selection:
        config = _behavior_configuration(_int(selected_config_id))
        if not config:
            return None
        if requested_year_id is not None and config.academic_year_id != requested_year_id:
            return None
        return validate_behavior_configuration(config)
    if not selected_year:
        return None
    return BehaviorConfiguration.query.filter_by(
        academic_year_id=selected_year.id
    ).order_by(BehaviorConfiguration.id).first()


def _behavior_configuration(config_id):
    """Load a Behavior configuration and its page-facing graph efficiently."""
    if not config_id:
        return None
    return db.session.get(
        BehaviorConfiguration,
        config_id,
        options=[
            joinedload(BehaviorConfiguration.academic_year),
            joinedload(BehaviorConfiguration.academic_year_level),
            selectinload(BehaviorConfiguration.academic_year_levels).joinedload(
                BehaviorConfigurationLevel.academic_year_level
            ),
            joinedload(BehaviorConfiguration.behavior_subject),
            selectinload(BehaviorConfiguration.sessions).joinedload(BehaviorSession.exam),
            selectinload(BehaviorConfiguration.sessions).joinedload(BehaviorSession.exam_type),
            selectinload(BehaviorConfiguration.categories)
            .selectinload(BehaviorCategory.actions)
            .selectinload(BehaviorAction.choices),
            selectinload(BehaviorConfiguration.categories)
            .selectinload(BehaviorCategory.subcategories)
            .selectinload(BehaviorSubCategory.actions),
            selectinload(BehaviorConfiguration.grade_scales),
            selectinload(BehaviorConfiguration.attendance_statuses),
            selectinload(BehaviorConfiguration.attendance_days),
        ],
    )


def _scope_payload(year_id, level_id=None):
    year = _selected_year(year_id)
    if not year:
        return {"success": True, "levels": [], "subjects": [], "exams": []}
    levels = year_levels(year.id)
    selected_level_id = _int(level_id)
    selected_level = _valid_level(year.id, selected_level_id) if selected_level_id else None
    subjects = (
        year_subjects(year.id, selected_level.id, subject_kind="behavior")
        if selected_level else []
    )
    exams = _behavior_exam_options(year.id)
    return {
        "success": True,
        "levels": [{"id": item.id, "name": item.name} for item in levels],
        "subjects": [
            {
                "id": item.id,
                "name": item.name,
                "academic_year_level_id": item.academic_year_level_id,
            }
            for item in subjects
        ],
        "exams": exams,
    }


def _valid_level(year_id, level_id):
    level = db.session.get(AcademicYearLevel, _int(level_id)) if level_id else None
    return level if level and level.academic_year_id == year_id else None


def _valid_class(level_id, class_id):
    item = db.session.get(AcademicYearClass, _int(class_id)) if class_id else None
    return item if item and item.academic_year_level_id == level_id and item.is_active else None


def _behavior_context(
    year_id=None,
    level_id=None,
    config_id=None,
    class_id=None,
    session_id=None,
    auto_select_config=True,
    latest_active_session=False,
):
    """Build one year-aware context shared by all Behavior admin screens."""
    years = AcademicYear.query.order_by(AcademicYear.name.desc(), AcademicYear.id.desc()).all()
    has_year_selection = year_id not in (None, "")
    has_level_selection = level_id not in (None, "")
    has_config_selection = config_id not in (None, "")
    has_class_selection = class_id not in (None, "")
    has_session_selection = session_id not in (None, "")
    requested_year_id = _int(year_id)
    requested_level_id = _int(level_id)
    requested_config = (
        _behavior_configuration(_int(config_id))
        if has_config_selection else None
    )
    invalid_scope = has_config_selection and requested_config is None
    selected_year = _selected_year(year_id) if has_year_selection else None
    if has_year_selection and selected_year is None:
        invalid_scope = True
    if selected_year is None and not has_year_selection:
        selected_year = requested_config.academic_year if requested_config else _selected_year()
    if requested_config and selected_year and requested_config.academic_year_id != selected_year.id:
        invalid_scope = True
    levels = year_levels(selected_year.id) if selected_year else []
    if requested_config and not invalid_scope:
        configured_ids = configuration_level_ids(requested_config)
        selected_level = _valid_level(selected_year.id, requested_level_id) if has_level_selection else next(
            (
                item.academic_year_level
                for item in requested_config.academic_year_levels
                if item.academic_year_level_id in configured_ids
            ),
            requested_config.academic_year_level,
        )
        if has_level_selection and requested_level_id not in configuration_level_ids(requested_config):
            invalid_scope = True
    elif has_level_selection:
        selected_level = _valid_level(selected_year.id, requested_level_id) if selected_year else None
        if selected_level is None:
            invalid_scope = True
    else:
        selected_level = None
    if selected_level is None and not has_level_selection and not has_config_selection and levels:
        selected_level = levels[0]
    configurations = []
    if selected_year:
        query = BehaviorConfiguration.query.filter_by(academic_year_id=selected_year.id)
        configurations = query.options(
            selectinload(BehaviorConfiguration.academic_year_levels)
        ).order_by(BehaviorConfiguration.id.desc()).all()
        if selected_level:
            configurations = [
                item for item in configurations
                if selected_level.id in configuration_level_ids(item)
            ]
    selected_config = requested_config if not invalid_scope else None
    if selected_config and (
        not selected_year
        or selected_config.academic_year_id != selected_year.id
        or (selected_level and selected_level.id not in configuration_level_ids(selected_config))
    ):
        invalid_scope = True
        selected_config = None
    if selected_config is None and auto_select_config and configurations and not has_config_selection and not invalid_scope:
        selected_config = _behavior_configuration(configurations[0].id)
        # Keep an explicitly requested level.  The selected configuration may
        # serve several levels, so replacing a valid Secondary/third-level
        # selection with the legacy anchor level silently changed the page
        # scope back to Primary.
        if not has_level_selection:
            selected_level = next(
                (
                    item.academic_year_level
                    for item in selected_config.academic_year_levels
                    if item.academic_year_level_id in configuration_level_ids(selected_config)
                ),
                selected_config.academic_year_level,
            )
    classes = (
        AcademicYearClass.query
        .filter_by(academic_year_level_id=selected_level.id, is_active=True)
        .order_by(AcademicYearClass.sort_order, AcademicYearClass.name, AcademicYearClass.id)
        .all()
        if selected_level else []
    )
    selected_class = _valid_class(selected_level.id, _int(class_id)) if selected_level and has_class_selection else None
    if has_class_selection and selected_class is None:
        invalid_scope = True
    sessions = list(selected_config.sessions) if selected_config else []
    if selected_class:
        sessions = [
            item for item in sessions
            if (getattr(item, "applicable_shift", "all") or "all") == "all"
            or getattr(item, "applicable_shift", "all") == selected_class.school_shift
        ]
    if latest_active_session:
        sessions.sort(
            key=lambda item: (
                bool(item.is_active),
                item.created_at or datetime.min,
                item.id,
            ),
            reverse=True,
        )
    selected_session = (
        next((item for item in sessions if item.id == _int(session_id)), None)
        if has_session_selection else None
    )
    if has_session_selection and selected_session is None:
        invalid_scope = True
    if selected_session is None and not has_session_selection and sessions:
        if latest_active_session:
            active_sessions = [item for item in sessions if item.is_active]
            selected_session = max(
                active_sessions,
                key=lambda item: (item.created_at or datetime.min, item.id),
                default=None,
            )
        else:
            selected_session = sessions[0]
    return {
        "years": years,
        "selected_year": selected_year,
        "levels": levels,
        "selected_level": selected_level,
        "classes": classes,
        "selected_class": selected_class,
        "configurations": configurations,
        "config": selected_config,
        "sessions": sessions,
        "selected_session": selected_session,
        "scope_invalid": invalid_scope,
    }


def _behavior_enrollments(config, class_id=None, academic_year_level_id=None, session=None):
    if not config:
        return []
    level_ids = configuration_level_ids(config)
    requested_level_id = _int(academic_year_level_id)
    if requested_level_id in level_ids:
        level_ids = {requested_level_id}
    query = (
        StudentEnrollment.query
        .options(
            joinedload(StudentEnrollment.student),
            joinedload(StudentEnrollment.academic_year_level),
            joinedload(StudentEnrollment.academic_year_class),
            joinedload(StudentEnrollment.academic_section),
        )
        .join(Student, Student.id == StudentEnrollment.student_id)
        .join(AcademicYearClass, AcademicYearClass.id == StudentEnrollment.academic_year_class_id)
        .filter(
            StudentEnrollment.academic_year_id == config.academic_year_id,
            StudentEnrollment.academic_year_level_id.in_(level_ids),
            AcademicYearClass.academic_year_level_id.in_(level_ids),
            AcademicYearClass.is_active.is_(True),
            StudentEnrollment.status.notin_(("withdrawn", "archived")),
        )
    )
    if class_id:
        query = query.filter(StudentEnrollment.academic_year_class_id == _int(class_id))
    enrollments = query.order_by(Student.full_name, Student.student_code, StudentEnrollment.id).all()
    if session:
        enrollments = [item for item in enrollments if session_applies_to_enrollment(session, item)]
    return enrollments


def _behavior_event_choice_signature(event):
    """Return the immutable response-option ids stored on a behavior event."""
    if event.behavior_action_choice_id:
        return (int(event.behavior_action_choice_id),)
    try:
        snapshot = json.loads(event.response_snapshot or "{}")
    except (TypeError, ValueError):
        return ()
    option_ids = []
    for option in snapshot.get("selected_options") or []:
        option_id = _int(option.get("id")) if isinstance(option, dict) else _int(option)
        if option_id and option_id not in option_ids:
            option_ids.append(option_id)
    return tuple(sorted(option_ids))


def _submitted_choice_signature(entry, action):
    """Validate and normalize response-option ids from a duplicate-check entry."""
    raw_choice_ids = entry.get("choice_ids")
    if not isinstance(raw_choice_ids, list):
        raw_choice_ids = []
    choice_id = _int(entry.get("choice_id"))
    if choice_id and choice_id not in raw_choice_ids:
        raw_choice_ids = [*raw_choice_ids, choice_id]
    choice_ids = []
    for raw_choice_id in raw_choice_ids:
        parsed_choice_id = _int(raw_choice_id)
        if parsed_choice_id and parsed_choice_id not in choice_ids:
            choice_ids.append(parsed_choice_id)
    if not choice_ids:
        return None
    valid_ids = {
        item.id
        for item in BehaviorActionChoice.query.filter(
            BehaviorActionChoice.id.in_(choice_ids),
            BehaviorActionChoice.behavior_action_id == action.id,
            BehaviorActionChoice.is_active.is_(True),
        ).all()
    }
    if valid_ids != set(choice_ids):
        raise BehaviorValidationError("Jawaabta ficilka la doortay sax ma aha.")
    return tuple(sorted(choice_ids))


def _bulk_event_duplicates(
    config,
    session,
    category,
    action,
    occurred_at,
    enrollment_ids=None,
    choice_signature=None,
):
    """Find active same-leaf events already entered for the same school date.

    ``choice_signature`` is used for actions that have response options.  The
    same option remains a duplicate for the same student/date, while another
    option under the same action is a separate valid event.
    """
    if not all((config, session, category, action, occurred_at)):
        return set()
    day_start = datetime.combine(occurred_at.date(), datetime.min.time())
    query = BehaviorEvent.query.filter(
        BehaviorEvent.behavior_configuration_id == config.id,
        BehaviorEvent.behavior_session_id == session.id,
        BehaviorEvent.behavior_category_id == category.id,
        BehaviorEvent.behavior_action_id == action.id,
        BehaviorEvent.status == "active",
        BehaviorEvent.occurred_at >= day_start,
        BehaviorEvent.occurred_at < day_start + timedelta(days=1),
    )
    if enrollment_ids is not None:
        ids = list(enrollment_ids)
        if not ids:
            return set()
        query = query.filter(BehaviorEvent.student_enrollment_id.in_(ids))
    if choice_signature is None:
        return {
            row[0]
            for row in query.with_entities(BehaviorEvent.student_enrollment_id).all()
        }

    duplicate_ids = set()
    for event in query.all():
        existing_signature = _behavior_event_choice_signature(event)
        # Legacy events without a response snapshot still represent the whole
        # action and must not be bypassed by a newly introduced option field.
        if not existing_signature or existing_signature == choice_signature:
            duplicate_ids.add(event.student_enrollment_id)
    return duplicate_ids


def _within_behavior_session_period(query, session):
    if session.period_start_date:
        query = query.filter(
            BehaviorEvent.occurred_at >= datetime.combine(
                session.period_start_date,
                datetime.min.time(),
            )
        )
    if session.period_end_date:
        query = query.filter(
            BehaviorEvent.occurred_at < datetime.combine(
                session.period_end_date + timedelta(days=1),
                datetime.min.time(),
            )
        )
    return query


def _bulk_category_recorded_students(config, session, category, enrollment_ids=None):
    """Find students with an active event in this category and scoring period."""
    if not all((config, session, category)):
        return set()
    query = BehaviorEvent.query.filter(
        BehaviorEvent.behavior_configuration_id == config.id,
        BehaviorEvent.behavior_session_id == session.id,
        BehaviorEvent.behavior_category_id == category.id,
        BehaviorEvent.status == "active",
    )
    query = _within_behavior_session_period(query, session)
    if enrollment_ids is not None:
        ids = list(enrollment_ids)
        if not ids:
            return set()
        query = query.filter(BehaviorEvent.student_enrollment_id.in_(ids))
    return {
        row[0]
        for row in query.with_entities(BehaviorEvent.student_enrollment_id).distinct().all()
    }


def _student_board_rows(config, selected_session, class_id=None, academic_year_level_id=None):
    if not config or not selected_session:
        return []
    enrollments = _behavior_enrollments(config, class_id, academic_year_level_id, selected_session)
    enrollment_ids = [item.id for item in enrollments]
    events_by_enrollment = defaultdict(list)
    attendance_by_enrollment = defaultdict(list)
    if enrollment_ids:
        event_rows = BehaviorEvent.query.filter(
            BehaviorEvent.behavior_configuration_id == config.id,
            BehaviorEvent.behavior_session_id == selected_session.id,
            BehaviorEvent.student_enrollment_id.in_(enrollment_ids),
            BehaviorEvent.status == "active",
        ).all()
        attendance_rows = BehaviorAttendanceRecord.query.filter(
            BehaviorAttendanceRecord.behavior_configuration_id == config.id,
            BehaviorAttendanceRecord.behavior_session_id == selected_session.id,
            BehaviorAttendanceRecord.student_enrollment_id.in_(enrollment_ids),
        ).order_by(
            BehaviorAttendanceRecord.attendance_date.asc(),
            BehaviorAttendanceRecord.id.asc(),
        ).all()
        for row in event_rows:
            events_by_enrollment[row.student_enrollment_id].append(row)
        for row in attendance_rows:
            attendance_by_enrollment[row.student_enrollment_id].append(row)
    rows = []
    for enrollment in enrollments:
        score = calculate_session_score(
            config,
            selected_session,
            enrollment,
            behavior_events=events_by_enrollment.get(enrollment.id, []),
            attendance_records=attendance_by_enrollment.get(enrollment.id, []),
        )
        events = score.get("_active_events", [])
        rows.append({
            "enrollment": enrollment,
            "score": score,
            "grade": (
                behavior_grade_for_score(selected_session, score["final_score"])
                if score.get("final_score") is not None else None
            ),
            "events": events,
            "positive_events": sum(1 for item in events if item.polarity == "positive"),
            "negative_events": sum(1 for item in events if item.polarity == "negative"),
        })
    return rows


def _event_page_data(args):
    context = _behavior_context(
        args.get("year_id"),
        args.get("level_id"),
        args.get("config_id"),
        args.get("class_id"),
        args.get("session_id"),
        auto_select_config=False,
    )
    query = BehaviorEvent.query.options(
        joinedload(BehaviorEvent.student),
        joinedload(BehaviorEvent.student_enrollment).joinedload(
            StudentEnrollment.academic_year_class
        ),
        joinedload(BehaviorEvent.configuration).joinedload(
            BehaviorConfiguration.academic_year
        ),
        joinedload(BehaviorEvent.configuration).joinedload(
            BehaviorConfiguration.academic_year_level
        ),
    )
    if context["scope_invalid"]:
        query = query.filter(BehaviorEvent.id == -1)
    if context["selected_year"]:
        query = query.filter(BehaviorEvent.configuration.has(
            BehaviorConfiguration.academic_year_id == context["selected_year"].id
        ))
    if context["selected_level"]:
        query = query.filter(BehaviorEvent.configuration.has(
            BehaviorConfiguration.academic_year_levels.any(
                BehaviorConfigurationLevel.academic_year_level_id == context["selected_level"].id
            )
            | (
                ~BehaviorConfiguration.academic_year_levels.any()
                & (BehaviorConfiguration.academic_year_level_id == context["selected_level"].id)
            )
        ))
    if context["config"]:
        query = query.filter_by(behavior_configuration_id=context["config"].id)
    if context["selected_class"]:
        query = query.filter(BehaviorEvent.student_enrollment.has(
            StudentEnrollment.academic_year_class_id == context["selected_class"].id
        ))
    if context["selected_session"]:
        query = query.filter_by(behavior_session_id=context["selected_session"].id)
    if args.get("student_enrollment_id"):
        query = query.filter_by(student_enrollment_id=_int(args.get("student_enrollment_id")))
    if args.get("direction") in {"positive", "negative"}:
        query = query.filter_by(polarity=args.get("direction"))
    if args.get("category_id"):
        query = query.filter_by(behavior_category_id=_int(args.get("category_id")))
    if args.get("action_id"):
        query = query.filter_by(behavior_action_id=_int(args.get("action_id")))
    if args.get("status") in BehaviorEvent.STATUS_VALUES:
        query = query.filter_by(status=args.get("status"))
    try:
        if args.get("date_from"):
            query = query.filter(BehaviorEvent.occurred_at >= datetime.combine(date.fromisoformat(args.get("date_from")), datetime.min.time()))
        if args.get("date_to"):
            query = query.filter(BehaviorEvent.occurred_at < datetime.combine(date.fromisoformat(args.get("date_to")), datetime.max.time()))
    except ValueError:
        pass
    rows = query.order_by(BehaviorEvent.occurred_at.desc(), BehaviorEvent.id.desc()).limit(500).all()
    context["students"] = (
        _behavior_enrollments(
            context["config"],
            context["selected_class"].id if context["selected_class"] else None,
            context["selected_level"].id if context["selected_level"] else None,
            context["selected_session"],
        )
        if not context["scope_invalid"] else []
    )
    context["categories"] = context["config"].categories if context["config"] else []
    context["actions"] = [item for category in context["categories"] for item in category.actions]
    context["rows"] = rows
    return context


@behavior_bp.route("/")
def dashboard():
    context = _behavior_context(
        request.args.get("year_id"),
        request.args.get("level_id"),
        request.args.get("config_id"),
        request.args.get("class_id"),
        request.args.get("session_id"),
    )
    board_rows = (
        _student_board_rows(
            context["config"],
            context["selected_session"],
            context["selected_class"].id if context["selected_class"] else None,
            context["selected_level"].id if context["selected_level"] else None,
        )
        if not context["scope_invalid"] else []
    )
    active_events = [event for row in board_rows for event in row["events"]]
    evaluated = [row for row in board_rows if row["events"]]
    positive = [row for row in board_rows if row["positive_events"]]
    negative = [row for row in board_rows if row["negative_events"]]
    # Allocated Attendance without a record intentionally produces an
    # incomplete score (None). It must not be added to Decimal totals.
    final_scores = [
        row["score"]["final_score"]
        for row in board_rows
        if row["score"].get("final_score") is not None
    ]
    average = (sum(final_scores, Decimal("0.000")) / len(final_scores)).quantize(Decimal("0.001")) if final_scores else Decimal("0.000")
    summary = {
        "students": len(board_rows),
        "evaluated": len(evaluated),
        "clean": len(board_rows) - len(evaluated),
        "positive": len(positive),
        "negative": len(negative),
        "active_events": len(active_events),
        "session_average": average,
    }
    try:
        session_allocation = (
        session_allocation_projection(context["selected_session"])
            if context["selected_session"] else None
        )
        session_allocation_error = None
    except BehaviorValidationError as exc:
        session_allocation = None
        session_allocation_error = str(exc)
    return render_template(
        "admin/behavior/dashboard.html",
        **context,
        board_rows=board_rows,
        summary=summary,
        session_allocation=session_allocation,
        session_allocation_error=session_allocation_error,
    )


@behavior_bp.route("/api/scope")
def scope_api():
    return jsonify(_scope_payload(request.args.get("year_id"), request.args.get("level_id")))


@behavior_bp.route("/subjects", methods=["POST"])
def create_subject():
    """Create a Behavior-only subject inside the selected year-level scope."""
    year_id = _int(request.form.get("academic_year_id"))
    level_id = _int(request.form.get("academic_year_level_id"))
    name = (request.form.get("name") or "").strip()
    try:
        year = db.session.get(AcademicYear, year_id) if year_id else None
        level = db.session.get(AcademicYearLevel, level_id) if level_id else None
        if not year or not level or level.academic_year_id != year.id:
            raise BehaviorValidationError(
                "Select a matching Academic Year and year-aware Academic Level first"
            )
        if not name:
            raise BehaviorValidationError("Behavior subject name is required")
        existing = AcademicYearSubject.query.filter_by(
            academic_year_id=year.id,
            academic_year_level_id=level.id,
            name=name,
        ).first()
        if existing:
            raise BehaviorValidationError(
                "A subject with this name already exists for the selected year and level"
            )
        last_subject = (
            AcademicYearSubject.query
            .filter_by(
                academic_year_id=year.id,
                academic_year_level_id=level.id,
            )
            .order_by(AcademicYearSubject.sort_order.desc(), AcademicYearSubject.id.desc())
            .first()
        )
        subject = AcademicYearSubject(
            academic_year_id=year.id,
            academic_year_level_id=level.id,
            name=name,
            subject_kind="behavior",
            max_score=0,
            sort_order=(last_subject.sort_order + 1) if last_subject else 1,
            is_active=True,
            legacy_subject_id=None,
        )
        db.session.add(subject)
        db.session.flush()
        audit(
            "Behavior Subject",
            f"Created Behavior subject {subject.name} for {year.name} / {level.name}",
        )
        db.session.commit()
        flash("Behavior subject created for the selected Academic Year and Level.", "success")
        return redirect(
            url_for(
                "behavior.configuration",
                year_id=year.id,
                level_id=level.id,
                subject_id=subject.id,
            )
        )
    except (BehaviorValidationError, ValueError) as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except IntegrityError:
        db.session.rollback()
        flash(
            "A Behavior subject with this name already exists for the selected year and level.",
            "danger",
        )
    return redirect(
        url_for(
            "behavior.configuration",
            year_id=year_id,
            level_id=level_id,
        )
    )


@behavior_bp.route("/subjects/<int:subject_id>/delete", methods=["POST"])
def delete_subject(subject_id):
    subject = db.session.get(AcademicYearSubject, subject_id)
    year_id = request.form.get("academic_year_id") or (subject.academic_year_id if subject else None)
    level_id = request.form.get("academic_year_level_id") or (subject.academic_year_level_id if subject else None)
    try:
        if not subject or subject.subject_kind != "behavior":
            raise BehaviorValidationError("Behavior subject was not found")
        if BehaviorConfiguration.query.filter_by(academic_year_subject_id=subject.id).first():
            raise BehaviorValidationError(
                "Delete the Behavior configuration first; this subject is still in use."
            )
        audit("Behavior Subject", f"Deleted Behavior subject {subject.id}: {subject.name}")
        db.session.delete(subject)
        db.session.commit()
        flash("Behavior subject deleted.", "success")
    except (BehaviorValidationError, IntegrityError) as exc:
        db.session.rollback()
        flash(
            str(exc) if isinstance(exc, BehaviorValidationError)
            else "This Behavior subject cannot be deleted because it is still in use.",
            "danger",
        )
    return redirect(url_for("behavior.configuration", year_id=year_id, level_id=level_id))


@behavior_bp.route("/configuration", methods=["GET", "POST"])
def configuration():
    config_id = _int(request.args.get("config_id") or request.form.get("config_id"))
    if request.method == "POST":
        try:
            year_id = _int(request.form.get("academic_year_id"))
            existing_config = db.session.get(BehaviorConfiguration, config_id) if config_id else None
            level_ids = [
                item for item in (_int(value) for value in request.form.getlist("academic_year_level_ids"))
                if item is not None
            ]
            # Keep older integrations and bookmarked/admin forms working while
            # the current UI submits the multi-level checkbox field.
            if not level_ids:
                legacy_level_id = _int(request.form.get("academic_year_level_id"))
                if legacy_level_id is not None:
                    level_ids = [legacy_level_id]
            mode = (request.form.get("academic_level_mode") or "selected").strip().lower()
            year = db.session.get(AcademicYear, year_id) if year_id else None
            if not year:
                raise BehaviorValidationError("Academic Year does not exist")
            available_levels = year_levels(year.id)
            if mode == "all":
                level_ids = [item.id for item in available_levels]
            if mode not in {"all", "selected"}:
                raise BehaviorValidationError("Select All Levels or Selected Levels")
            if not level_ids:
                raise BehaviorValidationError("Select at least one Academic Level")
            if len(level_ids) != len(set(level_ids)):
                raise BehaviorValidationError("An Academic Level cannot be selected more than once")
            # Existing configurations retain their canonical subject/legacy
            # anchor for history compatibility; membership is the level scope.
            level_id = existing_config.academic_year_level_id if existing_config else level_ids[0]
            level_check = SimpleNamespace(
                id=config_id,
                academic_year_id=year.id,
                academic_year_level_id=level_id,
                academic_year_subject_id=_int(request.form.get("academic_year_subject_id")),
            )
            validate_configuration_levels(level_check, level_ids)
            subject_id = _int(request.form.get("academic_year_subject_id"))
            year, level, subject = validate_behavior_scope(year_id, level_id, subject_id)
            config = existing_config
            if config and (
                config.academic_year_id != year.id
                or config.academic_year_subject_id != subject.id
            ):
                raise BehaviorValidationError("An existing Behavior configuration cannot change its academic scope")
            if not config:
                config = configuration_for_scope(year.id, level.id, subject.id)
            if not config:
                config = BehaviorConfiguration(
                    academic_year_id=year.id,
                    academic_year_level_id=level.id,
                    academic_year_subject_id=subject.id,
                    created_by=current_user.id,
                )
                db.session.add(config)
            frequency = (request.form.get("frequency") or "").strip().lower()
            if frequency:
                if frequency not in BehaviorConfiguration.FREQUENCY_VALUES:
                    raise BehaviorValidationError("Behavior configuration frequency is invalid")
                config.frequency = frequency
            # ``status`` is retained only for old database compatibility. The
            # Behavior workflow no longer gates valid configurations behind a
            # Draft/Active/Archived lifecycle.
            config.status = "active"
            db.session.flush()
            current_memberships = BehaviorConfigurationLevel.query.filter_by(
                behavior_configuration_id=config.id,
            ).all()
            selected_ids = set(level_ids)
            for membership in current_memberships:
                if membership.academic_year_level_id not in selected_ids:
                    db.session.delete(membership)
            existing_ids = {item.academic_year_level_id for item in current_memberships}
            for selected_id in selected_ids - existing_ids:
                db.session.add(BehaviorConfigurationLevel(
                    behavior_configuration_id=config.id,
                    academic_year_level_id=selected_id,
                ))
            # Configuration creation is immediately operational. Completeness
            # is reported separately from saving and never controls editing.
            db.session.flush()
            audit(
                "Behavior Configuration",
                f"Saved configuration {config.id} for {year.name} / {len(selected_ids)} Academic Level(s) / {subject.name}",
            )
            db.session.commit()
            if _wants_json_response():
                return jsonify(
                    success=True,
                    message="Behavior configuration saved.",
                    config_id=config.id,
                )
            flash("Behavior configuration saved.", "success")
            return redirect(url_for("behavior.configuration", config_id=config.id))
        except (BehaviorValidationError, ValueError) as exc:
            db.session.rollback()
            if _wants_json_response():
                return jsonify(success=False, message=str(exc)), 400
            flash(str(exc), "danger")
        except IntegrityError:
            db.session.rollback()
            if _wants_json_response():
                return jsonify(
                    success=False,
                    message="A Behavior configuration already exists for this Academic Year, Level, and Subject.",
                ), 400
            flash(
                "A Behavior configuration already exists for this Academic Year, Level, and Subject.",
                "danger",
            )

    years, selected_year, configurations, selected_config = _config_choices(
        request.args.get("year_id") or request.form.get("academic_year_id"),
        config_id,
    )
    selected_level_ids = configuration_level_ids(selected_config) if selected_config else set()
    # The subject remains tied to the configuration's original canonical
    # level; the membership set above is the authoritative multi-level scope.
    selected_level_id = (
        selected_config.academic_year_level_id
        if selected_config else _int(request.args.get("level_id"))
    )
    selected_subject_id = (
        selected_config.academic_year_subject_id
        if selected_config else _int(request.args.get("subject_id"))
    )
    levels = year_levels(selected_year.id) if selected_year else []
    if selected_level_id is None and levels:
        selected_level_id = levels[0].id
    selected_level = next(
        (item for item in levels if item.id == selected_level_id),
        None,
    )
    subjects = year_subjects(selected_year.id, selected_level_id, subject_kind="behavior") if selected_year and selected_level_id else []
    exam_types = _behavior_exam_options(selected_year.id, selected_config) if selected_year else []
    selected_exam_ref = (request.args.get("exam_ref") or "").strip()
    selected_exam = next(
        (item for item in exam_types if item["value"] == selected_exam_ref),
        None,
    )
    if selected_exam is None:
        selected_exam_ref = ""
    visible_exam_types = [selected_exam] if selected_exam else exam_types
    configured_sessions = {
        _session_exam_value(item): item
        for item in selected_config.sessions
    } if selected_config else {}
    allocation = allocation_total(selected_config) if selected_config else Decimal("0.000")
    active_session_count = len(selected_config.sessions) if selected_config else 0
    active_category_count = len(selected_config.categories) if selected_config else 0
    active_action_count = (
        sum(
            1
            for category in selected_config.categories
            for action in category.actions
        )
        if selected_config else 0
    )
    return render_template(
        "admin/behavior/configuration.html",
        years=years,
        selected_year=selected_year,
        levels=levels,
        selected_level=selected_level,
        subjects=subjects,
        configurations=configurations,
        selected_config=selected_config,
        selected_level_id=selected_level_id,
        selected_subject_id=selected_subject_id,
        allocation=allocation,
        allocation_remaining=(Decimal("100.000") - allocation).quantize(Decimal("0.001")),
        active_session_count=active_session_count,
        active_category_count=active_category_count,
        active_action_count=active_action_count,
        exam_types=exam_types,
        selected_exam=selected_exam,
        selected_exam_ref=selected_exam_ref,
        visible_exam_types=visible_exam_types,
        allocations_by_shift=allocation_by_shift(selected_config) if selected_config else {"morning": Decimal("0"), "afternoon": Decimal("0")},
        configured_sessions=configured_sessions,
        selected_level_ids=selected_level_ids,
        academic_level_mode=("all" if selected_year and selected_level_ids == {item.id for item in levels} else "selected"),
        setup_complete=(
            active_session_count > 0
            and configuration_allocation_is_complete(selected_config)
            and active_category_count > 0
            and active_action_count > 0
        ),
    )


@behavior_bp.route("/configuration/<int:config_id>/delete", methods=["POST"])
def delete_configuration(config_id):
    config = db.session.get(BehaviorConfiguration, config_id)
    year_id = request.form.get("year_id") or (config.academic_year_id if config else None)
    try:
        if not config:
            raise BehaviorValidationError("Behavior configuration was not found")
        if BehaviorEvent.query.filter_by(behavior_configuration_id=config.id).first():
            raise BehaviorValidationError(
                "This Behavior configuration cannot be deleted because it has historical events."
            )
        audit("Behavior Configuration", f"Deleted Behavior configuration {config.id}")
        db.session.delete(config)
        db.session.commit()
        flash("Behavior configuration deleted.", "success")
    except (BehaviorValidationError, IntegrityError) as exc:
        db.session.rollback()
        flash(
            str(exc) if isinstance(exc, BehaviorValidationError)
            else "This Behavior configuration cannot be deleted because it is still in use.",
            "danger",
        )
    return redirect(url_for("behavior.configuration", year_id=year_id))


@behavior_bp.route("/grade-management", methods=["GET", "POST"])
def grade_management():
    """Manage natural-score grade bands owned exclusively by one Behavior session."""
    config_id = _int(request.args.get("config_id") or request.form.get("config_id"))
    year_id = request.args.get("year_id") or request.form.get("year_id")
    config = _selected_config(config_id, year_id)
    session_id = _int(request.args.get("session_id") or request.form.get("session_id"))
    selected_session = (
        next((item for item in config.sessions if item.id == session_id), None)
        if config and session_id
        else None
    )
    if config and selected_session is None and not session_id:
        selected_session = next(iter(config.sessions), None)

    if request.method == "POST":
        try:
            if not config:
                raise BehaviorGradeValidationError(
                    "Select a Behavior configuration before saving a grade band."
                )
            ensure_configuration_editable(config)
            session_id = _int(request.form.get("session_id"))
            selected_session = next(
                (item for item in config.sessions if item.id == session_id),
                None,
            )
            if not selected_session:
                raise BehaviorGradeValidationError(
                    "Select a Behavior session before saving its grade scale."
                )

            if request.form.get("action") == "generate_previous":
                source_session = next(
                    (
                        item for item in config.sessions
                        if item.id == _int(request.form.get("source_session_id"))
                    ),
                    None,
                )
                if not source_session or source_session.id == selected_session.id:
                    raise BehaviorGradeValidationError(
                        "Select a different previous Behavior session to copy."
                    )
                if behavior_grade_scales(selected_session):
                    raise BehaviorGradeValidationError(
                        "Clear the selected session's existing grade bands before copying another scale."
                    )
                source_maximum = decimal_value(
                    source_session.maximum_score,
                    "Source session maximum",
                    minimum="0.001",
                )
                target_maximum = decimal_value(
                    selected_session.maximum_score,
                    "Session maximum",
                    minimum="0.001",
                )
                ratio = target_maximum / source_maximum
                copied = 0
                for source_scale in behavior_grade_scales(source_session):
                    minimum = min(
                        target_maximum,
                        (Decimal(str(source_scale.min_score)) * ratio).quantize(Decimal("0.001")),
                    )
                    maximum = min(
                        target_maximum,
                        (Decimal(str(source_scale.max_score)) * ratio).quantize(Decimal("0.001")),
                    )
                    if maximum < minimum:
                        maximum = minimum
                    db.session.add(
                        BehaviorGradeScale(
                            behavior_configuration_id=config.id,
                            behavior_session_id=selected_session.id,
                            grade=source_scale.grade,
                            min_score=minimum,
                            max_score=maximum,
                            grade_point=source_scale.grade_point,
                            description=source_scale.description,
                            sort_order=source_scale.sort_order,
                            is_active=source_scale.is_active,
                            is_pass=source_scale.is_pass,
                        )
                    )
                    copied += 1
                if not copied:
                    raise BehaviorGradeValidationError(
                        "The selected previous Behavior session has no grade bands to copy."
                    )
                db.session.flush()
                audit(
                    "Behavior Grade Management",
                    f"Copied {copied} Behavior grade bands from session {source_session.id} "
                    f"to session {selected_session.id}",
                )
                db.session.commit()
                flash("Behavior grade scale copied. Review the natural score ranges before using it.", "success")
                return redirect(url_for(
                    "behavior.grade_management",
                    config_id=config.id,
                    session_id=selected_session.id,
                ))

            scale_id = _int(request.form.get("grade_id"))
            item = db.session.get(BehaviorGradeScale, scale_id) if scale_id else None
            if item and (
                item.behavior_configuration_id != config.id
                or item.behavior_session_id != selected_session.id
            ):
                raise BehaviorGradeValidationError(
                    "The selected Behavior grade band is outside this Behavior session."
                )
            values = validate_behavior_grade_values(
                request.form.get("grade"),
                request.form.get("min_score"),
                request.form.get("max_score"),
                request.form.get("grade_point"),
                request.form.get("description"),
                request.form.get("sort_order"),
                session_maximum=selected_session.maximum_score,
            )
            if request.form.get("is_active"):
                validate_behavior_grade_overlap(
                    selected_session,
                    values["min_score"],
                    values["max_score"],
                    exclude_id=item.id if item else None,
                )
            if not item:
                item = BehaviorGradeScale(
                    behavior_configuration_id=config.id,
                    behavior_session_id=selected_session.id,
                )
                db.session.add(item)
            for key, value in values.items():
                setattr(item, key, value)
            item.is_active = bool(request.form.get("is_active"))
            item.is_pass = bool(request.form.get("is_pass"))
            db.session.flush()
            audit(
                "Behavior Grade Management",
                f"Saved Behavior grade {item.grade} ({item.min_score}-{item.max_score}) "
                f"for session {selected_session.id} in configuration {config.id}",
            )
            db.session.commit()
            flash("Behavior grade band saved.", "success")
            return redirect(url_for(
                "behavior.grade_management",
                config_id=config.id,
                session_id=selected_session.id,
            ))
        except (BehaviorGradeValidationError, ValueError) as exc:
            db.session.rollback()
            flash(str(exc), "danger")
        except IntegrityError:
            db.session.rollback()
            flash(
                "This Behavior grade letter already exists in the selected configuration.",
                "danger",
            )

    years, selected_year, configurations, selected_config = _config_choices(
        config.academic_year_id if config else year_id,
        config.id if config else config_id,
    )
    sessions = list(selected_config.sessions) if selected_config else []
    selected_session = (
        next((item for item in sessions if item.id == session_id), None)
        if session_id else (sessions[0] if sessions else None)
    )
    scales = behavior_grade_scales(selected_session) if selected_session else []
    readiness = (
        behavior_grade_readiness(selected_session)
        if selected_session
        else {
            "ready": False,
            "message": "Select a Behavior session to manage its private grade scale.",
        }
    )
    return render_template(
        "admin/behavior/grade_management.html",
        years=years,
        selected_year=selected_year,
        configurations=configurations,
        config=selected_config,
        sessions=sessions,
        selected_session=selected_session,
        scales=scales,
        readiness=readiness,
    )


@behavior_bp.route("/grade-management/<int:scale_id>/delete", methods=["POST"])
def delete_grade_scale(scale_id):
    item = db.session.get(BehaviorGradeScale, scale_id)
    config_id = request.form.get("config_id") or (item.behavior_configuration_id if item else None)
    session_id = request.form.get("session_id") or (item.behavior_session_id if item else None)
    try:
        if not item:
            raise BehaviorGradeValidationError("Behavior grade band was not found.")
        config = item.configuration
        if not config or config.id != _int(config_id) or item.behavior_session_id != _int(session_id):
            raise BehaviorGradeValidationError(
                "The Behavior grade band is outside the selected session."
            )
        ensure_configuration_editable(config)
        audit("Behavior Grade Management", f"Deleted Behavior grade {item.id} from session {item.behavior_session_id}")
        db.session.delete(item)
        db.session.commit()
        flash("Behavior grade band deleted.", "success")
    except (BehaviorGradeValidationError, IntegrityError) as exc:
        db.session.rollback()
        flash(
            str(exc) if isinstance(exc, BehaviorGradeValidationError)
            else "This Behavior grade band cannot be deleted.",
            "danger",
        )
    return redirect(url_for(
        "behavior.grade_management",
        config_id=config_id,
        session_id=session_id,
    ))


@behavior_bp.route("/sessions", methods=["GET", "POST"])
def sessions():
    config_id = _int(request.args.get("config_id") or request.form.get("config_id"))
    config = _selected_config(config_id, request.args.get("year_id"))
    if request.method == "POST":
        try:
            if not config:
                raise BehaviorValidationError("Select a Behavior configuration first")
            exam_source, exam_type = _resolve_behavior_exam(
                request.form.get("exam_ref"),
                request.form.get("exam_type_id"),
            )
            if not exam_type or exam_source not in {"exam", "legacy"}:
                raise BehaviorValidationError("Select a valid Exam Type for this Academic Year")
            if exam_source == "exam":
                exam_type = validate_session_scope(config, exam_id=exam_type.id)
            else:
                exam_type = validate_session_scope(config, exam_type_id=exam_type.id)
            session_id = _int(request.form.get("session_id"))
            item = db.session.get(BehaviorSession, session_id) if session_id else None
            if item and item.behavior_configuration_id != config.id:
                raise BehaviorValidationError("Behavior session is outside the selected configuration")
            has_history = bool(item and (
                BehaviorEvent.query.filter_by(behavior_session_id=item.id).first()
                or BehaviorAttendanceRecord.query.filter_by(behavior_session_id=item.id).first()
            ))
            applicable_shift = str(request.form.get("applicable_shift") or "all").strip().lower()
            if applicable_shift not in {"all", "morning", "afternoon"}:
                raise BehaviorValidationError("Dooro dhammaan gelinnada, Gelin hore, ama Gelin dambe.")
            if applicable_shift != "all":
                configured_level_ids = configuration_level_ids(config)
                matching_class = AcademicYearClass.query.join(
                    AcademicYearLevel,
                    AcademicYearLevel.id == AcademicYearClass.academic_year_level_id,
                ).filter(
                    AcademicYearLevel.academic_year_id == config.academic_year_id,
                    AcademicYearClass.academic_year_level_id.in_(configured_level_ids),
                    AcademicYearClass.is_active.is_(True),
                    AcademicYearClass.school_shift == applicable_shift,
                ).first()
                if not matching_class:
                    raise BehaviorValidationError(
                        "Marka hore fasallada sannad-dugsiyeedka ku qoondee gelinkan gudaha Qaab-dhismeedka Waxbarashada."
                    )
            if item and (item.applicable_shift or "all") != applicable_shift:
                historical_enrollment_ids = {
                    row[0]
                    for row in db.session.query(BehaviorEvent.student_enrollment_id)
                    .filter(BehaviorEvent.behavior_session_id == item.id)
                    .distinct()
                } | {
                    row[0]
                    for row in db.session.query(BehaviorAttendanceRecord.student_enrollment_id)
                    .filter(BehaviorAttendanceRecord.behavior_session_id == item.id)
                    .distinct()
                }
                if historical_enrollment_ids:
                    historical_classes = StudentEnrollment.query.filter(
                        StudentEnrollment.id.in_(historical_enrollment_ids)
                    ).all()
                    if any(
                        not enrollment.academic_year_class
                        or enrollment.academic_year_class.school_shift != applicable_shift
                        for enrollment in historical_classes
                    ):
                        raise BehaviorValidationError(
                            "Session-kan xog hore ayuu leeyahay oo ku jirta fasallo gelin kale ah. "
                            "Si aan taariikhda iyo dhibcaha loo qarin, session-kan sidii uu yahay u daa; "
                            "sessions cusub u samee gelinnada cusub."
                        )
            if has_history and (item.applicable_shift or "all") == applicable_shift:
                ensure_session_editable(config, item)
            legacy_session = bool(
                item
                and item.behavior_allocation is None
                and item.attendance_allocation is None
            )
            submitted_exam_ref = f"{exam_source}:{exam_type.id}"
            duplicate = next(
                (
                    existing
                    for existing in config.sessions
                    if existing.id != (item.id if item else None)
                    and _session_exam_value(existing) == submitted_exam_ref
                ),
                None,
            )
            if duplicate:
                raise BehaviorValidationError(
                    f"{exam_type.name} is already assigned to this Behavior configuration. "
                    "Edit the existing session below instead."
                )
            if not item:
                item = BehaviorSession(
                    behavior_configuration_id=config.id,
                )
                db.session.add(item)
            session_label = (request.form.get("session_label") or exam_type.name).strip()
            if not session_label:
                raise BehaviorValidationError("Session label is required")
            maximum_score = decimal_value(
                request.form.get("maximum_score"),
                "Session maximum",
                minimum="0.001",
            )
            if legacy_session:
                behavior_allocation = None
                attendance_allocation = None
            else:
                behavior_raw = request.form.get("behavior_allocation")
                attendance_raw = request.form.get("attendance_allocation")
                behavior_allocation = (
                    decimal_value(behavior_raw, "Behavior allocation", minimum="0")
                    if behavior_raw not in (None, "") else (maximum_score / Decimal("2")).quantize(Decimal("0.001"))
                )
                attendance_allocation = (
                    decimal_value(attendance_raw, "Attendance allocation", minimum="0")
                    if attendance_raw not in (None, "") else (maximum_score - behavior_allocation).quantize(Decimal("0.001"))
                )
                if (behavior_allocation + attendance_allocation).quantize(Decimal("0.001")) != maximum_score:
                    raise BehaviorValidationError(
                        "Behavior and Attendance allocations must equal the session maximum"
                    )
            validate_session_allocation_limit(
                config,
                session=item,
                maximum_score=maximum_score,
                applicable_shift=applicable_shift,
            )
            if has_history:
                history_ids = {
                    row[0]
                    for row in db.session.query(BehaviorEvent.student_enrollment_id)
                    .filter(BehaviorEvent.behavior_session_id == item.id)
                    .distinct()
                } | {
                    row[0]
                    for row in db.session.query(BehaviorAttendanceRecord.student_enrollment_id)
                    .filter(BehaviorAttendanceRecord.behavior_session_id == item.id)
                    .distinct()
                }
                scope_only_change = (
                    (item.applicable_shift or "all") != applicable_shift
                    and applicable_shift in {"morning", "afternoon"}
                    and _session_exam_value(item) == submitted_exam_ref
                    and item.session_label == session_label
                    and decimal_value(item.maximum_score, "Session maximum", minimum="0.001") == maximum_score
                    and item.behavior_allocation == behavior_allocation
                    and item.attendance_allocation == attendance_allocation
                    and item.sort_order == _int(request.form.get("sort_order"), 0)
                )
                if not scope_only_change:
                    raise BehaviorValidationError(
                        "Session-kan taariikh ayuu leeyahay. Gelinka oo keliya ayaa la beddeli karaa; "
                        "exam-ka, dhibcaha iyo qoondada taariikhiga ah lama beddeli karo."
                    )
                historical_classes = StudentEnrollment.query.filter(
                    StudentEnrollment.id.in_(history_ids or {-1})
                ).all()
                if any(
                    not enrollment.academic_year_class
                    or enrollment.academic_year_class.school_shift != applicable_shift
                    for enrollment in historical_classes
                ):
                    raise BehaviorValidationError(
                        "Session-kan taariikhdiisu waxay taabanaysaa fasallo gelin kale ah; "
                        "si aan xogta loo qarin, session-ka sidii hore u daa."
                    )
            item.exam_id = exam_type.id if exam_source == "exam" else None
            item.exam_type_id = exam_type.id if exam_source == "legacy" else None
            item.session_label = session_label
            item.applicable_shift = applicable_shift
            item.maximum_score = maximum_score
            item.behavior_allocation = behavior_allocation
            item.attendance_allocation = attendance_allocation
            item.sort_order = _int(request.form.get("sort_order"), 0)
            item.is_active = True  # legacy column; all saved sessions are operational
            db.session.flush()
            ensure_attendance_defaults(config)
            capture_attendance_session_policy(config, item)
            config.annual_allocation = allocation_total(config)
            audit(
                "Behavior Sessions",
                f"Saved Behavior session {item.id} for configuration {config.id}; allocation {config.annual_allocation}",
            )
            db.session.commit()
            flash(
                "Behavior session waa la kaydiyey. Xogta waad geli kartaa; natiijada sanadluhu ma rasmi noqonayso ilaa wadartu 100 gaadho.",
                "success",
            )
            return redirect(url_for("behavior.sessions", config_id=config.id))
        except (BehaviorValidationError, ValueError) as exc:
            db.session.rollback()
            flash(str(exc), "danger")
        except IntegrityError:
            db.session.rollback()
            current_app.logger.exception(
                "Behavior session save failed with a database integrity error"
            )
            flash(
                "This session could not be saved because it conflicts with an existing session or database constraint.",
                "danger",
            )

    years, selected_year, configurations, _ = _config_choices(
        config.academic_year_id if config else request.args.get("year_id"),
        config.id if config else None,
    )
    exams = _behavior_exam_options(selected_year.id, config) if selected_year else []
    assigned_exam_refs = {
        _session_exam_value(item)
        for item in (config.sessions if config else [])
    }
    available_exams = [
        exam for exam in exams if exam["value"] not in assigned_exam_refs
    ]
    selected_exam_ref = (request.args.get("exam_ref") or "").strip()
    if selected_exam_ref not in {item["value"] for item in exams}:
        selected_exam_ref = ""
    return render_template(
        "admin/behavior/sessions.html",
        years=years,
        selected_year=selected_year,
        configurations=configurations,
        config=config,
        exams=exams,
        available_exams=available_exams,
        selected_exam_ref=selected_exam_ref,
        allocation=allocation_total(config) if config else Decimal("0.000"),
        allocations_by_shift=allocation_by_shift(config) if config else {"morning": Decimal("0"), "afternoon": Decimal("0")},
        allocation_ready=configuration_allocation_is_complete(config) if config else False,
    )


def _session_revision_snapshot(session, scales, attendance_rows):
    return {
        "session": {
            "label": session.session_label,
            "maximum_score": str(session.maximum_score),
            "behavior_allocation": str(session.behavior_allocation) if session.behavior_allocation is not None else None,
            "attendance_allocation": str(session.attendance_allocation) if session.attendance_allocation is not None else None,
            "attendance_present_weight": str(session.attendance_present_weight) if session.attendance_present_weight is not None else None,
            "period_start_date": session.period_start_date.isoformat() if session.period_start_date else None,
            "period_end_date": session.period_end_date.isoformat() if session.period_end_date else None,
        },
        "grade_scales": [
            {
                "id": scale.id,
                "grade": scale.grade,
                "min_score": str(scale.min_score),
                "max_score": str(scale.max_score),
                "is_active": bool(scale.is_active),
            }
            for scale in scales
        ],
        "attendance_records": [
            {
                "id": row.id,
                "student_enrollment_id": row.student_enrollment_id,
                "student_code": row.student.student_code if row.student else None,
                "student_name": row.student.full_name if row.student else None,
                "academic_year_class_id": row.academic_year_class_id,
                "date": row.attendance_date.isoformat(),
                "status": row.status_key_snapshot,
                "status_label": row.status_label_snapshot,
                "points_applied": str(row.points_applied),
                "polarity": row.polarity,
                "status_id": row.status_id,
                "closure_id": row.behavior_attendance_closure_id,
                "note": row.note,
                "note_is_auto_generated": bool(row.note_is_auto_generated),
                "attendance_time": row.attendance_time.isoformat() if row.attendance_time else None,
                "arrival_time": row.arrival_time.isoformat() if row.arrival_time else None,
                "late_by_minutes": row.late_by_minutes,
                "marked_by_id": row.marked_by_id,
            }
            for row in attendance_rows
        ],
    }


def _session_revision_score_snapshots(config, session, enrollments, events, attendance_rows):
    events_by_enrollment = defaultdict(list)
    attendance_by_enrollment = defaultdict(list)
    for event in events:
        events_by_enrollment[event.student_enrollment_id].append(event)
    for row in attendance_rows:
        attendance_by_enrollment[row.student_enrollment_id].append(row)
    snapshots = []
    for enrollment in enrollments:
        score = calculate_session_score(
            config,
            session,
            enrollment,
            behavior_events=events_by_enrollment.get(enrollment.id, []),
            attendance_records=attendance_by_enrollment.get(enrollment.id, []),
        )
        snapshots.append({
            "enrollment_id": enrollment.id,
            "student_id": enrollment.student_id,
            "student_code": enrollment.student.student_code if enrollment.student else None,
            "student_name": enrollment.student.full_name if enrollment.student else None,
            "maximum_score": str(score["maximum_score"]),
            "behavior_score": str(score["behavior_score"]),
            "attendance_score": (
                str(score["attendance_score"])
                if score["attendance_score"] is not None else None
            ),
            "final_score": str(score["final_score"]) if score["final_score"] is not None else None,
            "percentage": str(score["percentage"]) if score["percentage"] is not None else None,
            "status": score["scoring_status"],
        })
    return snapshots


def _session_revision_annual_totals(config, session, proposed_maximum):
    totals = {"morning": Decimal("0.000"), "afternoon": Decimal("0.000")}
    for shift in totals:
        for configured in config.sessions:
            scope = (configured.applicable_shift or "all").strip().lower()
            if scope not in {"all", shift}:
                continue
            value = proposed_maximum if configured.id == session.id else configured.maximum_score
            totals[shift] += Decimal(str(value or 0))
    return {key: value.quantize(Decimal("0.001")) for key, value in totals.items()}


def _session_revision_level_days(config, session, start_date, end_date, attendance_points, allocation):
    levels = []
    level_ids = configuration_level_ids(config)
    shift = (session.applicable_shift or "all").strip().lower()
    if shift in {"morning", "afternoon"}:
        scoped_classes = AcademicYearClass.query.join(AcademicYearLevel).filter(
            AcademicYearLevel.id.in_(level_ids or {-1}),
            AcademicYearLevel.academic_year_id == config.academic_year_id,
            AcademicYearClass.school_shift == shift,
            AcademicYearClass.is_active.is_(True),
        ).all()
        level_ids = {item.academic_year_level_id for item in scoped_classes}
    for level_id in level_ids:
        level_days = attendance_days(
            config,
            academic_year_level_id=level_id,
            school_shift=shift if shift in ATTENDANCE_SHIFTS else None,
        )
        weekdays = {day.weekday for day in level_days if day.is_active}
        day_count = sum(
            1 for offset in range((end_date - start_date).days + 1)
            if (start_date.weekday() + offset) % 7 in weekdays
        )
        level = db.session.get(AcademicYearLevel, level_id)
        levels.append({
            "level": level.name if level else str(level_id),
            "school_days": day_count,
            "attendance_total": (attendance_points * day_count).quantize(Decimal("0.001")),
            "allocation": allocation,
        })
    return levels


def _session_revision_form_values(form):
    try:
        start_date = date.fromisoformat((form.get("period_start_date") or "").strip())
        end_date = date.fromisoformat((form.get("period_end_date") or "").strip())
    except ValueError as exc:
        raise BehaviorValidationError("Geli taariikhda bilowga iyo taariikhda dhammaadka xilliga.") from exc
    if start_date > end_date:
        raise BehaviorValidationError("Taariikhda bilowgu kama dambayn karto taariikhda dhammaadka.")
    maximum = decimal_value(form.get("maximum_score"), "Ugu badnaanta xilliga", minimum="0.001")
    behavior_allocation = decimal_value(form.get("behavior_allocation"), "Qoondada anshaxa", minimum="0")
    attendance_allocation = decimal_value(form.get("attendance_allocation"), "Qoondada xaadirinta", minimum="0")
    present_points = decimal_value(
        form.get("attendance_present_weight"),
        "Dhibcaha xaaladaha togan maalintii",
        minimum="0",
    )
    if (behavior_allocation + attendance_allocation).quantize(Decimal("0.001")) != maximum:
        raise BehaviorValidationError("Anshaxa iyo xaadirintu waa inay la mid noqdaan wadarta dhibcaha xilliga.")
    if present_points > attendance_allocation:
        raise BehaviorValidationError("Dhibcaha Joogidda maalintii kama badnaan karaan qoondada xaadirinta.")
    reason = (form.get("reason") or "").strip()
    if len(reason) < 10:
        raise BehaviorValidationError("Faahfaahin sababta isbeddelka ugu yaraan 10 xaraf ku qor.")
    return {
        "period_start_date": start_date,
        "period_end_date": end_date,
        "maximum_score": maximum,
        "behavior_allocation": behavior_allocation,
        "attendance_allocation": attendance_allocation,
        "attendance_present_weight": present_points,
        "reason": reason,
    }


@behavior_bp.route("/sessions/<int:session_id>/revise", methods=["GET", "POST"])
def revise_session(session_id):
    if request.method == "POST":
        item = (
            BehaviorSession.query.filter_by(id=session_id)
            .with_for_update()
            .first()
        )
    else:
        item = db.session.get(BehaviorSession, session_id)
    if not item:
        flash("Xilliga la codsaday lama helin.", "danger")
        return redirect(url_for("behavior.sessions"))

    config = validate_behavior_configuration(item.configuration)
    preview = None
    form_values = {
        "period_start_date": request.form.get("period_start_date") or (
            item.period_start_date.isoformat() if item.period_start_date else ""
        ),
        "period_end_date": request.form.get("period_end_date") or (
            item.period_end_date.isoformat() if item.period_end_date else ""
        ),
        "maximum_score": request.form.get("maximum_score") or str(item.maximum_score),
        "behavior_allocation": request.form.get("behavior_allocation") or str(item.behavior_allocation or ""),
        "attendance_allocation": request.form.get("attendance_allocation") or str(item.attendance_allocation or ""),
        "attendance_present_weight": request.form.get("attendance_present_weight") or str(item.attendance_present_weight or ""),
        "closure_date": request.form.get("closure_date") or "2026-09-16",
        "closure_reason": request.form.get("closure_reason") or "Fasax guud; ardaydu waxay helayaan dhibcaha Joogidda ee xilligan.",
        "reason": request.form.get("reason") or "",
    }
    error = None

    if request.method == "POST":
        try:
            values = _session_revision_form_values(request.form)
            academic_year_bounds = _academic_year_bounds(config.academic_year.name)
            if academic_year_bounds and any(
                year < academic_year_bounds[0] or year > academic_year_bounds[1]
                for year in (values["period_start_date"].year, values["period_end_date"].year)
            ):
                raise BehaviorValidationError("Muddada xilligu waa inay ku jirtaa sannad-dugsiyeedka la doortay.")
            validate_session_allocation_limit(
                config,
                session=item,
                maximum_score=values["maximum_score"],
                applicable_shift=item.applicable_shift,
            )
            if request.form.get("revision_action") == "apply":
                if request.form.get("confirm_recalculation") != "yes":
                    raise BehaviorValidationError("Xaqiiji in dhibcaha muddadan dib loo xisaabiyo.")
                expected_updated_at = request.form.get("expected_updated_at")
                current_updated_at = item.updated_at.isoformat() if item.updated_at else ""
                if expected_updated_at != current_updated_at:
                    raise BehaviorValidationError("Xilliga meel kale ayaa laga beddelay. Dib u eeg xogta hadda jirta oo mar kale tijaabi.")
                expected_revision_count = _int(request.form.get("expected_revision_count"), -1)
                current_revision_count = BehaviorSessionRevision.query.filter_by(
                    behavior_session_id=item.id,
                ).count()
                if expected_revision_count != current_revision_count:
                    raise BehaviorValidationError("Dib-u-habayn kale ayaa la kaydiyey. Dib u eeg taariikhda xilliga ka hor xaqiijin.")

                closure_date = date.fromisoformat(form_values["closure_date"])
                if not values["period_start_date"] <= closure_date <= values["period_end_date"]:
                    raise BehaviorValidationError("Taariikhda fasaxa waa inay ku jirtaa muddada xilliga.")
                closure_reason = (form_values["closure_reason"] or "").strip()
                if not closure_reason or len(closure_reason) > 255:
                    raise BehaviorValidationError("Sababta fasaxa waa waajib, ugu badnaanna waa 255 xaraf.")
                if request.form.get("confirm_closure") != "yes":
                    raise BehaviorValidationError("Xaqiiji diiwaangelinta fasaxa guud iyo dhibcaha Joogidda.")
                level_days = _session_revision_level_days(
                    config,
                    item,
                    values["period_start_date"],
                    values["period_end_date"],
                    values["attendance_present_weight"],
                    values["attendance_allocation"],
                )
                if any(row["attendance_total"] != row["allocation"] for row in level_days):
                    raise BehaviorValidationError(
                        "Jadwalka waa inuu si sax ah u waafaqaa qoondada xaadirinta. "
                        "Hubi in 45 maalmood oo shaqo × 0.2 ay noqdaan 9 dhibcood heer kasta."
                    )
                annual_totals = _session_revision_annual_totals(config, item, values["maximum_score"])
                if any(value != Decimal("100.000") for value in annual_totals.values()) and request.form.get("confirm_annual_total") != "yes":
                    raise BehaviorValidationError(
                        "Wadarta sannadlaha ah ee gelin hore ama dambe ma aha 100. Eeg digniinta, "
                        "dabadeed xaqiiji haddii aad oggol tahay in qoondayntu si ku-meel-gaar ah u noqoto mid aan dhammaystirnayn."
                    )

                attendance_query = BehaviorAttendanceRecord.query.filter(
                    BehaviorAttendanceRecord.behavior_session_id == item.id,
                    BehaviorAttendanceRecord.attendance_date >= values["period_start_date"],
                    BehaviorAttendanceRecord.attendance_date <= values["period_end_date"],
                    BehaviorAttendanceRecord.status == "active",
                    BehaviorAttendanceRecord.deleted_at.is_(None),
                )
                attendance_rows = attendance_query.order_by(BehaviorAttendanceRecord.id).all()
                outside_attendance_count = BehaviorAttendanceRecord.query.filter(
                    BehaviorAttendanceRecord.behavior_session_id == item.id,
                    BehaviorAttendanceRecord.status == "active",
                    BehaviorAttendanceRecord.deleted_at.is_(None),
                    or_(
                        BehaviorAttendanceRecord.attendance_date < values["period_start_date"],
                        BehaviorAttendanceRecord.attendance_date > values["period_end_date"],
                    ),
                ).count()
                event_start = datetime.combine(values["period_start_date"], datetime.min.time())
                event_end = datetime.combine(
                    values["period_end_date"] + timedelta(days=1),
                    datetime.min.time(),
                )
                outside_event_count = BehaviorEvent.query.filter(
                    BehaviorEvent.behavior_session_id == item.id,
                    BehaviorEvent.status == "active",
                    or_(BehaviorEvent.occurred_at < event_start, BehaviorEvent.occurred_at >= event_end),
                ).count()
                if outside_attendance_count or outside_event_count:
                    raise BehaviorValidationError(
                        f"Xilligan waxaa ka jira {outside_attendance_count} xaadirin iyo "
                        f"{outside_event_count} dhacdo anshax oo ka baxsan muddada cusub. "
                        "Marka hore dib u eeg diiwaannadaas si aan dhibco looga reebin si kama' ah."
                    )

                closure_scope = "shift" if (item.applicable_shift or "all") != "all" else "all"
                closure_levels = _closure_target_enrollments(
                    config,
                    item,
                    closure_scope,
                    school_shift=item.applicable_shift if closure_scope == "shift" else None,
                )
                if not closure_levels:
                    raise BehaviorValidationError("Fasaxa lama diiwaangelin karo: xilligan kuma jiraan arday firfircoon.")
                inactive_classes = []
                closure_schedule_cache = {}
                for enrollment in closure_levels:
                    shift = getattr(enrollment.academic_year_class, "school_shift", None)
                    schedule_key = (enrollment.academic_year_level_id, shift)
                    if schedule_key not in closure_schedule_cache:
                        closure_schedule_cache[schedule_key] = {
                            row.weekday
                            for row in attendance_days(
                                config,
                                academic_year_level_id=enrollment.academic_year_level_id,
                                school_shift=shift,
                            )
                            if row.is_active
                        }
                    active_weekdays = closure_schedule_cache[schedule_key]
                    if closure_date.weekday() not in active_weekdays:
                        inactive_classes.append(
                            enrollment.academic_year_class.name if enrollment.academic_year_class else "fasal aan gelin lahayn"
                        )
                if inactive_classes:
                    examples = ", ".join(dict.fromkeys(inactive_classes[:4]))
                    raise BehaviorValidationError(
                        f"Taariikhda fasaxa kuma jirto jadwalka gelinka fasalladan: {examples}. "
                        "Jadwalka hubi ka hor inta aan fasaxa loo qoondeyn dhibco."
                    )
                closure_enrollment_ids = [enrollment.id for enrollment in closure_levels]
                closure_records = BehaviorAttendanceRecord.query.filter(
                    BehaviorAttendanceRecord.behavior_session_id == item.id,
                    BehaviorAttendanceRecord.attendance_date == closure_date,
                    BehaviorAttendanceRecord.student_enrollment_id.in_(closure_enrollment_ids),
                ).all()
                if any(row.deleted_at or row.status == "voided" for row in closure_records):
                    raise BehaviorValidationError(
                        "Fasaxa waxaa saameeya xaadirin la tirtiray ama laga noqday. Soo celi ama dib u eeg diiwaannadaas marka hore."
                    )
                existing_closures = BehaviorAttendanceClosure.query.filter_by(
                    behavior_session_id=item.id,
                    attendance_date=closure_date,
                    status="active",
                ).order_by(BehaviorAttendanceClosure.id.asc()).all()
                closure_owners, closure_scope_conflicts = _existing_closure_coverage(
                    config, item, existing_closures, closure_levels,
                )
                if closure_scope_conflicts:
                    conflicting_ids = ", ".join(
                        f"#{entry['closure'].id}" for entry in closure_scope_conflicts
                    )
                    raise BehaviorValidationError(
                        f"Fasaxyada {conflicting_ids} waxay daboolayaan isla arday ama baaxad aan ku habboonayn. "
                        "Hubi fasallada ay khuseeyaan ka hor dib-u-habaynta."
                    )
                active_closure_ids = {closure.id for closure in existing_closures}
                if any(
                    row.behavior_attendance_closure_id
                    and (
                        row.behavior_attendance_closure_id not in active_closure_ids
                        or row.student_enrollment_id not in closure_owners
                    )
                    for row in closure_records
                ):
                    raise BehaviorValidationError(
                        "Diiwaanka taariikhdan wuxuu ku xidhan yahay fasax aan firfircoonayn ama aan daboolin ardayga. "
                        "Dib u eeg xiriirka fasaxa ka hor dib-u-habaynta."
                    )
                positive_statuses = {
                    status.key: status
                    for status in BehaviorAttendanceStatus.query.filter(
                        BehaviorAttendanceStatus.behavior_configuration_id == config.id,
                        BehaviorAttendanceStatus.key.in_(SESSION_DAILY_POSITIVE_ATTENDANCE_KEYS),
                        BehaviorAttendanceStatus.is_active.is_(True),
                    ).all()
                }
                if any(
                    key not in positive_statuses or not positive_statuses[key].contributes_to_behavior
                    for key in SESSION_DAILY_POSITIVE_ATTENDANCE_KEYS
                ):
                    raise BehaviorValidationError(
                        "Joogid, Cudurdaar iyo Fasaxid Rasmi ah waa inay firfircoon yihiin oo dhibcaha Anshaxa ku jiraan."
                    )
                present_status = positive_statuses["present"]

                old_maximum = Decimal(str(item.maximum_score))
                new_maximum = values["maximum_score"]
                scales = list(item.grade_scales)
                scale_updates = [scale for scale in scales if scale.is_active]
                ordered_scales = sorted(scale_updates, key=lambda row: (row.min_score, row.max_score, row.id))
                rescaled_bands = []
                for scale in ordered_scales:
                    old_minimum = Decimal(str(scale.min_score))
                    old_scale_maximum = Decimal(str(scale.max_score))
                    if old_minimum < 0 or old_scale_maximum < old_minimum or old_scale_maximum > old_maximum:
                        raise BehaviorValidationError(
                            f"Xadka darajada {scale.grade} kama waafaqsana wadarta xilliga hadda jirta; sax miisaanka darajooyinka ka hor isbeddelka."
                        )
                    new_minimum = (old_minimum * new_maximum / old_maximum).quantize(
                        Decimal("0.001"), rounding=ROUND_HALF_UP,
                    )
                    new_scale_maximum = (old_scale_maximum * new_maximum / old_maximum).quantize(
                        Decimal("0.001"), rounding=ROUND_HALF_UP,
                    )
                    if new_minimum > new_scale_maximum or (
                        rescaled_bands and new_minimum <= rescaled_bands[-1][1]
                    ):
                        raise BehaviorValidationError(
                            "Miisaamiddu waxay is-dulsaaraysaa xuduudaha darajooyinka. Dib u habee darajooyinka ka hor intaadan beddelin xilliga."
                        )
                    rescaled_bands.append((new_minimum, new_scale_maximum))
                before_annual_totals = _session_revision_annual_totals(config, item, old_maximum)
                after_annual_totals = _session_revision_annual_totals(config, item, new_maximum)
                all_active_attendance = BehaviorAttendanceRecord.query.filter(
                    BehaviorAttendanceRecord.behavior_session_id == item.id,
                    BehaviorAttendanceRecord.status == "active",
                    BehaviorAttendanceRecord.deleted_at.is_(None),
                ).order_by(BehaviorAttendanceRecord.id).all()
                all_active_events = BehaviorEvent.query.filter_by(
                    behavior_session_id=item.id,
                    status="active",
                ).order_by(BehaviorEvent.id).all()
                before_scores = _session_revision_score_snapshots(
                    config,
                    item,
                    closure_levels,
                    all_active_events,
                    all_active_attendance,
                )
                before = _session_revision_snapshot(item, scales, all_active_attendance)
                before["student_scores"] = before_scores
                before["annual_totals"] = {
                    key: str(value) for key, value in before_annual_totals.items()
                }
                before["closures"] = [
                    {
                        "id": closure.id,
                        "date": closure.attendance_date.isoformat(),
                        "scope_type": closure.scope_type,
                        "school_shift": closure.school_shift,
                        "academic_year_level_id": closure.academic_year_level_id,
                        "academic_year_class_id": closure.academic_year_class_id,
                        "kind": closure.closure_kind,
                        "reason": closure.reason,
                        "status": closure.status,
                    }
                    for closure in existing_closures
                ]
                points_to_update = [
                    row for row in attendance_rows
                    if (row.status_key_snapshot or "").strip().lower()
                    in SESSION_DAILY_POSITIVE_ATTENDANCE_KEYS | {SCHOOL_CLOSURE_STATUS_KEY}
                ]
                for row in points_to_update:
                    row.points_applied = values["attendance_present_weight"]
                    row.polarity = "positive"

                for scale, (new_minimum, new_scale_maximum) in zip(ordered_scales, rescaled_bands):
                    scale.min_score = new_minimum
                    scale.max_score = new_scale_maximum

                item.maximum_score = new_maximum
                item.behavior_allocation = values["behavior_allocation"]
                item.attendance_allocation = values["attendance_allocation"]
                item.attendance_present_weight = values["attendance_present_weight"]
                item.period_start_date = values["period_start_date"]
                item.period_end_date = values["period_end_date"]
                try:
                    policy = json.loads(item.attendance_policy_snapshot or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    policy = {}
                policy_weights = policy.setdefault("weights", {})
                for key in SESSION_DAILY_POSITIVE_ATTENDANCE_KEYS:
                    policy_weights[key] = str(values["attendance_present_weight"])
                item.attendance_policy_snapshot = json.dumps(policy, sort_keys=True)

                closure_by_enrollment = dict(closure_owners)
                revision_closures = list(existing_closures)
                if not existing_closures:
                    closure = BehaviorAttendanceClosure(
                        academic_year_id=config.academic_year_id,
                        behavior_configuration_id=config.id,
                        behavior_session_id=item.id,
                        attendance_date=closure_date,
                        scope_type=closure_scope,
                        school_shift=item.applicable_shift if closure_scope == "shift" else None,
                        closure_kind="holiday",
                        reason=closure_reason,
                        created_by_id=current_user.id,
                        updated_by_id=current_user.id,
                    )
                    db.session.add(closure)
                    db.session.flush()
                    revision_closures.append(closure)
                    for enrollment in closure_levels:
                        closure_by_enrollment[enrollment.id] = closure
                else:
                    uncovered_by_class = defaultdict(list)
                    for enrollment in closure_levels:
                        if enrollment.id not in closure_by_enrollment:
                            if not enrollment.academic_year_class_id:
                                raise BehaviorValidationError(
                                    "Arday aan fasal ku xidhnayn ayaa ka haray baaxadda fasaxa; dib u eeg diiwaankiisa."
                                )
                            uncovered_by_class[enrollment.academic_year_class_id].append(enrollment)
                    for class_id, class_enrollments in uncovered_by_class.items():
                        school_class = class_enrollments[0].academic_year_class
                        if not school_class:
                            raise BehaviorValidationError(
                                "Fasal ka maqan baaxadda fasaxa lama aqoonsan; dib u eeg qaab-dhismeedka fasalka."
                            )
                        closure = BehaviorAttendanceClosure(
                            academic_year_id=config.academic_year_id,
                            behavior_configuration_id=config.id,
                            behavior_session_id=item.id,
                            attendance_date=closure_date,
                            scope_type="class",
                            academic_year_level_id=school_class.academic_year_level_id,
                            academic_year_class_id=school_class.id,
                            closure_kind="holiday",
                            reason=closure_reason,
                            created_by_id=current_user.id,
                            updated_by_id=current_user.id,
                        )
                        db.session.add(closure)
                        db.session.flush()
                        revision_closures.append(closure)
                        for enrollment in class_enrollments:
                            closure_by_enrollment[enrollment.id] = closure
                closure_link_repairs = []
                for row in closure_records:
                    target_closure = closure_by_enrollment.get(row.student_enrollment_id)
                    if target_closure and row.behavior_attendance_closure_id != target_closure.id:
                        closure_link_repairs.append({
                            "attendance_record_id": row.id,
                            "student_enrollment_id": row.student_enrollment_id,
                            "student_code": row.student.student_code if row.student else None,
                            "student_name": row.student.full_name if row.student else None,
                            "academic_year_class_id": row.academic_year_class_id,
                            "from_closure_id": row.behavior_attendance_closure_id,
                            "to_closure_id": target_closure.id,
                        })
                before["closure_link_repairs"] = closure_link_repairs
                for closure in revision_closures:
                    closure.closure_kind = "holiday"
                    closure.reason = closure_reason
                    closure.updated_by_id = current_user.id
                closure_records_by_enrollment = {
                    row.student_enrollment_id: row for row in closure_records
                }
                school_now = datetime.now(SCHOOL_TIMEZONE)
                closure_points_cache = {}
                for enrollment in closure_levels:
                    points = attendance_status_points(
                        present_status,
                        enrollment.academic_year_level_id,
                        item,
                        getattr(enrollment.academic_year_class, "school_shift", None),
                        closure_points_cache,
                    )
                    closure = closure_by_enrollment.get(enrollment.id)
                    if not closure:
                        raise BehaviorValidationError(
                            f"Ardayga {enrollment.student.student_code if enrollment.student else enrollment.id} "
                            "fasax u dhigma looma helin; xogta lama kaydin."
                        )
                    record = closure_records_by_enrollment.get(enrollment.id)
                    if record is None:
                        record = BehaviorAttendanceRecord(
                            student_id=enrollment.student_id,
                            student_enrollment_id=enrollment.id,
                            behavior_configuration_id=config.id,
                            behavior_session_id=item.id,
                            academic_year_id=config.academic_year_id,
                            academic_year_level_id=enrollment.academic_year_level_id,
                            academic_year_class_id=enrollment.academic_year_class_id,
                            attendance_date=closure_date,
                            attendance_time=school_now.time().replace(microsecond=0),
                            status_id=present_status.id,
                            marked_by_id=current_user.id,
                        )
                        db.session.add(record)
                    record.status_id = present_status.id
                    record.behavior_attendance_closure_id = closure.id
                    record.status_key_snapshot = SCHOOL_CLOSURE_STATUS_KEY
                    record.status_label_snapshot = SCHOOL_CLOSURE_STATUS_LABEL
                    record.polarity = "positive"
                    record.points_applied = points
                    if record.note_is_auto_generated:
                        record.note = None
                        record.note_is_auto_generated = False
                    record.arrival_time = None
                    record.late_by_minutes = None
                    record.marked_by_id = current_user.id
                db.session.flush()
                config.annual_allocation = allocation_total(config)
                updated_attendance_rows = BehaviorAttendanceRecord.query.filter(
                    BehaviorAttendanceRecord.behavior_session_id == item.id,
                    BehaviorAttendanceRecord.attendance_date >= values["period_start_date"],
                    BehaviorAttendanceRecord.attendance_date <= values["period_end_date"],
                    BehaviorAttendanceRecord.status == "active",
                    BehaviorAttendanceRecord.deleted_at.is_(None),
                ).order_by(BehaviorAttendanceRecord.id).all()
                after = _session_revision_snapshot(item, scales, updated_attendance_rows)
                after["closure_link_repairs"] = closure_link_repairs
                after["annual_totals"] = {
                    key: str(value) for key, value in after_annual_totals.items()
                }
                after_events = BehaviorEvent.query.filter_by(
                    behavior_session_id=item.id,
                    status="active",
                ).order_by(BehaviorEvent.id).all()
                after["student_scores"] = _session_revision_score_snapshots(
                    config,
                    item,
                    closure_levels,
                    after_events,
                    updated_attendance_rows,
                )
                after["closures"] = [
                    {
                        "id": closure.id,
                        "date": closure.attendance_date.isoformat(),
                        "scope_type": closure.scope_type,
                        "school_shift": closure.school_shift,
                        "academic_year_level_id": closure.academic_year_level_id,
                        "academic_year_class_id": closure.academic_year_class_id,
                        "kind": closure.closure_kind,
                        "reason": closure.reason,
                        "status": closure.status,
                    }
                    for closure in revision_closures
                ]
                affected_attendance_ids = {row.id for row in points_to_update}
                affected_attendance_ids.update(row.id for row in closure_records if row.id)
                attendance_rows_updated = len(affected_attendance_ids) + sum(
                    1 for enrollment in closure_levels
                    if enrollment.id not in closure_records_by_enrollment
                )
                revision = BehaviorSessionRevision(
                    behavior_session_id=item.id,
                    revision_number=(
                        db.session.query(func.max(BehaviorSessionRevision.revision_number))
                        .filter_by(behavior_session_id=item.id)
                        .scalar() or 0
                    ) + 1,
                    changed_by_id=current_user.id,
                    reason=values["reason"],
                    before_snapshot=json.dumps(before, ensure_ascii=False, sort_keys=True),
                    after_snapshot=json.dumps(after, ensure_ascii=False, sort_keys=True),
                    attendance_rows_updated=attendance_rows_updated,
                    grade_scales_updated=len(scale_updates),
                )
                db.session.add(revision)
                audit(
                    "Behavior Session Revision",
                    f"Revised session {item.id} in configuration {config.id}; "
                    f"attendance rows={attendance_rows_updated}, grade scales={len(scale_updates)}, "
                    f"closure links repaired={len(closure_link_repairs)}, "
                    f"student scores={len(before_scores)}; "
                    f"old maximum={old_maximum}, new maximum={new_maximum}; reason={values['reason']}",
                )
                db.session.commit()
                flash(
                    f"Xilliga waa la dib-u-habeeyey. {attendance_rows_updated} diiwaan xaadirin ah "
                    f"iyo {len(scale_updates)} xad darajo ah ayaa la waafajiyey; "
                    f"{len(closure_link_repairs)} xiriir fasax ah ayaa la saxay; taariikhdii horena waa la diiwaangeliyey.",
                    "success",
                )
                return redirect(url_for("behavior.revise_session", session_id=item.id))

            records_in_range = BehaviorAttendanceRecord.query.filter(
                BehaviorAttendanceRecord.behavior_session_id == item.id,
                BehaviorAttendanceRecord.attendance_date >= values["period_start_date"],
                BehaviorAttendanceRecord.attendance_date <= values["period_end_date"],
                BehaviorAttendanceRecord.status == "active",
                BehaviorAttendanceRecord.deleted_at.is_(None),
            ).all()
            points_count = sum(
                1 for row in records_in_range
                if (row.status_key_snapshot or "").strip().lower()
                in SESSION_DAILY_POSITIVE_ATTENDANCE_KEYS | {SCHOOL_CLOSURE_STATUS_KEY}
            )
            outside_attendance_count = BehaviorAttendanceRecord.query.filter(
                BehaviorAttendanceRecord.behavior_session_id == item.id,
                BehaviorAttendanceRecord.status == "active",
                BehaviorAttendanceRecord.deleted_at.is_(None),
                or_(
                    BehaviorAttendanceRecord.attendance_date < values["period_start_date"],
                    BehaviorAttendanceRecord.attendance_date > values["period_end_date"],
                ),
            ).count()
            event_start = datetime.combine(values["period_start_date"], datetime.min.time())
            event_end = datetime.combine(
                values["period_end_date"] + timedelta(days=1),
                datetime.min.time(),
            )
            outside_event_count = BehaviorEvent.query.filter(
                BehaviorEvent.behavior_session_id == item.id,
                BehaviorEvent.status == "active",
                or_(BehaviorEvent.occurred_at < event_start, BehaviorEvent.occurred_at >= event_end),
            ).count()
            annual_totals = _session_revision_annual_totals(config, item, values["maximum_score"])
            preview = {
                "attendance_record_count": len(records_in_range),
                "attendance_points_updated": points_count,
                "closure_student_count": len(_closure_target_enrollments(
                    config,
                    item,
                    "shift" if (item.applicable_shift or "all") != "all" else "all",
                    school_shift=item.applicable_shift if (item.applicable_shift or "all") != "all" else None,
                )),
                "closure_existing_record_count": 0,
                "grade_scale_count": sum(1 for scale in item.grade_scales if scale.is_active),
                "event_count": BehaviorEvent.query.filter_by(behavior_session_id=item.id, status="active").count(),
                "outside_attendance_count": outside_attendance_count,
                "outside_event_count": outside_event_count,
                "closure_conflicts": 0,
                "closure_link_repair_details": [],
                "annual_totals": annual_totals,
                "expected_present_total": None,
            }
            preview_closure_date = date.fromisoformat(form_values["closure_date"])
            preview_closure_scope = "shift" if (item.applicable_shift or "all") != "all" else "all"
            preview_closure_enrollments = _closure_target_enrollments(
                config,
                item,
                preview_closure_scope,
                school_shift=item.applicable_shift if preview_closure_scope == "shift" else None,
            )
            preview_closure_ids = {enrollment.id for enrollment in preview_closure_enrollments}
            preview_existing_closures = BehaviorAttendanceClosure.query.filter_by(
                behavior_session_id=item.id,
                attendance_date=preview_closure_date,
                status="active",
            ).order_by(BehaviorAttendanceClosure.id.asc()).all()
            preview_closure_records = BehaviorAttendanceRecord.query.filter(
                BehaviorAttendanceRecord.behavior_session_id == item.id,
                BehaviorAttendanceRecord.attendance_date == preview_closure_date,
                BehaviorAttendanceRecord.student_enrollment_id.in_(preview_closure_ids or {-1}),
            ).all()
            preview["closure_existing_record_count"] = len(preview_closure_records)
            preview_closure_owners, preview_closure_scope_conflicts = _existing_closure_coverage(
                config, item, preview_existing_closures, preview_closure_enrollments,
            )
            linked_closure_ids = {
                row.behavior_attendance_closure_id
                for row in preview_closure_records
                if row.behavior_attendance_closure_id
            }
            linked_closures = {
                row.id: row
                for row in BehaviorAttendanceClosure.query.filter(
                    BehaviorAttendanceClosure.id.in_(linked_closure_ids or {-1})
                ).all()
            }
            closure_conflict_details = []
            closure_link_repair_details = []
            active_preview_closure_ids = {closure.id for closure in preview_existing_closures}
            for row in preview_closure_records:
                reasons = []
                if row.deleted_at:
                    reasons.append("Diiwaanka xaadirinta waa la tirtiray.")
                if row.status == "voided":
                    reasons.append("Diiwaanka xaadirinta waa laga noqday.")
                linked_closure = linked_closures.get(row.behavior_attendance_closure_id)
                expected_closure = preview_closure_owners.get(row.student_enrollment_id)
                if row.behavior_attendance_closure_id and not linked_closure:
                    reasons.append(
                        f"Waxa uu tixraacayaa fasax #{row.behavior_attendance_closure_id} "
                        "oo aan laga helin diiwaanka fasaxyada."
                    )
                elif (
                    row.behavior_attendance_closure_id
                    and row.behavior_attendance_closure_id not in {closure.id for closure in preview_existing_closures}
                ):
                    if linked_closure:
                        reasons.append(
                            f"Waxa uu ku xiran yahay fasax #{linked_closure.id} ({linked_closure.attendance_date}, "
                            f"baaxad: {_closure_scope_label(linked_closure)}, xaalad: {linked_closure.status})."
                        )
                elif (
                    not reasons
                    and expected_closure
                    and expected_closure.id != row.behavior_attendance_closure_id
                    and (
                        not row.behavior_attendance_closure_id
                        or row.behavior_attendance_closure_id in active_preview_closure_ids
                    )
                ):
                    closure_link_repair_details.append({
                        "record_id": row.id,
                        "student_name": row.student.full_name if row.student else "Arday aan la aqoonsan",
                        "student_code": row.student.student_code if row.student else "-",
                        "class_name": row.academic_year_class.name if row.academic_year_class else "-",
                        "from_closure_id": row.behavior_attendance_closure_id,
                        "to_closure_id": expected_closure.id,
                    })
                elif row.behavior_attendance_closure_id and not expected_closure:
                    reasons.append("Ardaygan baaxaddiisa saxda ah ee fasaxa lama aqoonsan.")
                if reasons:
                    closure_conflict_details.append({
                        "kind": "attendance",
                        "record_id": row.id,
                        "student_name": row.student.full_name if row.student else "Arday aan la aqoonsan",
                        "student_code": row.student.student_code if row.student else "-",
                        "class_name": row.academic_year_class.name if row.academic_year_class else "-",
                        "record_status": "La tirtiray" if row.deleted_at else ("Laga noqday" if row.status == "voided" else "Firfircoon"),
                        "linked_closure_id": row.behavior_attendance_closure_id,
                        "reason": " ".join(reasons),
                    })
            for conflict in preview_closure_scope_conflicts:
                existing = conflict["closure"]
                closure_conflict_details.append({
                    "kind": "closure",
                    "record_id": existing.id,
                    "student_name": "Fasax u baahan hubin",
                    "student_code": "-",
                    "class_name": _closure_scope_label(existing),
                    "record_status": existing.status,
                    "linked_closure_id": existing.id,
                    "reason": conflict["reason"],
                })
            preview["closure_conflicts"] = len(closure_conflict_details)
            preview["closure_conflict_details"] = closure_conflict_details
            preview["closure_link_repair_details"] = closure_link_repair_details
            breakpoints = _session_revision_level_days(
                config,
                item,
                values["period_start_date"],
                values["period_end_date"],
                values["attendance_present_weight"],
                values["attendance_allocation"],
            )
            preview["levels"] = breakpoints
            preview["policy_total_matches"] = all(
                item["attendance_total"] == item["allocation"] for item in breakpoints
            )
            form_values["expected_updated_at"] = item.updated_at.isoformat() if item.updated_at else ""
            form_values["expected_revision_count"] = BehaviorSessionRevision.query.filter_by(
                behavior_session_id=item.id,
            ).count()
        except (BehaviorValidationError, ValueError, IntegrityError) as exc:
            db.session.rollback()
            error = str(exc) if not isinstance(exc, IntegrityError) else "Dib-u-habaynta lama kaydin karin sababo xog-isdiiddan awgeed."

    revision_history = []
    for revision in item.revisions:
        try:
            before_snapshot = json.loads(revision.before_snapshot or "{}")
            after_snapshot = json.loads(revision.after_snapshot or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            before_snapshot, after_snapshot = {}, {}
        revision_history.append({
            "record": revision,
            "before": before_snapshot.get("session", {}),
            "after": after_snapshot.get("session", {}),
            "score_changes": [
                {"before": old_score, "after": current_score}
                for old_score in before_snapshot.get("student_scores", [])
                for current_score in [
                    next((
                        value for value in after_snapshot.get("student_scores", [])
                        if value.get("enrollment_id") == old_score.get("enrollment_id")
                    ), None)
                ]
                if current_score is not None
            ],
            "annual_before": before_snapshot.get("annual_totals", {}),
            "annual_after": after_snapshot.get("annual_totals", {}),
        })

    return render_template(
        "admin/behavior/session_revision.html",
        item=item,
        config=config,
        form_values=form_values,
        preview=preview,
        error=error,
        revision_history=revision_history,
    )


@behavior_bp.route("/session-allocation", methods=["GET"])
def session_allocation():
    """Dedicated planning view backed by the canonical session mutation route."""
    context = _behavior_context(
        request.args.get("year_id"),
        request.args.get("level_id"),
        request.args.get("config_id"),
        request.args.get("class_id"),
        request.args.get("session_id"),
    )
    config = context["config"]
    sessions = context["sessions"]
    session_views = []
    for item in sessions:
        try:
            allocation = session_allocation_projection(item)
            allocation_error = None
        except BehaviorValidationError as exc:
            allocation = None
            allocation_error = str(exc)
        session_views.append({"session": item, "allocation": allocation, "error": allocation_error})

    enrollments = _behavior_enrollments(
        config,
        context["selected_class"].id if context["selected_class"] else None,
        context["selected_level"].id if context["selected_level"] else None,
        context["selected_session"],
    ) if config else []
    requested_enrollment_id = _int(request.args.get("enrollment_id"))
    selected_enrollment = next(
        (item for item in enrollments if item.id == requested_enrollment_id),
        None,
    )
    if selected_enrollment is None and enrollments:
        selected_enrollment = enrollments[0]

    selected_allocation = None
    selected_allocation_error = None
    selected_score = None
    selected_projection = None
    selected_session = context["selected_session"]
    if selected_session:
        try:
            selected_allocation = session_allocation_projection(selected_session)
        except BehaviorValidationError as exc:
            selected_allocation_error = str(exc)
        if selected_enrollment and not selected_allocation_error:
            try:
                selected_score = calculate_session_score(
                    config,
                    selected_session,
                    selected_enrollment,
                )
                selected_projection = scoring_ledger_projection(selected_score)
            except BehaviorValidationError as exc:
                selected_allocation_error = str(exc)

    return render_template(
        "admin/behavior/session_allocation.html",
        **context,
        session_views=session_views,
        enrollments=enrollments,
        selected_enrollment=selected_enrollment,
        selected_allocation=selected_allocation,
        selected_allocation_error=selected_allocation_error,
        selected_score=selected_score,
        selected_projection=selected_projection,
        selected_exam_ref=_session_exam_value(selected_session) if selected_session else "",
    )


@behavior_bp.route("/sessions/<int:session_id>/delete", methods=["POST"])
def delete_session(session_id):
    item = db.session.get(BehaviorSession, session_id)
    config_id = request.form.get("config_id") or (item.behavior_configuration_id if item else None)
    try:
        if not item:
            raise BehaviorValidationError("Behavior session was not found")
        config = item.configuration
        ensure_configuration_editable(config)
        session_id = item.id
        session_label = item.session_label
        event_count = BehaviorEvent.query.filter_by(behavior_session_id=session_id).delete(
            synchronize_session=False
        )
        attendance_count = BehaviorAttendanceRecord.query.filter_by(
            behavior_session_id=session_id
        ).delete(synchronize_session=False)
        grade_count = BehaviorGradeScale.query.filter_by(
            behavior_session_id=session_id
        ).delete(synchronize_session=False)
        # These are bulk-deleted above; expire the collections so ORM cascades
        # do not operate on stale in-memory rows when the parent is removed.
        db.session.expire(item, ["events", "grade_scales"])
        db.session.delete(item)
        db.session.flush()
        db.session.expire(config, ["sessions"])
        config.annual_allocation = allocation_total(config)
        audit(
            "Behavior Sessions",
            f"Deleted Behavior session {session_id} ({session_label}); "
            f"removed {event_count} event(s), {attendance_count} attendance record(s), "
            f"and {grade_count} grade scale(s). Configuration categories, sub-categories, "
            "actions, and attendance settings were retained.",
        )
        db.session.commit()
        flash("Behavior session deleted.", "success")
    except (BehaviorValidationError, IntegrityError) as exc:
        db.session.rollback()
        flash(
            str(exc) if isinstance(exc, BehaviorValidationError)
            else "This Behavior session cannot be deleted because it is still in use.",
            "danger",
        )
    return redirect(url_for("behavior.sessions", config_id=config_id))


@behavior_bp.route("/categories", methods=["GET", "POST"])
def categories():
    config_id = _int(request.args.get("config_id") or request.form.get("config_id"))
    config = _selected_config(config_id, request.args.get("year_id"))
    if request.method == "POST":
        try:
            if not config:
                raise BehaviorValidationError("Select a Behavior configuration first")
            ensure_configuration_editable(config)
            name = (request.form.get("name") or "").strip()
            polarity = (request.form.get("polarity") or "").strip().lower()
            if not name or polarity not in {"positive", "negative"}:
                raise BehaviorValidationError(
                    "Category name and Positive/Negative polarity are required"
                )
            item = (
                db.session.get(BehaviorCategory, _int(request.form.get("category_id")))
                if request.form.get("category_id") else None
            )
            if item and item.behavior_configuration_id != config.id:
                raise BehaviorValidationError(
                    "Behavior category is outside the selected configuration"
                )
            item = item or BehaviorCategory(behavior_configuration_id=config.id)
            item.name = name
            item.polarity = polarity
            item.description = (request.form.get("description") or "").strip() or None
            item.sort_order = _int(request.form.get("sort_order"), 0)
            item.is_active = True  # legacy column; all saved categories are operational
            db.session.add(item)
            db.session.flush()
            audit(
                "Behavior Categories",
                f"Saved {polarity} category {item.name} for configuration {config.id}",
            )
            db.session.commit()
            flash("Behavior category saved.", "success")
            return redirect(url_for("behavior.categories", config_id=config.id))
        except (BehaviorValidationError, ValueError) as exc:
            db.session.rollback()
            flash(str(exc), "danger")
        except IntegrityError:
            db.session.rollback()
            flash(
                "A category with this name and polarity already exists in the selected configuration.",
                "danger",
            )
    years, selected_year, configurations, _ = _config_choices(
        config.academic_year_id if config else request.args.get("year_id"),
        config.id if config else None,
    )
    return render_template(
        "admin/behavior/categories.html",
        years=years,
        selected_year=selected_year,
        configurations=configurations,
        config=config,
    )


@behavior_bp.route("/taxonomy")
def taxonomy():
    """Single visual taxonomy workspace; existing mutation routes remain unchanged."""
    config_id = _int(request.args.get("config_id"))
    config = _selected_config(config_id, request.args.get("year_id"))
    years, selected_year, configurations, _ = _config_choices(
        config.academic_year_id if config else request.args.get("year_id"),
        config.id if config else None,
    )
    return render_template(
        "admin/behavior/taxonomy.html",
        years=years,
        selected_year=selected_year,
        configurations=configurations,
        config=config,
        active_tab=request.args.get("tab", "overview"),
    )


@behavior_bp.route("/categories/<int:category_id>/delete", methods=["POST"])
def delete_category(category_id):
    item = db.session.get(BehaviorCategory, category_id)
    config_id = request.form.get("config_id") or (item.behavior_configuration_id if item else None)
    try:
        if not item:
            raise BehaviorValidationError("Behavior category was not found")
        config = item.configuration
        ensure_configuration_editable(config)
        if BehaviorEvent.query.filter_by(behavior_category_id=item.id).first():
            raise BehaviorValidationError(
                "This Behavior category cannot be deleted because it has historical events."
            )
        audit("Behavior Categories", f"Deleted category {item.id}: {item.name}")
        db.session.delete(item)
        db.session.commit()
        flash("Qodobka iyo xogtiisa hoos timaadda si buuxda ayaa loo tirtiray.", "behavior-delete-success")
    except (BehaviorValidationError, IntegrityError) as exc:
        db.session.rollback()
        flash(
            str(exc) if isinstance(exc, BehaviorValidationError)
            else "This category cannot be deleted because it is still in use.",
            "danger",
        )
    return redirect(url_for("behavior.categories", config_id=config_id))


@behavior_bp.route("/actions", methods=["GET", "POST"])
def actions():
    config_id = _int(request.args.get("config_id") or request.form.get("config_id"))
    config = _selected_config(config_id, request.args.get("year_id"))
    if request.method == "POST":
        try:
            if not config:
                raise BehaviorValidationError("Select a Behavior configuration first")
            ensure_configuration_editable(config)
            category = db.session.get(
                BehaviorCategory,
                _int(request.form.get("behavior_category_id")),
            )
            if not category or category.behavior_configuration_id != config.id:
                raise BehaviorValidationError(
                    "Category does not belong to the selected Behavior configuration"
                )
            subcategory = None
            subcategory_id = _int(request.form.get("behavior_subcategory_id"))
            if subcategory_id:
                subcategory = db.session.get(BehaviorSubCategory, subcategory_id)
                if not subcategory or subcategory.behavior_category_id != category.id:
                    raise BehaviorValidationError(
                        "Sub-category does not belong to the selected Behavior category"
                    )
            item = (
                db.session.get(BehaviorAction, _int(request.form.get("action_id")))
                if request.form.get("action_id") else None
            )
            if item and item.behavior_category_id != category.id:
                raise BehaviorValidationError(
                    "Behavior action is outside the selected category"
                )
            original_behavior_type = item.behavior_type if item else None
            original_action_points = (
                decimal_value(item.points, "Action points", minimum="0.001")
                if item else None
            )
            is_update = bool(item and item.id)
            item = item or BehaviorAction(behavior_category_id=category.id)
            submitted_type = (request.form.get("behavior_type") or "short_answer").strip().lower()
            legacy_types = {"direct_action", "choice", "selection", "dropdown", "linear_scale"}
            if submitted_type in {"dropdown", "linear_scale"} and not item.id:
                raise BehaviorValidationError("Drop-down and Linear scale are no longer supported")
            if submitted_type in BEHAVIOR_RESPONSE_TYPES:
                behavior_type = storage_response_type(submitted_type)
                response_type = submitted_type
            elif submitted_type in {"direct_action", "choice", "selection"}:
                behavior_type = submitted_type
                response_type = canonical_response_type(submitted_type)
            else:
                raise BehaviorValidationError("Behavior action response type is invalid")
            item.behavior_subcategory_id = subcategory.id if subcategory else None
            item.behavior_type = behavior_type
            item.response_type = response_type
            item.response_required = request.form.get("response_required") == "1"
            item.name = (request.form.get("name") or "").strip()
            item.level_number = _int(request.form.get("level_number"), 1)
            item.points = decimal_value(
                request.form.get("points"),
                "Action points",
                minimum="0.001",
            )
            if item.id and original_action_points and item.points < original_action_points:
                historical_points = [
                    decimal_value(
                        event.response_points if event.response_points is not None else event.points_applied,
                        "Historical response points",
                        minimum="0",
                    )
                    for event in item.events
                ]
                if any(value > item.points for value in historical_points):
                    raise BehaviorValidationError(
                        "Action Maximum cannot be lowered below points already recorded in historical responses."
                    )
            item.frequency = (request.form.get("frequency") or "ad_hoc").strip().lower()
            if item.frequency not in BehaviorAction.FREQUENCY_VALUES:
                raise BehaviorValidationError("Behavior action frequency is invalid")
            item.description = (request.form.get("description") or "").strip() or None
            item.sort_order = _int(request.form.get("sort_order"), 0)
            if response_type == "rating":
                # New actions use the canonical five-point rating default; existing
                # actions may still submit their explicitly configured scale.
                item.rating_scale = _int(request.form.get("rating_scale"), 5)
                if item.rating_scale not in {5, 7, 8, 10}:
                    raise BehaviorValidationError("Rating scale must be 5, 7, 8, or 10")
            else:
                item.rating_scale = None
            item.is_active = True  # legacy column; all saved actions are operational
            if not item.name:
                raise BehaviorValidationError("Action name is required")
            choice_types = {"multiple_choice", "checkboxes"}
            choice_builder_submitted = request.form.get("choices_builder") == "1"
            choice_ids_raw = request.form.getlist("choice_id")
            choice_labels = request.form.getlist("choice_label")
            choice_points = request.form.getlist("choice_points")
            choice_descriptions = request.form.getlist("choice_description")
            if len(choice_labels) != len(choice_points) or len(choice_labels) != len(choice_descriptions):
                raise BehaviorValidationError("Each choice must include a label, points, and description field")
            choice_specs = []
            seen_labels = set()
            for index, (label_raw, points_raw, description_raw) in enumerate(
                zip(choice_labels, choice_points, choice_descriptions), start=1
            ):
                label = (label_raw or "").strip()
                points_text = (points_raw or "").strip()
                description = (description_raw or "").strip() or None
                if not label and not points_text and not description:
                    continue
                if not label:
                    raise BehaviorValidationError(f"Choice {index} requires a label")
                label_key = label.casefold()
                if label_key in seen_labels:
                    raise BehaviorValidationError("Choice labels must be unique within an action")
                seen_labels.add(label_key)
                choice_specs.append(
                    {
                        "id": _int(choice_ids_raw[index - 1]) if index <= len(choice_ids_raw) and choice_ids_raw[index - 1] else None,
                        "label": label,
                        "points": decimal_value(points_text, "Choice points", minimum="0"),
                        "description": description,
                    }
                )
            if choice_builder_submitted and response_type in choice_types and not choice_specs:
                raise BehaviorValidationError("Add at least one choice for this action type")
            if choice_specs and response_type not in choice_types:
                raise BehaviorValidationError("Response options are only valid for multiple choice or checkboxes")
            choice_total = sum((spec["points"] for spec in choice_specs), Decimal("0.000"))
            if any(spec["points"] > item.points for spec in choice_specs):
                raise BehaviorValidationError("Response option points cannot exceed the action maximum")
            if response_type == "checkboxes" and choice_total > item.points:
                raise BehaviorValidationError("Combined checkbox points cannot exceed the action maximum")
            db.session.add(item)
            db.session.flush()
            existing_choices = {choice.id: choice for choice in item.choices}
            submitted_existing_ids = {
                spec["id"] for spec in choice_specs if spec["id"] is not None
            }
            if any(choice_id not in existing_choices for choice_id in submitted_existing_ids):
                raise BehaviorValidationError("One or more choices do not belong to this action")
            if item.id and item.events:
                existing_snapshot = {
                    choice.id: (choice.label, choice.points, choice.description)
                    for choice in item.choices
                }
                submitted_snapshot = {
                    spec["id"]: (spec["label"], spec["points"], spec["description"])
                    for spec in choice_specs if spec["id"] is not None
                }
                if behavior_type != original_behavior_type or submitted_snapshot != existing_snapshot or any(
                    spec["id"] is None for spec in choice_specs
                ):
                    raise BehaviorValidationError(
                        "This action's type and choices cannot be changed after it has recorded events"
                    )
            else:
                for choice in item.choices:
                    if choice.id not in submitted_existing_ids:
                        db.session.delete(choice)
                for sort_order, spec in enumerate(choice_specs, start=1):
                    choice = existing_choices.get(spec["id"])
                    if choice is None:
                        choice = BehaviorActionChoice(behavior_action_id=item.id)
                        db.session.add(choice)
                    choice.label = spec["label"]
                    choice.points = spec["points"]
                    choice.description = spec["description"]
                    choice.sort_order = sort_order
                    choice.is_active = True
                db.session.flush()
            audit(
                "Behavior Actions",
                f"Saved action {item.name} level {item.level_number} for category {category.name}",
            )
            db.session.commit()
            flash(
                f'Ficilka "{item.name}" waa la cusboonaysiiyey.'
                if is_update
                else f'Ficilka "{item.name}" si guul leh ayaa loo kaydiyey.',
                "success",
            )
            return redirect(url_for("behavior.actions", config_id=config.id))
        except (BehaviorValidationError, ValueError) as exc:
            db.session.rollback()
            flash(f"Kaydintu way fashilantay: {exc}", "danger")
        except IntegrityError:
            db.session.rollback()
            flash(
                "Kaydintu way fashilantay: magaca iyo heerka ficilkan hore ayaa qaybta loogu isticmaalay.",
                "danger",
            )
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception(
                "Behavior action save failed for configuration %s", config_id
            )
            flash(
                "Kaydintu way fashilantay: kaydka xogtu wuu diiday isbeddelka. "
                "Fadlan mar kale isku day.",
                "danger",
            )
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "Unexpected behavior action save failure for configuration %s", config_id
            )
            flash(
                "Kaydintu way fashilantay: cilad farsamo ayaa dhacday. Fadlan mar kale isku day.",
                "danger",
            )
    years, selected_year, configurations, _ = _config_choices(
        config.academic_year_id if config else request.args.get("year_id"),
        config.id if config else None,
    )
    category_rows = config.categories if config else []
    return render_template(
        "admin/behavior/actions.html",
        years=years,
        selected_year=selected_year,
        configurations=configurations,
        config=config,
        category_rows=category_rows,
    )


@behavior_bp.route("/actions/<int:action_id>/delete", methods=["POST"])
def delete_action(action_id):
    item = db.session.get(BehaviorAction, action_id)
    config_id = request.form.get("config_id") or (
        item.category.configuration.id if item and item.category and item.category.configuration else None
    )
    try:
        if not item:
            raise BehaviorValidationError("Behavior action was not found")
        category = item.category
        config = category.configuration if category else None
        if not config:
            raise BehaviorValidationError("Behavior action configuration was not found")
        ensure_configuration_editable(config)
        if BehaviorEvent.query.filter_by(behavior_action_id=item.id).first():
            raise BehaviorValidationError(
                "This Behavior action cannot be deleted because it has historical events."
            )
        audit("Behavior Actions", f"Deleted action {item.id}: {item.name}")
        db.session.delete(item)
        db.session.commit()
        flash("Falka iyo choices-kiisa si buuxda ayaa loo tirtiray.", "behavior-delete-success")
    except (BehaviorValidationError, IntegrityError) as exc:
        db.session.rollback()
        flash(
            str(exc) if isinstance(exc, BehaviorValidationError)
            else "This action cannot be deleted because it is still in use.",
            "danger",
        )
    return redirect(url_for("behavior.actions", config_id=config_id))


@behavior_bp.route("/subcategories", methods=["GET", "POST"])
def subcategories():
    config_id = _int(request.args.get("config_id") or request.form.get("config_id"))
    config = _selected_config(config_id, request.args.get("year_id"))
    if request.method == "POST":
        try:
            if not config:
                raise BehaviorValidationError("Select a Behavior configuration first")
            ensure_configuration_editable(config)
            category = db.session.get(BehaviorCategory, _int(request.form.get("behavior_category_id")))
            if not category or category.behavior_configuration_id != config.id:
                raise BehaviorValidationError("Category does not belong to the selected Behavior configuration")
            item = db.session.get(BehaviorSubCategory, _int(request.form.get("subcategory_id"))) if request.form.get("subcategory_id") else None
            if item and item.behavior_category_id != category.id:
                raise BehaviorValidationError("Sub-category is outside the selected category")
            name = (request.form.get("name") or "").strip()
            if not name:
                raise BehaviorValidationError("Sub-category name is required")
            item = item or BehaviorSubCategory(behavior_category_id=category.id)
            item.name = name
            item.description = (request.form.get("description") or "").strip() or None
            item.sort_order = _int(request.form.get("sort_order"), 0)
            item.is_active = True
            db.session.add(item)
            db.session.commit()
            audit("Behavior Sub-categories", f"Saved sub-category {item.name} for configuration {config.id}")
            flash("Behavior sub-category saved.", "success")
            return redirect(url_for("behavior.subcategories", config_id=config.id))
        except (BehaviorValidationError, ValueError) as exc:
            db.session.rollback()
            flash(str(exc), "danger")
        except IntegrityError:
            db.session.rollback()
            flash("A sub-category with this name already exists in the selected category.", "danger")
    years, selected_year, configurations, _ = _config_choices(
        config.academic_year_id if config else request.args.get("year_id"),
        config.id if config else None,
    )
    return render_template(
        "admin/behavior/subcategories.html",
        years=years,
        selected_year=selected_year,
        configurations=configurations,
        config=config,
    )


@behavior_bp.route("/subcategories/<int:subcategory_id>/delete", methods=["POST"])
def delete_subcategory(subcategory_id):
    item = db.session.get(BehaviorSubCategory, subcategory_id)
    config_id = request.form.get("config_id") or (item.category.configuration.id if item and item.category else None)
    try:
        if not item:
            raise BehaviorValidationError("Behavior sub-category was not found")
        config = item.category.configuration if item.category else None
        ensure_configuration_editable(config)
        action_ids = [action.id for action in item.actions]
        if action_ids and BehaviorEvent.query.filter(BehaviorEvent.behavior_action_id.in_(action_ids)).first():
            raise BehaviorValidationError(
                "This Behavior sub-category cannot be deleted because one of its actions has historical events."
            )
        action_count = len(action_ids)
        db.session.delete(item)
        db.session.commit()
        flash(
            f"Qodob-hoosaadka iyo {action_count} falalkiisa si buuxda ayaa loo tirtiray.",
            "behavior-delete-success",
        )
    except (BehaviorValidationError, IntegrityError) as exc:
        db.session.rollback()
        flash(str(exc) if isinstance(exc, BehaviorValidationError) else "This sub-category is still in use.", "danger")
    return redirect(url_for("behavior.subcategories", config_id=config_id))


@behavior_bp.route("/actions/<int:action_id>/choices", methods=["POST"])
def add_action_choice(action_id):
    action = db.session.get(BehaviorAction, action_id)
    config_id = request.form.get("config_id") or (action.category.configuration.id if action and action.category else None)
    try:
        if not action or not action.category or not action.category.configuration:
            raise BehaviorValidationError("Behavior action was not found")
        config = action.category.configuration
        ensure_configuration_editable(config)
        if action.behavior_type not in {"choice", "rating", "selection"}:
            raise BehaviorValidationError("Change the action type before adding choices")
        label = (request.form.get("label") or "").strip()
        if not label:
            raise BehaviorValidationError("Choice label is required")
        choice_points = decimal_value(request.form.get("points"), "Choice points", minimum="0")
        action_points = decimal_value(action.points, "Action points", minimum="0.001")
        if choice_points > action_points:
            raise BehaviorValidationError(
                f"Choice points cannot exceed this action maximum ({action_points:g})"
            )
        item = BehaviorActionChoice(
            behavior_action_id=action.id,
            label=label,
            points=choice_points,
            description=(request.form.get("description") or "").strip() or None,
            sort_order=_int(request.form.get("sort_order"), 0),
            is_active=True,
        )
        db.session.add(item)
        db.session.commit()
        flash("Behavior action choice saved.", "success")
    except (BehaviorValidationError, ValueError) as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("This action choice label already exists.", "danger")
    return redirect(url_for("behavior.actions", config_id=config_id))


@behavior_bp.route("/actions/choices/<int:choice_id>/delete", methods=["POST"])
def delete_action_choice(choice_id):
    item = db.session.get(BehaviorActionChoice, choice_id)
    config_id = request.form.get("config_id") or (item.action.category.configuration.id if item and item.action and item.action.category else None)
    try:
        if not item or not item.action or not item.action.category:
            raise BehaviorValidationError("Behavior action choice was not found")
        config = item.action.category.configuration
        ensure_configuration_editable(config)
        if BehaviorEvent.query.filter_by(behavior_action_choice_id=item.id).first():
            raise BehaviorValidationError("This choice cannot be deleted because it is part of historical events")
        db.session.delete(item)
        db.session.commit()
        flash("Behavior action choice deleted.", "success")
    except (BehaviorValidationError, IntegrityError) as exc:
        db.session.rollback()
        flash(str(exc) if isinstance(exc, BehaviorValidationError) else "This choice is still in use.", "danger")
    return redirect(url_for("behavior.actions", config_id=config_id))


@behavior_bp.route("/students", methods=["GET", "POST"])
def students():
    config_id = request.args.get("config_id") or request.form.get("config_id")
    context = _behavior_context(
        request.args.get("year_id") or request.form.get("year_id"),
        request.args.get("level_id") or request.form.get("level_id"),
        config_id,
        request.args.get("class_id") or request.form.get("class_id"),
        request.args.get("session_id") or request.form.get("behavior_session_id"),
    )
    config = context["config"]
    if request.method == "POST":
        try:
            if not config:
                raise BehaviorValidationError("Select a Behavior configuration first")
            enrollment = db.session.get(
                StudentEnrollment,
                _int(request.form.get("student_enrollment_id")),
            )
            session = db.session.get(
                BehaviorSession,
                _int(request.form.get("behavior_session_id")),
            )
            category = db.session.get(
                BehaviorCategory,
                _int(request.form.get("behavior_category_id")),
            )
            action = db.session.get(
                BehaviorAction,
                _int(request.form.get("behavior_action_id")),
            )
            submitted_subcategory_id = _int(request.form.get("behavior_subcategory_id"))
            choice = db.session.get(
                BehaviorActionChoice,
                _int(request.form.get("behavior_action_choice_id")),
            ) if request.form.get("behavior_action_choice_id") else None
            choice_ids = []
            for raw_choice_id in request.form.getlist("behavior_action_choice_ids"):
                choice_id = _int(raw_choice_id)
                if choice_id and choice_id not in choice_ids:
                    choice_ids.append(choice_id)
            choices = [db.session.get(BehaviorActionChoice, choice_id) for choice_id in choice_ids]
            if choice and choice not in choices:
                choices.insert(0, choice)
            if not all((enrollment, session, category, action)):
                raise BehaviorValidationError(
                    "Student, session, category, and action are required"
                )
            if (submitted_subcategory_id or None) != (action.behavior_subcategory_id or None):
                raise BehaviorValidationError(
                    "Sub-category does not match the selected Behavior action"
                )
            direction = request.form.get("direction")
            idempotency_key = normalize_idempotency_key(request.form.get("idempotency_key"))
            existing = find_event_by_idempotency_key(idempotency_key)
            occurred_at = _parse_event_datetime(request.form.get("occurred_at"))
            if not existing and enrollment.id in _bulk_event_duplicates(
                config,
                session,
                category,
                action,
                occurred_at,
                [enrollment.id],
            ):
                raise BehaviorValidationError(
                    "Dhacdadan category/action-ka ah ardaygan maalintan hore ayaa loogu diiwaangeliyey. "
                    "Ka eeg timeline-ka, ama xulo ficil ama taariikh kale."
                )
            record_event(
                config,
                enrollment,
                session,
                category,
                action,
                notes=request.form.get("notes"),
                occurred_at=occurred_at,
                created_by=current_user.id,
                direction=direction,
                idempotency_key=idempotency_key,
                choice=choice,
                choices=choices,
                response_text=request.form.get("response_text"),
                rating=request.form.get("response_rating"),
            )
            if not existing:
                audit(
                    "Behavior Events",
                    f"Recorded {category.polarity} event for student {enrollment.student_id} in configuration {config.id}",
                )
            else:
                flash("Duplicate submission prevented; the original Behavior event was kept.", "info")
            db.session.commit()
            if not existing:
                flash(
                    "Behavior event recorded. Historical points were captured on the event.",
                    "success",
                )
            return redirect(url_for(
                "behavior.students",
                config_id=config.id,
                enrollment_id=enrollment.id,
                session_id=session.id,
                class_id=request.form.get("class_id") or None,
            ))
        except (BehaviorValidationError, ValueError) as exc:
            db.session.rollback()
            flash(str(exc), "danger")
    enrollments = (
        _behavior_enrollments(
            config,
            context["selected_class"].id if context["selected_class"] else None,
            context["selected_level"].id if context["selected_level"] else None,
            context["selected_session"],
        )
        if not context["scope_invalid"] else []
    )
    selected_enrollment_id = _int(request.args.get("enrollment_id") or request.form.get("student_enrollment_id"))
    requested_enrollment = (
        db.session.get(StudentEnrollment, selected_enrollment_id)
        if selected_enrollment_id else None
    )
    selected_enrollment = (
        requested_enrollment
        if requested_enrollment and any(item.id == requested_enrollment.id for item in enrollments)
        else (enrollments[0] if enrollments else None)
    )
    selected_session = context["selected_session"]
    score = (
        calculate_session_score(config, selected_session, selected_enrollment)
        if selected_enrollment and selected_session and config else None
    )
    event_rows = (
        BehaviorEvent.query.filter_by(
            behavior_configuration_id=config.id,
            student_enrollment_id=selected_enrollment.id,
            behavior_session_id=selected_session.id,
        ).order_by(BehaviorEvent.occurred_at.desc(), BehaviorEvent.id.desc()).all()
        if config and selected_enrollment and selected_session and not context["scope_invalid"] else []
    )
    board_rows = (
        _student_board_rows(
            config,
            selected_session,
            context["selected_class"].id if context["selected_class"] else None,
            context["selected_level"].id if context["selected_level"] else None,
        )
        if not context["scope_invalid"] else []
    )
    try:
        session_allocation = (
            session_allocation_projection(selected_session)
            if selected_session else None
        )
        session_allocation_error = None
    except BehaviorValidationError as exc:
        session_allocation = None
        session_allocation_error = str(exc)
    return render_template(
        "admin/behavior/students.html",
        **context,
        enrollments=enrollments,
        selected_enrollment=selected_enrollment,
        current_time=datetime.utcnow(),
        idempotency_key=token_urlsafe(24),
        score=score,
        event_rows=event_rows,
        board_rows=board_rows,
        session_allocation=session_allocation,
        session_allocation_error=session_allocation_error,
    )


@behavior_bp.route("/events/bulk/check", methods=["GET", "POST"])
def bulk_duplicate_check():
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        config = _selected_config(payload.get("config_id"), payload.get("year_id"))
        session = next((
            item for item in (config.sessions if config else [])
            if item.id == _int(payload.get("session_id"))
        ), None)
        entries = payload.get("entries")
        try:
            if not config or not session:
                raise BehaviorValidationError("Xulo maaddada iyo xilli sax ah.")
            if not isinstance(entries, list) or len(entries) > 1000:
                raise BehaviorValidationError("Liiska hubinta ardaydu sax ma aha.")
            occurred_at = _parse_event_datetime(payload.get("occurred_at"))
            validate_session_date(session, occurred_at)
            grouped_entries = defaultdict(set)
            eligible_by_id = {}
            for entry in entries:
                if not isinstance(entry, dict):
                    raise BehaviorValidationError("Faahfaahinta dhacdada ardayga sax ma aha.")
                enrollment_id = _int(entry.get("enrollment_id"))
                if enrollment_id in eligible_by_id:
                    raise BehaviorValidationError("Arday isku mid ah ayaa hubinta ku jira wax ka badan hal mar.")
                enrollment = validate_enrollment_scope(config, enrollment_id)
                if not session_applies_to_enrollment(session, enrollment):
                    raise BehaviorValidationError("Arday ayaa ka baxsan xilliga dhibcaha la doortay.")
                action = db.session.get(BehaviorAction, _int(entry.get("action_id")))
                category = db.session.get(BehaviorCategory, _int(entry.get("category_id")))
                if (
                    not category
                    or category.behavior_configuration_id != config.id
                    or not category.is_active
                    or not action
                    or action.behavior_category_id != category.id
                    or not action.is_active
                ):
                    raise BehaviorValidationError("Category ama action arday ayaa khaldan.")
                choice_signature = _submitted_choice_signature(entry, action)
                group_key = (category.id, action.id, choice_signature)
                grouped_entries[group_key].add(enrollment_id)
                eligible_by_id[enrollment_id] = enrollment

            duplicate_ids = set()
            recorded_ids = set()
            for (category_id, action_id, choice_signature), enrollment_ids in grouped_entries.items():
                category = db.session.get(BehaviorCategory, category_id)
                action = db.session.get(BehaviorAction, action_id)
                duplicate_ids.update(_bulk_event_duplicates(
                    config,
                    session,
                    category,
                    action,
                    occurred_at,
                    enrollment_ids,
                    choice_signature=choice_signature,
                ))
                recorded_ids.update(_bulk_category_recorded_students(
                    config, session, category, enrollment_ids
                ))
            return jsonify({
                "success": True,
                "recorded_enrollment_ids": sorted(recorded_ids),
                "recorded_count": len(recorded_ids),
                "duplicate_enrollment_ids": sorted(duplicate_ids),
                "duplicate_count": len(duplicate_ids),
            })
        except (BehaviorValidationError, ValueError) as exc:
            return jsonify({"success": False, "message": str(exc)}), 400
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception("Behavior bulk duplicate check database failure")
            return jsonify({
                "success": False,
                "message": "Hubinta diiwaannada way fashilantay sababo la xiriira kaydka xogta.",
            }), 500
        except Exception:
            current_app.logger.exception("Unexpected behavior bulk duplicate check failure")
            return jsonify({
                "success": False,
                "message": "Hubinta diiwaannada way fashilantay. Fadlan mar kale isku day.",
            }), 500

    config = _selected_config(request.args.get("config_id"), request.args.get("year_id"))
    session = next((
        item for item in (config.sessions if config else [])
        if item.id == _int(request.args.get("session_id"))
    ), None)
    category = db.session.get(BehaviorCategory, _int(request.args.get("category_id")))
    action = db.session.get(BehaviorAction, _int(request.args.get("action_id")))
    try:
        if not config or not session:
            raise BehaviorValidationError("Xulo maaddada iyo xilli sax ah.")
        if session.behavior_configuration_id != config.id:
            raise BehaviorValidationError("Xilligu kuma jiro maaddada la doortay.")
        if not category or category.behavior_configuration_id != config.id or not category.is_active:
            raise BehaviorValidationError("Category-ga la doortay kuma jiro maaddadan.")
        if not action or action.behavior_category_id != category.id or not action.is_active:
            raise BehaviorValidationError("Action-ku kuma jiro category-ga la doortay.")
        occurred_at = _parse_event_datetime(request.args.get("occurred_at"))
        validate_session_date(session, occurred_at)
        requested_enrollment_id = _int(request.args.get("enrollment_id"))
        if requested_enrollment_id:
            enrollment = validate_enrollment_scope(config, requested_enrollment_id)
            if not session_applies_to_enrollment(session, enrollment):
                raise BehaviorValidationError("Ardaygani kuma jiro xilliga la doortay.")
            eligible_ids = {enrollment.id}
        else:
            eligible_ids = {
                item.id for item in _behavior_enrollments(config, session=session)
            }
        duplicate_ids = _bulk_event_duplicates(
            config,
            session,
            category,
            action,
            occurred_at,
            eligible_ids,
        )
        duplicate_ids.intersection_update(eligible_ids)
        recorded_ids = _bulk_category_recorded_students(
            config,
            session,
            category,
            eligible_ids,
        )
        recorded_ids.intersection_update(eligible_ids)
        return jsonify({
            "success": True,
            "recorded_enrollment_ids": sorted(recorded_ids),
            "recorded_count": len(recorded_ids),
            "duplicate_enrollment_ids": sorted(duplicate_ids),
            "duplicate_count": len(duplicate_ids),
        })
    except (BehaviorValidationError, ValueError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Behavior bulk duplicate check database failure")
        return jsonify({
            "success": False,
            "message": "Hubinta diiwaannada way fashilantay sababo la xiriira kaydka xogta.",
        }), 500
    except Exception:
        current_app.logger.exception("Unexpected behavior bulk duplicate check failure")
        return jsonify({
            "success": False,
            "message": "Hubinta diiwaannada way fashilantay. Fadlan mar kale isku day.",
        }), 500


@behavior_bp.route("/events/bulk", methods=["GET", "POST"])
def bulk_events():
    """Record one scored Behavior event for a class or a selected roster."""
    config_id = request.args.get("config_id") or request.form.get("config_id")
    requested_config = _behavior_configuration(_int(config_id)) if config_id else None
    level_id = request.args.get("level_id") or request.form.get("level_id")
    year_id = (
        request.args.get("year_id")
        or request.form.get("year_id")
        or (requested_config.academic_year_id if requested_config else None)
    )
    session_id = request.args.get("session_id") or request.form.get("behavior_session_id")
    context = _behavior_context(
        year_id,
        level_id,
        config_id,
        None,
        session_id,
        auto_select_config=False,
    )
    config = context["config"]
    selected_session = context["selected_session"]
    # Bulk registration is configuration-wide.  A BehaviorConfiguration may
    # belong to several levels, while the shared context intentionally picks
    # one default level for other pages.  Restricting the roster to that
    # default silently hid the remaining levels after a session was selected.
    roster_level_ids = configuration_level_ids(config) if config else set()
    enrollments = (
        _behavior_enrollments(
            config,
            session=selected_session,
        )
        if config and selected_session and not context["scope_invalid"]
        else []
    )
    level_ids = roster_level_ids
    roster_levels = (
        AcademicYearLevel.query
        .filter(AcademicYearLevel.id.in_(level_ids))
        .order_by(AcademicYearLevel.sort_order, AcademicYearLevel.name, AcademicYearLevel.id)
        .all()
        if level_ids else []
    )
    roster_classes = (
        AcademicYearClass.query
        .filter(
            AcademicYearClass.academic_year_level_id.in_(level_ids),
            AcademicYearClass.is_active.is_(True),
        )
        .order_by(AcademicYearClass.sort_order, AcademicYearClass.name, AcademicYearClass.id)
        .all()
        if level_ids else []
    )
    roster_by_class = defaultdict(list)
    for enrollment in enrollments:
        roster_by_class[enrollment.academic_year_class_id].append(enrollment)
    category_ids = [category.id for category in (config.categories if config else [])]
    recorded_roster_ids = set()
    if config and selected_session and category_ids and enrollments:
        recorded_query = db.session.query(BehaviorEvent.student_enrollment_id).filter(
            BehaviorEvent.behavior_configuration_id == config.id,
            BehaviorEvent.behavior_session_id == selected_session.id,
            BehaviorEvent.behavior_category_id.in_(category_ids),
            BehaviorEvent.status == "active",
            BehaviorEvent.student_enrollment_id.in_([item.id for item in enrollments]),
        )
        recorded_query = _within_behavior_session_period(recorded_query, selected_session)
        recorded_roster_ids = {
            row[0]
            for row in recorded_query.distinct().all()
        }
    configurations = (
        BehaviorConfiguration.query
        .filter_by(academic_year_id=context["selected_year"].id)
        .options(joinedload(BehaviorConfiguration.behavior_subject))
        .order_by(BehaviorConfiguration.id.desc())
        .all()
        if context["selected_year"] else []
    )
    form_values = request.form
    bulk_error = None
    bulk_notice = None
    subcategory_names = {
        item.id: item.name
        for category in (config.categories if config else [])
        for item in category.subcategories
    }
    active_subcategory_ids = {
        item.id
        for category in (config.categories if config else [])
        for item in category.subcategories
        if item.is_active
    }
    bulk_action_catalog = [
        {
            "id": action.id,
            "name": action.name,
            "category_id": category.id,
            "category_name": category.name,
            "polarity": category.polarity,
            "subcategory_id": action.behavior_subcategory_id,
            "subcategory_name": subcategory_names.get(action.behavior_subcategory_id, ""),
            "points": str(action.points),
            "response_type": canonical_response_type(action),
            "response_required": bool(action.response_required),
            "rating_scale": action.rating_scale,
            "choices": [
                {"id": choice.id, "label": choice.label, "points": str(choice.points)}
                for choice in action.choices if choice.is_active
            ],
        }
        for category in (config.categories if config else []) if category.is_active
        for action in category.actions
        if action.is_active and (
            not action.behavior_subcategory_id
            or action.behavior_subcategory_id in active_subcategory_ids
        )
    ]
    submitted_student_specs = {}
    if request.method == "POST":
        for raw_enrollment_id in request.form.getlist("student_enrollment_ids"):
            enrollment_id = _int(raw_enrollment_id)
            if enrollment_id:
                submitted_student_specs[str(enrollment_id)] = {
                    "category_id": request.form.get(f"student_category_{enrollment_id}", ""),
                    "subcategory_id": request.form.get(f"student_subcategory_{enrollment_id}", ""),
                    "action_id": request.form.get(f"student_action_{enrollment_id}", ""),
                    "choice_id": request.form.get(f"student_choice_{enrollment_id}", ""),
                    "choice_ids": request.form.getlist(f"student_choices_{enrollment_id}"),
                    "response_text": request.form.get(f"student_response_{enrollment_id}", ""),
                    "rating": request.form.get(f"student_rating_{enrollment_id}", ""),
                }

    if request.method == "GET" and request.args.get("bulk_result") == "saved":
        created_count = max(0, _int(request.args.get("created")))
        replayed_count = max(0, _int(request.args.get("replayed")))
        if created_count:
            message = f"Dhacdada dhibcaha leh waxaa si guul leh loogu diiwaangeliyey {created_count} arday."
            if replayed_count:
                message += f" {replayed_count} diiwaan hore ayaa la aqoonsaday, mana la labanlaabin."
            bulk_notice = {"kind": "success", "title": "Diiwaangelintu way guulaysatay", "message": message}
        else:
            bulk_notice = {
                "kind": "info",
                "title": "Diiwaankii hore ayaa la aqoonsaday",
                "message": f"{replayed_count} diiwaan ayaa hore u jiray; wax cusub laguma darin.",
            }

    if request.method == "POST":
        try:
            if not config or not selected_session or context["scope_invalid"]:
                raise BehaviorValidationError("Xulo sannad-dugsiyeed, maaddada hab-dhaqanka iyo xilli sax ah.")

            raw_ids = request.form.getlist("student_enrollment_ids")
            if not raw_ids:
                raise BehaviorValidationError("Ugu yaraan hal arday xulo.")
            if len(raw_ids) > 1000:
                raise BehaviorValidationError("Hal mar ugu badnaan 1,000 arday ayaa la diiwaangelin karaa.")
            try:
                selected_ids = [int(value) for value in raw_ids]
            except (TypeError, ValueError) as exc:
                raise BehaviorValidationError("Liiska ardayda la xushay sax ma aha.") from exc
            if len(selected_ids) != len(set(selected_ids)):
                raise BehaviorValidationError("Arday isku mid ah ayaa liiska ku jira wax ka badan hal mar.")

            eligible_by_id = {item.id: item for item in enrollments}
            outside_scope = [item_id for item_id in selected_ids if item_id not in eligible_by_id]
            if outside_scope:
                raise BehaviorValidationError(
                    "Qaar ka mid ah ardayda la xushay kuma jiraan sannadka, maaddada ama xilliga la doortay. Dib u xulo liiska."
                )

            per_student_mode = request.form.get("per_student_review") == "1"
            event_specs = {}
            if per_student_mode:
                for enrollment_id in selected_ids:
                    category = db.session.get(
                        BehaviorCategory,
                        _int(request.form.get(f"student_category_{enrollment_id}")),
                    )
                    action = db.session.get(
                        BehaviorAction,
                        _int(request.form.get(f"student_action_{enrollment_id}")),
                    )
                    subcategory_id = _int(request.form.get(f"student_subcategory_{enrollment_id}"))
                    if (
                        not category or not category.is_active
                        or category.behavior_configuration_id != config.id
                        or not action or not action.is_active
                        or action.behavior_category_id != category.id
                        or (
                            action.behavior_subcategory_id
                            and (
                                not action.subcategory
                                or not action.subcategory.is_active
                                or action.subcategory.behavior_category_id != category.id
                            )
                        )
                    ):
                        raise BehaviorValidationError(
                            f"{eligible_by_id[enrollment_id].student.full_name}: xulo category iyo ficil sax ah."
                        )
                    if (subcategory_id or None) != (action.behavior_subcategory_id or None):
                        raise BehaviorValidationError(
                            f"{eligible_by_id[enrollment_id].student.full_name}: sub-category-gu lama jaanqaadayo ficilka."
                        )
                    choice_id = _int(request.form.get(f"student_choice_{enrollment_id}"))
                    choice_ids = []
                    for raw_choice_id in request.form.getlist(f"student_choices_{enrollment_id}"):
                        parsed_choice_id = _int(raw_choice_id)
                        if parsed_choice_id and parsed_choice_id not in choice_ids:
                            choice_ids.append(parsed_choice_id)
                    choice = db.session.get(BehaviorActionChoice, choice_id) if choice_id else None
                    choices = [db.session.get(BehaviorActionChoice, item_id) for item_id in choice_ids]
                    if choice and choice not in choices:
                        choices.insert(0, choice)
                    event_specs[enrollment_id] = {
                        "category": category,
                        "action": action,
                        "choice": choice,
                        "choices": choices,
                        "response_text": request.form.get(f"student_response_{enrollment_id}"),
                        "rating": request.form.get(f"student_rating_{enrollment_id}"),
                        "direction": category.polarity,
                    }
            else:
                category = db.session.get(BehaviorCategory, _int(request.form.get("behavior_category_id")))
                action = db.session.get(BehaviorAction, _int(request.form.get("behavior_action_id")))
                submitted_subcategory_id = _int(request.form.get("behavior_subcategory_id"))
                choice = (
                    db.session.get(BehaviorActionChoice, _int(request.form.get("behavior_action_choice_id")))
                    if request.form.get("behavior_action_choice_id") else None
                )
                choice_ids = []
                for raw_choice_id in request.form.getlist("behavior_action_choice_ids"):
                    choice_id = _int(raw_choice_id)
                    if choice_id and choice_id not in choice_ids:
                        choice_ids.append(choice_id)
                choices = [db.session.get(BehaviorActionChoice, choice_id) for choice_id in choice_ids]
                if choice and choice not in choices:
                    choices.insert(0, choice)
                if not category or not action:
                    raise BehaviorValidationError("Xulo category iyo action sax ah.")
                if not category.is_active or not action.is_active:
                    raise BehaviorValidationError("Category-ga ama action-ka la doortay hadda ma shaqaynayo.")
                if (submitted_subcategory_id or None) != (action.behavior_subcategory_id or None):
                    raise BehaviorValidationError("Sub-category-gu waa inuu la jaanqaadaa action-ka la doortay.")
                event_specs = {
                    enrollment_id: {
                        "category": category,
                        "action": action,
                        "choice": choice,
                        "choices": choices,
                        "response_text": request.form.get("response_text"),
                        "rating": request.form.get("response_rating"),
                        "direction": request.form.get("direction"),
                    }
                    for enrollment_id in selected_ids
                }

            idempotency_root = normalize_idempotency_key(request.form.get("idempotency_key"))
            if not idempotency_root:
                raise BehaviorValidationError("Furaha gudbinta ayaa maqan. Dib u cusboonaysii bogga oo mar kale isku day.")
            if len(idempotency_root) > 100:
                raise BehaviorValidationError("Furaha gudbinta aad buu u dheer yahay. Dib u cusboonaysii bogga oo mar kale isku day.")
            occurred_at = _parse_event_datetime(request.form.get("occurred_at"))
            event_keys = [f"bulk:{idempotency_root}:{enrollment_id}" for enrollment_id in selected_ids]
            prior_by_key = {
                event.idempotency_key: event
                for event in BehaviorEvent.query.filter(BehaviorEvent.idempotency_key.in_(event_keys)).all()
            }
            replay_ids = set()
            for enrollment_id, event_key in zip(selected_ids, event_keys):
                prior = prior_by_key.get(event_key)
                if prior:
                    spec = event_specs[enrollment_id]
                    if (
                        prior.student_enrollment_id != enrollment_id
                        or prior.behavior_configuration_id != config.id
                        or prior.behavior_session_id != selected_session.id
                        or prior.behavior_category_id != spec["category"].id
                        or prior.behavior_action_id != spec["action"].id
                        or prior.occurred_at != occurred_at
                    ):
                        raise BehaviorValidationError("Furaha gudbintan hore ayaa xog kale loogu isticmaalay. Bogga dib u cusboonaysii.")
                    replay_ids.add(enrollment_id)
            duplicate_ids = set()
            grouped_ids = defaultdict(set)
            for enrollment_id, spec in event_specs.items():
                selected_choices = spec.get("choices") or []
                choice_signature = (
                    tuple(sorted({item.id for item in selected_choices}))
                    if selected_choices else None
                )
                grouped_ids[(spec["category"].id, spec["action"].id, choice_signature)].add(enrollment_id)
            for (category_id, action_id, choice_signature), enrollment_ids in grouped_ids.items():
                duplicate_ids.update(_bulk_event_duplicates(
                    config,
                    selected_session,
                    db.session.get(BehaviorCategory, category_id),
                    db.session.get(BehaviorAction, action_id),
                    occurred_at,
                    enrollment_ids,
                    choice_signature=choice_signature,
                ))
            duplicate_ids -= replay_ids
            if duplicate_ids:
                duplicate_names = [
                    eligible_by_id[item_id].student.full_name
                    for item_id in selected_ids
                    if item_id in duplicate_ids
                ]
                shown_names = ", ".join(duplicate_names[:6])
                more_count = max(0, len(duplicate_names) - 6)
                suffix = f" iyo {more_count} kale" if more_count else ""
                raise BehaviorValidationError(
                    "Dhacdadan category/action-ka ah maalintan hore ayaa loogu diiwaangeliyey: "
                    f"{shown_names}{suffix}. Ka saar ardaydaas ama xulo dhacdo/taariikh kale."
                )
            created_count = 0
            duplicate_count = 0
            with db.session.begin_nested():
                for enrollment_id in selected_ids:
                    event_key = f"bulk:{idempotency_root}:{enrollment_id}"
                    existing = find_event_by_idempotency_key(event_key)
                    spec = event_specs[enrollment_id]
                    record_event(
                        config,
                        eligible_by_id[enrollment_id],
                        selected_session,
                        spec["category"],
                        spec["action"],
                        notes=request.form.get("notes"),
                        occurred_at=occurred_at,
                        created_by=current_user.id,
                        direction=spec["direction"],
                        idempotency_key=event_key,
                        choice=spec["choice"],
                        choices=spec["choices"],
                        response_text=spec["response_text"],
                        rating=spec["rating"],
                    )
                    if existing:
                        duplicate_count += 1
                    else:
                        created_count += 1
                if created_count:
                    audit(
                        "Behavior Events",
                        f"Bulk-recorded individualized events for {created_count} students in configuration {config.id}, session {selected_session.id}",
                    )
            db.session.commit()
            return redirect(url_for(
                "behavior.bulk_events",
                year_id=config.academic_year_id,
                config_id=config.id,
                session_id=selected_session.id,
                bulk_result="saved",
                created=created_count,
                replayed=duplicate_count,
            ))
        except (BehaviorValidationError, ValueError, IntegrityError) as exc:
            db.session.rollback()
            bulk_error = str(exc) if not isinstance(exc, IntegrityError) else "Kaydintu way fashilantay; wax dhacdo ah lama kaydin. Dib u hubi xogta oo mar kale isku day."
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception(
                "Behavior bulk event save database failure for configuration %s", config.id if config else None
            )
            bulk_error = "Kaydintu way fashilantay sababo la xiriira kaydka xogta. Fadlan mar kale isku day."
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "Unexpected behavior bulk event save failure for configuration %s", config.id if config else None
            )
            bulk_error = "Diiwaangelintu way fashilantay sababo farsamo awgood. Fadlan mar kale isku day."

    return render_template(
        "admin/behavior/bulk_events.html",
        **context,
        enrollments=enrollments,
        roster_levels=roster_levels,
        roster_classes=roster_classes,
        roster_by_class=roster_by_class,
        recorded_roster_ids=recorded_roster_ids,
        current_time=datetime.utcnow(),
        default_occurred_at=_bulk_default_occurred_at(selected_session),
        idempotency_key=token_urlsafe(24),
        bulk_error=bulk_error,
        bulk_notice=bulk_notice,
        form_values=form_values,
        bulk_action_catalog=bulk_action_catalog,
        submitted_student_specs=submitted_student_specs,
    )


@behavior_bp.route("/students/<int:enrollment_id>")
def student_detail(enrollment_id):
    config = _selected_config(request.args.get("config_id"), request.args.get("year_id"))
    if not config:
        flash("Select a Behavior configuration first.", "warning")
        return redirect(url_for("behavior.students"))
    try:
        enrollment = validate_enrollment_scope(config, enrollment_id)
    except BehaviorValidationError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("behavior.students", config_id=config.id))
    has_session_selection = request.args.get("session_id") not in (None, "")
    session_id = _int(request.args.get("session_id"))
    session = (
        next((item for item in config.sessions if item.id == session_id), None)
        if has_session_selection else None
    )
    if has_session_selection and not session:
        flash("The selected Behavior session is outside this configuration.", "danger")
        return redirect(url_for("behavior.students", config_id=config.id, enrollment_id=enrollment.id))
    session = session or next(iter(config.sessions), None)
    if not session:
        flash("No Behavior session exists for this configuration.", "warning")
        return redirect(url_for("behavior.students", config_id=config.id, enrollment_id=enrollment.id))
    try:
        validate_session_scope(
            config,
            exam_type_id=session.exam_type_id,
            exam_id=session.exam_id,
        )
    except BehaviorValidationError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("behavior.students", config_id=config.id, enrollment_id=enrollment.id))
    score = calculate_session_score(config, session, enrollment)
    grade = (
        behavior_grade_for_score(session, score["final_score"])
        if score.get("final_score") is not None else None
    )
    events = BehaviorEvent.query.filter_by(
        behavior_configuration_id=config.id,
        student_enrollment_id=enrollment.id,
        behavior_session_id=session.id,
    ).order_by(BehaviorEvent.occurred_at.desc(), BehaviorEvent.id.desc()).all()
    return render_template(
        "admin/behavior/student_detail.html",
        config=config,
        enrollment=enrollment,
        session=session,
        back_url=url_for(
            "behavior.students",
            config_id=config.id,
            session_id=session.id,
            class_id=enrollment.academic_year_class_id,
        ),
        score=score,
        grade=grade,
        events=events,
    )


@behavior_bp.route("/students/<int:enrollment_id>/report")
def student_report(enrollment_id):
    """Render the selected student's year-aware Behavior report for PDF/print."""
    config = _selected_config(request.args.get("config_id"), request.args.get("year_id"))
    if not config:
        flash("Select a Behavior configuration first.", "warning")
        return redirect(url_for("behavior.students"))
    try:
        enrollment = validate_enrollment_scope(config, enrollment_id)
    except BehaviorValidationError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("behavior.students", config_id=config.id))

    session_id = _int(request.args.get("session_id"))
    session = next((item for item in config.sessions if item.id == session_id), None)
    if not session:
        flash("The selected Behavior session is outside this configuration.", "danger")
        return redirect(url_for("behavior.students", config_id=config.id))
    linked_exam = session.exam or session.exam_type
    if not linked_exam:
        flash("This Behavior session is not linked to an examination.", "danger")
        return redirect(url_for("behavior.students", config_id=config.id, session_id=session.id))

    report = next(
        (
            item for item in get_behavior_report_data(enrollment.student, linked_exam)
            if item.get("configuration_id") == config.id and item.get("session_id") == session.id
        ),
        None,
    )
    if not report:
        flash("No Behavior report is available for this student and session.", "warning")
        return redirect(url_for("behavior.students", config_id=config.id, session_id=session.id))

    events = report.get("events", [])
    categories = build_behavior_report_categories(events)
    positive_points = sum(
        (Decimal(str(item.get("points") or 0)) for item in events if item.get("polarity") == "positive"),
        Decimal("0"),
    )
    negative_points = sum(
        (Decimal(str(item.get("points") or 0)) for item in events if item.get("polarity") == "negative"),
        Decimal("0"),
    )
    event_dates = [item.get("occurred_at") for item in events if item.get("occurred_at")]
    report.update(
        {
            "categories": categories,
            "positive_points": positive_points,
            "negative_points": negative_points,
            "net_points": positive_points - negative_points,
            "period_from": min(event_dates) if event_dates else None,
            "period_to": max(event_dates) if event_dates else None,
            "generated_on": datetime.utcnow(),
        }
    )
    report_ledger = report.get("ledger") or {}
    behavior_ledger = report_ledger.get("behavior") or {}
    session_ledger = report_ledger.get("session") or {}
    strengths = [
        item.get("action_name") or item.get("category_name")
        for item in events
        if item.get("polarity") == "positive"
    ][:5]
    improvements = [
        item.get("action_name") or item.get("category_name")
        for item in events
        if item.get("polarity") == "negative"
    ][:5]
    return render_template(
        "admin/behavior/student_report.html",
        settings=get_settings(),
        student=enrollment.student,
        enrollment=enrollment,
        config=config,
        session=session,
        report=report,
        behavior_ledger=behavior_ledger,
        session_ledger=session_ledger,
        strengths=strengths,
        improvements=improvements,
        print_mode=request.args.get("print") == "1",
        portal_read_only=request.args.get("portal_read_only") == "1",
        portal_back_url=request.args.get("portal_back_url"),
        portal_download_url=request.args.get("portal_download_url"),
    )


@behavior_bp.route("/events")
def events():
    return render_template("admin/behavior/events.html", **_event_page_data(request.args))


def _parse_event_datetime(value, fallback=None):
    value = (value or "").strip()
    if not value:
        return fallback
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise BehaviorValidationError("Event date and time is invalid") from exc


def _bulk_default_occurred_at(session):
    """Choose a valid default event time inside the selected session window."""
    now = datetime.utcnow().replace(second=0, microsecond=0)
    if not session:
        return now.strftime("%Y-%m-%dT%H:%M")
    start_date = getattr(session, "period_start_date", None)
    end_date = getattr(session, "period_end_date", None)
    target_date = now.date()
    if start_date and target_date < start_date:
        target_date = start_date
    elif end_date and target_date > end_date:
        target_date = end_date
    return datetime.combine(target_date, now.time()).strftime("%Y-%m-%dT%H:%M")


@behavior_bp.route("/events/<int:event_id>/edit", methods=["GET", "POST"])
def edit(event_id):
    event = db.session.get(BehaviorEvent, event_id)
    if not event:
        flash("Behavior event was not found", "danger")
        return redirect(url_for("behavior.events"))
    config = validate_behavior_configuration(event.configuration)
    if request.method == "POST":
        try:
            session = db.session.get(BehaviorSession, _int(request.form.get("behavior_session_id")))
            category = db.session.get(BehaviorCategory, _int(request.form.get("behavior_category_id")))
            action = db.session.get(BehaviorAction, _int(request.form.get("behavior_action_id")))
            submitted_subcategory_id = _int(request.form.get("behavior_subcategory_id"))
            choice = db.session.get(
                BehaviorActionChoice,
                _int(request.form.get("behavior_action_choice_id")),
            ) if request.form.get("behavior_action_choice_id") else None
            choice_ids = []
            for raw_choice_id in request.form.getlist("behavior_action_choice_ids"):
                choice_id = _int(raw_choice_id)
                if choice_id and choice_id not in choice_ids:
                    choice_ids.append(choice_id)
            choices = [db.session.get(BehaviorActionChoice, choice_id) for choice_id in choice_ids]
            if choice and choice not in choices:
                choices.insert(0, choice)
            if not choices and not choice and action and action.id == event.behavior_action_id and (event.response_snapshot or event.behavior_action_choice_id):
                try:
                    snapshot = json.loads(event.response_snapshot or "{}")
                    saved_ids = [int(item["id"]) for item in snapshot.get("selected_options", []) if item.get("id")]
                    if not saved_ids and event.behavior_action_choice_id:
                        saved_ids = [event.behavior_action_choice_id]
                    choices = [db.session.get(BehaviorActionChoice, choice_id) for choice_id in saved_ids]
                    choices = [item for item in choices if item is not None]
                except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                    choices = []
            if not all((session, category, action)):
                raise BehaviorValidationError("Session, category, and action are required")
            if (submitted_subcategory_id or None) != (action.behavior_subcategory_id or None):
                raise BehaviorValidationError(
                    "Sub-category does not match the selected Behavior action"
                )
            response_text = request.form.get("response_text") if "response_text" in request.form else event.response_text
            response_rating = request.form.get("response_rating") if "response_rating" in request.form else event.response_rating
            _, old_values, new_values = edit_event(
                event,
                config,
                event.student_enrollment,
                session,
                category,
                action,
                direction=request.form.get("direction"),
                occurred_at=_parse_event_datetime(request.form.get("occurred_at"), event.occurred_at),
                notes=request.form.get("notes"),
                reason=request.form.get("reason"),
                choice=choice,
                choices=choices,
                response_text=response_text,
                rating=response_rating,
            )
            audit(
                "Behavior Events",
                f"Edited Behavior event {event.id}; old={json.dumps(old_values, default=str, sort_keys=True)}; new={json.dumps(new_values, default=str, sort_keys=True)}",
            )
            db.session.commit()
            flash("Behavior event updated and the old/new values were audited.", "success")
            return redirect(url_for("behavior.events", config_id=config.id))
        except (BehaviorValidationError, ValueError) as exc:
            db.session.rollback()
            flash(str(exc), "danger")
        except IntegrityError:
            db.session.rollback()
            flash("The Behavior event could not be updated because of a data conflict.", "danger")
    return render_template(
        "admin/behavior/edit.html",
        event=event,
        config=config,
        sessions=list(config.sessions),
        categories=list(config.categories),
        actions=[item for category in config.categories for item in category.actions],
    )


@behavior_bp.route("/events/<int:event_id>")
def event_detail(event_id):
    event = db.session.get(BehaviorEvent, event_id)
    if not event:
        flash("Behavior event was not found.", "danger")
        return redirect(url_for("behavior.events"))
    configuration = validate_behavior_configuration(event.configuration)
    timeline_url = (
        url_for(
            "behavior.student_detail",
            enrollment_id=event.student_enrollment_id,
            config_id=event.behavior_configuration_id,
            session_id=event.behavior_session_id,
        )
        if event.student_enrollment_id and event.behavior_session_id
        else url_for("behavior.events", config_id=event.behavior_configuration_id)
    )
    return render_template(
        "admin/behavior/event_detail.html",
        event=event,
        config=configuration,
        selected_year=configuration.academic_year,
        selected_level=configuration.academic_year_level,
        timeline_url=timeline_url,
    )


@behavior_bp.route("/events/<int:event_id>/void", methods=["POST"])
def void(event_id):
    event = db.session.get(BehaviorEvent, event_id)
    try:
        if not event:
            raise BehaviorValidationError("Behavior event was not found")
        void_event(event, current_user.id, request.form.get("reason"))
        audit("Behavior Events", f"Voided Behavior event {event.id}")
        db.session.commit()
        flash("Dhacdada waa laga noqday; diiwaankeedii taariikheedna waa la hayaa.", "success")
    except BehaviorValidationError as exc:
        db.session.rollback()
        if _wants_json_response():
            return jsonify({"ok": False, "message": str(exc)}), 400
        flash(str(exc), "danger")
    config_id = request.form.get("config_id") or (event.behavior_configuration_id if event else None)
    return redirect(url_for("behavior.events", config_id=config_id))


@behavior_bp.route("/events/<int:event_id>/restore", methods=["POST"])
def restore(event_id):
    event = db.session.get(BehaviorEvent, event_id)
    try:
        if not event:
            raise BehaviorValidationError("Behavior event was not found")
        restore_event(event)
        audit("Behavior Events", f"Restored Behavior event {event.id}")
        db.session.commit()
        flash("Behavior event restored and included in the current score.", "success")
    except BehaviorValidationError as exc:
        db.session.rollback()
        if _wants_json_response():
            return jsonify({"ok": False, "message": str(exc)}), 400
        flash(str(exc), "danger")
    config_id = request.form.get("config_id") or (event.behavior_configuration_id if event else None)
    return redirect(url_for("behavior.events", config_id=config_id))


@behavior_bp.route("/history")
def history():
    return render_template("admin/behavior/history.html", **_event_page_data(request.args))


@behavior_bp.route("/audit")
def audit_history():
    from .models import AuditLog

    rows = AuditLog.query.filter(
        AuditLog.action.like("Behavior%")
    ).order_by(AuditLog.created_at.desc()).limit(500).all()
    return render_template(
        "admin/behavior/audit.html",
        rows=rows,
        config=None,
        selected_year=None,
        selected_level=None,
    )


def _serialize_attendance_record(item):
    key = (item.status_key_snapshot or "").strip().lower() or "unknown"
    record_note = (
        auto_attendance_note(item.student.full_name, key, item.student.gender)
        if item.note_is_auto_generated
        else item.note or ""
    )
    return {
        "date": item.attendance_date.isoformat(),
        "date_display": item.attendance_date.strftime("%B %d, %Y"),
        "student": item.student.full_name,
        "mother": item.student.mother_name or "-",
        "student_code": item.student.student_code,
        "class_name": item.academic_year_class.name if item.academic_year_class else "-",
        "photo_path": item.student.photo_path or "",
        "photo_url": (
            item.student.photo_path
            if (item.student.photo_path or "").startswith(("http://", "https://", "data:"))
            else url_for("static", filename=item.student.photo_path)
            if item.student.photo_path
            else ""
        ),
        "status": attendance_status_label(key, item.status_label_snapshot),
        "status_key": key,
        "record_id": item.id,
        "closure_id": item.behavior_attendance_closure_id,
        "is_school_closure": bool(item.behavior_attendance_closure_id),
        "record_status": "deleted" if item.deleted_at else (item.status or "active"),
        "void_reason": item.void_reason or "",
        "voided_by": item.voider.username if item.voider else "",
        "voided_at": item.voided_at.isoformat() if item.voided_at else "",
        "deletion_reason": item.deletion_reason or "",
        "deleted_by": item.deleter.username if item.deleter else "",
        "deleted_at": item.deleted_at.isoformat() if item.deleted_at else "",
        "edit_url": url_for("behavior.edit_attendance", record_id=item.id),
        "status_id": item.status_id,
        "void_url": url_for("behavior.void_attendance", record_id=item.id),
        "restore_url": url_for("behavior.restore_attendance", record_id=item.id),
        "delete_url": url_for("behavior.delete_attendance", record_id=item.id),
        "arrival_time": item.arrival_time.strftime("%I:%M %p").lstrip("0") if item.arrival_time else "",
        "attendance_time": item.attendance_time.strftime("%I:%M %p").lstrip("0") if item.attendance_time else "",
        "late_by_minutes": item.late_by_minutes,
        "points": str(item.points_applied or 0),
        "polarity": item.polarity,
        "note": record_note,
    }


def _serialize_attendance_deletion(item):
    return {
        "date": item.attendance_date.isoformat(),
        "date_display": item.attendance_date.strftime("%B %d, %Y"),
        "student": item.student_name,
        "mother": item.mother_name or "-",
        "student_code": item.student_code,
        "class_name": item.class_name or "-",
        "photo_path": "",
        "photo_url": "",
        "status": item.status_label,
        "status_key": item.status_key,
        "closure_id": None,
        "is_school_closure": item.status_key == SCHOOL_CLOSURE_STATUS_KEY,
        "record_id": item.original_record_id,
        "record_status": "deleted",
        "void_reason": item.void_reason or "",
        "deletion_reason": item.deletion_reason,
        "deleted_by": item.deleted_by_username,
        "deleted_at": item.deleted_at.isoformat() if item.deleted_at else "",
        "arrival_time": item.arrival_time.strftime("%I:%M %p").lstrip("0") if item.arrival_time else "",
        "attendance_time": item.attendance_time.strftime("%I:%M %p").lstrip("0") if item.attendance_time else "",
        "late_by_minutes": item.late_by_minutes,
        "points": str(item.points_applied or 0),
        "polarity": item.polarity,
        "note": item.note or "",
    }


def _attendance_history_query(config, selected_session, selected_level, selected_class, state, query, date_from, date_to):
    """Build database-filtered Attendance history queries for the selected scope."""
    level_ids = configuration_level_ids(config)
    enrollment_query = BehaviorAttendanceRecord.query.join(
        StudentEnrollment,
        StudentEnrollment.id == BehaviorAttendanceRecord.student_enrollment_id,
    ).join(
        AcademicYearClass,
        AcademicYearClass.id == StudentEnrollment.academic_year_class_id,
    ).join(
        Student,
        Student.id == BehaviorAttendanceRecord.student_id,
    ).filter(
        BehaviorAttendanceRecord.behavior_configuration_id == config.id,
        BehaviorAttendanceRecord.behavior_session_id == selected_session.id,
        StudentEnrollment.academic_year_id == config.academic_year_id,
        StudentEnrollment.academic_year_level_id.in_(level_ids or {-1}),
        StudentEnrollment.status.in_(("active", "completed")),
    )
    if selected_level:
        enrollment_query = enrollment_query.filter(
            StudentEnrollment.academic_year_level_id == selected_level.id
        )
    if selected_class:
        enrollment_query = enrollment_query.filter(
            StudentEnrollment.academic_year_class_id == selected_class.id
        )
    shift = (getattr(selected_session, "applicable_shift", None) or "all").strip().lower()
    if shift != "all":
        enrollment_query = enrollment_query.filter(AcademicYearClass.school_shift == shift)
    if query:
        pattern = f"%{query}%"
        enrollment_query = enrollment_query.filter(
            or_(
                Student.full_name.ilike(pattern),
                Student.mother_name.ilike(pattern),
                Student.student_code.ilike(pattern),
            )
        )
    if date_from:
        enrollment_query = enrollment_query.filter(BehaviorAttendanceRecord.attendance_date >= date_from)
    if date_to:
        enrollment_query = enrollment_query.filter(BehaviorAttendanceRecord.attendance_date <= date_to)

    if state == "deleted":
        records = enrollment_query.filter(BehaviorAttendanceRecord.deleted_at.isnot(None))
    else:
        records = enrollment_query.filter(BehaviorAttendanceRecord.deleted_at.is_(None))
        if state in {"active", "voided"}:
            records = records.filter(BehaviorAttendanceRecord.status == state)

    deletions = None
    if state == "deleted":
        deletions = BehaviorAttendanceDeletion.query.join(
            StudentEnrollment,
            StudentEnrollment.id == BehaviorAttendanceDeletion.student_enrollment_id,
        ).join(
            AcademicYearClass,
            AcademicYearClass.id == StudentEnrollment.academic_year_class_id,
        ).filter(
            BehaviorAttendanceDeletion.behavior_configuration_id == config.id,
            BehaviorAttendanceDeletion.behavior_session_id == selected_session.id,
            BehaviorAttendanceDeletion.academic_year_id == config.academic_year_id,
            StudentEnrollment.academic_year_id == config.academic_year_id,
            StudentEnrollment.academic_year_level_id.in_(level_ids or {-1}),
            StudentEnrollment.status.in_(("active", "completed")),
        )
        if selected_level:
            deletions = deletions.filter(
                BehaviorAttendanceDeletion.academic_year_level_id == selected_level.id
            )
        if selected_class:
            deletions = deletions.filter(
                BehaviorAttendanceDeletion.academic_year_class_id == selected_class.id
            )
        if shift != "all":
            deletions = deletions.filter(AcademicYearClass.school_shift == shift)
        if query:
            pattern = f"%{query}%"
            deletions = deletions.filter(
                or_(
                    BehaviorAttendanceDeletion.student_name.ilike(pattern),
                    BehaviorAttendanceDeletion.mother_name.ilike(pattern),
                    BehaviorAttendanceDeletion.student_code.ilike(pattern),
                )
            )
        if date_from:
            deletions = deletions.filter(BehaviorAttendanceDeletion.attendance_date >= date_from)
        if date_to:
            deletions = deletions.filter(BehaviorAttendanceDeletion.attendance_date <= date_to)
    return records, deletions


def _attendance_record_rows(config, selected_session, selected_level, selected_class, state, query, date_from, date_to, page, page_size):
    """Fetch one bounded, fully-filtered page of Attendance history."""
    if not config or not selected_session:
        return [], 0
    record_query, deletion_query = _attendance_history_query(
        config, selected_session, selected_level, selected_class, state, query, date_from, date_to
    )
    record_count = record_query.count()
    deletion_count = deletion_query.count() if deletion_query is not None else 0
    total = record_count + deletion_count

    if deletion_query is None:
        records = record_query.options(
            joinedload(BehaviorAttendanceRecord.student),
            joinedload(BehaviorAttendanceRecord.academic_year_class),
            joinedload(BehaviorAttendanceRecord.voider),
            joinedload(BehaviorAttendanceRecord.deleter),
        ).order_by(
            BehaviorAttendanceRecord.attendance_date.desc(),
            BehaviorAttendanceRecord.id.desc(),
        ).offset((page - 1) * page_size).limit(page_size).all()
        return [_serialize_attendance_record(item) for item in records], total

    record_keys = record_query.with_entities(
        literal("record").label("source"),
        BehaviorAttendanceRecord.id.label("row_id"),
        BehaviorAttendanceRecord.attendance_date.label("row_date"),
    )
    deletion_keys = deletion_query.with_entities(
        literal("deletion").label("source"),
        BehaviorAttendanceDeletion.id.label("row_id"),
        BehaviorAttendanceDeletion.attendance_date.label("row_date"),
    )
    keys = record_keys.union_all(deletion_keys).subquery()
    page_keys = db.session.query(keys.c.source, keys.c.row_id).order_by(
        keys.c.row_date.desc(), keys.c.row_id.desc(), keys.c.source.desc()
    ).offset((page - 1) * page_size).limit(page_size).all()
    record_ids = [item.row_id for item in page_keys if item.source == "record"]
    deletion_ids = [item.row_id for item in page_keys if item.source == "deletion"]
    records_by_id = {
        item.id: item for item in BehaviorAttendanceRecord.query.filter(
            BehaviorAttendanceRecord.id.in_(record_ids or {-1})
        ).options(
            joinedload(BehaviorAttendanceRecord.student),
            joinedload(BehaviorAttendanceRecord.academic_year_class),
            joinedload(BehaviorAttendanceRecord.voider),
            joinedload(BehaviorAttendanceRecord.deleter),
        ).all()
    }
    deletions_by_id = {
        item.id: item for item in BehaviorAttendanceDeletion.query.filter(
            BehaviorAttendanceDeletion.id.in_(deletion_ids or {-1})
        ).all()
    }
    rows = []
    for key in page_keys:
        item = records_by_id.get(key.row_id) if key.source == "record" else deletions_by_id.get(key.row_id)
        if item is not None:
            rows.append(
                _serialize_attendance_record(item)
                if key.source == "record" else _serialize_attendance_deletion(item)
            )
    return rows, total


def _attendance_scope_options(context):
    """Return compact option data for the Records sheet's server-side filters."""
    def config_label(item):
        subject = getattr(getattr(item, "behavior_subject", None), "name", "Behavior")
        return f"{subject} · {item.id}"

    return {
        "years": [{"id": item.id, "label": item.name} for item in context["years"]],
        "levels": [{"id": item.id, "label": item.name} for item in context["levels"]],
        "classes": [{"id": item.id, "label": item.name} for item in context["classes"]],
        "configurations": [{"id": item.id, "label": config_label(item)} for item in context["configurations"]],
        "sessions": [
            {"id": item.id, "label": item.session_label, "maximum": str(item.maximum_score)}
            for item in context["sessions"]
        ],
    }


@behavior_bp.route("/attendance/records", methods=["GET"])
def attendance_records_api():
    """Return filtered Attendance history without loading the full page."""
    context = _behavior_context(
        request.args.get("year_id"),
        request.args.get("level_id"),
        request.args.get("config_id"),
        request.args.get("class_id"),
        request.args.get("session_id"),
    )
    # A stale session may no longer apply after changing the class/shift.
    # Re-resolve only that dependent choice; never silently switch config.
    if context["scope_invalid"]:
        context = _behavior_context(
            request.args.get("year_id"),
            request.args.get("level_id"),
            request.args.get("config_id"),
            request.args.get("class_id"),
            None,
        )
    if context["scope_invalid"] or not context["config"] or not context["selected_session"]:
        return jsonify({"ok": False, "message": "Dooro scope sax ah", "rows": []}), 400
    state = (request.args.get("state") or "active").strip().lower()
    if state not in {"active", "voided", "all", "deleted"}:
        state = "active"
    query = (request.args.get("q") or "").strip().lower()
    try:
        date_from = date.fromisoformat(request.args["date_from"]) if request.args.get("date_from") else None
        date_to = date.fromisoformat(request.args["date_to"]) if request.args.get("date_to") else None
    except ValueError:
        return jsonify({"ok": False, "message": "Taariikhda shaandhaynta sax ma aha", "rows": []}), 400
    page = max(1, min(_int(request.args.get("page"), 1) or 1, 100000))
    page_size = max(1, min(_int(request.args.get("page_size"), 50) or 50, 100))
    rows, total = _attendance_record_rows(
        context["config"],
        context["selected_session"],
        context["selected_level"],
        context["selected_class"],
        state,
        query,
        date_from,
        date_to,
        page,
        page_size,
    )
    total_pages = max(1, (total + page_size - 1) // page_size)
    if page > total_pages:
        page = total_pages
        rows, total = _attendance_record_rows(
            context["config"], context["selected_session"], context["selected_level"],
            context["selected_class"], state, query, date_from, date_to, page, page_size,
        )
    return jsonify({
        "ok": True,
        "rows": rows,
        "count": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "options": _attendance_scope_options(context),
        "selected": {
            "year_id": context["selected_year"].id if context["selected_year"] else None,
            "level_id": context["selected_level"].id if context["selected_level"] else None,
            "class_id": context["selected_class"].id if context["selected_class"] else None,
            "config_id": context["config"].id,
            "session_id": context["selected_session"].id,
        },
    })


@behavior_bp.route("/attendance", methods=["GET", "POST"])
def attendance():
    """Daily Behavior attendance, deliberately separate from exam-hall attendance."""
    def scope_value(name):
        if request.method == "POST" and name in request.form:
            return request.form.get(name)
        return request.args.get(name) or request.form.get(name)

    context = _behavior_context(
        scope_value("year_id"),
        scope_value("level_id"),
        scope_value("config_id"),
        scope_value("class_id"),
        scope_value("session_id"),
        latest_active_session=True,
    )
    # A blank class means "all classes" within the selected academic level.
    # The level remains mandatory for the roster and its points/day settings,
    # so this never combines students or marks from different levels.
    scope_invalid = context["scope_invalid"]
    config = context["config"]
    selected_session = context["selected_session"]
    requested_settings_shift = (scope_value("school_shift") or "").strip().lower()
    session_shift = (getattr(selected_session, "applicable_shift", None) or "all").strip().lower()
    if session_shift in ATTENDANCE_SHIFTS:
        settings_shift = session_shift
    elif context["selected_class"]:
        settings_shift = context["selected_class"].school_shift
        if settings_shift not in ATTENDANCE_SHIFTS:
            settings_shift = None
    else:
        settings_shift = requested_settings_shift if requested_settings_shift in ATTENDANCE_SHIFTS else None
    attendance_view = request.args.get("attendance_view", "")
    raw_date = request.args.get("attendance_date") or request.form.get("attendance_date")
    school_now = datetime.now(SCHOOL_TIMEZONE)
    try:
        attendance_date = date.fromisoformat(raw_date) if raw_date else school_now.date()
    except ValueError:
        attendance_date = school_now.date()
        flash("Attendance date was invalid; today's date was selected.", "warning")
    raw_time = request.args.get("attendance_time") or request.form.get("attendance_time")
    try:
        attendance_time = _parse_time(raw_time) if raw_time else school_now.time().replace(second=0, microsecond=0)
    except ValueError:
        attendance_time = school_now.time().replace(second=0, microsecond=0)
        flash("Attendance time was invalid; the current time was selected.", "warning")

    if config:
        try:
            before_statuses = BehaviorAttendanceStatus.query.filter_by(
                behavior_configuration_id=config.id
            ).count()
            selected_level_id = context["selected_level"].id
            before_days = AcademicYearLevelAttendanceDay.query.filter_by(
                academic_year_level_id=selected_level_id
            ).count()
            before_shift_days = AcademicYearLevelShiftAttendanceDay.query.filter_by(
                academic_year_level_id=selected_level_id,
                school_shift=settings_shift,
            ).count() if settings_shift else 0
            before_shift_points = BehaviorAttendanceStatusShiftLevel.query.filter_by(
                behavior_configuration_id=config.id,
                academic_year_level_id=selected_level_id,
                school_shift=settings_shift,
            ).count() if settings_shift else 0
            ensure_attendance_defaults(config, selected_level_id)
            if settings_shift:
                ensure_shift_attendance_days(config, selected_level_id, settings_shift)
                ensure_status_level_points(config, selected_level_id, settings_shift)
            after_statuses = BehaviorAttendanceStatus.query.filter_by(
                behavior_configuration_id=config.id
            ).count()
            after_days = AcademicYearLevelAttendanceDay.query.filter_by(
                academic_year_level_id=selected_level_id
            ).count()
            after_shift_days = AcademicYearLevelShiftAttendanceDay.query.filter_by(
                academic_year_level_id=selected_level_id,
                school_shift=settings_shift,
            ).count() if settings_shift else 0
            after_shift_points = BehaviorAttendanceStatusShiftLevel.query.filter_by(
                behavior_configuration_id=config.id,
                academic_year_level_id=selected_level_id,
                school_shift=settings_shift,
            ).count() if settings_shift else 0
            if (
                after_statuses != before_statuses
                or after_days != before_days
                or after_shift_days != before_shift_days
                or after_shift_points != before_shift_points
            ):
                db.session.commit()
            db.session.expire(config, ["attendance_statuses", "attendance_days"])
        except BehaviorValidationError as exc:
            db.session.rollback()
            flash(str(exc), "danger")

    if request.method == "POST":
        try:
            if (
                request.form.get("action") in {"save_all", "generate", "closure_create"}
                and not request.form.get("session_id")
            ):
                raise BehaviorValidationError("Dooro fadhiga xaadirinta si cad ka hor inta aan wax la kaydin.")
            if not config or scope_invalid:
                raise BehaviorValidationError("Select a valid year-aware Behavior scope first")
            if not selected_session:
                raise BehaviorValidationError("Select an Exam Type session first")
            action = request.form.get("action")
            if action == "closure_create":
                closure_date = date.fromisoformat(request.form.get("closure_date") or "")
                validate_session_date(selected_session, closure_date)
                scope_type = (request.form.get("scope_type") or "").strip().lower()
                school_shift = (request.form.get("school_shift") or "").strip().lower() or None
                level_id = _int(request.form.get("closure_level_id"))
                class_id = _int(request.form.get("closure_class_id"))
                closure_kind = (request.form.get("closure_kind") or "").strip().lower()
                reason = (request.form.get("closure_reason") or "").strip()
                year_bounds = _academic_year_bounds(config.academic_year.name)
                if year_bounds and not year_bounds[0] <= closure_date.year <= year_bounds[1]:
                    raise BehaviorValidationError("Taariikhda fasaxu waa inay ku jirtaa sannad-dugsiyeedka la doortay.")
                if closure_kind not in {"holiday", "emergency", "special", "other"}:
                    raise BehaviorValidationError("Dooro nooca fasaxa.")
                if not reason or len(reason) > 255:
                    raise BehaviorValidationError("Sababta fasaxa waa waajib, ugu badnaanna waa 255 xaraf.")
                targets = _closure_target_enrollments(
                    config, selected_session, scope_type,
                    school_shift=school_shift, level_id=level_id, class_id=class_id,
                )
                ensure_attendance_defaults(config)
                closure_active_days = {}
                eligible = []
                for enrollment in targets:
                    shift = getattr(enrollment.academic_year_class, "school_shift", None)
                    schedule_key = (enrollment.academic_year_level_id, shift)
                    if schedule_key not in closure_active_days:
                        closure_active_days[schedule_key] = {
                            day.weekday
                            for day in attendance_days(
                                config,
                                academic_year_level_id=enrollment.academic_year_level_id,
                                school_shift=shift,
                            )
                            if day.is_active
                        }
                    if closure_date.weekday() in closure_active_days[schedule_key]:
                        eligible.append(enrollment)
                if not eligible:
                    raise BehaviorValidationError("Ma jiro arday ku jira fasal/level shaqaynaya maalintan iyo session-kan.")
                enrollment_ids = [item.id for item in eligible]
                conflicts = BehaviorAttendanceRecord.query.filter(
                    BehaviorAttendanceRecord.behavior_configuration_id == config.id,
                    BehaviorAttendanceRecord.behavior_session_id == selected_session.id,
                    BehaviorAttendanceRecord.attendance_date == closure_date,
                    BehaviorAttendanceRecord.student_enrollment_id.in_(enrollment_ids),
                ).count()
                if conflicts:
                    raise BehaviorValidationError(
                        f"Fasaxa lama diiwaangelin: {conflicts} arday waxay taariikhdan hore ugu leeyihiin xaadirin. "
                        "Xogtii hore lama beddelin; sax/ka saar calaamadahaas marka hore."
                    )
                prior_attendance_by_enrollment = defaultdict(list)
                for item in BehaviorAttendanceRecord.query.filter(
                    BehaviorAttendanceRecord.behavior_configuration_id == config.id,
                    BehaviorAttendanceRecord.behavior_session_id == selected_session.id,
                    BehaviorAttendanceRecord.student_enrollment_id.in_(enrollment_ids),
                ).all():
                    prior_attendance_by_enrollment[item.student_enrollment_id].append(item)
                mark_eligible = []
                capped_count = 0
                for enrollment in eligible:
                    if attendance_allocation_reached(
                        config,
                        selected_session,
                        enrollment,
                        prior_attendance_by_enrollment.get(enrollment.id, []),
                    ):
                        capped_count += 1
                    else:
                        mark_eligible.append(enrollment)
                present_by_level_shift = {}
                present = BehaviorAttendanceStatus.query.filter_by(
                    behavior_configuration_id=config.id, key="present", is_active=True,
                ).first()
                for enrollment in mark_eligible:
                    level_id_for_student = enrollment.academic_year_level_id
                    student_shift = getattr(enrollment.academic_year_class, "school_shift", None)
                    cache_key = (level_id_for_student, student_shift)
                    if cache_key not in present_by_level_shift:
                        ensure_status_level_points(config, level_id_for_student, student_shift)
                        points = attendance_status_points(
                            present,
                            level_id_for_student,
                            selected_session,
                            student_shift,
                        )
                        if not present or not present.contributes_to_behavior or present.polarity != "positive":
                            raise BehaviorValidationError(
                                "Dhibcaha Joogid waa inay active yihiin oo positive noqdaan si fasaxu u helo dhibcaha saxda ah."
                            )
                        present_by_level_shift[cache_key] = (present, points)
                capture_attendance_session_policy(config, selected_session)
                closure = BehaviorAttendanceClosure(
                    academic_year_id=config.academic_year_id,
                    behavior_configuration_id=config.id,
                    behavior_session_id=selected_session.id,
                    attendance_date=closure_date,
                    scope_type=scope_type,
                    school_shift=school_shift if scope_type == "shift" else None,
                    academic_year_level_id=level_id if scope_type == "level" else (
                        eligible[0].academic_year_level_id if scope_type == "class" else None
                    ),
                    academic_year_class_id=class_id if scope_type == "class" else None,
                    closure_kind=closure_kind,
                    reason=reason,
                    created_by_id=current_user.id,
                    updated_by_id=current_user.id,
                )
                db.session.add(closure)
                db.session.flush()
                for enrollment in mark_eligible:
                    present, points = present_by_level_shift[
                        (
                            enrollment.academic_year_level_id,
                            getattr(enrollment.academic_year_class, "school_shift", None),
                        )
                    ]
                    validate_attendance_ledger_capacity(config, selected_session, enrollment, "positive", points)
                    db.session.add(BehaviorAttendanceRecord(
                        student_id=enrollment.student_id,
                        student_enrollment_id=enrollment.id,
                        behavior_configuration_id=config.id,
                        behavior_session_id=selected_session.id,
                        academic_year_id=config.academic_year_id,
                        academic_year_level_id=enrollment.academic_year_level_id,
                        academic_year_class_id=enrollment.academic_year_class_id,
                        attendance_date=closure_date,
                        attendance_time=school_now.time().replace(microsecond=0),
                        status_id=present.id,
                        behavior_attendance_closure_id=closure.id,
                        status_key_snapshot=SCHOOL_CLOSURE_STATUS_KEY,
                        status_label_snapshot=SCHOOL_CLOSURE_STATUS_LABEL,
                        polarity="positive",
                        points_applied=points,
                        note=reason,
                        marked_by_id=current_user.id,
                    ))
                audit(
                    "Behavior Attendance Closure",
                    f"Created closure {closure.id}; {closure_date}; scope={scope_type}; "
                    f"attendance_marks={len(mark_eligible)}; allocation_full={capped_count}",
                )
                db.session.commit()
                message = (
                    f"Fasaxa waa la keydiyey; {len(mark_eligible)} arday ayaa helay dhibcaha Joogidda. "
                    "Fasallada aan maanta shaqayn laguma darin."
                )
                if capped_count:
                    message += f" {capped_count} arday oo dhibcahoodu buuxsameen lagama darin session-kan."
                flash(message, "success")
                return _closure_redirect(closure, level_id=context["selected_level"].id if context["selected_level"] else None, class_id=context["selected_class"].id if context["selected_class"] else None)
            elif action in {"closure_edit", "closure_void", "closure_restore", "closure_delete"}:
                closure = db.session.get(BehaviorAttendanceClosure, _int(request.form.get("closure_id")))
                if not closure or closure.behavior_configuration_id != config.id or closure.behavior_session_id != selected_session.id:
                    raise BehaviorValidationError("Fasaxa lama helin scope-ka sannad/configuration/session-ka la doortay.")
                closure_redirect_date = closure.attendance_date
                related_rows = BehaviorAttendanceRecord.query.filter_by(
                    behavior_attendance_closure_id=closure.id
                ).all()
                if action == "closure_edit":
                    reason = (request.form.get("closure_reason") or "").strip()
                    closure_kind = (request.form.get("closure_kind") or "").strip().lower()
                    if not reason or len(reason) > 255 or closure_kind not in {"holiday", "emergency", "special", "other"}:
                        raise BehaviorValidationError("Sababta iyo nooca fasaxa sax u buuxi.")
                    closure.reason = reason
                    closure.closure_kind = closure_kind
                    closure.updated_by_id = current_user.id
                    for record in related_rows:
                        record.note = reason
                    audit("Behavior Attendance Closure", f"Edited closure {closure.id}; reason={reason!r}")
                    flash("Faahfaahinta fasaxa waa la cusboonaysiiyey.", "success")
                elif action == "closure_void":
                    reason = (request.form.get("void_reason") or "").strip()
                    if not reason:
                        raise BehaviorValidationError("Sababta kala-noqoshadu waa waajib.")
                    if closure.status != "active":
                        raise BehaviorValidationError("Fasaxan hore ayaa looga noqday.")
                    closure.status = "voided"
                    closure.voided_by_id = current_user.id
                    closure.voided_at = datetime.utcnow()
                    closure.void_reason = reason
                    for record in related_rows:
                        if not record.deleted_at and record.status == "active":
                            record.status = "voided"
                            record.voided_by = current_user.id
                            record.voided_at = datetime.utcnow()
                            record.void_reason = reason
                    audit("Behavior Attendance Closure", f"Voided closure {closure.id}; reason={reason!r}")
                    flash("Fasaxa waa laga noqday; dhibcihiisiina waa laga saaray warbixinta.", "success")
                elif action == "closure_restore":
                    if closure.status != "voided":
                        raise BehaviorValidationError("Kaliya fasax hore looga noqday ayaa dib loo soo celin karaa.")
                    closure.status = "active"
                    closure.voided_by_id = None
                    closure.voided_at = None
                    closure.void_reason = None
                    for record in related_rows:
                        if record.status == "voided" and not record.deleted_at:
                            record.status = "active"
                            record.voided_by = None
                            record.voided_at = None
                            record.void_reason = None
                    audit("Behavior Attendance Closure", f"Restored closure {closure.id}")
                    flash("Fasaxa iyo dhibcihii la xiriiray waa la soo celiyey.", "success")
                else:
                    if request.form.get("confirmation") != "DELETE SCHOOL CLOSURE":
                        raise BehaviorValidationError("Ku qor DELETE SCHOOL CLOSURE si aad u xaqiijiso tirtiridda.")
                    for record in related_rows:
                        enrollment = record.student_enrollment
                        db.session.add(BehaviorAttendanceDeletion(
                            original_record_id=record.id,
                            student_id=record.student_id,
                            student_enrollment_id=record.student_enrollment_id,
                            behavior_configuration_id=record.behavior_configuration_id,
                            behavior_session_id=record.behavior_session_id,
                            academic_year_id=record.academic_year_id,
                            academic_year_level_id=record.academic_year_level_id,
                            academic_year_class_id=record.academic_year_class_id,
                            student_name=record.student.full_name,
                            student_code=record.student.student_code,
                            mother_name=record.student.mother_name,
                            class_name=record.academic_year_class.name if record.academic_year_class else None,
                            session_label=selected_session.session_label,
                            attendance_date=record.attendance_date,
                            attendance_time=record.attendance_time,
                            arrival_time=record.arrival_time,
                            late_by_minutes=record.late_by_minutes,
                            status_key=record.status_key_snapshot,
                            status_label=record.status_label_snapshot,
                            original_status=record.status,
                            polarity=record.polarity,
                            points_applied=record.points_applied,
                            note=record.note,
                            void_reason=record.void_reason,
                            deletion_reason=f"School closure {closure.id} permanently deleted",
                            deleted_by_username=current_user.username,
                        ))
                        db.session.delete(record)
                    db.session.flush()
                    db.session.delete(closure)
                    audit("Behavior Attendance Closure Deleted", f"Permanently deleted closure {closure.id}; marks={len(related_rows)}; user={current_user.username}")
                    flash(f"Fasaxa waa la tirtiray; {len(related_rows)} calaamadood waxaa loo wareejiyey taariikhda La Tirtiray.", "success")
                db.session.commit()
                if action == "closure_delete":
                    return redirect(url_for(
                        "behavior.attendance",
                        year_id=config.academic_year_id,
                        config_id=config.id,
                        session_id=selected_session.id,
                        level_id=context["selected_level"].id if context["selected_level"] else None,
                        class_id=context["selected_class"].id if context["selected_class"] else None,
                        attendance_date=closure_redirect_date.isoformat(),
                        attendance_view="closures",
                    ))
                return _closure_redirect(closure, config=config, session=selected_session, level_id=context["selected_level"].id if context["selected_level"] else None, class_id=context["selected_class"].id if context["selected_class"] else None)
            elif action == "generate":
                created = generate_daily_roster(
                    config,
                    selected_session,
                    attendance_date,
                    context["selected_class"].id if context["selected_class"] else None,
                    attendance_time=attendance_time,
                    academic_year_level_id=context["selected_level"].id,
                )
                audit("Behavior Attendance", f"Generated {created} attendance rows for configuration {config.id}")
                db.session.commit()
                flash(f"{created} missing Present attendance row(s) generated.", "success")
            elif action == "save_all":
                enrollments = enrollments_for_class(
                    config,
                    context["selected_class"].id if context["selected_class"] else None,
                    context["selected_level"].id,
                )
                enrollments = [
                    item for item in enrollments
                    if session_applies_to_enrollment(selected_session, item)
                ]
                if not enrollments:
                    raise BehaviorValidationError("Fasalka ama gelinka la doortay arday firfircoon kuma jiro.")
                inactive_shift_classes = []
                active_weekdays_by_shift = {}
                for enrollment in enrollments:
                    shift = getattr(enrollment.academic_year_class, "school_shift", None)
                    schedule_key = (enrollment.academic_year_level_id, shift)
                    if schedule_key not in active_weekdays_by_shift:
                        active_weekdays_by_shift[schedule_key] = {
                            day.weekday for day in attendance_days(
                                config,
                                academic_year_level_id=enrollment.academic_year_level_id,
                                school_shift=shift,
                            ) if day.is_active
                        }
                    if attendance_date.weekday() not in active_weekdays_by_shift[schedule_key]:
                        inactive_shift_classes.append(
                            enrollment.academic_year_class.name if enrollment.academic_year_class else "fasal aan gelin lahayn"
                        )
                if inactive_shift_classes:
                    examples = ", ".join(dict.fromkeys(inactive_shift_classes[:4]))
                    raise BehaviorValidationError(
                        f"Taariikhda la xushay ma aha maalin dugsi oo firfircoon gelinka fasalladan: {examples}. "
                        "Kala dooro fasal/gelin ama sax jadwalkooda ka hor kaydinta."
                    )
                enrollment_ids = [item.id for item in enrollments]
                existing_records = {
                    item.student_enrollment_id: item
                    for item in BehaviorAttendanceRecord.query.filter(
                        BehaviorAttendanceRecord.behavior_configuration_id == config.id,
                        BehaviorAttendanceRecord.behavior_session_id == selected_session.id,
                        BehaviorAttendanceRecord.attendance_date == attendance_date,
                        BehaviorAttendanceRecord.student_enrollment_id.in_(enrollment_ids),
                    ).all()
                } if enrollment_ids else {}
                capacity_enrollment_ids = [
                    item.id for item in enrollments
                    if _int(request.form.get(f"status_{item.id}"))
                    and item.id not in existing_records
                ]
                capacity_records_by_enrollment = defaultdict(list)
                if capacity_enrollment_ids:
                    for item in BehaviorAttendanceRecord.query.filter(
                        BehaviorAttendanceRecord.behavior_configuration_id == config.id,
                        BehaviorAttendanceRecord.behavior_session_id == selected_session.id,
                        BehaviorAttendanceRecord.student_enrollment_id.in_(capacity_enrollment_ids),
                    ).all():
                        capacity_records_by_enrollment[item.student_enrollment_id].append(item)
                existing_voided_ids = {
                    enrollment_id for enrollment_id, item in existing_records.items()
                    if (item.status or "active") == "voided"
                }
                existing_deleted_ids = {
                    enrollment_id for enrollment_id, item in existing_records.items()
                    if item.deleted_at
                }
                existing_closure_ids = {
                    enrollment_id for enrollment_id, item in existing_records.items()
                    if item.behavior_attendance_closure_id
                }
                capture_attendance_session_policy(config, selected_session)
                status_by_id = {
                    item.id: item
                    for item in BehaviorAttendanceStatus.query.filter_by(
                        behavior_configuration_id=config.id,
                    ).all()
                }
                effective_points_cache = {}
                saved_count = 0
                cleared_count = 0
                unmarked_count = 0
                for enrollment in enrollments:
                    # A withdrawn row is an immutable audit record. Do not let a
                    # roster-wide save silently reactivate or edit it.
                    if enrollment.id in existing_voided_ids or enrollment.id in existing_deleted_ids or enrollment.id in existing_closure_ids:
                        continue
                    status_id = _int(request.form.get(f"status_{enrollment.id}"))
                    existing_record = existing_records.get(enrollment.id)
                    if existing_record and existing_record.behavior_attendance_closure_id:
                        raise BehaviorValidationError(
                            "Maalintan waxaa maamula fasax dugsi oo rasmi ah; ka beddel ama kala noqo diiwaanka fasaxa, hana ku tirtirin xaadirinta ardayga."
                        )
                    if not status_id:
                        unmarked_count += 1
                        # The new UI allows an explicit unmarked state.  Remove
                        # only a known official active mark; preserve unknown
                        # legacy statuses so historical data is never erased by
                        # a page that cannot represent it.
                        existing_key = (existing_record.status_key_snapshot or "").strip().lower() if existing_record else ""
                        if existing_record and not existing_record.deleted_at and (existing_record.status or "active") == "active" and existing_key in CANONICAL_ATTENDANCE_STATUS_KEYS:
                            db.session.delete(existing_record)
                            cleared_count += 1
                        continue
                    arrival_time = _parse_time(request.form.get(f"arrival_time_{enrollment.id}"))
                    school_start_time = getattr(config, "school_start_time", None) or current_app.config.get("SCHOOL_START_TIME")
                    mark_attendance(
                        config,
                        selected_session,
                        enrollment,
                        status_id,
                        attendance_date,
                        note=request.form.get(f"note_{enrollment.id}"),
                        note_is_auto_generated=request.form.get(
                            f"note_auto_generated_{enrollment.id}"
                        ) == "1",
                        marked_by_id=current_user.id,
                        attendance_time=attendance_time,
                        arrival_time=arrival_time,
                        late_by_minutes=_late_by_minutes(arrival_time, school_start_time),
                        existing_record=existing_records.get(enrollment.id),
                        effective_points=attendance_status_points(
                            status_by_id.get(status_id),
                            enrollment.academic_year_level_id,
                            selected_session,
                            getattr(enrollment.academic_year_class, "school_shift", None),
                            effective_points_cache,
                        ),
                        capacity_records=capacity_records_by_enrollment.get(enrollment.id, []),
                        find_existing_record=False,
                        capture_policy=False,
                        flush=False,
                    )
                    saved_count += 1
                audit("Behavior Attendance", f"Saved attendance for {saved_count} enrollment(s) in configuration {config.id}")
                db.session.commit()
                if _wants_json_response():
                    return jsonify({
                        "ok": True,
                        "saved": saved_count,
                        "cleared": cleared_count,
                        "unmarked": unmarked_count,
                    })
                if existing_voided_ids:
                    flash(
                        f"Attendance saved for {saved_count} student(s). "
                        f"{len(existing_voided_ids)} diiwaan oo hore looga noqday isma beddelin.",
                        "success",
                    )
                else:
                    flash(
                        f"Attendance saved for {saved_count} student(s); "
                        f"{cleared_count} mark(s) cleared.",
                        "success",
                    )
            elif action == "save_status":
                key = (request.form.get("key") or "").strip().lower().replace(" ", "_")
                label = (request.form.get("label") or "").strip()
                polarity = (request.form.get("polarity") or "neutral").strip().lower()
                if not key or not label or polarity not in {"positive", "negative", "neutral"}:
                    raise BehaviorValidationError("Status key, label, and polarity are required")
                status = BehaviorAttendanceStatus(
                    behavior_configuration_id=config.id,
                    key=key,
                    label=label,
                    polarity=polarity,
                    points=decimal_value(request.form.get("points"), "Attendance points", minimum="0"),
                    contributes_to_behavior=True,
                    sort_order=len(config.attendance_statuses) + 1,
                    is_active=True,
                )
                db.session.add(status)
                db.session.flush()
                ensure_status_level_points(config)
                if settings_shift:
                    ensure_status_level_points(config, context["selected_level"].id, settings_shift)
                audit("Behavior Attendance", f"Added attendance status {status.key} to configuration {config.id}")
                db.session.commit()
                flash("Attendance status saved.", "success")
            elif action == "save_days":
                active_days = {_int(value) for value in request.form.getlist("school_days")}
                if not settings_shift:
                    raise BehaviorValidationError("Xulo fasal leh gelin ama dooro Gelin Hore/Gelin Dambe ka hor dejinta maalmaha.")
                before_days, saved_days = apply_shift_attendance_active_days(
                    config, active_days, context["selected_level"].id, settings_shift
                )
                audit(
                    "Behavior Attendance Calendar",
                    f"Updated active days for Academic Year Level {context['selected_level'].id} "
                    f"(configuration {config.id}): {sorted(before_days)} -> {sorted(saved_days)}",
                )
                db.session.commit()
                flash("Attendance active days saved for this Academic Year Level.", "success")
            else:
                raise BehaviorValidationError("Unknown attendance action")
            return redirect(url_for(
                "behavior.attendance",
                config_id=config.id,
                level_id=context["selected_level"].id,
                class_id=context["selected_class"].id if context["selected_class"] else None,
                session_id=selected_session.id,
                attendance_date=attendance_date.isoformat(),
                attendance_time=attendance_time.strftime("%H:%M"),
            ))
        except (BehaviorValidationError, ValueError, IntegrityError) as exc:
            db.session.rollback()
            if _wants_json_response():
                return jsonify({"ok": False, "message": str(exc)}), 400
            if isinstance(exc, IntegrityError):
                flash("Attendance could not be saved because it conflicts with an existing configuration.", "danger")
            else:
                flash(str(exc), "danger")

    status_by_key = {
        (item.key or "").strip().lower(): item
        for item in (
            attendance_statuses(
                config,
                academic_year_level_id=context["selected_level"].id,
                session=selected_session,
                school_shift=settings_shift,
            )
            if config and context["selected_level"]
            else []
        )
        if (item.key or "").strip().lower() in CANONICAL_ATTENDANCE_STATUS_KEYS
    }
    statuses = [status_by_key[key] for key in ("present", "late", "absent", "excused", "official_leave") if key in status_by_key]
    # The settings drawer exposes only selectable statuses.  Availability is
    # automatic now; retired/inactive historical rows remain in the database
    # for audit and are not presented as editable settings.
    all_statuses = statuses[:]
    all_days = (
        attendance_days(
            config,
            active_only=False,
            academic_year_level_id=context["selected_level"].id,
            school_shift=settings_shift,
        )
        if config and context["selected_level"] else []
    )
    school_day = bool(config and attendance_date.weekday() in {item.weekday for item in all_days if item.is_active})
    active_weekdays = [item.weekday for item in all_days if item.is_active]
    enrollments = (
        enrollments_for_class(
            config,
            context["selected_class"].id if context["selected_class"] else None,
            context["selected_level"].id,
        )
        if config and selected_session and not scope_invalid else []
    )
    enrollments = [
        item for item in enrollments
        if session_applies_to_enrollment(selected_session, item)
    ]
    records = {}
    if config and selected_session and enrollments:
        records = {
            item.student_enrollment_id: item
            for item in BehaviorAttendanceRecord.query.filter(
                BehaviorAttendanceRecord.behavior_configuration_id == config.id,
                BehaviorAttendanceRecord.behavior_session_id == selected_session.id,
                BehaviorAttendanceRecord.attendance_date == attendance_date,
                BehaviorAttendanceRecord.student_enrollment_id.in_([item.id for item in enrollments]),
                BehaviorAttendanceRecord.deleted_at.is_(None),
            ).all()
        }
    rows = [{"enrollment": enrollment, "record": records.get(enrollment.id)} for enrollment in enrollments]
    attendance_saved = any(
        (record.status or "active") == "active"
        for record in records.values()
    )
    for row in rows:
        record = row["record"]
        row["display_note"] = (
            auto_attendance_note(
                row["enrollment"].student.full_name,
                record.status_key_snapshot,
                row["enrollment"].student.gender,
            )
            if record and record.note_is_auto_generated
            else record.note if record else ""
        )
    # Keep the page request focused on today's roster. Historical profiles and
    # records are fetched only when the administrator opens those views.
    overview_counts = defaultdict(int)
    for item in records.values():
        if item.deleted_at or (item.status or "active") != "active":
            continue
        overview_counts[(item.status_key_snapshot or "").strip().lower() or "unknown"] += 1

    repeat_counts = defaultdict(lambda: defaultdict(int))
    if config and selected_session and enrollments:
        enrollment_ids = [item.id for item in enrollments]
        grouped_repeat_counts = db.session.query(
            BehaviorAttendanceRecord.student_enrollment_id,
            BehaviorAttendanceRecord.status_key_snapshot,
            func.count(BehaviorAttendanceRecord.id),
        ).filter(
            BehaviorAttendanceRecord.behavior_configuration_id == config.id,
            BehaviorAttendanceRecord.behavior_session_id == selected_session.id,
            BehaviorAttendanceRecord.student_enrollment_id.in_(enrollment_ids),
            BehaviorAttendanceRecord.status == "active",
            BehaviorAttendanceRecord.deleted_at.is_(None),
            BehaviorAttendanceRecord.status_key_snapshot.in_(("absent", "late")),
        ).group_by(
            BehaviorAttendanceRecord.student_enrollment_id,
            BehaviorAttendanceRecord.status_key_snapshot,
        ).all()
        for enrollment_id, status_key, count in grouped_repeat_counts:
            repeat_counts[enrollment_id][status_key] = count
    repeat_alerts = []
    for enrollment in enrollments:
        absent_count = repeat_counts[enrollment.id]["absent"]
        late_count = repeat_counts[enrollment.id]["late"]
        if absent_count >= 2 or late_count >= 2:
            repeat_alerts.append({
                "name": enrollment.student.full_name,
                "absent": absent_count,
                "late": late_count,
            })
    current_total = sum(overview_counts.values())
    current_attended = overview_counts["present"] + overview_counts["late"] + overview_counts[SCHOOL_CLOSURE_STATUS_KEY]
    current_points = attendance_points_projection(list(records.values()))
    overview = {
        "total": len(enrollments),
        "present": overview_counts["present"],
        "late": overview_counts["late"],
        "absent": overview_counts["absent"],
        "excused": overview_counts["excused"],
        "official_leave": overview_counts["official_leave"],
        "school_closure": overview_counts[SCHOOL_CLOSURE_STATUS_KEY],
        "percentage": round((current_attended / current_total) * 100, 1) if current_total else 0,
        "impact_points": str(current_points["signed_total"]),
        "repeat_alerts": repeat_alerts,
    }
    # The legacy template reads ``status.points``. By this point all database
    # work for the request is complete, so this render-only assignment cannot
    # leak a level value back into the configuration-wide legacy column.
    for status in all_statuses:
        status.points = status.effective_points
    closure_levels = []
    closure_classes = []
    closures = []
    if config and selected_session and not scope_invalid:
        config_level_ids_value = sorted(configuration_level_ids(config))
        closure_levels = AcademicYearLevel.query.filter(
            AcademicYearLevel.id.in_(config_level_ids_value or {-1}),
            AcademicYearLevel.academic_year_id == config.academic_year_id,
        ).order_by(AcademicYearLevel.id).all()
        closure_classes = AcademicYearClass.query.filter(
            AcademicYearClass.academic_year_level_id.in_(config_level_ids_value or {-1}),
        ).order_by(AcademicYearClass.name, AcademicYearClass.id).all()
        closure_rows = db.session.query(
            BehaviorAttendanceClosure,
            func.count(BehaviorAttendanceRecord.id),
        ).outerjoin(
            BehaviorAttendanceRecord,
            BehaviorAttendanceRecord.behavior_attendance_closure_id == BehaviorAttendanceClosure.id,
        ).options(
            joinedload(BehaviorAttendanceClosure.level),
            joinedload(BehaviorAttendanceClosure.school_class),
            joinedload(BehaviorAttendanceClosure.creator),
            joinedload(BehaviorAttendanceClosure.updater),
            joinedload(BehaviorAttendanceClosure.voider),
        ).filter(
            BehaviorAttendanceClosure.behavior_configuration_id == config.id,
            BehaviorAttendanceClosure.behavior_session_id == selected_session.id,
        ).group_by(
            BehaviorAttendanceClosure.id,
        ).order_by(
            BehaviorAttendanceClosure.attendance_date.desc(),
            BehaviorAttendanceClosure.id.desc(),
        ).limit(50).all()
        closures = [{"item": item, "mark_count": mark_count} for item, mark_count in closure_rows]
    return render_template(
        "admin/behavior/attendance.html",
        **context,
        attendance_date=attendance_date,
        attendance_time=attendance_time,
        statuses=statuses,
        all_statuses=all_statuses,
        all_days=all_days,
        school_day=school_day,
        active_weekdays=active_weekdays,
        weekday_label=attendance_weekday_label(attendance_date.weekday()),
        rows=rows,
        attendance_saved=attendance_saved,
        record_rows=[],
        overview=overview,
        official_status_labels={item.key: item.label for item in statuses},
        attendance_view=attendance_view,
        attendance_view_target=attendance_view or "records",
        closures=closures,
        closure_levels=closure_levels,
        closure_classes=closure_classes,
        settings_shift=settings_shift,
        settings_shift_options=ATTENDANCE_SHIFTS,
    )


@behavior_bp.route("/attendance/monthly", methods=["GET"])
def monthly_attendance():
    """Render the year-aware monthly attendance sheet for the current scope."""
    context = _behavior_context(
        request.args.get("year_id"),
        request.args.get("level_id"),
        request.args.get("config_id"),
        request.args.get("class_id"),
        request.args.get("session_id"),
        latest_active_session=True,
    )
    config = context["config"]
    selected_session = context["selected_session"]
    selected_level = context["selected_level"]
    report_error = None
    if context["scope_invalid"] or not config or not selected_session or not selected_level:
        report_error = "Dooro sannad, heer, habayn iyo fadhi sax ah ka hor intaadan furin warqadda xaadirka bilaha."

    raw_month = (request.args.get("month") or "").strip()
    if raw_month:
        try:
            month_year, month_number = (int(item) for item in raw_month.split("-", 1))
            month_start = date(month_year, month_number, 1)
        except (TypeError, ValueError):
            month_start = None
    else:
        month_start = None
    if month_start is None:
        month_start = (
            selected_session.period_start_date
            if selected_session and selected_session.period_start_date
            else datetime.now(SCHOOL_TIMEZONE).date().replace(day=1)
        )
    month_end = month_start.replace(day=monthrange(month_start.year, month_start.month)[1])

    month_names = (
        "Jannaayo", "Febraayo", "Maarso", "Abriil", "Maajo", "Juun",
        "Luulyo", "Agoosto", "Sebtembar", "Oktoobar", "Nofeembar", "Diseembar",
    )
    month_names_en = (
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    )
    weekday_names = {
        0: "Isniin", 1: "Talaado", 2: "Arbaco", 3: "Khamiis",
        4: "Jimco", 5: "Sabti", 6: "Axad",
    }
    weekday_short = {
        0: "Isn", 1: "Tal", 2: "Arb", 3: "Kha",
        4: "Jim", 5: "Sab", 6: "Axd",
    }
    # Match the report prefixes to the admin attendance statuses. Scheduled
    # non-school days remain a separate yellow table treatment.
    status_meta = {
        "present": ("J", "Joogid", "J", "sJ"),
        "late": ("D", "Daahid", "D", "sD"),
        "absent": ("M", "Maqnaansho", "M", "sM"),
        "excused": ("C", "Cudur-daar", "C", "sC"),
        "official_leave": ("F", "Fasax Rasmi ah", "F", "sF"),
        "school_closure": ("X", "Maalin Dugsi Xiran", "X", "sX"),
    }
    status_order = (
        ("J", "Joogid"),
        ("D", "Daahid"),
        ("M", "Maqnaansho"),
        ("C", "Cudur-daar"),
        ("F", "Fasax Rasmi ah"),
        ("X", "Maalin Dugsi Xiran"),
    )

    display_mode = "empty" if (request.args.get("mode") or "").strip().lower() == "empty" else "saved"
    all_classes_selected = context["selected_class"] is None
    requested_sort = (request.args.get("sort") or "").strip().lower()
    if requested_sort not in {"class", "name"}:
        requested_sort = "class" if all_classes_selected else "name"
    sort_mode = requested_sort
    requested_school_shift = (request.args.get("school_shift") or "").strip().lower()
    if requested_school_shift not in ATTENDANCE_SHIFTS:
        requested_school_shift = None

    enrollments = []
    record_by_key = {}
    active_by_enrollment = {}
    attendance_days_cache = {}
    if not report_error:
        enrollments = enrollments_for_class(
            config,
            context["selected_class"].id if context["selected_class"] else None,
            selected_level.id,
        )
        if requested_school_shift:
            enrollments = [
                item for item in enrollments
                if getattr(item.academic_year_class, "school_shift", None) == requested_school_shift
            ]
        enrollments = [
            item for item in enrollments
            if session_applies_to_enrollment(selected_session, item)
        ]
        def natural_sort_key(value):
            parts = re.split(r"(\d+)", str(value or "").strip().casefold())
            return tuple((0, int(part)) if part.isdigit() else (1, part) for part in parts)

        def class_name(item):
            return getattr(getattr(item, "academic_year_class", None), "name", "")

        def section_name(item):
            return getattr(getattr(item, "academic_section", None), "name", "")

        def shift_name(item):
            return getattr(getattr(item, "academic_year_class", None), "school_shift", "")

        if sort_mode == "class":
            enrollments.sort(key=lambda item: (
                natural_sort_key(class_name(item)),
                natural_sort_key(section_name(item)),
                natural_sort_key(shift_name(item)),
                natural_sort_key(getattr(item.student, "full_name", "")),
                item.id,
            ))
        else:
            enrollments.sort(key=lambda item: (
                natural_sort_key(getattr(item.student, "full_name", "")),
                natural_sort_key(class_name(item)),
                item.id,
            ))
        enrollment_ids = [item.id for item in enrollments]
        if enrollment_ids:
            records = BehaviorAttendanceRecord.query.filter(
                BehaviorAttendanceRecord.behavior_configuration_id == config.id,
                BehaviorAttendanceRecord.behavior_session_id == selected_session.id,
                BehaviorAttendanceRecord.student_enrollment_id.in_(enrollment_ids),
                BehaviorAttendanceRecord.attendance_date >= month_start,
                BehaviorAttendanceRecord.attendance_date <= month_end,
                BehaviorAttendanceRecord.status == "active",
                BehaviorAttendanceRecord.deleted_at.is_(None),
            ).order_by(
                BehaviorAttendanceRecord.attendance_date.asc(),
                BehaviorAttendanceRecord.id.asc(),
            ).all()
            record_by_key = {
                (item.student_enrollment_id, item.attendance_date): item
                for item in records
            }
        for enrollment in enrollments:
            class_shift = getattr(enrollment.academic_year_class, "school_shift", None)
            schedule_key = (enrollment.academic_year_level_id, class_shift or "")
            if schedule_key not in attendance_days_cache:
                attendance_days_cache[schedule_key] = {
                    item.weekday for item in attendance_days(
                        config,
                        academic_year_level_id=enrollment.academic_year_level_id,
                        school_shift=class_shift,
                    ) if item.is_active
                }
            active_by_enrollment[enrollment.id] = attendance_days_cache[schedule_key]

    dates = [month_start + timedelta(days=offset) for offset in range((month_end - month_start).days + 1)]
    week_groups = []
    for day in dates:
        if not week_groups or day.weekday() == 5:
            week_groups.append({"label": f"TODDOBAADKA {len(week_groups) + 1}", "dates": []})
        week_groups[-1]["dates"].append(day)
    week_start_indexes = []
    date_offset = 0
    for week in week_groups:
        week_start_indexes.append(date_offset)
        date_offset += len(week["dates"])
    all_dates = [
        {
            "date": day,
            "day": day.day,
            "weekday_number": day.weekday(),
            "weekday": weekday_names[day.weekday()],
            "short_weekday": weekday_short[day.weekday()],
        }
        for day in dates
    ]

    def clean_gender(value):
        return str(value or "").strip().lower()

    male_values = {"male", "m", "lab", "wiil", "wiilal", "boy", "boys"}
    female_values = {"female", "f", "dhedig", "gabar", "gabadh", "gabdho", "girl", "girls"}
    male_count = sum(1 for item in enrollments if clean_gender(item.student.gender) in male_values)
    female_count = sum(1 for item in enrollments if clean_gender(item.student.gender) in female_values)
    class_names = {item.academic_year_class.name for item in enrollments if item.academic_year_class}
    section_names = {item.academic_section.name for item in enrollments if item.academic_section}
    shift_names = {
        getattr(item.academic_year_class, "school_shift", None)
        for item in enrollments
        if getattr(item.academic_year_class, "school_shift", None)
    }
    shift_label_map = {"morning": "Gelin Hore", "afternoon": "Gelin Dambe"}
    session_shift = (getattr(selected_session, "applicable_shift", None) or "all") if selected_session else "all"
    if session_shift in shift_label_map:
        shift_label = shift_label_map[session_shift]
    elif len(shift_names) == 1:
        shift_label = shift_label_map.get(next(iter(shift_names)), "Dhammaan gelinnada")
    else:
        shift_label = "Dhammaan gelinnada"

    rows = []
    overall_counts = {code: 0 for code, _label in status_order}
    overall_countable = 0
    overall_attended = 0
    for enrollment in enrollments:
        counts = {code: 0 for code, _label in status_order}
        cells = []
        active_weekdays = active_by_enrollment.get(enrollment.id, set())
        for day_info in all_dates:
            day = day_info["date"]
            record = None if display_mode == "empty" else record_by_key.get((enrollment.id, day))
            status_key = (record.status_key_snapshot or "").strip().lower() if record else ""
            if record and status_key in status_meta:
                code, label, count_key, css_class = status_meta[status_key]
                cells.append({"code": code, "label": label, "css_class": css_class})
                if count_key:
                    counts[count_key] += 1
            elif record:
                cells.append({"code": "", "label": record.status_label_snapshot or "Xaadir la diiwaangeliyey", "css_class": ""})
            elif day.weekday() not in active_weekdays:
                cells.append({"code": "", "label": "Maalin aan jadwalka ku jirin", "css_class": "hol"})
            else:
                cells.append({"code": "", "label": "Weli lama diiwaangelin", "css_class": ""})
        countable = counts["J"] + counts["D"] + counts["M"] + counts["C"]
        attended = counts["J"] + counts["D"]
        for code in overall_counts:
            overall_counts[code] += counts[code]
        overall_countable += countable
        overall_attended += attended
        rows.append({
            "enrollment": enrollment,
            "cells": cells,
            "counts": counts,
            "countable": countable,
            "attended": attended,
            "percentage": (attended / countable * 100) if countable else None,
        })

    page_size = 35
    pages = [rows[offset:offset + page_size] for offset in range(0, len(rows), page_size)] or [[]]
    report_data = {
        "month_value": month_start.strftime("%Y-%m"),
        "month_label": f"{month_names[month_start.month - 1]} {month_start.year}",
        "range_label": f"{month_names_en[month_start.month - 1]} {month_start.day:02d}-{month_end.day:02d}, {month_start.year}",
        "month_start": month_start,
        "month_end": month_end,
        "all_dates": all_dates,
        "week_groups": week_groups,
        "week_start_indexes": week_start_indexes,
        "rows": rows,
        "pages": pages,
        "page_size": page_size,
        "page_count": len(pages),
        "status_order": status_order,
        "overall_counts": overall_counts,
        "overall_countable": overall_countable,
        "overall_attended": overall_attended,
        "overall_percentage": (overall_attended / overall_countable * 100) if overall_countable else None,
        "display_mode": display_mode,
        "display_mode_label": "Foom madhan" if display_mode == "empty" else "Xogta la kaydiyey",
        "sort_mode": sort_mode,
        "sort_label": "Fasal-fasal" if sort_mode == "class" else "A-Z",
        "all_classes_selected": all_classes_selected,
        "school_days": sum(
            1 for day in dates
            if any(day.weekday() in active_by_enrollment.get(item.id, set()) for item in enrollments)
        ),
        "student_count": len(enrollments),
        "male_count": male_count,
        "female_count": female_count,
        "class_label": context["selected_class"].name if context["selected_class"] else "Dhammaan fasallada",
        "section_label": next(iter(section_names)) if len(section_names) == 1 else ("Dhammaan qaybaha" if not section_names or len(section_names) > 1 else "-"),
        "level_label": selected_level.name if selected_level else "-",
        "shift_label": shift_label,
        "row_height_mm": max(4.3, min(10, 150.5 / max(len(enrollments), 1))),
        "active_weekdays": sorted({
            weekday
            for weekdays in active_by_enrollment.values()
            for weekday in weekdays
        }),
    }
    return render_template(
        "admin/behavior/attendance_monthly.html",
        settings=get_settings(),
        report_error=report_error,
        report=report_data,
        **context,
    )


@behavior_bp.route("/attendance/students/<int:enrollment_id>/profile", methods=["GET"])
def attendance_profile_api(enrollment_id):
    """Load one student's Attendance profile only when its dialog is opened."""
    context = _behavior_context(
        request.args.get("year_id"),
        request.args.get("level_id"),
        request.args.get("config_id"),
        request.args.get("class_id"),
        request.args.get("session_id"),
    )
    if context["scope_invalid"] or not context["config"] or not context["selected_session"] or not context["selected_level"]:
        return jsonify({"ok": False, "message": "Dooro scope sax ah"}), 400
    try:
        enrollment = validate_enrollment_scope(context["config"], enrollment_id)
    except BehaviorValidationError:
        return jsonify({"ok": False, "message": "Ardaygan kuma jiro xogta la doortay"}), 404
    if enrollment.academic_year_level_id != context["selected_level"].id or (
        context["selected_class"] and enrollment.academic_year_class_id != context["selected_class"].id
    ):
        return jsonify({"ok": False, "message": "Ardaygan kuma jiro fasalka la doortay"}), 404

    session = context["selected_session"]
    if not session_applies_to_enrollment(session, enrollment):
        return jsonify({"ok": False, "message": "Ardaygani kuma jiro gelinka session-kan."}), 404
    records = BehaviorAttendanceRecord.query.filter_by(
        behavior_configuration_id=context["config"].id,
        behavior_session_id=session.id,
        student_enrollment_id=enrollment.id,
    ).order_by(BehaviorAttendanceRecord.attendance_date.desc(), BehaviorAttendanceRecord.id.desc()).all()
    events = BehaviorEvent.query.filter_by(
        behavior_configuration_id=context["config"].id,
        behavior_session_id=session.id,
        student_enrollment_id=enrollment.id,
        status="active",
    ).all()
    score = calculate_session_score(
        context["config"],
        session,
        enrollment,
        behavior_events=events,
        attendance_records=records,
    )
    active_records = [
        item for item in records
        if not item.deleted_at and (item.status or "active") == "active"
    ]
    counts = defaultdict(int)
    for item in active_records:
        key = (item.status_key_snapshot or "").strip().lower() or "unknown"
        counts[key] += 1
    attended = counts["present"] + counts["late"] + counts[SCHOOL_CLOSURE_STATUS_KEY]
    history = [
        {
            "date": item.attendance_date.isoformat(),
            "date_display": item.attendance_date.strftime("%B %d, %Y"),
            "status": attendance_status_label(
                (item.status_key_snapshot or "").strip().lower(),
                item.status_label_snapshot,
            ),
            "record_status": "deleted" if item.deleted_at else (item.status or "active"),
            "void_reason": item.void_reason or "",
            "arrival_time": item.arrival_time.strftime("%I:%M %p").lstrip("0") if item.arrival_time else "",
            "late_by_minutes": item.late_by_minutes,
            "note": item.note or "-",
        }
        for item in records if not item.deleted_at
    ][:12]
    points = attendance_points_projection(records)
    return jsonify({
        "ok": True,
        "profile": {
            "name": enrollment.student.full_name,
            "mother": enrollment.student.mother_name or "-",
            "student_code": enrollment.student.student_code,
            "class_name": enrollment.academic_year_class.name,
            "year_name": context["config"].academic_year.name,
            "level_name": enrollment.academic_year_level.name,
            "present": counts["present"],
            "late": counts["late"],
            "absent": counts["absent"],
            "excused": counts["excused"],
            "official_leave": counts["official_leave"],
            "school_closure": counts[SCHOOL_CLOSURE_STATUS_KEY],
            "total": len(active_records),
            "percentage": round((attended / len(active_records)) * 100, 1) if active_records else 0,
            "points": str(points["signed_total"]),
            "attendance_score": str(score.get("attendance_score") or "") if score.get("attendance_score") is not None else "-",
            "attendance_allocation": str(score.get("attendance_allocation") or "") if score.get("attendance_allocation") is not None else "-",
            "attendance_scoring_status": score.get("attendance_status", "-"),
            "attendance_scoring_reason": score.get("attendance_reason") or "",
            "history": history,
        },
    })


@behavior_bp.route("/attendance/records/<int:record_id>/void", methods=["POST"])
def void_attendance(record_id):
    """Void one Attendance row while retaining its complete audit history."""
    record = db.session.get(BehaviorAttendanceRecord, record_id)
    try:
        if not record:
            raise BehaviorValidationError("Attendance record was not found")
        if record.behavior_attendance_closure_id:
            raise BehaviorValidationError("Diiwaankan waxaa maamula fasaxa dugsiga; isticmaal ficillada fasaxa.")
        void_attendance_record(record, current_user.id, request.form.get("reason"))
        audit(
            "Behavior Attendance",
            f"Voided Attendance record {record.id}; reason={record.void_reason!r}",
        )
        db.session.commit()
        if _wants_json_response():
            return jsonify({"ok": True, "message": "Diiwaanka waa la baabi'iyay"})
        flash("Diiwaanka xaadirka waa laga noqday, taariikhdiisiina waa la hayaa.", "success")
    except BehaviorValidationError as exc:
        db.session.rollback()
        if _wants_json_response():
            return jsonify({"ok": False, "message": str(exc)}), 400
        flash(str(exc), "danger")
    except IntegrityError:
        db.session.rollback()
        if _wants_json_response():
            return jsonify({"ok": False, "message": "Diiwaanka xaadirka lagama noqon karin."}), 400
        flash("Diiwaanka xaadirka lagama noqon karin sabab la xiriirta xog is-khilaafsan.", "danger")
    return redirect(url_for(
        "behavior.attendance",
        year_id=record.academic_year_id if record else request.form.get("year_id"),
        config_id=record.behavior_configuration_id if record else request.form.get("config_id"),
        level_id=(record.student_enrollment.academic_year_level_id if record and record.student_enrollment else request.form.get("level_id")),
        class_id=record.academic_year_class_id if record else request.form.get("class_id"),
        session_id=record.behavior_session_id if record else request.form.get("session_id"),
        attendance_date=record.attendance_date.isoformat() if record else request.form.get("attendance_date"),
        attendance_view="records",
    ))


@behavior_bp.route("/attendance/records/bulk-void", methods=["POST"])
def bulk_void_attendance():
    """Void a selected set of active Attendance rows as one audited operation."""
    try:
        record_ids = []
        for raw_id in request.form.getlist("record_ids"):
            record_id = _int(raw_id)
            if record_id is None or record_id <= 0:
                raise BehaviorValidationError("Xulashada diiwaannada xaadirinta sax ma aha.")
            if record_id not in record_ids:
                record_ids.append(record_id)
        if len(record_ids) < 2:
            raise BehaviorValidationError("Ugu yaraan laba xaadirin dooro si bulk looga noqdo.")
        if len(record_ids) > 500:
            raise BehaviorValidationError("Hal mar ugu badnaan 500 diiwaan ayaa laga noqon karaa.")

        reason = (request.form.get("reason") or "").strip()
        if not reason:
            raise BehaviorValidationError("Sababta kala-noqoshada waa qasab.")
        if len(reason) > 255:
            raise BehaviorValidationError("Sababtu kama badnaan karto 255 xaraf.")
        if request.form.get("acknowledged") != "1":
            raise BehaviorValidationError("Xaqiiji inaad hubisay diiwaannada la doortay.")

        date_from_value = (request.form.get("date_from") or "").strip()
        date_to_value = (request.form.get("date_to") or "").strip()
        try:
            date_from = date.fromisoformat(date_from_value) if date_from_value else None
            date_to = date.fromisoformat(date_to_value) if date_to_value else None
        except ValueError as exc:
            raise BehaviorValidationError("Taariikhda shaandhayntu sax ma aha.") from exc
        if date_from and date_to and date_from > date_to:
            raise BehaviorValidationError("Taariikhda bilowgu kama dambayn karto taariikhda dhammaadka.")

        year_id = request.form.get("year_id")
        level_id = request.form.get("level_id")
        config_id = request.form.get("config_id")
        class_id = request.form.get("class_id")
        session_id = request.form.get("session_id")
        if not all((year_id, level_id, config_id, session_id)):
            raise BehaviorValidationError("Xulo sannad, heer, habayn iyo fadhi sax ah.")
        context = _behavior_context(
            year_id,
            level_id,
            config_id,
            class_id,
            session_id,
            auto_select_config=False,
        )
        if (
            context["scope_invalid"]
            or not context["selected_year"]
            or not context["selected_level"]
            or not context["config"]
            or not context["selected_session"]
        ):
            raise BehaviorValidationError("Baaxadda xaadirintu sax ma aha; dib u shaandhee diiwaanka.")

        enrollments = enrollments_for_class(
            context["config"],
            context["selected_class"].id if context["selected_class"] else None,
            context["selected_level"].id,
        )
        scoped_enrollment_ids = {
            item.id for item in enrollments
            if session_applies_to_enrollment(context["selected_session"], item)
        }
        records = BehaviorAttendanceRecord.query.filter(
            BehaviorAttendanceRecord.id.in_(record_ids)
        ).order_by(BehaviorAttendanceRecord.id).with_for_update().all()
        if len(records) != len(record_ids):
            raise BehaviorValidationError("Qaar ka mid ah diiwaannada la doortay lama helin.")

        for record in records:
            in_scope = (
                record.behavior_configuration_id == context["config"].id
                and record.behavior_session_id == context["selected_session"].id
                and record.academic_year_id == context["selected_year"].id
                and record.academic_year_level_id == context["selected_level"].id
                and record.student_enrollment_id in scoped_enrollment_ids
                and (
                    not context["selected_class"]
                    or record.academic_year_class_id == context["selected_class"].id
                )
                and (not date_from or record.attendance_date >= date_from)
                and (not date_to or record.attendance_date <= date_to)
            )
            if not in_scope:
                raise BehaviorValidationError("Diiwaannada la doortay kuma wada jiraan baaxadda iyo taariikhda muuqata.")
            if record.deleted_at or record.status != "active":
                raise BehaviorValidationError("Dhammaan diiwaannada la doortay waa inay yihiin kuwo firfircoon oo aan hore looga noqon.")
            if record.behavior_attendance_closure_id:
                raise BehaviorValidationError("Diiwaanka fasaxa dugsiga laguma dari karo kala-noqoshada bulk.")

        for record in records:
            void_attendance_record(record, current_user.id, reason)
        audit(
            "Behavior Attendance",
            f"Bulk voided {len(records)} Attendance records; "
            f"configuration={context['config'].id}; session={context['selected_session'].id}; "
            f"reason={reason!r}",
        )
        db.session.commit()
        return jsonify({
            "ok": True,
            "count": len(records),
            "message": f"{len(records)} diiwaan oo xaadirin ah ayaa laga noqday; waa la soo celin karaa.",
        })
    except BehaviorValidationError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "message": str(exc)}), 400
    except IntegrityError:
        db.session.rollback()
        return jsonify({"ok": False, "message": "Xaadirinta la doortay si wadajir ah loogama noqon karin."}), 400


@behavior_bp.route("/attendance/records/move-date", methods=["POST"])
def move_attendance_date():
    """Move one complete Attendance date inside the selected admin scope."""
    try:
        year_id = _int(request.form.get("year_id"))
        level_id = _int(request.form.get("level_id"))
        config_id = _int(request.form.get("config_id"))
        class_id = _int(request.form.get("class_id")) if request.form.get("class_id") else None
        session_id = _int(request.form.get("session_id"))
        if not all((year_id, level_id, config_id, session_id)):
            raise BehaviorValidationError("Xulo sannad, heer, habayn iyo fadhi sax ah.")

        context = _behavior_context(
            year_id,
            level_id,
            config_id,
            class_id,
            session_id,
            auto_select_config=False,
        )
        if (
            context["scope_invalid"]
            or not context["selected_year"]
            or not context["selected_level"]
            or not context["config"]
            or not context["selected_session"]
        ):
            raise BehaviorValidationError("Baaxadda xaadirintu sax ma aha; dib u shaandhee diiwaanka.")

        try:
            source_date = date.fromisoformat((request.form.get("source_date") or "").strip())
            target_date = date.fromisoformat((request.form.get("target_date") or "").strip())
        except ValueError as exc:
            raise BehaviorValidationError("Geli taariikhda khaldan iyo taariikhda saxda ah.") from exc
        if source_date == target_date:
            raise BehaviorValidationError("Taariikhda cusub waa inay ka duwan tahay taariikhdii khaldan.")
        validate_session_date(context["selected_session"], target_date)

        query = (
            BehaviorAttendanceRecord.query
            .join(StudentEnrollment, StudentEnrollment.id == BehaviorAttendanceRecord.student_enrollment_id)
            .join(AcademicYearClass, AcademicYearClass.id == StudentEnrollment.academic_year_class_id)
            .filter(
                BehaviorAttendanceRecord.behavior_configuration_id == context["config"].id,
                BehaviorAttendanceRecord.behavior_session_id == context["selected_session"].id,
                BehaviorAttendanceRecord.academic_year_id == context["selected_year"].id,
                BehaviorAttendanceRecord.academic_year_level_id == context["selected_level"].id,
                BehaviorAttendanceRecord.attendance_date == source_date,
                BehaviorAttendanceRecord.deleted_at.is_(None),
                StudentEnrollment.academic_year_id == context["selected_year"].id,
                StudentEnrollment.academic_year_level_id == context["selected_level"].id,
                StudentEnrollment.status.in_(("active", "completed")),
                AcademicYearClass.is_active.is_(True),
            )
        )
        if context["selected_class"]:
            query = query.filter(
                BehaviorAttendanceRecord.academic_year_class_id == context["selected_class"].id
            )
        shift = (getattr(context["selected_session"], "applicable_shift", None) or "all").strip().lower()
        if shift != "all":
            query = query.filter(AcademicYearClass.school_shift == shift)
        records = query.with_for_update().all()
        if not records:
            raise BehaviorValidationError("Taariikhda khaldan wax xaadirin ah kuma jirto baaxaddan.")

        if any(item.behavior_attendance_closure_id for item in records):
            raise BehaviorValidationError(
                "Diiwaanka fasaxa rasmiga ah lama wareejin karo; ka maamul qaybta Maalin Dugsi Xiran."
            )

        target_closure = BehaviorAttendanceClosure.query.filter_by(
            behavior_configuration_id=context["config"].id,
            behavior_session_id=context["selected_session"].id,
            attendance_date=target_date,
            status="active",
        ).first()
        if target_closure:
            raise BehaviorValidationError(
                "Taariikhda cusub waxay leedahay fasax rasmi ah; dooro taariikh aan fasax ahayn."
            )

        enrollment_ids = [item.student_enrollment_id for item in records]
        collisions = BehaviorAttendanceRecord.query.filter(
            BehaviorAttendanceRecord.behavior_session_id == context["selected_session"].id,
            BehaviorAttendanceRecord.attendance_date == target_date,
            BehaviorAttendanceRecord.student_enrollment_id.in_(enrollment_ids),
        ).options(joinedload(BehaviorAttendanceRecord.student)).all()
        if collisions:
            names = ", ".join(item.student.full_name for item in collisions[:3] if item.student)
            suffix = "" if len(collisions) <= 3 else f" iyo {len(collisions) - 3} kale"
            raise BehaviorValidationError(
                f"Taariikhda cusub hore ayay xog ugu jirtaa {len(collisions)} arday" +
                (f" ({names}{suffix})." if names else ".") +
                " Marka hore hubi isku-dhaca si aan xog loo dul qorin."
            )

        mode = (request.form.get("mode") or "preview").strip().lower()
        if mode != "move":
            return jsonify({
                "ok": True,
                "can_move": True,
                "count": len(records),
                "source_date": source_date.isoformat(),
                "target_date": target_date.isoformat(),
                "message": f"{len(records)} diiwaan ayaa diyaar u ah in loo wareejiyo taariikhda cusub.",
            })

        if request.form.get("acknowledged") != "1":
            raise BehaviorValidationError("Xaqiiji in dhammaan diiwaannada taariikhdan loo wareejinayo taariikhda cusub.")

        for item in records:
            item.attendance_date = target_date
        audit(
            "Behavior Attendance",
            f"Moved {len(records)} Attendance records from {source_date.isoformat()} "
            f"to {target_date.isoformat()}; configuration={context['config'].id}; "
            f"session={context['selected_session'].id}; class={class_id or 'all'}",
        )
        db.session.commit()
        return jsonify({
            "ok": True,
            "count": len(records),
            "message": f"{len(records)} diiwaan ayaa loo wareejiyay {target_date.strftime('%B %d, %Y')}.",
        })
    except BehaviorValidationError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "message": str(exc)}), 400
    except IntegrityError:
        db.session.rollback()
        return jsonify({"ok": False, "message": "Wareejinta lama dhammaystiri karin; xog isku dhacday ayaa jirta."}), 409


@behavior_bp.route("/attendance/records/<int:record_id>/edit", methods=["POST"])
def edit_attendance(record_id):
    """Update one active Attendance record from the Records sheet."""
    record = db.session.get(BehaviorAttendanceRecord, record_id)
    try:
        if not record:
            raise BehaviorValidationError("Attendance record was not found")
        if record.behavior_attendance_closure_id:
            raise BehaviorValidationError("Diiwaankan waxaa maamula fasaxa dugsiga; isticmaal ficillada fasaxa.")
        if record.deleted_at:
            raise BehaviorValidationError("Deleted Attendance records are read-only")
        status_id = _int(request.form.get("status_id"))
        arrival_time = _parse_time(request.form.get("arrival_time"))
        school_start_time = getattr(record.configuration, "school_start_time", None) or current_app.config.get("SCHOOL_START_TIME")
        mark_attendance(
            record.configuration,
            record.session,
            record.student_enrollment,
            status_id,
            record.attendance_date,
            note=request.form.get("note"),
            marked_by_id=current_user.id,
            attendance_time=record.attendance_time,
            arrival_time=arrival_time,
            late_by_minutes=_late_by_minutes(arrival_time, school_start_time),
        )
        audit("Behavior Attendance", f"Edited Attendance record {record.id}")
        db.session.commit()
        if _wants_json_response():
            return jsonify({"ok": True, "message": "Xaadirka waa la cusboonaysiiyay"})
        flash("Attendance record updated.", "success")
    except (BehaviorValidationError, ValueError, IntegrityError) as exc:
        db.session.rollback()
        if _wants_json_response():
            return jsonify({"ok": False, "message": str(exc)}), 400
        flash(str(exc), "danger")
    return redirect(url_for(
        "behavior.attendance",
        year_id=record.academic_year_id if record else request.form.get("year_id"),
        level_id=record.academic_year_level_id if record else request.form.get("level_id"),
        class_id=record.academic_year_class_id if record else request.form.get("class_id"),
        config_id=record.behavior_configuration_id if record else request.form.get("config_id"),
        session_id=record.behavior_session_id if record else request.form.get("session_id"),
        attendance_view="records",
    ))


@behavior_bp.route("/attendance/records/<int:record_id>/restore", methods=["POST"])
def restore_attendance(record_id):
    """Restore a voided Attendance row only through an explicit action."""
    record = db.session.get(BehaviorAttendanceRecord, record_id)
    try:
        if not record:
            raise BehaviorValidationError("Attendance record was not found")
        if record.behavior_attendance_closure_id:
            raise BehaviorValidationError("Diiwaankan waxaa maamula fasaxa dugsiga; isticmaal ficillada fasaxa.")
        restore_attendance_record(record)
        audit(
            "Behavior Attendance",
            f"Restored Attendance record {record.id}; "
            "previous_state=voided; new_state=active",
        )
        db.session.commit()
        if _wants_json_response():
            return jsonify({"ok": True, "message": "Xaadirka waa la soo celiyay"})
        flash("Attendance record restored and included in current scoring.", "success")
    except BehaviorValidationError as exc:
        db.session.rollback()
        if _wants_json_response():
            return jsonify({"ok": False, "message": str(exc)}), 400
        flash(str(exc), "danger")
    except IntegrityError:
        db.session.rollback()
        if _wants_json_response():
            return jsonify({"ok": False, "message": "Attendance record could not be restored."}), 400
        flash("The Attendance record could not be restored because of a data conflict.", "danger")
    return redirect(url_for(
        "behavior.attendance",
        year_id=record.academic_year_id if record else request.form.get("year_id"),
        config_id=record.behavior_configuration_id if record else request.form.get("config_id"),
        level_id=(record.student_enrollment.academic_year_level_id if record and record.student_enrollment else request.form.get("level_id")),
        class_id=record.academic_year_class_id if record else request.form.get("class_id"),
        session_id=record.behavior_session_id if record else request.form.get("session_id"),
        attendance_date=record.attendance_date.isoformat() if record else request.form.get("attendance_date"),
        attendance_view="records",
    ))


@behavior_bp.route("/attendance/records/<int:record_id>/delete", methods=["POST"])
def delete_attendance(record_id):
    """Move an Attendance row to the read-only Deleted state.

    The source row is retained with deletion metadata so authorised users can
    inspect it read-only; it is never returned to scoring, portal, history, or
    reports as an active Attendance contribution.
    """
    record = db.session.get(BehaviorAttendanceRecord, record_id)
    config_id = record.behavior_configuration_id if record else request.form.get("config_id")
    session_id = record.behavior_session_id if record else request.form.get("session_id")
    attendance_date = record.attendance_date.isoformat() if record else request.form.get("attendance_date")
    try:
        if not record:
            raise BehaviorValidationError("Attendance record was not found")
        if record.behavior_attendance_closure_id:
            raise BehaviorValidationError("Diiwaankan waxaa maamula fasaxa dugsiga; tirtir ama kala noqo fasaxa laftiisa.")
        if request.form.get("acknowledged") != "1":
            raise BehaviorValidationError("Confirm that this record will become read-only")
        deletion = delete_attendance_record(record, current_user, request.form.get("reason") or "Deleted from Attendance Records")
        audit(
            "Behavior Attendance Deleted",
            f"Soft-deleted Attendance record {deletion.id}; "
            f"student={deletion.student_code if hasattr(deletion, 'student_code') else deletion.student_id}; "
            f"reason={deletion.deletion_reason!r}",
        )
        db.session.commit()
        if _wants_json_response():
            return jsonify({"ok": True, "message": "Diiwaanka waxaa loo wareejiyay La Tirtiray"})
        flash("Attendance record moved to the read-only Deleted view.", "success")
    except BehaviorValidationError as exc:
        db.session.rollback()
        if _wants_json_response():
            return jsonify({"ok": False, "message": str(exc)}), 400
        flash(str(exc), "danger")
    except IntegrityError:
        db.session.rollback()
        if _wants_json_response():
            return jsonify({"ok": False, "message": "Attendance record could not be deleted."}), 400
        flash("The Attendance record could not be permanently deleted; no partial change was committed.", "danger")
    return redirect(url_for(
        "behavior.attendance",
        year_id=record.academic_year_id if record else request.form.get("year_id"),
        config_id=config_id,
        level_id=(record.student_enrollment.academic_year_level_id if record and record.student_enrollment else request.form.get("level_id")),
        class_id=record.academic_year_class_id if record else request.form.get("class_id"),
        session_id=session_id,
        attendance_date=attendance_date,
        attendance_view="records",
    ))


def _attendance_report_shift(enrollment, session):
    """Resolve the report's effective shift from class first, then session."""
    class_shift = getattr(getattr(enrollment, "academic_year_class", None), "school_shift", None)
    if class_shift not in {"morning", "afternoon"}:
        class_shift = getattr(session, "applicable_shift", None)
    return class_shift if class_shift in {"morning", "afternoon"} else None


def _render_attendance_report(
    enrollment_id,
    args,
    *,
    context=None,
    enrollment=None,
    attendance_records=None,
    behavior_events=None,
    settings=None,
    active_weekdays=None,
    status_polarities=None,
):
    """Render one A4 Attendance page for every month in the selected session."""
    context = context or _behavior_context(
        args.get("year_id"),
        args.get("level_id"),
        args.get("config_id"),
        args.get("class_id"),
        args.get("session_id"),
    )
    config = context["config"]
    selected_session = context["selected_session"]
    if not config or not selected_session or context["scope_invalid"]:
        flash("Select a valid Attendance year, configuration, and session first.", "warning")
        return redirect(url_for("behavior.attendance"))
    if enrollment is None:
        try:
            enrollment = validate_enrollment_scope(config, enrollment_id)
        except BehaviorValidationError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("behavior.attendance", config_id=config.id, session_id=selected_session.id))

    class_shift = _attendance_report_shift(enrollment, selected_session)
    school_shift_label = {
        "morning": "Gelinka hore",
        "afternoon": "Gelinka dambe",
    }.get(class_shift, "Lama cayimin")
    school_shift_key = class_shift

    raw_date = args.get("attendance_date")
    try:
        report_date = date.fromisoformat(raw_date) if raw_date else date.today()
    except ValueError:
        report_date = date.today()

    if attendance_records is None:
        all_session_records = BehaviorAttendanceRecord.query.filter(
            BehaviorAttendanceRecord.student_enrollment_id == enrollment.id,
            BehaviorAttendanceRecord.behavior_configuration_id == config.id,
            BehaviorAttendanceRecord.behavior_session_id == selected_session.id,
            BehaviorAttendanceRecord.status == "active",
            BehaviorAttendanceRecord.deleted_at.is_(None),
        ).order_by(BehaviorAttendanceRecord.attendance_date).all()
    else:
        all_session_records = attendance_records
    try:
        canonical_score = calculate_session_score(
            config,
            selected_session,
            enrollment,
            behavior_events=behavior_events,
            attendance_records=all_session_records,
        )
    except BehaviorValidationError:
        # Keep historical reports printable while preserving the raw detail
        # rows for an administrator to repair the invalid configuration.
        canonical_score = {}
    linked_exam = selected_session.exam or selected_session.exam_type
    if attendance_records is not None:
        behavior_grade_data = (
            behavior_grade_for_score(selected_session, canonical_score["final_score"])
            if canonical_score.get("final_score") is not None else {}
        )
        behavior_report = {"percentage": canonical_score.get("percentage")}
    else:
        behavior_report = next(
            (
                item for item in get_behavior_report_data(enrollment.student, linked_exam)
                if item.get("configuration_id") == config.id and item.get("session_id") == selected_session.id
            ),
            None,
        ) if linked_exam else None
        behavior_grade_data = (behavior_report.get("grade") or {}) if behavior_report else {}
    behavior_grade = behavior_grade_data.get("grade") or "N/A"

    if active_weekdays is None:
        active_weekdays = {
            item.weekday
            for item in attendance_days(
                config,
                academic_year_level_id=context["selected_level"].id if context["selected_level"] else None,
                school_shift=school_shift_key,
            )
            if item.is_active
        }
    status_keys = {"present", "late", "absent", "excused", "official_leave", SCHOOL_CLOSURE_STATUS_KEY}
    if status_polarities is None:
        status_polarities = {
            item.key: item.polarity
            for item in attendance_statuses(config, active_only=False)
            if item.key in status_keys
        }
    somali_weekdays = {0: "Isniin", 1: "Talaada", 2: "Arbaca", 3: "Khamiis", 4: "Jumca", 5: "Sabti", 6: "Axad"}
    aliases = {
        "joogid": "present",
        "daahid": "late",
        "maqnaansho": "absent",
        "cudurdaar": "excused",
        "fasaxid_rasmi_ah": "official_leave",
        "officialleave": "official_leave",
        "fasax_dugsi": SCHOOL_CLOSURE_STATUS_KEY,
        "maalin_dugsi_xiran": SCHOOL_CLOSURE_STATUS_KEY,
    }

    def report_status_key(value, label=None):
        first_normalized = ""
        for candidate in (value, label):
            normalized = (candidate or "").strip().lower().replace("-", "_").replace(" ", "_")
            if not first_normalized:
                first_normalized = normalized
            resolved = aliases.get(normalized, normalized)
            if resolved in status_keys:
                return resolved
        return first_normalized

    def format_points(value, signed=False):
        if value is None:
            return "-"
        value = Decimal(str(value)).quantize(Decimal("0.001"))
        text = (
            f"{abs(value):.3f}" if signed else f"{value:.3f}"
        ).rstrip("0").rstrip(".") or "0"
        if signed and value > 0:
            return f"+{text}"
        if signed and value < 0:
            return f"-{text}"
        return text

    attendance_ledger = (canonical_score.get("ledger") or {}).get("attendance") or {}
    normalized_attendance = attendance_ledger.get("allocation") is not None
    attendance_status = attendance_ledger.get("status") or "LEGACY_COMPATIBILITY"
    attendance_incomplete = attendance_status == "INCOMPLETE"
    session_projection = attendance_points_projection(all_session_records)
    session_earned_value = attendance_ledger.get("earned_score")
    session_allocation_value = attendance_ledger.get("allocation")
    if not normalized_attendance:
        session_earned_value = session_projection["signed_total"]
    session_grand_display = (
        "INCOMPLETE" if attendance_incomplete else
        f"{format_points(session_earned_value)} / {format_points(session_allocation_value)}"
        if normalized_attendance else format_points(session_earned_value, signed=True)
    )

    def build_month(report_date):
        month_start = report_date.replace(day=1)
        month_end = report_date.replace(day=monthrange(report_date.year, report_date.month)[1])
        records = [item for item in all_session_records if month_start <= item.attendance_date <= month_end]
        record_by_date = {item.attendance_date: item for item in records}
        counts = {key: 0 for key in status_keys}
        for record in records:
            key = report_status_key(record.status_key_snapshot, record.status_label_snapshot)
            if key not in status_keys:
                key = "excused" if record.polarity == "neutral" else ("absent" if record.polarity == "negative" else "present")
            counts[key] += 1
        total_school_days = sum(
            1 for day_number in range(1, month_end.day + 1)
            if month_start.replace(day=day_number).weekday() in active_weekdays
        )
        attended_days = counts["present"] + counts["late"] + counts[SCHOOL_CLOSURE_STATUS_KEY]
        attendance_percentage = round((attended_days / total_school_days) * 100, 1) if total_school_days else 0.0
        overall_label = "EXCELLENT" if attendance_percentage >= 90 else "GOOD" if attendance_percentage >= 75 else "NEEDS SUPPORT"
        donut_denominator = total_school_days or 1
        angles = {
            "donut_present_angle": counts["present"] / donut_denominator * 360,
            "donut_late_angle": counts["late"] / donut_denominator * 360,
            "donut_absent_angle": counts["absent"] / donut_denominator * 360,
            "donut_excused_angle": counts["excused"] / donut_denominator * 360,
            "donut_official_leave_angle": counts["official_leave"] / donut_denominator * 360,
            "donut_school_closure_angle": counts[SCHOOL_CLOSURE_STATUS_KEY] / donut_denominator * 360,
        }

        def calendar_cell(day_value):
            if day_value is None:
                return {"pad": True, "day": ""}
            current = month_start.replace(day=day_value)
            record = record_by_date.get(current)
            key = report_status_key(record.status_key_snapshot, record.status_label_snapshot) if record else ""
            if key not in status_keys and record:
                key = "excused" if record.polarity == "neutral" else ("absent" if record.polarity == "negative" else "present")
            non_school_day = current.weekday() not in active_weekdays
            return {"pad": False, "day": day_value, "holiday": non_school_day, "active": not non_school_day, "key": key, "marker": "N" if non_school_day else ("H" if key == SCHOOL_CLOSURE_STATUS_KEY else "x" if key == "absent" else "." if key == "late" else "-" if key == "excused" else "check" if key == "present" else "")}

        calendar_weeks, week = [], []
        order = [5, 6, 0, 1, 2, 3, 4]
        for _ in range(order.index(month_start.weekday())):
            week.append(calendar_cell(None))
        for day_number in range(1, month_end.day + 1):
            week.append(calendar_cell(day_number))
            if len(week) == 7:
                calendar_weeks.append(week)
                week = []
        if week:
            while len(week) < 7:
                week.append(calendar_cell(None))
            calendar_weeks.append(week)

        absence_rows = []
        monthly_points = attendance_points_projection(records)
        for record in records:
            key = report_status_key(record.status_key_snapshot, record.status_label_snapshot)
            if key not in {"late", "absent", "excused", "official_leave", SCHOOL_CLOSURE_STATUS_KEY}:
                key = "present" if record.polarity == "positive" else ("excused" if record.polarity == "neutral" else "absent")
            label = attendance_status_label(key, record.status_label_snapshot)
            # The report's time column is the time the attendance status was
            # recorded.  Arrival time is separate evidence for lateness and
            # must not replace the recorded timestamp for other statuses.
            display_time = record.attendance_time or (record.created_at.time() if record.created_at else None)
            raw_points = Decimal(str(record.points_applied or 0))
            polarity = (record.polarity or status_polarities.get(key, "neutral")).strip().lower()
            if polarity not in {"positive", "negative", "neutral"}:
                polarity = status_polarities.get(key, "neutral")
            signed_points = -abs(raw_points) if polarity == "negative" else abs(raw_points)
            point_text = format_points(signed_points, signed=True) if signed_points else "0.00"
            tag_label = label
            if key == "late" and record.late_by_minutes is not None:
                tag_label = f"{label} ({record.late_by_minutes} daqiiqo)"
            note_is_auto_generated = bool(getattr(record, "note_is_auto_generated", False) and record.note)
            report_note = (
                auto_attendance_note(enrollment.student.full_name, key, enrollment.student.gender)
                if note_is_auto_generated
                else (record.note or "-")
            )
            absence_rows.append({"date": record.attendance_date, "day": somali_weekdays[record.attendance_date.weekday()], "key": key, "label": label, "tag_label": tag_label, "time": display_time.strftime("%I:%M %p").lstrip("0") if display_time else "-", "points": point_text, "note": report_note or "-", "note_is_auto_generated": bool(note_is_auto_generated and report_note)})

        weekly_max = max(len(active_weekdays), 1)
        trend = []
        for week_number in range(5):
            start_day = week_number * 7 + 1
            end_day = min(start_day + 6, month_end.day)
            values = {key: 0 for key in status_keys}
            for record in records:
                if start_day <= record.attendance_date.day <= end_day:
                    key = report_status_key(record.status_key_snapshot, record.status_label_snapshot)
                    if key not in status_keys:
                        key = "excused" if record.polarity == "neutral" else ("absent" if record.polarity == "negative" else "present")
                    values[key] += 1
            total = sum(values.values())
            trend.append({"total": total, "present": values["present"], "late": values["late"], "absent": values["absent"], "excused": values["excused"], "official_leave": values["official_leave"], "school_closure": values[SCHOOL_CLOSURE_STATUS_KEY], "label": f"Usbuuca {week_number + 1}aad", "range": f"{start_day}-{end_day} {report_date.strftime('%b')}"})

        return {
            "report_date": report_date,
            "month_start": month_start,
            "month_end": month_end,
            "records": records,
            "calendar_weeks": calendar_weeks,
            "counts": SimpleNamespace(**counts),
            "total_school_days": total_school_days,
            "attended_days": attended_days,
            "attendance_percentage": attendance_percentage,
            "overall_label": overall_label,
            **angles,
            "absence_rows": absence_rows,
            "total_positive_points": "INCOMPLETE" if attendance_incomplete else format_points(monthly_points["positive_points"], signed=True),
            "total_negative_points": "INCOMPLETE" if attendance_incomplete else format_points(-monthly_points["negative_points"], signed=True),
            "grand_total_points": session_grand_display,
            "attendance_positive_max": format_points(attendance_ledger.get("positive_capacity")) if normalized_attendance else "-",
            "attendance_negative_max": format_points(attendance_ledger.get("negative_capacity")) if normalized_attendance else "-",
            "attendance_allocation": format_points(session_allocation_value) if normalized_attendance else "-",
            "attendance_remaining": "-" if attendance_incomplete else format_points(attendance_ledger.get("remaining")) if normalized_attendance else "-",
            "attendance_positive_remaining": format_points(attendance_ledger.get("positive_remaining")) if normalized_attendance and not attendance_incomplete else "-",
            "attendance_negative_remaining": format_points(attendance_ledger.get("negative_remaining")) if normalized_attendance and not attendance_incomplete else "-",
            "attendance_earned": "INCOMPLETE" if attendance_incomplete else format_points(session_earned_value, signed=True),
            "attendance_reason": canonical_score.get("attendance_reason") if canonical_score else None,
            "attendance_positive_used": "INCOMPLETE" if attendance_incomplete else format_points(attendance_ledger.get("positive_used")) if normalized_attendance else format_points(session_projection["positive_points"]),
            "attendance_negative_used": "INCOMPLETE" if attendance_incomplete else format_points(attendance_ledger.get("negative_used")) if normalized_attendance else format_points(session_projection["negative_points"]),
            "monthly_positive_points": monthly_points["positive_points"],
            "monthly_negative_points": monthly_points["negative_points"],
            "monthly_total_points": monthly_points["signed_total"],
            "attendance_status": attendance_status,
            "normalized_attendance": normalized_attendance,
            "attendance_incomplete": attendance_incomplete,
            "weekly_max": weekly_max,
            "trend": trend,
            "behavior_grade": behavior_grade,
            "behavior_percentage": behavior_report.get("percentage") if behavior_report else attendance_percentage,
            "session_grand_earned": session_earned_value,
            "session_grand_allocation": session_allocation_value,
        }

    month_keys = sorted({(item.attendance_date.year, item.attendance_date.month) for item in all_session_records})
    if not month_keys:
        month_keys = [(report_date.year, report_date.month)]
    else:
        # Keep the month selected by the caller first, then continue in
        # chronological order so the report opens where the administrator was
        # working while still including the complete session history.
        selected_month_key = (report_date.year, report_date.month)
        if selected_month_key in month_keys:
            month_keys = [selected_month_key] + [key for key in month_keys if key != selected_month_key]
    monthly_reports = [build_month(date(year, month, 1)) for year, month in month_keys]
    return render_template(
        "admin/behavior/attendance_report.html",
        settings=settings if settings is not None else get_settings(),
        config=config,
        session=selected_session,
        enrollment=enrollment,
        student=enrollment.student,
        school_shift_label=school_shift_label,
        school_shift_key=school_shift_key,
        report_date=report_date,
        report=monthly_reports[0],
        monthly_reports=monthly_reports,
        # Compatibility inputs for the existing chart enhancement script; the
        # server-rendered chart itself is generated separately for every page.
        weekly_max=monthly_reports[0]["weekly_max"],
        trend=monthly_reports[0]["trend"],
        # The stylesheet predates the per-month loop and still evaluates the
        # first page's donut angles at template-load time.
        donut_present_angle=monthly_reports[0]["donut_present_angle"],
        donut_late_angle=monthly_reports[0]["donut_late_angle"],
        donut_absent_angle=monthly_reports[0]["donut_absent_angle"],
        donut_excused_angle=monthly_reports[0]["donut_excused_angle"],
        donut_official_leave_angle=monthly_reports[0]["donut_official_leave_angle"],
        attendance_percentage=monthly_reports[0]["attendance_percentage"],
        counts=monthly_reports[0]["counts"],
        total_school_days=monthly_reports[0]["total_school_days"],
        print_mode=args.get("print") == "1",
        portal_read_only=args.get("portal_read_only") == "1",
        portal_back_url=args.get("portal_back_url"),
        portal_download_url=args.get("portal_download_url"),
        portal_download_filename=args.get("portal_download_filename"),
    )


@behavior_bp.route("/attendance/students/<int:enrollment_id>/report")
def attendance_report(enrollment_id):
    return _render_attendance_report(enrollment_id, request.args)


def _combine_attendance_report_html(report_documents):
    """Combine existing per-student A4 reports without changing their layout."""
    documents = [
        html5lib.parse(item, treebuilder="etree", namespaceHTMLElements=False)
        for item in report_documents
    ]
    combined_head = deepcopy(documents[0].find("head"))
    combined_body = ElementTree.Element("body")
    scripts = []

    for document_index, document in enumerate(documents):
        for child in document.find("body"):
            classes = set((child.get("class") or "").split())
            if "report-toolbar" in classes:
                continue
            if child.tag == "script":
                if document_index == 0 and "window.print" not in (child.text or ""):
                    scripts.append(deepcopy(child))
                continue
            if "page" in classes and "last-page" in classes and document_index < len(documents) - 1:
                classes.remove("last-page")
                classes.add("bulk-student-last-page")
                child.set("class", " ".join(sorted(classes)))
            combined_body.append(deepcopy(child))

    combined_head.insert(0, ElementTree.Element("base", href=request.url_root))
    title = combined_head.find("title")
    if title is not None:
        title.text = "Warbixinnada Xaadirinta Ardeyda"
    style = ElementTree.Element("style")
    style.text = "@media print{.report-toolbar{display:none!important}.page.bulk-student-last-page{page-break-after:always;break-after:page}}"
    combined_head.append(style)
    for script in scripts:
        combined_body.append(script)

    root = ElementTree.Element("html", lang="so")
    root.append(combined_head)
    root.append(combined_body)
    return "<!DOCTYPE html>" + html5lib.serialize(
        root,
        tree="etree",
        quote_attr_values="always",
        omit_optional_tags=False,
    )


@behavior_bp.route("/audit/attendance-reports")
def attendance_reports():
    context = _behavior_context(
        request.args.get("year_id"),
        request.args.get("level_id"),
        request.args.get("config_id"),
        request.args.get("class_id"),
        request.args.get("session_id"),
        auto_select_config=False,
    )
    config = context["config"]
    selected_session = context["selected_session"]
    selected_level = context["selected_level"]
    scope_valid = bool(config and selected_session and selected_level and not context["scope_invalid"])
    enrollments = (
        _behavior_enrollments(
            config,
            context["selected_class"].id if context["selected_class"] else None,
            selected_level.id,
            selected_session,
        )
        if scope_valid else []
    )

    if request.args.get("download") == "1":
        if not scope_valid:
            flash("Xulo sannad-dugsiyeedka, heerka, diiwaanka iyo fadhi sax ah.", "warning")
        elif not enrollments:
            flash("Ardey firfircoon lagama helin baaxaddan.", "warning")
        else:
            try:
                # A bulk PDF used to call the complete single-student report
                # path once per enrollment.  That repeated the same scope
                # lookups and issued independent event/attendance queries for
                # every student.  Read the shared ledger once, then hand each
                # report only the rows that belong to that enrollment.
                enrollment_ids = [item.id for item in enrollments]
                attendance_by_enrollment = defaultdict(list)
                for record in (
                    BehaviorAttendanceRecord.query.filter(
                        BehaviorAttendanceRecord.behavior_configuration_id == config.id,
                        BehaviorAttendanceRecord.behavior_session_id == selected_session.id,
                        BehaviorAttendanceRecord.student_enrollment_id.in_(enrollment_ids),
                        BehaviorAttendanceRecord.status == "active",
                        BehaviorAttendanceRecord.deleted_at.is_(None),
                    )
                    .order_by(
                        BehaviorAttendanceRecord.student_enrollment_id.asc(),
                        BehaviorAttendanceRecord.attendance_date.asc(),
                        BehaviorAttendanceRecord.id.asc(),
                    )
                    .all()
                ):
                    attendance_by_enrollment[record.student_enrollment_id].append(record)

                events_by_enrollment = defaultdict(list)
                for event in (
                    BehaviorEvent.query.filter(
                        BehaviorEvent.behavior_configuration_id == config.id,
                        BehaviorEvent.behavior_session_id == selected_session.id,
                        BehaviorEvent.student_enrollment_id.in_(enrollment_ids),
                        BehaviorEvent.status == "active",
                    )
                    .order_by(
                        BehaviorEvent.student_enrollment_id.asc(),
                        BehaviorEvent.occurred_at.asc(),
                        BehaviorEvent.id.asc(),
                    )
                    .all()
                ):
                    events_by_enrollment[event.student_enrollment_id].append(event)

                status_keys = {
                    "present", "late", "absent", "excused", "official_leave",
                    SCHOOL_CLOSURE_STATUS_KEY,
                }
                status_polarities = {
                    item.key: item.polarity
                    for item in attendance_statuses(config, active_only=False)
                    if item.key in status_keys
                }
                active_weekdays_by_shift = {}
                for enrollment in enrollments:
                    school_shift = _attendance_report_shift(enrollment, selected_session)
                    if school_shift in active_weekdays_by_shift:
                        continue
                    active_weekdays_by_shift[school_shift] = {
                        item.weekday
                        for item in attendance_days(
                            config,
                            academic_year_level_id=selected_level.id,
                            school_shift=school_shift,
                        )
                        if item.is_active
                    }

                settings = get_settings()
                report_documents = [
                    _render_attendance_report(
                        enrollment.id,
                        request.args,
                        context=context,
                        enrollment=enrollment,
                        attendance_records=attendance_by_enrollment[enrollment.id],
                        behavior_events=events_by_enrollment[enrollment.id],
                        settings=settings,
                        active_weekdays=active_weekdays_by_shift[
                            _attendance_report_shift(enrollment, selected_session)
                        ],
                        status_polarities=status_polarities,
                    )
                    for enrollment in enrollments
                ]
                combined_html = _combine_attendance_report_html(report_documents)
                pdf_data = html_report_to_pdf(combined_html, request.url_root)
                scope_name = "-".join(
                    value for value in (
                        config.academic_year.name,
                        selected_level.name,
                        context["selected_class"].name if context["selected_class"] else "heer-dhan",
                        selected_session.session_label,
                    ) if value
                )
                filename = re.sub(r"[^A-Za-z0-9_-]+", "-", scope_name).strip("-") or "xaadirin"
                return send_file(
                    BytesIO(pdf_data),
                    mimetype="application/pdf",
                    as_attachment=True,
                    download_name=f"Warbixinta-Xaadirinta-{filename}.pdf",
                )
            except Exception:
                current_app.logger.exception("Could not build bulk Behavior attendance PDF")
                flash("PDF-ga warbixinnada xaadirinta lama abuuri karin. Fadlan mar kale isku day.", "danger")

    return render_template(
        "admin/behavior/attendance_reports.html",
        **context,
        enrollments=enrollments,
    )


def _attendance_redirect(config, session_id=None, attendance_date=None, level_id=None, school_shift=None, class_id=None):
    return redirect(url_for(
        "behavior.attendance",
        config_id=config.id if config else None,
        session_id=session_id,
        level_id=level_id,
        class_id=class_id,
        school_shift=school_shift,
        attendance_date=attendance_date.isoformat() if attendance_date else None,
    ))


def _validated_attendance_settings_shift(config, level_id, school_shift, session_id=None, class_id=None):
    """Validate the settings gelin against the selected session and class."""
    shift = (school_shift or "").strip().lower()
    if not shift:
        return None
    if shift not in ATTENDANCE_SHIFTS:
        raise BehaviorValidationError("Dooro Gelin Hore ama Gelin Dambe.")
    if not config or int(level_id or 0) not in configuration_level_ids(config):
        raise BehaviorValidationError("Heerka xaadirinta kuma jiro habayntan.")
    session = db.session.get(BehaviorSession, _int(session_id)) if session_id else None
    if session and session.behavior_configuration_id != config.id:
        raise BehaviorValidationError("Fadhiga la doortay kuma jiro habayntan.")
    session_shift = (getattr(session, "applicable_shift", None) or "all").strip().lower()
    if session and session_shift in ATTENDANCE_SHIFTS and session_shift != shift:
        raise BehaviorValidationError("Dejinta gelinkani way ka duwan tahay gelinka fadhiga la doortay.")
    school_class = db.session.get(AcademicYearClass, _int(class_id)) if class_id else None
    if class_id and (
        not school_class
        or school_class.academic_year_level_id != int(level_id)
        or school_class.school_shift != shift
    ):
        raise BehaviorValidationError("Gelinka dejintu kuma waafaqsana fasalka la doortay.")
    return shift


@behavior_bp.route("/attendance/statuses/<int:status_id>", methods=["POST"])
def update_attendance_status(status_id):
    item = db.session.get(BehaviorAttendanceStatus, status_id)
    config = db.session.get(BehaviorConfiguration, _int(request.form.get("config_id")))
    wants_json = _wants_json_response()
    try:
        if not item or not config or item.behavior_configuration_id != config.id:
            raise BehaviorValidationError("Attendance status is outside the selected configuration")
        ensure_configuration_editable(config)
        item.label = (request.form.get("label") or "").strip()
        item.polarity = (request.form.get("polarity") or "neutral").strip().lower()
        # Older clients did not submit level_id; preserve their behavior by
        # using the configuration's canonical anchor level.
        level_id = _int(request.form.get("level_id"), config.academic_year_level_id)
        if level_id not in configuration_level_ids(config):
            raise BehaviorValidationError("Attendance status level is outside the selected configuration")
        school_shift = _validated_attendance_settings_shift(
            config,
            level_id,
            request.form.get("school_shift"),
            request.form.get("session_id"),
            request.form.get("class_id"),
        )
        level_points = None
        if request.form.get("points") is not None:
            ensure_status_level_points(config, level_id, school_shift)
            points_value = decimal_value(request.form.get("points"), "Attendance points", minimum="0")
            if school_shift:
                level_points = BehaviorAttendanceStatusShiftLevel.query.filter_by(
                    behavior_attendance_status_id=item.id,
                    behavior_configuration_id=config.id,
                    academic_year_level_id=level_id,
                    school_shift=school_shift,
                ).first()
            else:
                level_points = BehaviorAttendanceStatusLevel.query.filter_by(
                    behavior_attendance_status_id=item.id,
                    behavior_configuration_id=config.id,
                    academic_year_level_id=level_id,
                ).first()
            if not level_points:
                raise BehaviorValidationError("Attendance status points are not configured")
            level_points.points = points_value
            if not school_shift and level_id == config.academic_year_level_id:
                # Keep the legacy configuration-wide fallback aligned with its
                # anchor level without overwriting any other level's override.
                item.points = level_points.points
        # Status availability is automatic.  Keep the legacy column true for
        # old clients and existing databases, but do not accept a user-facing
        # Active checkbox anymore.
        item.is_active = True
        if not item.label or item.polarity not in {"positive", "negative", "neutral"}:
            raise BehaviorValidationError("Attendance status label and polarity are required")
        db.session.commit()
        if wants_json:
            return jsonify(
                success=True,
                status={
                    "id": item.id,
                    "key": item.key,
                    "label": item.label,
                    "polarity": item.polarity,
                    "points": f"{level_points.points:.3f}" if level_points else None,
                    "school_shift": school_shift,
                    "is_active": item.is_active,
                },
            )
        flash("Attendance status updated.", "success")
    except (BehaviorValidationError, ValueError, IntegrityError) as exc:
        db.session.rollback()
        if wants_json:
            return jsonify(success=False, error=str(exc) if not isinstance(exc, IntegrityError) else "Attendance status could not be updated."), 400
        flash(str(exc) if not isinstance(exc, IntegrityError) else "Attendance status could not be updated.", "danger")
    try:
        selected_date = date.fromisoformat(request.form.get("attendance_date"))
    except (TypeError, ValueError):
        selected_date = date.today()
    return _attendance_redirect(
        config,
        _int(request.form.get("session_id")),
        selected_date,
        _int(request.form.get("level_id")),
        (request.form.get("school_shift") or "").strip().lower() or None,
        _int(request.form.get("class_id")),
    )

@behavior_bp.route("/attendance/active-days", methods=["POST"])
def update_attendance_active_days():
    """Autosave the canonical Academic Year Level Attendance calendar."""
    config = db.session.get(BehaviorConfiguration, _int(request.form.get("config_id")))
    wants_json = _wants_json_response()
    try:
        if not config:
            raise BehaviorValidationError("Behavior configuration was not found")
        ensure_configuration_editable(config)
        active_days = {_int(value) for value in request.form.getlist("school_days")}
        level_id = _int(request.form.get("level_id"))
        school_shift = _validated_attendance_settings_shift(
            config,
            level_id,
            request.form.get("school_shift"),
            request.form.get("session_id"),
            request.form.get("class_id"),
        )
        if not school_shift:
            raise BehaviorValidationError("Xulo Gelin Hore ama Gelin Dambe ka hor dejinta maalmaha.")
        before_days, saved_days = apply_shift_attendance_active_days(
            config, active_days, level_id, school_shift
        )
        audit(
            "Behavior Attendance Calendar",
            f"Updated active days for Academic Year Level {level_id} / {school_shift} "
            f"(configuration {config.id}): {sorted(before_days)} -> {sorted(saved_days)}",
        )
        db.session.commit()
        if wants_json:
            return jsonify(
                success=True,
                active_days=sorted(saved_days),
                inactive_days=sorted(set(range(7)) - saved_days),
            )
        flash("Attendance active days saved for this Academic Year Level.", "success")
    except (BehaviorValidationError, ValueError, IntegrityError) as exc:
        db.session.rollback()
        if wants_json:
            return jsonify(success=False, error=str(exc) if not isinstance(exc, IntegrityError) else "Attendance active days could not be saved."), 400
        flash(str(exc) if not isinstance(exc, IntegrityError) else "Attendance active days could not be saved.", "danger")
    try:
        selected_date = date.fromisoformat(request.form.get("attendance_date"))
    except (TypeError, ValueError):
        selected_date = date.today()
    return _attendance_redirect(
        config,
        _int(request.form.get("session_id")),
        selected_date,
        _int(request.form.get("level_id")),
        (request.form.get("school_shift") or "").strip().lower() or None,
        _int(request.form.get("class_id")),
    )
