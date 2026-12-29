from collections import defaultdict
from decimal import Decimal, InvalidOperation
import math
import json
import re
from tempfile import NamedTemporaryFile
from datetime import date, datetime
from types import SimpleNamespace

from flask import Blueprint, abort, current_app, flash, g, has_request_context, jsonify, redirect, render_template, request, send_file, session, url_for
from flask_login import current_user, login_required
from openpyxl import Workbook
from openpyxl.styles import PatternFill, Font
from sqlalchemy import and_ as db_and, func, or_ as db_or
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload

from . import db
from .audit import audit
from .cloudinary_service import cloudinary_thumbnail_url, upload_image
from .import_wizard import normalize_student_phone, process_result_import, process_student_import, result_entry_import_template, student_template
from .models import AcademicYear, AcademicClass, AcademicLevel, AcademicSection, AcademicYearClass, AcademicYearClassSubjectExclusion, AcademicYearLevel, AcademicYearSubject, AttendanceRecord, Exam, ExamType, ExamMarkingConfiguration, GradeScale, IncidentReport, Result, SchoolClass, Setting, Student, StudentCodeAlias, StudentEnrollment, StudentEnrollmentMovement, StudentPortalAccessCode, StudentPortalAccessPolicy, StudentResultsVisibilityRule, Subject, Teacher, LabelTranslation
from .academic_hierarchy import (
    students_for_year_scope_query,
    year_classes,
    year_level_options,
    year_levels,
    year_subjects,
    year_subjects_for_class_scope,
)
from .enrollment_service import (
    EnrollmentValidationError,
    apply_legacy_placement,
    create_enrollment,
    enrollment_placement_for_student,
    execute_bulk_transition,
    get_enrollment_for_student_year,
    ensure_legacy_enrollment_for_student,
    plan_bulk_transition,
    resolve_student_academic_context,
    student_enrollment_scope_query,
    transition_student_enrollment,
    validate_enrollment_scope,
)
from .promotion_service import promotion_operational_status
from .permissions import can, enforce_endpoint_permission
from .security import ALLOWED_PHOTOS, ALLOWED_SHEETS, allowed_file
from .services import DEFAULT_GRADE_SCALES, ScopedSubjectView, academic_decimal_precision, academic_round, attendance_uf_subject_keys, competition_rank_lookup, critical_subject_badges, get_exam_marking_configuration, get_label, get_settings, grade_for, grade_for_from_cache, grade_scale_input_bounds, historical_subjects_for_class_scope, load_grade_scale_cache, performance_tier_for, resolved_subject_maxima, result_payload, resolve_subject_max_score, scoped_legacy_subjects, subject_display_name
from .student_results_portal import announcement_datetime_local_input, result_portal_shift_states
from .attendance_rules import counts_as_exam_sitting
from .behavior_reporting import get_behavior_report_data, get_behavior_scores_for_students
from .deletion_service import PurgeValidationError, purge_student
from .student_identity import student_code_taken
from .student_portal_access import (
    code_status_label,
    generate_access_code,
    normalize_access_code,
    set_code_value,
    shift_label,
    valid_access_code,
)
from .ssn_exam_models import SsnCandidateCoreMap, SsnCoreIntegration, SsnJointExam
from .workspace_context import WORKSPACE_SSN, current_workspace

advanced_results_bp = Blueprint("admin_advanced_results", __name__)


def ordinal(value):
    return f"{value}aad"


def stored_asset_url(path):
    """Return a browser-safe URL for Cloudinary, data, /static, or uploads paths."""
    if not path:
        return None
    value = str(path)
    if value.startswith(("http://", "https://", "data:", "/static/")):
        return value
    if value.startswith("uploads/"):
        return url_for("static", filename=value)
    return url_for("static", filename=f"uploads/{value}")


def _safe_download_name_part(value, fallback):
    """Return one portable filename segment without leaking UI-only characters."""
    invalid_characters = '<>:"/\\\\|?*'
    cleaned = "".join(
        " " if character in invalid_characters or ord(character) < 32 else character
        for character in str(value or "")
    )
    cleaned = " ".join(cleaned.split()).strip(" .")
    return cleaned or fallback


def _school_initials_for_download():
    settings = get_settings()
    school_name = settings.get("school_name") or settings.get("dashboard_title") or "EMS"
    words = re.findall(r"[A-Za-z0-9]+", school_name)
    return "".join(word[0].upper() for word in words[:6]) or "EMS"


def result_workbook_filename(year, exam, academic_class, *, results=False):
    """Build a human-readable workbook name from the currently selected scope."""
    class_name = _safe_download_name_part(getattr(academic_class, "name", None), "Class")
    exam_name = _safe_download_name_part(getattr(exam, "name", None), "Exam")
    year_name = _safe_download_name_part(getattr(year, "name", None), "Academic Year")
    result_prefix = "Natiijada " if results else ""
    return f"{_school_initials_for_download()} - {class_name} - {result_prefix}{exam_name} ({year_name}).xlsx"


@advanced_results_bp.before_request
@login_required
def require_login():
    enforce_endpoint_permission()
    ensure_results_label_seeds()


@advanced_results_bp.app_context_processor
def inject_results_hub_helpers():
    return {"rh_label": get_label, "subject_display_name": subject_display_name}


RESULTS_LABEL_SEEDS = [
    ("hub.brand.school", "so", "Dugsiga — Nidaamka Maamulka", "Shell"),
    ("hub.brand.subtitle", "so", "Results Hub", "Shell"),
    ("hub.user.role", "so", "Maamule · Super Admin", "Shell"),
    ("hub.tab.setup", "so", "Dejinta Nidaamka", "Shell"),
    ("hub.tab.dashboard", "so", "Bogga Guud", "Shell"),
    ("hub.tab.entry", "so", "Gelinta Natiijooyinka", "Shell"),
    ("hub.tab.roster", "so", "Liiska Fasalka", "Shell"),
    ("hub.tab.analytics", "so", "Falanqaynta Xogta", "Shell"),
    ("hub.tab.students", "so", "Maamulka Ardayda", "Shell"),
    ("hub.tab.grades", "so", "Maamulka Darajooyinka", "Shell"),
    ("hub.tab.settings", "so", "Habaynta Nidaamka", "Shell"),
    ("dashboard.eyebrow", "so", "Guudmarka", "Dashboard"),
    ("dashboard.title", "so", "Results Dashboard", "Dashboard"),
    ("dashboard.year", "so", "Sanad Dugsiyeedka", "Dashboard"),
    ("dashboard.exam_type", "so", "Exam Type", "Dashboard"),
    ("dashboard.total_students", "so", "Wadarta Ardayda", "Dashboard"),
    ("dashboard.subjects_entered", "so", "Maadooyinka la Xareeyay", "Dashboard"),
    ("dashboard.completion", "so", "Buuxinta Natiijooyinka", "Dashboard"),
    ("dashboard.active_classes", "so", "Fasallada Firfircoon", "Dashboard"),
    ("dashboard.step_level", "so", "Dooro Level", "Dashboard"),
    ("dashboard.step_class", "so", "Dooro Fasalka", "Dashboard"),
    ("dashboard.no_classes", "so", "Fasallo lama helin level-ka la doortay.", "Dashboard"),
    ("dashboard.select_exam_title", "so", "Dooro imtixaan si aad u aragto dashboard-ka.", "Dashboard"),
    ("entry.eyebrow", "so", "Form 4 · Bileedka 2aad · 2025-2026", "Result Entry"),
    ("entry.title", "so", "Whole-Class Result Entry", "Result Entry"),
    ("entry.subtitle", "so", "Geli dhibcaha ardayda oo dhan hal mar — validation-ka max_score ayaa toos u socda.", "Result Entry"),
    ("entry.unsaved", "so", "isbedel oo aan la kaydin", "Result Entry"),
    ("entry.draft", "so", "Draft", "Result Entry"),
    ("entry.published", "so", "Published", "Result Entry"),
    ("entry.save_all", "so", "Save All", "Result Entry"),
    ("entry.id", "so", "ID", "Result Entry"),
    ("entry.name", "so", "Magaca", "Result Entry"),
    ("entry.reset", "so", "Reset", "Result Entry"),
    ("entry.students", "so", "Students", "Result Entry"),
    ("entry.subjects", "so", "Subjects", "Result Entry"),
    ("roster.eyebrow", "so", "Form 4 · Bileedka 2aad · 2025-2026", "Roster"),
    ("roster.title", "so", "Liiska Natiijada Fasalka", "Roster"),
    ("roster.students", "so", "arday", "Roster"),
    ("roster.export_excel", "so", "Export Excel", "Roster"),
    ("roster.export_pdf", "so", "Export PDF", "Roster"),
    ("roster.search", "so", "Raadi arday ID ama magac...", "Roster"),
    ("roster.student_name", "so", "Magaca", "Roster"),
    ("roster.total", "so", "Total", "Roster"),
    ("roster.grade", "so", "Grade", "Roster"),
    ("analytics.eyebrow", "so", "Form 4 · Bileedka 2aad · 2025-2026", "Analytics"),
    ("analytics.title", "so", "Analytics — Infographic", "Analytics"),
    ("analytics.average", "so", "Celceliska Fasalka", "Analytics"),
    ("analytics.gpa", "so", "GPA Fasalka", "Analytics"),
    ("analytics.pass_rate", "so", "Pass Rate", "Analytics"),
    ("analytics.grade_distribution", "so", "Grade Distribution", "Analytics"),
    ("analytics.subject_performance", "so", "Subject-wise Performance", "Analytics"),
    ("analytics.exam_trend", "so", "Exam-Type Trend", "Analytics"),
    ("analytics.performers", "so", "Top & Bottom Performers", "Analytics"),
    ("analytics.top", "so", "Top 5", "Analytics"),
    ("analytics.bottom", "so", "Bottom 5", "Analytics"),
    ("grades.eyebrow", "so", "Grade Management", "Grade Management"),
    ("grades.title", "so", "Grade Management — Simplified", "Grade Management"),
    ("grades.subtitle", "so", "Academic Year → Exam Type → hal scale oo si toos ah loogu dabaqo dhammaan fasallada imtixaankan qaaday.", "Grade Management"),
    ("grades.applies_to", "so", "Applies To", "Grade Management"),
    ("grades.all_classes", "so", "All Classes", "Grade Management"),
    ("grades.generate", "so", "Generate Scale", "Grade Management"),
    ("grades.grade", "so", "Grade", "Grade Management"),
    ("grades.min", "so", "Min", "Grade Management"),
    ("grades.max", "so", "Max", "Grade Management"),
    ("grades.point", "so", "Point", "Grade Management"),
    ("grades.comment", "so", "Comment", "Grade Management"),
    ("grades.preview", "so", "Preview", "Grade Management"),
    ("grades.save", "so", "Save Grade Scales", "Grade Management"),
    ("settings.labels_title", "so", "Label & Language Customization", "Settings"),
    ("settings.labels_desc", "so", "Halkan waxaad ka bedeli kartaa ereyga/label kasta oo systemka ka muuqda.", "Settings"),
    ("settings.default_language", "so", "Luuqadda Default-ka ah", "Settings"),
    ("settings.add_language", "so", "Ku dar Luuqad", "Settings"),
    ("settings.label_key", "so", "Label Key", "Settings"),
    ("settings.context", "so", "Meesha ka muuqato", "Settings"),
    ("settings.save_labels", "so", "Save Labels", "Settings"),
]


def ensure_results_label_seeds():
    if current_app.config.get("_results_label_seeds_checked"):
        return

    seed_keys = {label_key for label_key, _language, _text, _context in RESULTS_LABEL_SEEDS}
    existing_labels = db.session.query(LabelTranslation).filter(
            LabelTranslation.language_code == "so",
            LabelTranslation.label_key.in_(seed_keys),
        ).all()
    existing_keys = {label.label_key for label in existing_labels}
    old_defaults = {
        "Setup": "Dejinta Nidaamka",
        "Dashboard": "Bogga Guud",
        "Result Entry": "Gelinta Natiijooyinka",
        "Analytics": "Falanqaynta Xogta",
        "Grade Mgmt": "Maamulka Darajooyinka",
        "Grade Management": "Maamulka Darajooyinka",
        "Settings": "Habaynta Nidaamka",
        "Class List": "Liiska Fasalka",
        "Student Management": "Maamulka Ardayda",
    }
    changed_existing = False
    for label in existing_labels:
        replacement = old_defaults.get(label.text_value)
        if replacement:
            label.text_value = replacement
            changed_existing = True
    missing = [
        LabelTranslation(
            label_key=label_key,
            language_code=language_code,
            text_value=text_value,
            context=context,
        )
        for label_key, language_code, text_value, context in RESULTS_LABEL_SEEDS
        if label_key not in existing_keys
    ]
    if missing:
        db.session.add_all(missing)
    if missing or changed_existing:
        try:
            db.session.commit()
        except IntegrityError:
            # Another worker may have seeded the same immutable defaults.
            # Keep the request usable and let the next request re-read labels.
            db.session.rollback()
    current_app.config["_results_label_seeds_checked"] = True


def get_default_academic_year(year_id=None):
    """Return the requested year, otherwise the latest active academic year."""
    if year_id:
        return db.session.get(AcademicYear, year_id)
    return (
        AcademicYear.query.filter_by(is_current=True)
        .order_by(AcademicYear.name.desc(), AcademicYear.id.desc())
        .first()
        or AcademicYear.query.order_by(AcademicYear.name.desc(), AcademicYear.id.desc()).first()
    )


def get_latest_exam_for_year(academic_year):
    """Return the latest active exam for the selected academic year, falling back to any latest exam."""
    if not academic_year:
        return None
    return (
        Exam.query.filter_by(academic_year_id=academic_year.id, is_active=True)
        .order_by(Exam.id.desc())
        .first()
        or
        Exam.query.filter_by(academic_year_id=academic_year.id)
        .order_by(Exam.id.desc())
        .first()
    )


def resolve_exam_for_year(exam_id, academic_year):
    """Resolve canonical or legacy exam IDs inside one academic year.

    Older Results Hub links sometimes carried an ``ExamType.id`` or an
    ``Exam.id`` from a row that was later moved to another year. The two
    tables have separate sequences, so an old first-exam link can otherwise
    be treated as missing (or, before the strict check, silently replaced by
    another exam). Resolve by the same-year exam name only after the direct
    ID check has failed; this keeps the year boundary strict.
    """
    if not academic_year:
        return None
    if not exam_id:
        return get_latest_exam_for_year(academic_year)

    selected_exam = db.session.get(Exam, exam_id)
    if selected_exam and selected_exam.academic_year_id == academic_year.id:
        return selected_exam

    legacy_name = None
    if selected_exam:
        legacy_name = selected_exam.name
    else:
        legacy_exam_type = db.session.get(ExamType, exam_id)
        if legacy_exam_type and legacy_exam_type.academic_year_id == academic_year.id:
            legacy_name = legacy_exam_type.name

    if legacy_name:
        normalized_name = " ".join(legacy_name.casefold().split())
        candidates = (
            Exam.query
            .filter_by(academic_year_id=academic_year.id)
            .order_by(Exam.id.desc())
            .all()
        )
        return next(
            (
                exam
                for exam in candidates
                if " ".join((exam.name or "").casefold().split()) == normalized_name
            ),
            None,
        )

    return None


def validate_exam_year_scope(exam):
    """Validate an exam's optional level/class/section against its school year.

    Exam rows predate the year-aware hierarchy and may contain only a class or
    section, or may point at a legacy row that was later moved. Every Results
    Hub entry point must reject that incomplete scope before a broad enrollment
    query is attempted; otherwise selecting one exam can raise a server error.
    """
    if not exam:
        return True, None

    requested_level_id = exam.academic_level_id
    requested_class_id = exam.academic_class_id
    requested_section_id = exam.academic_section_id
    if not any((requested_level_id, requested_class_id, requested_section_id)):
        return True, None

    scopes = year_levels(exam.academic_year_id)
    mapped_level = next(
        (scope for scope in scopes if scope.legacy_level_id == requested_level_id),
        None,
    ) if requested_level_id else None
    if requested_level_id and not mapped_level:
        return False, "Imtixaankan heerkiisu kuma xirna sannad-dugsiyeedka la doortay."

    class_candidates = []
    if requested_class_id:
        class_candidates = [
            year_class
            for scope in scopes
            if not mapped_level or scope.id == mapped_level.id
            for year_class in year_classes(scope.id)
            if year_class.legacy_class_id == requested_class_id
            and year_class.is_active
        ]
        if not class_candidates:
            return False, "Imtixaankan fasalkiisu kuma xirna sannad-dugsiyeedka la doortay."

    selected_year_class = class_candidates[0] if len(class_candidates) == 1 else None
    if requested_section_id:
        selected_section = db.session.get(AcademicSection, requested_section_id)
        if not selected_section or not selected_section.is_active:
            return False, "Section-ka imtixaankan ku xiran lama helin ama ma aha mid firfircoon."

        if requested_class_id:
            if selected_section.academic_class_id != requested_class_id:
                return False, "Section-ka imtixaanku kuma jiro fasalka imtixaanka ku xiran."
        else:
            section_candidates = [
                year_class
                for scope in scopes
                if not mapped_level or scope.id == mapped_level.id
                for year_class in year_classes(scope.id)
                if year_class.legacy_class_id == selected_section.academic_class_id
                and year_class.is_active
            ]
            if len(section_candidates) != 1:
                return False, "Section-ka imtixaanku kuma xirna fasal si cad oo sannad-dugsiyeedka ah."
            selected_year_class = section_candidates[0]

    if mapped_level and selected_year_class:
        if selected_year_class.academic_year_level_id != mapped_level.id:
            return False, "Fasalka imtixaanku kuma jiro heerka imtixaanka ku xiran."

    return True, None


def subjects_for_scope(exam, level_id=None, class_id=None, student_ids=None):
    """Return subjects assigned to the selected year-aware level."""
    # An explicitly requested level must win over an exam's optional default
    # level.  Analytics iterates real levels one by one; using the exam default
    # there would incorrectly reuse one level's subjects for every level.
    effective_level_id = level_id or (exam.academic_level_id if exam else None)
    if not effective_level_id and class_id:
        academic_class = db.session.get(AcademicClass, class_id)
        effective_level_id = academic_class.academic_level_id if academic_class else None

    if not effective_level_id:
        return []
    if exam and exam.academic_year_id:
        year_level, year_class = _year_scope_ids_from_legacy(
            exam.academic_year_id,
            effective_level_id,
            class_id,
        )
        if not year_level:
            return []
        year_items = year_subjects_for_class_scope(
            exam.academic_year_id,
            year_level.id,
            year_class.id if year_class else None,
            subject_kind="exam",
        )
        mapped_subjects = scoped_legacy_subjects(year_items)
        historical_subjects = historical_subjects_for_class_scope(
            exam,
            year_level.id,
            year_class.id if year_class else None,
            legacy_class_id=class_id,
            student_ids=student_ids,
        )
        subjects_by_id = {subject.id: subject for subject in mapped_subjects}
        subjects_by_id.update(
            {
                subject.id: subject
                for subject in historical_subjects
                if subject.id not in subjects_by_id
            }
        )
        if subjects_by_id:
            return sorted(
                subjects_by_id.values(),
                key=lambda subject: (
                    getattr(subject, "sort_order", 0),
                    str(getattr(subject, "name", "") or "").lower(),
                    subject.id,
                ),
            )
        # A year-scoped exam must never fall back to the global Subject table.
        # An empty year-level subject mapping means the selected context has
        # no configured subjects yet; showing a legacy subject from another
        # year would make the Results Hub look valid while saving the wrong
        # data.
        return []
    return (
        Subject.query.filter_by(academic_level_id=effective_level_id)
        .order_by(Subject.sort_order, Subject.name, Subject.id)
        .all()
    )


def analytics_subject_bridge(academic_year_id, year_level_id=None):
    """Return year-aware subjects and their legacy Result subjects."""
    year_items = year_subjects(academic_year_id, year_level_id, subject_kind="exam")
    legacy_items = []
    seen = set()
    for item in scoped_legacy_subjects(year_items):
        if item.id not in seen:
            legacy_items.append(item)
            seen.add(item.id)
    return year_items, legacy_items


def subjects_for_year_level(exam, year_level_id, academic_year_class_id=None, student_ids=None):
    """Resolve the subject bridge for one enrollment's exact year/class."""
    if not exam or not year_level_id:
        return []
    year_level = db.session.get(AcademicYearLevel, year_level_id)
    if not year_level or year_level.academic_year_id != exam.academic_year_id:
        return []
    year_items = year_subjects(
        exam.academic_year_id,
        year_level.id,
        subject_kind="exam",
        academic_year_class_id=academic_year_class_id,
    )
    subjects = scoped_legacy_subjects(year_items)
    year_class = (
        db.session.get(AcademicYearClass, academic_year_class_id)
        if academic_year_class_id
        else None
    )
    historical_subjects = historical_subjects_for_class_scope(
        exam,
        year_level.id,
        academic_year_class_id,
        legacy_class_id=getattr(year_class, "legacy_class_id", None),
        student_ids=student_ids,
    )
    subjects_by_id = {subject.id: subject for subject in subjects}
    subjects_by_id.update(
        {
            subject.id: subject
            for subject in historical_subjects
            if subject.id not in subjects_by_id
        }
    )
    subjects = sorted(
        subjects_by_id.values(),
        key=lambda subject: (
            getattr(subject, "sort_order", 0),
            str(getattr(subject, "name", "") or "").lower(),
            subject.id,
        ),
    )
    # A year-level without a subject bridge is incomplete setup.  Do not
    # widen the report/result view to the legacy global subject set.
    return subjects


def _year_placement_cache(students, academic_year_id):
    """Load enrollment placements in batches, including legacy-only students.

    Results Hub still supports students created before ``StudentEnrollment``
    became authoritative.  Calling ``resolve_student_academic_context`` for
    every such student turns one dashboard request into an N+1 query chain.
    Resolve the compatibility rows against one in-memory snapshot of the
    year hierarchy instead; the validation rules remain the same as the
    canonical resolver, but the database work is bounded by the scope.
    """
    students = list(students or [])
    student_ids = [student.id for student in students if student]
    placements = {}
    if student_ids:
        enrollments = (
            StudentEnrollment.query.options(
                joinedload(StudentEnrollment.academic_year_level),
                joinedload(StudentEnrollment.academic_year_class).joinedload(
                    AcademicYearClass.academic_year_level
                ),
            )
            .filter(
                StudentEnrollment.academic_year_id == academic_year_id,
                StudentEnrollment.student_id.in_(student_ids),
            )
            .options(joinedload(StudentEnrollment.academic_section))
            .all()
        )
        for enrollment in enrollments:
            year_level = enrollment.academic_year_level
            year_class = enrollment.academic_year_class
            if (
                not year_level
                or not year_class
                or year_level.academic_year_id != academic_year_id
                or year_class.academic_year_level_id != year_level.id
            ):
                placements[(enrollment.student_id, academic_year_id)] = {
                    "source": "unresolved",
                    "origin": "enrollment",
                    "context_status": "unresolved",
                    "academic_year_id": academic_year_id,
                    "enrollment": enrollment,
                    "academic_year_level_id": None,
                    "academic_year_class_id": None,
                    "academic_level_id": None,
                    "academic_class_id": None,
                    "academic_section_id": None,
                    "class_name": None,
                    "level_name": None,
                    "section_name": None,
                }
                continue
            placements[(enrollment.student_id, academic_year_id)] = {
                "source": "enrollment",
                "context_status": "enrollment",
                "enrollment": enrollment,
                "academic_year_id": academic_year_id,
                "academic_year_level_id": year_level.id,
                "academic_year_class_id": year_class.id,
                "academic_level_id": year_level.legacy_level_id,
                "academic_class_id": year_class.legacy_class_id,
                "academic_section_id": enrollment.academic_section_id,
                "class_name": year_class.name,
                "level_name": year_level.name,
                "section_name": (
                    enrollment.academic_section.name
                    if enrollment.academic_section
                    else None
                ),
            }

    legacy_students = [
        student
        for student in students
        if student and (student.id, academic_year_id) not in placements
    ]
    if not legacy_students:
        return placements

    # Resolve the legacy compatibility fields in one pass.  The maps mirror
    # the resolver's exact constraints: one matching year-level and one
    # matching year-class are required before a placement is usable.
    year_levels_snapshot = AcademicYearLevel.query.filter_by(
        academic_year_id=academic_year_id,
    ).all()
    year_level_by_legacy_id = defaultdict(list)
    year_level_by_name = defaultdict(list)
    for year_level in year_levels_snapshot:
        if year_level.legacy_level_id is not None:
            year_level_by_legacy_id[year_level.legacy_level_id].append(year_level)
        if year_level.name:
            year_level_by_name[year_level.name].append(year_level)

    year_level_ids = [year_level.id for year_level in year_levels_snapshot]
    year_classes_snapshot = (
        AcademicYearClass.query.filter(
            AcademicYearClass.academic_year_level_id.in_(year_level_ids)
        ).all()
        if year_level_ids
        else []
    )
    year_class_by_key = defaultdict(list)
    for year_class in year_classes_snapshot:
        if year_class.legacy_class_id is not None:
            year_class_by_key[
                (year_class.academic_year_level_id, year_class.legacy_class_id)
            ].append(year_class)

    legacy_class_ids = {
        student.academic_class_id
        for student in legacy_students
        if student.academic_class_id
    }
    legacy_classes = (
        AcademicClass.query.filter(AcademicClass.id.in_(legacy_class_ids)).all()
        if legacy_class_ids
        else []
    )
    legacy_class_by_id = {legacy_class.id: legacy_class for legacy_class in legacy_classes}
    section_ids = {
        student.academic_section_id
        for student in legacy_students
        if student.academic_section_id
    }
    sections = (
        AcademicSection.query.filter(AcademicSection.id.in_(section_ids)).all()
        if section_ids
        else []
    )
    section_by_id = {section.id: section for section in sections}

    for student in legacy_students:
        key = (student.id, academic_year_id)
        if student.academic_year_id != academic_year_id:
            placements[key] = None
            continue

        legacy_class = legacy_class_by_id.get(student.academic_class_id)
        legacy_level_id = student.academic_level_id
        legacy_class_id = student.academic_class_id
        if not legacy_level_id and legacy_class:
            legacy_level_id = legacy_class.academic_level_id
        if not legacy_class_id and legacy_class:
            legacy_class_id = legacy_class.id

        year_level_candidates = (
            year_level_by_legacy_id.get(legacy_level_id, [])
            if legacy_level_id
            else year_level_by_name.get(student.level, [])
        )
        if len(year_level_candidates) != 1:
            placements[key] = None
            continue
        year_level = year_level_candidates[0]

        year_class_candidates = (
            year_class_by_key.get((year_level.id, legacy_class_id), [])
            if legacy_class_id
            else []
        )
        if legacy_class_id and len(year_class_candidates) != 1:
            placements[key] = None
            continue
        year_class = year_class_candidates[0] if year_class_candidates else None

        section = section_by_id.get(student.academic_section_id)
        if student.academic_section_id and (
            not year_class
            or not section
            or year_class.legacy_class_id != section.academic_class_id
        ):
            placements[key] = None
            continue

        placements[key] = {
            "source": "legacy",
            "context_status": "legacy_compatible",
            "academic_year_id": academic_year_id,
            "enrollment": None,
            "academic_year_level_id": year_level.id,
            "academic_year_class_id": year_class.id if year_class else None,
            "academic_level_id": legacy_level_id,
            "academic_class_id": legacy_class_id,
            "academic_section_id": student.academic_section_id,
            "legacy_academic_level_id": legacy_level_id,
            "legacy_academic_class_id": legacy_class_id,
            "legacy_academic_section_id": student.academic_section_id,
            "class_name": year_class.name if year_class else None,
            "level_name": year_level.name,
            "section_name": section.name if section else None,
        }
    return placements


def _results_dashboard_cache(exam):
    """Share the expensive read-only dashboard snapshot within one request."""
    if has_request_context():
        cache = getattr(g, "_results_dashboard_cache", None)
        if cache is None:
            cache = {}
            g._results_dashboard_cache = cache
    else:
        cache = {}

    cache_key = (exam.id, exam.academic_year_id)
    if cache_key not in cache:
        students = students_for_scope_query(
            exam.academic_year_id,
            exam=exam,
        ).all()
        student_ids = [student.id for student in students]
        published_results = set()
        if student_ids:
            published_results = set(
                Result.query.with_entities(
                    Result.student_id,
                    Result.subject_id,
                )
                .filter(
                    Result.exam_id == exam.id,
                    Result.student_id.in_(student_ids),
                    Result.is_published.is_(True),
                )
                .all()
            )

        cache[cache_key] = {
            "students": students,
            "placement_cache": _year_placement_cache(students, exam.academic_year_id),
            "offering_cache": {},
            "published_results": published_results,
        }
    return cache[cache_key]


def _student_exam_subject_ids(student, exam, *, scoped_subject_ids=None, placement_cache=None, offering_cache=None):
    """Resolve the exam subjects applicable to one student's year/class."""
    if not student or not exam:
        return set()
    placement_cache = placement_cache if placement_cache is not None else {}
    offering_cache = offering_cache if offering_cache is not None else {}
    cache_key = (student.id, exam.academic_year_id)
    if cache_key not in placement_cache:
        placement_cache[cache_key] = resolve_student_academic_context(student, exam.academic_year_id)
    placement = placement_cache[cache_key]

    base_ids = set(scoped_subject_ids) if scoped_subject_ids is not None else None
    if not placement or not placement.get("academic_year_level_id"):
        return base_ids or set()
    if exam.academic_level_id and placement.get("academic_level_id") != exam.academic_level_id:
        return set()
    if exam.academic_class_id and placement.get("academic_class_id") != exam.academic_class_id:
        return set()

    offering_key = (
        exam.academic_year_id,
        placement["academic_year_level_id"],
        placement.get("academic_year_class_id"),
    )
    if offering_key not in offering_cache:
        offering_cache[offering_key] = {
            subject.id
            for subject in subjects_for_year_level(
                exam,
                placement["academic_year_level_id"],
                placement.get("academic_year_class_id"),
                student_ids=[student.id],
            )
        }
    available_ids = offering_cache[offering_key]
    return available_ids.intersection(base_ids) if base_ids is not None else set(available_ids)


def _year_scope_ids_from_legacy(academic_year_id, level_id=None, class_id=None):
    """Map legacy Results Hub selector IDs to the selected year's scopes."""
    cache = None
    cache_key = (academic_year_id, level_id, class_id)
    if has_request_context():
        cache = getattr(g, "_results_year_scope_cache", None)
        if cache is None:
            cache = {}
            g._results_year_scope_cache = cache
        if cache_key in cache:
            return cache[cache_key]

    year_level = None
    if level_id:
        year_level = AcademicYearLevel.query.filter_by(
            academic_year_id=academic_year_id,
            legacy_level_id=level_id,
        ).first()
    year_class = None
    if class_id:
        class_query = (
            AcademicYearClass.query
            .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
            .filter(
                AcademicYearLevel.academic_year_id == academic_year_id,
                AcademicYearClass.legacy_class_id == class_id,
            )
        )
        if year_level:
            class_query = class_query.filter(AcademicYearClass.academic_year_level_id == year_level.id)
        year_class = class_query.first()
        year_level = year_level or (year_class.academic_year_level if year_class else None)
    resolved = (year_level, year_class)
    if cache is not None:
        cache[cache_key] = resolved
    return resolved


def _validate_result_entry_scope(academic_year, exam, level_id, class_id, section_id):
    """Resolve and validate the exact year/level/class/section result scope."""
    if not academic_year or not exam or exam.academic_year_id != academic_year.id:
        return None

    academic_class = db.session.get(AcademicClass, class_id) if class_id else None
    if class_id and (not academic_class or not academic_class.is_active):
        return None
    effective_level_id = level_id or (academic_class.academic_level_id if academic_class else None)
    if not effective_level_id:
        return None
    academic_level = db.session.get(AcademicLevel, effective_level_id)
    if not academic_level or not academic_level.is_active:
        return None
    if academic_class and academic_class.academic_level_id != effective_level_id:
        return None

    year_level, year_class = _year_scope_ids_from_legacy(
        academic_year.id, effective_level_id, class_id
    )
    if (
        not year_level
        or not year_level.is_active
        or (class_id and (not year_class or not year_class.is_active))
    ):
        return None

    if section_id:
        section = db.session.get(AcademicSection, section_id)
        if not section or not section.is_active or not class_id or section.academic_class_id != class_id:
            return None

    return {
        "level_id": effective_level_id,
        "year_level": year_level,
        "year_class": year_class,
    }


def _resolve_ssn_result_scope(ssn_exam_id, selected_exam, selected_year):
    """Resolve the explicit SSN candidate projection for Result Entry.

    Result Entry normally works with the school's complete enrollment scope.
    When an SSN exam is supplied, the mapped core Student ids are the only
    permitted population.  Keeping this guard here makes the adapter fail
    closed without changing the legacy Taysiir path when no SSN id is passed.
    """
    if not ssn_exam_id:
        return None, None
    if current_workspace() != WORKSPACE_SSN:
        return None, "SSN scope-ku wuxuu shaqeeyaa oo keliya marka SSN workspace la doorto."

    ssn_exam = db.session.get(SsnJointExam, ssn_exam_id)
    integration = (
        SsnCoreIntegration.query.filter_by(ssn_exam_id=ssn_exam_id).first()
        if ssn_exam else None
    )
    if not ssn_exam or not integration:
        return None, "SSN exam-kan wali lama xirin core Exam rasmi ah."
    if not selected_exam or integration.core_exam_id != selected_exam.id:
        return None, "SSN scope-ku kuma waafaqsana Exam-ka la doortay."
    if not selected_year or selected_exam.academic_year_id != selected_year.id:
        return None, "SSN exam-ka iyo sannadka la doortay isma waafaqsana."

    student_ids = {
        student_id
        for (student_id,) in db.session.query(SsnCandidateCoreMap.core_student_id)
        .filter(SsnCandidateCoreMap.ssn_exam_id == ssn_exam_id)
        .all()
    }
    if not student_ids:
        return None, "SSN roster-ku wali ma laha core mapping. Marka hore diyaari core roster."

    return {
        "ssn_exam_id": ssn_exam.id,
        "core_exam_id": integration.core_exam_id,
        "student_ids": student_ids,
        "candidate_count": len(student_ids),
    }, None


def students_for_scope_query(
    academic_year_id,
    level_id=None,
    class_id=None,
    section_id=None,
    exam=None,
    *,
    include_ssn_mapped=False,
):
    """Return enrollment-first students for a Results Hub historical scope."""
    effective_level_id = level_id or (exam.academic_level_id if exam else None)
    effective_class_id = class_id or (exam.academic_class_id if exam else None)
    effective_section_id = section_id or (exam.academic_section_id if exam else None)
    year_level, year_class = _year_scope_ids_from_legacy(
        academic_year_id,
        effective_level_id,
        effective_class_id,
    )
    if effective_level_id and not year_level:
        raise EnrollmentValidationError("Selected level is not configured for this academic year")
    if effective_class_id and not year_class:
        raise EnrollmentValidationError("Selected class is not configured for this academic year")
    return student_enrollment_scope_query(
        academic_year_id,
        academic_year_level_id=year_level.id if year_level else None,
        academic_year_class_id=year_class.id if year_class else None,
        academic_section_id=effective_section_id,
        include_ssn_mapped=include_ssn_mapped,
    )


def rank_student_in_scope(student, academic_year_id, exam, subjects, level_id=None, class_id=None, section_id=None):
    """Return the student's competition rank within their class/level scope."""
    if not student or not exam or not subjects:
        return "-"

    scoped_students = students_for_scope_query(
        academic_year_id,
        level_id=level_id,
        class_id=class_id,
        # A class rank must include every section of the same class.
        section_id=None,
        exam=exam,
    ).all()
    if not scoped_students:
        return "-"

    student_ids = [row.id for row in scoped_students]
    results = Result.query.filter(
        Result.exam_id == exam.id,
        Result.student_id.in_(student_ids),
    ).all()
    results_by_student = {}
    for result in results:
        results_by_student.setdefault(result.student_id, {})[result.subject_id] = result

    subject_maxima = resolved_subject_maxima(
        subjects,
        exam=exam,
        academic_level_id=level_id,
    )
    ranked = []
    for scoped_student in scoped_students:
        total_score = 0
        total_max = 0
        student_results = results_by_student.get(scoped_student.id, {})
        for subject in subjects:
            result = student_results.get(subject.id)
            total_score += float(result.score) if result else 0
            total_max += float(subject_maxima.get(subject.id, subject.max_score))
        percentage = round((total_score / total_max * 100), 2) if total_max > 0 else 0
        ranked.append((scoped_student.id, percentage, total_score))

    rank_lookup = competition_rank_lookup({student_id: percentage for student_id, percentage, _total_score in ranked})
    return rank_lookup.get(student.id, "-")


@advanced_results_bp.route("/")
def dashboard():
    """Results Hub landing page - kept as a compatibility route."""
    return redirect(url_for("admin_advanced_results.new_dashboard"))


