import secrets
import calendar
import json
import re
import threading
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from tempfile import NamedTemporaryFile
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, send_file, url_for
from flask_login import login_required
from sqlalchemy import and_, func, inspect, or_, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from . import db
from .audit import audit
from .models import AcademicClass, AcademicLevel, AcademicSection, AcademicYear, AcademicYearClass, AcademicYearLevel, Exam, IdCardIssue, SchoolClass, Setting, Student, StudentEnrollment
from .permissions import enforce_endpoint_permission
from .enrollment_service import EnrollmentValidationError, resolve_student_placements, student_enrollment_legacy_scope_query, student_enrollment_scope_query
from .services import get_settings
from .verification import id_card_qr_payload, temporary_card_qr_payload
from .ssn_exam_models import SsnCandidateCoreMap, SsnCoreIntegration, SsnExamCandidate, SsnJointExam, SsnSchool
from .ssn_exam_service import default_ssn_exam_with_integration
from .workspace_context import WORKSPACE_SSN, current_workspace

id_cards_bp = Blueprint("admin_id_cards", __name__)
SCHOOL_TIMEZONE = ZoneInfo("Africa/Mogadishu")
_ENGLISH_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_ID_CARD_SCHEMA_LOCK = threading.Lock()
_ID_CARD_SCHEMA_READY = False


def _ensure_id_card_schema():
    """Repair additive ID-card columns before any admin query uses the model.

    Some older production databases recorded the ID-card migrations while the
    table was still missing columns added later.  A normal migration on startup
    should repair that state, but this request-time guard keeps the admin page
    recoverable even when a deployment runs with a different start command.
    All additions are nullable and additive; no existing rows are rewritten.
    """
    global _ID_CARD_SCHEMA_READY
    if _ID_CARD_SCHEMA_READY:
        return

    with _ID_CARD_SCHEMA_LOCK:
        if _ID_CARD_SCHEMA_READY:
            return
        with db.engine.begin() as connection:
            inspector = inspect(connection)
            if not inspector.has_table(IdCardIssue.__tablename__):
                IdCardIssue.__table__.create(bind=connection, checkfirst=True)
                inspector = inspect(connection)

            existing = {
                column["name"]
                for column in inspector.get_columns(IdCardIssue.__tablename__)
            }
            # These are deliberately nullable for legacy rows.  The ORM still
            # validates new ID-card records, while old records remain readable.
            missing_columns = {
                "token": "VARCHAR(120)",
                "student_id": "INTEGER",
                "academic_year_id": "INTEGER",
                "exam_id": "INTEGER",
                "issue_date": "DATE",
                "expiry_date": "DATE",
                "created_at": "TIMESTAMP",
                "updated_at": "TIMESTAMP",
                "valid_from_at": "TIMESTAMP",
                "expires_at": "TIMESTAMP",
                "status": "VARCHAR(20)",
                "template_name": "VARCHAR(80)",
            }
            table_name = IdCardIssue.__tablename__
            for name, sql_type in missing_columns.items():
                if name not in existing:
                    connection.execute(text(
                        f"ALTER TABLE {table_name} ADD COLUMN {name} {sql_type}"
                    ))
                    existing.add(name)
        _ID_CARD_SCHEMA_READY = True


def school_today():
    """Return today's date using the school's local EAT calendar."""
    return datetime.now(SCHOOL_TIMEZONE).date()


def school_now():
    return datetime.now(SCHOOL_TIMEZONE)


def format_temporary_card_date(value):
    parsed = value if isinstance(value, date) else date.fromisoformat(str(value)[:10])
    return f"{_ENGLISH_MONTHS[parsed.month - 1]} {parsed.day:02d}, {parsed.year}"