@advanced_results_bp.route("/new-setup")
def new_setup():
    """Setup wizard - Master Configuration for the entire Results system - Read Only Dashboard"""
    level_id = int_or_none(request.args.get("level_id"))
    return_url = request.args.get("return_url", "").strip()
    if not return_url.startswith("/") or return_url.startswith("//"):
        return_url = None
    
    # Get selected year (current year by default)
    selected_year = AcademicYear.query.filter_by(is_current=True).first()
    selected_level = db.session.get(AcademicLevel, level_id) if level_id else None
    
    # Get all data for Setup wizard
    years = AcademicYear.query.order_by(AcademicYear.name.desc()).all()
    exams = Exam.query.filter_by(academic_year_id=selected_year.id).order_by(Exam.id.desc()).all() if selected_year else []
    # The dashboard cards must reflect the selected year-aware Setup graph.
    # Legacy AcademicLevel/AcademicClass/Subject rows are shared compatibility
    # records and must not leak into this year-scoped summary.
    levels = year_levels(selected_year.id) if selected_year else []
    classes = [year_class for level in levels for year_class in year_classes(level.id)]
    subjects = year_subjects(selected_year.id) if selected_year else []
    
    # Get last configuration update info
    from .models import AuditLog
    last_config_log = AuditLog.query.filter(
        AuditLog.action.like('%Setup%') | 
        AuditLog.action.like('%Configuration%') |
        AuditLog.action.like('%Academic Year%') |
        AuditLog.action.like('%Exam Type%')
    ).order_by(AuditLog.created_at.desc()).first()
    
    last_updated = last_config_log.created_at.strftime('%B %d, %Y at %H:%M') if last_config_log else None
    updated_by = last_config_log.username if last_config_log else 'Unknown'
    
    # Calculate step completion states
    step_states = {
        'academic_year': len(years) > 0,
        'exam_type': len(exams) > 0,
        'levels_classes': False,  # Will check below
        'subjects': False  # Will check below
    }
    
    # Check if any level has at least one class
    total_classes = 0
    for level in levels:
        class_count = len(year_classes(level.id))
        total_classes += class_count
        if class_count > 0:
            step_states['levels_classes'] = True
            break
    
    # Check if subjects are configured
    if subjects:
        step_states['subjects'] = True
    
    # Determine current active step
    if not step_states['academic_year']:
        current_step = 'academic_year'
    elif not step_states['exam_type']:
        current_step = 'exam_type'
    elif not step_states['levels_classes']:
        current_step = 'levels_classes'
    elif not step_states['subjects']:
        current_step = 'subjects'
    else:
        current_step = 'subjects'  # All complete
    
    return render_template(
        "admin/results_setup.html",
        years=years,
        exams=exams,
        levels=levels,
        subjects=subjects,
        classes=classes,
        total_classes=total_classes,
        selected_year=selected_year,
        selected_level=selected_level,
        selected_exam=None,
        step_states=step_states,
        current_step=current_step,
        last_updated=last_updated,
        updated_by=updated_by,
        return_url=return_url,
    )


# Level CRUD Routes for Setup Page
@advanced_results_bp.route("/setup/levels/add", methods=["POST"])
def setup_add_level():
    """Add a new academic level from Setup page"""
    name = request.form.get("name", "").strip()
    
    if not name:
        flash("Level name is required.", "danger")
        return redirect(url_for("admin_advanced_results.new_setup"))

    # Get max sort_order
    from sqlalchemy import func
    max_order = db.session.query(func.max(AcademicLevel.sort_order)).scalar() or 0
    
    level = AcademicLevel(
        name=name,
        sort_order=max_order + 1,
        is_active=True
    )

    db.session.add(level)
    audit("System Setup", f"Added academic level: {level.name}")
    db.session.commit()
    flash("Level added successfully.", "success")
    return redirect(url_for("admin_advanced_results.new_setup"))


@advanced_results_bp.route("/setup/levels/<int:level_id>/edit", methods=["POST"])
def setup_edit_level(level_id):
    """Edit an academic level from Setup page"""
    level = db.session.get(AcademicLevel, level_id)
    if not level:
        flash("Level not found.", "danger")
        return redirect(url_for("admin_advanced_results.new_setup"))
    
    name = request.form.get("name", "").strip()
    if not name:
        flash("Level name is required.", "danger")
        return redirect(url_for("admin_advanced_results.new_setup"))
    
    level.name = name
    audit("System Setup", f"Edited academic level: {level.name}")
    db.session.commit()
    flash("Level updated successfully.", "success")
    return redirect(url_for("admin_advanced_results.new_setup"))


@advanced_results_bp.route("/setup/levels/<int:level_id>/delete", methods=["POST"])
def setup_delete_level(level_id):
    """Delete an academic level from Setup page"""
    level = db.session.get(AcademicLevel, level_id)
    if not level:
        flash("Level not found.", "danger")
        return redirect(url_for("admin_advanced_results.new_setup"))
    
    # Check if level has classes
    if level.classes.count() > 0:
        flash("Cannot delete level with existing classes.", "danger")
        return redirect(url_for("admin_advanced_results.new_setup"))
    
    db.session.delete(level)
    audit("System Setup", f"Deleted academic level: {level.name}")
    db.session.commit()
    flash("Level deleted successfully.", "success")
    return redirect(url_for("admin_advanced_results.new_setup"))


# Class CRUD Routes for Setup Page
@advanced_results_bp.route("/setup/classes/add", methods=["POST"])
def setup_add_class():
    """Add a new academic class from Setup page"""
    academic_level_id = int(request.form.get("academic_level_id"))
    name = request.form.get("name", "").strip()
    
    if not name:
        flash("Class name is required.", "danger")
        return redirect(url_for("admin_advanced_results.new_setup"))
    
    level = db.session.get(AcademicLevel, academic_level_id)
    if not level:
        flash("Academic level not found.", "danger")
        return redirect(url_for("admin_advanced_results.new_setup"))
    
    # Get max sort_order for this level
    from sqlalchemy import func
    max_order = db.session.query(func.max(AcademicClass.sort_order)).filter_by(
        academic_level_id=academic_level_id
    ).scalar() or 0
    
    cls = AcademicClass(
        academic_level_id=academic_level_id,
        name=name,
        sort_order=max_order + 1,
        is_active=True
    )
    
    db.session.add(cls)
    audit("System Setup", f"Added academic class: {cls.name}")
    db.session.commit()
    flash("Class added successfully.", "success")
    return redirect(url_for("admin_advanced_results.new_setup"))


@advanced_results_bp.route("/setup/classes/<int:class_id>/edit", methods=["POST"])
def setup_edit_class(class_id):
    """Edit an academic class from Setup page"""
    cls = db.session.get(AcademicClass, class_id)
    if not cls:
        flash("Class not found.", "danger")
        return redirect(url_for("admin_advanced_results.new_setup"))
    
    name = request.form.get("name", "").strip()
    if not name:
        flash("Class name is required.", "danger")
        return redirect(url_for("admin_advanced_results.new_setup"))
    
    cls.name = name
    audit("System Setup", f"Edited academic class: {cls.name}")
    db.session.commit()
    flash("Class updated successfully.", "success")
    return redirect(url_for("admin_advanced_results.new_setup"))


@advanced_results_bp.route("/setup/classes/<int:class_id>/delete", methods=["POST"])
def setup_delete_class(class_id):
    """Delete an academic class from Setup page"""
    cls = db.session.get(AcademicClass, class_id)
    if not cls:
        flash("Class not found.", "danger")
        return redirect(url_for("admin_advanced_results.new_setup"))
    
    # Check if class has sections
    if cls.sections.count() > 0:
        flash("Cannot delete class with existing sections.", "danger")
        return redirect(url_for("admin_advanced_results.new_setup"))
    
    db.session.delete(cls)
    audit("System Setup", f"Deleted academic class: {cls.name}")
    db.session.commit()
    flash("Class deleted successfully.", "success")
    return redirect(url_for("admin_advanced_results.new_setup"))


@advanced_results_bp.route("/new-dashboard")
def new_dashboard():
    """New results dashboard with auto-selection of active academic year"""
    year_id = int_or_none(request.args.get("year_id"))
    exam_id = int_or_none(request.args.get("exam_id"))
    level_id = int_or_none(request.args.get("level_id"))
    
    selected_year = get_default_academic_year(year_id)
    selected_exam = db.session.get(Exam, exam_id) if exam_id else get_latest_exam_for_year(selected_year)
    if selected_exam and selected_year and selected_exam.academic_year_id != selected_year.id:
        selected_exam = get_latest_exam_for_year(selected_year)
    # Get all years and exams for selectors
    years = AcademicYear.query.order_by(AcademicYear.name.desc()).all()
    exams = Exam.query.filter_by(academic_year_id=selected_year.id).order_by(Exam.id.desc()).all() if selected_year else []

    # Keep the dashboard selectors and every downstream query inside the
    # selected year's hierarchy. Legacy level IDs are still used by the
    # existing templates, but only mapped IDs are exposed here.
    year_level_scopes = year_levels(selected_year.id) if selected_year else []
    levels = year_level_options(selected_year.id) if selected_year else []
    valid_level_ids = {level.id for level in levels}
    selected_level = next((level for level in levels if level.id == level_id), None)

    exam_scope_ready, exam_scope_warning = validate_exam_year_scope(selected_exam)
    
    stats = {
        "total_students": 0,
        "total_subjects": 0,
        "completion_percentage": 0,
        "active_classes": 0,
    }
    class_cards = []
    
    if selected_exam and exam_scope_ready:
        stats = build_dashboard_stats(selected_exam)
        class_cards = build_class_cards(selected_exam, level_filter=selected_level)
    
    return render_template(
        "admin/results_dashboard.html",
        years=years,
        exams=exams,
        levels=levels,
        selected_year=selected_year,
        selected_exam=selected_exam,
        selected_level=selected_level,
        exam_scope_ready=exam_scope_ready,
        exam_scope_warning=exam_scope_warning,
        stats=stats,
        class_cards=class_cards,
        settings=get_settings(),
    )


@advanced_results_bp.route("/class-roster")
def class_roster():
    """Class roster view with all students and their results"""
    import traceback
    import logging
    logger = logging.getLogger(__name__)
    
    try:
        year_id = int_or_none(request.args.get("year_id"))
        exam_id = int_or_none(request.args.get("exam_id"))
        level_id = int_or_none(request.args.get("level_id"))
        class_id = int_or_none(request.args.get("class_id"))
        section_id = int_or_none(request.args.get("section_id"))
        student_id = int_or_none(request.args.get("student_id"))
        search_query = request.args.get("q", "").strip()
    
        selected_year = get_default_academic_year(year_id)
        selected_exam = db.session.get(Exam, exam_id) if exam_id else get_latest_exam_for_year(selected_year)
        if selected_exam and selected_year and selected_exam.academic_year_id != selected_year.id:
            selected_exam = get_latest_exam_for_year(selected_year)
        
        if not selected_year:
            flash("Please select an academic year.", "warning")
            return redirect(url_for("admin_advanced_results.new_dashboard"))

        # Settings are request-wide configuration, not student-specific data.
        # Keep one snapshot for the roster and avoid a settings query per row.
        settings = get_settings()

        years = AcademicYear.query.order_by(AcademicYear.name.desc()).all()
        exams = Exam.query.filter_by(academic_year_id=selected_year.id).order_by(Exam.id.desc()).all() if selected_year else []
        year_level_scopes = year_levels(selected_year.id) if selected_year else []
        levels = year_level_options(selected_year.id) if selected_year else []
        valid_level_ids = {item.id for item in levels}
        requested_level_id = level_id or (selected_exam.academic_level_id if selected_exam else None)
        level_id = requested_level_id if requested_level_id in valid_level_ids else None
        selected_year_level_scope = next(
            (scope for scope in year_level_scopes if scope.legacy_level_id == level_id),
            None,
        )
        mapped_classes = [
            item.legacy_class
            for item in year_classes(selected_year_level_scope.id)
            if item.legacy_class and item.legacy_class.is_active
        ] if selected_year_level_scope else []
        valid_class_ids = {item.id for item in mapped_classes}
        requested_class_id = class_id or (selected_exam.academic_class_id if selected_exam else None)
        class_id = requested_class_id if requested_class_id in valid_class_ids else None
        requested_section_id = section_id or (selected_exam.academic_section_id if selected_exam else None)
        section_id = requested_section_id
        classes = mapped_classes
        if class_id:
            classes = [item for item in mapped_classes if item.id == class_id]
        sections = AcademicSection.query.filter_by(academic_class_id=class_id, is_active=True).order_by(AcademicSection.sort_order, AcademicSection.name).all() if class_id else []
        if section_id and not any(item.id == section_id for item in sections):
            section_id = None

        scope_info = {
            "level": next((level for level in levels if level.id == level_id), None),
            "class": db.session.get(AcademicClass, class_id) if class_id else None,
            "section": db.session.get(AcademicSection, section_id) if section_id else None,
        }
        
        # If no exam selected, show exam selection interface
        if not selected_exam:
            return render_template(
                "admin/class_roster.html",
                selected_year=selected_year,
                selected_exam=None,
                scope_info=scope_info,
                students=[],
                subjects=[],
                years=years,
                exams=exams,
                levels=levels,
                classes=classes,
                sections=sections,
                search_query=search_query,
                settings=settings,
            )
        
        if not (level_id and class_id):
            return render_template(
                "admin/class_roster.html",
                selected_year=selected_year,
                selected_exam=selected_exam,
                scope_info=scope_info,
                students=[],
                subjects=[],
                years=years,
                exams=exams,
                levels=levels,
                classes=classes,
                sections=sections,
                search_query=search_query,
                settings=settings,
            )
        
        # Whole-Class tier colors/ranges are intentionally limited to the
        # Whole-Class PDF/Print report. The interactive roster keeps its
        # normal grade-scale styling and must not inherit PDF-only settings.
        grade_cache = load_grade_scale_cache(selected_exam.id)
        weak_config = None
        fail_config = None

        def cached_grade_for(score):
            return grade_for_from_cache(score, grade_cache)
        
        student_query = students_for_scope_query(
            selected_year.id,
            level_id=level_id,
            class_id=class_id,
            section_id=section_id,
        )
        
        # Apply search filter
        if search_query:
            search_pattern = f"%{search_query}%"
            student_query = student_query.filter(
                db_or(
                    Student.student_code.like(search_pattern),
                    Student.full_name.like(search_pattern)
                )
            )
        
        students = student_query.order_by(Student.full_name).all()
        
        subjects = subjects_for_scope(
            selected_exam,
            level_id=level_id,
            class_id=class_id,
            student_ids=[student.id for student in students],
        )
        subject_maxima = resolved_subject_maxima(
            subjects,
            exam=selected_exam,
            academic_year_level_id=selected_year_level_scope.id if selected_year_level_scope else None,
            academic_level_id=level_id,
        )
        attendance_uf_keys = attendance_uf_subject_keys(
            selected_exam,
            [student.id for student in students],
            [subject.id for subject in subjects],
        )
        
        # Load all published results for this roster in one query. The old
        # loop queried Result once per student, which made navigation latency
        # grow linearly with class size.
        student_ids = [student.id for student in students]
        results_by_student = defaultdict(list)
        if student_ids:
            roster_results = Result.query.filter(
                Result.student_id.in_(student_ids),
                Result.exam_id == selected_exam.id,
                Result.is_published.is_(True),
            ).all()
            for result in roster_results:
                results_by_student[result.student_id].append(result)

        # Build the behavior/attendance projection once for the whole roster.
        # The previous per-student report call issued ledger queries repeatedly
        # during filter reloads and PDF generation.
        from .routes_public import feedback_access_token
        behavior_scores_by_student = {}
        legacy_behavior_reports_by_student = {}
        if selected_year_level_scope:
            behavior_scores_by_student = get_behavior_scores_for_students(
                students,
                selected_exam,
                selected_year_level_scope.id,
            )
        else:
            behavior_placements = _year_placement_cache(students, selected_year.id)
            legacy_behavior_reports_by_student = {
                student.id: get_behavior_report_data(
                    student,
                    selected_exam,
                    placement=behavior_placements.get((student.id, selected_year.id)),
                )
                for student in students
            }

        def behavior_reports_for(student):
            if not selected_year_level_scope:
                return legacy_behavior_reports_by_student.get(student.id, [])
            summary = behavior_scores_by_student.get(student.id) or {}
            reports = []
            for item in (summary.get("by_configuration") or {}).values():
                if not item.get("has_reports"):
                    continue
                reports.append(
                    {
                        "configuration_id": item["configuration_id"],
                        "subject_name": item["subject_name"],
                        "available": True,
                        "session_score": item.get("session_score"),
                        "session_maximum": item.get("session_maximum"),
                        "annual_maximum": item.get("annual_maximum"),
                        "grade_point": item.get("grade_point") or 0,
                        "critical_badge": item.get("critical_badge"),
                    }
                )
            return reports

        # Build results data for each student
        roster_data = []
        for student in students:
            results = results_by_student.get(student.id, [])
            results_dict = {r.subject_id: r for r in results}
            
            # Calculate totals and grades
            total_score = 0
            total_max = 0
            subject_data = []
            
            for subject in subjects:
                result = results_dict.get(subject.id)
                score = float(result.score) if result else 0
                max_score = float(subject_maxima.get(subject.id, subject.max_score))
                percentage = (score / max_score * 100) if max_score > 0 else 0
                
                total_score += score
                total_max += max_score
                
                # Get grade using exam-specific grade scale
                grade_info = cached_grade_for(percentage)
                tier = performance_tier_for(
                    percentage,
                    weak_config,
                    fail_config,
                    raw_score=score,
                    max_score=max_score,
                )
                
                # Apply grade_override if present
                if result and result.grade_override:
                    grade_info = dict(grade_info)
                    grade_info["grade"] = result.grade_override
                
                subject_data.append({
                    "subject": subject,
                    "result": result,
                    "score": score,
                    "max_score": max_score,
                    "percentage": round(percentage, 2),
                    "grade": grade_info,
                    "is_fail": tier["is_fail"],
                    "is_weak": tier["is_weak"],
                    "is_uf": (student.id, subject.id) in attendance_uf_keys,
                    "is_missing": result is None,
                    "status_label": "Natiijo lama gelin" if result is None else "",
                })
            
            overall_percentage = round((total_score / total_max * 100), 2) if total_max > 0 else 0
            overall_grade = cached_grade_for(overall_percentage)
            overall_tier = performance_tier_for(
                overall_percentage,
                weak_config,
                fail_config,
                raw_score=total_score,
                max_score=total_max,
            )

            behavior_reports = behavior_reports_for(student)
            behavior_score = sum(
                float(item.get("session_score") or 0)
                for item in behavior_reports
            )
            behavior_maximum = sum(
                float(item.get("session_maximum") or 0)
                for item in behavior_reports
            )
            total_score += behavior_score
            total_max += behavior_maximum
            overall_percentage = round((total_score / total_max * 100), 2) if total_max > 0 else 0
            overall_grade = cached_grade_for(overall_percentage)
            overall_tier = performance_tier_for(
                overall_percentage,
                weak_config,
                fail_config,
                raw_score=total_score,
                max_score=total_max,
            )

            # Calculate GP (grade point average)
            total_points = sum(s["grade"]["grade_point"] for s in subject_data if s["grade"]["grade_point"])
            behavior_points = sum(
                float(item.get("grade_point") or 0)
                for item in behavior_reports
                if item.get("session_score") is not None
            )
            scored_components = len(subject_data) + sum(
                1 for item in behavior_reports if item.get("session_score") is not None
            )
            gp = academic_round(
                (total_points + behavior_points) / scored_components,
                settings,
            ) if scored_components else 0
            
            roster_data.append({
                "student": student,
                "mg_token": feedback_access_token(student, selected_exam),
                "subject_data": subject_data,
                "total_score": total_score,
                "total_max": total_max,
                "percentage": overall_percentage,
                "grade": overall_grade,
                "is_fail": overall_tier["is_fail"],
                "is_weak": overall_tier["is_weak"],
                "gp": gp,
                "behavior_reports": behavior_reports,
                "behavior_by_config": {
                    item["configuration_id"]: item for item in behavior_reports
                },
            })

        behavior_definitions = []
        seen_behavior_configurations = set()
        for row in roster_data:
            for behavior in row["behavior_reports"]:
                if not behavior.get("available") or behavior["configuration_id"] in seen_behavior_configurations:
                    continue
                seen_behavior_configurations.add(behavior["configuration_id"])
                behavior_definitions.append({
                    "configuration_id": behavior["configuration_id"],
                    "subject_name": behavior["subject_name"],
                    "annual_maximum": behavior["annual_maximum"],
                    "session_maximum": behavior.get("session_maximum"),
                    "critical_badge": behavior.get("critical_badge"),
                })
        
        return render_template(
            "admin/class_roster.html",
            selected_year=selected_year,
            selected_exam=selected_exam,
            scope_info=scope_info,
            students=roster_data,
            subjects=subjects,
            years=years,
            exams=exams,
            levels=levels,
            classes=classes,
            sections=sections,
            search_query=search_query,
            settings=settings,
            weak_config=weak_config,
            fail_config=fail_config,
            behavior_definitions=behavior_definitions,
        )
    except Exception as e:
        logger.error(f"Class roster error: {str(e)}")
        logger.error(traceback.format_exc())
        flash(f"An error occurred while loading class roster: {str(e)}", "danger")
        return redirect(url_for("admin_advanced_results.new_dashboard"))


@advanced_results_bp.route("/student-view")
def student_view():
    """Single student view with detailed results"""
    year_id = int_or_none(request.args.get("year_id"))
    exam_id = int_or_none(request.args.get("exam_id"))
    student_id = int_or_none(request.args.get("student_id"))
    
    # Get selected year, exam, and student
    selected_year = db.session.get(AcademicYear, year_id)
    selected_exam = db.session.get(Exam, exam_id)
    student = db.session.get(Student, student_id)
    
    if not selected_year or not student:
        flash("Invalid selection.", "warning")
        return redirect(url_for("admin_advanced_results.new_dashboard"))
    if not selected_exam or selected_exam.academic_year_id != selected_year.id:
        selected_exam = get_latest_exam_for_year(selected_year)
    if not selected_exam:
        flash("Please select an exam type.", "warning")
        return redirect(url_for("admin_advanced_results.result_entry", year_id=selected_year.id))

    selected_enrollment = get_enrollment_for_student_year(student.id, selected_year.id)
    selected_placement = enrollment_placement_for_student(student, selected_year.id) or {}
    selected_level_id = selected_placement.get("academic_level_id") or student.academic_level_id
    selected_class_id = selected_placement.get("academic_class_id") or student.academic_class_id
    if selected_enrollment:
        subjects = subjects_for_year_level(
            selected_exam,
            selected_enrollment.academic_year_level_id,
            selected_enrollment.academic_year_class_id,
            student_ids=[student.id],
        )
        selected_level_id = selected_enrollment.academic_year_level.legacy_level_id
        selected_class_id = selected_enrollment.academic_year_class.legacy_class_id
    else:
        subjects = subjects_for_scope(
            selected_exam,
            level_id=selected_level_id,
            class_id=selected_class_id,
            student_ids=[student.id],
        )

    year_level_scope = None
    if selected_enrollment:
        year_level_id = selected_enrollment.academic_year_level_id
    else:
        year_level_scope, _year_class_scope = _year_scope_ids_from_legacy(
            selected_year.id,
            selected_level_id,
            selected_class_id,
        )
        year_level_id = year_level_scope.id if year_level_scope else None
    subject_maxima = resolved_subject_maxima(
        subjects,
        exam=selected_exam,
        academic_year_level_id=year_level_id,
        academic_level_id=selected_level_id,
    )
    
    # Get results for this student and exam
    results = Result.query.filter_by(student_id=student.id, exam_id=selected_exam.id).all()
    results_dict = {r.subject_id: r for r in results}
    
    # Resolve grades through the shared Grade Management cache.
    grade_cache = load_grade_scale_cache(selected_exam.id)

    def cached_grade_for(score):
        return grade_for_from_cache(score, grade_cache)

    # Build subject data
    subject_data = []
    total_score = 0
    total_max = 0
    grade_distribution = {}
    
    for subject in subjects:
        result = results_dict.get(subject.id)
        score = float(result.score) if result else 0
        max_score = float(subject_maxima.get(subject.id, subject.max_score))
        percentage = (score / max_score * 100) if max_score > 0 else 0
        
        total_score += score
        total_max += max_score
        
        # Get grade using exam-specific grade scale
        grade_info = cached_grade_for(percentage)
        
        # Apply grade_override if present
        if result and result.grade_override:
            grade_info = dict(grade_info)
            grade_info["grade"] = result.grade_override
        grade_distribution[grade_info["grade"]] = grade_distribution.get(grade_info["grade"], 0) + 1
        
        subject_data.append({
            "subject": subject,
            "result": result,
            "score": score,
            "max_score": max_score,
            "pass_mark": academic_round(max_score * 0.5, get_settings()),
            "percentage": round(percentage, 2),
            "grade": grade_info,
            "remark": grade_info.get("comment") or ("Pass" if grade_info.get("is_pass") else "Needs Improvement"),
            "is_missing": result is None,
            "status_label": "Natiijo lama gelin" if result is None else "",
        })
    
    overall_percentage = round((total_score / total_max * 100), 2) if total_max > 0 else 0
    overall_grade = cached_grade_for(overall_percentage)
    
    # Calculate GP
    total_points = sum(s["grade"]["grade_point"] for s in subject_data if s["grade"]["grade_point"])
    gp = academic_round(total_points / len(subject_data), get_settings()) if subject_data else 0
    status = "Passed" if overall_grade.get("is_pass") else "Failed"
    rank = rank_student_in_scope(
        student,
        selected_year.id,
        selected_exam,
        subjects,
        level_id=selected_level_id,
        class_id=selected_class_id,
        section_id=None,
    )
    
    student_view_settings = get_settings()
    student_view_precision = academic_decimal_precision(student_view_settings)
    student_view_step = {0: "1", 1: "0.1", 2: "0.01", 3: "0.001"}[student_view_precision]
    return render_template(
        "admin/student_view.html",
        years=AcademicYear.query.order_by(AcademicYear.name.desc()).all(),
        exams=Exam.query.filter_by(academic_year_id=selected_year.id).order_by(Exam.id.desc()).all(),
        selected_year=selected_year,
        selected_exam=selected_exam,
        student=student,
        selected_placement=selected_placement,
        subject_data=subject_data,
        total_score=total_score,
        total_max=total_max,
        percentage=overall_percentage,
        grade=overall_grade,
        gp=gp,
        rank=rank,
        status=status,
        grade_distribution=grade_distribution,
        settings=student_view_settings,
        decimal_step=student_view_step,
    )


@advanced_results_bp.route("/bulk", methods=["POST"])
def bulk():
    ids = [int(value) for value in request.form.getlist("result_ids") if value.isdigit()]
    action = request.form.get("action", "")
    if not ids:
        flash("Select result rows first.", "warning")
        return redirect(url_for("admin_advanced_results.dashboard"))
    rows = Result.query.filter(Result.id.in_(ids)).all()
    if action == "publish":
        for row in rows:
            row.is_published = True
        audit("Result Publishing", f"Bulk published {len(rows)} result rows")
    elif action == "unpublish":
        for row in rows:
            row.is_published = False
        audit("Result Publishing", f"Bulk unpublished {len(rows)} result rows")
    elif action == "lock":
        for row in rows:
            row.student.is_result_locked = True
            row.student.lock_reason = "Locked from advanced results."
        audit("Result Locking", f"Bulk locked {len(rows)} result rows")
    elif action == "unlock":
        for row in rows:
            row.student.is_result_locked = False
            row.student.lock_reason = ""
        audit("Result Locking", f"Bulk unlocked {len(rows)} result rows")
    elif action == "delete":
        for row in rows:
            db.session.delete(row)
        audit("Result Publishing", f"Bulk deleted {len(rows)} result rows")
    else:
        abort(400)
    db.session.commit()
    flash("Bulk result action completed.", "success")
    return redirect(url_for("admin_advanced_results.dashboard"))


@advanced_results_bp.route("/export.xlsx")
def export_excel():
    """Original advanced results Excel export - kept for backward compatibility"""
    filters = result_filters()
    wb = Workbook()
    ws = wb.active
    ws.title = "Advanced Results"
    ws.append(["Academic Year", "Exam", "Level", "Class", "Section", "Student ID", "Student Name", "Subject", "Score", "Published", "Locked"])
    for row in result_query(filters).order_by(Result.updated_at.desc()).all():
        placement = enrollment_placement_for_student(row.student, row.exam.academic_year_id) or {}
        ws.append([
            row.exam.academic_year.name,
            row.exam.name,
            placement.get("level_name") or row.student.level or "",
            placement.get("class_name") or (row.student.school_class.name if row.student.school_class else ""),
            placement.get("section_name") or row.student.section or "",
            row.student.student_code,
            row.student.full_name,
            row.subject.name,
            float(row.score),
            row.is_published,
            row.student.is_result_locked,
        ])
    audit("Result Export", "Exported advanced results")
    db.session.commit()
    tmp = NamedTemporaryFile(delete=False, suffix=".xlsx")
    wb.save(tmp.name)
    tmp.close()
    return send_file(tmp.name, as_attachment=True, download_name="advanced_results.xlsx")


@advanced_results_bp.route("/export-student-pdf")
def export_student_pdf():
    """Export single student results as PDF"""
    year_id = int_or_none(request.args.get("year_id"))
    exam_id = int_or_none(request.args.get("exam_id"))
    student_id = int_or_none(request.args.get("student_id"))
    
    selected_year = db.session.get(AcademicYear, year_id)
    selected_exam = db.session.get(Exam, exam_id)
    student = db.session.get(Student, student_id)
    
    if not selected_year or not selected_exam or not student:
        abort(404)
    if selected_exam.academic_year_id != selected_year.id:
        abort(400)
    
    selected_placement = enrollment_placement_for_student(student, selected_year.id)
    if not selected_placement:
        abort(404)
    from .routes_public import feedback_access_token, public_result_scope
    from .verification import verification_payload

    payload = result_payload(student, exam=selected_exam, public_only=False)
    payload["verification"] = verification_payload(student, selected_exam)
    payload["generated_at"] = datetime.now()
    settings = get_settings()
    name_parts = (student.full_name or "Student").split()[:2]
    filename = f"{_safe_download_name_part(' '.join(name_parts), 'Student')} - {_safe_download_name_part(selected_exam.name, 'Exam')} ({_safe_download_name_part(selected_year.name, 'Academic Year')}).pdf"
    return render_template(
        "print_report.html",
        result=payload,
        result_scope=public_result_scope(student, selected_exam),
        settings=settings,
        feedback_token=feedback_access_token(student, selected_exam),
        download_mode=True,
        download_filename=filename,
    )


def get_report_tier_configs(year_id=None, exam_id=None, level_id=None):
    """Retrieve Weak and Fail Tier configurations for Whole-Class Report."""
    weak_key = f"weak_tier_{year_id or 0}_{exam_id or 0}_{level_id or 0}"
    fail_key = f"fail_tier_{year_id or 0}_{exam_id or 0}_{level_id or 0}"

    default_weak = {"min": 50.0, "max": 59.99, "bg_color": "#F5A400", "color": "#F5A400", "text_color": "#ffffff", "basis": "percentage"}
    default_fail = {"min": 0.0, "max": 49.99, "bg_color": "#DC2626", "color": "#DC2626", "text_color": "#ffffff", "basis": "percentage"}

    def _valid_range(value, fallback, basis):
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return fallback
        if not parsed.is_finite() or parsed < 0 or (basis == "percentage" and parsed > 100):
            return fallback
        return float(parsed)

    def _valid_color(value, fallback):
        candidate = str(value or "").strip()
        return candidate if re.fullmatch(r"#[0-9A-Fa-f]{6}", candidate) else fallback

    def _normalize_config(value, default_dict):
        if not isinstance(value, dict):
            return None
        raw_basis = str(value.get("basis") or "").strip().lower()
        # Older settings had no unit field. Small ranges such as 0-4.5 and
        # 5-5.9 came from marks out of 9/10, not percentages.
        if raw_basis in {"percentage", "points"}:
            basis = raw_basis
        else:
            try:
                legacy_max = max(float(value.get("min") or 0), float(value.get("max") or 0))
            except (TypeError, ValueError):
                legacy_max = 100
            basis = "points" if legacy_max <= 10 else "percentage"
        minimum = _valid_range(value.get("min"), default_dict["min"], basis)
        maximum = _valid_range(value.get("max"), default_dict["max"], basis)
        if minimum > maximum:
            minimum, maximum = default_dict["min"], default_dict["max"]
        background = _valid_color(
            value.get("bg_color") or value.get("color"),
            default_dict["bg_color"],
        )
        text = _valid_color(value.get("text_color"), default_dict["text_color"])
        return {
            "min": minimum,
            "max": maximum,
            "bg_color": background,
            "color": background,
            "text_color": text,
            "basis": basis,
        }

    # get_settings() is request-cached. Loading the settings map once avoids
    # two point-lookups for every exam/level combination in a trend snapshot.
    settings = get_settings()

    def _load_setting(key, default_dict):
        value = settings.get(key)
        if value:
            try:
                res = json.loads(value)
                return _normalize_config(res, default_dict)
            except Exception:
                pass
        return None

    def _load_first(keys, default_dict):
        for key in keys:
            config = _load_setting(key, default_dict)
            if config is not None:
                return config
        return default_dict

    # Keep the scope hierarchy explicit. A setting saved before an exam or
    # level was selected must still be usable as the academic-year fallback
    # for the Whole-Class PDF; otherwise the form appears to save but the PDF
    # silently falls back to its defaults.
    weak_keys = [weak_key]
    fail_keys = [fail_key]
    if level_id:
        weak_keys.append(f"weak_tier_{year_id or 0}_{exam_id or 0}_0")
        fail_keys.append(f"fail_tier_{year_id or 0}_{exam_id or 0}_0")
    if year_id:
        weak_keys.append(f"weak_tier_{year_id}_0_0")
        fail_keys.append(f"fail_tier_{year_id}_0_0")
    if exam_id and not year_id:
        weak_keys.append(f"weak_tier_0_{exam_id}_0")
        fail_keys.append(f"fail_tier_0_{exam_id}_0")
    weak_keys.extend(["weak_tier_global", "weak_tier_0_0_0"])
    fail_keys.extend(["fail_tier_global", "fail_tier_0_0_0"])

    weak_cfg = _load_first(dict.fromkeys(weak_keys), default_weak)
    fail_cfg = _load_first(dict.fromkeys(fail_keys), default_fail)

    return {
        "weak": weak_cfg,
        "fail": fail_cfg,
    }


def save_report_tier_configs(year_id, exam_id, level_id, weak_min, weak_max, weak_bg, weak_text, fail_min, fail_max, fail_bg, fail_text, basis="percentage"):
    """Save Weak and Fail tier configurations for a scope."""
    basis = str(basis or "percentage").strip().lower()
    if basis not in {"percentage", "points"}:
        raise ValueError("Range basis must be percentage or points.")

    def _range_value(value, label):
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(f"{label} must be a valid number.") from exc
        if not parsed.is_finite() or parsed < 0 or (basis == "percentage" and parsed > 100):
            limit = "0 and 100" if basis == "percentage" else "zero or greater"
            raise ValueError(f"{label} must be between {limit}.")
        return float(parsed)

    def _color(value, label):
        candidate = str(value or "").strip()
        if not re.fullmatch(r"#[0-9A-Fa-f]{6}", candidate):
            raise ValueError(f"{label} must be a 6-digit hexadecimal color.")
        return candidate

    weak_min_value = _range_value(weak_min, "Weak minimum")
    weak_max_value = _range_value(weak_max, "Weak maximum")
    fail_min_value = _range_value(fail_min, "Fail minimum")
    fail_max_value = _range_value(fail_max, "Fail maximum")
    if weak_min_value > weak_max_value or fail_min_value > fail_max_value:
        raise ValueError("Each tier minimum must be less than or equal to its maximum.")
    weak_bg_value = _color(weak_bg, "Weak highlight color")
    weak_text_value = _color(weak_text, "Weak text color")
    fail_bg_value = _color(fail_bg, "Fail highlight color")
    fail_text_value = _color(fail_text, "Fail text color")

    if year_id or exam_id or level_id:
        weak_key = f"weak_tier_{year_id or 0}_{exam_id or 0}_{level_id or 0}"
        fail_key = f"fail_tier_{year_id or 0}_{exam_id or 0}_{level_id or 0}"
    else:
        weak_key = "weak_tier_global"
        fail_key = "fail_tier_global"

    s_weak = db.session.get(Setting, weak_key) or Setting(key=weak_key)
    s_weak.value = json.dumps({
        "min": weak_min_value,
        "max": weak_max_value,
        "bg_color": weak_bg_value,
        "color": weak_bg_value,
        "text_color": weak_text_value,
        "basis": basis,
    })
    db.session.add(s_weak)

    s_fail = db.session.get(Setting, fail_key) or Setting(key=fail_key)
    s_fail.value = json.dumps({
        "min": fail_min_value,
        "max": fail_max_value,
        "bg_color": fail_bg_value,
        "color": fail_bg_value,
        "text_color": fail_text_value,
        "basis": basis,
    })
    db.session.add(s_fail)

    db.session.commit()


def get_weak_tier_config(year_id=None, exam_id=None, level_id=None):
    return get_report_tier_configs(year_id, exam_id, level_id)["weak"]


def save_weak_tier_config(year_id, exam_id, level_id, min_score, max_score, color):
    cfgs = get_report_tier_configs(year_id, exam_id, level_id)
    fail_c = cfgs["fail"]
    basis = cfgs["weak"].get("basis") or fail_c.get("basis") or "percentage"
    save_report_tier_configs(year_id, exam_id, level_id, min_score, max_score, color, "#ffffff", fail_c["min"], fail_c["max"], fail_c["bg_color"], fail_c["text_color"], basis)


@advanced_results_bp.route("/export-class-pdf")
def export_class_pdf():
    """Export class results as PDF mark sheet (Whole-Class Result Report)"""
    year_id = int_or_none(request.args.get("year_id"))
    exam_id = int_or_none(request.args.get("exam_id"))
    level_id = int_or_none(request.args.get("level_id"))
    class_id = int_or_none(request.args.get("class_id"))
    section_id = int_or_none(request.args.get("section_id"))
    include_behavior_attendance = (request.args.get("include_behavior", "1") or "1").strip().lower() not in {"0", "false", "no", "off"}
    
    selected_year = db.session.get(AcademicYear, year_id)
    selected_exam = db.session.get(Exam, exam_id)
    
    if not selected_year or not selected_exam:
        abort(404)
    if not (level_id and class_id):
        abort(400)
    
    students = (
        students_for_scope_query(
            year_id,
            level_id=level_id,
            class_id=class_id,
            section_id=section_id,
        )
        .order_by(Student.full_name)
        .all()
    )
    subjects = subjects_for_scope(
        selected_exam,
        level_id=level_id,
        class_id=class_id,
        student_ids=[student.id for student in students],
    )
    year_level_scope, _year_class_scope = _year_scope_ids_from_legacy(
        selected_year.id,
        level_id,
        class_id,
    )
    subject_maxima = resolved_subject_maxima(
        subjects,
        exam=selected_exam,
        academic_year_level_id=year_level_scope.id if year_level_scope else None,
        academic_level_id=level_id,
    )
    attendance_uf_keys = (
        attendance_uf_subject_keys(
            selected_exam,
            [student.id for student in students],
            [subject.id for subject in subjects],
        )
        if include_behavior_attendance else set()
    )
    results_by_student = defaultdict(dict)
    if students:
        published_results = Result.query.filter(
            Result.student_id.in_([student.id for student in students]),
            Result.exam_id == selected_exam.id,
            Result.is_published.is_(True),
        ).all()
        for result in published_results:
            results_by_student[result.student_id][result.subject_id] = result
    behavior_scores_by_student = {}
    legacy_behavior_reports_by_student = {}
    if include_behavior_attendance and year_level_scope:
        behavior_scores_by_student = get_behavior_scores_for_students(
            students,
            selected_exam,
            year_level_scope.id,
        )
    elif include_behavior_attendance:
        behavior_placements = _year_placement_cache(students, selected_year.id)
        legacy_behavior_reports_by_student = {
            student.id: get_behavior_report_data(
                student,
                selected_exam,
                placement=behavior_placements.get((student.id, selected_year.id)),
            )
            for student in students
        }

    def behavior_reports_for(student):
        if not year_level_scope:
            return legacy_behavior_reports_by_student.get(student.id, [])
        summary = behavior_scores_by_student.get(student.id) or {}
        reports = []
        for item in (summary.get("by_configuration") or {}).values():
            if not item.get("has_reports"):
                continue
            reports.append(
                {
                    "configuration_id": item["configuration_id"],
                    "subject_name": item["subject_name"],
                    "available": True,
                    "session_score": item.get("session_score"),
                    "session_maximum": item.get("session_maximum"),
                    "annual_maximum": item.get("annual_maximum"),
                    "grade_point": item.get("grade_point") or 0,
                    "critical_badge": item.get("critical_badge"),
                }
            )
        return reports

    behavior_reports_by_student = {
        student.id: behavior_reports_for(student)
        for student in students
    }
    critical_badges = critical_subject_badges(
        selected_exam,
        year_level_scope.id if year_level_scope else None,
    )
    
    # Resolve grades through the shared Grade Management cache.
    grade_cache = load_grade_scale_cache(selected_exam.id)

    def cached_grade_for(score):
        return grade_for_from_cache(score, grade_cache)
    
    report_tiers = get_report_tier_configs(year_id=year_id, exam_id=exam_id, level_id=level_id)
    weak_config = report_tiers["weak"]
    fail_config = report_tiers["fail"]

    # Build roster data
    roster_data = []
    from .routes_public import feedback_access_token
    for student in students:
        results_dict = results_by_student.get(student.id, {})
        
        total_score = 0
        total_max = 0
        subject_data = []
        
        for subject in subjects:
            result = results_dict.get(subject.id)
            score = float(result.score) if result else 0
            max_score = float(subject_maxima.get(subject.id, subject.max_score))
            percentage = (score / max_score * 100) if max_score > 0 else 0
            
            total_score += score
            total_max += max_score
            
            grade_info = cached_grade_for(percentage)
            
            # Apply grade_override if present
            if result and result.grade_override:
                grade_info = dict(grade_info)
                grade_info["grade"] = result.grade_override

            tier = performance_tier_for(
                percentage,
                weak_config,
                fail_config,
                raw_score=score,
                max_score=max_score,
            )
            is_fail = tier["is_fail"]
            is_weak = tier["is_weak"]

            subject_data.append({
                "subject_id": subject.id,
                "score": score,
                "percentage": round(percentage, 2),
                "grade": grade_info,
                "is_fail": is_fail,
                "is_weak": is_weak,
                "is_uf": (student.id, subject.id) in attendance_uf_keys,
                "is_missing": result is None,
                "status_label": "Natiijo lama gelin" if result is None else "",
                "is_critical": subject.id in critical_badges,
                "critical_badge": critical_badges.get(subject.id),
            })
        
        overall_percentage = round((total_score / total_max * 100), 2) if total_max > 0 else 0
        overall_grade = cached_grade_for(overall_percentage)
        overall_tier = performance_tier_for(
            overall_percentage,
            weak_config,
            fail_config,
            raw_score=total_score,
            max_score=total_max,
        )
        overall_fail = overall_tier["is_fail"]
        overall_weak = overall_tier["is_weak"]
        behavior_reports = behavior_reports_by_student.get(student.id, [])
        behavior_score = sum(
            float(item.get("session_score") or 0)
            for item in behavior_reports
        )
        behavior_maximum = sum(
            float(item.get("session_maximum") or 0)
            for item in behavior_reports
        )
        total_score += behavior_score
        total_max += behavior_maximum
        overall_percentage = round((total_score / total_max * 100), 2) if total_max > 0 else 0
        overall_grade = cached_grade_for(overall_percentage)
        overall_tier = performance_tier_for(
            overall_percentage,
            weak_config,
            fail_config,
            raw_score=total_score,
            max_score=total_max,
        )
        overall_fail = overall_tier["is_fail"]
        overall_weak = overall_tier["is_weak"]

        roster_data.append({
            "student": student,
            "mg_token": feedback_access_token(student, selected_exam),
            "subject_data": subject_data,
            "behavior_reports": behavior_reports,
            "behavior_by_config": {
                item["configuration_id"]: item for item in behavior_reports
            },
            "total_score": total_score,
            "total_max": total_max,
            "percentage": overall_percentage,
            "grade": overall_grade,
            "is_fail": overall_fail,
            "is_weak": overall_weak,
        })

    behavior_definitions = []
    seen_behavior_configurations = set()
    for row in roster_data:
        for behavior in row["behavior_reports"]:
            configuration_id = behavior["configuration_id"]
            if configuration_id in seen_behavior_configurations:
                continue
            seen_behavior_configurations.add(configuration_id)
            behavior_definitions.append(
                {
                    "configuration_id": configuration_id,
                    "subject_name": behavior["subject_name"],
                    "annual_maximum": behavior["annual_maximum"],
                    "session_maximum": behavior.get("session_maximum"),
                    "critical_badge": behavior.get("critical_badge"),
                }
            )

    ranked_data = sorted(roster_data, key=lambda row: (row["percentage"], row["total_score"]), reverse=True)
    rank_lookup = competition_rank_lookup({row["student"].id: row["percentage"] for row in ranked_data})
    for row in ranked_data:
        row["rank"] = rank_lookup.get(row["student"].id, 0)
        row["rank_label"] = ordinal(row["rank"]) if row["rank"] else "-"
    
    roster_data = ranked_data
    
    # Calculate class stats
    class_total_obtained = round(sum(row["total_score"] for row in roster_data), 2)
    class_total_maximum = round(sum(row["total_max"] for row in roster_data), 2)
    class_average = (
        round(class_total_obtained / class_total_maximum * 100, 2)
        if class_total_maximum > 0
        else 0
    )
    highest_total = round(max((row["total_score"] for row in roster_data), default=0), 2)
    lowest_total = round(min((row["total_score"] for row in roster_data), default=0), 2)
    average_total = round(class_total_obtained / len(roster_data), 2) if roster_data else 0
    passed_count = sum(1 for row in roster_data if not row["is_fail"])
    failed_count = sum(1 for row in roster_data if row["is_fail"])
    pass_rate = round((passed_count / len(roster_data) * 100), 2) if roster_data else 0
    highest_score = round(max((row["percentage"] for row in roster_data), default=0), 2)
    lowest_score = round(min((row["percentage"] for row in roster_data), default=0), 2)
    subject_stats = []
    total_students_for_stats = len(roster_data)
    for index, subject in enumerate(subjects):
        entries = [
            row["subject_data"][index]
            for row in roster_data
            if index < len(row["subject_data"])
        ]
        scores = [float(entry["score"]) for entry in entries]
        entered_count = sum(1 for entry in entries if not entry["is_missing"])
        missing_count = sum(1 for entry in entries if entry["is_missing"])
        passed_subject_count = sum(
            1
            for entry in entries
            if not entry["is_missing"] and not entry["is_fail"]
        )
        subject_total_obtained = round(sum(scores), 2)
        subject_maximum = float(subject_maxima.get(subject.id, subject.max_score))
        subject_total_maximum = round(subject_maximum * total_students_for_stats, 2)
        subject_average_percentage = (
            round(subject_total_obtained / subject_total_maximum * 100, 2)
            if subject_total_maximum > 0
            else 0
        )
        subject_stats.append({
            "subject": subject,
            "highest": round(max(scores), 2) if scores else 0,
            "lowest": round(min(scores), 2) if scores else 0,
            "average": round(subject_total_obtained / len(entries), 2) if entries else 0,
            "total_obtained": subject_total_obtained,
            "total_maximum": subject_total_maximum,
            "average_percentage": subject_average_percentage,
            "entered_count": entered_count,
            "missing_count": missing_count,
            "passed_count": passed_subject_count,
            "total_count": total_students_for_stats,
            "pass_rate": round(
                passed_subject_count / total_students_for_stats * 100, 2
            )
            if total_students_for_stats
            else 0,
            "coverage_rate": round(
                entered_count / total_students_for_stats * 100, 2
            )
            if total_students_for_stats
            else 0,
        })

    entered_subject_count = sum(stat["entered_count"] for stat in subject_stats)
    missing_subject_count = sum(stat["missing_count"] for stat in subject_stats)
    subject_slot_count = len(subject_stats) * total_students_for_stats
    subject_coverage_rate = (
        round(entered_subject_count / subject_slot_count * 100, 2)
        if subject_slot_count
        else 0
    )
    scored_subjects = [stat for stat in subject_stats if stat["entered_count"]]
    strongest_subjects = sorted(
        [stat for stat in scored_subjects if stat["average_percentage"] > 60],
        key=lambda stat: stat["average_percentage"],
        reverse=True,
    )
    support_subjects = sorted(
        [stat for stat in scored_subjects if stat["average_percentage"] <= 60],
        key=lambda stat: stat["average_percentage"],
    )
    support_students = sorted(
        [row for row in roster_data if row["percentage"] <= 60],
        key=lambda row: (row["percentage"], row["student"].full_name),
    )
    strongest_students = sorted(
        [row for row in roster_data if row["percentage"] > 60],
        key=lambda row: (-row["percentage"], row["student"].full_name),
    )
    insight_page_size = 12
    subject_insight_page_count = max(
        1,
        math.ceil(
            max(len(strongest_subjects), len(support_subjects), 1)
            / insight_page_size
        ),
    )
    student_insight_page_count = max(
        1,
        math.ceil(
            max(len(support_students), len(strongest_students), 1)
            / insight_page_size
        ),
    )
    insight_pages = []
    for page_index in range(subject_insight_page_count):
        start = page_index * insight_page_size
        insight_pages.append(
            {
                "kind": "subjects",
                "page_number": len(insight_pages) + 1,
                "strongest_subjects": strongest_subjects[start : start + insight_page_size],
                "support_subjects": support_subjects[start : start + insight_page_size],
                "offset": start,
            }
        )
    for page_index in range(student_insight_page_count):
        start = page_index * insight_page_size
        insight_pages.append(
            {
                "kind": "students",
                "page_number": len(insight_pages) + 1,
                "support_students": support_students[start : start + insight_page_size],
                "strongest_students": strongest_students[start : start + insight_page_size],
                "offset": start,
            }
        )
    # Keep the four-card layout, but paginate by the two independent visual
    # columns. A short card must not consume the vertical space of the card
    # beside it, while the combined rows in each column must still fit A4.
    analytics_lists = {
        "strongest_subjects": strongest_subjects,
        "support_subjects": support_subjects,
        "support_students": support_students,
        "strongest_students": strongest_students,
    }
    analytics_columns = (
        ("strongest_subjects", "support_students"),
        ("support_subjects", "strongest_students"),
    )
    # Keep the analytics columns together through the largest observed
    # Form 4 roster while still staying inside the A4 footer boundary.
    column_row_capacity = 25
    analytics_offsets = {key: 0 for key in analytics_lists}
    analytics_list_pages = []

    def take_column_rows(keys):
        """Take a balanced slice for one visual column without overflow."""
        active = [
            key
            for key in keys
            if analytics_offsets[key] < len(analytics_lists[key])
        ]
        if not active:
            return

        remaining_capacity = column_row_capacity
        remaining_keys = active[:]
        while remaining_capacity and remaining_keys:
            share = max(1, remaining_capacity // len(remaining_keys))
            next_keys = []
            for key in remaining_keys:
                available = len(analytics_lists[key]) - analytics_offsets[key]
                take = min(share, available, remaining_capacity)
                analytics_offsets[key] += take
                remaining_capacity -= take
                if analytics_offsets[key] < len(analytics_lists[key]):
                    next_keys.append(key)
                if not remaining_capacity:
                    break
            remaining_keys = next_keys

    while True:
        active_keys = [
            key
            for key, items in analytics_lists.items()
            if analytics_offsets[key] < len(items)
        ]
        if not active_keys:
            if not analytics_list_pages:
                analytics_list_pages.append(
                    {
                        "page_number": 1,
                        "offsets": analytics_offsets.copy(),
                        **{key: [] for key in analytics_lists},
                    }
                )
            break

        page = {
            "page_number": len(analytics_list_pages) + 1,
            "offsets": analytics_offsets.copy(),
        }
        for key in analytics_lists:
            page[key] = []
        for column_keys in analytics_columns:
            starts = {
                key: analytics_offsets[key]
                for key in column_keys
            }
            take_column_rows(column_keys)
            for key in column_keys:
                page[key] = analytics_lists[key][starts[key] : analytics_offsets[key]]
        analytics_list_pages.append(page)
    summary_colspan = 8 + len(subjects) + len(behavior_definitions)
    behavior_stats = []
    for definition in behavior_definitions:
        scores = []
        for row in roster_data:
            behavior_data = row["behavior_by_config"].get(definition["configuration_id"])
            if behavior_data and behavior_data.get("annual_score") is not None:
                scores.append(float(behavior_data["annual_score"]))
        behavior_stats.append(
            {
                "configuration_id": definition["configuration_id"],
                "highest": round(float(max(scores)), 2) if scores else 0,
                "lowest": round(float(min(scores)), 2) if scores else 0,
                "average": round(float(sum(scores) / len(scores)), 2) if scores else 0,
            }
        )

    # Keep the Grades chart tied to the exact active scale used by the report.
    # The cache is ordered by Grade Management's sort_order and already applies
    # exam-specific rows before the global fallback rows.  This prevents the
    # chart from silently imposing a stale hardcoded A-F order when an admin has
    # configured custom letters or a different official order.
    configured_grade_order = []
    configured_grade_labels = {}
    configured_grade_colors = {}
    configured_grade_ranges = {}
    seen_grade_keys = set()
    for bucket in ("exam", "global", "fallback"):
        for cached_row in grade_cache.get(bucket, []):
            payload = cached_row.get("payload") or {}
            label = str(payload.get("grade") or "").strip()
            if not label:
                continue
            grade_key = label.casefold()
            if grade_key in seen_grade_keys:
                continue
            seen_grade_keys.add(grade_key)
            configured_grade_order.append(grade_key)
            configured_grade_labels[grade_key] = label
            configured_grade_colors[grade_key] = payload.get("badge_color")
            configured_grade_ranges[grade_key] = (
                cached_row.get("min_score"),
                cached_row.get("max_score"),
            )

    # Preserve the standard display order only when no active Grade Management
    # scale exists at all; it is never used to override a configured scale.
    default_grade_order = ["A+", "A", "A-", "B+", "B", "B-", "C+", "C", "C-", "D", "E", "F", "--"]
    grade_order = configured_grade_order or [label.casefold() for label in default_grade_order]
    fallback_grade_colors = {
        "A+": "#059669",
        "A": "#059669",
        "A-": "#10b981",
        "B+": "#2563eb",
        "B": "#2563eb",
        "B-": "#60a5fa",
        "C+": "#f59e0b",
        "C": "#f59e0b",
        "C-": "#fbbf24",
        "D": "#f97316",
        "E": "#dc2626",
        "F": "#991b1b",
        "--": "#94a3b8",
    }
    fallback_grade_colors = {
        key.casefold(): value for key, value in fallback_grade_colors.items()
    }
    fallback_grade_ranges = {
        str(item["grade"]).casefold(): (item["min_score"], item["max_score"])
        for item in DEFAULT_GRADE_SCALES
    }

    def grade_range_label(grade_key):
        minimum, maximum = configured_grade_ranges.get(
            grade_key,
            fallback_grade_ranges.get(grade_key, (None, None)),
        )
        if minimum is None or maximum is None:
            return ""
        return f"{float(minimum):.2f} - {float(maximum):.2f}"

    grade_counts = defaultdict(int)
    grade_colors = {}
    grade_labels = {}
    for row in roster_data:
        grade_data = row.get("grade") or {}
        grade_label = str(grade_data.get("grade") or "--").strip()
        grade_key = grade_label.casefold()
        grade_counts[grade_key] += 1
        grade_labels.setdefault(grade_key, grade_label)
        grade_colors.setdefault(
            grade_key,
            configured_grade_colors.get(grade_key)
            or grade_data.get("badge_color")
            or fallback_grade_colors.get(grade_key, "#64748b"),
        )
    grade_distribution = [
        {
            "label": configured_grade_labels.get(grade_key, grade_labels.get(grade_key, grade_key)),
            "count": grade_counts[grade_key],
            "color": grade_colors.get(grade_key, fallback_grade_colors.get(grade_key, "#64748b")),
            "range_label": grade_range_label(grade_key),
        }
        for grade_key in grade_order
        if grade_counts.get(grade_key)
        or (configured_grade_order and grade_key in configured_grade_order)
    ]
    extra_grade_labels = sorted(
        (key for key in grade_counts if key not in grade_order),
        key=lambda key: grade_labels.get(key, key),
    )
    grade_distribution.extend(
        {
            "label": grade_labels.get(grade_key, grade_key),
            "count": grade_counts[grade_key],
            "color": grade_colors.get(grade_key, "#64748b"),
            "range_label": grade_range_label(grade_key),
        }
        for grade_key in extra_grade_labels
    )
    percentage_bands = [
        {
            "label": "100%-90%",
            "count": sum(1 for row in roster_data if 90 <= row["percentage"] <= 100),
            "color": "#2563eb",
        },
        {
            "label": "80-89%",
            "count": sum(1 for row in roster_data if 80 <= row["percentage"] < 90),
            "color": "#0ea5e9",
        },
        {
            "label": "70-79%",
            "count": sum(1 for row in roster_data if 70 <= row["percentage"] < 80),
            "color": "#14b8a6",
        },
        {
            "label": "60-69%",
            "count": sum(1 for row in roster_data if 60 <= row["percentage"] < 70),
            "color": "#22c55e",
        },
        {
            "label": "50-59%",
            "count": sum(1 for row in roster_data if 50 <= row["percentage"] < 60),
            "color": "#f59e0b",
        },
        {
            "label": "<50%",
            "count": sum(1 for row in roster_data if row["percentage"] < 50),
            "color": "#dc2626",
        },
    ]
    behavior_average_values = [
        sum(float(item.get("session_score") or 0) for item in row["behavior_reports"])
        for row in roster_data
    ]
    behavior_average = (
        round(sum(behavior_average_values) / len(behavior_average_values), 2)
        if behavior_average_values
        else 0
    )
    chart_left = 42
    chart_right = 510
    chart_top = 18
    chart_bottom = 195
    chart_height = chart_bottom - chart_top
    chart_width = chart_right - chart_left
    subject_count = max(len(subject_stats), 1)
    completeness_chart_max = max(5, math.ceil(max(len(roster_data), 1) / 5) * 5)
    completeness_chart_ticks = list(range(0, completeness_chart_max + 1, 5))
    completeness_chart_top = 18
    completeness_chart_bottom = 165
    completeness_chart_height = completeness_chart_bottom - completeness_chart_top
    subject_chart_points = []
    completeness_chart_points = []
    subject_percentage_bands = (
        (10.99, "0-10.99%", "#dc2626"),
        (20.99, "11-20.99%", "#ea580c"),
        (30.99, "21-30.99%", "#f97316"),
        (40.99, "31-40.99%", "#f59e0b"),
        (50.99, "41-50.99%", "#eab308"),
        (60.99, "51-60.99%", "#84cc16"),
        (70.99, "61-70.99%", "#22c55e"),
        (80.99, "71-80.99%", "#14b8a6"),
        (90.99, "81-90.99%", "#0ea5e9"),
        (100.0, "91-100%", "#2563eb"),
    )

    def subject_percentage_band(value):
        for upper_bound, label, color in subject_percentage_bands:
            if value <= upper_bound:
                return label, color
        return subject_percentage_bands[-1][1:]

    for index, stat in enumerate(subject_stats):
        x = chart_left + chart_width * (index + 0.5) / subject_count
        average = max(0, min(float(stat["average_percentage"]), 100))
        pass_rate_value = max(0, min(float(stat["pass_rate"]), 100))
        average_band_label, average_band_color = subject_percentage_band(round(average, 2))
        subject_chart_points.append(
            {
                "label": stat["subject"].name,
                "short_label": " ".join(str(stat["subject"].name).split()[:2]),
                "x": round(x, 2),
                "bar_y": round(chart_bottom - (average / 100 * chart_height), 2),
                "bar_height": round(average / 100 * chart_height, 2),
                "line_y": round(chart_bottom - (pass_rate_value / 100 * chart_height), 2),
                "average": round(average, 2),
                "pass_rate": round(pass_rate_value, 2),
                "average_band_label": average_band_label,
                "average_band_color": average_band_color,
                "bar_width": round(min(28, max(12, chart_width / subject_count * 0.56)), 2),
            }
        )
        total_count = max(int(stat["total_count"]), 1)
        completeness_chart_points.append(
            {
                "label": stat["subject"].name,
                "short_label": " ".join(str(stat["subject"].name).split()[:2]),
                "x": round(x, 2),
                "entered_height": round(
                    stat["entered_count"] / completeness_chart_max * completeness_chart_height,
                    2,
                ),
                "missing_height": round(
                    stat["missing_count"] / completeness_chart_max * completeness_chart_height,
                    2,
                ),
                "entered_count": stat["entered_count"],
                "missing_count": stat["missing_count"],
                "total_count": total_count,
                "bar_width": round(min(28, max(12, chart_width / subject_count * 0.56)), 2),
            }
        )
    subject_line_points = " ".join(
        f"{point['x']},{point['line_y']}" for point in subject_chart_points
    )
    percentage_chart_max = max(max((item["count"] for item in percentage_bands), default=0), 1)
    percentage_chart_ticks = list(range(0, percentage_chart_max + 1, 2))
    if percentage_chart_max not in percentage_chart_ticks:
        percentage_chart_ticks.append(percentage_chart_max)
    percentage_chart_points = []
    band_count = max(len(percentage_bands), 1)
    percentage_chart_left = 32
    percentage_chart_width = 220
    percentage_chart_bottom = 165
    percentage_chart_height = 147
    for index, item in enumerate(percentage_bands):
        x = percentage_chart_left + percentage_chart_width * (index + 0.5) / band_count
        bar_height = item["count"] / percentage_chart_max * percentage_chart_height
        percentage_chart_points.append(
            {
                **item,
                "x": round(x, 2),
                "bar_y": round(percentage_chart_bottom - bar_height, 2),
                "bar_height": round(bar_height, 2),
                "bar_width": round(min(46, max(24, percentage_chart_width / band_count * 0.5)), 2),
            }
        )
    radar_subject_aliases = [
        (("xisaab", "mathematics", "math"), "Xisaab"),
        (("soomaali", "somali"), "Soomaali"),
        (("english",), "English"),
        (("العربية", "carabi", "arabic"), "اللغة العربية"),
        (("tarbiyo", "tarbiya", "islamic"), "Tarbiyo"),
        (("taariikh", "history"), "Taariikh"),
        (("juqraafi", "geography", "geografi"), "Juqraafi"),
        (("teknooloji", "technology", "technolog"), "Teknooloji"),
    ]
    radar_subjects = []
    used_radar_subject_ids = set()
    for aliases, display_label in radar_subject_aliases:
        for stat in subject_stats:
            subject_id = getattr(stat["subject"], "id", None) or id(stat["subject"])
            normalized_name = str(stat["subject"].name or "").strip().lower()
            if subject_id in used_radar_subject_ids:
                continue
            if any(alias in normalized_name for alias in aliases):
                radar_subjects.append({"stat": stat, "label": display_label})
                used_radar_subject_ids.add(subject_id)
                break
    # Preserve the preferred labels/order above, then append every remaining
    # subject. The radar must reflect the complete filtered subject scope, not
    # an arbitrary eight-subject subset.
    for stat in subject_stats:
        subject_id = getattr(stat["subject"], "id", None) or id(stat["subject"])
        if subject_id in used_radar_subject_ids:
            continue
        radar_subjects.append({"stat": stat, "label": stat["subject"].name})
        used_radar_subject_ids.add(subject_id)

    # Use one spoke per subject; retain a readable octagonal empty state when
    # the filtered scope has no subjects at all.
    radar_count = len(radar_subjects) or 8
    radar_points = []
    radar_labels = []
    radar_chart_points = []
    radar_tick_labels = []
    radar_axis_points = []
    radar_grid_polygons = []
    for index in range(radar_count):
        angle = (-math.pi / 2) + (2 * math.pi * index / radar_count)
        radar_axis_points.append(
            {
                "x": round(110 + 55 * math.cos(angle), 1),
                "y": round(78 + 55 * math.sin(angle), 1),
            }
        )
    for tick in (0, 20, 40, 60, 80, 100):
        radius = 55 * (tick / 100)
        points = []
        for index in range(radar_count):
            angle = (-math.pi / 2) + (2 * math.pi * index / radar_count)
            points.append(
                f"{110 + radius * math.cos(angle):.1f},{78 + radius * math.sin(angle):.1f}"
            )
        radar_grid_polygons.append(" ".join(points))
    for tick in (0, 20, 40, 60, 80, 100):
        radar_tick_labels.append({"value": tick, "y": round(78 - (tick / 100 * 55), 1)})
    for index, radar_subject in enumerate(radar_subjects):
        stat = radar_subject["stat"]
        angle = (-math.pi / 2) + (2 * math.pi * index / radar_count)
        ratio = max(0, min(float(stat["average_percentage"]) / 100, 1))
        point_x = 110 + 55 * ratio * math.cos(angle)
        point_y = 78 + 55 * ratio * math.sin(angle)
        radar_points.append(
            f"{point_x:.1f},{point_y:.1f}"
        )
        radar_chart_points.append(
            {
                "label": radar_subject["label"],
                "x": round(point_x, 1),
                "y": round(point_y, 1),
                "average_percentage": round(float(stat["average_percentage"]), 2),
            }
        )
        radar_labels.append(
            {
                "label": radar_subject["label"],
                "x": round(110 + 86 * math.cos(angle), 1),
                "y": round(78 + 65 * math.sin(angle), 1),
            }
        )
    radar_polygon = " ".join(radar_points)
    grade_gradient_parts = []
    grade_offset = 0
    roster_count = max(len(roster_data), 1)
    for item in grade_distribution:
        next_offset = grade_offset + (item["count"] / roster_count * 100)
        grade_gradient_parts.append(
            f"{item['color']} {grade_offset:.2f}% {next_offset:.2f}%"
        )
        grade_offset = next_offset
    grade_gradient = ", ".join(grade_gradient_parts) or "#e2e8f0 0 100%"
    students_per_page = 15
    total_pages = max(1, math.ceil(len(roster_data) / students_per_page))
    analytics_page_count = len(analytics_list_pages) + 1
    document_total_pages = total_pages + analytics_page_count
    
    # Get scope info
    scope_info = {}
    if level_id:
        scope_info["level"] = db.session.get(AcademicLevel, level_id)
    if class_id:
        scope_info["class"] = db.session.get(AcademicClass, class_id)
    if section_id:
        scope_info["section"] = db.session.get(AcademicSection, section_id)
    
    settings = get_settings()

    # Keep the roster totals tied to the exact class/section filter used by
    # the report so the gender cards never describe a different population.
    male_count = sum(
        1
        for row in ranked_data
        if str(getattr(row["student"], "gender", "") or "").strip().lower() == "male"
    )
    female_count = sum(
        1
        for row in ranked_data
        if str(getattr(row["student"], "gender", "") or "").strip().lower() == "female"
    )
    
    return render_template(
        "admin/pdf/class_mark_sheet_pdf.html",
        selected_year=selected_year,
        selected_exam=selected_exam,
        scope_info=scope_info,
        students=ranked_data,
        subjects=subjects,
        behavior_definitions=behavior_definitions,
        behavior_stats=behavior_stats,
        subject_maxima=subject_maxima,
        critical_badges=critical_badges,
        subject_stats=subject_stats,
        entered_subject_count=entered_subject_count,
        missing_subject_count=missing_subject_count,
        subject_slot_count=subject_slot_count,
        subject_coverage_rate=subject_coverage_rate,
        strongest_subjects=strongest_subjects,
        support_subjects=support_subjects,
        support_students=support_students,
        strongest_students=strongest_students,
        insight_pages=insight_pages,
        analytics_list_pages=analytics_list_pages,
        grade_distribution=grade_distribution,
        percentage_bands=percentage_bands,
        behavior_average=behavior_average,
        subject_chart_points=subject_chart_points,
        subject_line_points=subject_line_points,
        completeness_chart_points=completeness_chart_points,
        completeness_chart_max=completeness_chart_max,
        completeness_chart_ticks=completeness_chart_ticks,
        percentage_chart_max=percentage_chart_max,
        percentage_chart_ticks=percentage_chart_ticks,
        percentage_chart_points=percentage_chart_points,
        radar_polygon=radar_polygon,
        radar_labels=radar_labels,
        radar_chart_points=radar_chart_points,
        radar_tick_labels=radar_tick_labels,
        radar_axis_points=radar_axis_points,
        radar_grid_polygons=radar_grid_polygons,
        grade_gradient=grade_gradient,
        analytics_page_count=analytics_page_count,
        document_total_pages=document_total_pages,
        include_behavior_attendance=include_behavior_attendance,
        summary_colspan=summary_colspan,
        class_average=class_average,
        class_total_obtained=class_total_obtained,
        class_total_maximum=class_total_maximum,
        highest_total=highest_total,
        lowest_total=lowest_total,
        average_total=average_total,
        passed_count=passed_count,
        failed_count=failed_count,
        pass_rate=pass_rate,
        highest_score=highest_score,
        lowest_score=lowest_score,
        completed_count=len(roster_data),
        male_count=male_count,
        female_count=female_count,
        students_per_page=students_per_page,
        total_pages=total_pages,
        settings=settings,
        cloudinary_thumbnail_url=cloudinary_thumbnail_url,
        weak_config=weak_config,
        fail_config=fail_config,
        report_tiers=report_tiers,
        generated_by=current_user.full_name or current_user.username,
        date=date.today(),
    )


@advanced_results_bp.route("/export-class-excel")
def export_class_excel():
    """Export class results as Excel with conditional formatting"""
    year_id = int_or_none(request.args.get("year_id"))
    exam_id = int_or_none(request.args.get("exam_id"))
    level_id = int_or_none(request.args.get("level_id"))
    class_id = int_or_none(request.args.get("class_id"))
    section_id = int_or_none(request.args.get("section_id"))
    
    selected_year = db.session.get(AcademicYear, year_id)
    selected_exam = db.session.get(Exam, exam_id)
    selected_class = db.session.get(AcademicClass, class_id)
    
    if not selected_year or not selected_exam:
        abort(404)
    if not (level_id and class_id):
        abort(400)
    
    students = (
        students_for_scope_query(
            year_id,
            level_id=level_id,
            class_id=class_id,
            section_id=section_id,
        )
        .order_by(Student.full_name)
        .all()
    )
    subjects = subjects_for_scope(
        selected_exam,
        level_id=level_id,
        class_id=class_id,
        student_ids=[student.id for student in students],
    )
    year_level, _year_class = _year_scope_ids_from_legacy(year_id, level_id, class_id)
    subject_maxima = resolved_subject_maxima(
        subjects,
        exam=selected_exam,
        academic_year_level_id=year_level.id if year_level else None,
        academic_level_id=level_id,
    )
    attendance_uf_keys = attendance_uf_subject_keys(
        selected_exam,
        [student.id for student in students],
        [subject.id for subject in subjects],
    )
    results_by_student = defaultdict(dict)
    if students:
        published_results = Result.query.filter(
            Result.student_id.in_([student.id for student in students]),
            Result.exam_id == selected_exam.id,
            Result.is_published.is_(True),
        ).all()
        for result in published_results:
            results_by_student[result.student_id][result.subject_id] = result
    behavior_reports_by_student = {}
    if year_level:
        behavior_scores_by_student = get_behavior_scores_for_students(
            students,
            selected_exam,
            year_level.id,
        )
        for student in students:
            summary = behavior_scores_by_student.get(student.id) or {}
            behavior_reports_by_student[student.id] = [
                {
                    "configuration_id": item["configuration_id"],
                    "subject_name": item["subject_name"],
                    "available": True,
                    "session_score": item.get("session_score"),
                    "session_maximum": item.get("session_maximum"),
                    "annual_maximum": item.get("annual_maximum"),
                    "grade_point": item.get("grade_point") or 0,
                    "critical_badge": item.get("critical_badge"),
                }
                for item in (summary.get("by_configuration") or {}).values()
                if item.get("has_reports")
            ]
    else:
        behavior_placements = _year_placement_cache(students, selected_year.id)
        behavior_reports_by_student = {
            student.id: get_behavior_report_data(
                student,
                selected_exam,
                placement=behavior_placements.get((student.id, selected_year.id)),
            )
            for student in students
        }
    behavior_definitions = []
    seen_behavior_configurations = set()
    for reports in behavior_reports_by_student.values():
        for behavior in reports:
            if (
                not behavior.get("available")
                or behavior.get("configuration_id") in seen_behavior_configurations
            ):
                continue
            seen_behavior_configurations.add(behavior["configuration_id"])
            behavior_definitions.append(
                {
                    "configuration_id": behavior["configuration_id"],
                    "subject_name": behavior["subject_name"],
                }
            )
    
    # Resolve grades through the shared Grade Management cache. The PDF-only
    # Weak/Fail tier settings must not leak into Excel exports.
    grade_cache = load_grade_scale_cache(selected_exam.id)

    def cached_grade_for(score):
        return grade_for_from_cache(score, grade_cache)
    
    # Create workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Class Results"
    
    # Header row
    headers = ["ID", "Student Name", "Mother's Name", "Class"]
    for subject in subjects:
        headers.append(subject.name)
    for behavior in behavior_definitions:
        headers.append(f"Behavior: {behavior['subject_name']}")
    headers.extend(["Total", "%", "Grade", "GP"])
    ws.append(headers)
    
    # Style header
    header_fill = PatternFill(start_color="1B2A4A", end_color="1B2A4A", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
    
    # Data rows
    row_num = 2
    for student in students:
        results_dict = results_by_student.get(student.id, {})
        
        total_score = 0
        total_max = 0
        behavior_reports = behavior_reports_by_student.get(student.id, [])
        behavior_by_config = {
            item["configuration_id"]: item for item in behavior_reports
        }
        row_data = [
            student.student_code,
            student.full_name,
            student.mother_name or "",
            f"{student.academic_class.name if student.academic_class else student.level or '-'}{' - ' + student.academic_section.name if student.academic_section else ''}"
        ]
        
        for subject in subjects:
            result = results_dict.get(subject.id)
            score = float(result.score) if result else 0
            max_score = float(subject_maxima.get(subject.id, subject.max_score))
            percentage = round((score / max_score * 100), 2) if max_score > 0 else 0
            
            total_score += score
            total_max += max_score
            
            row_data.append(
                "--"
                if result is None
                else ("⚠️ MG" if (student.id, subject.id) in attendance_uf_keys else score)
            )

        behavior_points = 0.0
        behavior_components = 0
        for behavior in behavior_definitions:
            report = behavior_by_config.get(behavior["configuration_id"])
            behavior_score = report.get("session_score") if report else None
            behavior_maximum = report.get("session_maximum") if report else None
            row_data.append(
                float(behavior_score)
                if behavior_score is not None
                else ""
            )
            if behavior_score is not None and behavior_maximum is not None:
                total_score += float(behavior_score)
                total_max += float(behavior_maximum)
                behavior_points += float(report.get("grade_point") or 0)
                behavior_components += 1
        
        overall_percentage = round((total_score / total_max * 100), 2) if total_max > 0 else 0
        overall_grade = cached_grade_for(overall_percentage)
        
        total_points = 0
        for subject in subjects:
            result = results_dict.get(subject.id)
            if result:
                effective_max = float(subject_maxima.get(subject.id, subject.max_score))
                percentage = round((float(result.score) / effective_max * 100), 2) if effective_max else 0
                grade_info = cached_grade_for(percentage)
                # Apply grade_override if present
                if result.grade_override:
                    grade_info = dict(grade_info)
                    grade_info["grade"] = result.grade_override
                total_points += grade_info["grade_point"]
        
        total_components = len(subjects) + behavior_components
        gp = academic_round(
            (total_points + behavior_points) / total_components,
            get_settings(),
        ) if total_components else 0
        
        row_data.extend([total_score, overall_percentage, overall_grade["grade"], gp])
        ws.append(row_data)
        
        # Apply conditional formatting to percentage column
        percentage_col = len(subjects) + len(behavior_definitions) + 5  # ... + Total
        percentage_cell = ws.cell(row=row_num, column=percentage_col)
        
        fill_color = overall_grade.get("background_color", "#ffffff")
        fill_color = str(fill_color).lstrip("#")
        percentage_cell.fill = PatternFill(start_color=fill_color, end_color=fill_color, fill_type="solid")
        
        row_num += 1
    
    audit("Result Export", f"Exported class results for exam {exam_id}")
    db.session.commit()
    
    tmp = NamedTemporaryFile(delete=False, suffix=".xlsx")
    wb.save(tmp.name)
    tmp.close()
    return send_file(
        tmp.name,
        as_attachment=True,
        download_name=result_workbook_filename(
            selected_year,
            selected_exam,
            selected_class,
            results=True,
        ),
    )


@advanced_results_bp.route("/result-entry")
def result_entry():
    """Whole-Class Result Entry grid for bulk score entry"""
    import logging
    logger = logging.getLogger(__name__)
    
    year_id = int_or_none(request.args.get("year_id"))
    exam_id = int_or_none(request.args.get("exam_id"))
    level_id = int_or_none(request.args.get("level_id"))
    class_id = int_or_none(request.args.get("class_id"))
    section_id = int_or_none(request.args.get("section_id"))
    ssn_exam_id = int_or_none(request.args.get("ssn_exam_id"))
    
    selected_year = get_default_academic_year(year_id)
    selected_exam = db.session.get(Exam, exam_id) if exam_id else get_latest_exam_for_year(selected_year)
    if selected_exam and selected_year and selected_exam.academic_year_id != selected_year.id:
        selected_exam = get_latest_exam_for_year(selected_year)
    
    # Debug logging - Result Entry exam selection
    if selected_exam:
        logger.info(f"RESULT ENTRY - Exam selected: ID={selected_exam.id}, Name={selected_exam.name}")
        logger.info(f"RESULT ENTRY - Exam academic_year_id: {selected_exam.academic_year_id}")
        logger.info(f"RESULT ENTRY - Exam academic_level_id: {selected_exam.academic_level_id}")
        logger.info(f"RESULT ENTRY - Exam academic_class_id: {selected_exam.academic_class_id}")
        logger.info(f"RESULT ENTRY - Exam academic_section_id: {selected_exam.academic_section_id}")
        logger.info(f"RESULT ENTRY - Exam is_active: {selected_exam.is_active}")
        logger.info(f"RESULT ENTRY - Exam is_published: {selected_exam.is_published}")
    else:
        logger.warning(f"RESULT ENTRY - No exam selected for year_id={year_id}, exam_id={exam_id}")
    
    if not selected_year:
        flash("Please select an academic year.", "warning")
        return redirect(url_for("admin_advanced_results.new_dashboard"))

    ssn_scope, ssn_scope_error = _resolve_ssn_result_scope(
        ssn_exam_id,
        selected_exam,
        selected_year,
    )
    if ssn_exam_id and ssn_scope_error:
        abort(409, description=ssn_scope_error)

    years = AcademicYear.query.order_by(AcademicYear.name.desc()).all()
    exams = Exam.query.filter_by(academic_year_id=selected_year.id).order_by(Exam.id.desc()).all() if selected_year else []
    # The Results Hub still submits legacy level/class IDs for compatibility,
    # but the option lists must be built from the selected year's mappings.
    # This prevents a level or class created in another academic year from
    # appearing in this form.
    year_level_scopes = year_levels(selected_year.id) if selected_year else []
    levels = year_level_options(selected_year.id) if selected_year else []
    
    # If no exam selected, show exam selection interface
    if not selected_exam:
        return render_template(
            "admin/result_entry.html",
            selected_year=selected_year,
            selected_exam=None,
            scope_info={},
            result_context={
                "year_id": selected_year.id if selected_year else "",
                "exam_id": "",
                "level_id": "",
                "class_id": "",
                "section_id": "",
                "ssn_exam_id": ssn_exam_id or "",
            },
            subjects=[],
            entry_grid=[],
            years=years,
            exams=exams,
            levels=levels,
            classes=[],
            sections=[],
            settings=get_settings(),
            ssn_exam_id=ssn_exam_id,
            ssn_scope=ssn_scope,
        )

    requested_level_id = level_id
    requested_class_id = class_id
    requested_section_id = section_id
    valid_level_ids = {scope.legacy_level_id for scope in year_level_scopes if scope.legacy_level_id}
    level_id = requested_level_id if requested_level_id in valid_level_ids else None
    if requested_level_id is None and selected_exam.academic_level_id in valid_level_ids:
        level_id = selected_exam.academic_level_id

    scope_for_level = next(
        (scope for scope in year_level_scopes if scope.legacy_level_id == level_id),
        None,
    )
    mapped_classes = [
        year_class.legacy_class
        for scope in ([scope_for_level] if scope_for_level else year_level_scopes)
        for year_class in year_classes(scope.id)
        if year_class.legacy_class and year_class.legacy_class.is_active
    ]
    valid_class_ids = {item.id for item in mapped_classes}
    class_id = requested_class_id if requested_class_id in valid_class_ids else None
    if requested_class_id is None and selected_exam.academic_class_id in valid_class_ids:
        class_id = selected_exam.academic_class_id
    classes = [item for item in mapped_classes if not level_id or item.academic_level_id == level_id]
    section_id = requested_section_id
    if section_id and not class_id:
        section_id = None
    sections = AcademicSection.query.filter_by(academic_class_id=class_id, is_active=True).order_by(AcademicSection.sort_order, AcademicSection.name).all() if class_id else []
    if section_id and not any(item.id == section_id for item in sections):
        section_id = None
    
    # Build scope info
    scope_info = {
        "level": next((level for level in levels if level.id == level_id), None),
        "class": db.session.get(AcademicClass, class_id) if class_id else None,
        "section": db.session.get(AcademicSection, section_id) if section_id else None,
    }
    result_context = {
        "year_id": selected_year.id if selected_year else "",
        "exam_id": selected_exam.id if selected_exam else "",
        "level_id": level_id or "",
        "class_id": class_id or "",
        "section_id": section_id or "",
        "ssn_exam_id": ssn_exam_id or "",
    }
    
    students = []
    if level_id and class_id:
        student_query = students_for_scope_query(
            selected_year.id,
            level_id=level_id,
            class_id=class_id,
            section_id=section_id,
            include_ssn_mapped=bool(ssn_scope),
        )
        if ssn_scope:
            student_query = student_query.filter(
                Student.id.in_(ssn_scope["student_ids"])
            )
        students = student_query.order_by(Student.full_name).all()
    subjects = subjects_for_scope(
        selected_exam,
        level_id=level_id,
        class_id=class_id,
        student_ids=[student.id for student in students],
    )
    subject_maxima = resolved_subject_maxima(
        subjects,
        exam=selected_exam,
        academic_year_level_id=scope_for_level.id if scope_for_level else None,
        academic_level_id=level_id,
    )
    
    # Get existing results for these students and this exam
    student_ids = [s.id for s in students]
    existing_results = Result.query.filter(Result.student_id.in_(student_ids), Result.exam_id == selected_exam.id).all()
    results_dict = {(r.student_id, r.subject_id): r for r in existing_results}
    
    # Build entry grid data
    entry_grid = []
    for student in students:
        row_data = {
            "student": student,
            "results": {}
        }
        for subject in subjects:
            result = results_dict.get((student.id, subject.id))
            row_data["results"][subject.id] = {
                "result": result,
                "score": float(result.score) if result else None,
                "grade_override": result.grade_override if result else None,
                "is_published": result.is_published if result else True,
            }
        entry_grid.append(row_data)
    
    return render_template(
        "admin/result_entry.html",
        selected_year=selected_year,
        selected_exam=selected_exam,
        scope_info=scope_info,
        result_context=result_context,
        subjects=subjects,
        entry_grid=entry_grid,
        years=years,
        exams=exams,
        levels=levels,
        classes=classes,
        sections=sections,
        subject_maxima=subject_maxima,
        settings=get_settings(),
        ssn_exam_id=ssn_exam_id,
        ssn_scope=ssn_scope,
    )


@advanced_results_bp.route("/result-entry/autosave", methods=["POST"])
def autosave_result_entry():
    """Autosave a single score from the Results Hub entry grid."""
    year_id = int_or_none(request.form.get("year_id"))
    exam_id = int_or_none(request.form.get("exam_id"))
    level_id = int_or_none(request.form.get("level_id"))
    class_id = int_or_none(request.form.get("class_id"))
    section_id = int_or_none(request.form.get("section_id"))
    ssn_exam_id = int_or_none(request.form.get("ssn_exam_id"))
    student_id = int_or_none(request.form.get("student_id"))
    subject_id = int_or_none(request.form.get("subject_id"))
    raw_score = request.form.get("score", "").strip()

    selected_year = db.session.get(AcademicYear, year_id)
    selected_exam = db.session.get(Exam, exam_id)
    student = db.session.get(Student, student_id)
    subject = db.session.get(Subject, subject_id)

    if not selected_year or not selected_exam or not student or not subject:
        return jsonify({"ok": False, "message": "Invalid result context."}), 400

    ssn_scope, ssn_scope_error = _resolve_ssn_result_scope(
        ssn_exam_id,
        selected_exam,
        selected_year,
    )
    if ssn_exam_id and ssn_scope_error:
        return jsonify({"ok": False, "message": ssn_scope_error}), 409
    if ssn_scope and student.id not in ssn_scope["student_ids"]:
        return jsonify({"ok": False, "message": "Ardaygani kuma jiro SSN exam-kan."}), 403

    scope = _validate_result_entry_scope(
        selected_year, selected_exam, level_id, class_id, section_id
    )
    if not scope:
        return jsonify({"ok": False, "message": "The selected year, exam, class, or section does not match."}), 400

    allowed_subject_ids = {
        item.id for item in subjects_for_scope(
            selected_exam,
            level_id=scope["level_id"],
            class_id=class_id,
            student_ids=[student.id],
        )
    }
    if subject.id not in allowed_subject_ids:
        return jsonify({"ok": False, "message": "Subject is not assigned to the selected exam scope."}), 400

    in_scope = students_for_scope_query(
        selected_year.id,
        level_id=scope["level_id"],
        class_id=class_id,
        section_id=section_id,
        include_ssn_mapped=bool(ssn_scope),
    ).filter(Student.id == student.id).first()
    if not in_scope:
        return jsonify({"ok": False, "message": "Student is outside the selected scope."}), 400

    year_level = scope["year_level"]
    result = Result.query.filter_by(student_id=student.id, exam_id=selected_exam.id, subject_id=subject.id).first()

    # Clearing a score is an explicit delete. Keeping the old row here would
    # make the subject reappear in the portal, totals, reports, and exports.
    if not raw_score:
        if result:
            previous_score = result.score
            db.session.delete(result)
            audit("Result Entry", f"Deleted {student.student_code} - {subject.name}: {previous_score} -> deleted")
            db.session.commit()
            return jsonify({
                "ok": True,
                "status": "deleted",
                "student_id": student.id,
                "subject_id": subject.id,
            })
        return jsonify({
            "ok": True,
            "status": "empty",
            "message": "No score entered.",
            "student_id": student.id,
            "subject_id": subject.id,
        })

    try:
        score = Decimal(raw_score.replace(",", "."))
    except (InvalidOperation, ValueError):
        return jsonify({"ok": False, "message": "Invalid score."}), 400

    max_score = Decimal(str(resolve_subject_max_score(
        subject,
        exam=selected_exam,
        academic_year_level_id=year_level.id if year_level else None,
        academic_level_id=scope["level_id"],
    )))
    if not score.is_finite() or not max_score.is_finite() or max_score <= 0 or score < 0 or score > max_score:
        return jsonify({"ok": False, "message": f"Score must be between 0 and {max_score:g}."}), 400

    previous_score = result.score if result else None
    if not result:
        result = Result(student=student, exam=selected_exam, subject=subject)
        db.session.add(result)

    result.score = score
    result.is_published = True
    audit("Result Entry", f"Autosaved {student.student_code} - {subject.name}: {previous_score if previous_score is not None else 'empty'} -> {score:g}")
    db.session.commit()

    return jsonify({
        "ok": True,
        "status": "saved",
        "score": float(score),
        "student_id": student.id,
        "subject_id": subject.id,
    })


@advanced_results_bp.route("/result-entry/save", methods=["POST"])
def save_result_entry():
    """Save bulk result entry from grid"""
    year_id = int_or_none(request.form.get("year_id"))
    exam_id = int_or_none(request.form.get("exam_id"))
    level_id = int_or_none(request.form.get("level_id"))
    class_id = int_or_none(request.form.get("class_id"))
    section_id = int_or_none(request.form.get("section_id"))
    ssn_exam_id = int_or_none(request.form.get("ssn_exam_id"))
    
    selected_year = db.session.get(AcademicYear, year_id)
    selected_exam = db.session.get(Exam, exam_id)
    
    if not selected_year or not selected_exam:
        flash("Invalid selection.", "danger")
        return redirect(url_for("admin_advanced_results.new_dashboard"))

    ssn_scope, ssn_scope_error = _resolve_ssn_result_scope(
        ssn_exam_id,
        selected_exam,
        selected_year,
    )
    if ssn_exam_id and ssn_scope_error:
        flash(ssn_scope_error, "danger")
        return redirect(url_for(
            "admin_advanced_results.result_entry",
            year_id=year_id,
            exam_id=exam_id,
            level_id=level_id,
            class_id=class_id,
            section_id=section_id,
            ssn_exam_id=ssn_exam_id,
        ))

    scope = _validate_result_entry_scope(
        selected_year, selected_exam, level_id, class_id, section_id
    )
    if not scope:
        flash("Sannadka, imtixaanka, fasalka ama qaybta la doortay isma waafaqaan.", "danger")
        return redirect(url_for("admin_advanced_results.result_entry"))
    
    student_query = students_for_scope_query(
        selected_year.id,
        level_id=scope["level_id"],
        class_id=class_id,
        section_id=section_id,
        include_ssn_mapped=bool(ssn_scope),
    )
    if ssn_scope:
        student_query = student_query.filter(
            Student.id.in_(ssn_scope["student_ids"])
        )
    students = student_query.all()
    student_ids = [s.id for s in students]
    students_by_id = {student.id: student for student in students}
    subjects = subjects_for_scope(
        selected_exam,
        level_id=scope["level_id"],
        class_id=class_id,
        student_ids=student_ids,
    )
    year_level = scope["year_level"]
    subject_maxima = resolved_subject_maxima(
        subjects,
        exam=selected_exam,
        academic_year_level_id=year_level.id if year_level else None,
        academic_level_id=scope["level_id"],
    )
    
    # Get existing results
    existing_results = Result.query.filter(Result.student_id.in_(student_ids), Result.exam_id == selected_exam.id).all()
    results_dict = {(r.student_id, r.subject_id): r for r in existing_results}
    
    # Process form data
    saved_count = 0
    deleted_count = 0
    validation_errors = []
    planned_changes = []
    planned_audit_changes = []
    
    for student in students:
        for subject in subjects:
            score_key = f"score_{student.id}_{subject.id}"
            override_key = f"override_{student.id}_{subject.id}"

            if score_key not in request.form:
                continue

            raw_score = request.form.get(score_key, "").strip()
            grade_override = request.form.get(override_key, "").strip()

            if not raw_score:
                result = results_dict.get((student.id, subject.id))
                if result:
                    planned_changes.append((student.id, result, subject, None, None))
                continue
            
            # Validate score against max_score
            try:
                score = Decimal(raw_score.replace(",", "."))
                max_score = Decimal(str(subject_maxima.get(subject.id, subject.max_score)))
                if not score.is_finite() or not max_score.is_finite() or max_score <= 0 or score < 0 or score > max_score:
                    validation_errors.append(f"{student.student_code} - {subject.name}: Dhibcuhu waa inay u dhexeeyaan 0 iyo {max_score:g}.")
                    continue
            except (InvalidOperation, TypeError, ValueError):
                validation_errors.append(f"{student.student_code} - {subject.name}: Invalid score '{raw_score}'")
                continue

            planned_changes.append((
                student.id, results_dict.get((student.id, subject.id)), subject, score,
                grade_override if override_key in request.form and grade_override else
                (None if override_key in request.form else ...),
            ))

    if validation_errors:
        db.session.rollback()
        flash(f"Waxba lama kaydin. {len(validation_errors)} dhibcood ayaa u baahan sixid.", "danger")
        for error in validation_errors[:5]:
            flash(error, "warning")
        return redirect(url_for(
            "admin_advanced_results.result_entry", year_id=year_id,
            exam_id=exam_id, level_id=level_id, class_id=class_id,
            section_id=section_id, ssn_exam_id=ssn_exam_id,
        ))

    for student_id, result, subject, score, grade_override in planned_changes:
        student = students_by_id[student_id]
        previous_score = result.score if result else None
        previous_grade_override = result.grade_override if result else None
        if score is None:
            db.session.delete(result)
            deleted_count += 1
            planned_audit_changes.append({
                "student_code": student.student_code,
                "student_name": student.full_name,
                "subject": subject.name,
                "before": str(previous_score),
                "after": None,
                "grade_override_before": previous_grade_override,
                "grade_override_after": None,
            })
            continue
        if not result:
            result = Result(student_id=student_id, exam=selected_exam, subject_id=subject.id, score=score)
            db.session.add(result)
        else:
            result.score = score
        if grade_override is not ...:
            result.grade_override = grade_override
        # The grid has no per-cell publication control; saved marks are
        # therefore immediately visible to the student portal.
        result.is_published = True
        saved_count += 1
        planned_audit_changes.append({
            "student_code": student.student_code,
            "student_name": student.full_name,
            "subject": subject.name,
            "before": str(previous_score) if previous_score is not None else None,
            "after": str(score),
            "grade_override_before": previous_grade_override,
            "grade_override_after": result.grade_override,
        })

    flash(f"Successfully saved {saved_count} results and deleted {deleted_count} results.", "success")
    
    audit(
        "Result Entry",
        f"Bulk saved {saved_count} and deleted {deleted_count} results for {selected_exam.name}; "
        f"transitions={json.dumps(planned_audit_changes, ensure_ascii=False)}",
    )
    db.session.commit()
    
    # Redirect back to entry grid with same scope
    return redirect(url_for(
        "admin_advanced_results.result_entry",
        year_id=year_id,
        exam_id=exam_id,
        level_id=level_id,
        class_id=class_id,
        section_id=section_id,
        ssn_exam_id=ssn_exam_id,
    ))


@advanced_results_bp.route("/analytics")
def analytics():
    """Results analytics with charts matching design system"""
    year_id = int_or_none(request.args.get("year_id"))
    exam_id = int_or_none(request.args.get("exam_id"))
    level_id = int_or_none(request.args.get("level_id"))
    class_id = int_or_none(request.args.get("class_id"))
    section_id = int_or_none(request.args.get("section_id"))
    subject_id = int_or_none(request.args.get("subject_id"))
    selected_shift = (request.args.get("shift") or "").strip().lower() or None
    if selected_shift not in (None, "morning", "afternoon"):
        selected_shift = None
    top_limit = int_or_none(request.args.get("top_limit")) or 5
    bottom_limit = int_or_none(request.args.get("bottom_limit")) or 5
    
    # Initialize selected variables before any conditional logic
    selected_year = None
    selected_exam = None
    selected_level = None
    selected_class = None
    selected_section = None
    selected_subject = None
    
    # Get selected year
    selected_year = db.session.get(AcademicYear, year_id) if year_id else AcademicYear.query.filter_by(is_current=True).first()
    
    if not selected_year:
        flash("Please select an academic year.", "warning")
        return redirect(url_for("admin_advanced_results.new_dashboard"))
    
    # A requested exam is strict: never silently replace it with another exam
    # when a stale/legacy year or exam id is submitted by a selector link.
    # Silent fallback made the user click one exam while analytics displayed a
    # different exam, especially when legacy and year-aware records coexisted.
    exam_selection_warning = None
    selected_exam = resolve_exam_for_year(exam_id, selected_year)
    if exam_id and not selected_exam:
        exam_selection_warning = "Imtixaanka aad dooratay lama helin. Fadlan imtixaan sax ah xulo."
    exam_scope_ready, scope_warning = validate_exam_year_scope(selected_exam)
    exam_scope_warning = exam_selection_warning or scope_warning
    
    # Get filter data for selectors.  Exam order is administrator-controlled;
    # id-desc made Bileedka 2aad/1aad appear in an arbitrary order.
    years = AcademicYear.query.order_by(AcademicYear.name.desc()).all()
    exams = (
        Exam.query
        .filter_by(academic_year_id=selected_year.id, is_active=True)
        .order_by(Exam.sort_order.asc(), Exam.created_at.asc(), Exam.id.asc())
        .all()
        if selected_year else []
    )
    levels = year_levels(selected_year.id)
    # Results Hub links historically carried legacy level/class IDs, while
    # Analytics selectors use the year-aware IDs. Resolve a stale/legacy value
    # against the selected academic year before the strict scope query runs.
    selected_year_level = db.session.get(AcademicYearLevel, level_id) if level_id else None
    if level_id and (
        not selected_year_level
        or selected_year_level.academic_year_id != selected_year.id
    ):
        selected_year_level = AcademicYearLevel.query.filter_by(
            academic_year_id=selected_year.id,
            legacy_level_id=level_id,
            is_active=True,
        ).first()
    if selected_year_level:
        level_id = selected_year_level.id
    else:
        level_id = None

    selected_year_class = db.session.get(AcademicYearClass, class_id) if class_id else None
    if selected_year_class and (
        not selected_year_class.academic_year_level
        or selected_year_class.academic_year_level.academic_year_id != selected_year.id
        or (selected_year_level and selected_year_class.academic_year_level_id != selected_year_level.id)
    ):
        selected_year_class = None
    if not selected_year_class and class_id:
        class_query = (
            AcademicYearClass.query
            .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
            .filter(
                AcademicYearLevel.academic_year_id == selected_year.id,
                AcademicYearClass.legacy_class_id == class_id,
                AcademicYearClass.is_active.is_(True),
            )
        )
        if selected_year_level:
            class_query = class_query.filter(
                AcademicYearClass.academic_year_level_id == selected_year_level.id
            )
        class_matches = class_query.all()
        selected_year_class = class_matches[0] if len(class_matches) == 1 else None
    if selected_year_class:
        class_id = selected_year_class.id
    else:
        class_id = None
    effective_year_level_id = (
        selected_year_level.id
        if selected_year_level
        else selected_year_class.academic_year_level_id if selected_year_class else None
    )
    classes = year_classes(selected_year_level.id) if selected_year_level else [item for level in levels for item in year_classes(level.id)]
    if selected_shift:
        if selected_year_class and getattr(selected_year_class, "school_shift", None) != selected_shift:
            selected_year_class = None
            class_id = None
            effective_year_level_id = selected_year_level.id if selected_year_level else None
        classes = [
            item for item in classes
            if getattr(item, "school_shift", None) == selected_shift
        ]
        levels = [
            level for level in levels
            if any(
                getattr(item, "school_shift", None) == selected_shift
                for item in year_classes(level.id)
            )
        ]
        if selected_year_level and not any(
            level.id == selected_year_level.id for level in levels
        ):
            # A previously selected level may have no class in the new shift.
            # Clear that stale hierarchy instead of rendering an empty scope
            # while the selector still points at the old level.
            selected_year_level = None
            level_id = None
            selected_year_class = None
            class_id = None
            effective_year_level_id = None
            classes = [
                item
                for level in levels
                for item in year_classes(level.id)
                if getattr(item, "school_shift", None) == selected_shift
            ]
    sections = (
        AcademicSection.query
        .filter_by(academic_class_id=selected_year_class.legacy_class_id, is_active=True)
        .order_by(AcademicSection.sort_order.asc(), AcademicSection.name.asc(), AcademicSection.id.asc())
        .all()
        if selected_year_class and selected_year_class.legacy_class_id
        else []
    )

    # Subject options are the union of the exact active offerings of the
    # classes currently visible in this scope.  A level-wide subject query
    # made excluded subjects and other-shift subjects leak into the selector.
    subject_items_by_id = {}
    subject_classes = [selected_year_class] if selected_year_class else classes
    subject_classes = [item for item in subject_classes if item and item.is_active]
    subject_class_ids = [item.id for item in subject_classes if item.id]
    subject_level_ids = {item.academic_year_level_id for item in subject_classes}
    if subject_level_ids:
        # Read all offerings and class exclusions once. The previous loop
        # called year_subjects_for_class_scope for every visible class, which
        # multiplied DB round-trips on the all-classes view.
        candidate_subjects = (
            AcademicYearSubject.query
            .filter(
                AcademicYearSubject.academic_year_id == selected_year.id,
                AcademicYearSubject.academic_year_level_id.in_(subject_level_ids),
                AcademicYearSubject.subject_kind == "exam",
                AcademicYearSubject.is_active.is_(True),
            )
            .order_by(
                AcademicYearSubject.sort_order.asc(),
                AcademicYearSubject.name.asc(),
                AcademicYearSubject.id.asc(),
            )
            .all()
        )
        exclusions_by_class = defaultdict(set)
        if subject_class_ids:
            for exclusion in (
                AcademicYearClassSubjectExclusion.query
                .filter(AcademicYearClassSubjectExclusion.academic_year_class_id.in_(subject_class_ids))
                .all()
            ):
                exclusions_by_class[exclusion.academic_year_class_id].add(
                    exclusion.academic_year_subject_id
                )
        for item in candidate_subjects:
            if any(
                item.academic_year_level_id == year_class.academic_year_level_id
                and item.id not in exclusions_by_class.get(year_class.id, set())
                for year_class in subject_classes
            ):
                subject_items_by_id[item.id] = item
    if not subject_items_by_id and effective_year_level_id:
        # A year-level with no class rows still needs its configured subjects
        # to remain selectable while setup is being completed.
        for item in year_subjects(
            selected_year.id,
            effective_year_level_id,
            subject_kind="exam",
        ):
            subject_items_by_id[item.id] = item
    year_scoped_subjects = sorted(
        subject_items_by_id.values(),
        key=lambda item: (item.sort_order, str(item.name or "").casefold(), item.id),
    )
    legacy_scoped_subjects = scoped_legacy_subjects(year_scoped_subjects)
    selected_year_subject = db.session.get(AcademicYearSubject, subject_id) if subject_id else None
    if selected_year_subject and (
        selected_year_subject.academic_year_id != selected_year.id
        or (getattr(selected_year_subject, "subject_kind", "exam") or "exam") != "exam"
        or selected_year_subject.id not in subject_items_by_id
    ):
        selected_year_subject = None
        subject_id = None
    subjects = year_scoped_subjects
    
    # If still no exam available, show empty analytics
    if not selected_exam or not exam_scope_ready:
        # Provide empty analytics structure to prevent template errors
        empty_analytics = {
            "grade_distribution": {"labels": [], "counts": [], "colors": [], "total": 0},
            "subject_performance": {"labels": [], "scores": []},
            "exam_trend": {"labels": [], "scores": []},
            "pass_fail_ratio": {"pass": 0, "fail": 0, "total": 0},
            "completion_rate": {"percentage": 0.0, "actual": 0, "expected": 0},
            "student_pass_fail": {"pass_count": 0, "fail_count": 0, "total_students": 0, "pass_pct": 0.0, "fail_pct": 0.0},
            "overall_average": 0,
            "top_performers": [],
            "bottom_performers": [],
            "total_students": 0,
            "highest_score": 0,
            "lowest_score": 0,
        }
        return render_template(
            "admin/analytics.html",
            selected_year=selected_year,
            selected_exam=selected_exam,
            scope_info={},
            analytics=empty_analytics,
            years=years,
            exams=exams,
            levels=levels,
            classes=classes,
            sections=sections,
            subjects=subjects,
            selected_level_id=level_id,
            selected_class_id=class_id,
            selected_section_id=section_id,
            selected_subject_id=subject_id,
            selected_shift=selected_shift,
            shift_options=("morning", "afternoon"),
            top_limit=top_limit,
            bottom_limit=bottom_limit,
            exam_scope_warning=exam_scope_warning,
            settings=get_settings(),
        )
    
    # Build scope info
    selected_section = db.session.get(AcademicSection, section_id) if section_id else None
    if selected_section and (
        not selected_year_class
        or selected_section.academic_class_id != selected_year_class.legacy_class_id
    ):
        selected_section = None
        section_id = None

    scope_info = {
        "level": selected_year_level,
        "class": selected_year_class,
        "section": selected_section,
        "subject": selected_year_subject,
    }
    
    students = (
        students_for_year_scope_query(
            selected_year.id,
            year_level_id=level_id,
            year_class_id=class_id,
            section_id=selected_section.id if selected_section else None,
        )
        .options(
            selectinload(Student.academic_class),
            selectinload(Student.academic_section),
        )
        .order_by(Student.full_name)
        .all()
    )
    placements = _year_placement_cache(students, selected_year.id)
    if selected_shift:
        shift_by_year_class_id = {
            year_class.id: getattr(year_class, "school_shift", None)
            for level in year_levels(selected_year.id)
            for year_class in year_classes(level.id)
        }
        students = [
            student
            for student in students
            if (
                (placement := placements.get((student.id, selected_year.id)))
                and shift_by_year_class_id.get(placement.get("academic_year_class_id")) == selected_shift
            )
        ]
    student_ids = [s.id for s in students]
    
    # Get results for this exam
    results_query = (
        Result.query.options(selectinload(Result.subject))
        .filter(
            Result.student_id.in_(student_ids or [-1]),
            Result.exam_id == selected_exam.id,
            Result.is_published.is_(True),
        )
    )
    if scope_info["subject"]:
        results_query = results_query.filter_by(subject_id=scope_info["subject"].legacy_subject_id)
    else:
        # Resolve the exact class offering, including historical subjects that
        # the class PDF retains for this year's roster. A year-level union is
        # not sufficient because class exclusions and legacy evidence differ.
        allowed_subject_ids = set()
        students_by_class = defaultdict(list)
        for student in students:
            placement = placements.get((student.id, selected_year.id)) or {}
            students_by_class[
                (placement.get("academic_year_level_id"), placement.get("academic_year_class_id"))
            ].append(student.id)
        for (year_level_id, year_class_id), scoped_ids in students_by_class.items():
            if not year_level_id:
                continue
            allowed_subject_ids.update(
                subject.id
                for subject in subjects_for_year_level(
                    selected_exam,
                    year_level_id,
                    year_class_id,
                    student_ids=scoped_ids,
                )
            )
        results_query = results_query.filter(Result.subject_id.in_(allowed_subject_ids or [-1]))
    results = results_query.all()
    
    # Scoped subjects for completion rate calculation
    scoped_subjects = (
        scoped_legacy_subjects([scope_info["subject"]])
        if scope_info["subject"] and scope_info["subject"].legacy_subject_id
        else ([] if scope_info["subject"] else legacy_scoped_subjects)
    )

    # Calculate analytics data with ranking limits
    analytics_data = build_analytics_data(
        results,
        students,
        selected_exam,
        top_limit,
        bottom_limit,
        scoped_subjects=scoped_subjects,
        academic_year_level_id=effective_year_level_id,
        year_scoped_subjects=year_scoped_subjects,
        selected_shift=selected_shift,
        selected_year_class_id=selected_year_class.id if selected_year_class else None,
        selected_subject_legacy_id=(
            scope_info["subject"].legacy_subject_id
            if scope_info["subject"] else None
        ),
    )
    
    return render_template(
        "admin/analytics.html",
        selected_year=selected_year,
        selected_exam=selected_exam,
        scope_info=scope_info,
        analytics=analytics_data,
        years=years,
        exams=exams,
        levels=levels,
        classes=classes,
        sections=sections,
        subjects=subjects,
        selected_level_id=level_id,
        selected_class_id=class_id,
        selected_section_id=section_id,
        selected_subject_id=subject_id,
        selected_shift=selected_shift,
        shift_options=("morning", "afternoon"),
        top_limit=top_limit,
        bottom_limit=bottom_limit,
        exam_scope_warning=exam_scope_warning,
        settings=get_settings(),
    )


def _analytics_report_student_level_id(student, classes_by_id, levels_by_name, legacy_class_matches):
    """Resolve a student's Results Hub level, retaining the legacy enrollment fallback."""
    if student.academic_level_id:
        return student.academic_level_id

    academic_class = classes_by_id.get(student.academic_class_id)
    if academic_class:
        return academic_class.academic_level_id

    if student.level:
        return levels_by_name.get(student.level.strip().lower())

    legacy_name = student.school_class.name if student.school_class else None
    matches = legacy_class_matches.get((legacy_name or "").strip().lower(), [])
    return matches[0].academic_level_id if len(matches) == 1 else None


def _analytics_report_student_class_id(student, classes_by_id, legacy_class_matches, level_id):
    """Resolve a student's Results Hub class, retaining the legacy enrollment fallback."""
    if student.academic_class_id:
        return student.academic_class_id

    legacy_name = student.school_class.name if student.school_class else None
    matches = legacy_class_matches.get((legacy_name or "").strip().lower(), [])
    for academic_class in matches:
        if academic_class.academic_level_id == level_id:
            return academic_class.id
    return matches[0].id if len(matches) == 1 else None


def _attendance_rows_for_exam_scope(academic_year, exam, student_ids):
    """Return the final attendance records for one Results Hub examination.

    Canonical attendance records point at ``Exam``.  The legacy ExamType arm
    keeps historical records readable during the ongoing Results Hub migration.
    It is deliberately restricted to the matching year/name, never all records
    in an academic year.
    """
    if not student_ids:
        return []
    scope_filters = [AttendanceRecord.exam_id == exam.id]
    legacy_exam_type = ExamType.query.filter_by(
        academic_year_id=academic_year.id,
        name=exam.name,
    ).first()
    if legacy_exam_type:
        scope_filters.append(
            db_and(
                AttendanceRecord.exam_id.is_(None),
                AttendanceRecord.exam_type_id == legacy_exam_type.id,
            )
        )
    return (
        AttendanceRecord.query.filter(
            AttendanceRecord.academic_year_id == academic_year.id,
            AttendanceRecord.student_id.in_(student_ids),
            db_or(*scope_filters),
        )
        .order_by(AttendanceRecord.recorded_at.desc(), AttendanceRecord.id.desc())
        .all()
    )


def build_analytics_results_report_data(academic_year, exam, selected_shift=None):
    """Build the reference report's LEVELS payload using published Results Hub data only."""
    year_level_scopes = year_levels(academic_year.id)
    year_classes_by_scope = {
        scope.id: year_classes(scope.id)
        for scope in year_level_scopes
    }
    legacy_report_mode = not year_level_scopes
    if legacy_report_mode:
        # A year with no Phase 1D bridge is an explicit legacy-only
        # compatibility case. Keep it readable without allowing this fallback
        # once any year-aware level exists.
        legacy_students = Student.query.filter_by(academic_year_id=academic_year.id).all()
        legacy_level_ids = {
            student.academic_level_id
            or (student.academic_class.academic_level_id if student.academic_class else None)
            for student in legacy_students
        }
        if exam.academic_level_id:
            legacy_level_ids.add(exam.academic_level_id)
        legacy_level_ids.discard(None)
        levels = (
            AcademicLevel.query
            .filter(AcademicLevel.id.in_(legacy_level_ids))
            .filter(AcademicLevel.is_active.is_(True))
            .order_by(AcademicLevel.sort_order, AcademicLevel.name, AcademicLevel.id)
            .all()
            if legacy_level_ids else []
        )
        classes = (
            AcademicClass.query
            .filter(AcademicClass.academic_level_id.in_(legacy_level_ids))
            .filter(AcademicClass.is_active.is_(True))
            .order_by(AcademicClass.sort_order, AcademicClass.name, AcademicClass.id)
            .all()
            if legacy_level_ids else []
        )
    else:
        levels = year_level_options(academic_year.id)
        classes = [
            # The year-scoped mapping is authoritative.  A legacy class can
            # retain an old level link after the school restructures its
            # hierarchy; using ``year_class.legacy_class.academic_level_id``
            # here would make valid students disappear from the report.
            SimpleNamespace(
                id=year_class.legacy_class_id,
                name=year_class.name,
                academic_level_id=scope.legacy_level_id,
                sort_order=year_class.sort_order,
                is_active=year_class.is_active,
                school_shift=getattr(year_class, "school_shift", None),
                year_class=year_class,
            )
            for scope in year_level_scopes
            for year_class in year_classes_by_scope[scope.id]
            if year_class.legacy_class_id and year_class.is_active
        ]
    classes_by_id = {academic_class.id: academic_class for academic_class in classes}
    levels_by_name = {level.name.strip().lower(): level.id for level in levels if level.name}
    classes_by_level = defaultdict(list)
    legacy_class_matches = defaultdict(list)
    for academic_class in classes:
        classes_by_level[academic_class.academic_level_id].append(academic_class)
        legacy_class_matches[academic_class.name.strip().lower()].append(academic_class)

    # Results reports must start from the selected year's enrollment scope.
    # The mutable legacy placement on Student is only a compatibility source
    # for students that have no enrollment for this year.
    students = (
        students_for_year_scope_query(academic_year.id)
        .options(
            selectinload(Student.academic_level),
            selectinload(Student.academic_class),
            selectinload(Student.school_class),
        )
        .order_by(Student.full_name)
        .all()
    )
    placement_cache = _year_placement_cache(students, academic_year.id)
    students_by_level_class = defaultdict(list)
    scoped_students = []
    for student in students:
        placement = placement_cache.get((student.id, academic_year.id))
        if legacy_report_mode and (
            not placement or placement.get("context_status") == "unresolved"
        ):
            # Legacy-only years do not have AcademicYearLevel/Class bridge
            # rows yet. Keep their historical Student placement readable for
            # the report without enabling this fallback for year-aware data.
            legacy_class = student.academic_class
            legacy_level_id = student.academic_level_id or (
                legacy_class.academic_level_id if legacy_class else None
            )
            legacy_class_id = student.academic_class_id or (
                legacy_class.id if legacy_class else None
            )
            if legacy_level_id and legacy_class_id:
                placement = {
                    "source": "legacy-report",
                    "context_status": "legacy_compatible",
                    "academic_year_id": academic_year.id,
                    "academic_year_level_id": None,
                    "academic_year_class_id": None,
                    "academic_level_id": legacy_level_id,
                    "academic_class_id": legacy_class_id,
                    "academic_section_id": student.academic_section_id,
                    "class_name": legacy_class.name if legacy_class else None,
                    "level_name": student.level,
                    "section_name": None,
                }
        level_id = placement.get("academic_level_id") if placement else None
        class_id = placement.get("academic_class_id") if placement else None
        if (
            level_id in classes_by_level
            and class_id in classes_by_id
            and classes_by_id[class_id].academic_level_id == level_id
            and (
                not selected_shift
                or getattr(classes_by_id[class_id], "school_shift", None) == selected_shift
            )
        ):
            students_by_level_class[(level_id, class_id)].append(student)
            scoped_students.append(student)

    included_levels = [
        level for level in levels
        if any(students_by_level_class.get((level.id, academic_class.id)) for academic_class in classes_by_level[level.id])
    ]
    student_ids = [student.id for student in scoped_students]
    if not student_ids:
        return []

    results = (
        Result.query.options(selectinload(Result.subject))
        .filter(
            Result.exam_id == exam.id,
            Result.is_published.is_(True),
            Result.student_id.in_(student_ids),
        )
        .all()
    )
    # Attendance is the source of truth for an examination sitting.  A student
    # counts only after Joogid/present or Daahid/late was recorded.  Older
    # records can contain localized labels, which ``counts_as_exam_sitting``
    # normalizes without rewriting historical data.
    latest_attendance = {}
    for record in _attendance_rows_for_exam_scope(academic_year, exam, student_ids):
        if not record.subject_id:
            continue
        latest_attendance.setdefault((record.student_id, record.subject_id), record)

    ordinary_totals_by_student = defaultdict(lambda: {"score": 0.0, "maximum": 0.0})
    results_by_level_subject = defaultdict(lambda: defaultdict(list))
    grade_cache = load_grade_scale_cache(exam.id)

    def is_pass(score):
        return bool(grade_for_from_cache(score, grade_cache).get("is_pass"))

    def gender_bucket(student):
        gender = str(student.gender or "").strip().lower()
        return "f" if gender == "female" else "m"

    student_level_lookup = {}
    student_class_lookup = {}
    for (level_id, _class_id), grouped_students in students_by_level_class.items():
        for student in grouped_students:
            student_level_lookup[student.id] = level_id
            student_class_lookup[student.id] = _class_id
    subject_ids_by_level = defaultdict(set)
    subject_ids_by_student = defaultdict(set)
    # Legacy-only years do not have AcademicYearLevel bridge IDs. Keep an
    # empty mapping so shared score-resolution code can safely pass None.
    year_level_by_legacy = {}
    if legacy_report_mode:
        for level in levels:
            subject_ids_by_level[level.id].update(
                subject.id
                for subject in Subject.query.filter_by(academic_level_id=level.id, is_active=True).all()
            )
        for student in scoped_students:
            subject_ids_by_student[student.id].update(
                subject_ids_by_level.get(student_level_lookup.get(student.id), set())
            )
    else:
        year_level_by_legacy = {
            scope.legacy_level_id: scope.id
            for scope in year_level_scopes
            if scope.legacy_level_id
        }
        year_class_by_legacy_scope = {}
        subject_scope_cache = {}
        historical_subject_scope_cache = {}
        for scope in year_level_scopes:
            if not scope.legacy_level_id:
                continue
            for year_class in year_classes_by_scope[scope.id]:
                if year_class.legacy_class_id:
                    year_class_by_legacy_scope[(scope.legacy_level_id, year_class.legacy_class_id)] = year_class.id
        for student in scoped_students:
            level_id = student_level_lookup.get(student.id)
            legacy_class_id = student_class_lookup.get(student.id)
            scope_id = year_level_by_legacy.get(level_id)
            year_class_id = year_class_by_legacy_scope.get((level_id, legacy_class_id))
            cache_key = (scope_id, year_class_id)
            if cache_key not in subject_scope_cache:
                subject_scope_cache[cache_key] = {
                    item.legacy_subject_id
                    for item in year_subjects_for_class_scope(
                        academic_year.id,
                        scope_id,
                        year_class_id,
                        subject_kind="exam",
                    )
                    if item.legacy_subject_id
                } if scope_id else set()
            history_cache_key = (scope_id, year_class_id)
            if history_cache_key not in historical_subject_scope_cache:
                class_students = students_by_level_class.get((level_id, legacy_class_id), [])
                historical_subject_scope_cache[history_cache_key] = {
                    subject.id
                    for subject in historical_subjects_for_class_scope(
                        exam,
                        scope_id,
                        year_class_id,
                        legacy_class_id=legacy_class_id,
                        student_ids=[item.id for item in class_students],
                    )
                } if scope_id else set()
            historical_subject_ids = historical_subject_scope_cache[history_cache_key]
            subject_ids_by_student[student.id].update(
                subject_scope_cache[cache_key] | historical_subject_ids
            )
            subject_ids_by_level[level_id].update(
                subject_scope_cache[cache_key] | historical_subject_ids
            )
    scoped_subjects_by_level = {
        scope.legacy_level_id: {
            subject.id: subject
            for subject in scoped_legacy_subjects(
                year_subjects(
                    academic_year.id,
                    scope.id,
                    active_only=False,
                    subject_kind="exam",
                )
            )
        }
        for scope in year_level_scopes
        if scope.legacy_level_id
    }

    # The selected class scope can include subjects retained from older
    # mappings.  Add those historical subjects to the display lookup too, so
    # their maximum marks remain part of the denominator even when no Result
    # row exists for a student.
    report_subject_ids = set().union(*subject_ids_by_level.values()) if subject_ids_by_level else set()
    report_subjects_by_id = {}
    for subject_map in scoped_subjects_by_level.values():
        report_subjects_by_id.update(subject_map)
    unresolved_report_subject_ids = report_subject_ids - set(report_subjects_by_id)
    if unresolved_report_subject_ids:
        report_subjects_by_id.update(
            {
                subject.id: subject
                for subject in Subject.query.filter(
                    Subject.id.in_(unresolved_report_subject_ids)
                ).all()
            }
        )
    for level_id, subject_ids in subject_ids_by_level.items():
        subject_map = scoped_subjects_by_level.setdefault(level_id, {})
        for subject_id in subject_ids:
            subject = report_subjects_by_id.get(subject_id)
            if subject is not None:
                subject_map.setdefault(subject_id, subject)

    # Attendance only counts toward this report when the recorded subject is
    # an official exam subject for the student's resolved year-level. A stale
    # or cross-level attendance row must never make a student appear as having
    # sat this examination.
    subject_sitting_student_ids = defaultdict(set)
    for (student_id, subject_id), record in latest_attendance.items():
        student_level_id = student_level_lookup.get(student_id)
        if (
            student_level_id
            and subject_id in subject_ids_by_student.get(student_id, set())
            and counts_as_exam_sitting(record.status)
        ):
            subject_sitting_student_ids[subject_id].add(student_id)
    exam_sitting_student_ids = (
        set().union(*subject_sitting_student_ids.values())
        if subject_sitting_student_ids else set()
    )

    for result in results:
        level_id = student_level_lookup.get(result.student_id)
        if (
            not level_id
            or not result.subject
            or result.subject_id not in subject_ids_by_student.get(result.student_id, set())
            or result.student_id not in subject_sitting_student_ids.get(result.subject_id, set())
        ):
            continue
        display_subject = scoped_subjects_by_level.get(level_id, {}).get(
            result.subject_id,
            result.subject,
        )
        resolved_max = resolve_subject_max_score(
            display_subject,
            exam=exam,
            academic_year_level_id=year_level_by_legacy.get(level_id),
            academic_level_id=level_id,
        )
        if resolved_max <= 0:
            continue
        result_pct = round(float(result.score or 0) / float(resolved_max) * 100, 4)
        ordinary_totals_by_student[result.student_id]["score"] += float(result.score or 0)
        results_by_level_subject[level_id][result.subject_id].append(
            (result.student_id, display_subject, result_pct)
        )

    # Every subject in the selected class/exam contributes its maximum mark to
    # the denominator.  A missing Result row therefore contributes zero points
    # while remaining visible as "Natiijo lama gelin" in the detailed views.
    for student in scoped_students:
        level_id = student_level_lookup.get(student.id)
        subject_map = scoped_subjects_by_level.get(level_id, {})
        maximum_total = 0.0
        for subject_id in subject_ids_by_student.get(student.id, set()):
            display_subject = subject_map.get(subject_id) or report_subjects_by_id.get(subject_id)
            if display_subject is None:
                continue
            resolved_max = resolve_subject_max_score(
                display_subject,
                exam=exam,
                academic_year_level_id=year_level_by_legacy.get(level_id),
                academic_level_id=level_id,
            )
            if resolved_max > 0:
                maximum_total += float(resolved_max)
        ordinary_totals_by_student[student.id]["maximum"] = maximum_total

    # Behavior scoring is the same source used by the student roster: the
    # selected exam's behavior session contributes its natural score and
    # maximum to the overall percentage. Keep it batched per level so the PDF
    # does not issue one ledger query per student.
    behavior_scores_by_student = {}
    if not legacy_report_mode:
        for level_id in {level.id for level in levels}:
            level_students = [
                student
                for academic_class in classes_by_level[level_id]
                for student in students_by_level_class.get((level_id, academic_class.id), [])
            ]
            academic_year_level_id = year_level_by_legacy.get(level_id)
            if level_students and academic_year_level_id:
                behavior_scores_by_student.update(
                    get_behavior_scores_for_students(
                        level_students,
                        exam,
                        academic_year_level_id,
                    )
                )

    student_averages = {
        student.id: round(
            (
                ordinary_totals_by_student[student.id]["score"]
                + float((behavior_scores_by_student.get(student.id) or {}).get("report_session_score") or 0)
            )
            / (
                ordinary_totals_by_student[student.id]["maximum"]
                + float((behavior_scores_by_student.get(student.id) or {}).get("report_session_maximum") or 0)
            )
            * 100,
            4,
        )
        for student in scoped_students
        if (
            ordinary_totals_by_student[student.id]["maximum"]
            + float((behavior_scores_by_student.get(student.id) or {}).get("report_session_maximum") or 0)
        ) > 0
    }

    level_styles = ("sec", "up", "low")
    level_titles = {
        "secondary": "Dugsiga Sare",
        "upper primary": "Dugsiga Dhexe",
        "lower primary": "Dugsiga Hoose",
    }
    levels_data = []
    for position, level in enumerate(included_levels, start=1):
        class_rows = []
        for academic_class in classes_by_level[level.id]:
            class_students = students_by_level_class.get((level.id, academic_class.id), [])
            if not class_students:
                continue

            row = {
                "name": academic_class.name,
                "m": 0,
                "mAbsent": 0,
                "mApp": 0,
                "mPassed": 0,
                "mFailed": 0,
                "mMissing": 0,
                "mPass": 0,
                "f": 0,
                "fAbsent": 0,
                "fApp": 0,
                "fPassed": 0,
                "fFailed": 0,
                "fMissing": 0,
                "fPass": 0,
                "avg": 0,
            }
            bucket_sitting_counts = {"m": 0, "f": 0}
            bucket_pass_counts = {"m": 0, "f": 0}
            class_scores = []
            for student in class_students:
                bucket = gender_bucket(student)
                row[bucket] += 1
                if student.id not in exam_sitting_student_ids:
                    row[f"{bucket}Absent"] += 1
                    continue
                bucket_sitting_counts[bucket] += 1
                student_average = student_averages.get(student.id)
                if student_average is not None:
                    class_scores.append(student_average)
                    if is_pass(student_average):
                        bucket_pass_counts[bucket] += 1
                else:
                    row[f"{bucket}Missing"] += 1

            row["mApp"] = bucket_sitting_counts["m"]
            row["mPassed"] = bucket_pass_counts["m"]
            row["mFailed"] = max(row["mApp"] - row["mPassed"] - row["mMissing"], 0)
            m_scored = row["mApp"] - row["mMissing"]
            row["mPass"] = round(row["mPassed"] / m_scored * 100, 2) if m_scored else 0
            row["fApp"] = bucket_sitting_counts["f"]
            row["fPassed"] = bucket_pass_counts["f"]
            row["fFailed"] = max(row["fApp"] - row["fPassed"] - row["fMissing"], 0)
            f_scored = row["fApp"] - row["fMissing"]
            row["fPass"] = round(row["fPassed"] / f_scored * 100, 2) if f_scored else 0
            row["avg"] = round(sum(class_scores) / len(class_scores), 1) if class_scores else 0
            class_rows.append(row)

        subject_rows = []
        offered_subject_ids = subject_ids_by_level.get(level.id, set())
        if legacy_report_mode:
            level_subjects = {
                subject.id: subject
                for subject in Subject.query.filter_by(
                    academic_level_id=level.id,
                    is_active=True,
                ).all()
            }
        else:
            # A year-aware level can have class-specific subject exclusions.
            # ``subjects_for_scope`` intentionally returns nothing when a
            # level has classes, so it cannot build the report's level-wide
            # subject header.  Use the union already resolved per class while
            # keeping each student's result rows class-scoped above.
            level_subjects = dict(scoped_subjects_by_level.get(level.id, {}))
            for subject_id in offered_subject_ids:
                if subject_id not in level_subjects:
                    subject = db.session.get(Subject, subject_id)
                    if subject and subject.is_active:
                        level_subjects[subject_id] = subject
            level_subjects = {
                subject_id: subject
                for subject_id, subject in level_subjects.items()
                if subject_id in offered_subject_ids and subject
            }
        for subject in sorted(level_subjects.values(), key=lambda item: (item.sort_order, item.name)):
            records = results_by_level_subject[level.id].get(subject.id, [])
            scores = [score for _student_id, _subject, score in records]
            sat_count = len(subject_sitting_student_ids.get(subject.id, set()))
            passed_count = sum(1 for score in scores if is_pass(score))
            scored_student_ids = {student_id for student_id, _subject, _score in records}
            scored_count = len(scored_student_ids)
            subject_rows.append({
                "name": subject_display_name(subject),
                "avg": round(sum(scores) / len(scores), 1) if scores else 0,
                "appeared": sat_count,
                "scored": scored_count,
                "passed": passed_count,
                "failed": max(scored_count - passed_count, 0),
                "missing": max(sat_count - scored_count, 0),
                "pass": round(passed_count / scored_count * 100, 2) if scored_count else 0,
            })

        behavior_rows = []
        behavior_aggregates = defaultdict(
            lambda: {
                "subject_name": "Anshax iyo Xaadir",
                "appeared": 0,
                "passed": 0,
                "failed": 0,
                "incomplete": 0,
                "score": 0.0,
                "maximum": 0.0,
            }
        )
        level_students = [
            student
            for academic_class in classes_by_level[level.id]
            for student in students_by_level_class.get((level.id, academic_class.id), [])
        ]
        for student in level_students:
            summary = behavior_scores_by_student.get(student.id) or {}
            for config_id, detail in (summary.get("by_configuration") or {}).items():
                aggregate = behavior_aggregates[config_id]
                aggregate["subject_name"] = detail.get("subject_name") or aggregate["subject_name"]
                if detail.get("incomplete") and not detail.get("scored"):
                    aggregate["incomplete"] += 1
                if not detail.get("scored"):
                    continue
                aggregate["appeared"] += 1
                aggregate["score"] += float(detail.get("score") or 0)
                aggregate["maximum"] += float(detail.get("maximum") or 0)
                if detail.get("passed"):
                    aggregate["passed"] += 1
                else:
                    aggregate["failed"] += 1
        for aggregate in behavior_aggregates.values():
            if not aggregate["appeared"] and not aggregate["incomplete"]:
                continue
            behavior_rows.append({
                "name": aggregate["subject_name"],
                "appeared": aggregate["appeared"],
                "passed": aggregate["passed"],
                "failed": aggregate["failed"],
                "incomplete": aggregate["incomplete"],
                "avg": round(
                    aggregate["score"] / aggregate["maximum"] * 100,
                    1,
                ) if aggregate["maximum"] else 0,
                "pass": round(
                    aggregate["passed"] / aggregate["appeared"] * 100,
                    2,
                ) if aggregate["appeared"] else 0,
            })

        if not class_rows or not subject_rows:
            continue
        level_name = level.name or "Level"
        class_names = " - ".join(item.name for item in classes_by_level[level.id])
        level_students = [
            student
            for academic_class in classes_by_level[level.id]
            for student in students_by_level_class.get((level.id, academic_class.id), [])
        ]
        grade_counts = defaultdict(int)
        for student in level_students:
            if student.id not in exam_sitting_student_ids:
                continue
            student_average = student_averages.get(student.id)
            if student_average is not None:
                grade_counts[grade_for_from_cache(student_average, grade_cache).get("grade", "-")] += 1
        level_scores = [
            student_averages[student.id]
            for student in level_students
            if student.id in exam_sitting_student_ids and student.id in student_averages
        ]
        levels_data.append({
            "key": f"level-{level.id}",
            "cls": level_styles[(position - 1) % len(level_styles)],
            "index": f"{position:02d} / {len(included_levels):02d}",
            "name": level_name,
            "title": level_titles.get(level_name.strip().lower(), level_name),
            "subtitle": f"{level_name} - {class_names}",
            "year": academic_year.name,
            "exam": exam.name,
            "classes": class_rows,
            "subjects": subject_rows,
            "behavior": behavior_rows,
            "overall_avg": round(sum(level_scores) / len(level_scores), 1) if level_scores else 0,
            "grade_counts": dict(grade_counts),
            "grade_total": sum(grade_counts.values()),
            "selected_shift": selected_shift,
        })
    return levels_data


def analytics_report_grade_bands(exam):
    """Return the twelve report slots, populated from the live Grade Management scale."""
    active_rows = GradeScale.query.filter(
        db_or(GradeScale.is_active.is_(True), GradeScale.is_active.is_(None))
    )
    exam_scales = (
        active_rows.filter(GradeScale.exam_id == exam.id)
        .order_by(GradeScale.sort_order, GradeScale.min_score.desc())
        .all()
    )
    global_scales = (
        active_rows.filter(GradeScale.exam_id.is_(None))
        .order_by(GradeScale.sort_order, GradeScale.min_score.desc())
        .all()
    )

    # Grade resolution gives an exam-specific row priority, then falls back to the
    # global scale. Mirror that display behaviour here so a partially customised
    # exam still shows the complete, live Grade Management scale in the report.
    exam_grade_keys = {(scale.grade or "").strip().casefold() for scale in exam_scales}
    scales = exam_scales + [
        scale
        for scale in global_scales
        if (scale.grade or "").strip().casefold() not in exam_grade_keys
    ]
    scale_by_grade = {
        (scale.grade or "").strip().casefold(): scale
        for scale in scales
    }
    normalized_by_id = {
        row["payload"]["id"]: row
        for bucket in ("exam", "global", "fallback")
        for row in load_grade_scale_cache(exam.id).get(bucket, [])
    }

    # The report has a fixed twelve-card visual grid.  Its labels and fallback
    # colours reuse the system's canonical Grade Management defaults; a slot
    # without a configured scale remains visibly empty and never affects the
    # grade engine or any calculation.
    bands = []
    for default in DEFAULT_GRADE_SCALES:
        scale = scale_by_grade.get(default["grade"].casefold())
        if scale:
            normalized = normalized_by_id.get(scale.id)
            bands.append({
                "g": scale.grade,
                "lo": float(normalized["min_score"] if normalized else scale.min_score),
                "hi": float(normalized["max_score"] if normalized else scale.max_score),
                "color": scale.badge_color or default["badge_color"],
                "text_color": scale.text_color or default["text_color"],
                "background_color": scale.background_color or default["background_color"],
                "border_color": scale.border_color or default["border_color"],
                "comment_color": scale.comment_color or scale.badge_color or default.get("comment_color", default["badge_color"]),
                "configured": True,
            })
        else:
            bands.append({
                "g": default["grade"],
                "lo": None,
                "hi": None,
                "color": default["badge_color"],
                "text_color": default["text_color"],
                "background_color": default["background_color"],
                "border_color": default["border_color"],
                "comment_color": default.get("comment_color", default["badge_color"]),
                "configured": False,
            })
    return bands


@advanced_results_bp.route("/analytics/results-report")
def analytics_results_report():
    """Render the printable, per-level exam analytics report from live Results Hub data."""
    year_id = int_or_none(request.args.get("year_id"))
    exam_id = int_or_none(request.args.get("exam_id"))
    selected_shift = (request.args.get("shift") or "").strip().lower() or None
    if selected_shift not in (None, "morning", "afternoon"):
        selected_shift = None
    selected_year = get_default_academic_year(year_id)
    if not selected_year:
        flash("Please select an academic year before opening the results report.", "warning")
        return redirect(url_for("admin_advanced_results.analytics"))

    selected_exam = resolve_exam_for_year(exam_id, selected_year)
    if not selected_exam or selected_exam.academic_year_id != selected_year.id:
        flash("Please select a valid exam for the selected academic year.", "warning")
        return redirect(url_for("admin_advanced_results.analytics", year_id=selected_year.id))
    exam_scope_ready, exam_scope_warning = validate_exam_year_scope(selected_exam)
    if not exam_scope_ready:
        flash(exam_scope_warning, "warning")
        return redirect(url_for(
            "admin_advanced_results.analytics",
            year_id=selected_year.id,
            exam_id=selected_exam.id,
            shift=selected_shift,
        ))

    settings = get_settings()
    return render_template(
        "admin/analytics_results_report.html",
        levels_data=build_analytics_results_report_data(
            selected_year,
            selected_exam,
            selected_shift=selected_shift,
        ),
        grade_bands=analytics_report_grade_bands(selected_exam),
        report_school={
            "name": settings.get("school_name") or "",
            "logo_url": stored_asset_url(settings.get("logo_path")),
        },
    )


@advanced_results_bp.route("/analytics/grade-drill-down")
def analytics_grade_drill_down():
    """Return JSON list of students who achieved a given grade, matching current filter scope."""
    year_id    = int_or_none(request.args.get("year_id"))
    exam_id    = int_or_none(request.args.get("exam_id"))
    level_id   = int_or_none(request.args.get("level_id"))
    class_id   = int_or_none(request.args.get("class_id"))
    section_id = int_or_none(request.args.get("section_id"))
    subject_id = int_or_none(request.args.get("subject_id"))
    selected_shift = (request.args.get("shift") or "").strip().lower() or None
    if selected_shift not in (None, "morning", "afternoon"):
        selected_shift = None
    grade_letter = (request.args.get("grade") or "").strip()

    if not year_id or not exam_id or not grade_letter:
        return jsonify({"error": "Missing required params: year_id, exam_id, grade"}), 400

    selected_year = db.session.get(AcademicYear, year_id)
    selected_exam = db.session.get(Exam, exam_id)
    if not selected_year or not selected_exam or selected_exam.academic_year_id != selected_year.id:
        return jsonify({"error": "Invalid year or exam"}), 404

    # Analytics selectors use year-aware IDs. Validate the complete hierarchy
    # here before querying results so a stale/cross-year request cannot fall
    # into the legacy-ID mapper or return an HTML error page to fetch().
    selected_year_level = None
    if level_id:
        selected_year_level = db.session.get(AcademicYearLevel, level_id)
        if not selected_year_level or selected_year_level.academic_year_id != selected_year.id:
            return jsonify({"error": "Selected level is not configured for this academic year"}), 400

    selected_year_class = None
    if class_id:
        selected_year_class = db.session.get(AcademicYearClass, class_id)
        if not selected_year_class:
            return jsonify({"error": "Selected class does not exist"}), 400
        if selected_year_level and selected_year_class.academic_year_level_id != selected_year_level.id:
            return jsonify({"error": "Selected class does not belong to the selected level"}), 400
        if selected_year_class.academic_year_level.academic_year_id != selected_year.id:
            return jsonify({"error": "Selected class is not configured for this academic year"}), 400
        selected_year_level = selected_year_level or selected_year_class.academic_year_level

    selected_year_subject = None
    if subject_id:
        selected_year_subject = db.session.get(AcademicYearSubject, subject_id)
        if (
            not selected_year_subject
            or selected_year_subject.academic_year_id != selected_year.id
            or (getattr(selected_year_subject, "subject_kind", "exam") or "exam") != "exam"
        ):
            return jsonify({"error": "Selected subject is not configured for this academic year"}), 400
        if selected_year_level and selected_year_subject.academic_year_level_id != selected_year_level.id:
            return jsonify({"error": "Selected subject does not belong to the selected level"}), 400
        if selected_year_class and not is_year_subject_available_for_class(selected_year_subject, selected_year_class.id):
            return jsonify({"error": "Selected subject is not available for the selected class"}), 400

    if section_id:
        selected_section = db.session.get(AcademicSection, section_id)
        if not selected_section:
            return jsonify({"error": "Selected section does not exist"}), 400
        if selected_year_class and selected_section.academic_class_id != selected_year_class.legacy_class_id:
            return jsonify({"error": "Selected section does not belong to the selected class"}), 400

    students = (
        students_for_year_scope_query(
            selected_year.id,
            year_level_id=selected_year_level.id if selected_year_level else None,
            year_class_id=selected_year_class.id if selected_year_class else None,
            section_id=section_id,
        )
        .options(
            selectinload(Student.academic_class),
            selectinload(Student.academic_section),
        )
        .order_by(Student.full_name)
        .all()
    )
    placements = _year_placement_cache(students, selected_year.id)
    shift_cache = {}
    for placement in placements.values():
        year_class_id = placement.get("academic_year_class_id") if placement else None
        if year_class_id and year_class_id not in shift_cache:
            year_class = db.session.get(AcademicYearClass, year_class_id)
            shift_cache[year_class_id] = getattr(year_class, "school_shift", None)
    if selected_shift:
        students = [
            student
            for student in students
            if shift_cache.get(
                (placements.get((student.id, selected_year.id)) or {}).get("academic_year_class_id")
            ) == selected_shift
        ]
    student_ids = [s.id for s in students]

    results_query = (
        Result.query.options(selectinload(Result.subject))
        .filter(
            Result.student_id.in_(student_ids),
            Result.exam_id == selected_exam.id,
            Result.is_published.is_(True),
        )
    )
    if selected_year_subject:
        if not selected_year_subject.legacy_subject_id:
            return jsonify([])
        results_query = results_query.filter_by(subject_id=selected_year_subject.legacy_subject_id)
    else:
        allowed_legacy_subject_ids = set()
        class_student_ids = defaultdict(list)
        for student in students:
            placement = placements.get((student.id, selected_year.id)) or {}
            class_student_ids[
                (placement.get("academic_year_level_id"), placement.get("academic_year_class_id"))
            ].append(student.id)
        for (year_level_id, year_class_id), scoped_ids in class_student_ids.items():
            if not year_level_id:
                continue
            allowed_legacy_subject_ids.update(
                subject.id
                for subject in subjects_for_year_level(
                    selected_exam,
                    year_level_id,
                    year_class_id,
                    student_ids=scoped_ids,
                )
            )
        results_query = results_query.filter(Result.subject_id.in_(allowed_legacy_subject_ids or {-1}))
    results = results_query.all()
    class_student_ids = defaultdict(list)
    for student in students:
        placement = placements.get((student.id, selected_year.id)) or {}
        class_student_ids[
            (placement.get("academic_year_level_id"), placement.get("academic_year_class_id"))
        ].append(student.id)
    scoped_subject_views = {}
    for (year_level_id, year_class_id), scoped_ids in class_student_ids.items():
        if not year_level_id:
            continue
        for subject in subjects_for_year_level(
            selected_exam,
            year_level_id,
            year_class_id,
            student_ids=scoped_ids,
        ):
            scoped_subject_views[subject.id] = subject
    scoped_subjects = list(scoped_subject_views.values())
    selected_subject_legacy_id = selected_year_subject.legacy_subject_id if selected_year_subject else None
    analytics_data = build_analytics_data(
        results,
        students,
        selected_exam,
        scoped_subjects=scoped_subjects,
        academic_year_level_id=selected_year_level.id if selected_year_level else None,
        selected_shift=selected_shift,
        selected_year_class_id=selected_year_class.id if selected_year_class else None,
        selected_subject_legacy_id=selected_subject_legacy_id,
        include_trend=False,
    )
    rows = [
        row for row in analytics_data.get("grade_drill_rows", [])
        if row.get("grade") == grade_letter
    ]
    for i, row in enumerate(rows, 1):
        row["row_num"] = i

    return jsonify(rows)


def build_analytics_data(
    results,
    students,
    exam,
    top_limit=5,
    bottom_limit=5,
    scoped_subjects=None,
    academic_year_level_id=None,
    year_scoped_subjects=None,
    selected_shift=None,
    selected_year_class_id=None,
    selected_subject_legacy_id=None,
    include_trend=True,
):
    """Build the admin analytics snapshot from the same scope as the PDF.

    The old implementation averaged individual ``Result`` rows.  That made a
    class with missing marks look better than the official class PDF and let
    the trend query include students from another shift.  This implementation
    starts with the selected-year enrollment, resolves each student's exact
    year/class subject offering, and calculates every aggregate from student
    totals and subject maxima.
    """
    students = list(students or [])
    total_students_count = len(students)
    students_by_id = {student.id: student for student in students}
    placement_cache = _year_placement_cache(students, exam.academic_year_id)
    year_class_shift_cache = {}
    for placement in placement_cache.values():
        year_class_id = placement.get("academic_year_class_id") if placement else None
        if year_class_id and year_class_id not in year_class_shift_cache:
            year_class = db.session.get(AcademicYearClass, year_class_id)
            year_class_shift_cache[year_class_id] = getattr(year_class, "school_shift", None)

    # Keep the function defensive when called outside the route.  The route
    # already filters students by shift/class/section, but this prevents a
    # future caller from widening the snapshot accidentally.
    scoped_students = []
    for student in students:
        placement = placement_cache.get((student.id, exam.academic_year_id)) or {}
        if academic_year_level_id and placement.get("academic_year_level_id") != academic_year_level_id:
            continue
        if selected_year_class_id and placement.get("academic_year_class_id") != selected_year_class_id:
            continue
        if selected_shift and year_class_shift_cache.get(placement.get("academic_year_class_id")) != selected_shift:
            continue
        scoped_students.append(student)
    students = scoped_students
    students_by_id = {student.id: student for student in students}
    placement_cache = {key: value for key, value in placement_cache.items() if key[0] in students_by_id}

    grade_cache = load_grade_scale_cache(exam.id)
    grade_cache_by_exam = {exam.id: grade_cache}
    max_score_cache = {}
    offering_cache = {}
    behavior_cache = {}

    def cached_grade_for(score, context_exam=None):
        context_exam = context_exam or exam
        if context_exam.id not in grade_cache_by_exam:
            grade_cache_by_exam[context_exam.id] = load_grade_scale_cache(context_exam.id)
        return grade_for_from_cache(score, grade_cache_by_exam[context_exam.id])

    def class_subjects(context_exam, year_level_id, year_class_id, student_ids):
        cache_key = (context_exam.id, year_level_id, year_class_id)
        if cache_key not in offering_cache:
            if year_level_id:
                offering_cache[cache_key] = {
                    subject.id: subject
                    for subject in subjects_for_year_level(
                        context_exam,
                        year_level_id,
                        year_class_id,
                        student_ids=student_ids,
                    )
                }
            else:
                offering_cache[cache_key] = {}
        return offering_cache[cache_key]

    students_by_class = defaultdict(list)
    for student in students:
        placement = placement_cache.get((student.id, exam.academic_year_id)) or {}
        students_by_class[
            (placement.get("academic_year_level_id"), placement.get("academic_year_class_id"))
        ].append(student.id)

    def subject_maximum(subject, context_exam, placement):
        context_year_level = placement.get("academic_year_level_id") if placement else None
        context_legacy_level = placement.get("academic_level_id") if placement else None
        cache_key = (
            context_exam.id,
            context_year_level,
            context_legacy_level,
            getattr(subject, "id", None),
        )
        if cache_key not in max_score_cache:
            max_score_cache[cache_key] = resolve_subject_max_score(
                subject,
                exam=context_exam,
                academic_year_level_id=context_year_level,
                academic_level_id=context_legacy_level,
            )
        return max_score_cache[cache_key]

    def behavior_totals(context_exam):
        if context_exam.id in behavior_cache:
            return behavior_cache[context_exam.id]
        totals = {}
        by_level = defaultdict(list)
        for student in students:
            placement = placement_cache.get((student.id, exam.academic_year_id)) or {}
            by_level[placement.get("academic_year_level_id")].append(student)
        for year_level_id, level_students in by_level.items():
            if year_level_id:
                summaries = get_behavior_scores_for_students(
                    level_students,
                    context_exam,
                    year_level_id,
                    include_annual=False,
                )
                for student in level_students:
                    summary = summaries.get(student.id) or {}
                    details = [
                        item
                        for item in (summary.get("by_configuration") or {}).values()
                        if item.get("has_reports")
                    ]
                    totals[student.id] = {
                        "score": sum(float(item.get("session_score") or 0) for item in details),
                        "maximum": sum(float(item.get("session_maximum") or 0) for item in details),
                    }
            else:
                for student in level_students:
                    reports = get_behavior_report_data(
                        student,
                        context_exam,
                        placement=placement_cache.get((student.id, exam.academic_year_id)),
                    )
                    totals[student.id] = {
                        "score": sum(float(item.get("session_score") or 0) for item in reports if item.get("available")),
                        "maximum": sum(float(item.get("session_maximum") or 0) for item in reports if item.get("available")),
                    }
        behavior_cache[context_exam.id] = totals
        return totals

    def calculate_exam(context_exam, context_results):
        context_result_by_slot = {}
        for result in context_results or []:
            if result.student_id in students_by_id:
                context_result_by_slot[(result.student_id, result.subject_id)] = result

        context_offerings = {}
        applicable_by_student = {}
        for class_key, student_ids in students_by_class.items():
            year_level_id, year_class_id = class_key
            context_offerings[class_key] = class_subjects(
                context_exam,
                year_level_id,
                year_class_id,
                student_ids,
            )
        for student in students:
            placement = placement_cache.get((student.id, exam.academic_year_id)) or {}
            class_key = (placement.get("academic_year_level_id"), placement.get("academic_year_class_id"))
            offerings = dict(context_offerings.get(class_key) or {})
            if selected_subject_legacy_id:
                offerings = {
                    subject_id: subject
                    for subject_id, subject in offerings.items()
                    if subject_id == selected_subject_legacy_id
                }
            applicable_by_student[student.id] = offerings

        # A subject filter represents that exam subject only. Behavior is part
        # of the whole-class PDF total, but must not change a subject-specific
        # percentage or grade when the admin selects one subject.
        behavior = {} if selected_subject_legacy_id else behavior_totals(context_exam)
        rows = []
        subject_stats = {}
        result_percentages = []
        for student in students:
            placement = placement_cache.get((student.id, exam.academic_year_id)) or {}
            offerings = applicable_by_student.get(student.id, {})
            ordinary_score = 0.0
            ordinary_maximum = 0.0
            for subject_id, subject in offerings.items():
                maximum = subject_maximum(subject, context_exam, placement)
                if maximum <= 0:
                    continue
                ordinary_maximum += float(maximum)
                result = context_result_by_slot.get((student.id, subject_id))
                score = float(result.score or 0) if result else 0.0
                ordinary_score += score
                stat = subject_stats.setdefault(
                    subject_id,
                    {
                        "subject": subject,
                        "score": 0.0,
                        "maximum": 0.0,
                        "eligible": 0,
                        "entered": 0,
                        "passed": 0,
                    },
                )
                stat["score"] += score
                stat["maximum"] += float(maximum)
                stat["eligible"] += 1
                if result:
                    stat["entered"] += 1
                    result_pct = round(score / float(maximum) * 100, 2)
                    result_percentages.append(result_pct)
                    result_grade = cached_grade_for(result_pct, context_exam)
                    if result_grade.get("is_pass", False):
                        stat["passed"] += 1
            behavior_total = behavior.get(student.id) or {"score": 0.0, "maximum": 0.0}
            total_score = ordinary_score + behavior_total["score"]
            total_maximum = ordinary_maximum + behavior_total["maximum"]
            percentage = round(total_score / total_maximum * 100, 2) if total_maximum > 0 else 0.0
            overall_grade = cached_grade_for(percentage, context_exam)
            rows.append({
                "student": student,
                "placement": placement,
                "score": total_score,
                "maximum": total_maximum,
                "percentage": percentage,
                "grade": overall_grade,
                "is_fail": not bool(overall_grade.get("is_pass", False)),
            })

        expected = sum(len(subjects) for subjects in applicable_by_student.values())
        actual = sum(stat["entered"] for stat in subject_stats.values())
        return rows, subject_stats, expected, actual, result_percentages

    current_calculation = calculate_exam(exam, results)
    current_rows, subject_stats, expected_results, actual_results, percentages = current_calculation
    grade_counts = defaultdict(int)
    grade_colors = {}
    for row in current_rows:
        if row["maximum"] <= 0:
            continue
        grade = row["grade"].get("grade", "-")
        grade_counts[grade] += 1
        grade_colors.setdefault(grade, row["grade"].get("badge_color", "#94a3b8"))
    configured_grade_order = []
    for bucket in ("exam", "global", "fallback"):
        for item in grade_cache.get(bucket, []):
            label = str((item.get("payload") or {}).get("grade") or "").strip()
            if label and label not in configured_grade_order:
                configured_grade_order.append(label)
    grade_labels = [label for label in configured_grade_order if label in grade_counts]
    grade_labels.extend(sorted(label for label in grade_counts if label not in grade_labels))
    grade_values = [grade_counts[label] for label in grade_labels]
    grade_color_list = [grade_colors.get(label, "#94a3b8") for label in grade_labels]

    subject_items = sorted(
        subject_stats.values(),
        key=lambda item: (
            getattr(item["subject"], "sort_order", 0),
            str(getattr(item["subject"], "name", "") or "").casefold(),
            getattr(item["subject"], "id", 0),
        ),
    )
    subject_labels = [subject_display_name(item["subject"]) for item in subject_items]
    subject_values = [
        round(item["score"] / item["maximum"] * 100, 2) if item["maximum"] else 0
        for item in subject_items
    ]
    subject_pass_count = sum(item["passed"] for item in subject_items)
    subject_entered_count = sum(item["entered"] for item in subject_items)
    subject_total_count = sum(item["eligible"] for item in subject_items)

    total_score = sum(row["score"] for row in current_rows)
    total_maximum = sum(row["maximum"] for row in current_rows)
    overall_average = round(total_score / total_maximum * 100, 2) if total_maximum else 0
    student_rows = [row for row in current_rows if row["maximum"] > 0]
    student_pass_count = sum(1 for row in student_rows if not row["is_fail"])
    student_fail_count = max(len(student_rows) - student_pass_count, 0)
    student_pass_pct = round(student_pass_count / len(student_rows) * 100, 1) if student_rows else 0.0
    student_fail_pct = round(student_fail_count / len(student_rows) * 100, 1) if student_rows else 0.0
    ordered_rows = sorted(student_rows, key=lambda row: (-row["percentage"], row["student"].full_name or ""))

    def performer_payload(row):
        placement = row["placement"] or {}
        student = row["student"]
        return {
            "name": student.full_name,
            "mother_name": student.mother_name,
            "code": student.student_code,
            "average": row["percentage"],
            "grade": row["grade"].get("grade", "-"),
            "class_name": placement.get("class_name") or (student.academic_class.name if student.academic_class else None),
            "section_name": placement.get("section_name") or (student.academic_section.name if student.academic_section else None),
        }

    top_performers = [performer_payload(row) for row in ordered_rows[:top_limit]]
    bottom_performers = [performer_payload(row) for row in sorted(student_rows, key=lambda row: (row["percentage"], row["student"].full_name or ""))[:bottom_limit]]

    grade_drill_rows = []
    for row in student_rows:
        student = row["student"]
        placement = row["placement"] or {}
        grade_info = row["grade"]
        grade_drill_rows.append({
            "student_id": student.student_code or str(student.id),
            "full_name": student.full_name or "",
            "mother_name": student.mother_name or "",
            "class_name": placement.get("class_name") or (
                student.academic_class.name if student.academic_class else ""
            ),
            "academic_year": exam.academic_year.name if exam.academic_year else "",
            "exam_type": exam.name,
            "total": round(row["score"], 2),
            "percentage": row["percentage"],
            "grade": grade_info.get("grade", "-"),
            "grade_point": grade_info.get("grade_point", 0.0),
        })

    # Compare only this page's exact student population.  The old query used
    # every result in the year, which mixed Gelin Hore and Gelin Dambe.
    trend_by_exam = defaultdict(list)
    trend_labels = []
    trend_scores = []
    if include_trend:
        year_exams = (
            Exam.query.filter_by(academic_year_id=exam.academic_year_id, is_active=True)
            .order_by(Exam.sort_order.asc(), Exam.created_at.asc(), Exam.id.asc())
            .all()
        )
        student_ids = set(students_by_id)
        trend_results = (
            Result.query.options(selectinload(Result.subject))
            .filter(
                Result.exam_id.in_([item.id for item in year_exams] or [-1]),
                Result.student_id.in_(student_ids or {-1}),
                Result.is_published.is_(True),
            )
            .all()
            if student_ids and year_exams else []
        )
        for result in trend_results:
            trend_by_exam[result.exam_id].append(result)
        for trend_exam in year_exams:
            if trend_exam.id == exam.id:
                trend_rows, _stats, _expected, trend_actual, _pcts = current_calculation
            else:
                trend_rows, _stats, _expected, trend_actual, _pcts = calculate_exam(
                    trend_exam,
                    trend_by_exam.get(trend_exam.id, []),
                )
            trend_total_score = sum(row["score"] for row in trend_rows)
            trend_total_max = sum(row["maximum"] for row in trend_rows)
            if trend_actual or trend_exam.id == exam.id:
                trend_labels.append(trend_exam.name)
                trend_scores.append(round(trend_total_score / trend_total_max * 100, 2) if trend_total_max else 0)

    return {
        "grade_distribution": {
            "labels": grade_labels,
            "counts": grade_values,
            "colors": grade_color_list,
            "total": sum(grade_values),
        },
        "subject_performance": {"labels": subject_labels, "scores": subject_values},
        "exam_trend": {"labels": trend_labels, "scores": trend_scores},
        "pass_fail_ratio": {
            "pass": subject_pass_count,
            # Match the class PDF: a subject slot is counted against the
            # enrolled roster even when its result is missing. Missing marks
            # therefore remain visible as an unsuccessful subject slot.
            "fail": max(subject_total_count - subject_pass_count, 0),
            "total": subject_total_count,
            "entered": subject_entered_count,
        },
        "completion_rate": {
            "percentage": round(actual_results / expected_results * 100, 1) if expected_results else 0.0,
            "actual": actual_results,
            "expected": expected_results,
        },
        "student_pass_fail": {
            "pass_count": student_pass_count,
            "fail_count": student_fail_count,
            "total_students": len(student_rows),
            "pass_pct": student_pass_pct,
            "fail_pct": student_fail_pct,
        },
        "overall_average": overall_average,
        "top_performers": top_performers,
        "bottom_performers": bottom_performers,
        "total_students": total_students_count,
        "highest_score": round(max((row["percentage"] for row in student_rows), default=0), 2),
        "lowest_score": round(min((row["percentage"] for row in student_rows), default=0), 2),
        "grade_drill_rows": grade_drill_rows,
    }


@advanced_results_bp.route("/grade-management")
def grade_management():
    """Grade Management page scoped per exam"""
    year_id = int_or_none(request.args.get("year_id"))
    exam_id = int_or_none(request.args.get("exam_id"))
    level_id = int_or_none(request.args.get("level_id"))
    
    # Get selected year and exam
    selected_year = db.session.get(AcademicYear, year_id) if year_id else AcademicYear.query.filter_by(is_current=True).first()
    selected_exam = db.session.get(Exam, exam_id) if exam_id else None
    if selected_exam and selected_year and selected_exam.academic_year_id != selected_year.id:
        selected_exam = None
    ssn_linked_exam = (
        SsnCoreIntegration.query.filter_by(core_exam_id=selected_exam.id).first()
        if selected_exam else None
    )
    
    # Get all years, exams, and levels for selectors
    years = AcademicYear.query.order_by(AcademicYear.name.desc()).all()
    exams = Exam.query.filter_by(academic_year_id=selected_year.id).order_by(Exam.id.desc()).all() if selected_year else []
    year_level_scopes = year_levels(selected_year.id) if selected_year else []
    valid_level_ids = {scope.legacy_level_id for scope in year_level_scopes if scope.legacy_level_id}
    if level_id not in valid_level_ids:
        level_id = None
    levels = year_level_options(selected_year.id) if selected_year else []
    selected_year_level = next(
        (scope for scope in year_level_scopes if scope.legacy_level_id == level_id),
        None,
    )
    marking_configuration = get_exam_marking_configuration(
        selected_exam,
        academic_year_level_id=selected_year_level.id if selected_year_level else None,
    )
    marking_subjects = (
        subjects_for_scope(selected_exam, level_id=level_id)
        if selected_exam and selected_year_level else []
    )
    
    # Get grade scales for the selected exam (or global if no exam selected)
    if selected_exam:
        grade_scales = GradeScale.query.filter_by(exam_id=exam_id).order_by(GradeScale.sort_order.asc(), GradeScale.min_score.desc()).all()
        using_global = len(grade_scales) == 0
        if using_global:
            grade_scales = GradeScale.query.filter_by(exam_id=None).order_by(GradeScale.sort_order.asc(), GradeScale.min_score.desc()).all()
    else:
        grade_scales = GradeScale.query.filter_by(exam_id=None).order_by(GradeScale.sort_order.asc(), GradeScale.min_score.desc()).all()
        using_global = True

    marking_full_marks = (
        marking_configuration.default_full_marks
        if marking_configuration else None
    )
    grade_input_bounds = {
        grade.id: grade_scale_input_bounds(
            grade,
            grade_scales,
            marking_full_marks,
        )
        for grade in grade_scales
    }
    
    # Get all exams with their configuration status
    all_exams = Exam.query.order_by(Exam.id.desc()).all()
    custom_grade_exam_ids = {
        row[0]
        for row in (
            db.session.query(GradeScale.exam_id)
            .filter(GradeScale.exam_id.isnot(None))
            .distinct()
            .all()
        )
    }
    exam_status = []
    for exam in all_exams:
        exam_status.append({
            "exam": exam,
            "configured": exam.id in custom_grade_exam_ids,
        })
    
    # Calculate total points for selected exam
    total_points = 0
    if selected_exam and selected_year_level:
        total_points = sum(
            float(value)
            for value in resolved_subject_maxima(
                marking_subjects,
                exam=selected_exam,
                academic_year_level_id=selected_year_level.id,
            ).values()
        )

    report_tiers = get_report_tier_configs(
        year_id=selected_year.id if selected_year else None,
        exam_id=selected_exam.id if selected_exam else None,
        level_id=level_id,
    )
    
    decimal_precision = academic_decimal_precision(get_settings())
    decimal_step = {0: "1", 1: "0.1", 2: "0.01", 3: "0.001"}[decimal_precision]
    return render_template(
        "admin/grade_management.html",
        years=years,
        exams=exams,
        levels=levels,
        selected_year=selected_year,
        selected_exam=selected_exam,
        selected_level_id=level_id,
        selected_year_level=selected_year_level,
        selected_year_level_id=selected_year_level.id if selected_year_level else None,
        marking_configuration=marking_configuration,
        marking_subjects=marking_subjects,
        marking_max_score=marking_configuration.default_full_marks if marking_configuration else None,
        grade_scales=grade_scales,
        grade_input_bounds=grade_input_bounds,
        marking_full_marks=marking_full_marks,
        using_global=using_global,
        exam_status=exam_status,
        total_points=total_points,
        decimal_precision=decimal_precision,
        decimal_step=decimal_step,
        weak_tier_config=report_tiers["weak"],
        fail_tier_config=report_tiers["fail"],
        ssn_linked_exam=ssn_linked_exam,
        settings=get_settings(),
    )


@advanced_results_bp.route("/grade-management/save-marking-config", methods=["POST"])
def save_marking_configuration():
    """Save one positive default mark for an exact year-level-exam context."""
    year_id = int_or_none(request.form.get("year_id"))
    exam_id = int_or_none(request.form.get("exam_id"))
    level_id = int_or_none(request.form.get("level_id"))
    raw_full_marks = (request.form.get("default_full_marks") or "").strip()
    redirect_args = {"year_id": year_id, "exam_id": exam_id, "level_id": level_id}

    try:
        year = db.session.get(AcademicYear, year_id)
        exam = db.session.get(Exam, exam_id)
        year_level, _year_class = _year_scope_ids_from_legacy(year_id, level_id)
        if not year or not exam or exam.academic_year_id != year.id or not year_level:
            raise ValueError("Academic Year, Academic Level, and Exam Type must belong to the same context.")
        if not raw_full_marks:
            raise ValueError("Default Full Marks is required.")
        try:
            full_marks = Decimal(raw_full_marks)
        except Exception as exc:
            raise ValueError("Default Full Marks must be numeric.") from exc
        if not full_marks.is_finite() or full_marks <= 0:
            raise ValueError("Default Full Marks must be greater than zero.")

        configuration = ExamMarkingConfiguration.query.filter_by(
            academic_year_id=year.id,
            academic_year_level_id=year_level.id,
            exam_id=exam.id,
        ).first()
        if configuration:
            configuration.default_full_marks = full_marks
        else:
            db.session.add(ExamMarkingConfiguration(
                academic_year_id=year.id,
                academic_year_level_id=year_level.id,
                exam_id=exam.id,
                default_full_marks=full_marks,
            ))
        audit("Exam Marking Configuration", f"Saved full marks {full_marks} for year {year.id}, level {year_level.id}, exam {exam.id}")
        db.session.commit()
        flash("Exam marking configuration saved successfully.", "success")
    except Exception as exc:
        db.session.rollback()
        flash(str(exc), "danger")

    return redirect(url_for("admin_advanced_results.grade_management", **redirect_args))


@advanced_results_bp.route("/grade-management/save-report-tiers", methods=["POST"])
def save_report_tiers():
    """Save Weak and Fail Tier configurations for Whole-Class Report."""
    year_id = int_or_none(request.form.get("year_id"))
    exam_id = int_or_none(request.form.get("exam_id"))
    level_id = int_or_none(request.form.get("level_id"))

    weak_min = request.form.get("weak_min", "50.0")
    weak_max = request.form.get("weak_max", "59.99")
    weak_bg = request.form.get("weak_bg_hex") or request.form.get("weak_bg_color") or "#F5A400"
    weak_text = request.form.get("weak_text_hex") or request.form.get("weak_text_color") or "#ffffff"

    fail_min = request.form.get("fail_min", "0.0")
    fail_max = request.form.get("fail_max", "49.99")
    fail_bg = request.form.get("fail_bg_hex") or request.form.get("fail_bg_color") or "#DC2626"
    fail_text = request.form.get("fail_text_hex") or request.form.get("fail_text_color") or "#ffffff"
    tier_basis = (request.form.get("tier_basis") or "percentage").strip().lower()

    try:
        min_w = float(weak_min)
        max_w = float(weak_max)
        min_f = float(fail_min)
        max_f = float(fail_max)
        if min_w > max_w or min_f > max_f:
            flash("Minimum percentage cannot be greater than maximum percentage.", "danger")
            return redirect(url_for("admin_advanced_results.grade_management", year_id=year_id, exam_id=exam_id, level_id=level_id))

        save_report_tier_configs(
            year_id, exam_id, level_id,
            weak_min, weak_max, weak_bg, weak_text,
            fail_min, fail_max, fail_bg, fail_text, tier_basis
        )
        flash("Whole-Class Report Tier configurations (Weak & Fail) saved successfully.", "success")
    except Exception as exc:
        flash(f"Could not save Whole-Class Report tier settings: {exc}", "danger")

    return redirect(url_for("admin_advanced_results.grade_management", year_id=year_id, exam_id=exam_id, level_id=level_id))


@advanced_results_bp.route("/grade-management/generate-scale", methods=["POST", "GET"])
def generate_scale():
    """Generate Scale: automatically set all grade items to active together and save."""
    year_id = int_or_none(request.form.get("year_id") or request.args.get("year_id"))
    exam_id = int_or_none(request.form.get("exam_id") or request.args.get("exam_id"))
    level_id = int_or_none(request.form.get("level_id") or request.args.get("level_id"))

    try:
        if exam_id:
            existing = GradeScale.query.filter_by(exam_id=exam_id).all()
            if not existing:
                global_scales = GradeScale.query.filter_by(exam_id=None).order_by(GradeScale.sort_order.asc(), GradeScale.min_score.desc()).all()
                for source in global_scales:
                    clone = GradeScale(
                        exam_id=exam_id,
                        grade=source.grade,
                        min_score=source.min_score,
                        max_score=source.max_score,
                        comment=source.comment,
                        grade_point=source.grade_point,
                        is_pass=source.is_pass,
                        badge_color=source.badge_color,
                        text_color=source.text_color,
                        background_color=source.background_color,
                        border_color=source.border_color,
                        comment_color=source.comment_color or source.badge_color,
                        sort_order=source.sort_order,
                        is_active=True
                    )
                    db.session.add(clone)
            else:
                for scale in existing:
                    scale.is_active = True
        else:
            global_scales = GradeScale.query.filter_by(exam_id=None).all()
            for scale in global_scales:
                scale.is_active = True

        db.session.commit()
        flash("Generated and activated all grade scales successfully.", "success")
    except Exception as exc:
        db.session.rollback()
        flash(f"Could not generate scale: {exc}", "danger")

    return redirect(url_for("admin_advanced_results.grade_management", year_id=year_id, exam_id=exam_id, level_id=level_id))




@advanced_results_bp.route("/grade-management/save", methods=["POST"])
def save_grade_scales():
    """Save grade scales for an exam"""
    exam_id = int_or_none(request.form.get("exam_id"))
    level_id = int_or_none(request.form.get("level_id"))
    selected_exam = db.session.get(Exam, exam_id) if exam_id else None
    marking_configuration = get_exam_marking_configuration(
        selected_exam,
        academic_level_id=level_id,
    )
    marking_full_marks = (
        Decimal(str(marking_configuration.default_full_marks))
        if marking_configuration else None
    )
    try:
        decimal_precision = int(request.form.get("academic_decimal_precision", "2"))
    except (TypeError, ValueError):
        decimal_precision = 2
    if decimal_precision not in (0, 1, 2, 3):
        flash("Decimal precision must be between 0 and 3 places.", "danger")
        return redirect(url_for("admin_advanced_results.grade_management", year_id=request.form.get("year_id"), exam_id=exam_id, level_id=level_id) if exam_id else url_for("admin_advanced_results.grade_management"))
    posted_grade_ids = []
    for key in request.form:
        if key.startswith("grade_"):
            grade_id = int_or_none(key.split("_", 1)[1])
            if grade_id:
                posted_grade_ids.append(grade_id)

    existing_custom = GradeScale.query.filter_by(exam_id=exam_id).count() if exam_id else 0
    clone_global_for_exam = bool(exam_id and posted_grade_ids and existing_custom == 0)

    try:
        precision_setting = db.session.get(Setting, "academic_decimal_precision") or Setting(key="academic_decimal_precision")
        precision_setting.value = str(decimal_precision)
        db.session.add(precision_setting)
        target_rows = []
        if clone_global_for_exam:
            source_rows = GradeScale.query.filter(GradeScale.id.in_(posted_grade_ids)).order_by(GradeScale.sort_order.asc(), GradeScale.min_score.desc()).all()
            for source in source_rows:
                clone = GradeScale(exam_id=exam_id)
                db.session.add(clone)
                target_rows.append((clone, source.id))
        else:
            query_exam_id = exam_id if exam_id else None
            target_rows = [(grade, grade.id) for grade in GradeScale.query.filter_by(exam_id=query_exam_id).all()]

        for grade, form_id in target_rows:
            grade_value = request.form.get(f"grade_{form_id}", grade.grade).strip() or grade.grade
            min_score = _decimal_form_value(f"min_{form_id}", grade.min_score)
            max_score = _decimal_form_value(f"max_{form_id}", grade.max_score)
            grade_point = _decimal_form_value(f"point_{form_id}", grade.grade_point)
            if min_score > max_score:
                flash(f"Grade {grade_value}: minimum score cannot be greater than maximum score.", "danger")
                return redirect(url_for("admin_advanced_results.grade_management", year_id=selected_exam.academic_year_id if selected_exam else request.form.get("year_id"), exam_id=exam_id, level_id=level_id) if exam_id else url_for("admin_advanced_results.grade_management"))
            if marking_full_marks and (min_score < 0 or max_score > marking_full_marks):
                flash(f"Grade {grade_value}: scores must be between 0 and {marking_full_marks}.", "danger")
                return redirect(url_for("admin_advanced_results.grade_management", year_id=selected_exam.academic_year_id if selected_exam else request.form.get("year_id"), exam_id=exam_id, level_id=level_id) if exam_id else url_for("admin_advanced_results.grade_management"))
            grade.grade = grade_value
            grade.min_score = min_score
            grade.max_score = max_score
            grade.grade_point = grade_point
            grade.comment = request.form.get(f"comment_{form_id}", grade.comment).strip() or grade.comment
            grade.is_pass = request.form.get(f"status_{form_id}", "fail") == "pass"
            grade.badge_color = request.form.get(f"badge_color_{form_id}", grade.badge_color)
            grade.text_color = request.form.get(f"text_color_{form_id}", grade.text_color)
            grade.background_color = request.form.get(f"background_color_{form_id}", grade.background_color)
            grade.border_color = request.form.get(f"border_color_{form_id}", grade.border_color)
            grade.comment_color = request.form.get(
                f"comment_color_{form_id}",
                grade.comment_color or grade.badge_color,
            )
            grade.sort_order = int_or_none(request.form.get(f"sort_order_{form_id}")) or grade.sort_order or 0
            grade.is_active = request.form.get(f"active_{form_id}") == "on"

        # Create new grade scale if provided
        new_grade = request.form.get("new_grade", "").strip()
        if new_grade and exam_id:
            min_score = _decimal_form_value("new_min", 0)
            max_score = _decimal_form_value("new_max", 0)
            if min_score > max_score:
                flash("New grade minimum score cannot be greater than maximum score.", "danger")
                return redirect(url_for("admin_advanced_results.grade_management", year_id=selected_exam.academic_year_id if selected_exam else None, exam_id=exam_id, level_id=level_id))
            if marking_full_marks and (min_score < 0 or max_score > marking_full_marks):
                flash(f"New grade scores must be between 0 and {marking_full_marks}.", "danger")
                return redirect(url_for("admin_advanced_results.grade_management", year_id=selected_exam.academic_year_id if selected_exam else None, exam_id=exam_id, level_id=level_id))
            db.session.add(GradeScale(
                grade=new_grade,
                exam_id=exam_id,
                min_score=min_score,
                max_score=max_score,
                grade_point=_decimal_form_value("new_point", 0),
                comment=request.form.get("new_comment", "").strip() or "Custom grade",
                is_pass=request.form.get("new_status", "pass") == "pass",
                badge_color=request.form.get("new_badge_color") or "#2563eb",
                text_color=request.form.get("new_text_color") or "#ffffff",
                background_color=request.form.get("new_background_color") or "#eff6ff",
                border_color=request.form.get("new_border_color") or "#3b82f6",
                comment_color=request.form.get("new_comment_color") or "#1d4ed8",
                sort_order=len(target_rows) + 1,
                is_active=True,
            ))

        audit("Grade Management", f"Saved grade scales for exam {exam_id if exam_id else 'global'}")
        db.session.commit()
        flash("Grade scales saved successfully.", "success")
    except Exception as exc:
        db.session.rollback()
        flash(f"Could not save grade scales: {exc}", "danger")

    year_id = selected_exam.academic_year_id if selected_exam else request.form.get("year_id")
    if exam_id:
        return redirect(url_for("admin_advanced_results.grade_management", year_id=year_id, exam_id=exam_id, level_id=level_id))
    return redirect(url_for("admin_advanced_results.grade_management", year_id=year_id))


def _decimal_form_value(field_name, default=0):
    value = request.form.get(field_name)
    if value in (None, ""):
        return Decimal(str(default or 0))
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal(str(default or 0))


@advanced_results_bp.route("/settings")
def results_settings():
    """Settings page with label and language customization"""
    settings = get_settings()
    try:
        excluded_tunnel_teacher_ids = {
            int(value)
            for value in json.loads(settings.get("top10_tunnel_teacher_excluded_ids", "[]") or "[]")
        }
    except (TypeError, ValueError, json.JSONDecodeError):
        excluded_tunnel_teacher_ids = set()
    
    # Load translations once. The previous key/language loop issued one query
    # for every cell in the matrix, which made this already large settings page
    # noticeably slow on every filter change and refresh.
    translations = LabelTranslation.query.order_by(
        LabelTranslation.label_key,
        LabelTranslation.language_code,
    ).all()
    label_keys = sorted({translation.label_key for translation in translations})
    language_codes = sorted({translation.language_code for translation in translations})
    translation_map = {
        (translation.label_key, translation.language_code): translation
        for translation in translations
    }
    label_matrix = {
        key: {
            lang: {
                'text_value': (
                    translation_map[(key, lang)].text_value
                    if (key, lang) in translation_map else ''
                ),
                'context': (
                    translation_map[(key, lang)].context
                    if (key, lang) in translation_map else ''
                ),
                'id': (
                    translation_map[(key, lang)].id
                    if (key, lang) in translation_map else None
                ),
            }
            for lang in language_codes
        }
        for key in label_keys
    }
    
    access_year_id = request.args.get("access_year_id", type=int)
    access_level_id = request.args.get("access_level_id", type=int)
    access_class_id = request.args.get("access_class_id", type=int)
    access_shift = (request.args.get("access_shift") or "").strip() or None
    access_years = AcademicYear.query.order_by(AcademicYear.is_current.desc(), AcademicYear.name.desc()).all()
    visibility_exams = (
        Exam.query
        .filter(Exam.is_active.is_(True))
        .order_by(Exam.academic_year_id.desc(), Exam.sort_order, Exam.name, Exam.id)
        .all()
    )
    visibility_rules = (
        StudentResultsVisibilityRule.query
        .options(
            joinedload(StudentResultsVisibilityRule.exam),
            joinedload(StudentResultsVisibilityRule.academic_year),
            joinedload(StudentResultsVisibilityRule.academic_year_level),
            joinedload(StudentResultsVisibilityRule.academic_year_class),
        )
        .filter(StudentResultsVisibilityRule.is_active.is_(True))
        .order_by(StudentResultsVisibilityRule.updated_at.desc(), StudentResultsVisibilityRule.id.desc())
        .limit(100)
        .all()
    )
    visibility_levels = (
        AcademicYearLevel.query
        .filter(AcademicYearLevel.is_active.is_(True))
        .order_by(AcademicYearLevel.academic_year_id.desc(), AcademicYearLevel.sort_order, AcademicYearLevel.name)
        .all()
    )
    visibility_classes = (
        AcademicYearClass.query
        .options(joinedload(AcademicYearClass.academic_year_level))
        .filter(AcademicYearClass.is_active.is_(True))
        .order_by(AcademicYearClass.academic_year_level_id, AcademicYearClass.sort_order, AcademicYearClass.name)
        .all()
    )
    visibility_scope_options = {}
    for exam in visibility_exams:
        year_levels_for_exam = [
            level for level in visibility_levels
            if level.academic_year_id == exam.academic_year_id
        ]
        year_classes_for_exam = [
            year_class for year_class in visibility_classes
            if year_class.academic_year_level
            and year_class.academic_year_level.academic_year_id == exam.academic_year_id
        ]
        if exam.academic_level_id:
            year_levels_for_exam = [
                level for level in year_levels_for_exam
                if level.legacy_level_id == exam.academic_level_id
            ]
            level_ids_for_exam = {level.id for level in year_levels_for_exam}
            year_classes_for_exam = [
                year_class for year_class in year_classes_for_exam
                if year_class.academic_year_level_id in level_ids_for_exam
            ]
        if exam.academic_class_id:
            year_classes_for_exam = [
                year_class for year_class in year_classes_for_exam
                if year_class.legacy_class_id == exam.academic_class_id
            ]
            level_ids_for_exam = {
                year_class.academic_year_level_id
                for year_class in year_classes_for_exam
            }
            year_levels_for_exam = [
                level for level in year_levels_for_exam
                if level.id in level_ids_for_exam
            ]
        visibility_scope_options[str(exam.id)] = {
            "scoped": bool(exam.academic_level_id or exam.academic_class_id),
            "level_ids": [level.id for level in year_levels_for_exam],
            "class_ids": [year_class.id for year_class in year_classes_for_exam],
        }
    access_levels = (
        AcademicYearLevel.query.filter_by(academic_year_id=access_year_id, is_active=True)
        .order_by(AcademicYearLevel.sort_order, AcademicYearLevel.name, AcademicYearLevel.id).all()
        if access_year_id else []
    )
    if not access_year_id:
        access_level_id = None
        access_class_id = None
    elif access_level_id not in {level.id for level in access_levels}:
        access_level_id = None
    access_classes = []
    if access_year_id:
        class_query = (
            AcademicYearClass.query
            .options(joinedload(AcademicYearClass.academic_year_level))
            .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
            .filter(
                AcademicYearLevel.academic_year_id == access_year_id,
                AcademicYearClass.is_active.is_(True),
            )
        )
        if access_level_id:
            class_query = class_query.filter(AcademicYearClass.academic_year_level_id == access_level_id)
        access_classes = class_query.order_by(
            AcademicYearLevel.sort_order,
            AcademicYearLevel.name,
            AcademicYearLevel.id,
            AcademicYearClass.sort_order,
            AcademicYearClass.name,
            AcademicYearClass.id,
        ).all()
    if access_class_id and access_class_id not in {item.id for item in access_classes}:
        access_class_id = None
    access_roster = []
    if access_year_id:
        roster_query = (
            StudentEnrollment.query
            .options(
                joinedload(StudentEnrollment.student),
                joinedload(StudentEnrollment.academic_year_level),
                joinedload(StudentEnrollment.academic_year_class).joinedload(
                    AcademicYearClass.academic_year_level
                ),
            )
            .join(Student, Student.id == StudentEnrollment.student_id)
            .join(AcademicYearClass, AcademicYearClass.id == StudentEnrollment.academic_year_class_id)
            .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
            .filter(
                StudentEnrollment.academic_year_id == access_year_id,
                StudentEnrollment.status.in_(("active", "completed")),
                Student.is_active.is_(True),
            )
        )
        if access_level_id:
            roster_query = roster_query.filter(StudentEnrollment.academic_year_level_id == access_level_id)
        if access_class_id:
            roster_query = roster_query.filter(StudentEnrollment.academic_year_class_id == access_class_id)
        if access_shift:
            roster_query = roster_query.filter(AcademicYearClass.school_shift == access_shift)
        enrollments = roster_query.order_by(
            AcademicYearLevel.sort_order,
            AcademicYearLevel.name,
            AcademicYearClass.sort_order,
            AcademicYearClass.name,
            Student.full_name,
            Student.id,
        ).limit(500).all()
        student_ids = [enrollment.student_id for enrollment in enrollments]
        records = {
            record.student_id: record
            for record in StudentPortalAccessCode.query.filter(StudentPortalAccessCode.student_id.in_(student_ids)).all()
        } if student_ids else {}
        for enrollment in enrollments:
            record = records.get(enrollment.student_id)
            access_roster.append({
                "enrollment": enrollment,
                "student": enrollment.student,
                "record": record,
                "photo_url": stored_asset_url(enrollment.student.photo_path),
                "status_label": code_status_label(record),
                "shift_label": shift_label(enrollment.academic_year_class.school_shift if enrollment.academic_year_class else None),
            })
    access_policies = (
        StudentPortalAccessPolicy.query
        .options(
            joinedload(StudentPortalAccessPolicy.academic_year),
            joinedload(StudentPortalAccessPolicy.academic_year_level),
            joinedload(StudentPortalAccessPolicy.academic_year_class),
        )
        .order_by(StudentPortalAccessPolicy.academic_year_id.desc(), StudentPortalAccessPolicy.id.desc())
        .limit(100).all()
    )

    return render_template(
        "admin/results_settings.html",
        label_keys=label_keys,
        language_codes=language_codes,
        label_matrix=label_matrix,
        settings=settings,
        tunnel_teachers=Teacher.query.filter(
            Teacher.is_active.is_(True), Teacher.employment_status == "Active"
        ).order_by(Teacher.full_name, Teacher.id).all(),
        excluded_tunnel_teacher_ids=excluded_tunnel_teacher_ids,
        can_manage_tunnel_teacher_settings=can("settings") or can("system_settings"),
        can_manage_student_results_visibility=can("system_settings"),
        student_results_shift_states=result_portal_shift_states(settings),
        student_results_announcement_input=announcement_datetime_local_input(
            settings.get("student_results_announcement_at_eat")
        ),
        access_years=access_years,
        access_levels=access_levels,
        access_classes=access_classes,
        access_roster=access_roster,
        access_policies=access_policies,
        access_year_id=access_year_id,
        access_level_id=access_level_id,
        access_class_id=access_class_id,
        access_shift=access_shift,
        visibility_rules=visibility_rules,
        visibility_years=access_years,
        visibility_exams=visibility_exams,
        visibility_levels=visibility_levels,
        visibility_classes=visibility_classes,
        visibility_scope_options=visibility_scope_options,
    )


def _student_results_visibility_scope_from_form():
    """Validate the year-aware scope used by a result visibility rule."""
    year_id = request.form.get("visibility_year_id", type=int)
    exam_id = request.form.get("visibility_exam_id", type=int)
    level_id = request.form.get("visibility_level_id", type=int)
    class_id = request.form.get("visibility_class_id", type=int)
    shift = (request.form.get("visibility_shift") or "").strip().lower() or None
    year = db.session.get(AcademicYear, year_id) if year_id else None
    exam = db.session.get(Exam, exam_id) if exam_id else None
    level = db.session.get(AcademicYearLevel, level_id) if level_id else None
    year_class = db.session.get(AcademicYearClass, class_id) if class_id else None
    if not year:
        raise ValueError("Sannad-dugsiyeedka dooro.")
    if not exam:
        raise ValueError("Nooca imtixaanka dooro.")
    if not exam.is_active:
        raise ValueError("Imtixaanka la doortay ma firfircoona.")
    if exam.academic_year_id != year.id:
        raise ValueError("Imtixaanku kuma jiro sannadka la doortay.")
    if level:
        if level.academic_year_id != year.id:
            raise ValueError("Heerku kuma jiro sannadka la doortay.")
    if year_class:
        level = level or year_class.academic_year_level
        if not level or (year and level.academic_year_id != year.id):
            raise ValueError("Fasalku kuma jiro sannadka la doortay.")
        if year and year_class.academic_year_level_id != level.id:
            raise ValueError("Fasalku kuma jiro heerka la doortay.")
        year_id = year_id or level.academic_year_id
    if level and not year:
        raise ValueError("Heer doorashadiisu waxay u baahan tahay sannad-dugsiyeed.")
    if class_id and not year_class:
        raise ValueError("Fasalka lama helin.")
    if shift not in {None, "morning", "afternoon"}:
        raise ValueError("Gelin sax ah dooro.")
    return year, exam, level, year_class, shift


@advanced_results_bp.route("/settings/student-results-visibility-rule", methods=["POST"])
def save_student_results_visibility_rule():
    try:
        year, exam, level, year_class, shift = _student_results_visibility_scope_from_form()
        visibility_state = (request.form.get("visibility_state") or "").strip().lower()
        if visibility_state not in {"on", "off"}:
            raise ValueError("Xaaladda xeerka dooro: Fur ama Xir.")
        is_open = visibility_state == "on"
        query = StudentResultsVisibilityRule.query.filter_by(
            exam_id=exam.id,
            academic_year_id=year.id if year else None,
            academic_year_level_id=level.id if level else None,
            academic_year_class_id=year_class.id if year_class else None,
            school_shift=shift,
            is_active=True,
        )
        rule = query.first()
        if not rule:
            rule = StudentResultsVisibilityRule(
                exam_id=exam.id,
                academic_year_id=year.id if year else None,
                academic_year_level_id=level.id if level else None,
                academic_year_class_id=year_class.id if year_class else None,
                school_shift=shift,
                created_by_id=current_user.id,
            )
        rule.is_open = is_open
        rule.is_active = True
        rule.updated_by_id = current_user.id
        db.session.add(rule)
        audit(
            "Student Results Portal Visibility",
            f"Scoped result visibility updated: exam={exam.id}, year={year.id if year else 'all'}, "
            f"level={level.id if level else 'all'}, class={year_class.id if year_class else 'all'}, "
            f"shift={shift or 'all'}, state={'on' if is_open else 'off'}.",
        )
        db.session.commit()
        flash("Xeerka aragtida natiijooyinka waa la kaydiyey.", "success")
    except Exception as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("admin_advanced_results.results_settings"))


@advanced_results_bp.route("/settings/student-results-visibility-rule/<int:rule_id>/delete", methods=["POST"])
def delete_student_results_visibility_rule(rule_id):
    rule = db.session.get(StudentResultsVisibilityRule, rule_id)
    if not rule:
        flash("Xeerka aragtida lama helin.", "warning")
        return redirect(url_for("admin_advanced_results.results_settings"))
    try:
        rule.is_active = False
        rule.updated_by_id = current_user.id
        db.session.add(rule)
        audit("Student Results Portal Visibility", f"Scoped result visibility rule {rule_id} disabled.")
        db.session.commit()
        flash("Xeerka aragtida waa la damiyey.", "success")
    except Exception as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("admin_advanced_results.results_settings"))