def parse_school_datetime(value):
    """Parse a datetime-local value as EAT, accepting an explicit offset too."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=SCHOOL_TIMEZONE)
    return parsed.astimezone(SCHOOL_TIMEZONE)


def db_utc_datetime(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def school_datetime(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(SCHOOL_TIMEZONE)


def format_issue_validity(issue, field):
    value = issue.valid_from_at if field == "from" else issue.expires_at
    if value:
        return school_datetime(value).strftime("%d/%m/%Y · %I:%M %p EAT")
    value = issue.issue_date if field == "from" else issue.expiry_date
    return value.strftime("%d/%m/%Y") if value else "-"

ID_CARD_TEMPLATES = {
    "classic": {"primary": "#002060", "accent": "#007bff", "background": "#ffffff", "font": "Segoe UI", "border": "solid", "rounded": "on"},
    "modern": {"primary": "#0f766e", "accent": "#14b8a6", "background": "#f8fffd", "font": "Segoe UI", "border": "minimal", "rounded": "on"},
    "premium": {"primary": "#111827", "accent": "#d4af37", "background": "#fffdf5", "font": "Georgia", "border": "double", "rounded": "on"},
    "minimal": {"primary": "#334155", "accent": "#64748b", "background": "#ffffff", "font": "Arial", "border": "minimal", "rounded": "off"},
    "executive": {"primary": "#312e81", "accent": "#7c3aed", "background": "#fbfaff", "font": "Tahoma", "border": "solid", "rounded": "on"},
}

ID_CARD_SORT_ORDERS = {
    "name_asc", "name_desc", "id_asc", "id_desc",
    "level_asc", "level_desc", "class_asc", "class_desc",
    "section_asc", "section_desc",
}


def _natural_roster_sort_key(value):
    return tuple(
        (1, int(part)) if part.isdigit() else (0, part.casefold())
        for part in re.split(r"(\d+)", str(value or ""))
    )


def _sort_id_card_roster(students, placements, sort_order, levels, classes, sections):
    descending = sort_order.endswith("_desc")
    field = sort_order.rsplit("_", 1)[0]
    levels_by_id = {item.id: item for item in levels}
    classes_by_id = {item.id: item for item in classes}
    sections_by_id = {item.id: item for item in sections}

    def rank(item, name):
        if not item:
            return (0, _natural_roster_sort_key(name))
        return (item.sort_order or 0, _natural_roster_sort_key(name or item.name))

    def key(student):
        placement = placements.get(student.id, {})
        level_name = placement.get("level_name") or ""
        class_name = placement.get("class_name") or ""
        section_name = placement.get("section_name") or ""
        level_rank = rank(levels_by_id.get(placement.get("academic_year_level_id")), level_name)
        class_rank = rank(classes_by_id.get(placement.get("academic_year_class_id")), class_name)
        section_rank = rank(sections_by_id.get(placement.get("academic_section_id")), section_name)

        if field == "name":
            return (_natural_roster_sort_key(student.full_name), _natural_roster_sort_key(student.student_code), student.id)
        if field == "id":
            return (_natural_roster_sort_key(student.student_code), student.id)
        if field == "level":
            return (level_rank, class_rank, section_rank, student.id)
        if field == "class":
            return (class_rank, level_rank, section_rank, student.id)
        return (section_rank, class_rank, level_rank, student.id)

    missing_sections = []
    sortable = students
    if field == "section":
        sortable = []
        for student in students:
            if not (placements.get(student.id, {}).get("section_name") or "").strip():
                missing_sections.append(student)
            else:
                sortable.append(student)
    sortable.sort(key=key, reverse=descending)
    return sortable + missing_sections


@id_cards_bp.before_request
@login_required
def require_login():
    enforce_endpoint_permission()
    _ensure_id_card_schema()


@id_cards_bp.route("/", methods=["GET", "POST"])
def dashboard():
    if request.method == "POST":
        if request.form.get("action") == "save_validity":
            validity_mode = request.form.get("id_card_validity_mode", "months").strip().lower()
            if validity_mode not in {"months", "range"}:
                flash("Dooro hab ansaxnimo oo sax ah.", "danger")
                return _redirect_to_id_card_dashboard_preserving_scope()

            values = {"id_card_validity_mode": validity_mode}
            if validity_mode == "months":
                raw_issue_months = request.form.get("id_card_issue_months", "").strip()
                try:
                    issue_months = int(raw_issue_months)
                except (TypeError, ValueError):
                    issue_months = 0
                if not 1 <= issue_months <= 120:
                    flash("Muddada ansaxnimadu waa inay u dhexaysaa 1 ilaa 120 bilood.", "danger")
                    return _redirect_to_id_card_dashboard_preserving_scope()
                values["id_card_issue_months"] = str(issue_months)
                audit_message = f"ID card validity set to {issue_months} months"
            else:
                valid_from = parse_school_datetime(request.form.get("id_card_valid_from_local"))
                valid_until = parse_school_datetime(request.form.get("id_card_valid_until_local"))
                if not valid_from or not valid_until:
                    flash("Geli taariikhda iyo saacadda bilowga iyo dhammaadka.", "danger")
                    return _redirect_to_id_card_dashboard_preserving_scope()
                if valid_from >= valid_until:
                    flash("Waqtiga bilowgu waa inuu ka horreeyaa waqtiga dhammaadka.", "danger")
                    return _redirect_to_id_card_dashboard_preserving_scope()
                if valid_until <= school_now():
                    flash("Waqtiga dhammaadku waa inuu mustaqbalka ku jiraa.", "danger")
                    return _redirect_to_id_card_dashboard_preserving_scope()
                values["id_card_valid_from_local"] = valid_from.strftime("%Y-%m-%dT%H:%M")
                values["id_card_valid_until_local"] = valid_until.strftime("%Y-%m-%dT%H:%M")
                audit_message = "ID card validity set to a custom EAT date-time range"

            for key, value in values.items():
                setting = db.session.get(Setting, key) or Setting(key=key)
                setting.value = value
                db.session.add(setting)
            audit("Settings Changes", audit_message)
            db.session.commit()
            g.pop("_sultaan_settings", None)
            flash("Muddada ansaxnimada waa la kaydiyey.", "success")
            return _redirect_to_id_card_dashboard_preserving_scope()

        template_name = request.form.get("template_name", "").strip().lower()
        if request.form.get("action") == "apply_template" and template_name in ID_CARD_TEMPLATES:
            apply_template(template_name)
            audit("Settings Changes", f"Applied ID card template {template_name}")
            db.session.commit()
            flash(f"{template_name.title()} template applied.", "success")
            return _redirect_to_id_card_dashboard_preserving_scope()
        editable_keys = [
            "id_card_size", "id_card_orientation", "id_card_background", "id_card_primary_color",
            "id_card_accent_color", "id_card_font_family", "id_card_border_style", "id_card_rounded_corners",
            "id_card_template", "id_card_logo_position", "id_card_photo_position", "id_card_qr_position",
            "id_card_icon_style", "id_card_label_style", "id_card_spacing", "id_card_print_margin",
            "id_card_show_barcode", "id_card_footer", "id_card_watermark",
            "id_card_office_signature", "id_card_stamp_text", "id_card_found_contact_text", "id_card_exam_type",
            "id_card_header_text", "id_card_signature_text",
        ]
        for key in editable_keys:
            setting = db.session.get(Setting, key) or Setting(key=key)
            setting.value = request.form.get(key, "").strip()
            db.session.add(setting)
        audit("Settings Changes", "Updated ID card designer settings")
        db.session.commit()
        flash("ID card designer saved.", "success")
        return _redirect_to_id_card_dashboard_preserving_scope()

    filters = card_filters()
    ssn_scope = resolve_ssn_id_card_scope(filters)
    if ssn_scope and ssn_scope.get("valid"):
        # The official ID-card page follows the SSN exam's linked core exam;
        # the admin cannot accidentally switch it to another Taysiir exam.
        filters["year_id"] = ssn_scope["core_exam"].academic_year_id
        filters["exam_id"] = ssn_scope["core_exam"].id
        exams = [ssn_scope["core_exam"]]
    elif ssn_scope:
        exams = []
    else:
        exams = (
            Exam.query
            .join(AcademicYear, AcademicYear.id == Exam.academic_year_id)
            .filter(Exam.is_active.is_(True))
            .order_by(AcademicYear.name.desc(), Exam.sort_order, Exam.name, Exam.id)
            .all()
        )
    selected_exam = db.session.get(Exam, filters["exam_id"]) if filters["exam_id"] else None
    if ssn_scope and not ssn_scope.get("valid"):
        selected_exam = None
    if selected_exam and (
        not selected_exam.is_active
        or (filters["year_id"] and selected_exam.academic_year_id != filters["year_id"])
    ):
        selected_exam = None

    scope_filters = dict(filters)
    option_filters = dict(filters)
    sort_order = request.args.get("sort", "name_asc").strip().lower()
    if sort_order not in ID_CARD_SORT_ORDERS:
        sort_order = "name_asc"
    if selected_exam and not (ssn_scope and not ssn_scope.get("valid")):
        scope_filters["year_id"] = selected_exam.academic_year_id
        if ssn_scope and ssn_scope.get("valid") and filters.get("ssn_class_ids"):
            scope_filters["academic_year_class_id"] = filters["ssn_class_ids"]
        option_filters["year_id"] = selected_exam.academic_year_id
        student_query = filter_students_for_exam(
            filtered_students(
                scope_filters,
                include_ssn_mapped=bool(ssn_scope and ssn_scope.get("valid")),
            ),
            selected_exam,
        )
        if ssn_scope and ssn_scope.get("valid"):
            scoped_student_ids = set(ssn_scope["student_ids"])
            if filters.get("ssn_school_id"):
                scoped_student_ids &= set(
                    ssn_scope.get("school_student_ids", {}).get(str(filters["ssn_school_id"]), ())
                )
            student_query = student_query.filter(Student.id.in_(scoped_student_ids))
        students = student_query.order_by(Student.full_name, Student.id).limit(500).all()
    else:
        students = []
    placements_by_scope = resolve_student_placements(
        (student, selected_exam.academic_year_id)
        for student in students
    ) if selected_exam else {}
    student_placements = {
        student.id: placements_by_scope.get((student.id, selected_exam.academic_year_id), {})
        for student in students
    } if selected_exam else {}
    students = [student for student in students if student_placements.get(student.id)]
    if selected_exam and students:
        roster_levels = AcademicYearLevel.query.filter_by(
            academic_year_id=selected_exam.academic_year_id,
        ).all()
        roster_classes = (
            AcademicYearClass.query
            .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
            .filter(AcademicYearLevel.academic_year_id == selected_exam.academic_year_id)
            .all()
        )
        legacy_class_ids = [item.legacy_class_id for item in roster_classes if item.legacy_class_id]
        roster_sections = (
            AcademicSection.query.filter(AcademicSection.academic_class_id.in_(legacy_class_ids)).all()
            if legacy_class_ids else []
        )
        students = _sort_id_card_roster(
            students,
            student_placements,
            sort_order,
            roster_levels,
            roster_classes,
            roster_sections,
        )
    if ssn_scope and ssn_scope.get("valid") and selected_exam:
        ssn_filter_options = ssn_id_card_filter_options(
            ssn_scope,
            selected_exam.academic_year_id,
        )
    else:
        ssn_filter_options = None
    settings = get_settings()
    issue_query = IdCardIssue.query.options(
        joinedload(IdCardIssue.student), joinedload(IdCardIssue.exam)
    )
    if ssn_scope:
        if ssn_scope.get("valid"):
            issue_query = issue_query.filter(
                IdCardIssue.exam_id == ssn_scope["core_exam"].id,
                IdCardIssue.student_id.in_(ssn_scope["student_ids"]),
            )
        else:
            issue_query = issue_query.filter(IdCardIssue.id == -1)
    issues = issue_query.order_by(IdCardIssue.updated_at.desc()).limit(200).all()
    issue_dates_changed = sync_issue_dates(issues, settings=settings)
    if issue_dates_changed:
        db.session.commit()
    try:
        validity = configured_issue_validity(settings)
    except EnrollmentValidationError:
        validity = None
    if validity and validity["mode"] == "range" and validity["until"] <= school_now():
        _flash_id_card_center_notice(
            "id-card-expired",
            "Muddada kaadhadhku way dhammaatay",
            "Muddada gaarka ah ee kaadhadhka aqoonsigu way dhammaatay. Cusboonaysii taariikhda iyo saacadda ka hor intaadan hawlgelin kaadhadh cusub.",
            name="Dejinta kaadhadhka aqoonsiga",
            notice_key=f"admin-id-card-validity-expired:{validity['until'].isoformat()}",
        )
    issue_placements_by_scope = resolve_student_placements(
        (issue.student, issue.academic_year_id)
        for issue in issues
        if issue.student
    )
    issue_placements = {
        issue.id: issue_placements_by_scope.get((issue.student_id, issue.academic_year_id), {})
        for issue in issues
    }
    issue_statuses = {issue.id: effective_issue_status(issue) for issue in issues}
    issue_validity_labels = {
        issue.id: {
            "start": format_issue_validity(issue, "from"),
            "end": format_issue_validity(issue, "until"),
        }
        for issue in issues
    }
    return render_template(
        "admin/id_cards.html",
        settings=settings,
        students=students,
        student_placements=student_placements,
        issues=issues,
        issue_placements=issue_placements,
        issue_statuses=issue_statuses,
        issue_validity_labels=issue_validity_labels,
        filters=filters,
        selected_exam=selected_exam,
        classes=ssn_filter_options["classes"] if ssn_filter_options else filter_class_options(option_filters),
        years=AcademicYear.query.order_by(AcademicYear.name.desc()).all(),
        levels=ssn_filter_options["levels"] if ssn_filter_options else filter_level_options(option_filters),
        sections=ssn_filter_options["sections"] if ssn_filter_options else filter_section_options(option_filters),
        exams=exams,
        templates=ID_CARD_TEMPLATES,
        sort_order=sort_order,
        ssn_scope=ssn_scope,
        ssn_exam=ssn_scope.get("ssn_exam") if ssn_scope else None,
        ssn_schools=ssn_scope.get("schools", []) if ssn_scope and ssn_scope.get("valid") else [],
        ssn_candidate_by_student=ssn_scope.get("candidate_by_student", {}) if ssn_scope else {},
    )


def apply_template(template_name):
    preset = ID_CARD_TEMPLATES[template_name]
    values = {
        "id_card_template": template_name,
        "id_card_primary_color": preset["primary"],
        "id_card_accent_color": preset["accent"],
        "id_card_background": preset["background"],
        "id_card_font_family": preset["font"],
        "id_card_border_style": preset["border"],
        "id_card_rounded_corners": preset["rounded"],
    }
    for key, value in values.items():
        setting = db.session.get(Setting, key) or Setting(key=key)
        setting.value = value
        db.session.add(setting)


@id_cards_bp.route("/appointment-letter/<int:student_id>", methods=["GET"])
def appointment_letter(student_id):
    """Render the A4 temporary exam-permission pledge from the ID-card area."""
    student = db.session.get(Student, student_id) or abort(404)
    school = getattr(g, "active_school", None)
    school_id = getattr(school, "id", None)
    student_school_id = getattr(student, "school_id", None)
    if school_id and student_school_id and student_school_id != school_id:
        abort(404)

    year_id = int_or_none(request.args.get("year_id")) or student.academic_year_id
    academic_year = db.session.get(AcademicYear, year_id) if year_id else None
    if not academic_year:
        academic_year = AcademicYear.query.filter_by(is_current=True).first()
    academic_year_school_id = getattr(academic_year, "school_id", None)
    if school_id and academic_year_school_id and academic_year_school_id != school_id:
        abort(404)

    exams = []
    selected_exam = None
    if academic_year:
        exam_query = Exam.query.filter(
            Exam.academic_year_id == academic_year.id,
            Exam.is_active.is_(True),
        )
        exam_school_column = getattr(Exam, "school_id", None)
        if school_id and exam_school_column is not None:
            exam_query = exam_query.filter(or_(exam_school_column == school_id, exam_school_column.is_(None)))
        exams = exam_query.order_by(Exam.sort_order.asc(), Exam.name.asc(), Exam.id.asc()).all()
        exam_id = int_or_none(request.args.get("exam_id"))
        selected_exam = next((exam for exam in exams if exam.id == exam_id), None)

    placement = {}
    if academic_year:
        placement = resolve_student_placements([(student, academic_year.id)]).get(
            (student.id, academic_year.id), {}
        )
    finance_available = False
    statement = {
        "invoices": [],
        "payments": [],
        "total_billed": 0,
        "total_received": 0,
        "balance": 0,
    }
    outstanding_invoices = [row for row in statement["invoices"] if row["balance"] > 0]
    invoice_numbers = ", ".join(
        str(row["invoice"].invoice_number)
        for row in statement.get("invoices", [])
        if getattr(row.get("invoice"), "invoice_number", None)
    )

    receipt_numbers = ", ".join(
        str(payment.receipt_number)
        for payment in statement.get("payments", [])
        if getattr(payment, "receipt_number", None)
    )
    due_date = next(
        (
            row["invoice"].due_date.isoformat()
            for row in outstanding_invoices
            if getattr(row.get("invoice"), "due_date", None)
        ),
        "",
    )
    class_level_label = " / ".join(
        value for value in (placement.get("class_name"), placement.get("level_name")) if value
    )
    class_level_label = class_level_label or student.level or student.section or "-"
    class_shift = getattr(getattr(placement.get("enrollment"), "academic_year_class", None), "school_shift", "")
    shift_label = {"morning": "Gelin Hore", "afternoon": "Gelin Dambe"}.get(class_shift, "")
    settings = get_settings()
    return render_template(
        "admin/id_card_appointment_letter.html",
        school=school,
        settings=settings,
        student=student,
        academic_year=academic_year,
        exams=exams,
        selected_exam=selected_exam,
        placement=placement,
        statement=statement,
        outstanding_invoices=outstanding_invoices,
        finance_available=finance_available,
        today=request.args.get("appointment_date") or school_today().isoformat(),
        promise_date=request.args.get("promise_date") or due_date,
        exam_date=request.args.get("exam_date", ""),
        invoice_numbers=invoice_numbers,
        receipt_numbers=receipt_numbers or invoice_numbers,
        currency=(statement.get("invoices") or [{}])[0].get("invoice").currency if statement.get("invoices") else "USD",
        class_level_label=class_level_label,
        shift_label=shift_label,
        installment_amount=request.args.get("installment_amount", ""),
        parent_name=request.args.get("parent_name") or student.mother_name or "",
        parent_phone=request.args.get("parent_phone") or student.phone or "",
        reason=request.args.get("reason") or "Arrin maaliyadeed",
    )


@id_cards_bp.route("/temporary-card/<int:student_id>", methods=["GET"])
def temporary_card(student_id):
    """Render the printable temporary replacement card for a lost ID card."""
    student = db.session.get(Student, student_id) or abort(404)
    school = getattr(g, "active_school", None)
    school_id = getattr(school, "id", None)
    student_school_id = getattr(student, "school_id", None)
    if school_id and student_school_id and student_school_id != school_id:
        abort(404)

    year_id = int_or_none(request.args.get("year_id")) or student.academic_year_id
    academic_year = db.session.get(AcademicYear, year_id) if year_id else None
    if not academic_year:
        academic_year = AcademicYear.query.filter_by(is_current=True).first()
    if not academic_year:
        abort(404)
    academic_year_school_id = getattr(academic_year, "school_id", None)
    if school_id and academic_year_school_id and academic_year_school_id != school_id:
        abort(404)

    exam_id = int_or_none(request.args.get("exam_id"))
    selected_exam = db.session.get(Exam, exam_id) if exam_id else None
    if selected_exam and (
        not selected_exam.is_active
        or selected_exam.academic_year_id != academic_year.id
        or (
            school_id
            and getattr(selected_exam, "school_id", None) not in (None, school_id)
        )
    ):
        selected_exam = None

    placement = resolve_student_placements([(student, academic_year.id)]).get(
        (student.id, academic_year.id), {}
    )
    class_level_label = " / ".join(
        value for value in (placement.get("class_name"), placement.get("level_name")) if value
    ) or student.level or student.section or "-"
    class_shift = getattr(
        getattr(placement.get("enrollment"), "academic_year_class", None),
        "school_shift",
        "",
    )
    shift_label = {
        "morning": "Subax / Gelin Hore",
        "afternoon": "Galab / Gelin Dambe",
    }.get(class_shift, "Aan la cayimin")
    issue_date = request.args.get("issue_date") or school_today().isoformat()
    try:
        issue_date = date.fromisoformat(issue_date).isoformat()
    except (TypeError, ValueError):
        issue_date = school_today().isoformat()
    issue_at_value = request.args.get("issue_at")
    try:
        issue_at = datetime.fromisoformat(issue_at_value) if issue_at_value else school_now()
    except (TypeError, ValueError):
        issue_at = school_now()
    if issue_at.tzinfo is None:
        issue_at = issue_at.replace(tzinfo=SCHOOL_TIMEZONE)
    else:
        issue_at = issue_at.astimezone(SCHOOL_TIMEZONE)
    valid_until = request.args.get("valid_until") or (
        school_today() + timedelta(days=14)
    ).isoformat()
    try:
        valid_until = date.fromisoformat(valid_until).isoformat()
    except (TypeError, ValueError):
        valid_until = (school_today() + timedelta(days=14)).isoformat()
    issue_date_label = (
        f"{format_temporary_card_date(issue_at.date())} · {issue_at.strftime('%I:%M:%S %p')}"
    )
    valid_until_label = format_temporary_card_date(valid_until)
    settings = get_settings()
    school_display_name = (
        settings.get("school_name_so")
        or settings.get("school_name")
        or getattr(school, "name", None)
        or "DUGSIYADA CAALAMIGA AH EE TAYSIIR (TIS)"
    )
    logo_path = settings.get("logo_path") or settings.get("admin_logo_path")
    temporary_number = (
        request.args.get("number")
        or f"TMP-{student.student_code or student.id}-{issue_date.replace('-', '')}"
    )
    temporary_qr = temporary_card_qr_payload(
        student=student,
        academic_year_id=academic_year.id,
        exam_id=selected_exam.id if selected_exam else None,
        temporary_number=temporary_number,
        issue_date=issue_date,
        valid_until=valid_until,
    )
    return render_template(
        "admin/id_card_temporary.html",
        school=school,
        settings=settings,
        student=student,
        academic_year=academic_year,
        selected_exam=selected_exam,
        placement=placement,
        class_level_label=class_level_label,
        shift_label=shift_label,
        issue_date=issue_date,
        issue_date_label=issue_date_label,
        valid_until=valid_until,
        valid_until_label=valid_until_label,
        temporary_number=temporary_number,
        temporary_qr=temporary_qr,
        school_display_name=school_display_name,
        logo_path=logo_path,
    )
@id_cards_bp.route("/generate/<int:student_id>", methods=["POST"])
def generate(student_id):
    student = db.session.get(Student, student_id) or abort(404)
    academic_year_id = int_or_none(request.form.get("academic_year_id"))
    exam_id = int_or_none(request.form.get("exam_id"))
    ssn_exam_id = int_or_none(request.form.get("ssn_exam_id"))
    if ssn_exam_id:
        try:
            ssn_scope = resolve_ssn_id_card_scope(
                {"ssn_exam_id": ssn_exam_id, "exam_id": exam_id, "year_id": academic_year_id},
                strict=True,
            )
        except EnrollmentValidationError as exc:
            _flash_id_card_center_notice("id-card-error", "SSN kaadhka lama diyaarin", str(exc), "SSN official ID cards")
            return _redirect_to_posted_id_card_filters()
        if student.id not in ssn_scope["student_ids"]:
            _flash_id_card_center_notice(
                "id-card-error",
                "SSN kaadhka lama diyaarin",
                "Ardaygani kuma jiro SSN exam-kan ama wali core roster looma diyaarin.",
                "SSN official ID cards",
            )
            return _redirect_to_posted_id_card_filters()
    try:
        issue = get_or_create_issue(student, academic_year_id=academic_year_id, exam_id=exam_id)
    except EnrollmentValidationError as exc:
        db.session.rollback()
        _flash_id_card_center_notice(
            "id-card-error",
            "Kaadhka lama diyaarin",
            str(exc),
            f"Ardayga · {student.student_code}",
        )
        return redirect(url_for("admin_id_cards.dashboard"))
    audit("ID Card Operations", f"Generated ID card for {student.student_code}")
    db.session.commit()
    _flash_id_card_center_notice(
        "id-card-success",
        "Kaadhka waa la diyaariyey",
        "Kaadhka ardayga si guul leh ayaa loo sameeyey. Hadda waad daabacan kartaa ama waad hubin kartaa.",
        f"Ardayga · {student.student_code}",
    )
    return redirect(url_for("admin_id_cards.print_cards", issue_ids=issue.id, ssn_exam_id=ssn_exam_id or ""))


@id_cards_bp.route("/bulk-generate", methods=["POST"])
def bulk_generate():
    scope = request.form.get("scope", "selected")
    single_student_id = int_or_none(request.form.get("single_student_id"))
    requested_ids = list(dict.fromkeys(
        int(value) for value in request.form.getlist("student_ids") if value.isdigit()
    ))
    academic_year_id = int_or_none(request.form.get("academic_year_id"))
    exam_id = int_or_none(request.form.get("exam_id"))
    ssn_exam_id = int_or_none(request.form.get("ssn_exam_id"))
    exam = db.session.get(Exam, exam_id) if exam_id else None
    if not exam or not exam.is_active or exam.academic_year_id != academic_year_id:
        _flash_id_card_center_notice(
            "id-card-error",
            "Kaadhadh lama diyaarin",
            "Dooro nooca imtixaanka firfircoon oo sannad-dugsiyeedkiisa la jaanqaadaya.",
            "Exam Type iyo sannad-dugsiyeed",
        )
        return _redirect_to_posted_id_card_filters()

    ssn_scope = None
    if ssn_exam_id:
        try:
            ssn_scope = resolve_ssn_id_card_scope(
                {"ssn_exam_id": ssn_exam_id, "exam_id": exam_id, "year_id": academic_year_id},
                strict=True,
            )
        except EnrollmentValidationError as exc:
            _flash_id_card_center_notice("id-card-error", "SSN kaadhadh lama diyaarin", str(exc), "SSN official ID cards")
            return _redirect_to_posted_id_card_filters()

    scope_filters = {
        "q": request.form.get("q", "").strip(),
        "class_id": None,
        "academic_year_class_id": int_list(
            request.form.getlist("ssn_class_id") if ssn_scope and ssn_scope.get("valid")
            else request.form.getlist("academic_year_class_id")
        ),
        "year_id": academic_year_id,
        "level": request.form.get("level", "").strip(),
        "section": request.form.get("section", "").strip(),
    }
    eligible_query = filter_students_for_exam(
        filtered_students(scope_filters, include_ssn_mapped=bool(ssn_scope and ssn_scope.get("valid"))),
        exam,
    )
    if ssn_scope:
        scoped_student_ids = set(ssn_scope["student_ids"])
        ssn_school_id = int_or_none(request.form.get("ssn_school_id"))
        if ssn_school_id:
            scoped_student_ids &= set(ssn_scope.get("school_student_ids", {}).get(str(ssn_school_id), ()))
        eligible_query = eligible_query.filter(Student.id.in_(scoped_student_ids))

    if single_student_id:
        ids = [single_student_id] if eligible_query.filter(Student.id == single_student_id).first() else []
    elif scope == "filtered":
        ids = [student_id for student_id, in eligible_query.with_entities(Student.id).order_by(Student.full_name, Student.id).all()]
    else:
        eligible_ids = {
            student_id
            for student_id, in eligible_query
            .filter(Student.id.in_(requested_ids))
            .with_entities(Student.id)
            .all()
        } if requested_ids else set()
        ids = [student_id for student_id in requested_ids if student_id in eligible_ids]

    if not ids:
        _flash_id_card_center_notice(
            "id-card-error",
            "Arday lama helin",
            "Hubi filters-ka ama dooro ardayda ka hor intaadan Generate taaban.",
            "Liiska ardayda",
        )
        return _redirect_to_posted_id_card_filters()

    students_by_id = {
        student.id: student
        for student in Student.query.filter(Student.id.in_(ids)).all()
    }
    issue_ids = []
    skipped_reasons = []
    for student_id in ids:
        student = students_by_id[student_id]
        try:
            issue_ids.append(get_or_create_issue(student, academic_year_id=academic_year_id, exam_id=exam_id).id)
        except EnrollmentValidationError as exc:
            skipped_reasons.append(str(exc))

    if not issue_ids:
        db.session.rollback()
        _flash_id_card_center_notice(
            "id-card-error",
            "Kaadh lama hawlgelin",
            (
                f"{_id_card_generation_skip_message(0, skipped_reasons)} "
                f"Sababta: {'; '.join(dict.fromkeys(skipped_reasons))}."
                if skipped_reasons else "Xogta kaadhka lama diyaarin."
            ),
            "Muddada ama xogta kaadhka",
        )
        return _redirect_to_posted_id_card_filters()

    operation = "Generated ID card" if single_student_id else f"Bulk generated {len(issue_ids)} ID cards"
    audit("ID Card Operations", f"{operation} for {len(issue_ids)} student(s) using exam {exam.id}")
    db.session.commit()
    if skipped_reasons:
        _flash_id_card_center_notice(
            "id-card-warning",
            "Qaar ka mid ah kaadhadhka waa la booday",
            _id_card_generation_skip_message(len(issue_ids), skipped_reasons),
            f"{len(issue_ids)} kaadh ayaa la diyaariyey",
        )
    else:
        _flash_id_card_center_notice(
            "id-card-success",
            "Kaadhadhka waa la diyaariyey",
            f"Waxaa si guul leh loo sameeyey {len(issue_ids)} kaadh. Hadda waad daabacan kadhaa!.",
            f"{len(issue_ids)} kaadh",
        )
    return_filters = {
        "ssn_exam_id": ssn_exam_id or "",
        "back_q": request.form.get("q", "").strip(),
        "back_year_id": request.form.get("return_year_id", ""),
        "back_exam_id": request.form.get("return_exam_id", ""),
        "back_level": request.form.get("level", "").strip(),
        "back_class_id": request.form.getlist("academic_year_class_id"),
        "back_section": request.form.get("section", "").strip(),
        "back_sort": request.form.get("sort", "name_asc"),
        "back_ssn_exam_id": ssn_exam_id or "",
    }
    return redirect(url_for(
        "admin_id_cards.print_cards",
        issue_ids=",".join(str(i) for i in issue_ids),
        **return_filters,
    ))


def _redirect_to_id_card_dashboard_preserving_scope():
    """Return settings saves to the active SSN ID-card workspace when present."""
    ssn_exam_id = request.form.get("ssn_exam_id", "").strip()
    args = {"ssn_exam_id": ssn_exam_id} if ssn_exam_id else {}
    return redirect(url_for("admin_id_cards.dashboard", **args))


def _redirect_to_posted_id_card_filters():
    """Return failed generation attempts to the exact roster filter context."""
    return redirect(url_for(
        "admin_id_cards.dashboard",
        q=request.form.get("q", "").strip(),
        year_id=request.form.get("return_year_id") or request.form.get("academic_year_id", ""),
        exam_id=request.form.get("return_exam_id") or request.form.get("exam_id", ""),
        level=request.form.get("level", "").strip(),
        academic_year_class_id=request.form.getlist("academic_year_class_id"),
        section=request.form.get("section", "").strip(),
        sort=request.form.get("sort", "name_asc"),
        ssn_exam_id=request.form.get("ssn_exam_id", ""),
    ))


def _id_card_generation_skip_message(generated_count, reasons):
    blocked_count = sum("xannib" in reason.lower() for reason in reasons)
    review_count = len(reasons) - blocked_count
    details = []
    if blocked_count:
        details.append(f"{blocked_count} kaadh xanniban")
    if review_count:
        details.append(f"{review_count} arday oo xogtooda u baahan hubin")
    detail_text = "; ".join(details)
    if generated_count:
        return f"Waxaa la diyaariyey {generated_count} kaadh. {len(reasons)} arday waa laga booday: {detail_text}."
    return f"Kaadh lama hawlgelin. {len(reasons)} arday waa laga booday: {detail_text}. Filters-ka waa la ilaaliyey."


def _flash_id_card_center_notice(
    notice_type,
    title,
    message,
    name="Kaadhadhka aqoonsiga",
    notice_key=None,
):
    """Show ID-card generation status in the centered notification modal."""
    flash(
        json.dumps(
            {
                "type": notice_type,
                "kind": "id-card",
                "name": name,
                "title": title,
                "message": message,
                **({"notice_key": notice_key} if notice_key else {}),
            },
            ensure_ascii=False,
        ),
        "center-popup",
    )


@id_cards_bp.route("/print")
def print_cards():
    issues = selected_issues()
    settings = get_settings()
    ssn_scope = resolve_ssn_id_card_scope(card_filters())
    if sync_issue_dates(issues, settings=settings):
        db.session.commit()
    placements_by_scope = resolve_student_placements(
        (issue.student, issue.academic_year_id)
        for issue in issues
        if issue.student
    )
    cards = [
        {
            "issue": issue,
            "placement": placements_by_scope.get((issue.student_id, issue.academic_year_id), {}),
            "qr": id_card_qr_payload(issue),
            "ssn_meta": ssn_scope.get("candidate_by_student", {}).get(issue.student_id) if ssn_scope and ssn_scope.get("valid") else None,
            "validity": {
                "start": format_issue_validity(issue, "from"),
                "end": format_issue_validity(issue, "until"),
            },
        }
        for issue in issues
    ]
    return_filter_args = {
        "q": "back_q",
        "year_id": "back_year_id",
        "exam_id": "back_exam_id",
        "level": "back_level",
        "academic_year_class_id": "back_class_id",
        "section": "back_section",
        "sort": "back_sort",
        "ssn_exam_id": "back_ssn_exam_id",
    }
    return_url_args = {}
    for target, source in return_filter_args.items():
        values = request.args.getlist(source)
        if values:
            return_url_args[target] = values if len(values) > 1 else values[0]
    return_url = url_for("admin_id_cards.dashboard", **return_url_args)
    return render_template(
        "admin/id_card_print.html",
        cards=cards,
        settings=settings,
        ssn_exam=ssn_scope.get("ssn_exam") if ssn_scope and ssn_scope.get("valid") else None,
        return_url=return_url,
    )


@id_cards_bp.route("/export.pdf")
def export_pdf():
    issues = selected_issues()
    ssn_scope = resolve_ssn_id_card_scope(card_filters())
    from io import BytesIO
    import qrcode
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    tmp = NamedTemporaryFile(delete=False, suffix=".pdf")
    pdf = canvas.Canvas(tmp.name, pagesize=A4)
    settings = get_settings()
    if sync_issue_dates(issues, settings=settings):
        db.session.commit()
    page_w, page_h = A4
    margin = max(5, min(float(settings.get("id_card_print_margin") or 8), 15)) * mm
    gap = 5 * mm
    slot_w = (page_w - (2 * margin) - gap) / 2
    slot_h = (page_h - (2 * margin) - gap) / 2
    primary = colors.HexColor(settings.get("id_card_primary_color") or "#002060")
    accent = colors.HexColor(settings.get("id_card_accent_color") or "#007bff")
    template = ID_CARD_TEMPLATES.get((settings.get("id_card_template") or "classic").lower())
    if template:
        primary = colors.HexColor(template["primary"])
        accent = colors.HexColor(template["accent"])
    for index, issue in enumerate(issues):
        slot = index % 4
        if index and slot == 0:
            pdf.showPage()
        col = slot % 2
        row = slot // 2
        x = margin + col * (slot_w + gap)
        y = page_h - margin - (row + 1) * slot_h - row * gap
        draw_id_card_pdf(
            pdf,
            issue,
            settings,
            x,
            y,
            slot_w,
            slot_h,
            primary,
            accent,
            qrcode,
            ImageReader,
            BytesIO,
            ssn_meta=ssn_scope.get("candidate_by_student", {}).get(issue.student_id) if ssn_scope and ssn_scope.get("valid") else None,
            ssn_exam=ssn_scope.get("ssn_exam") if ssn_scope and ssn_scope.get("valid") else None,
        )
    if not issues:
        pdf.drawString(margin, page_h - margin, "No ID cards selected.")
    pdf.save()
    audit("ID Card Operations", "Exported ID cards PDF")
    db.session.commit()
    return send_file(tmp.name, as_attachment=True, download_name="student_id_cards.pdf")


def draw_id_card_pdf(pdf, issue, settings, x, y, w, h, primary, accent, qrcode, ImageReader, BytesIO, ssn_meta=None, ssn_exam=None):
    from reportlab.lib import colors
    from reportlab.lib.units import mm

    pdf.setDash(3, 2)
    pdf.setStrokeColor(colors.HexColor("#94a3b8"))
    pdf.rect(x, y, w, h, stroke=1, fill=0)
    pdf.setDash()
    pad = 3 * mm
    card_x, card_y = x + pad, y + pad
    card_w, card_h = w - 2 * pad, h - 2 * pad
    pdf.setStrokeColor(primary)
    pdf.setFillColor(colors.HexColor(settings.get("id_card_background") or "#ffffff"))
    pdf.roundRect(card_x, card_y, card_w, card_h, 8, stroke=1, fill=1)

    header_h = 22 * mm
    pdf.setFillColor(primary)
    pdf.roundRect(card_x, card_y + card_h - header_h, card_w, header_h, 8, stroke=0, fill=1)
    pdf.setFillColor(colors.white)
    logo_x, logo_y = card_x + 4 * mm, card_y + card_h - header_h + 4 * mm
    pdf.roundRect(logo_x, logo_y, 14 * mm, 14 * mm, 5, stroke=0, fill=1)
    ssn_organization = getattr(ssn_exam, "organization", None) if ssn_exam else None
    card_logo_path = getattr(ssn_organization, "logo_path", None) or settings.get("logo_path")
    if card_logo_path:
        logo_image = reportlab_image_source(card_logo_path, ImageReader, BytesIO)
        if logo_image:
            pdf.drawImage(logo_image, logo_x + 1, logo_y + 1, 14 * mm - 2, 14 * mm - 2, preserveAspectRatio=True, mask="auto")
        else:
            pdf.setFillColor(primary)
            pdf.setFont("Helvetica-Bold", 7)
            pdf.drawCentredString(logo_x + 7 * mm, logo_y + 6 * mm, "LOGO")
    else:
        pdf.setFillColor(primary)
        pdf.setFont("Helvetica-Bold", 7)
        pdf.drawCentredString(logo_x + 7 * mm, logo_y + 6 * mm, "LOGO")

    pdf.setFillColor(colors.white)
    pdf.setFont("Helvetica-Bold", 10)
    ssn_school = (ssn_meta or {}).get("school") if ssn_meta else None
    school_name = getattr(ssn_school, "name", None) or settings.get("school_name") or "School"
    school_logo_path = getattr(ssn_school, "logo_path", None)
    if school_logo_path:
        school_logo_image = reportlab_image_source(school_logo_path, ImageReader, BytesIO)
        if school_logo_image:
            school_logo_size = 8 * mm
            school_logo_x = card_x + card_w - 31 * mm
            school_logo_y = card_y + card_h - 15 * mm
            pdf.setFillColor(colors.white)
            pdf.circle(school_logo_x + school_logo_size / 2, school_logo_y + school_logo_size / 2, school_logo_size / 2, stroke=0, fill=1)
            pdf.drawImage(
                school_logo_image,
                school_logo_x,
                school_logo_y,
                school_logo_size,
                school_logo_size,
                preserveAspectRatio=True,
                mask="auto",
            )
    header_name = getattr(ssn_organization, "name", None) or school_name
    pdf.drawString(card_x + 21 * mm, card_y + card_h - 8 * mm, header_name[:36])
    pdf.setFont("Helvetica-Bold", 7)
    if ssn_organization:
        pdf.drawString(card_x + 21 * mm, card_y + card_h - 13 * mm, f"School: {school_name[:24]}")
        academic_y = card_y + card_h - 17 * mm
    else:
        academic_y = card_y + card_h - 14 * mm
    pdf.drawString(card_x + 21 * mm, academic_y, f"Academic Year: {issue.academic_year.name[:18]}")
    pdf.setFont("Helvetica-Bold", 6)
    exam_name = issue.exam.name if issue.exam else (settings.get("id_card_exam_type") or "")
    if exam_name:
        pdf.drawString(card_x + 21 * mm, card_y + card_h - 21 * mm, f"Exam: {exam_name[:28]}")

    title_y = card_y + card_h - header_h - 8 * mm
    pdf.setFillColor(accent)
    pdf.setFont("Helvetica-Bold", 10)
    pdf.drawCentredString(card_x + card_w / 2, title_y, settings.get("id_card_header_text") or "KAARKA OGOLAANSHAHA IMTIXAANKA")

    body_y = card_y + 16 * mm
    photo_size_map = {"small": 25, "medium": 29, "large": 33}
    photo_size = photo_size_map.get(settings.get("student_photo_size") or "medium", 29) * mm
    photo_radius = 7 if settings.get("student_photo_shape") == "rounded" else photo_size / 2
    photo_x = card_x + 5 * mm
    photo_y = body_y + 30 * mm
    ssn_candidate = (ssn_meta or {}).get("candidate") if ssn_meta else None
    card_name = ssn_candidate.full_name_snapshot if ssn_candidate else issue.student.full_name
    card_mother = ssn_candidate.mother_name_snapshot if ssn_candidate else issue.student.mother_name
    card_phone = ssn_candidate.phone_snapshot if ssn_candidate else issue.student.phone
    card_id = (ssn_candidate.school_student_id or ssn_candidate.candidate_code) if ssn_candidate else issue.student.student_code
    card_photo = ssn_candidate.photo_path_snapshot if ssn_candidate and ssn_candidate.photo_path_snapshot else issue.student.photo_path
    pdf.setStrokeColor(accent)
    pdf.setFillColor(colors.HexColor("#eef6ff"))
    pdf.roundRect(photo_x, photo_y, photo_size, photo_size, photo_radius, stroke=1 if settings.get("student_photo_border") == "on" else 0, fill=1)
    if card_photo:
        photo_image = reportlab_image_source(card_photo, ImageReader, BytesIO)
        if photo_image:
            pdf.drawImage(photo_image, photo_x + 1, photo_y + 1, photo_size - 2, photo_size - 2, preserveAspectRatio=True, mask="auto")
    pdf.setFillColor(primary)
    pdf.setFont("Helvetica-Bold", 7)
    pdf.drawCentredString(photo_x + 14.5 * mm, photo_y - 4 * mm, (card_phone or "-")[:18])

    info_x = photo_x + 34 * mm
    pdf.setFillColor(primary)
    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(info_x, body_y + 60 * mm, card_name[:36])
    pdf.setFont("Helvetica", 6)
    pdf.setFillColor(colors.HexColor("#64748b"))
    pdf.drawString(info_x, body_y + 56.5 * mm, "STUDENT NAME")
    pdf.setFillColor(primary)
    pdf.setFont("Helvetica-Bold", 8)
    pdf.drawString(info_x, body_y + 47 * mm, f"ID Number: {card_id}")
    pdf.drawString(info_x, body_y + 43 * mm, f"School: {school_name[:28]}")
    pdf.drawString(info_x, body_y + 38 * mm, f"Mother: {(card_mother or '-')[:28]}")
    if issue.valid_from_at and issue.expires_at:
        start_at = school_datetime(issue.valid_from_at)
        end_at = school_datetime(issue.expires_at)
        pdf.setFont("Helvetica-Bold", 6.2)
        pdf.drawString(info_x, body_y + 29 * mm, f"From: {start_at.strftime('%d/%m/%y')}")
        pdf.drawString(info_x, body_y + 26 * mm, f"{start_at.strftime('%I:%M %p')} EAT")
        pdf.drawString(info_x, body_y + 21 * mm, f"Until: {end_at.strftime('%d/%m/%y')}")
        pdf.drawString(info_x, body_y + 18 * mm, f"{end_at.strftime('%I:%M %p')} EAT")
    else:
        pdf.drawString(info_x, body_y + 28 * mm, f"Issue Date: {issue.issue_date}")
        pdf.drawString(info_x, body_y + 20 * mm, f"Expiry Date: {issue.expiry_date or ''}")

    qr = qrcode.make(id_card_qr_payload(issue)["url"])
    buffer = BytesIO()
    qr.save(buffer, format="PNG")
    buffer.seek(0)
    qr_size = 23 * mm
    qr_x = card_x + card_w - qr_size - 8 * mm
    qr_y = body_y - 1 * mm
    pdf.setFillColor(colors.HexColor("#f8fbff"))
    pdf.roundRect(qr_x - 2 * mm, qr_y - 2 * mm, qr_size + 4 * mm, qr_size + 6 * mm, 7, stroke=1, fill=1)
    pdf.drawImage(ImageReader(buffer), qr_x, qr_y, qr_size, qr_size)
    pdf.setFont("Helvetica-Bold", 5.5)
    pdf.setFillColor(primary)
    pdf.drawCentredString(qr_x + qr_size / 2, qr_y - 1 * mm, "SCAN TO VERIFY")

    footer_h = 12 * mm
    pdf.setFillColor(primary)
    pdf.rect(card_x, card_y, card_w, footer_h, stroke=0, fill=1)
    pdf.setFillColor(colors.white)
    pdf.setFont("Helvetica-Bold", 7)
    contact = f"{settings.get('id_card_footer') or settings.get('id_card_found_contact_text')} {settings.get('school_phone') or settings.get('call_url') or ''}"
    pdf.drawCentredString(card_x + card_w / 2, card_y + 4.5 * mm, contact[:95])


def get_or_create_issue(student, academic_year_id=None, exam_id=None):
    """Get/create an ID card in one year + exam scope."""
    year_id = resolve_id_card_year_id(student, academic_year_id)
    exam = db.session.get(Exam, exam_id) if exam_id else None
    if not exam:
        raise EnrollmentValidationError("Dooro Exam Type ka hor intaadan sameyn ID Card.")
    if exam.academic_year_id != year_id or not exam.is_active:
        raise EnrollmentValidationError("Exam Type-ka la doortay kuma xirna sannadka ardayga.")
    if not student.is_active or not filter_students_for_exam(
        student_enrollment_scope_query(
            year_id,
            include_ssn_mapped=current_workspace() == WORKSPACE_SSN,
        ),
        exam,
    ).filter(Student.id == student.id).first():
        raise EnrollmentValidationError("Ardaygani kuma jiro baaxadda Exam Type-ka la doortay.")
    issue = IdCardIssue.query.filter_by(
        student_id=student.id,
        academic_year_id=year_id,
        exam_id=exam.id,
    ).first()
    settings = get_settings()
    validity = configured_issue_validity(settings)
    today = school_today()
    if validity["mode"] == "range" and validity["until"] <= school_now():
        raise EnrollmentValidationError("Muddada gaarka ah way dhammaatay; cusboonaysii taariikhda iyo saacadda ka hor samaynta kaadhadhka.")
    if issue:
        ensure_issue_dates(issue, settings=settings, today=today)
        if issue.status == "Blocked":
            raise EnrollmentValidationError("Kaadhkan waa la xannibay; maamulka ha dib u eego ka hor dib-u-soo-saar.")
        if validity["mode"] == "range":
            expected_from = db_utc_datetime(validity["from"])
            expected_until = db_utc_datetime(validity["until"])
            validity_changed = (
                issue.valid_from_at != expected_from
                or issue.expires_at != expected_until
                or issue.issue_date != validity["from"].date()
                or issue.expiry_date != validity["until"].date()
            )
        else:
            months = validity["months"]
            validity_changed = (
                issue.valid_from_at is not None
                or issue.expires_at is not None
                or issue.expiry_date != add_months(issue.issue_date, months)
            )
        status = effective_issue_status(issue, today=today)
        if status in {"Expired", "Inactive"} or validity_changed:
            issue.token = secrets.token_urlsafe(32)
            if validity["mode"] == "range":
                issue.issue_date = validity["from"].date()
                issue.expiry_date = validity["until"].date()
                issue.valid_from_at = db_utc_datetime(validity["from"])
                issue.expires_at = db_utc_datetime(validity["until"])
            else:
                issue.issue_date = today
                issue.expiry_date = add_months(today, months)
                issue.valid_from_at = None
                issue.expires_at = None
            issue.status = "Active"
        return issue

    if validity["mode"] == "range":
        issue_date = validity["from"].date()
        expiry_date = validity["until"].date()
        valid_from_at = db_utc_datetime(validity["from"])
        expires_at = db_utc_datetime(validity["until"])
    else:
        issue_date = today
        expiry_date = add_months(today, validity["months"])
        valid_from_at = None
        expires_at = None
    issue = IdCardIssue(
        token=secrets.token_urlsafe(32),
        student=student,
        academic_year_id=year_id,
        exam_id=exam.id,
        issue_date=issue_date,
        expiry_date=expiry_date,
        valid_from_at=valid_from_at,
        expires_at=expires_at,
        status="Active",
    )
    db.session.add(issue)
    db.session.flush()
    return issue


def configured_issue_months(settings=None):
    """Return a safe validity period for newly issued and repaired cards."""
    if settings is None:
        settings = get_settings()
    try:
        value = int(str(settings.get("id_card_issue_months") or "12").strip())
    except (TypeError, ValueError):
        value = 12
    return max(1, min(value, 120))


def configured_issue_validity(settings=None):
    settings = settings if settings is not None else get_settings()
    mode = str(settings.get("id_card_validity_mode") or "months").strip().lower()
    if mode != "range":
        return {"mode": "months", "months": configured_issue_months(settings)}
    valid_from = parse_school_datetime(settings.get("id_card_valid_from_local"))
    valid_until = parse_school_datetime(settings.get("id_card_valid_until_local"))
    if not valid_from or not valid_until or valid_from >= valid_until:
        raise EnrollmentValidationError("Dejinta taariikhda/saacadda kaadhku ma dhammaystirna ama sax ma aha.")
    return {"mode": "range", "from": valid_from, "until": valid_until}


def ensure_issue_dates(issue, *, settings=None, months=None, today=None):
    """Repair missing/invalid dates and mark an active expired card."""
    if not issue:
        return False
    today = today or school_today()
    if months is None:
        months = configured_issue_months(settings)
    changed = False
    if not issue.issue_date:
        created_at = issue.created_at
        if created_at and created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        issue.issue_date = created_at.astimezone(SCHOOL_TIMEZONE).date() if created_at else today
        changed = True
    if issue.valid_from_at:
        local_start_date = school_datetime(issue.valid_from_at).date()
        if issue.issue_date != local_start_date:
            issue.issue_date = local_start_date
            changed = True
    if issue.expires_at:
        local_expiry_date = school_datetime(issue.expires_at).date()
        if issue.expiry_date != local_expiry_date:
            issue.expiry_date = local_expiry_date
            changed = True
    if not issue.expiry_date or issue.expiry_date < issue.issue_date:
        issue.expiry_date = add_months(issue.issue_date, months)
        changed = True
    if issue.status == "Active" and effective_issue_status(issue, today=today) == "Expired":
        issue.status = "Expired"
        changed = True
    return changed


def sync_issue_dates(issues, *, settings=None):
    """Apply date repair and expiry transitions to every issue in a collection."""
    changed = False
    for issue in issues:
        if ensure_issue_dates(issue, settings=settings):
            changed = True
    return changed


def resolve_id_card_year_id(student, academic_year_id=None):
    """Resolve the required year from the selected scope or authoritative enrollment.

    ``Student.academic_year_id`` is a legacy snapshot and may be empty after
    enrollment migration. ID cards still require a concrete year, so never
    allow a missing value to reach the non-null ``id_card_issues`` column.
    """
    if academic_year_id:
        year = db.session.get(AcademicYear, academic_year_id)
        if not year:
            raise EnrollmentValidationError("The selected academic year does not exist.")
        from .enrollment_service import resolve_student_academic_context

        if not resolve_student_academic_context(student, year.id) and student.academic_year_id != year.id:
            raise EnrollmentValidationError(
                f"Ardayga {student.student_code} kuma jiro sannadka la doortay."
            )
        return year.id

    enrollment = (
        StudentEnrollment.query
        .filter_by(student_id=student.id)
        .join(AcademicYear, StudentEnrollment.academic_year_id == AcademicYear.id)
        .order_by(
            AcademicYear.is_current.desc(),
            StudentEnrollment.enrolled_at.desc(),
            StudentEnrollment.academic_year_id.desc(),
        )
        .first()
    )
    if enrollment:
        return enrollment.academic_year_id

    if student.academic_year_id:
        year = db.session.get(AcademicYear, student.academic_year_id)
        if year:
            return year.id

    raise EnrollmentValidationError(
        f"ID card lama abuuri karo: ardayga {student.student_code} kuma xirna sannad dugsiyeed sax ah."
    )


def resolve_issue_placement(issue):
    """Return the issue-year placement, never a newer legacy snapshot."""
    return resolve_student_placements([(issue.student, issue.academic_year_id)]).get(
        (issue.student_id, issue.academic_year_id), {}
    )


def effective_issue_status(issue, *, today=None, now=None):
    """Return the status a user should see after applying expiry rules."""
    today = today or school_today()
    if issue.status == "Active":
        now = now or school_now()
        if issue.valid_from_at:
            valid_from = school_datetime(issue.valid_from_at)
            if now < valid_from:
                return "Scheduled"
        if issue.expires_at:
            if now >= school_datetime(issue.expires_at):
                return "Expired"
        elif issue.expiry_date and issue.expiry_date < today:
            return "Expired"
    return issue.status


def filter_level_options(filters):
    if filters["year_id"]:
        return [
            name
            for name, in db.session.query(AcademicYearLevel.name)
            .filter_by(academic_year_id=filters["year_id"], is_active=True)
            .group_by(AcademicYearLevel.name)
            .order_by(func.min(AcademicYearLevel.sort_order), AcademicYearLevel.name)
            .all()
        ]
    return [
        name
        for name, in db.session.query(AcademicYearLevel.name)
        .filter_by(is_active=True)
        .distinct()
        .order_by(AcademicYearLevel.name)
        .all()
    ]


def filter_section_options(filters):
    if filters["year_id"]:
        return [
            name
            for name, in db.session.query(AcademicSection.name)
            .join(AcademicYearClass, AcademicYearClass.legacy_class_id == AcademicSection.academic_class_id)
            .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
            .filter(
                AcademicYearLevel.academic_year_id == filters["year_id"],
                AcademicSection.is_active.is_(True),
            )
            .group_by(AcademicSection.name)
            .order_by(func.min(AcademicSection.sort_order), AcademicSection.name)
            .all()
        ]
    return [
        name
        for name, in db.session.query(AcademicSection.name)
        .join(AcademicYearClass, AcademicYearClass.legacy_class_id == AcademicSection.academic_class_id)
        .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
        .filter(AcademicSection.is_active.is_(True), AcademicYearLevel.is_active.is_(True))
        .distinct()
        .order_by(AcademicSection.name)
        .all()
    ]


def ssn_id_card_filter_options(ssn_scope, academic_year_id):
    """Return hierarchy options from the mapped SSN roster only.

    The ID-card page uses the existing academic hierarchy, but SSN mode must
    not expose unrelated Taysiir levels, classes or sections in its filters.
    Resolve the mapped core students first, then build options from their
    year-aware placements.
    """
    student_ids = set(ssn_scope.get("student_ids") or ())
    if not student_ids or not academic_year_id:
        return {"levels": [], "classes": [], "sections": []}

    roster_students = Student.query.filter(
        Student.id.in_(student_ids),
        Student.is_active.is_(True),
    ).all()
    placements = resolve_student_placements(
        (student, academic_year_id) for student in roster_students
    )
    scoped = [
        placement
        for student in roster_students
        for placement in [placements.get((student.id, int(academic_year_id)), {})]
        if placement
    ]
    level_ids = {item.get("academic_year_level_id") for item in scoped if item.get("academic_year_level_id")}
    level_names = {item.get("level_name") for item in scoped if item.get("level_name")}
    class_ids = {item.get("academic_year_class_id") for item in scoped if item.get("academic_year_class_id")}
    class_names = {item.get("class_name") for item in scoped if item.get("class_name")}
    section_ids = {item.get("academic_section_id") for item in scoped if item.get("academic_section_id")}
    section_names = {item.get("section_name") for item in scoped if item.get("section_name")}

    level_query = AcademicYearLevel.query.filter(
        AcademicYearLevel.academic_year_id == academic_year_id,
        AcademicYearLevel.is_active.is_(True),
    )
    level_filters = []
    if level_ids:
        level_filters.append(AcademicYearLevel.id.in_(level_ids))
    if level_names:
        level_filters.append(AcademicYearLevel.name.in_(level_names))
    levels = level_query.filter(or_(*level_filters)).order_by(
        AcademicYearLevel.sort_order,
        AcademicYearLevel.name,
        AcademicYearLevel.id,
    ).all() if level_filters else []

    class_query = (
        AcademicYearClass.query
        .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
        .filter(
            AcademicYearLevel.academic_year_id == academic_year_id,
            AcademicYearClass.is_active.is_(True),
            AcademicYearLevel.is_active.is_(True),
        )
    )
    class_filters = []
    if class_ids:
        class_filters.append(AcademicYearClass.id.in_(class_ids))
    if class_names:
        class_filters.append(AcademicYearClass.name.in_(class_names))
    if level_ids:
        class_query = class_query.filter(AcademicYearClass.academic_year_level_id.in_(level_ids))
    classes = class_query.filter(or_(*class_filters)).order_by(
        AcademicYearClass.sort_order,
        AcademicYearClass.name,
        AcademicYearClass.id,
    ).all() if class_filters else []

    section_query = AcademicSection.query.filter(AcademicSection.is_active.is_(True))
    section_filters = []
    if section_ids:
        section_filters.append(AcademicSection.id.in_(section_ids))
    if section_names:
        section_filters.append(AcademicSection.name.in_(section_names))
    class_legacy_ids = {item.legacy_class_id for item in classes if item.legacy_class_id}
    if class_legacy_ids:
        section_query = section_query.filter(AcademicSection.academic_class_id.in_(class_legacy_ids))
    sections = section_query.filter(or_(*section_filters)).order_by(
        AcademicSection.sort_order,
        AcademicSection.name,
        AcademicSection.id,
    ).all() if section_filters else []

    return {"levels": levels, "classes": classes, "sections": sections}


def reportlab_image_source(path, image_reader, bytes_io):
    """Return a ReportLab image source for local or Cloudinary assets."""
    if not path:
        return None
    value = str(path)
    try:
        if value.startswith(("http://", "https://")):
            request = Request(value, headers={"User-Agent": "SULTAAN-EMS ID card renderer"})
            with urlopen(request, timeout=8) as response:
                return image_reader(bytes_io(response.read()))
        relative = value.removeprefix("/static/").lstrip("/")
        local_path = Path(current_app.static_folder) / relative
        if local_path.is_file():
            return image_reader(str(local_path))
    except Exception as exc:
        current_app.logger.warning("Unable to load ID card asset %s: %s", value, exc)
    return None


def selected_issues():
    raw = request.args.get("issue_ids", "")
    ids = [int(value) for value in raw.split(",") if value.isdigit()]
    query = IdCardIssue.query.options(
        joinedload(IdCardIssue.student),
        joinedload(IdCardIssue.exam),
    )
    ssn_scope = resolve_ssn_id_card_scope(card_filters())
    if ssn_scope:
        if ssn_scope.get("valid"):
            query = query.filter(
                IdCardIssue.exam_id == ssn_scope["core_exam"].id,
                IdCardIssue.student_id.in_(ssn_scope["student_ids"]),
            )
        else:
            query = query.filter(IdCardIssue.id == -1)
    if ids:
        return query.filter(IdCardIssue.id.in_(ids)).order_by(IdCardIssue.id).all()
    return query.order_by(IdCardIssue.updated_at.desc()).limit(50).all()


def card_filters():
    raw_year_id = request.args.get("year_id")
    year_id = int_or_none(raw_year_id)
    if raw_year_id is None:
        current_year = AcademicYear.query.filter_by(is_current=True).first()
        year_id = current_year.id if current_year else None
    ssn_exam_id = int_or_none(request.args.get("ssn_exam_id"))
    if ssn_exam_id is None and current_workspace() == WORKSPACE_SSN:
        default_exam = default_ssn_exam_with_integration()
        ssn_exam_id = default_exam.id if default_exam else None
    return {
        "q": request.args.get("q", "").strip(),
        "class_id": int_or_none(request.args.get("class_id")),
        "academic_year_class_id": int_list(request.args.getlist("academic_year_class_id")),
        "year_id": year_id,
        "exam_id": int_or_none(request.args.get("exam_id")),
        "ssn_exam_id": ssn_exam_id,
        "ssn_school_id": int_or_none(request.args.get("ssn_school_id")),
        "ssn_class_ids": int_list(request.args.getlist("ssn_class_id")),
        "level": request.args.get("level", "").strip(),
        "section": request.args.get("section", "").strip(),
    }


def resolve_ssn_id_card_scope(filters, strict=False):
    """Resolve the isolated SSN candidate roster for official ID cards.

    SSN cards use the existing official ID-card renderer, but only after the
    explicit SSN core-roster projection has created a mapped Student identity.
    The mapping is the boundary that prevents Taysiir students from appearing
    in the SSN card page, and prevents external snapshots from being silently
    copied into the legacy roster.
    """
    ssn_exam_id = filters.get("ssn_exam_id")
    if not ssn_exam_id:
        return None
    if current_workspace() != WORKSPACE_SSN:
        if strict:
            abort(404)
        return {"valid": False, "error": "SSN cards can only be opened in the SSN workspace.", "student_ids": set()}

    ssn_exam = db.session.get(SsnJointExam, ssn_exam_id)
    integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=ssn_exam_id).first() if ssn_exam else None
    if not ssn_exam or not integration or not integration.core_exam:
        if strict:
            raise EnrollmentValidationError("SSN exam-ka marka hore ku xidh Exam-ka rasmiga ah ee SULTAAN EMS.")
        return {
            "valid": False,
            "error": "SSN exam-ka marka hore ku xidh Exam-ka rasmiga ah.",
            "student_ids": set(),
            "ssn_exam": ssn_exam,
        }

    if filters.get("exam_id") and int(filters["exam_id"]) != integration.core_exam_id:
        if strict:
            raise EnrollmentValidationError("Exam-ka ID cards-ka loo doortay kuma xirna SSN exam-kan.")
        return {
            "valid": False,
            "error": "Exam-ka la doortay kuma xirna SSN exam-kan.",
            "student_ids": set(),
            "ssn_exam": ssn_exam,
        }

    rows = (
        db.session.query(SsnCandidateCoreMap.core_student_id, SsnExamCandidate, SsnSchool)
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateCoreMap.candidate_id)
        .join(SsnSchool, SsnSchool.id == SsnExamCandidate.school_id)
        .filter(SsnCandidateCoreMap.ssn_exam_id == ssn_exam_id)
        .filter(SsnExamCandidate.status.notin_(("withdrawn", "deleted")))
        .all()
    )
    candidate_by_student = {
        student_id: {"candidate": candidate, "school": school}
        for student_id, candidate, school in rows
    }
    school_student_ids = {}
    schools_by_id = {}
    for student_id, _candidate, school in rows:
        school_student_ids.setdefault(str(school.id), set()).add(student_id)
        schools_by_id[school.id] = {
            "id": school.id,
            "code": school.code or "",
            "name": school.name,
        }
    return {
        "valid": True,
        "ssn_exam": ssn_exam,
        "integration": integration,
        "core_exam": integration.core_exam,
        "student_ids": set(candidate_by_student),
        "candidate_by_student": candidate_by_student,
        "school_student_ids": school_student_ids,
        "schools": sorted(schools_by_id.values(), key=lambda item: (item["name"].casefold(), item["id"])),
        "mapped_count": len(candidate_by_student),
    }


def filtered_students(filters, *, include_ssn_mapped=False):
    query = Student.query.filter(Student.is_active.is_(True))
    # An academic-year class ID is only meaningful inside its year-aware
    # hierarchy. Reject crafted requests that try to combine it with the
    # legacy/no-year filter path.
    selected_class_ids = int_list(filters.get("academic_year_class_id"))
    if selected_class_ids and not filters["year_id"]:
        return query.filter(Student.id == -1)
    if filters["year_id"]:
        if selected_class_ids:
            try:
                year_classes = (
                    AcademicYearClass.query
                    .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
                    .filter(AcademicYearClass.id.in_(selected_class_ids))
                    .all()
                )
                if (
                    len(year_classes) != len(selected_class_ids)
                    or any(
                        not item.is_active
                        or not item.academic_year_level
                        or not item.academic_year_level.is_active
                        or item.academic_year_level.academic_year_id != filters["year_id"]
                        or (filters["level"] and item.academic_year_level.name != filters["level"])
                        for item in year_classes
                    )
                ):
                    raise EnrollmentValidationError("Fasalku kuma jiro level-ka ama sannadka la doortay.")
                legacy_class_ids = [item.legacy_class_id for item in year_classes if item.legacy_class_id]
                class_names = [item.name for item in year_classes if item.name]
                school_class_ids = [
                    item.id for item in SchoolClass.query.filter(SchoolClass.name.in_(class_names)).all()
                ] if class_names else []
                class_scope_filters = [StudentEnrollment.academic_year_class_id.in_(selected_class_ids)]
                legacy_filters = []
                if legacy_class_ids:
                    legacy_filters.append(Student.academic_class_id.in_(legacy_class_ids))
                if school_class_ids:
                    legacy_filters.append(Student.class_id.in_(school_class_ids))
                if legacy_filters:
                    class_scope_filters.append(and_(
                        StudentEnrollment.id.is_(None),
                        Student.academic_year_id == filters["year_id"],
                        or_(*legacy_filters),
                    ))
                query = student_enrollment_scope_query(
                    filters["year_id"],
                    include_ssn_mapped=include_ssn_mapped,
                ).filter(or_(*class_scope_filters))
            except EnrollmentValidationError:
                query = student_enrollment_scope_query(
                    filters["year_id"],
                    include_ssn_mapped=include_ssn_mapped,
                ).filter(Student.id == -1)
        else:
            query = student_enrollment_scope_query(
                filters["year_id"],
                include_ssn_mapped=include_ssn_mapped,
            )
    if filters["q"]:
        q = f"%{filters['q']}%"
        query = query.filter(or_(Student.student_code.like(q), Student.full_name.like(q), Student.mother_name.like(q)))
    if filters["class_id"] and not filters["year_id"]:
        query = query.filter(Student.class_id == filters["class_id"])
    if filters["level"]:
        if not filters["year_id"]:
            query = query.filter(Student.level == filters["level"])
        else:
            year_levels = AcademicYearLevel.query.filter_by(
                academic_year_id=filters["year_id"],
                name=filters["level"],
            ).all()
            if not year_levels:
                return query.filter(Student.id == -1)
            level_ids = [row.id for row in year_levels]
            legacy_level_ids = [row.legacy_level_id for row in year_levels if row.legacy_level_id]
            level_filters = []
            if level_ids:
                level_filters.append(StudentEnrollment.academic_year_level_id.in_(level_ids))
            legacy_level_filters = [Student.level == filters["level"]]
            if legacy_level_ids:
                legacy_level_filters.append(Student.academic_level_id.in_(legacy_level_ids))
            query = query.filter(or_(
                *level_filters,
                and_(
                    StudentEnrollment.id.is_(None),
                    Student.academic_year_id == filters["year_id"],
                    or_(*legacy_level_filters),
                ),
            ))
    if filters["section"]:
        if filters["year_id"]:
            section_ids = [
                section_id
                for section_id, in db.session.query(AcademicSection.id)
                .join(AcademicYearClass, AcademicYearClass.legacy_class_id == AcademicSection.academic_class_id)
                .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
                .filter(
                    AcademicSection.name == filters["section"],
                    AcademicYearLevel.academic_year_id == filters["year_id"],
                )
                .distinct()
                .all()
            ]
            legacy_section_filters = [Student.section == filters["section"]]
            if section_ids:
                legacy_section_filters.append(Student.academic_section_id.in_(section_ids))
            query = query.filter(or_(
                StudentEnrollment.academic_section_id.in_(section_ids) if section_ids else Student.id == -1,
                and_(
                    StudentEnrollment.id.is_(None),
                    Student.academic_year_id == filters["year_id"],
                    or_(*legacy_section_filters),
                ),
            ))
        else:
            query = query.filter(Student.section == filters["section"])
    return query


def filter_students_for_exam(query, exam):
    """Restrict an ID-card roster to the selected exam's configured scope."""
    year_id = exam.academic_year_id
    if exam.academic_level_id:
        year_levels = AcademicYearLevel.query.filter_by(
            academic_year_id=year_id,
            legacy_level_id=exam.academic_level_id,
        ).all()
        if not year_levels:
            legacy_level = db.session.get(AcademicLevel, exam.academic_level_id)
            if legacy_level:
                year_levels = AcademicYearLevel.query.filter_by(
                    academic_year_id=year_id,
                    name=legacy_level.name,
                ).all()
        level_ids = [item.id for item in year_levels]
        level_names = list(dict.fromkeys(item.name for item in year_levels))
        legacy_level = db.session.get(AcademicLevel, exam.academic_level_id)
        if legacy_level and legacy_level.name not in level_names:
            level_names.append(legacy_level.name)
        level_filters = []
        if level_ids:
            level_filters.append(StudentEnrollment.academic_year_level_id.in_(level_ids))
        level_filters.append(and_(
            StudentEnrollment.id.is_(None),
            Student.academic_year_id == year_id,
            Student.academic_level_id == exam.academic_level_id,
        ))
        if level_names:
            level_filters.append(and_(
                StudentEnrollment.id.is_(None),
                Student.academic_year_id == year_id,
                Student.level.in_(level_names),
            ))
        query = query.filter(or_(*level_filters))

    if exam.academic_class_id:
        year_classes = (
            AcademicYearClass.query
            .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
            .filter(
                AcademicYearLevel.academic_year_id == year_id,
                AcademicYearClass.legacy_class_id == exam.academic_class_id,
            )
            .all()
        )
        legacy_class = db.session.get(AcademicClass, exam.academic_class_id)
        if not year_classes and legacy_class:
            year_classes = (
                AcademicYearClass.query
                .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
                .filter(
                    AcademicYearLevel.academic_year_id == year_id,
                    AcademicYearClass.name == legacy_class.name,
                )
                .all()
            )
        class_ids = [item.id for item in year_classes]
        class_names = list(dict.fromkeys(item.name for item in year_classes))
        if legacy_class and legacy_class.name not in class_names:
            class_names.append(legacy_class.name)
        school_class_ids = [
            item.id for item in SchoolClass.query.filter(SchoolClass.name.in_(class_names)).all()
        ] if class_names else []
        class_filters = []
        if class_ids:
            class_filters.append(StudentEnrollment.academic_year_class_id.in_(class_ids))
        class_filters.append(and_(
            StudentEnrollment.id.is_(None),
            Student.academic_year_id == year_id,
            Student.academic_class_id == exam.academic_class_id,
        ))
        if school_class_ids:
            class_filters.append(and_(
                StudentEnrollment.id.is_(None),
                Student.academic_year_id == year_id,
                Student.class_id.in_(school_class_ids),
            ))
        query = query.filter(or_(*class_filters))

    if exam.academic_section_id:
        section = db.session.get(AcademicSection, exam.academic_section_id)
        if not section:
            return query.filter(Student.id == -1)
        query = query.filter(or_(
            StudentEnrollment.academic_section_id == section.id,
            and_(
                StudentEnrollment.id.is_(None),
                Student.academic_year_id == year_id,
                or_(Student.academic_section_id == section.id, Student.section == section.name),
            ),
        ))
    return query


def distinct_values(column):
    return [value[0] for value in db.session.query(column).filter(column.isnot(None), column != "").distinct().order_by(column).all()]


def filter_class_options(filters):
    """Return only classes configured under the active academic-year scope."""
    query = (
        AcademicYearClass.query
        .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
        .filter(
            AcademicYearClass.is_active.is_(True),
            AcademicYearLevel.is_active.is_(True),
        )
        .order_by(AcademicYearClass.sort_order, AcademicYearClass.name, AcademicYearClass.id)
    )
    if not filters["year_id"]:
        # Without a selected year there is no safe class ID to apply. Do not
        # expose legacy classes or duplicate names from unrelated years.
        return []
    query = query.filter(AcademicYearLevel.academic_year_id == filters["year_id"])
    return query.all()


def resolve_student_placement(student, academic_year_id=None):
    """Resolve display placement without allowing a newer year to leak in."""
    if not student or not academic_year_id:
        return {}
    return resolve_student_placements([(student, academic_year_id)]).get(
        (student.id, int(academic_year_id)), {}
    )


def int_or_none(value):
    return int(value) if value and str(value).isdigit() else None


def int_list(values):
    """Parse repeated integer query/form values without preserving blanks."""
    if values is None:
        values = []
    elif isinstance(values, (str, int)):
        values = [values]
    return list(dict.fromkeys(
        int(value) for value in values
        if value is not None and str(value).strip().isdigit()
    ))


def add_months(value, months):
    month = value.month - 1 + months
    year = value.year + month // 12
    month = month % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)