@advanced_results_bp.route("/settings/student-portal-access/print")
def print_student_portal_access_codes():
    """Render the student access-code print view, including the 40-sticker layout."""
    access_year_id = request.args.get("access_year_id", type=int)
    access_level_id = request.args.get("access_level_id", type=int)
    access_class_id = request.args.get("access_class_id", type=int)
    access_shift = (request.args.get("access_shift") or "").strip() or None

    if not access_year_id:
        flash("Marka hore xulo sannad-dugsiyeedka si liiska loo daabaco.", "warning")
        return redirect(url_for("admin_advanced_results.results_settings"))

    selected_year = db.session.get(AcademicYear, access_year_id)
    if not selected_year:
        abort(404)

    selected_level = db.session.get(AcademicYearLevel, access_level_id) if access_level_id else None
    selected_class = db.session.get(AcademicYearClass, access_class_id) if access_class_id else None
    if selected_level and selected_level.academic_year_id != selected_year.id:
        abort(400, description="Heerka la doortay sannadkan kuma jiro.")
    if selected_class:
        if not selected_class.academic_year_level or selected_class.academic_year_level.academic_year_id != selected_year.id:
            abort(400, description="Fasalka la doortay sannadkan kuma jiro.")
        if selected_level and selected_class.academic_year_level_id != selected_level.id:
            abort(400, description="Fasalka la doortay heerkaas kuma jiro.")
    if access_shift not in {None, "morning", "afternoon"}:
        abort(400, description="Gelinka la doortay sax ma aha.")

    roster_query = (
        StudentEnrollment.query
        .options(
            joinedload(StudentEnrollment.student),
            joinedload(StudentEnrollment.academic_year_level),
            joinedload(StudentEnrollment.academic_year_class).joinedload(
                AcademicYearClass.academic_year_level
            ),
        )
        .join(Student, Student.id == StudentEnrollment.student_id)
        .join(AcademicYearClass, AcademicYearClass.id == StudentEnrollment.academic_year_class_id)
        .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
        .filter(
            StudentEnrollment.academic_year_id == selected_year.id,
            StudentEnrollment.status.in_(("active", "completed")),
            Student.is_active.is_(True),
        )
    )
    if selected_level:
        roster_query = roster_query.filter(StudentEnrollment.academic_year_level_id == selected_level.id)
    if selected_class:
        roster_query = roster_query.filter(StudentEnrollment.academic_year_class_id == selected_class.id)
    if access_shift:
        roster_query = roster_query.filter(AcademicYearClass.school_shift == access_shift)

    enrollments = roster_query.order_by(
        AcademicYearLevel.sort_order,
        AcademicYearLevel.name,
        AcademicYearClass.sort_order,
        AcademicYearClass.name,
        Student.full_name,
        Student.student_code,
        Student.id,
    ).all()
    student_ids = [enrollment.student_id for enrollment in enrollments]
    records = {
        record.student_id: record
        for record in StudentPortalAccessCode.query.filter(
            StudentPortalAccessCode.student_id.in_(student_ids)
        ).all()
    } if student_ids else {}

    rows = []
    for enrollment in enrollments:
        student = enrollment.student
        record = records.get(student.id)
        year_class = enrollment.academic_year_class
        rows.append({
            "photo_url": stored_asset_url(student.photo_path),
            "student_code": student.student_code or "—",
            "full_name": student.full_name or "—",
            "mother_name": student.mother_name or "—",
            "level_name": enrollment.academic_year_level.name if enrollment.academic_year_level else "—",
            "class_name": year_class.name if year_class else "—",
            "shift_label": shift_label(year_class.school_shift if year_class else None),
            "access_code": record.code_value if record else "—",
        })

    settings = get_settings()
    school_name = (
        settings.get("school_name_so")
        or settings.get("school_name")
        or settings.get("dashboard_title")
        or "DUGSIYADA CAALAMIGA AH EE TAYSIIR"
    )
    school_logo_url = stored_asset_url(settings.get("logo_path"))
    scope_label = "Dhammaan ardayda"
    if selected_class:
        scope_label = selected_class.name
    elif selected_level:
        scope_label = selected_level.name
    if access_shift:
        scope_label += f" · {shift_label(access_shift)}"

    sticker_mode = request.args.get("format") == "stickers"
    page_size = 40 if sticker_mode else 20
    pages = [
        {
            "rows": rows[index:index + page_size],
            "start_index": index,
        }
        for index in range(0, len(rows), page_size)
    ] or [{"rows": [], "start_index": 0}]
    template_name = (
        "admin/student_portal_access_stickers_print.html"
        if sticker_mode
        else "admin/student_portal_access_print.html"
    )
    return render_template(
        template_name,
        pages=pages,
        total_pages=len(pages),
        school_name=school_name,
        school_logo_url=school_logo_url,
        academic_year=selected_year,
        scope_label=scope_label,
        level_label=selected_level.name if selected_level else "Dhammaan heerarka",
        class_label=selected_class.name if selected_class else "Dhammaan fasallada",
        shift_label=shift_label(access_shift) if access_shift else "Dhammaan gelinnada",
        generated_date=datetime.now().strftime("%d/%m/%Y"),
        student_count=len(rows),
        selected_year_id=selected_year.id,
        selected_level_id=selected_level.id if selected_level else None,
        selected_class_id=selected_class.id if selected_class else None,
        selected_shift=access_shift,
    )


def _student_access_settings_redirect():
    values = {}
    for field in ("access_year_id", "access_level_id", "access_class_id", "access_shift"):
        value = request.form.get(field)
        if value:
            values[field] = value
    # Row-level save/approve buttons submit the student ID but the surrounding
    # table deliberately has no nested form. Recover its current scope so the
    # administrator returns to the same roster after the action.
    if "access_year_id" not in values:
        raw_student_id = request.form.get("student_id") or (request.form.getlist("student_ids") or [None])[0]
        if raw_student_id and str(raw_student_id).isdigit():
            enrollment = (
                StudentEnrollment.query
                .filter_by(student_id=int(raw_student_id))
                .filter(StudentEnrollment.status.in_(("active", "completed")))
                .order_by(StudentEnrollment.id.desc())
                .first()
            )
            if enrollment:
                values.update({
                    "access_year_id": enrollment.academic_year_id,
                    "access_level_id": enrollment.academic_year_level_id,
                    "access_class_id": enrollment.academic_year_class_id,
                })
                if enrollment.academic_year_class and enrollment.academic_year_class.school_shift:
                    values["access_shift"] = enrollment.academic_year_class.school_shift
    return redirect(url_for("admin_advanced_results.results_settings", **values))


def _student_access_scope_from_form():
    year_id = request.form.get("access_year_id", type=int)
    level_id = request.form.get("access_level_id", type=int)
    class_id = request.form.get("access_class_id", type=int)
    shift = (request.form.get("access_shift") or "").strip() or None
    year = db.session.get(AcademicYear, year_id) if year_id else None
    level = db.session.get(AcademicYearLevel, level_id) if level_id else None
    year_class = db.session.get(AcademicYearClass, class_id) if class_id else None
    if not year:
        raise ValueError("Xulo sannad-dugsiyeedka.")
    if level and level.academic_year_id != year.id:
        raise ValueError("Heerka la doortay sannadkan kuma jiro.")
    if year_class:
        if not level:
            level = year_class.academic_year_level
            level_id = level.id if level else None
        if year_class.academic_year_level_id != level.id or not level or level.academic_year_id != year.id:
            raise ValueError("Fasalka la doortay heerka ama sannadka kuma jiro.")
    if shift not in {None, "morning", "afternoon"}:
        raise ValueError("Gelin sax ah dooro.")
    return year, level, year_class, shift


@advanced_results_bp.route("/settings/student-portal-access/global", methods=["POST"])
def update_student_portal_access_global():
    value = "on" if request.form.get("student_portal_access_codes_enabled") == "on" else "off"
    setting = db.session.get(Setting, "student_portal_access_codes_enabled") or Setting(
        key="student_portal_access_codes_enabled"
    )
    setting.value = value
    db.session.add(setting)
    audit("Settings Changes", f"Student portal access code policy set to {value}")
    db.session.commit()
    flash("Dejinta lambarka sireed ee portalka ardayda waa la cusboonaysiiyey.", "success")
    return _student_access_settings_redirect()


@advanced_results_bp.route("/settings/student-portal-access/policy", methods=["POST"])
def save_student_portal_access_policy():
    try:
        year, level, year_class, shift = _student_access_scope_from_form()
        policy_value = request.form.get("policy_enabled")
        enabled = True if policy_value is None else policy_value == "on"
        query = StudentPortalAccessPolicy.query.filter_by(
            academic_year_id=year.id,
            academic_year_level_id=level.id if level else None,
            academic_year_class_id=year_class.id if year_class else None,
            school_shift=shift,
        )
        policy = query.first()
        if not policy:
            policy = StudentPortalAccessPolicy(
                academic_year_id=year.id,
                academic_year_level_id=level.id if level else None,
                academic_year_class_id=year_class.id if year_class else None,
                school_shift=shift,
                created_by_id=current_user.id,
            )
        policy.is_enabled = enabled
        policy.updated_by_id = current_user.id
        db.session.add(policy)
        audit("Settings Changes", f"Student portal access scope policy updated for year {year.id}")
        db.session.commit()
        flash("Xeerka lambarka sireed waa la kaydiyey.", "success")
    except Exception as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return _student_access_settings_redirect()


@advanced_results_bp.route("/settings/student-portal-access/policy/<int:policy_id>/delete", methods=["POST"])
def delete_student_portal_access_policy(policy_id):
    policy = db.session.get(StudentPortalAccessPolicy, policy_id)
    if not policy:
        flash("Xeerka lama helin.", "warning")
        return _student_access_settings_redirect()
    try:
        enrollment_query = (
            StudentEnrollment.query
            .join(AcademicYearClass, AcademicYearClass.id == StudentEnrollment.academic_year_class_id)
            .filter(
                StudentEnrollment.academic_year_id == policy.academic_year_id,
                StudentEnrollment.status.in_(("active", "completed")),
            )
        )
        if policy.academic_year_level_id:
            enrollment_query = enrollment_query.filter(
                StudentEnrollment.academic_year_level_id == policy.academic_year_level_id
            )
        if policy.academic_year_class_id:
            enrollment_query = enrollment_query.filter(
                StudentEnrollment.academic_year_class_id == policy.academic_year_class_id
            )
        if policy.school_shift:
            enrollment_query = enrollment_query.filter(AcademicYearClass.school_shift == policy.school_shift)

        student_ids = [enrollment.student_id for enrollment in enrollment_query.all()]
        revoked_count = 0
        if student_ids:
            records = StudentPortalAccessCode.query.filter(
                StudentPortalAccessCode.student_id.in_(student_ids),
                StudentPortalAccessCode.status == "approved",
                StudentPortalAccessCode.is_active.is_(True),
            ).all()
            for record in records:
                record.status = "revoked"
                record.is_active = False
                record.updated_by_id = current_user.id
                revoked_count += 1

        db.session.delete(policy)
        audit(
            "Settings Changes",
            f"Student portal access policy {policy_id} deleted and {revoked_count} active codes revoked",
        )
        db.session.commit()
        flash(
            f"Xeerka waa la tirtiray; {revoked_count} lambar sireed oo ku xirnaa xeerka waa la joojiyey.",
            "success",
        )
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Student portal access policy deletion failed for policy_id=%s", policy_id)
        flash(f"Xeerka lama tirtirin: {exc}", "danger")
    return _student_access_settings_redirect()


@advanced_results_bp.route("/settings/student-portal-access/generate", methods=["POST"])
def generate_student_portal_access_codes():
    try:
        year, level, year_class, shift = _student_access_scope_from_form()
        query = (
            StudentEnrollment.query
            .join(Student, Student.id == StudentEnrollment.student_id)
            .join(AcademicYearClass, AcademicYearClass.id == StudentEnrollment.academic_year_class_id)
            .filter(
                StudentEnrollment.academic_year_id == year.id,
                StudentEnrollment.status.in_(("active", "completed")),
                Student.is_active.is_(True),
            )
        )
        if level:
            query = query.filter(StudentEnrollment.academic_year_level_id == level.id)
        if year_class:
            query = query.filter(StudentEnrollment.academic_year_class_id == year_class.id)
        if shift:
            query = query.filter(AcademicYearClass.school_shift == shift)
        enrollments = query.all()
        used = {record.code_value for record in StudentPortalAccessCode.query.with_entities(StudentPortalAccessCode.code_value).all()}
        created = 0
        kept = 0
        for enrollment in enrollments:
            record = StudentPortalAccessCode.query.filter_by(student_id=enrollment.student_id).first()
            if record and record.status == "approved" and record.is_active:
                kept += 1
                continue
            if not record:
                record = StudentPortalAccessCode(student_id=enrollment.student_id, generated_by_id=current_user.id)
            code = generate_access_code(used)
            used.add(code)
            set_code_value(record, code)
            record.status = "pending"
            record.is_active = False
            record.source = "generated"
            record.updated_by_id = current_user.id
            db.session.add(record)
            created += 1
        audit("Settings Changes", f"Generated {created} student portal access codes for year {year.id}")
        db.session.commit()
        flash(f"{created} lambar sireed ayaa la sameeyey; {kept} lambar oo ansax ah lama beddelin.", "success")
    except Exception as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return _student_access_settings_redirect()


def _suggest_student_portal_access_code():
    used_codes = {
        value
        for (value,) in StudentPortalAccessCode.query.with_entities(
            StudentPortalAccessCode.code_value
        ).all()
    }
    return generate_access_code(used_codes)


@advanced_results_bp.route("/settings/student-portal-access/code", methods=["POST"])
def save_student_portal_access_code():
    student = db.session.get(Student, request.form.get("student_id", type=int))
    if not student:
        flash("Ardayga lama helin.", "danger")
        return _student_access_settings_redirect()
    code = ""
    suggested_code = None
    try:
        code = normalize_access_code(
            request.form.get(f"code_value_{student.id}") or request.form.get("code_value")
        )
        if not valid_access_code(code):
            raise ValueError("Lambarka sireedku waa inuu ka koobnaadaa 4 xaraf ama lambar oo sax ah.")
        duplicate = (
            StudentPortalAccessCode.query
            .filter(
                func.upper(StudentPortalAccessCode.code_value) == code,
                StudentPortalAccessCode.student_id != student.id,
            )
            .first()
        )
        if duplicate:
            suggested_code = _suggest_student_portal_access_code()
            raise ValueError("Code-kani hore ayaa ardey kale loogu adeegsaday. Fadlan adeegso mid cusub.")
        record = StudentPortalAccessCode.query.filter_by(student_id=student.id).first()
        if not record:
            record = StudentPortalAccessCode(student_id=student.id, source="manual", generated_by_id=current_user.id)
        set_code_value(record, code)
        record.status = "pending"
        record.is_active = False
        record.source = "manual"
        record.updated_by_id = current_user.id
        db.session.add(record)
        db.session.commit()
        flash("Lambarka sireed waa la kaydiyey, wuxuuna sugayaa ansixinta maamulka.", "success")
    except ValueError as exc:
        db.session.rollback()
        flash(
            json.dumps(
                {
                    "type": "error",
                    "kind": "code",
                    "name": suggested_code or "Lambar sireed",
                    "title": "Lambarka sireed lama kaydin",
                    "message": str(exc),
                    "code_value": code,
                    "suggested_code": suggested_code,
                },
                ensure_ascii=False,
            ),
            "center-popup",
        )
    except IntegrityError:
        db.session.rollback()
        suggested_code = _suggest_student_portal_access_code()
        flash(
            json.dumps(
                {
                    "type": "error",
                    "kind": "code",
                    "name": suggested_code,
                    "title": "Lambarka sireed lama kaydin",
                    "message": "Code-kani hore ayaa ardey kale loogu adeegsaday. Fadlan adeegso mid cusub.",
                    "code_value": code,
                    "suggested_code": suggested_code,
                },
                ensure_ascii=False,
            ),
            "center-popup",
        )
    except Exception as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return _student_access_settings_redirect()


@advanced_results_bp.get("/settings/student-portal-access/check-code")
def student_portal_access_code_status():
    """Return live availability for the admin's manually edited access code."""
    code = normalize_access_code(request.args.get("code", ""))
    if not code:
        return jsonify({"status": "empty", "label": "Geli lambar sireed"})
    if not valid_access_code(code):
        return jsonify({"status": "invalid", "label": "4 xaraf ama lambar sax ah geli"})

    current_student_id = int_or_none(request.args.get("student_id"))
    existing = (
        StudentPortalAccessCode.query
        .filter(func.upper(StudentPortalAccessCode.code_value) == code)
        .first()
    )
    used_by_other = existing is not None and existing.student_id != current_student_id
    payload = {
        "status": "used" if used_by_other else "available",
        "label": "La Adeegsaday" if used_by_other else "La heli karo",
    }
    if used_by_other:
        payload["suggested_code"] = _suggest_student_portal_access_code()
    return jsonify(payload)


@advanced_results_bp.route("/settings/student-portal-access/approve", methods=["POST"])
def approve_student_portal_access_codes():
    try:
        ids = [value for value in request.form.getlist("student_ids") if value.isdigit()]
        if request.form.get("approve_scope") == "1":
            year, level, year_class, shift = _student_access_scope_from_form()
            query = (
                StudentEnrollment.query
                .join(AcademicYearClass, AcademicYearClass.id == StudentEnrollment.academic_year_class_id)
                .filter(
                    StudentEnrollment.academic_year_id == year.id,
                    StudentEnrollment.status.in_(("active", "completed")),
                )
            )
            if level:
                query = query.filter(StudentEnrollment.academic_year_level_id == level.id)
            if year_class:
                query = query.filter(StudentEnrollment.academic_year_class_id == year_class.id)
            if shift:
                query = query.filter(AcademicYearClass.school_shift == shift)
            ids = [str(item.student_id) for item in query.all()]
        records = StudentPortalAccessCode.query.filter(StudentPortalAccessCode.student_id.in_([int(value) for value in ids])).all() if ids else []
        now = datetime.utcnow()
        for record in records:
            record.status = "approved"
            record.is_active = True
            record.approved_at = now
            record.approved_by_id = current_user.id
            record.updated_by_id = current_user.id
        audit("Settings Changes", f"Approved {len(records)} student portal access codes")
        db.session.commit()
        flash(f"{len(records)} lambar sireed ayaa la ansixiyey oo portalka loogu fasaxay.", "success")
    except Exception:
        db.session.rollback()
        flash(
            json.dumps(
                {
                    "type": "error",
                    "kind": "code",
                    "name": "Ansixinta lambarrada sireed",
                    "title": "Ansixintu way fashilantay",
                    "message": "Fadlan dib u eeg lambarrada sireed oo isku day mar kale.",
                },
                ensure_ascii=False,
            ),
            "center-popup",
        )
    return _student_access_settings_redirect()


@advanced_results_bp.route("/settings/top10-teacher-walls", methods=["POST"])
def update_top10_tunnel_teacher_settings():
    enabled = "on" if request.form.get("top10_tunnel_teacher_walls_enabled") == "on" else "off"
    enabled_setting = db.session.get(Setting, "top10_tunnel_teacher_walls_enabled") or Setting(
        key="top10_tunnel_teacher_walls_enabled"
    )
    enabled_setting.value = enabled
    db.session.add(enabled_setting)

    if request.form.get("top10_tunnel_teacher_controls_present") == "1":
        if request.form.get("top10_tunnel_teacher_names_control_present") == "1":
            names_enabled = "on" if request.form.get("top10_tunnel_teacher_names_enabled") == "on" else "off"
            names_setting = db.session.get(Setting, "top10_tunnel_teacher_names_enabled") or Setting(
                key="top10_tunnel_teacher_names_enabled"
            )
            names_setting.value = names_enabled
            db.session.add(names_setting)

        excluded_setting = db.session.get(Setting, "top10_tunnel_teacher_excluded_ids")
        try:
            previously_excluded = {
                int(value)
                for value in json.loads(excluded_setting.value if excluded_setting else "[]")
            }
        except (TypeError, ValueError, json.JSONDecodeError):
            previously_excluded = set()

        active_teachers = Teacher.query.filter(
            Teacher.is_active.is_(True), Teacher.employment_status == "Active"
        ).all()
        active_ids = {teacher.id for teacher in active_teachers}
        allowed_ids = {
            int(raw_id)
            for raw_id in request.form.getlist("top10_tunnel_teacher_allowed_ids")
            if raw_id.isdigit() and int(raw_id) in active_ids
        }
        excluded_setting = excluded_setting or Setting(key="top10_tunnel_teacher_excluded_ids")
        excluded_setting.value = json.dumps(sorted((previously_excluded - active_ids) | (active_ids - allowed_ids)))
        db.session.add(excluded_setting)

    audit("Settings Changes", "Updated Top 10 teacher wall photo settings")
    db.session.commit()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"ok": True, "message": "Dejinta sawirrada macallimiinta waa la kaydiyey."})
    flash("Dejinta sawirrada macallimiinta waa la kaydiyey.", "success")
    return redirect(url_for("admin_advanced_results.results_settings"))


STUDENT_STAGE_KEYS = {
    "secondary": "secondary",
    "upper_primary": "upper_primary",
    "lower_primary": "lower_primary",
    "kindergarten": "kindergarten",
}


def _student_stage_key(level):
    """Return the configured school stage, with a safe legacy-name fallback."""
    configured = (getattr(level, "school_stage", None) or "").strip().lower()
    if configured in STUDENT_STAGE_KEYS:
        return configured
    normalized = " ".join((level.name or "").strip().lower().replace("-", " ").split())
    if "kindergarten" in normalized or normalized in {"kg", "xanaan", "xannaano", "xanaano"}:
        return "kindergarten"
    if "secondary" in normalized or "dugsi sare" in normalized or normalized == "sare":
        return "secondary"
    if "lower primary" in normalized or "dugsi hoose" in normalized or "hoose" in normalized:
        return "lower_primary"
    if "upper primary" in normalized or "primary" in normalized or "middle" in normalized or "dugsi dhexe" in normalized or "dhexe" in normalized:
        return "upper_primary"
    return None


def _safe_students_management_return(value):
    """Keep student-management navigation internal while preserving its context."""
    fallback = url_for("admin_advanced_results.students_management")
    candidate = (value or "").strip()
    if candidate.startswith("/admin/advanced-results/students-management") and not candidate.startswith("//"):
        return candidate
    return fallback


@advanced_results_bp.route("/students-management")
def students_management():
    """Enrollment-aware Student Management listing with legacy fallback."""
    year_id = int_or_none(request.args.get("year_id"))
    exam_id = int_or_none(request.args.get("exam_id"))
    level_id = int_or_none(request.args.get("level_id"))
    class_id = int_or_none(request.args.get("class_id"))
    section_id = int_or_none(request.args.get("section_id"))
    search_query = request.args.get("q", "").strip()
    status_filter = request.args.get("status_filter", "")
    if status_filter not in {"", "active", "inactive", "locked"}:
        status_filter = ""
    gender_filter = request.args.get("gender", "").strip().lower()
    if gender_filter not in {"", "male", "female"}:
        gender_filter = ""
    sort_order = request.args.get("sort", "id_asc")
    if sort_order not in {"name_asc", "name_desc", "id_asc", "id_desc", "shift_morning", "shift_afternoon"}:
        sort_order = "id_asc"
    page = int_or_none(request.args.get("page", 1)) or 1
    per_page = 7  # Students per page for balanced layout
    
    # Get selected year
    selected_year = db.session.get(AcademicYear, year_id) if year_id else AcademicYear.query.filter_by(is_current=True).first()
    if year_id and not selected_year:
        abort(404)

    exams = (
        Exam.query
        .filter_by(academic_year_id=selected_year.id, is_active=True)
        .order_by(Exam.sort_order, Exam.name, Exam.id)
        .all()
        if selected_year else []
    )
    selected_exam = next((exam for exam in exams if exam.id == exam_id), None)
    if exam_id and selected_exam is None:
        flash("Selected exam does not belong to the selected academic year.", "warning")
        return redirect(url_for(
            "admin_advanced_results.students_management",
            year_id=selected_year.id if selected_year else None,
        ))
    
    # Get all years for selector
    years = AcademicYear.query.order_by(AcademicYear.name.desc()).all()
    
    # Filters use year-aware records. The legacy fields are only a fallback
    # for students that have not yet been backfilled into StudentEnrollment.
    levels = year_levels(selected_year.id) if selected_year else []
    selected_year_level = db.session.get(AcademicYearLevel, level_id) if level_id else None
    if selected_year_level and (not selected_year or selected_year_level.academic_year_id != selected_year.id):
        flash("Selected level does not belong to the selected academic year.", "warning")
        return redirect(url_for("admin_advanced_results.students_management", year_id=selected_year.id if selected_year else None))
    classes = year_classes(level_id) if selected_year and level_id else (
        [item for level in levels for item in year_classes(level.id)] if selected_year else []
    )
    selected_year_class = db.session.get(AcademicYearClass, class_id) if class_id else None
    if selected_year_class and (not selected_year or selected_year_class.academic_year_level.academic_year_id != selected_year.id):
        flash("Selected class does not belong to the selected academic year.", "warning")
        return redirect(url_for("admin_advanced_results.students_management", year_id=selected_year.id if selected_year else None))
    if selected_year_class and level_id and selected_year_class.academic_year_level_id != level_id:
        flash("Selected class does not belong to the selected level.", "warning")
        return redirect(url_for("admin_advanced_results.students_management", year_id=selected_year.id if selected_year else None, level_id=level_id))
    sections = []
    if selected_year_class and selected_year_class.legacy_class_id:
        sections = AcademicSection.query.filter_by(
            academic_class_id=selected_year_class.legacy_class_id,
            is_active=True,
        ).order_by(AcademicSection.sort_order, AcademicSection.name).all()
    if section_id and (not selected_year_class or not any(section.id == section_id for section in sections)):
        flash("Selected section does not belong to the selected academic year class.", "warning")
        return redirect(url_for("admin_advanced_results.students_management", year_id=selected_year.id if selected_year else None, level_id=level_id, class_id=class_id))
    
    # Calculate statistics for summary cards
    stats = {
        "total_students": 0,
        "secondary": 0,
        "upper_primary": 0,
        "lower_primary": 0,
        "kindergarten": 0,
        "active_students": 0,
    }
    
    if selected_year:
        scope_query = student_enrollment_scope_query(selected_year.id)
        stats["total_students"] = scope_query.with_entities(func.count(func.distinct(Student.id))).scalar() or 0

        # Students by year-aware level
        for level in levels:
            level_count = student_enrollment_scope_query(
                selected_year.id,
                academic_year_level_id=level.id,
            ).with_entities(func.count(func.distinct(Student.id))).scalar() or 0
            stage_key = _student_stage_key(level)
            if stage_key:
                stats[stage_key] += level_count

        # A locked result is still an active student; use the enrollment record's
        # actual student status instead of treating result lock as inactivity.
        stats["active_students"] = scope_query.filter(
            Student.is_active.is_(True)
        ).with_entities(func.count(func.distinct(Student.id))).scalar() or 0
    
    # Get students with filters
    students_query = (
        student_enrollment_scope_query(
            selected_year.id,
            academic_year_level_id=level_id,
            academic_year_class_id=class_id,
            academic_section_id=section_id,
        ) if selected_year else Student.query.filter(Student.id == -1)
    )
    
    # Apply search filter
    if search_query:
        search_pattern = f"%{search_query}%"
        students_query = students_query.filter(
            db_or(
                Student.student_code.ilike(search_pattern),
                Student.full_name.ilike(search_pattern),
                Student.mother_name.ilike(search_pattern),
                Student.phone.ilike(search_pattern),
            )
        )
    
    # Apply status filter
    if status_filter == "locked":
        students_query = students_query.filter(Student.is_result_locked.is_(True))
    elif status_filter == "active":
        students_query = students_query.filter(
            Student.is_active.is_(True),
            Student.is_result_locked.is_(False),
        )
    elif status_filter == "inactive":
        students_query = students_query.filter(
            Student.is_active.is_(False),
            Student.is_result_locked.is_(False),
        )

    if gender_filter:
        students_query = students_query.filter(func.lower(Student.gender) == gender_filter)

    if sort_order in {"shift_morning", "shift_afternoon"} and selected_year:
        selected_shift = "morning" if sort_order == "shift_morning" else "afternoon"
        students_query = students_query.join(
            AcademicYearClass,
            StudentEnrollment.academic_year_class_id == AcademicYearClass.id,
        ).filter(AcademicYearClass.school_shift == selected_shift)
    
    # Get total count for pagination
    total_students = students_query.count()
    total_pages = (total_students + per_page - 1) // per_page if total_students > 0 else 1
    page = max(1, min(page, total_pages))
    pagination_start = max(1, page - 1)
    pagination_end = min(total_pages, page + 1)
    
    # Apply pagination
    if sort_order == "name_desc":
        ordering = [func.lower(func.trim(Student.full_name)).desc(), Student.id.desc()]
    elif sort_order == "id_asc":
        ordering = [func.lower(func.trim(Student.student_code)), Student.id]
    elif sort_order == "id_desc":
        ordering = [func.lower(func.trim(Student.student_code)).desc(), Student.id.desc()]
    elif sort_order in {"shift_morning", "shift_afternoon"} and selected_year:
        ordering = [func.lower(func.trim(Student.student_code)), Student.id]
    else:
        ordering = [func.lower(func.trim(Student.full_name)), Student.id]
    students = students_query.order_by(*ordering).offset((page - 1) * per_page).limit(per_page).all()
    student_ids = [student.id for student in students]
    enrollments = {}
    if student_ids and selected_year:
        enrollments = {
            enrollment.student_id: enrollment
            for enrollment in StudentEnrollment.query.filter(
                StudentEnrollment.student_id.in_(student_ids),
                StudentEnrollment.academic_year_id == selected_year.id,
            ).all()
        }
    promotion_statuses = {}
    for student in students:
        enrollment = enrollments.get(student.id)
        if enrollment:
            promotion_statuses[student.id] = promotion_operational_status(
                enrollment,
                exam_id=selected_exam.id if selected_exam else None,
            )
    incident_counts = {}
    incident_badges = {}
    if student_ids:
        incident_counts = dict(
            db.session.query(IncidentReport.student_id, func.count(IncidentReport.id))
            .filter(IncidentReport.student_id.in_(student_ids))
            .group_by(IncidentReport.student_id)
            .all()
        )
        recent_incidents = (
            IncidentReport.query.options(selectinload(IncidentReport.severity))
            .filter(IncidentReport.student_id.in_(student_ids))
            .order_by(IncidentReport.created_at.desc(), IncidentReport.id.desc())
            .all()
        )
        for incident in recent_incidents:
            if incident.student_id in incident_badges:
                continue
            incident_badges[incident.student_id] = {
                "severity": incident.severity.name if incident.severity else "Unknown",
                "color": incident.severity.color if incident.severity and incident.severity.color else "#e11d48",
            }
    
    # Calculate pagination info
    has_prev = page > 1
    has_next = page < total_pages
    
    return render_template(
        "admin/students_management.html",
        years=years,
        selected_year=selected_year,
        exams=exams,
        selected_exam=selected_exam,
        selected_exam_id=selected_exam.id if selected_exam else None,
        levels=levels,
        classes=classes,
        students=students,
        selected_level_id=level_id,
        selected_class_id=class_id,
        selected_section_id=section_id,
        sections=sections,
        enrollments=enrollments,
        promotion_statuses=promotion_statuses,
        q=search_query,
        status_filter=status_filter,
        gender_filter=gender_filter,
        sort_order=sort_order,
        stats=stats,
        page=page,
        per_page=per_page,
        total_students=total_students,
        total_pages=total_pages,
        pagination_start=pagination_start,
        pagination_end=pagination_end,
        has_prev=has_prev,
        has_next=has_next,
        incident_counts=incident_counts,
        incident_badges=incident_badges,
        settings=get_settings(),
    )


def _transition_hierarchy_payload(years):
    """Serialize the year-aware hierarchy for transfer form cascading selects."""
    payload = {}
    for year in years:
        year_levels_payload = []
        for level in year_levels(year.id):
            class_payload = []
            for year_class in year_classes(level.id):
                sections = []
                if year_class.legacy_class_id:
                    sections = AcademicSection.query.filter_by(
                        academic_class_id=year_class.legacy_class_id,
                        is_active=True,
                    ).order_by(AcademicSection.sort_order, AcademicSection.name).all()
                class_payload.append({
                    "id": year_class.id,
                    "name": year_class.name,
                    "sections": [{"id": item.id, "name": item.name} for item in sections],
                })
            year_levels_payload.append({
                "id": level.id,
                "name": level.name,
                "classes": class_payload,
            })
        payload[str(year.id)] = year_levels_payload
    return payload


def _transition_source_enrollments(student):
    return StudentEnrollment.query.filter_by(student_id=student.id).order_by(
        StudentEnrollment.academic_year_id.desc(),
        StudentEnrollment.id.desc(),
    ).all()


@advanced_results_bp.route("/students/<int:student_id>/transition", methods=["GET", "POST"])
def student_transition(student_id):
    """Move one permanent Student identity to a new year-aware placement."""
    student = db.session.get(Student, student_id)
    if not student:
        abort(404)
    requested_return_to = request.values.get("return_to")
    student_management_return_url = _safe_students_management_return(requested_return_to)
    years = AcademicYear.query.order_by(AcademicYear.name.desc()).all()
    source_enrollments = _transition_source_enrollments(student)
    source_id = int_or_none(request.values.get("source_enrollment_id"))
    source = db.session.get(StudentEnrollment, source_id) if source_id else (source_enrollments[0] if source_enrollments else None)
    action = request.values.get("action", "local_transfer")
    error = None

    if request.method == "POST":
        source_id = int_or_none(request.form.get("source_enrollment_id"))
        action = request.form.get("action", action)
        destination_year_id = int_or_none(request.form.get("destination_academic_year_id"))
        destination_level_id = int_or_none(request.form.get("destination_academic_year_level_id"))
        destination_class_id = int_or_none(request.form.get("destination_academic_year_class_id"))
        destination_section_id = int_or_none(request.form.get("destination_academic_section_id"))
        if request.form.get("confirm_transition") != "on":
            error = "Please confirm that the source enrollment will be preserved and a new placement will be created."
        else:
            try:
                # Older records may still have only the legacy Student
                # placement fields. Convert that one unambiguous source on
                # submit so the transition remains fully historical without
                # guessing when the mapping is ambiguous.
                if not source_id:
                    source = ensure_legacy_enrollment_for_student(student)
                    source_id = source.id
                source, destination = transition_student_enrollment(
                    student.id,
                    source_id,
                    destination_year_id,
                    destination_level_id,
                    destination_class_id,
                    destination_section_id,
                    action=action,
                    notes=request.form.get("notes") or None,
                    performed_by=current_user.id if current_user.is_authenticated else None,
                )
                db.session.commit()
                flash(
                    f"{student.full_name} moved successfully to {destination.academic_year.name} — {destination.academic_year_class.name}.",
                    "transition-success",
                )
                if requested_return_to and student_management_return_url != url_for("admin_advanced_results.students_management"):
                    return redirect(student_management_return_url)
                return redirect(url_for("admin_advanced_results.students_management", year_id=destination.academic_year_id))
            except (EnrollmentValidationError, ValueError) as exc:
                db.session.rollback()
                error = str(exc)
            except Exception:
                db.session.rollback()
                current_app.logger.exception("Student transition failed")
                error = "The transition could not be saved. No academic placement was changed."
        source = db.session.get(StudentEnrollment, source_id) if source_id else source

    selected_enrollment = source
    return render_template(
        "admin/student_transition.html",
        student=student,
        selected_enrollment=selected_enrollment,
        years=years,
        source_enrollments=source_enrollments,
        selected_source=source,
        hierarchy=_transition_hierarchy_payload(years),
        initial_action=action,
        movement_history=StudentEnrollmentMovement.query.filter_by(student_id=student.id)
        .order_by(StudentEnrollmentMovement.moved_at.desc(), StudentEnrollmentMovement.id.desc())
        .limit(50)
        .all(),
        error=error,
        student_management_return_url=student_management_return_url,
        settings=get_settings(),
    )


@advanced_results_bp.route("/student-transitions/class", methods=["GET", "POST"])
def class_transition():
    """Preview and execute a controlled whole-class transition."""
    requested_return_to = request.values.get("return_to")
    student_management_return_url = _safe_students_management_return(requested_return_to)
    years = AcademicYear.query.order_by(AcademicYear.name.desc()).all()
    values = request.form if request.method == "POST" else request.args
    source_year_id = int_or_none(values.get("source_academic_year_id"))
    source_level_id = int_or_none(values.get("source_academic_year_level_id"))
    source_class_id = int_or_none(values.get("source_academic_year_class_id"))
    source_section_id = int_or_none(values.get("source_academic_section_id"))
    destination_year_id = int_or_none(values.get("destination_academic_year_id"))
    destination_level_id = int_or_none(values.get("destination_academic_year_level_id"))
    destination_class_id = int_or_none(values.get("destination_academic_year_class_id"))
    destination_section_id = int_or_none(values.get("destination_academic_section_id"))
    action = values.get("action") or "promotion"
    excluded_student_ids = []
    error = None
    plan = None
    preview = None

    def build_plan():
        return plan_bulk_transition(
            source_year_id,
            source_level_id,
            source_class_id,
            destination_year_id,
            destination_level_id,
            destination_class_id,
            source_academic_section_id=source_section_id,
            destination_academic_section_id=destination_section_id,
            action=action,
            excluded_student_ids=excluded_student_ids,
        )

    def parse_exclusions():
        parsed = []
        for raw_id in values.getlist("excluded_student_ids"):
            student_id = int_or_none(raw_id)
            if student_id is None:
                raise EnrollmentValidationError("Excluded student ID must be valid")
            parsed.append(student_id)
        return sorted(set(parsed))

    if all(value is not None for value in (
        source_year_id, source_level_id, source_class_id,
        destination_year_id, destination_level_id, destination_class_id,
    )):
        try:
            excluded_student_ids = parse_exclusions()
            plan = build_plan()
            items = plan["items"]
            preview = {
                "total": len(items),
                "ready": sum(item["classification"] == "ELIGIBLE" for item in items),
                "eligible": sum(item["classification"] == "ELIGIBLE" for item in items),
                "skipped": sum(item["classification"] == "SKIPPED" for item in items),
                "excluded": sum(item["classification"] == "EXCLUDED" for item in items),
                "invalid": sum(item["classification"] == "INVALID" for item in items),
                "items": items,
            }
            if request.method == "POST" and request.form.get("mode") == "execute":
                if request.form.get("confirm_transition") != "on":
                    error = "Please confirm the reviewed student list before executing the transition."
                else:
                    created = execute_bulk_transition(
                        plan,
                        action=action,
                        notes=request.form.get("notes") or None,
                        performed_by=current_user.id if current_user.is_authenticated else None,
                    )
                    db.session.commit()
                    flash(
                        f"Class transition completed: {len(created)} transitioned, "
                        f"{preview['skipped']} skipped, {preview['excluded']} excluded, "
                        f"{preview['invalid']} invalid.",
                        "success",
                    )
                    if requested_return_to and student_management_return_url != url_for("admin_advanced_results.students_management"):
                        return redirect(student_management_return_url)
                    return redirect(url_for("admin_advanced_results.students_management", year_id=destination_year_id))
        except (EnrollmentValidationError, ValueError) as exc:
            db.session.rollback()
            error = str(exc)
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Whole-class transition failed")
            error = "The class transition could not be prepared. No records were changed."
    elif request.method == "POST" and request.form.get("mode") == "preview":
        error = "Select the complete source and destination hierarchy before previewing the transition."

    return render_template(
        "admin/class_transition.html",
        years=years,
        hierarchy=_transition_hierarchy_payload(years),
        values={
            "source_year_id": source_year_id,
            "source_level_id": source_level_id,
            "source_class_id": source_class_id,
            "source_section_id": source_section_id,
            "destination_year_id": destination_year_id,
            "destination_level_id": destination_level_id,
            "destination_class_id": destination_class_id,
            "destination_section_id": destination_section_id,
            "action": action,
            "excluded_student_ids": excluded_student_ids,
        },
        preview=preview,
        error=error,
        student_management_return_url=student_management_return_url,
        settings=get_settings(),
    )


@advanced_results_bp.route("/students/new", methods=["GET", "POST"])
@advanced_results_bp.route("/students/<int:student_id>/edit", methods=["GET", "POST"])
def student_form(student_id=None):
    """Create a permanent identity or edit identity-only student fields.

    Academic placement is created as a StudentEnrollment for new students and
    is intentionally read-only for existing students until the transfer/
    promotion workflow is introduced in Phase 2D.
    """
    student = db.session.get(Student, student_id) if student_id else Student()
    if student_id and not student:
        abort(404)
    requested_return_to = request.values.get("return_to")
    student_management_return_url = _safe_students_management_return(requested_return_to)
    requested_year_id = int_or_none(request.args.get("year_id"))
    selected_year = (
        db.session.get(AcademicYear, requested_year_id)
        if requested_year_id
        else (db.session.get(AcademicYear, student.academic_year_id) if student.id and student.academic_year_id else AcademicYear.query.filter_by(is_current=True).first())
    )
    if requested_year_id and not selected_year:
        abort(404)
    if request.method == "POST":
        try:
            saved_scope = save_student_from_form(student)
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
            return redirect(request.url)
        except EnrollmentValidationError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
            return redirect(request.url)
        audit("Student Updates", f"Saved student {student.student_code}")
        db.session.commit()
        flash("Student saved successfully.", "success")
        if requested_return_to and student_management_return_url != url_for("admin_advanced_results.students_management"):
            return redirect(student_management_return_url)
        return redirect(url_for(
            "admin_advanced_results.students_management",
            year_id=saved_scope.get("academic_year_id") if saved_scope else student.academic_year_id,
            level_id=saved_scope.get("academic_year_level_id") if saved_scope else None,
            class_id=saved_scope.get("academic_year_class_id") if saved_scope else None,
        ))

    selected_enrollment = get_enrollment_for_student_year(student.id, selected_year.id) if student.id and selected_year else None
    year_levels_for_form = year_levels(selected_year.id) if selected_year else []
    selected_year_level_id = selected_enrollment.academic_year_level_id if selected_enrollment else None
    selected_year_class_id = selected_enrollment.academic_year_class_id if selected_enrollment else None
    selected_section_id = selected_enrollment.academic_section_id if selected_enrollment else None
    if (
        student.id
        and not selected_enrollment
        and selected_year
        and student.academic_year_id == selected_year.id
    ):
        legacy_level = next((item for item in year_levels_for_form if item.legacy_level_id == student.academic_level_id), None)
        selected_year_level_id = legacy_level.id if legacy_level else None
        if selected_year_level_id:
            legacy_class = db.session.get(AcademicClass, student.academic_class_id) if student.academic_class_id else None
            year_class = next((item for item in year_classes(selected_year_level_id) if legacy_class and item.legacy_class_id == legacy_class.id), None)
            selected_year_class_id = year_class.id if year_class else None
        selected_section_id = student.academic_section_id
    year_class_map = {
        level.id: year_classes(level.id)
        for level in year_levels_for_form
    }
    form_sections = []
    if selected_year_class_id:
        selected_year_class = db.session.get(AcademicYearClass, selected_year_class_id)
        if selected_year_class and selected_year_class.legacy_class_id:
            form_sections = AcademicSection.query.filter_by(
                academic_class_id=selected_year_class.legacy_class_id,
                is_active=True,
            ).order_by(AcademicSection.sort_order, AcademicSection.name).all()
    incident_reports = IncidentReport.query.filter_by(student_id=student.id).order_by(IncidentReport.created_at.desc()).limit(10).all() if student.id else []
    return render_template(
        "admin/student_form.html",
        student=student,
        years=AcademicYear.query.order_by(AcademicYear.name.desc()).all(),
        selected_year=selected_year,
        year_levels=year_levels_for_form,
        year_class_map=year_class_map,
        form_sections=form_sections,
        selected_year_level_id=selected_year_level_id,
        selected_year_class_id=selected_year_class_id,
        selected_section_id=selected_section_id,
        placement_locked=bool(student.id),
        incident_reports=incident_reports,
        student_management_return_url=student_management_return_url,
        student_form_action=url_for(
            "admin_advanced_results.student_form",
            student_id=student.id,
            return_to=student_management_return_url,
        ) if student.id else url_for(
            "admin_advanced_results.student_form",
            return_to=student_management_return_url,
        ),
    )


@advanced_results_bp.get("/students/check-code")
def student_code_status():
    """Return the authoritative availability of a student code for the form."""
    code = request.args.get("code", "").strip()
    if not code:
        return jsonify({"status": "empty"})

    current_student_id = int_or_none(request.args.get("current_student_id"))
    return jsonify({
        "status": "used" if student_code_taken(code, exclude_student_id=current_student_id) else "available"
    })


@advanced_results_bp.route("/student-verification")
@login_required
def student_verification():
    """Render live student self-check slips for one year/level/class scope."""
    normal_mode = request.args.get("view") == "normal-list"
    list_mode = request.args.get("view") in {"class-list", "normal-list"}
    default_return_to = url_for("admin_advanced_results.students_management")
    requested_return_to = (request.args.get("return_to") or "").strip()
    students_management_return_url = (
        requested_return_to
        if requested_return_to.startswith("/admin/advanced-results/students-management")
        and not requested_return_to.startswith("//")
        else default_return_to
    )
    requested_year_id = int_or_none(request.args.get("year_id"))
    requested_level_id = int_or_none(request.args.get("level_id"))
    requested_class_id = int_or_none(request.args.get("class_id"))
    generate_requested = request.args.get("generate") == "1"

    years = AcademicYear.query.order_by(AcademicYear.name.desc(), AcademicYear.id.desc()).all()
    selected_year = (
        db.session.get(AcademicYear, requested_year_id)
        if requested_year_id else AcademicYear.query.filter_by(is_current=True).first()
    )
    if requested_year_id and not selected_year:
        abort(404)

    levels = year_levels(selected_year.id) if selected_year else []
    selected_level = next((item for item in levels if item.id == requested_level_id), None)
    classes = year_classes(selected_level.id) if selected_level else []
    selected_class = next((item for item in classes if item.id == requested_class_id), None)
    selection_complete = bool(selected_year and selected_level and selected_class)

    student_rows = []
    if selection_complete and generate_requested:
        students = (
            student_enrollment_scope_query(
                selected_year.id,
                academic_year_level_id=selected_level.id,
                academic_year_class_id=selected_class.id,
            )
            .order_by(Student.full_name, Student.student_code, Student.id)
            .all()
        )
        for student in students:
            gender_key = (student.gender or "").strip().lower()
            gender_label = {"male": "Lab", "female": "Dhedig"}.get(
                gender_key,
                student.gender or "—",
            )
            student_rows.append({
                "name": student.full_name or "—",
                "mother_name": student.mother_name or "—",
                "gender": gender_label,
                "class_name": selected_class.name,
                "phone": student.phone or "—",
                "photo_url": stored_asset_url(student.photo_path),
                "student_code": student.student_code or "—",
            })

    page_size = 40 if normal_mode else 16 if list_mode else 5
    pages = [student_rows[index:index + page_size] for index in range(0, len(student_rows), page_size)]
    male_count = sum(1 for row in student_rows if row["gender"] == "Lab")
    female_count = sum(1 for row in student_rows if row["gender"] == "Dhedig")
    shift_label = {
        "morning": "Gelin Hore",
        "afternoon": "Gelin Dambe",
    }.get((selected_class.school_shift or "").strip().lower(), "Lama cayimin") if selected_class else "Lama cayimin"
    settings = get_settings()
    school_name = settings.get("school_name") or settings.get("dashboard_title") or "Taysir International School"
    school_logo_url = stored_asset_url(settings.get("logo_path"))
    verification_filename = f"{_school_initials_for_download()} - Foomka Hubinta Xogta Ardeyga"
    if normal_mode:
        verification_filename = f"{_school_initials_for_download()} - Liiska Caadiga ah ee Ardayda"
    if selected_class:
        verification_filename += f" - {_safe_download_name_part(selected_class.name, 'Fasal')}"
    verification_filename += ".pdf"

    template_name = "admin/student_verification_class_list.html" if list_mode else "admin/student_verification.html"
    return render_template(
        template_name,
        years=years,
        levels=levels,
        classes=classes,
        selected_year=selected_year,
        selected_level=selected_level,
        selected_class=selected_class,
        selected_year_id=selected_year.id if selected_year else None,
        selected_level_id=selected_level.id if selected_level else None,
        selected_class_id=selected_class.id if selected_class else None,
        selection_complete=selection_complete,
        generate_requested=generate_requested,
        list_mode=list_mode,
        normal_mode=normal_mode,
        page_size=page_size,
        student_count=len(student_rows),
        verification_filename=verification_filename,
        pages=pages,
        total_pages=len(pages),
        male_count=male_count,
        female_count=female_count,
        shift_label=shift_label,
        school_name=school_name,
        school_logo_url=school_logo_url,
        students_management_return_url=students_management_return_url,
        generated_date=datetime.now().strftime("%d/%m/%Y"),
    )


@advanced_results_bp.route("/students/<int:student_id>/delete", methods=["POST"])
def delete_student(student_id):
    student = db.session.get(Student, student_id) or abort(404)
    requested_return_to = request.form.get("return_to")
    student_management_return_url = _safe_students_management_return(requested_return_to)
    return_year_id = student.academic_year_id
    deleted_student = {
        "name": student.full_name,
        "code": student.student_code,
    }

    try:
        report, deleted_count = purge_student(
            student_id,
            request.form.get("confirmation", "").strip(),
        )
        audit(
            "Student Deleted",
            "Permanently deleted student "
            f"{deleted_student['code']} (id {student_id}); "
            f"{deleted_count} related records removed. Audit log retained.",
        )
        db.session.commit()
    except PurgeValidationError as error:
        db.session.rollback()
        flash(str(error), "danger")
        if requested_return_to and student_management_return_url != url_for("admin_advanced_results.students_management"):
            return redirect(student_management_return_url)
        return redirect(
            url_for(
                "admin_advanced_results.students_management",
                year_id=return_year_id,
            )
        )
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Student purge failed for student_id=%s", student_id)
        flash("Student deletion failed; no database records were changed.", "danger")
        if requested_return_to and student_management_return_url != url_for("admin_advanced_results.students_management"):
            return redirect(student_management_return_url)
        return redirect(
            url_for(
                "admin_advanced_results.students_management",
                year_id=return_year_id,
            )
        )

    # Keep the successful result specific to this destructive action instead of
    # relying on a generic toast that can be missed after the list reloads.
    deleted_student["related_records"] = report["total_records"]
    session["student_deleted_notice"] = deleted_student
    if requested_return_to and student_management_return_url != url_for("admin_advanced_results.students_management"):
        return redirect(student_management_return_url)
    return redirect(
        url_for(
            "admin_advanced_results.students_management",
            year_id=return_year_id,
        )
    )


@advanced_results_bp.route("/students/<int:student_id>/data")
def student_data_json(student_id):
    """API endpoint to fetch student data as JSON for AJAX preview"""
    student = db.session.get(Student, student_id) or abort(404)
    selected_year_id = int_or_none(request.args.get("year_id")) or student.academic_year_id
    placement = resolve_student_academic_context(student, selected_year_id) if selected_year_id else None
    enrollment = placement.get("enrollment") if placement else None
    selected_year = db.session.get(AcademicYear, selected_year_id) if selected_year_id else None
    year_name = selected_year.name if placement and selected_year else None
    level_name = placement.get("level_name") if placement else None
    class_name = placement.get("class_name") if placement else ""
    section_name = placement.get("section_name") if placement else None
    
    return jsonify({
        "id": student.id,
        "student_code": student.student_code,
        "full_name": student.full_name,
        "mother_name": student.mother_name,
        "phone": student.phone,
        "gender": student.gender,
        "photo_path": student.photo_path,
        "photo_url": stored_asset_url(student.photo_path),
        "academic_year_level_id": placement.get("academic_year_level_id") if placement else None,
        "academic_year_level_name": level_name,
        "academic_year_class_id": placement.get("academic_year_class_id") if placement else None,
        "academic_year_class_name": class_name,
        "academic_section_id": placement.get("academic_section_id") if placement else None,
        "academic_section_name": section_name,
        "academic_year_id": placement.get("academic_year_id") if placement else None,
        "academic_year_name": year_name,
        "enrollment_status": enrollment.status if enrollment else ("legacy" if placement else None),
        "academic_outcome": enrollment.academic_outcome if enrollment else ("pending" if placement else None),
        "legacy_academic_level_id": student.academic_level_id,
        "legacy_academic_class_id": student.academic_class_id,
        "is_result_locked": student.is_result_locked,
        "is_active": student.is_active,
    })


@advanced_results_bp.route("/students/<int:student_id>/toggle-lock", methods=["POST"])
def toggle_student_lock(student_id):
    student = db.session.get(Student, student_id) or abort(404)
    requested_return_to = request.form.get("return_to")
    student_management_return_url = _safe_students_management_return(requested_return_to)
    if student.is_result_locked and not can("unlock_results"):
        abort(403)
    if not student.is_result_locked and not can("lock_results"):
        abort(403)
    student.is_result_locked = not student.is_result_locked
    if student.is_result_locked:
        student.lock_reason = request.form.get("lock_reason", "").strip() or "Outstanding clearance required."
        audit("Result Locking", f"Locked result for {student.student_code}")
    else:
        student.lock_reason = ""
        audit("Result Locking", f"Unlocked result for {student.student_code}")
    db.session.commit()
    flash("Result lock status updated.", "success")
    if requested_return_to and student_management_return_url != url_for("admin_advanced_results.students_management"):
        return redirect(student_management_return_url)
    enrollment = get_enrollment_for_student_year(student.id, student.academic_year_id) if student.academic_year_id else None
    return redirect(url_for(
        "admin_advanced_results.students_management",
        year_id=enrollment.academic_year_id if enrollment else student.academic_year_id,
        level_id=enrollment.academic_year_level_id if enrollment else None,
        class_id=enrollment.academic_year_class_id if enrollment else None,
        section_id=enrollment.academic_section_id if enrollment and enrollment.academic_section_id else None,
    ))


@advanced_results_bp.route("/students/import", methods=["POST"])
def import_students():
    file = request.files.get("file")
    if not file or not allowed_file(file.filename, ALLOWED_SHEETS):
        flash("Upload a valid .xlsx file.", "danger")
        return redirect(url_for("admin_advanced_results.students_management"))
    try:
        summary = process_student_import(file)
        session["import_summary"] = summary
        audit("Import Operations", f"Student import: {summary['success_count']} saved, {summary['failed_count']} failed")
        db.session.commit()

        if summary["failed_count"] == 0 and summary["success_count"] > 0:
            flash(f"✅ {summary['success_count']} students imported successfully.", "success")
        elif summary["success_count"] > 0:
            flash(f"✅ {summary['success_count']} students imported successfully. ❌ {summary['failed_count']} rows failed validation.", "warning")
        else:
            flash(f"❌ Student import failed. {summary['failed_count']} rows failed validation.", "danger")
    except Exception as ex:
        db.session.rollback()
        flash(f"Error processing student import: {str(ex)}", "danger")

    return redirect(url_for("admin_advanced_results.students_management"))


@advanced_results_bp.route("/students/import/template")
def student_import_template():
    return workbook_response(student_template(), "student_import_template.xlsx")


@advanced_results_bp.route("/result-entry/import", methods=["POST"])
def import_results():
    file = request.files.get("file")
    year_id = request.form.get("year_id") or request.args.get("year_id") or ""
    exam_id = request.form.get("exam_id") or request.args.get("exam_id") or ""
    level_id = request.form.get("level_id") or request.args.get("level_id") or ""
    class_id = request.form.get("class_id") or request.args.get("class_id") or ""
    section_id = request.form.get("section_id") or request.args.get("section_id") or ""
    ssn_exam_id = request.form.get("ssn_exam_id") or request.args.get("ssn_exam_id") or ""
    selected_year = db.session.get(AcademicYear, int_or_none(year_id))
    selected_exam = db.session.get(Exam, int_or_none(exam_id))
    selected_class = db.session.get(AcademicClass, int_or_none(class_id))

    ssn_scope, ssn_scope_error = _resolve_ssn_result_scope(
        int_or_none(ssn_exam_id),
        selected_exam,
        selected_year,
    )
    if ssn_exam_id and ssn_scope_error:
        return jsonify({"success": False, "error": ssn_scope_error}), 409

    redirect_url = url_for(
        "admin_advanced_results.result_entry",
        year_id=year_id,
        exam_id=exam_id,
        level_id=level_id,
        class_id=class_id,
        section_id=section_id,
        ssn_exam_id=ssn_exam_id,
    )

    if not file or not allowed_file(file.filename, ALLOWED_SHEETS):
        return jsonify({"success": False, "error": "Upload a valid .xlsx file."}), 400

    try:
        summary = process_result_import(
            file,
            year_id=int_or_none(year_id),
            exam_id=int_or_none(exam_id),
            level_id=int_or_none(level_id),
            class_id=int_or_none(class_id),
            section_id=int_or_none(section_id),
            allowed_student_ids=ssn_scope["student_ids"] if ssn_scope else None,
        )
        session["import_summary"] = summary
        audit("Import Operations", f"Result import: {summary['success_count']} rows saved, {summary['failed_count']} failed")
        db.session.commit()

        return jsonify({
            "success": True,
            "summary": summary,
            "result_filename": result_workbook_filename(
                selected_year,
                selected_exam,
                selected_class,
                results=True,
            ) if selected_year and selected_exam and selected_class else None,
        })
    except Exception as ex:
        db.session.rollback()
        current_app.logger.error("Result import failed with exception [%s]: %s", type(ex).__name__, str(ex), exc_info=True)
        return jsonify({
            "success": False,
            "error": f"Import Error ({type(ex).__name__}): {str(ex)}",
            "details": f"{type(ex).__name__}: {str(ex)}"
        }), 500


@advanced_results_bp.route("/result-entry/import/template")
def result_import_template():
    year_id = int_or_none(request.args.get("year_id"))
    exam_id = int_or_none(request.args.get("exam_id"))
    level_id = int_or_none(request.args.get("level_id"))
    class_id = int_or_none(request.args.get("class_id"))
    section_id = int_or_none(request.args.get("section_id"))
    ssn_exam_id = int_or_none(request.args.get("ssn_exam_id"))
    selected_year = db.session.get(AcademicYear, year_id)
    selected_exam = db.session.get(Exam, exam_id)
    ssn_scope, ssn_scope_error = _resolve_ssn_result_scope(
        ssn_exam_id,
        selected_exam,
        selected_year,
    )
    if ssn_exam_id and ssn_scope_error:
        abort(409, description=ssn_scope_error)
    wb = result_entry_import_template(
        year_id=year_id,
        exam_id=exam_id,
        level_id=level_id,
        class_id=class_id,
        section_id=section_id,
        allowed_student_ids=ssn_scope["student_ids"] if ssn_scope else None,
    )
    return workbook_response(
        wb,
        result_workbook_filename(
            selected_year,
            selected_exam,
            db.session.get(AcademicClass, class_id),
        ),
    )



@advanced_results_bp.route("/students/export")
def export_students():
    year_id = int_or_none(request.args.get("year_id"))
    level_id = int_or_none(request.args.get("level_id"))
    class_id = int_or_none(request.args.get("class_id"))
    section_id = int_or_none(request.args.get("section_id"))
    selected_year = db.session.get(AcademicYear, year_id) if year_id else AcademicYear.query.filter_by(is_current=True).first()
    if year_id and not selected_year:
        abort(404)
    students_query = (
        student_enrollment_scope_query(selected_year.id, level_id, class_id, section_id)
        if selected_year else Student.query.filter(Student.id == -1)
    )
    students = students_query.order_by(Student.full_name).all()
    enrollment_by_student = {
        item.student_id: item
        for item in StudentEnrollment.query.filter(
            StudentEnrollment.student_id.in_([student.id for student in students]) if students else StudentEnrollment.id == -1,
            StudentEnrollment.academic_year_id == selected_year.id if selected_year else StudentEnrollment.id == -1,
        ).all()
    }
    wb = Workbook()
    ws = wb.active
    ws.title = "Students"
    ws.append(["student_id", "full_name", "mother_name", "phone", "gender", "academic_level", "class", "section", "academic_year", "enrollment_status", "academic_outcome", "active"])
    for student in students:
        enrollment = enrollment_by_student.get(student.id)
        class_name = enrollment.academic_year_class.name if enrollment else (student.academic_class.name if student.academic_class else (student.school_class.name if student.school_class else ""))
        level_name = enrollment.academic_year_level.name if enrollment else (student.academic_level.name if student.academic_level else student.level or "")
        section_name = enrollment.academic_section.name if enrollment and enrollment.academic_section else (student.academic_section.name if student.academic_section else student.section or "")
        year_name = enrollment.academic_year.name if enrollment else (student.academic_year.name if student.academic_year else "")
        ws.append([
            student.student_code, student.full_name, student.mother_name, student.phone,
            student.gender or "", level_name, class_name, section_name, year_name,
            enrollment.status if enrollment else "legacy", enrollment.academic_outcome if enrollment else "pending",
            student.is_active,
        ])
    filename = f"students-{_safe_download_name_part(selected_year.name if selected_year else 'all-years', 'students')}.xlsx"
    return workbook_response(wb, filename)


def save_student_from_form(student):
    is_new = student.id is None
    previous_code = (student.student_code or "").strip() if not is_new else ""
    requested_code = request.form["student_code"].strip()
    if not requested_code:
        raise ValueError("Student ID is required.")
    if student_code_taken(requested_code, exclude_student_id=student.id):
        raise ValueError("Student ID already exists.")
    student.student_code = requested_code
    if not is_new and previous_code and previous_code.casefold() != requested_code.casefold():
        existing_alias = StudentCodeAlias.query.filter(
            func.lower(func.trim(StudentCodeAlias.old_code)) == previous_code.casefold()
        ).first()
        if existing_alias and existing_alias.student_id != student.id:
            raise ValueError("The previous Student ID is already reserved by another student.")
        if not existing_alias:
            db.session.add(
                StudentCodeAlias(
                    student_id=student.id,
                    old_code=previous_code,
                    new_code=requested_code,
                    changed_by_id=getattr(current_user, "id", None),
                )
            )
    student.full_name = request.form["full_name"].strip()
    student.mother_name = request.form.get("mother_name", "").strip()
    student.phone = normalize_student_phone(request.form.get("phone", ""))
    gender = request.form.get("gender", "").strip()
    if gender not in {"Male", "Female"}:
        raise ValueError("Please select Male or Female for the results report.")
    student.gender = gender
    student.note = request.form.get("note", "").strip()
    student.is_result_locked = bool(request.form.get("is_result_locked"))
    student.lock_reason = request.form.get("lock_reason", "").strip()
    student.is_active = bool(request.form.get("is_active"))
    if request.form.get("clear_photo") == "1":
        student.photo_path = None
    photo = request.files.get("photo")
    if photo and photo.filename:
        if not allowed_file(photo.filename, ALLOWED_PHOTOS):
            raise ValueError("Photo must be JPG, PNG, or WEBP.")
        student.photo_path = upload_image(photo, "school/students")

    if not is_new:
        # Existing placement is historical data. Never overwrite it from the
        # identity edit form; Phase 2D owns transfer/promotion changes.
        return {
            "academic_year_id": student.academic_year_id,
            "academic_year_level_id": None,
            "academic_year_class_id": None,
        }

    year_id = int_or_none(request.form.get("academic_year_id"))
    year_level_id = int_or_none(request.form.get("academic_year_level_id") or request.form.get("academic_level_id"))
    year_class_id = int_or_none(request.form.get("academic_year_class_id") or request.form.get("academic_class_id"))
    section_id = int_or_none(request.form.get("academic_section_id"))
    scope = validate_enrollment_scope(year_id, year_level_id, year_class_id, section_id)
    student.academic_year_id = scope["academic_year"].id
    apply_legacy_placement(student, scope)
    db.session.add(student)
    db.session.flush()
    create_enrollment(
        student.id,
        year_id,
        year_level_id,
        year_class_id,
        section_id,
        enrollment_source="manual",
    )
    return {
        "academic_year_id": year_id,
        "academic_year_level_id": year_level_id,
        "academic_year_class_id": year_class_id,
    }


def sync_student_legacy_class(student):
    if not student.academic_class_id:
        return
    academic_class = db.session.get(AcademicClass, student.academic_class_id)
    if not academic_class:
        return
    school_class = SchoolClass.query.filter_by(name=academic_class.name).first()
    if not school_class:
        school_class = SchoolClass(name=academic_class.name)
        db.session.add(school_class)
        db.session.flush()
    student.school_class = school_class
    student.level = academic_class.academic_level.name if academic_class.academic_level else student.level
    if student.academic_section_id:
        section = db.session.get(AcademicSection, student.academic_section_id)
        student.section = section.name if section else student.section


def map_imported_student_class(student, class_name):
    school_class = SchoolClass.query.filter_by(name=class_name).first()
    if not school_class:
        school_class = SchoolClass(name=class_name)
        db.session.add(school_class)
        db.session.flush()
    student.school_class = school_class

    academic_class = AcademicClass.query.filter_by(name=class_name).first()
    if academic_class:
        student.academic_class = academic_class
        student.academic_level = academic_class.academic_level
        student.level = academic_class.academic_level.name if academic_class.academic_level else student.level


@advanced_results_bp.route("/settings/save-labels", methods=["POST"])
def save_label_translations():
    """Save label translations"""
    default_language = request.form.get("default_language", "").strip()
    if default_language:
        setting = db.session.get(Setting, "default_language") or Setting(key="default_language")
        setting.value = default_language
        db.session.add(setting)

    new_language = request.form.get("new_language", "").strip().lower()
    if new_language:
        for label_key, _, text_value, context in RESULTS_LABEL_SEEDS:
            exists = LabelTranslation.query.filter_by(label_key=label_key, language_code=new_language).first()
            if not exists:
                db.session.add(LabelTranslation(
                    label_key=label_key,
                    language_code=new_language,
                    text_value=text_value,
                    context=context,
                ))

    for key, value in request.form.items():
        if key.startswith('label_'):
            parts = key.split('_')
            if len(parts) >= 3:
                label_key = '_'.join(parts[1:-1])
                language_code = parts[-1]
                text_value = value.strip()
                
                # Find existing translation or create new
                translation = LabelTranslation.query.filter_by(label_key=label_key, language_code=language_code).first()
                if translation:
                    translation.text_value = text_value
                else:
                    db.session.add(LabelTranslation(
                        label_key=label_key,
                        language_code=language_code,
                        text_value=text_value,
                        context='Settings'
                    ))
    
    db.session.commit()
    flash("Label translations saved successfully.", "success")
    return redirect(url_for("admin_advanced_results.results_settings"))


def result_filters():
    return {
        "q": request.args.get("q", "").strip(),
        "year_id": int_or_none(request.args.get("year_id")),
        "exam_id": int_or_none(request.args.get("exam_id")),
        "class_id": int_or_none(request.args.get("class_id")),
        "level": request.args.get("level", "").strip(),
        "section": request.args.get("section", "").strip(),
        "status": request.args.get("status", "").strip(),
    }


def result_query(filters):
    query = Result.query.join(Result.student).join(Result.exam).join(Result.subject)
    if filters["q"]:
        q = f"%{filters['q']}%"
        query = query.filter(or_(Student.student_code.like(q), Student.full_name.like(q), Subject.name.like(q)))
    if filters["year_id"]:
        query = query.filter(Exam.academic_year_id == filters["year_id"])
    if filters["exam_id"]:
        query = query.filter(Result.exam_id == filters["exam_id"])
    if filters["class_id"]:
        query = query.filter(Student.class_id == filters["class_id"])
    if filters["level"]:
        query = query.filter(Student.level == filters["level"])
    if filters["section"]:
        query = query.filter(Student.section == filters["section"])
    if filters["status"] == "Published":
        query = query.filter(Result.is_published.is_(True))
    elif filters["status"] == "Locked":
        query = query.filter(Student.is_result_locked.is_(True))
    elif filters["status"] == "Unpublished":
        query = query.filter(Result.is_published.is_(False))
    return query


def group_results(rows):
    grouped = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(list)))))
    for row in rows:
        placement = enrollment_placement_for_student(row.student, row.exam.academic_year_id) or {}
        grouped[row.exam.academic_year.name][row.exam.name][placement.get("level_name") or row.student.level or "No Level"][placement.get("class_name") or (row.student.school_class.name if row.student.school_class else "No Class")][placement.get("section_name") or row.student.section or "No Section"].append(row)
    return grouped


def build_stats(payloads, rows):
    # Use the same active/global fallback rules as every result view.
    grade_cache = load_grade_scale_cache()

    def cached_grade_for(score):
        return grade_for_from_cache(score, grade_cache)
    
    averages = [Decimal(str(payload["average"])) for payload in payloads if payload.get("subjects")]
    pass_count = sum(1 for avg in averages if cached_grade_for(float(avg)).get("is_pass"))
    subject_totals = defaultdict(list)
    for row in rows:
        placement = enrollment_placement_for_student(row.student, row.exam.academic_year_id) or {}
        display_subject = row.subject
        year_level_id = placement.get("academic_year_level_id")
        if year_level_id:
            year_subject = AcademicYearSubject.query.filter_by(
                academic_year_id=row.exam.academic_year_id,
                academic_year_level_id=year_level_id,
                legacy_subject_id=row.subject_id,
                subject_kind="exam",
                is_active=True,
            ).first()
            if year_subject:
                display_subject = next(
                    iter(scoped_legacy_subjects([year_subject])),
                    display_subject,
                )
        max_score = resolve_subject_max_score(
            display_subject,
            exam=row.exam,
            academic_year_level_id=year_level_id,
            academic_level_id=placement.get("academic_level_id"),
        )
        subject_totals[display_subject.name].append(
            round(float(Decimal(row.score) / max_score * 100), 2) if max_score else 0
        )
    subject_averages = {name: round(sum(values) / len(values), 2) for name, values in subject_totals.items() if values}
    ranked = sorted(payloads, key=lambda item: item.get("average", 0), reverse=True)
    return {
        "rows": len(rows),
        "students": len({row.student_id for row in rows}),
        "published": sum(1 for row in rows if row.is_published),
        "locked": len({row.student_id for row in rows if row.student.is_result_locked}),
        "pass_rate": round(pass_count / len(averages) * 100, 2) if averages else 0,
        "fail_rate": round((len(averages) - pass_count) / len(averages) * 100, 2) if averages else 0,
        "top_students": ranked[:5],
        "lowest_students": list(reversed(ranked[-5:])),
        "subject_averages": subject_averages,
        "exam_average": round(sum(averages) / len(averages), 2) if averages else 0,
    }


def distinct_values(column):
    return [value[0] for value in db.session.query(column).filter(column.isnot(None), column != "").distinct().order_by(column).all()]


def int_or_none(value):
    return int(value) if value and str(value).isdigit() else None


def workbook_response(workbook, filename):
    tmp = NamedTemporaryFile(delete=False, suffix=".xlsx")
    workbook.save(tmp.name)
    tmp.close()
    return send_file(
        tmp.name,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def build_dashboard_stats(exam):
    """Build statistics for the dashboard"""
    dashboard_cache = _results_dashboard_cache(exam)
    students = dashboard_cache["students"]
    total_students = len(students)

    subjects = subjects_for_scope(exam)
    total_subjects = len(subjects)
    scoped_subject_ids = (
        {subject.id for subject in subjects}
        if exam.academic_level_id or exam.academic_class_id
        else None
    )
    placement_cache = dashboard_cache["placement_cache"]
    offering_cache = dashboard_cache["offering_cache"]
    applicable_subjects = {
        student.id: _student_exam_subject_ids(
            student,
            exam,
            scoped_subject_ids=scoped_subject_ids,
            placement_cache=placement_cache,
            offering_cache=offering_cache,
        )
        for student in students
    }
    offered_subject_ids = set().union(*applicable_subjects.values()) if applicable_subjects else set()
    total_subjects = len(offered_subject_ids)
    expected_results = sum(len(subject_ids) for subject_ids in applicable_subjects.values())
    actual_results = sum(
        1 for student_id, subject_id in dashboard_cache["published_results"]
        if subject_id in applicable_subjects.get(student_id, set())
    )
    completion_percentage = round((actual_results / expected_results * 100), 2) if expected_results > 0 else 0
    
    # Get active classes
    if exam.academic_year_id:
        mapped_year_levels = year_levels(exam.academic_year_id)
        if exam.academic_level_id:
            mapped_level = next(
                (item for item in mapped_year_levels if item.legacy_level_id == exam.academic_level_id),
                None,
            )
            mapped_classes = year_classes(mapped_level.id) if mapped_level else []
            if exam.academic_class_id:
                active_classes = int(any(item.legacy_class_id == exam.academic_class_id for item in mapped_classes))
            else:
                active_classes = len(mapped_classes)
        else:
            active_classes = sum(len(year_classes(item.id)) for item in mapped_year_levels)
    elif exam.academic_class_id:
        active_classes = 1
    elif exam.academic_level_id:
        active_classes = AcademicClass.query.filter_by(academic_level_id=exam.academic_level_id, is_active=True).count()
    else:
        active_classes = AcademicClass.query.filter_by(is_active=True).count()
    
    return {
        "total_students": total_students,
        "total_subjects": total_subjects,
        "completion_percentage": completion_percentage,
        "active_classes": active_classes,
        "expected_results": expected_results,
        "actual_results": actual_results,
    }


def build_class_cards(exam, level_filter=None):
    """Build class cards for the dashboard, optionally filtered by level"""
    cards = []

    year_scope_by_level = {}
    year_scope_classes = {}
    if exam.academic_year_id:
        year_scope_by_level = {
            item.legacy_level_id: item
            for item in year_levels(exam.academic_year_id)
            if item.legacy_level_id
        }
        year_scope_classes = {
            item.legacy_class_id: item
            for scope in year_scope_by_level.values()
            for item in year_classes(scope.id)
            if item.legacy_class_id
        }
        if exam.academic_level_id and exam.academic_level_id not in year_scope_by_level:
            return []
        if exam.academic_class_id and exam.academic_class_id not in year_scope_classes:
            return []
        if exam.academic_section_id:
            exam_section = db.session.get(AcademicSection, exam.academic_section_id)
            mapped_class = year_scope_classes.get(exam.academic_class_id) if exam.academic_class_id else None
            if not exam_section or (mapped_class and mapped_class.legacy_class_id != exam_section.academic_class_id):
                return []
    
    # Determine scope based on exam configuration
    if exam.academic_section_id:
        # Single section - show section card
        section = db.session.get(AcademicSection, exam.academic_section_id)
        if section:
            cards.append(build_single_class_card(exam, section=section))
    elif exam.academic_class_id:
        # Single class - show section cards within it
        academic_class = db.session.get(AcademicClass, exam.academic_class_id)
        if academic_class:
            sections = AcademicSection.query.filter_by(academic_class_id=academic_class.id, is_active=True).all()
            for section in sections:
                cards.append(build_single_class_card(exam, section=section))
    elif exam.academic_level_id:
        # Single level - show class cards
        mapped_level = year_scope_by_level.get(exam.academic_level_id)
        classes = [
            item.legacy_class
            for item in year_classes(mapped_level.id)
            if mapped_level and item.legacy_class and item.legacy_class.is_active
        ] if mapped_level else AcademicClass.query.filter_by(academic_level_id=exam.academic_level_id, is_active=True).all()
        for cls in classes:
            cards.append(build_single_class_card(
                exam,
                academic_level=mapped_level.legacy_level if mapped_level else None,
                academic_class=cls,
            ))
    else:
        # No scope - show level cards
        if level_filter:
            # Once a level is selected, the second step must show only the
            # active classes mapped to that exact academic year-level.
            mapped_level = year_scope_by_level.get(level_filter.id)
            classes = [
                item.legacy_class
                for item in year_classes(mapped_level.id)
                if mapped_level and item.legacy_class and item.legacy_class.is_active
            ] if mapped_level else []
            for cls in classes:
                cards.append(build_single_class_card(
                    exam,
                    academic_level=level_filter.legacy_level,
                    academic_class=cls,
                ))
        else:
            year_level_options_by_id = {
                option.id: option
                for option in year_level_options(exam.academic_year_id)
            } if exam.academic_year_id else {}
            levels = [
                year_level_options_by_id.get(item.legacy_level_id)
                for item in year_scope_by_level.values()
                if year_level_options_by_id.get(item.legacy_level_id)
            ] if exam.academic_year_id else AcademicLevel.query.filter_by(is_active=True).order_by(AcademicLevel.sort_order).all()
            for level in levels:
                cards.append(build_single_class_card(exam, academic_level=level))
    
    # Apply level filter if provided
    if level_filter:
        cards = [card for card in cards if card.get('academic_level_id') == level_filter.id]
    
    return cards


def build_single_class_card(exam, academic_level=None, academic_class=None, section=None):
    """Build a single class/level/section card"""
    # Determine label based on what's provided
    if section:
        if not academic_class:
            academic_class = section.academic_class
        label = f"{academic_class.name} - {section.name}" if academic_class else section.name
        student_query = students_for_scope_query(
            academic_year_id=exam.academic_year_id,
            class_id=academic_class.id if academic_class else None,
            section_id=section.id,
        )
    elif academic_class:
        label = academic_class.name
        student_query = students_for_scope_query(
            academic_year_id=exam.academic_year_id,
            class_id=academic_class.id,
        )
    elif academic_level:
        label = academic_level.name
        student_query = students_for_scope_query(
            academic_year_id=exam.academic_year_id,
            level_id=academic_level.id,
        )
    else:
        label = "All Students"
        student_query = students_for_scope_query(exam.academic_year_id)
    
    dashboard_cache = _results_dashboard_cache(exam)
    students = student_query.all()
    student_ids = {student.id for student in students}
    student_count = len(students)

    if students:
        subjects = subjects_for_scope(
            exam,
            level_id=academic_level.id if academic_level else None,
            class_id=academic_class.id if academic_class else None,
        )
        # An unscoped level card computes each student's own class offering;
        # a class/level card stays constrained to its configured subjects.
        subject_scope_is_explicit = bool(academic_level or academic_class)
        scoped_subject_ids = {subject.id for subject in subjects} if subject_scope_is_explicit else None
        placement_cache = dashboard_cache["placement_cache"]
        offering_cache = dashboard_cache["offering_cache"]
        applicable_subjects = {
            student.id: _student_exam_subject_ids(
                student,
                exam,
                scoped_subject_ids=scoped_subject_ids,
                placement_cache=placement_cache,
                offering_cache=offering_cache,
            )
            for student in students
        }
        expected = sum(len(subject_ids) for subject_ids in applicable_subjects.values())
        actual = sum(
            1 for student_id, subject_id in dashboard_cache["published_results"]
            if student_id in student_ids
            if subject_id in applicable_subjects.get(student_id, set())
        )
        completion = round((actual / expected * 100), 2) if expected > 0 else 0
    else:
        completion = 0
    
    return {
        "label": label,
        "student_count": student_count,
        "completion_percentage": completion,
        "academic_level_id": academic_level.id if academic_level else None,
        "academic_class_id": academic_class.id if academic_class else None,
        "academic_section_id": section.id if section else None,
    }
