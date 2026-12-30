"""Admin foundation for the isolated SSN joint examination module."""

import base64
import io
import json
import re
import secrets
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import wraps
from uuid import uuid4

from flask import Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload, selectinload
from werkzeug.security import check_password_hash

from . import db
from .cloudinary_service import upload_image
from .models import (
    AcademicYearClass,
    AcademicYearClassSubjectExclusion,
    AcademicYearLevel,
    AcademicYearSubject,
    Exam,
    Result,
    Student,
    Subject,
    Teacher,
    User,
)
from .ssn_exam_models import (
    SsnCandidateCoreMap,
    SsnCandidateChangeRequest,
    SsnCandidateImportBatch,
    SsnCandidateReferenceCode,
    SsnCoreIntegration,
    SsnExamCandidate,
    SsnExamSchool,
    SsnAdmissionCard,
    SsnCandidatePaper,
    SsnCandidateResult,
    SsnExamSubject,
    SsnExamSubjectCoreMap,
    SsnResultChangeRequest,
    SsnSeatAssignment,
    SsnAuditEvent,
    SsnJointExam,
    SsnOrganization,
    SsnSchoolAccount,
    SsnSchool,
    SsnTeacherAssignment,
)
from .ssn_exam_service import _new_candidate_code, _reference_code_config, _reference_code_matches_config, copy_student_snapshot, create_external_snapshot, ensure_candidate_reference_code, issue_admission_card, migrate_legacy_school_student_ids, prepare_core_roster, preview_next_school_student_id, release_school_student_identity, repair_deleted_school_student_ids, ssn_class_scope_key, ssn_grade_details, ssn_parse_score_input, ssn_rescale_score, ssn_score_for_core, ssn_subject_core_mappings, ssn_subject_level_groups, ssn_subject_level_key, ssn_subject_max_score, ssn_subjects_for_level, sync_copied_candidate_maps
from .ssn_import import SSN_CLASS_FORM4, SSN_CLASS_GRADE8, SSN_LEVEL_MIDDLE, SSN_LEVEL_SECONDARY, build_import_summary, create_ssn_candidate_template, import_candidate_rows, is_middle_level, is_secondary_level, parse_candidate_file, validate_against_exam, validate_candidate_fields
from .ssn_duplicates import find_candidate_duplicate_groups
from .security import ALLOWED_PHOTOS, allowed_file
from .services import resolve_subject_max_score
from .workspace_context import WORKSPACE_SESSION_KEY, WORKSPACE_SSN, current_workspace


ssn_exam_bp = Blueprint("ssn_exam", __name__)
ssn_submission_bp = Blueprint("ssn_submission", __name__)
SSN_LEVEL_SCOPE = "Dugsi Sare · Form 4; Dugsi Dhexe · 8aad"


def _next_internal_school_code(organization_id):
    """Create a stable internal code without asking the administrator to invent one."""
    prefix = "SSN-SCH-"
    used_codes = {
        code
        for (code,) in db.session.query(SsnSchool.code)
        .filter(SsnSchool.organization_id == organization_id)
        .all()
    }
    sequence = 1
    while f"{prefix}{sequence:04d}" in used_codes:
        sequence += 1
    return f"{prefix}{sequence:04d}"


def _school_id_prefix_from_name(name):
    words = re.findall(r"[A-Za-z0-9]+", str(name or ""))
    acronym = "".join(word[0] for word in words).upper()
    return acronym[:12] or "SCH"


def _school_id_config(*, name, prefix_value=None, separator_value=None, padding_value=None, existing=None):
    prefix = (prefix_value or (existing.student_id_prefix if existing else "") or _school_id_prefix_from_name(name)).strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2,12}", prefix):
        raise ValueError("Prefix-ka ID-ga waa inuu noqdaa 2 ilaa 12 xaraf ama number, spaces iyo calaamado la'aan.")
    separator = separator_value if separator_value in {"", "-", "/"} else (existing.student_id_separator if existing else "-")
    try:
        padding = int(padding_value or (existing.student_id_padding if existing else 3))
    except (TypeError, ValueError):
        raise ValueError("Tirada digits-ka ID-ga waa inay noqotaa number u dhexeeya 1 iyo 6.")
    if padding < 1 or padding > 6:
        raise ValueError("Tirada digits-ka ID-ga waa inay u dhexeysaa 1 iyo 6.")
    return prefix, separator, padding


def _organization_id_config(*, constant_value=None, separator_value=None, padding_value=None, existing=None):
    constant = (constant_value or (existing.candidate_id_constant if existing else "SSN") or "SSN").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{1,20}", constant):
        raise ValueError("Constant-ka guud waa inuu noqdaa 1 ilaa 20 xaraf ama number, spaces iyo calaamado la'aan.")
    separator = separator_value if separator_value in {"", "-", "/"} else (existing.candidate_id_separator if existing else "-")
    try:
        padding = int(padding_value or (existing.candidate_id_padding if existing else 4))
    except (TypeError, ValueError):
        raise ValueError("Tirada digits-ka waa inay noqotaa number u dhexeeya 1 iyo 8.")
    if padding < 1 or padding > 8:
        raise ValueError("Tirada digits-ka waa inay u dhexeysaa 1 iyo 8.")
    return constant, separator, padding


def _gender_bucket(value):
    normalized = (value or "").strip().casefold()
    if normalized in {"male", "m", "boy", "boys", "wiil", "wiilal", "lab"}:
        return "boys"
    if normalized in {"female", "f", "girl", "girls", "gabar", "gabdho", "dhedig"}:
        return "girls"
    return None


@ssn_exam_bp.before_request
def require_ssn_workspace():
    """Keep the admin SSN module out of the legacy Taysiir workspace."""
    if current_workspace() != WORKSPACE_SSN:
        flash("SSN wuxuu ka shaqeeyaa oo keliya marka SSN workspace la doorto.", "info")
        return redirect(url_for("admin.dashboard"))


def ssn_admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if current_user.role not in {"admin", "super_admin"}:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def _organization():
    organization_name = "SSN · Midowga Imtixaanka Dhexe"
    organization = SsnOrganization.query.filter_by(code="SSN").first()
    if organization:
        if organization.name != organization_name:
            organization.name = organization_name
            db.session.commit()
        return organization
    organization = SsnOrganization(
        code="SSN",
        name=organization_name,
        created_by_id=current_user.id,
    )
    db.session.add(organization)
    db.session.commit()
    return organization


def _parse_date(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("Taariikhda rasmiga ahi ma saxna.")


def _upload_exam_logo(upload):
    """Store the SSN exam identity logo using the configured image backend."""
    if not upload or not upload.filename:
        return None
    if not allowed_file(upload.filename, ALLOWED_PHOTOS):
        raise ValueError("Logo-ga exam-ku waa inuu noqdaa JPG, PNG ama WEBP.")
    try:
        return upload_image(upload, "ssn/exams")
    except Exception:
        raise ValueError("Logo-ga exam-ka lama soo gelin karin. Hubi sawirka oo mar kale isku day.")


def _new_internal_exam_code():
    """Keep the database identifier internal; it is never shown in SSN UI."""
    while True:
        code = f"SSN-{datetime.utcnow():%Y%m%d%H%M%S}-{uuid4().hex[:8].upper()}"
        if not SsnJointExam.query.filter_by(exam_code=code).first():
            return code


def _parse_ssn_max_score(value):
    """Validate an SSN subject maximum without touching legacy subject rows."""
    try:
        score = Decimal(str(value or "").strip())
    except (InvalidOperation, ValueError):
        raise ValueError("Max score-ku waa inuu noqdaa number sax ah.")
    if not score.is_finite() or score <= 0 or score > Decimal("1000"):
        raise ValueError("Max score-ku waa inuu u dhexeeyaa 0 iyo 1000.")
    return score.quantize(Decimal("0.01"))


def _is_ssn_level(level):
    label = " ".join(
        str(value or "").strip().casefold()
        for value in (
            getattr(level, "name", None),
            getattr(level, "school_stage", None),
            getattr(getattr(level, "legacy_level", None), "name", None),
        )
    )
    return (
        "sare" in label
        or "secondary" in label
        or "dhexe" in label
        or "primary" in label
        or "middle" in label
        or "form 4" in label
        or "8aad" in label
        or "grade 8" in label
    )


def _is_ssn_class_for_level(year_class, level=None):
    """Keep SSN assignment scopes limited to Form 4 and 8aad only."""
    level = level or getattr(year_class, "academic_year_level", None)
    if not year_class or not level:
        return False
    level_key = ssn_subject_level_key(
        " ".join(
            str(value or "")
            for value in (
                getattr(level, "name", None),
                getattr(level, "school_stage", None),
            )
        )
    )
    class_key = ssn_class_scope_key(getattr(year_class, "name", None))
    return (level_key == "secondary" and class_key == "form4") or (
        level_key == "middle" and class_key == "grade8"
    )


def _ssn_teacher_assignment_scope_from_form(exam, subject):
    """Resolve and validate the SSN-only level/class scope from an admin form."""
    integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=exam.id).first()
    core_year_id = (
        integration.core_exam.academic_year_id
        if integration and integration.core_exam
        else None
    )
    year_level_id = request.form.get("academic_year_level_id", type=int)
    year_class_id = request.form.get("academic_year_class_id", type=int)
    year_level = None
    year_class = None
    if not (year_level_id or year_class_id):
        return None, None, None
    if not core_year_id:
        return None, None, "Marka hore ku xidh core exam-ka si loo doorto Heer iyo Fasal sax ah."
    if year_level_id:
        year_level = AcademicYearLevel.query.filter_by(
            id=year_level_id,
            academic_year_id=core_year_id,
            is_active=True,
        ).first()
        if not year_level or not _is_ssn_level(year_level):
            return None, None, "Heerka la doortay kuma jiro core setup-ka SSN."
    if year_class_id:
        year_class = AcademicYearClass.query.filter_by(
            id=year_class_id,
            is_active=True,
        ).first()
        if not year_class or year_class.academic_year_level.academic_year_id != core_year_id:
            return None, None, "Fasalka la doortay kuma jiro sannad-dugsiyeedka core exam-kan."
        if not year_level:
            year_level = year_class.academic_year_level
        if year_class.academic_year_level_id != year_level.id:
            return None, None, "Heerka iyo fasalka la doortay isma laha."
        if not _is_ssn_class_for_level(year_class, year_level):
            return None, None, "Fasalkani kama tirsan Form 4 ama 8aad ee SSN."

    if subject and year_level:
        subject_mapping_query = (
            db.session.query(SsnExamSubjectCoreMap.id)
            .join(
                AcademicYearSubject,
                AcademicYearSubject.id == SsnExamSubjectCoreMap.core_year_subject_id,
            )
            .filter(
                SsnExamSubjectCoreMap.ssn_subject_id == subject.id,
                AcademicYearSubject.academic_year_id == core_year_id,
                AcademicYearSubject.academic_year_level_id == year_level.id,
                AcademicYearSubject.subject_kind == "exam",
                AcademicYearSubject.is_active.is_(True),
            )
        )
        if year_class:
            subject_mapping_query = subject_mapping_query.outerjoin(
                AcademicYearClassSubjectExclusion,
                (AcademicYearClassSubjectExclusion.academic_year_subject_id == AcademicYearSubject.id)
                & (AcademicYearClassSubjectExclusion.academic_year_class_id == year_class.id),
            ).filter(AcademicYearClassSubjectExclusion.id.is_(None))
        if subject_mapping_query.first() is None:
            return None, None, "Maaddadan kuma xirna Heerka/Fasalka la doortay. Sync Setup-ka core marka hore."
    return year_level, year_class, None


def _core_setup_offerings(integration):
    """Return only active exam subjects in the linked core year's SSN levels."""
    if not integration or not integration.core_exam:
        return []
    offerings = (
        AcademicYearSubject.query
        .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearSubject.academic_year_level_id)
        .filter(
            AcademicYearSubject.academic_year_id == integration.core_exam.academic_year_id,
            AcademicYearSubject.subject_kind == "exam",
            AcademicYearSubject.is_active.is_(True),
            AcademicYearSubject.legacy_subject_id.isnot(None),
            AcademicYearLevel.is_active.is_(True),
        )
        .order_by(AcademicYearLevel.sort_order, AcademicYearSubject.sort_order, AcademicYearSubject.name)
        .all()
    )
    return [offering for offering in offerings if _is_ssn_level(offering.academic_year_level)]


def _core_setup_levels(integration):
    if not integration or not integration.core_exam:
        return []
    return [
        level for level in AcademicYearLevel.query
        .filter_by(academic_year_id=integration.core_exam.academic_year_id, is_active=True)
        .order_by(AcademicYearLevel.sort_order, AcademicYearLevel.name)
        .all()
        if _is_ssn_level(level)
    ]


def _new_ssn_paper_code():
    """Create a non-guessable manual code for one SSN answer paper."""
    return f"PB-{secrets.token_hex(6).upper()}"


def _new_ssn_paper_token():
    """Create the opaque token embedded in an SSN paper QR code."""
    return secrets.token_urlsafe(32)


@ssn_exam_bp.get("/")
@ssn_admin_required
def index():
    organization = _organization()
    exams = (
        SsnJointExam.query
        .filter_by(organization_id=organization.id)
        .order_by(SsnJointExam.created_at.desc())
        .all()
    )
    school_counts = dict(
        db.session.query(SsnExamSchool.exam_id, func.count(SsnExamSchool.id))
        .filter(SsnExamSchool.exam_id.in_([exam.id for exam in exams] or [-1]))
        .group_by(SsnExamSchool.exam_id)
        .all()
    )
    candidate_counts = dict(
        db.session.query(SsnExamCandidate.exam_id, func.count(SsnExamCandidate.id))
        .filter(SsnExamCandidate.exam_id.in_([exam.id for exam in exams] or [-1]))
        .group_by(SsnExamCandidate.exam_id)
        .all()
    )
    pending_change_request_counts = dict(
        db.session.query(
            SsnCandidateChangeRequest.exam_id,
            func.count(SsnCandidateChangeRequest.id),
        )
        .filter(
            SsnCandidateChangeRequest.exam_id.in_([exam.id for exam in exams] or [-1]),
            SsnCandidateChangeRequest.status == "pending",
        )
        .group_by(SsnCandidateChangeRequest.exam_id)
        .all()
    )
    return render_template(
        "admin/ssn_exams/index.html",
        organization=organization,
        exams=exams,
        school_counts=school_counts,
        candidate_counts=candidate_counts,
        pending_change_request_counts=pending_change_request_counts,
        pending_change_request_total=sum(pending_change_request_counts.values()),
        pending_change_request_exam=next(
            (exam for exam in exams if pending_change_request_counts.get(exam.id, 0)),
            exams[0] if exams else None,
        ),
    )


@ssn_exam_bp.post("/create")
@ssn_admin_required
def create_exam():
    organization = _organization()
    title = (request.form.get("title") or "").strip()
    academic_year_label = (request.form.get("academic_year_label") or "").strip() or None
    level_scope = SSN_LEVEL_SCOPE
    notes = (request.form.get("notes") or "").strip() or None
    if not title:
        flash("Magaca imtixaanka waa qasab.", "warning")
        return redirect(url_for("ssn_exam.index"))
    try:
        official_date = _parse_date(request.form.get("official_date"))
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("ssn_exam.index"))
    try:
        logo_path = _upload_exam_logo(request.files.get("logo"))
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("ssn_exam.index"))
    exam = SsnJointExam(
        organization_id=organization.id,
        exam_code=_new_internal_exam_code(),
        title=title,
        logo_path=logo_path,
        academic_year_label=academic_year_label,
        official_date=official_date,
        level_scope=SSN_LEVEL_SCOPE,
        status="draft",
        notes=notes,
        created_by_id=current_user.id,
    )
    if logo_path:
        organization.logo_path = logo_path
    db.session.add(exam)
    db.session.commit()
    flash("SSN joint exam foundation-ka waa la abuuray.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/edit")
@ssn_admin_required
def edit_exam(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    title = (request.form.get("title") or "").strip()
    academic_year_label = (request.form.get("academic_year_label") or "").strip() or None
    level_scope = SSN_LEVEL_SCOPE
    notes = (request.form.get("notes") or "").strip() or None
    if not title:
        flash("Magaca imtixaanka waa qasab.", "warning")
        return redirect(url_for("ssn_exam.index"))
    try:
        official_date = _parse_date(request.form.get("official_date"))
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("ssn_exam.index"))
    try:
        logo_path = _upload_exam_logo(request.files.get("logo"))
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("ssn_exam.index"))
    exam.title = title
    if logo_path:
        exam.logo_path = logo_path
        exam.organization.logo_path = logo_path
    exam.academic_year_label = academic_year_label
    exam.official_date = official_date
    exam.level_scope = SSN_LEVEL_SCOPE
    exam.notes = notes
    db.session.commit()
    flash("SSN exam-ka waa la cusboonaysiiyey.", "success")
    return redirect(url_for("ssn_exam.index"))


@ssn_exam_bp.get("/<int:exam_id>")
@ssn_admin_required
def detail(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    schools = (
        SsnExamSchool.query
        .filter_by(exam_id=exam.id)
        .join(SsnExamSchool.school)
        .order_by(SsnSchool.name.asc())
        .all()
    )
    repaired_deleted_ids = repair_deleted_school_student_ids(
        organization_id=exam.organization_id,
    )
    if repaired_deleted_ids:
        db.session.commit()
    next_school_student_id = (
        preview_next_school_student_id(schools[0])
        if schools else None
    )
    candidates = (
        SsnExamCandidate.query
        .filter(
            SsnExamCandidate.exam_id == exam.id,
            SsnExamCandidate.status != "deleted",
        )
        .join(SsnExamCandidate.exam_school)
        .join(SsnExamSchool.school)
        .order_by(SsnSchool.name.asc(), SsnExamCandidate.full_name_snapshot.asc())
        .all()
    )
    grouped_levels = (
        db.session.query(
            SsnExamCandidate.exam_school_id,
            SsnExamCandidate.level_label,
            SsnExamCandidate.gender_snapshot,
            func.count(SsnExamCandidate.id),
        )
        .filter(
            SsnExamCandidate.exam_id == exam.id,
            SsnExamCandidate.status != "deleted",
        )
        .group_by(
            SsnExamCandidate.exam_school_id,
            SsnExamCandidate.level_label,
            SsnExamCandidate.gender_snapshot,
        )
        .all()
    )
    school_stats = {
        membership.id: {
            "form4_total": 0,
            "form4_boys": 0,
            "form4_girls": 0,
            "grade8_total": 0,
            "grade8_boys": 0,
            "grade8_girls": 0,
            "total": 0,
        }
        for membership in schools
    }
    empty_school_stats = {
        "form4_total": 0,
        "form4_boys": 0,
        "form4_girls": 0,
        "grade8_total": 0,
        "grade8_boys": 0,
        "grade8_girls": 0,
        "total": 0,
    }
    for exam_school_id, level_label, gender, count in grouped_levels:
        stats = school_stats.setdefault(exam_school_id, empty_school_stats.copy())
        stats["total"] += count
        if is_secondary_level(level_label):
            level_key = "form4"
        elif is_middle_level(level_label):
            level_key = "grade8"
        else:
            continue
        stats[f"{level_key}_total"] += count
        gender_key = _gender_bucket(gender)
        if gender_key:
            stats[f"{level_key}_{gender_key}"] += count
    core_exams = Exam.query.filter_by(is_active=True).order_by(Exam.academic_year_id.desc(), Exam.sort_order.asc(), Exam.name.asc()).all()
    integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=exam.id).first()
    core_setup_offerings = _core_setup_offerings(integration)
    core_setup_levels = _core_setup_levels(integration)
    core_setup_classes = [
        year_class
        for level in core_setup_levels
        for year_class in AcademicYearClass.query
        .filter_by(academic_year_level_id=level.id, is_active=True)
        .order_by(AcademicYearClass.sort_order, AcademicYearClass.name)
        .all()
        if _is_ssn_class_for_level(year_class, level)
    ]
    subjects = (
        SsnExamSubject.query
        .filter_by(exam_id=exam.id)
        .order_by(SsnExamSubject.sort_order.asc(), SsnExamSubject.name.asc())
        .all()
    )
    # Load every subject-to-core-level bridge once. The old path accessed
    # ``subject.core_maps`` inside the subject/level loop, which produced one
    # lazy query per subject before the page could render.
    core_subject_maps = {}
    subject_mapping_rows = ssn_subject_core_mappings(exam.id)
    for mapping in subject_mapping_rows:
        core_subject_maps.setdefault(mapping.ssn_subject_id, []).append(mapping)
    subject_max_scores_by_level = {
        subject.id: {
            key: ssn_subject_max_score(exam.id, subject, level.name)
            for level in core_setup_levels
            for key in [ssn_subject_level_key(level.name)]
            if key and any(
                getattr(mapping.core_year_subject, "academic_year_level_id", None) == level.id
                for mapping in core_subject_maps.get(subject.id, [])
            )
        }
        for subject in subjects
    }
    subject_level_groups = ssn_subject_level_groups(exam.id, subjects)
    subject_level_ids = {
        subject_id: sorted({mapping.core_year_subject.academic_year_level_id for mapping in mappings})
        for subject_id, mappings in core_subject_maps.items()
    }
    teacher_assignments = (
        SsnTeacherAssignment.query
        .filter_by(exam_id=exam.id, is_active=True)
        .order_by(SsnTeacherAssignment.created_at.desc())
        .all()
    )
    candidate_change_requests = (
        SsnCandidateChangeRequest.query
        .options(
            joinedload(SsnCandidateChangeRequest.candidate)
            .joinedload(SsnExamCandidate.exam_school)
            .joinedload(SsnExamSchool.school),
            joinedload(SsnCandidateChangeRequest.requested_by_account),
        )
        .filter_by(exam_id=exam.id, status="pending")
        .order_by(SsnCandidateChangeRequest.created_at.asc())
        .all()
    )
    pending_change_request_count = (
        SsnCandidateChangeRequest.query
        .filter_by(exam_id=exam.id, status="pending")
        .count()
    )
    candidate_change_request_rows = []
    for change_request in candidate_change_requests:
        try:
            before = json.loads(change_request.before_json or "{}")
            proposed = json.loads(change_request.proposed_json or "{}")
        except (TypeError, ValueError):
            before, proposed = {}, {}
        changed_fields = [
            (label, before.get(field), proposed.get(field))
            for field, label in (
                ("full_name", "Magaca"),
                ("mother_name", "Hooyada"),
                ("phone", "Teleefanka"),
                ("gender", "Jinsiga"),
                ("level_label", "Heerka"),
                ("class_label", "Fasalka"),
                ("photo_path_snapshot", "Sawirka"),
            )
            if before.get(field) != proposed.get(field)
        ]
        candidate_change_request_rows.append({
            "request": change_request,
            "before": before,
            "proposed": proposed,
            "changed_fields": changed_fields,
        })
    teachers = (
        Teacher.query
        .filter(Teacher.is_active.is_(True), Teacher.employment_status == "Active")
        .order_by(Teacher.full_name.asc())
        .all()
    )
    mapped_count = (
        SsnCandidateCoreMap.query
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateCoreMap.candidate_id)
        .filter(
            SsnCandidateCoreMap.ssn_exam_id == exam.id,
            SsnExamCandidate.status != "deleted",
        )
        .count()
    )
    source_candidate_count = (
        SsnExamCandidate.query
        .filter(
            SsnExamCandidate.exam_id == exam.id,
            SsnExamCandidate.source_type == "copied",
            SsnExamCandidate.status != "deleted",
        )
        .count()
    )
    unmapped_count = max(len(candidates) - mapped_count, 0)
    legacy_candidate_count = (
        SsnExamCandidate.query
        .join(SsnExamCandidate.exam)
        .filter(
            SsnJointExam.organization_id == exam.organization_id,
            SsnExamCandidate.global_student_serial.is_(None),
        )
        .count()
    )
    # Group the already-loaded roster in one pass. Repeated list membership
    # scans here made the detail page O(schools * candidates), which became
    # noticeable as the SSN roster grew.
    candidates_by_school = {}
    for candidate in candidates:
        candidates_by_school.setdefault(candidate.exam_school_id, []).append(candidate)
    school_candidate_groups = []
    for membership in schools:
        school_candidates = candidates_by_school.get(membership.id, [])
        form4_candidates = []
        grade8_candidates = []
        other_candidates = []
        for candidate in school_candidates:
            if is_secondary_level(candidate.level_label):
                form4_candidates.append(candidate)
            elif is_middle_level(candidate.level_label):
                grade8_candidates.append(candidate)
            else:
                other_candidates.append(candidate)
        school_candidate_groups.append({
            "membership": membership,
            "candidates": school_candidates,
            "form4_candidates": form4_candidates,
            "grade8_candidates": grade8_candidates,
            "other_candidates": other_candidates,
            "stats": school_stats.get(membership.id, empty_school_stats.copy()),
        })
    return render_template(
        "admin/ssn_exams/detail.html",
        exam=exam,
        schools=schools,
        candidates=candidates,
        school_candidate_groups=school_candidate_groups,
        school_stats=school_stats,
        core_exams=core_exams,
        subjects=subjects,
        subject_max_scores_by_level=subject_max_scores_by_level,
        subject_level_groups=subject_level_groups,
        core_setup_offerings=core_setup_offerings,
        core_setup_levels=core_setup_levels,
        core_setup_classes=core_setup_classes,
        core_subject_maps=core_subject_maps,
        subject_level_ids=subject_level_ids,
        teacher_assignments=teacher_assignments,
        teachers=teachers,
        candidate_change_request_rows=candidate_change_request_rows,
        pending_change_request_count=pending_change_request_count,
        integration=integration,
        mapped_count=mapped_count,
        source_candidate_count=source_candidate_count,
        unmapped_count=unmapped_count,
        organization=exam.organization,
        legacy_candidate_count=legacy_candidate_count,
        next_school_student_id=next_school_student_id,
        class_options=_ssn_submission_class_options(),
    )


@ssn_exam_bp.get("/<int:exam_id>/candidate-change-requests")
@ssn_admin_required
def candidate_change_requests(exam_id):
    """Dedicated approval workspace for SSN candidate profile changes."""
    exam = SsnJointExam.query.get_or_404(exam_id)
    selected_status = (request.args.get("status") or "pending").strip().lower()
    if selected_status not in {"all", "pending", "approved", "rejected"}:
        selected_status = "pending"
    query_text = (request.args.get("q") or "").strip()
    schools = (
        SsnExamSchool.query
        .options(joinedload(SsnExamSchool.school))
        .filter(SsnExamSchool.exam_id == exam.id)
        .join(SsnExamSchool.school)
        .order_by(SsnSchool.name.asc())
        .all()
    )
    school_ids = {school.id for school in schools}
    selected_school_id = request.args.get("school_id", type=int)
    if selected_school_id not in school_ids:
        selected_school_id = None

    status_count_query = (
        db.session.query(
            SsnCandidateChangeRequest.status,
            func.count(SsnCandidateChangeRequest.id),
        )
        .filter(SsnCandidateChangeRequest.exam_id == exam.id)
    )
    if selected_school_id or query_text:
        status_count_query = (
            status_count_query
            .join(SsnCandidateChangeRequest.candidate)
        )
    if selected_school_id:
        status_count_query = status_count_query.filter(
            SsnExamCandidate.exam_school_id == selected_school_id
        )
    if query_text:
        pattern = f"%{query_text}%"
        status_count_query = (
            status_count_query
            .join(SsnExamCandidate.exam_school)
            .join(SsnExamSchool.school)
            .filter(or_(
                SsnExamCandidate.full_name_snapshot.ilike(pattern),
                SsnExamCandidate.school_student_id.ilike(pattern),
                SsnExamCandidate.candidate_code.ilike(pattern),
                SsnSchool.name.ilike(pattern),
            ))
        )
    status_counts = {
        status: count
        for status, count in status_count_query.group_by(SsnCandidateChangeRequest.status).all()
    }
    request_query = (
        SsnCandidateChangeRequest.query
        .options(
            joinedload(SsnCandidateChangeRequest.candidate)
            .joinedload(SsnExamCandidate.exam_school)
            .joinedload(SsnExamSchool.school),
            joinedload(SsnCandidateChangeRequest.requested_by_account),
            joinedload(SsnCandidateChangeRequest.decided_by),
        )
        .filter(SsnCandidateChangeRequest.exam_id == exam.id)
    )
    if selected_status != "all":
        request_query = request_query.filter(SsnCandidateChangeRequest.status == selected_status)
    if selected_school_id or query_text:
        request_query = request_query.join(SsnCandidateChangeRequest.candidate)
    if selected_school_id:
        request_query = request_query.filter(SsnExamCandidate.exam_school_id == selected_school_id)
    if query_text:
        pattern = f"%{query_text}%"
        request_query = (
            request_query
            .join(SsnExamCandidate.exam_school)
            .join(SsnExamSchool.school)
            .filter(or_(
                SsnExamCandidate.full_name_snapshot.ilike(pattern),
                SsnExamCandidate.school_student_id.ilike(pattern),
                SsnExamCandidate.candidate_code.ilike(pattern),
                SsnSchool.name.ilike(pattern),
            ))
        )
    change_requests = (
        request_query
        .order_by(SsnCandidateChangeRequest.created_at.desc(), SsnCandidateChangeRequest.id.desc())
        .limit(200)
        .all()
    )
    rows = [_candidate_change_request_row(item) for item in change_requests]
    student_groups = []
    groups_by_candidate = {}
    for row in rows:
        candidate = row["request"].candidate
        group = groups_by_candidate.get(candidate.id)
        if group is None:
            group = {
                "candidate": candidate,
                "rows": [],
                "pending_count": 0,
                "approved_count": 0,
                "rejected_count": 0,
            }
            groups_by_candidate[candidate.id] = group
            student_groups.append(group)
        group["rows"].append(row)
        status_key = row["request"].status
        if status_key == "pending":
            group["pending_count"] += 1
        elif status_key == "approved":
            group["approved_count"] += 1
        elif status_key == "rejected":
            group["rejected_count"] += 1
    selected_school_name = next(
        (school.school.name for school in schools if school.id == selected_school_id),
        "Dhammaan dugsiyada",
    )
    return render_template(
        "admin/ssn_exams/candidate_change_requests.html",
        exam=exam,
        rows=rows,
        selected_status=selected_status,
        query_text=query_text,
        schools=schools,
        selected_school_id=selected_school_id,
        selected_school_name=selected_school_name,
        status_counts=status_counts,
        total_count=sum(status_counts.values()),
        student_groups=student_groups,
    )


@ssn_exam_bp.get("/<int:exam_id>/audit")
@ssn_admin_required
def audit_history(exam_id):
    """Show the isolated, append-only audit trail for one SSN exam.

    This page intentionally reads SSN-owned records only. It is a review
    surface for the existing audit events and histories; it does not merge
    the legacy EMS audit stream into the SSN workspace.
    """
    exam = SsnJointExam.query.get_or_404(exam_id)
    query_text = (request.args.get("q") or "").strip()
    event_type = (request.args.get("event_type") or "").strip()
    page = max(request.args.get("page", 1, type=int) or 1, 1)
    per_page = 80

    event_query = SsnAuditEvent.query.filter(SsnAuditEvent.exam_id == exam.id)
    if event_type:
        event_query = event_query.filter(SsnAuditEvent.event_type == event_type)
    if query_text:
        pattern = f"%{query_text}%"
        matching_candidate_ids = [
            candidate_id
            for (candidate_id,) in (
                db.session.query(SsnExamCandidate.id)
                .filter(SsnExamCandidate.exam_id == exam.id)
                .filter(or_(
                    SsnExamCandidate.full_name_snapshot.ilike(pattern),
                    SsnExamCandidate.school_student_id.ilike(pattern),
                    SsnExamCandidate.candidate_code.ilike(pattern),
                ))
                .all()
            )
        ]
        candidate_event_matches = [
            SsnAuditEvent.details_json.ilike(f'%"candidate_id": {candidate_id}%')
            for candidate_id in matching_candidate_ids
        ]
        candidate_event_matches.extend(
            SsnAuditEvent.details_json.ilike(f'%"candidate_id":"{candidate_id}"%')
            for candidate_id in matching_candidate_ids
        )
        event_query = event_query.filter(or_(
            SsnAuditEvent.module.ilike(pattern),
            SsnAuditEvent.action.ilike(pattern),
            SsnAuditEvent.details_json.ilike(pattern),
            SsnAuditEvent.ip_address.ilike(pattern),
            *candidate_event_matches,
        ))

    event_total = event_query.count()
    events = (
        event_query
        .order_by(SsnAuditEvent.created_at.desc(), SsnAuditEvent.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    event_type_labels = {
        "candidate_workflow": "Candidate workflow",
        "result_workflow": "Result workflow",
        "import": "Import",
        "reference_code": "Reference code",
        "paper_workflow": "Paper workflow",
        "seat_workflow": "Seat workflow",
        "exam_workflow": "Exam workflow",
    }
    action_labels = {
        "candidate_change_requested": "Change Request la diray",
        "candidate_change_approved": "Change Request la ansixiyey",
        "candidate_change_rejected": "Change Request la diiday",
        "saved_draft": "Draft la kaydiyey",
        "submitted_for_review": "Natiijo Review loo diray",
        "returned_to_draft": "Natiijo Draft loogu celiyey",
        "approved": "Natiijo la ansixiyey",
        "published_and_locked": "Natiijo la daabacay oo la xiray",
        "reopened_for_correction": "Natiijo Published dib loo furay",
        "import_created": "Import la kaydiyey",
        "candidate_created": "Arday SSN la abuuray",
        "candidate_deleted": "Arday SSN la tirtiray",
    }

    details_by_event = {}
    candidate_ids = set()
    school_ids = set()
    user_ids = set()
    for event in events:
        try:
            details = json.loads(event.details_json or "{}")
        except (TypeError, ValueError):
            details = {}
        if not isinstance(details, dict):
            details = {"value": details}
        details_by_event[event.id] = details
        raw_candidate_id = details.get("candidate_id")
        if str(raw_candidate_id or "").isdigit():
            candidate_ids.add(int(raw_candidate_id))
        if event.school_id:
            school_ids.add(event.school_id)
        if event.user_id:
            user_ids.add(event.user_id)

    candidate_map = {}
    if candidate_ids:
        candidate_map = {
            item.id: item
            for item in (
                SsnExamCandidate.query
                .options(joinedload(SsnExamCandidate.exam_school).joinedload(SsnExamSchool.school))
                .filter(
                    SsnExamCandidate.exam_id == exam.id,
                    SsnExamCandidate.id.in_(candidate_ids),
                )
                .all()
            )
        }
    school_map = {
        item.id: item
        for item in SsnSchool.query.filter(SsnSchool.id.in_(school_ids)).all()
    } if school_ids else {}
    user_map = {
        item.id: item
        for item in User.query.filter(User.id.in_(user_ids)).all()
    } if user_ids else {}

    event_rows = []
    for event in events:
        details = details_by_event.get(event.id, {})
        raw_candidate_id = details.get("candidate_id")
        candidate = candidate_map.get(int(raw_candidate_id)) if str(raw_candidate_id or "").isdigit() else None
        actor = user_map.get(event.user_id)
        if actor:
            actor_label = actor.full_name or actor.username
        elif event.user_id:
            actor_label = f"User #{event.user_id}"
        elif event.module == "SSN School Portal":
            actor_label = "School portal"
        else:
            actor_label = "System / unknown"
        detail_parts = []
        for key in ("points", "state", "reason", "result_id", "subject_id", "change_request_id", "import_batch_id", "seat_assignments_reset"):
            value = details.get(key)
            if value not in (None, ""):
                label = {
                    "points": "Dhibco",
                    "state": "Xaalad",
                    "reason": "Sabab",
                    "result_id": "Result",
                    "subject_id": "Maaddo",
                    "change_request_id": "Request",
                    "import_batch_id": "Import",
                    "seat_assignments_reset": "Kuraas la furay",
                }.get(key, key)
                detail_parts.append(f"{label}: {value}")
        event_rows.append({
            "event": event,
            "candidate": candidate,
            "candidate_name": (candidate.full_name_snapshot if candidate else details.get("candidate_name") or details.get("full_name")),
            "candidate_code": (candidate.candidate_code if candidate else details.get("candidate_code")),
            "school": school_map.get(event.school_id),
            "actor": actor_label,
            "action_label": action_labels.get(event.action, event.action or "Dhacdo"),
            "type_label": event_type_labels.get(event.event_type, event.event_type or "SSN"),
            "details": "; ".join(detail_parts) or "Faahfaahin gaar ah lama qorin.",
        })

    change_requests = (
        SsnCandidateChangeRequest.query
        .options(
            joinedload(SsnCandidateChangeRequest.candidate)
            .joinedload(SsnExamCandidate.exam_school)
            .joinedload(SsnExamSchool.school),
            joinedload(SsnCandidateChangeRequest.requested_by_account),
            joinedload(SsnCandidateChangeRequest.decided_by),
        )
        .filter(SsnCandidateChangeRequest.exam_id == exam.id)
        .order_by(SsnCandidateChangeRequest.created_at.desc(), SsnCandidateChangeRequest.id.desc())
        .limit(120)
        .all()
    )
    import_batches = (
        SsnCandidateImportBatch.query
        .filter(SsnCandidateImportBatch.exam_id == exam.id)
        .order_by(SsnCandidateImportBatch.created_at.desc(), SsnCandidateImportBatch.id.desc())
        .limit(80)
        .all()
    )
    import_school_map = {
        item.id: item
        for item in SsnSchool.query.filter(SsnSchool.id.in_({batch.school_id for batch in import_batches})).all()
    } if import_batches else {}
    result_changes = (
        SsnResultChangeRequest.query
        .join(SsnCandidateResult, SsnCandidateResult.id == SsnResultChangeRequest.result_id)
        .filter(SsnCandidateResult.exam_id == exam.id)
        .options(
            joinedload(SsnResultChangeRequest.result)
            .joinedload(SsnCandidateResult.candidate)
            .joinedload(SsnExamCandidate.exam_school)
            .joinedload(SsnExamSchool.school),
            joinedload(SsnResultChangeRequest.result).joinedload(SsnCandidateResult.subject),
        )
        .order_by(SsnResultChangeRequest.created_at.desc(), SsnResultChangeRequest.id.desc())
        .limit(120)
        .all()
    )

    result_rows = SsnCandidateResult.query.filter_by(exam_id=exam.id).all()
    result_phase_counts = {phase: 0 for phase in ("draft", "submitted", "approved", "locked")}
    for result in result_rows:
        phase = _ssn_result_phase(result.status)
        result_phase_counts[phase] = result_phase_counts.get(phase, 0) + 1
    change_request_total = SsnCandidateChangeRequest.query.filter_by(exam_id=exam.id).count()
    result_change_total = (
        SsnResultChangeRequest.query
        .join(SsnCandidateResult, SsnCandidateResult.id == SsnResultChangeRequest.result_id)
        .filter(SsnCandidateResult.exam_id == exam.id)
        .count()
    )
    summary = {
        "events": SsnAuditEvent.query.filter_by(exam_id=exam.id).count(),
        "candidates": SsnExamCandidate.query.filter_by(exam_id=exam.id).count(),
        "imports": SsnCandidateImportBatch.query.filter_by(exam_id=exam.id).count(),
        "change_requests": change_request_total,
        "result_changes": result_change_total,
        "results": len(result_rows),
    }
    page_count = max((event_total + per_page - 1) // per_page, 1)
    return render_template(
        "admin/ssn_exams/audit_history.html",
        exam=exam,
        event_rows=event_rows,
        event_total=event_total,
        page=page,
        page_count=page_count,
        query_text=query_text,
        event_type=event_type,
        event_type_labels=event_type_labels,
        action_labels=action_labels,
        summary=summary,
        change_requests=change_requests,
        import_batches=import_batches,
        import_school_map=import_school_map,
        result_changes=result_changes,
        result_phase_counts=result_phase_counts,
    )


@ssn_exam_bp.get("/<int:exam_id>/duplicates")
@ssn_admin_required
def duplicates(exam_id):
    """Show exact and suspicious duplicate candidates for one SSN exam."""
    exam = SsnJointExam.query.get_or_404(exam_id)
    candidates = (
        SsnExamCandidate.query
        .filter(
            SsnExamCandidate.exam_id == exam.id,
            SsnExamCandidate.status != "deleted",
        )
        .options(
            joinedload(SsnExamCandidate.exam_school).joinedload(SsnExamSchool.school),
        )
        .order_by(SsnExamCandidate.full_name_snapshot.asc(), SsnExamCandidate.id.asc())
        .all()
    )
    groups = find_candidate_duplicate_groups(candidates)
    return render_template(
        "admin/ssn_exams/duplicates.html",
        exam=exam,
        groups=groups,
        candidate_count=len(candidates),
        exact_count=sum(1 for group in groups if group["kind"] == "exact"),
        suspicious_count=sum(1 for group in groups if group["kind"] == "suspicious"),
        flagged_candidate_count=len({member.id for group in groups for member in group["members"]}),
    )


@ssn_exam_bp.post("/<int:exam_id>/subjects/sync-core")
@ssn_admin_required
def sync_core_subjects(exam_id):
    """Copy core Setup subject identities into the isolated SSN exam scope."""
    exam = SsnJointExam.query.get_or_404(exam_id)
    if exam.status not in {"draft", "registration"}:
        flash("Maadooyinka lama sync-gareyn karo marka exam-ku xirmo.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=exam.id).first()
    if not integration:
        flash("Marka hore ku xidh core exam-ka rasmiga ah.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    offerings = _core_setup_offerings(integration)
    if not offerings:
        flash("Setup-ka core kama helin maadooyin active ah oo imtixaan ee Dugsi Sare ama Dugsi Dhexe.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    existing_by_name = {
        " ".join((subject.name or "").casefold().split()): subject
        for subject in SsnExamSubject.query.filter_by(exam_id=exam.id).all()
    }
    next_order = max((subject.sort_order for subject in existing_by_name.values()), default=0)
    created = 0
    linked = 0
    for offering in offerings:
        key = " ".join((offering.name or "").casefold().split())
        subject = existing_by_name.get(key)
        if not subject:
            next_order += 1
            subject = SsnExamSubject(
                exam_id=exam.id,
                name=offering.name,
                max_score=offering.max_score,
                sort_order=next_order,
                is_active=True,
            )
            db.session.add(subject)
            db.session.flush()
            existing_by_name[key] = subject
            created += 1
        elif not SsnCandidateResult.query.filter_by(subject_id=subject.id).first():
            subject.max_score = offering.max_score

        mapping = SsnExamSubjectCoreMap.query.filter_by(
            ssn_subject_id=subject.id,
            core_year_subject_id=offering.id,
        ).first()
        if not mapping:
            if not offering.legacy_subject_id:
                continue
            db.session.add(SsnExamSubjectCoreMap(
                ssn_subject_id=subject.id,
                core_year_subject_id=offering.id,
                core_subject_id=offering.legacy_subject_id,
            ))
            linked += 1
    db.session.commit()
    flash(f"Setup-ka core waa la akhriyey: {created} maado cusub, {linked} xiriir SSN ah ayaa la sameeyey.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/teacher-assignments")
@ssn_admin_required
def create_teacher_assignment(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    if exam.status not in {"draft", "registration"}:
        flash("Xilsaarista macallimiinta waxaa la beddeli karaa oo keliya inta exam-ku yahay qabyo ama diiwaangelin.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    try:
        teacher_id = int(request.form.get("teacher_id"))
    except (TypeError, ValueError):
        flash("Dooro macallin sax ah.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    teacher = Teacher.query.filter_by(id=teacher_id, is_active=True, employment_status="Active").first()
    if not teacher:
        flash("Macallinka la doortay lama xaqiijin karin.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    subject_id = request.form.get("subject_id", type=int)
    subject = None
    if subject_id:
        subject = SsnExamSubject.query.filter_by(
            id=subject_id,
            exam_id=exam.id,
            is_active=True,
        ).first()
        if not subject:
            flash("Maaddada la doortay kuma jirto SSN exam-kan.", "warning")
            return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    year_level, year_class, scope_error = _ssn_teacher_assignment_scope_from_form(exam, subject)
    if scope_error:
        flash(scope_error, "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    assignment_key = SsnTeacherAssignment.make_assignment_key(
        exam.id,
        teacher.id,
        subject.id if subject else None,
        None,
        year_level.id if year_level else None,
        year_class.id if year_class else None,
    )
    duplicate = SsnTeacherAssignment.query.filter(
        SsnTeacherAssignment.exam_id == exam.id,
        SsnTeacherAssignment.teacher_id == teacher.id,
        SsnTeacherAssignment.assignment_key == assignment_key,
    ).first()
    # Rows created before the scope key was introduced remain usable.
    if not duplicate:
        duplicate = SsnTeacherAssignment.query.filter_by(
            exam_id=exam.id,
            teacher_id=teacher.id,
            ssn_subject_id=subject.id if subject else None,
            exam_school_id=None,
            academic_year_level_id=year_level.id if year_level else None,
            academic_year_class_id=year_class.id if year_class else None,
        ).first()
    if duplicate:
        duplicate.assignment_key = assignment_key
        if not duplicate.is_active:
            duplicate.is_active = True
            db.session.commit()
            flash("Xilsaaristii hore ayaa dib loo hawlgeliyey.", "success")
        else:
            scope_label = subject.name if subject else "dhammaan maadooyinka"
            flash(f"{teacher.full_name} hore ayaa loogu xilsaaray {scope_label}.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    db.session.add(SsnTeacherAssignment(
        exam_id=exam.id,
        teacher_id=teacher.id,
        ssn_subject_id=subject.id if subject else None,
        academic_year_level_id=year_level.id if year_level else None,
        academic_year_class_id=year_class.id if year_class else None,
        assignment_key=assignment_key,
        created_by_id=current_user.id,
    ))
    db.session.commit()
    scope_label = " · ".join(
        item for item in (
            year_level.name if year_level else "Dhammaan heerarka",
            year_class.name if year_class else "Dhammaan fasallada",
            subject.name if subject else "Dhammaan maaddooyinka",
        )
    )
    flash(f"{teacher.full_name} waxaa loo xilsaaray {scope_label} ee SSN exam-kan.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/teacher-assignments/<int:assignment_id>/edit")
@ssn_admin_required
def edit_teacher_assignment(exam_id, assignment_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    assignment = SsnTeacherAssignment.query.filter_by(
        id=assignment_id,
        exam_id=exam.id,
    ).first_or_404()
    if exam.status not in {"draft", "registration"}:
        flash("Xilsaarista macallimiinta lama beddeli karo marka exam-ku xirmo.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    teacher_id = request.form.get("teacher_id", type=int)
    teacher = Teacher.query.filter_by(
        id=teacher_id,
        is_active=True,
        employment_status="Active",
    ).first()
    if not teacher:
        flash("Macallinka la doortay lama xaqiijin karin.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    subject_id = request.form.get("subject_id", type=int)
    subject = None
    if subject_id:
        subject = SsnExamSubject.query.filter_by(
            id=subject_id,
            exam_id=exam.id,
            is_active=True,
        ).first()
        if not subject:
            flash("Maaddada la doortay kuma jirto SSN exam-kan.", "warning")
            return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    year_level, year_class, scope_error = _ssn_teacher_assignment_scope_from_form(exam, subject)
    if scope_error:
        flash(scope_error, "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    subject_scope_id = subject.id if subject else None
    level_scope_id = year_level.id if year_level else None
    class_scope_id = year_class.id if year_class else None
    assignment_key = SsnTeacherAssignment.make_assignment_key(
        exam.id,
        teacher.id,
        subject_scope_id,
        None,
        level_scope_id,
        class_scope_id,
    )
    duplicate = SsnTeacherAssignment.query.filter(
        SsnTeacherAssignment.id != assignment.id,
        SsnTeacherAssignment.exam_id == exam.id,
        SsnTeacherAssignment.teacher_id == teacher.id,
        SsnTeacherAssignment.assignment_key == assignment_key,
    ).first()
    if not duplicate:
        duplicate = SsnTeacherAssignment.query.filter(
            SsnTeacherAssignment.id != assignment.id,
            SsnTeacherAssignment.exam_id == exam.id,
            SsnTeacherAssignment.teacher_id == teacher.id,
            SsnTeacherAssignment.ssn_subject_id == subject_scope_id,
            SsnTeacherAssignment.exam_school_id.is_(None),
            SsnTeacherAssignment.academic_year_level_id == level_scope_id,
            SsnTeacherAssignment.academic_year_class_id == class_scope_id,
        ).first()
    if duplicate:
        flash("Xilsaaristan hore ayay ugu jirtaa macallinkan isla Heer/Fasal/Maaddo.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    assignment.teacher_id = teacher.id
    assignment.ssn_subject_id = subject_scope_id
    assignment.exam_school_id = None
    assignment.academic_year_level_id = level_scope_id
    assignment.academic_year_class_id = class_scope_id
    assignment.assignment_key = assignment_key
    db.session.commit()
    flash("Xilsaarista macallinka si guul leh ayaa loo cusboonaysiiyey.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/teacher-assignments/<int:assignment_id>/delete")
@ssn_admin_required
def delete_teacher_assignment(exam_id, assignment_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    assignment = SsnTeacherAssignment.query.filter_by(id=assignment_id, exam_id=exam_id).first_or_404()
    if exam.status not in {"draft", "registration"}:
        flash("Xilsaarista lama tirtiri karo marka exam-ku xirmo.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    if (request.form.get("confirm_delete") or "").strip().upper() != "TIRTIR":
        flash("Tirtiridda lama fulin: geli TIRTIR si aad u xaqiijiso.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    db.session.delete(assignment)
    db.session.commit()
    flash("Xilsaaristii macallinka waa laga saaray SSN exam-kan.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam_id))


@ssn_exam_bp.post("/<int:exam_id>/subjects")
@ssn_admin_required
def create_ssn_subject(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    if exam.status not in {"draft", "registration"}:
        flash("Maadooyinka waxaa la beddeli karaa oo keliya inta exam-ku yahay qabyo ama diiwaangelin.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    name = " ".join((request.form.get("name") or "").split())
    if not name or len(name) > 160:
        flash("Magaca maadadu waa qasab, wuxuuna ka yaraanayaa 160 xaraf.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    if any((subject.name or "").casefold() == name.casefold() for subject in exam.subjects):
        flash("Maadadan hore ayay exam-kan ugu jirtaa.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    try:
        max_score = _parse_ssn_max_score(request.form.get("max_score"))
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    try:
        sort_order = int(request.form.get("sort_order") or len(exam.subjects) + 1)
    except (TypeError, ValueError):
        sort_order = len(exam.subjects) + 1
    subject = SsnExamSubject(
        exam_id=exam.id,
        name=name,
        max_score=max_score,
        sort_order=max(sort_order, 1),
        is_active=True,
    )
    db.session.add(subject)
    db.session.commit()
    flash(f"Maadada {name} si sax ah ayaa loogu daray SSN exam-kan.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/subjects/<int:subject_id>/edit")
@ssn_admin_required
def edit_ssn_subject(exam_id, subject_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    subject = SsnExamSubject.query.filter_by(id=subject_id, exam_id=exam.id).first_or_404()
    if exam.status not in {"draft", "registration"}:
        flash("Maadadan hadda lama beddeli karo; exam-ku wuxuu galay marxalad xiran.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    name = " ".join((request.form.get("name") or "").split())
    if not name or len(name) > 160:
        flash("Magaca maadadu waa qasab.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    if any(
        other.id != subject.id and (other.name or "").casefold() == name.casefold()
        for other in exam.subjects
    ):
        flash("Magac maado oo la mid ah ayaa exam-kan hore ugu jira.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    try:
        max_score = _parse_ssn_max_score(request.form.get("max_score"))
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    highest_points = db.session.query(func.max(SsnCandidateResult.points)).filter_by(subject_id=subject.id).scalar()
    if highest_points is not None and max_score < highest_points:
        flash("Max score cusub kama yaraan karo natiijo hore loo geliyey.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    subject.name = name
    subject.max_score = max_score
    try:
        subject.sort_order = max(int(request.form.get("sort_order") or subject.sort_order), 1)
    except (TypeError, ValueError):
        pass
    db.session.commit()
    flash("Maadada SSN waa la cusboonaysiiyey.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/subjects/<int:subject_id>/delete")
@ssn_admin_required
def delete_ssn_subject(exam_id, subject_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    subject = SsnExamSubject.query.filter_by(id=subject_id, exam_id=exam.id).first_or_404()
    if exam.status not in {"draft", "registration"}:
        flash("Maadadan lama tirtiri karo marka exam-ku xirmo.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    if (request.form.get("confirm_delete") or "").strip().upper() != "TIRTIR":
        flash("Tirtiridda lama fulin: geli TIRTIR si aad u xaqiijiso.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    if SsnCandidatePaper.query.filter_by(subject_id=subject.id).count() or SsnCandidateResult.query.filter_by(subject_id=subject.id).count():
        flash("Maadadan lama tirtiri karo: paper ama natiijo ayaa ku xiran. Waxaad beddeli kartaa Active/Inactive mustaqbalka.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    db.session.delete(subject)
    db.session.commit()
    flash("Maadada SSN waa la tirtiray.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/papers/issue")
@ssn_admin_required
def issue_ssn_papers(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    if exam.status not in {"draft", "registration"}:
        flash("Paper-ro cusub lama soo saari karo marka exam-ku xirmo.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    subjects = SsnExamSubject.query.filter_by(exam_id=exam.id, is_active=True).all()
    candidates = SsnExamCandidate.query.filter(
        SsnExamCandidate.exam_id == exam.id,
        SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
    ).all()
    if not subjects:
        flash("Marka hore ku dar ugu yaraan hal maado.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    if not candidates:
        flash("Marka hore ku dar imtixaan-galayaasha.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    subject_groups = ssn_subject_level_groups(exam.id, subjects)
    existing = {
        (paper.candidate_id, paper.subject_id)
        for paper in SsnCandidatePaper.query
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidatePaper.candidate_id)
        .filter(SsnExamCandidate.exam_id == exam.id)
        .all()
    }
    created = 0
    for candidate in candidates:
        candidate_subjects = subject_groups.get(ssn_subject_level_key(candidate.level_label), [])
        for subject in candidate_subjects:
            key = (candidate.id, subject.id)
            if key in existing:
                continue
            paper = SsnCandidatePaper(
                candidate_id=candidate.id,
                subject_id=subject.id,
                blind_code=_new_ssn_paper_code(),
                qr_token=_new_ssn_paper_token(),
                status="issued",
            )
            db.session.add(paper)
            existing.add(key)
            created += 1
    db.session.commit()
    flash(f"{created} paper cusub ayaa la diyaariyey; kuwii hore lama soo celin.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/id-format")
@ssn_admin_required
def update_id_format(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    organization = exam.organization
    try:
        constant, separator, padding = _organization_id_config(
            constant_value=request.form.get("candidate_id_constant"),
            separator_value=request.form.get("candidate_id_separator"),
            padding_value=request.form.get("candidate_id_padding"),
            existing=organization,
        )
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    organization.candidate_id_constant = constant
    organization.candidate_id_separator = separator
    organization.candidate_id_padding = padding
    # Existing IDs are immutable. Only registrations created after this save
    # use the new display format.
    db.session.commit()
    flash(f"Qaabka ID-ga guud waa la kaydiyey: {constant}{separator}TIS{separator}{'1':0>{padding}}.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


def _reference_code_format_config(*, constant_value=None, separator_value=None, mode_value=None, length_value=None, existing=None):
    constant = (constant_value or (getattr(existing, "reference_code_constant", None) if existing else "SSN") or "SSN").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{1,20}", constant):
        raise ValueError("Constant-ka Reference Code-ka waa inuu noqdaa 1 ilaa 20 xaraf ama number.")
    separator = separator_value if separator_value in {"", "-", "/"} else (getattr(existing, "reference_code_separator", "-") if existing else "-")
    mode = mode_value if mode_value in {"letters", "numbers", "alphanumeric"} else (getattr(existing, "reference_code_mode", "alphanumeric") if existing else "alphanumeric")
    try:
        length = int(length_value or (getattr(existing, "reference_code_length", 4) if existing else 4))
    except (TypeError, ValueError):
        raise ValueError("Dhererka Reference Code-ku waa inuu noqdaa number u dhexeeya 4 iyo 20.")
    if length < 4 or length > 20:
        raise ValueError("Dhererka Reference Code-ku waa inuu u dhexeyaa 4 iyo 20.")
    return constant, separator, mode, length


@ssn_exam_bp.post("/<int:exam_id>/reference-code-format")
@ssn_admin_required
def update_reference_code_format(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    organization = exam.organization
    try:
        constant, separator, mode, length = _reference_code_format_config(
            constant_value=request.form.get("reference_code_constant"),
            separator_value=request.form.get("reference_code_separator"),
            mode_value=request.form.get("reference_code_mode"),
            length_value=request.form.get("reference_code_length"),
            existing=organization,
        )
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    organization.reference_code_constant = constant
    organization.reference_code_separator = separator
    organization.reference_code_mode = mode
    organization.reference_code_length = length
    db.session.commit()
    preview_alphabet = {"letters": "ABCD", "numbers": "0123", "alphanumeric": "A0B1"}[mode]
    preview_body = (preview_alphabet * ((length // len(preview_alphabet)) + 1))[:length]
    flash(f"Qaabka Reference Code-ka waa la kaydiyey: {constant}{separator}{preview_body}. Codes-kii hore lama beddelin.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/id-format/migrate-legacy")
@ssn_admin_required
def migrate_legacy_ids_route(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    if (request.form.get("confirm_legacy_ids") or "").strip().upper() != "CUSBOONSI":
        flash("Cusboonaysiinta lama fulin: geli CUSBOONSI si loo xaqiijiyo beddelka ID-yadii hore.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    try:
        changed = migrate_legacy_school_student_ids(organization=exam.organization)
        db.session.commit()
    except Exception:
        db.session.rollback()
        flash("ID-yadii hore lama cusboonaysiin karin. Xogtii hore lama beddelin.", "danger")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    flash(f"{changed} ID oo hore ayaa loo beddelay qaabka global SSN. QR-yada iyo Taysiir core lama taaban.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/delete")
@ssn_admin_required
def delete_exam(exam_id):
    """Delete one complete SSN exam scope without deleting Taysiir data.

    The SSN snapshot, school memberships, submission accounts, cards, papers,
    results, halls and mappings are removed.  Core Student rows created by the
    explicit projection are intentionally retained because they are part of
    the shared EMS core and may already be referenced by core modules.
    """
    exam = SsnJointExam.query.get_or_404(exam_id)
    confirmation = (request.form.get("confirm_name") or "").strip()
    if confirmation != (exam.title or "").strip():
        flash("Tirtiridda lama fulin: geli magaca exam-ka si sax ah si loo xaqiijiyo.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    exam_title = exam.title
    candidate_count = SsnExamCandidate.query.filter_by(exam_id=exam.id).count()
    school_count = SsnExamSchool.query.filter_by(exam_id=exam.id).count()
    mapped_count = SsnCandidateCoreMap.query.filter_by(ssn_exam_id=exam.id).count()

    # Remove rows without relying on database-specific ON DELETE behavior.
    SsnCandidateCoreMap.query.filter_by(ssn_exam_id=exam.id).delete(synchronize_session=False)
    SsnCoreIntegration.query.filter_by(ssn_exam_id=exam.id).delete(synchronize_session=False)
    SsnCandidateImportBatch.query.filter_by(exam_id=exam.id).delete(synchronize_session=False)
    SsnAdmissionCard.query.filter_by(exam_id=exam.id).delete(synchronize_session=False)
    SsnTeacherAssignment.query.filter_by(exam_id=exam.id).delete(synchronize_session=False)
    # Keep an immutable audit trail, but detach it from the deleted exam.
    SsnAuditEvent.query.filter_by(exam_id=exam.id).update({"exam_id": None}, synchronize_session=False)

    db.session.delete(exam)
    db.session.commit()
    flash(
        f"SSN exam-ka {exam_title} waa la tirtiray: {school_count} dugsi, {candidate_count} imtixaan-gale iyo {mapped_count} mapping. Taysiir core data lama tirtirin.",
        "success",
    )
    return redirect(url_for("ssn_exam.index"))


@ssn_exam_bp.post("/<int:exam_id>/integration")
@ssn_admin_required
def link_core_exam(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    try:
        core_exam_id = int(request.form.get("core_exam_id"))
    except (TypeError, ValueError):
        flash("Dooro Exam-ka rasmiga ah ee systemka.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    core_exam = Exam.query.filter_by(id=core_exam_id, is_active=True).first()
    if not core_exam:
        flash("Exam-ka rasmiga ah lama helin ama ma aha active.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    existing_for_core = SsnCoreIntegration.query.filter_by(core_exam_id=core_exam.id).first()
    if existing_for_core and existing_for_core.ssn_exam_id != exam.id:
        flash("Exam-kan rasmiga ah hore ayuu ugu xiran yahay SSN exam kale.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=exam.id).first()
    if not integration:
        integration = SsnCoreIntegration(ssn_exam_id=exam.id, core_exam_id=core_exam.id, linked_by_id=current_user.id)
        db.session.add(integration)
    else:
        integration.core_exam_id = core_exam.id
        integration.linked_by_id = current_user.id
        integration.linked_at = datetime.utcnow()
    mapped = sync_copied_candidate_maps(exam=exam)
    db.session.commit()
    flash(f"SSN exam-ka waxaa lagu xiray {core_exam.name}. {mapped} imtixaan-gale oo source ah ayaa lagu waafajiyey Student-ka rasmiga ah.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/integration/prepare-roster")
@ssn_admin_required
def prepare_core_roster_route(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=exam.id).first()
    if not integration:
        flash("Marka hore ku xidh core Exam-ka rasmiga ah.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    try:
        created = prepare_core_roster(exam=exam, integration=integration)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(f"Core roster lama diyaarin: {exc}", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    flash(f"Core roster waa la diyaariyey. {created} SSN identity cusub ayaa si rasmi ah loogu daray modules-ka hadda jira.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/schools")
@ssn_admin_required
def add_school(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    name = " ".join((request.form.get("name") or "").split())
    if not name:
        flash("Magaca dugsiga waa qasab.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    try:
        student_id_prefix, student_id_separator, student_id_padding = _school_id_config(
            name=name,
            prefix_value=request.form.get("student_id_prefix"),
            separator_value=request.form.get("student_id_separator"),
            padding_value=request.form.get("student_id_padding"),
        )
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    logo_upload = request.files.get("logo")
    logo_url = None
    if logo_upload and logo_upload.filename:
        if not allowed_file(logo_upload.filename, ALLOWED_PHOTOS):
            flash("Logo-ga dugsigu waa inuu noqdaa JPG, PNG ama WEBP.", "warning")
            return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
        try:
            logo_url = upload_image(logo_upload, "ssn/schools")
        except Exception:
            flash("Logo-ga dugsiga lama soo gelin karin. Hubi sawirka oo mar kale isku day.", "danger")
            return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    school = SsnSchool.query.filter(
        SsnSchool.organization_id == exam.organization_id,
        func.lower(SsnSchool.name) == name.casefold(),
    ).first()
    if not school:
        school = SsnSchool(
            organization_id=exam.organization_id,
            code=_next_internal_school_code(exam.organization_id),
            name=name,
            logo_path=logo_url,
            student_id_prefix=student_id_prefix,
            student_id_separator=student_id_separator,
            student_id_padding=student_id_padding,
        )
        db.session.add(school)
        db.session.flush()
    elif logo_url:
        school.logo_path = logo_url
        school.student_id_prefix = student_id_prefix
        school.student_id_separator = student_id_separator
        school.student_id_padding = student_id_padding
    elif school:
        school.student_id_prefix = student_id_prefix
        school.student_id_separator = student_id_separator
        school.student_id_padding = student_id_padding
    if SsnExamSchool.query.filter_by(exam_id=exam.id, school_id=school.id).first():
        db.session.commit()
        flash("Dugsigan hore ayuu ugu jiraa joint exam-kan.", "warning")
    else:
        db.session.add(SsnExamSchool(exam_id=exam.id, school_id=school.id))
        db.session.commit()
        flash(f"{school.name} waxaa lagu daray SSN exam-ka.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/schools/<int:exam_school_id>/edit")
@ssn_admin_required
def edit_school(exam_id, exam_school_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    membership = SsnExamSchool.query.filter_by(id=exam_school_id, exam_id=exam.id).first_or_404()
    school = membership.school
    name = " ".join((request.form.get("name") or "").split())
    if not name:
        flash("Magaca dugsiga waa qasab.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    try:
        student_id_prefix, student_id_separator, student_id_padding = _school_id_config(
            name=name,
            prefix_value=request.form.get("student_id_prefix"),
            separator_value=request.form.get("student_id_separator"),
            padding_value=request.form.get("student_id_padding"),
            existing=school,
        )
    except ValueError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    duplicate = SsnSchool.query.filter(
        SsnSchool.organization_id == exam.organization_id,
        SsnSchool.id != school.id,
        func.lower(SsnSchool.name) == name.casefold(),
    ).first()
    if duplicate:
        flash("Magacan dugsi kale ayaa hore u isticmaalaya.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    logo_upload = request.files.get("logo")
    if logo_upload and logo_upload.filename:
        if not allowed_file(logo_upload.filename, ALLOWED_PHOTOS):
            flash("Logo-ga dugsigu waa inuu noqdaa JPG, PNG ama WEBP.", "warning")
            return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
        try:
            school.logo_path = upload_image(logo_upload, "ssn/schools")
        except Exception:
            flash("Logo-ga dugsiga lama soo gelin karin. Hubi sawirka oo mar kale isku day.", "danger")
            return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    school.name = name
    school.student_id_prefix = student_id_prefix
    school.student_id_separator = student_id_separator
    school.student_id_padding = student_id_padding
    db.session.commit()
    flash(f"Xogta {school.name} waa la cusboonaysiiyey.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/schools/<int:exam_school_id>/account")
@ssn_admin_required
def create_school_account(exam_id, exam_school_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    membership = SsnExamSchool.query.filter_by(id=exam_school_id, exam_id=exam.id).first_or_404()
    username = (request.form.get("username") or "").strip().lower()
    password = request.form.get("password") or ""
    if len(username) < 3 or len(password) < 4:
        flash("Username-ku waa ugu yaraan 3 xaraf, password-kuna 4 xaraf.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    existing_password_hashes = db.session.query(SsnSchoolAccount.password_hash).all()
    if any(check_password_hash(password_hash, password) for (password_hash,) in existing_password_hashes):
        flash("Password-kan hore ayaa loo isticmaalay. Dooro password cusub oo aan hore loo adeegsan.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    if SsnSchoolAccount.query.filter(SsnSchoolAccount.username == username, SsnSchoolAccount.exam_school_id != membership.id).first():
        flash("Username-kan SSN hore ayaa loo isticmaalayaa.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    account = SsnSchoolAccount.query.filter_by(exam_school_id=membership.id).first()
    if not account:
        account = SsnSchoolAccount(exam_school_id=membership.id, username=username)
        db.session.add(account)
    else:
        account.username = username
    account.set_password(password)
    account.is_active = True
    membership.submission_enabled = True
    db.session.commit()
    login_url = url_for("ssn_submission.submission_login", exam_id=exam.id, _external=False)
    flash(f"Submission-only login waa la diyaariyey: {username} · {login_url}", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/candidates")
@ssn_admin_required
def add_candidate(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    try:
        exam_school = SsnExamSchool.query.filter_by(
            id=int(request.form.get("exam_school_id")), exam_id=exam.id
        ).first_or_404()
    except (TypeError, ValueError):
        flash("Dugsiga SSN ee imtixaan-galaha lama dooran.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    source_code = (request.form.get("source_student_code") or "").strip()
    full_name = (request.form.get("full_name") or "").strip()
    external_reference = (request.form.get("external_reference") or "").strip()
    level_label = (request.form.get("level_label") or "").strip()
    class_label = (request.form.get("class_label") or "").strip()
    section_label = None
    gender = (request.form.get("gender") or "").strip()
    mother_name = (request.form.get("mother_name") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    candidate_fields, field_errors = validate_candidate_fields(
        full_name=full_name,
        external_reference=external_reference or source_code,
        level_label=level_label,
        class_label=class_label,
        section_label=section_label,
        gender=gender,
        mother_name=mother_name,
    )
    structural_errors = [
        error for error in field_errors
        if error not in {"magac ma leh", "reference/ID ma leh"}
    ]
    if structural_errors or (field_errors and not source_code):
        flash("Imtixaan-galaha lama kaydin: " + ", ".join(structural_errors or field_errors), "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    if not level_label or not class_label:
        flash("Heerka (Dugsi Sare/Dugsi Dhexe) iyo fasalku waa qasab.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    if not source_code and not candidate_fields.get("gender"):
        flash("Arday dibadda ah wuxuu u baahan yahay jinsiga: dooro Wiil ama Gabar.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    level_label = candidate_fields["level_label"]
    if not source_code and validate_against_exam(exam, [candidate_fields], exam_school_id=exam_school.id):
        flash("Reference-kan hore ayuu SSN exam-kan ugu jiraa.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    try:
        if source_code:
            student = Student.query.filter_by(student_code=source_code, is_active=True).first()
            if not student:
                raise ValueError("Student code-ka Taysiir lama helin.")
            candidate = copy_student_snapshot(
                exam=exam,
                exam_school=exam_school,
                student=student,
                level_label=level_label,
                class_label=class_label,
                section_label=section_label,
                user_id=current_user.id,
            )
        else:
            if not full_name:
                raise ValueError("External candidate-ku wuxuu u baahan yahay magac.")
            candidate = create_external_snapshot(
                exam=exam,
                exam_school=exam_school,
                full_name=candidate_fields["full_name"],
                mother_name=candidate_fields.get("mother_name"),
                phone=phone,
                external_reference=external_reference,
                level_label=level_label,
                class_label=class_label,
                section_label=section_label,
                gender=candidate_fields.get("gender"),
            )
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    flash(f"Xogta imtixaan-galaha waa la abuuray. ID-ga ardayga: {candidate.school_student_id or candidate.candidate_code}.", "success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


def _candidate_qr_data(candidate):
    """Build a print-ready QR image for the public SSN verification endpoint."""
    import qrcode

    verify_url = url_for("ssn_submission.verify_candidate", token=candidate.qr_token, _external=True)
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=7, border=2)
    qr.add_data(verify_url)
    qr.make(fit=True)
    image = qr.make_image(fill_color="#08244f", back_color="white").convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


@ssn_exam_bp.get("/<int:exam_id>/candidates/registry")
@ssn_admin_required
def candidate_registry(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    query_text = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "").strip()
    school_id = request.args.get("school_id", type=int)
    candidates_query = SsnExamCandidate.query.filter_by(exam_id=exam.id)
    if query_text:
        like = f"%{query_text}%"
        candidates_query = candidates_query.filter(or_(
            SsnExamCandidate.full_name_snapshot.ilike(like),
            SsnExamCandidate.candidate_code.ilike(like),
            SsnExamCandidate.external_reference.ilike(like),
        ))
    if status == "deleted":
        candidates_query = candidates_query.filter_by(status=status)
    elif status in {"active", "verified", "withdrawn"}:
        candidates_query = candidates_query.filter_by(status=status)
    else:
        # Deleted snapshots belong to Audit & History, not the active registry.
        candidates_query = candidates_query.filter(SsnExamCandidate.status != "deleted")
    if school_id:
        candidates_query = candidates_query.filter_by(school_id=school_id)
    candidates = candidates_query.order_by(SsnExamCandidate.full_name_snapshot.asc()).all()
    mapped_candidate_ids = {
        candidate_id
        for (candidate_id,) in db.session.query(SsnCandidateCoreMap.candidate_id)
        .filter_by(ssn_exam_id=exam.id)
        .all()
    }
    return render_template(
        "admin/ssn_exams/registry.html",
        exam=exam,
        schools=exam.school_memberships,
        candidates=candidates,
        query_text=query_text,
        selected_status=status,
        selected_school_id=school_id,
        mapped_candidate_ids=mapped_candidate_ids,
    )


@ssn_exam_bp.post("/<int:exam_id>/candidates/registry/status")
@ssn_admin_required
def update_candidate_registry_status(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    candidate_ids = {int(value) for value in request.form.getlist("candidate_ids") if str(value).isdigit()}
    new_status = (request.form.get("status") or "").strip()
    if new_status not in {"active", "verified", "withdrawn"} or not candidate_ids:
        flash("Dooro imtixaan-gale iyo status sax ah.", "warning")
        return redirect(url_for("ssn_exam.candidate_registry", exam_id=exam.id))
    candidates = SsnExamCandidate.query.filter(SsnExamCandidate.exam_id == exam.id, SsnExamCandidate.id.in_(candidate_ids)).all()
    for candidate in candidates:
        candidate.status = new_status
    db.session.commit()
    flash(f"{len(candidates)} imtixaan-gale status-kooda waa la cusboonaysiiyey.", "success")
    return redirect(url_for("ssn_exam.candidate_registry", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/candidates/<int:candidate_id>/reference-code")
@ssn_admin_required
def update_candidate_reference_code(exam_id, candidate_id):
    """Keep the legacy endpoint safe without allowing code reassignment.

    Older pages may still submit here, but a candidate's reference code is an
    immutable identity. The only setting an administrator may change is the
    SSN-wide format used for future candidates.
    """
    exam = SsnJointExam.query.get_or_404(exam_id)
    candidate = SsnExamCandidate.query.filter_by(id=candidate_id, exam_id=exam.id).first_or_404()
    return_to = (request.form.get("return_to") or "").strip()
    safe_return_to = (
        return_to
        if return_to.startswith("/admin/seat-mixer/print") and not return_to.startswith("//")
        else url_for("ssn_exam.candidate_registry", exam_id=exam.id)
    )
    try:
        ensure_candidate_reference_code(candidate)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "danger")
        return redirect(safe_return_to)
    flash("Reference Code-ka candidate-kan waa xiran yahay; lama beddeli karo. Qaabka guud waxaa laga maamulaa SSN exam settings.", "info")
    return redirect(safe_return_to)


@ssn_exam_bp.post("/<int:exam_id>/reference-codes/regenerate")
@ssn_admin_required
def regenerate_reference_codes(exam_id):
    """Repair only missing reservations; never regenerate current codes."""
    exam = SsnJointExam.query.get_or_404(exam_id)
    return_to = (request.form.get("return_to") or "").strip()
    safe_return_to = (
        return_to
        if return_to.startswith("/admin/seat-mixer/print") and not return_to.startswith("//")
        else url_for("ssn_exam.detail", exam_id=exam.id)
    )
    candidates = (
        SsnExamCandidate.query
        .filter(
            SsnExamCandidate.exam_id == exam.id,
            SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
        )
        .order_by(SsnExamCandidate.id)
        .all()
    )
    if not candidates:
        flash("Exam-kan ma laha imtixaan-galayaal la cusboonaysiin karo.", "info")
        return redirect(safe_return_to)

    repaired = 0
    for candidate in candidates:
        code = (candidate.candidate_code or "").strip().upper()
        was_reserved = bool(code and SsnCandidateReferenceCode.query.filter_by(reference_code=code).first())
        ensure_candidate_reference_code(candidate)
        if not was_reserved:
            repaired += 1

    db.session.commit()
    if repaired:
        flash(f"{repaired} code oo legacy ah ayaa ledger-ka lagu xafiday. Codes-ka hadda jira lama beddelin.", "success")
    else:
        flash("Reference Codes-ka dhammaantood waa automatic oo hore ayay u xiran yihiin; wax code ah lama beddelin.", "info")
    return redirect(safe_return_to)


@ssn_exam_bp.post("/<int:exam_id>/candidates/<int:candidate_id>/delete")
@ssn_admin_required
def delete_candidate(exam_id, candidate_id):
    """Delete one SSN candidate snapshot without deleting the core Student."""
    exam = SsnJointExam.query.get_or_404(exam_id)
    candidate = SsnExamCandidate.query.filter_by(id=candidate_id, exam_id=exam.id).first_or_404()
    confirmation = (request.form.get("confirm_code") or "").strip().upper()
    if confirmation != (candidate.candidate_code or "").strip().upper():
        flash("Tirtiridda lama fulin: geli koodhka imtixaan-galaha si sax ah.", "warning")
        return redirect(url_for("ssn_exam.candidate_registry", exam_id=exam.id))

    if candidate.status == "deleted":
        flash(f"{candidate.full_name_snapshot} hore ayaa loogu calaamadeeyey inuu tirtiran yahay.", "info")
        return redirect(url_for("ssn_exam.candidate_registry", exam_id=exam.id))

    candidate_name = candidate.full_name_snapshot
    try:
        candidate.status = "deleted"
        old_school_student_id, released_school_student_id = release_school_student_identity(candidate)
        _record_ssn_candidate_change_audit(
            exam,
            candidate,
            "candidate_soft_deleted",
            {
                "candidate_code": candidate.candidate_code,
                "candidate_name": candidate_name,
                "previous_school_student_id": old_school_student_id,
                "released_school_student_id": released_school_student_id,
            },
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        flash(
            f"Tirtiridda {candidate_name} way fashilantay; wax xog ah lama beddelin. Mar kale isku day.",
            "danger",
        )
        return redirect(url_for("ssn_exam.candidate_registry", exam_id=exam.id))
    flash(
        f"{candidate_name} waa la tirtiray; ID-giisii {released_school_student_id or '-'} ayaa history lagu xafiday, serial-kana dib ayaa loo isticmaali karaa. Student-ka core ee Taysiir lama tirtirin.",
        "success",
    )
    return redirect(url_for("ssn_exam.candidate_registry", exam_id=exam.id))


def _delete_ssn_candidate_snapshot(candidate):
    """Remove one SSN-owned candidate graph, never the linked core Student.

    Reference codes intentionally stay in the no-reuse ledger. The human-
    readable SSN ID is released into the EX/history ledger before the snapshot
    is removed, so a future candidate can safely reuse it.
    """
    release_school_student_identity(candidate)
    result_ids = [row.id for row in SsnCandidateResult.query.filter_by(candidate_id=candidate.id).all()]
    if result_ids:
        SsnResultChangeRequest.query.filter(
            SsnResultChangeRequest.result_id.in_(result_ids)
        ).delete(synchronize_session=False)
    SsnCandidateCoreMap.query.filter_by(
        ssn_exam_id=candidate.exam_id,
        candidate_id=candidate.id,
    ).delete(synchronize_session=False)
    SsnAdmissionCard.query.filter_by(
        exam_id=candidate.exam_id,
        candidate_id=candidate.id,
    ).delete(synchronize_session=False)
    SsnSeatAssignment.query.filter_by(
        exam_id=candidate.exam_id,
        candidate_id=candidate.id,
    ).delete(synchronize_session=False)
    SsnCandidateResult.query.filter_by(candidate_id=candidate.id).delete(synchronize_session=False)
    SsnCandidatePaper.query.filter_by(candidate_id=candidate.id).delete(synchronize_session=False)
    db.session.delete(candidate)


def _delete_ssn_school_membership(membership):
    """Permanently remove one school's SSN-owned graph for one exam.

    The shared Taysiir Student rows and the reference-code reservation ledger
    are deliberately outside this graph. Codes are detached from candidates
    but kept reserved so a deleted sticker code can never be reused.
    """
    exam_id = membership.exam_id
    school_id = membership.school_id
    school = membership.school
    candidate_ids = [
        candidate.id
        for candidate in SsnExamCandidate.query.filter_by(exam_school_id=membership.id).all()
    ]
    candidate_count = len(candidate_ids)

    if candidate_ids:
        SsnCandidateReferenceCode.query.filter(
            SsnCandidateReferenceCode.candidate_id.in_(candidate_ids)
        ).update({"candidate_id": None, "exam_id": None}, synchronize_session=False)
    for candidate in SsnExamCandidate.query.filter(
        SsnExamCandidate.exam_school_id == membership.id
    ).all():
        _delete_ssn_candidate_snapshot(candidate)

    SsnCandidateImportBatch.query.filter_by(
        exam_id=exam_id,
        school_id=school_id,
    ).delete(synchronize_session=False)
    SsnTeacherAssignment.query.filter_by(
        exam_id=exam_id,
        exam_school_id=membership.id,
    ).delete(synchronize_session=False)
    # Keep the audit trail, but remove the deleted school's active identity.
    SsnAuditEvent.query.filter_by(
        exam_id=exam_id,
        school_id=school_id,
    ).update({"school_id": None}, synchronize_session=False)

    db.session.delete(membership)
    db.session.flush()

    other_memberships = SsnExamSchool.query.filter_by(school_id=school_id).count()
    school_deleted = other_memberships == 0
    if school_deleted:
        db.session.delete(school)
    return candidate_count, school_deleted


@ssn_exam_bp.post("/<int:exam_id>/duplicates/<int:candidate_id>/delete")
@ssn_admin_required
def delete_duplicate_candidate(exam_id, candidate_id):
    """Permanently remove one flagged SSN candidate and its SSN-owned graph."""
    exam = SsnJointExam.query.get_or_404(exam_id)
    candidate = SsnExamCandidate.query.filter_by(id=candidate_id, exam_id=exam.id).first_or_404()
    expected_code = (candidate.candidate_code or "").strip().upper()
    supplied_code = (request.form.get("confirm_code") or "").strip().upper()
    confirm_action = (request.form.get("confirm_action") or "").strip().upper()
    if supplied_code != expected_code or confirm_action != "TIRTIR":
        flash("Tirtiridda lama fulin: geli code-ka saxda ah iyo TIRTIR.", "warning")
        return redirect(url_for("ssn_exam.duplicates", exam_id=exam.id))

    candidate_name = candidate.full_name_snapshot
    candidate_code = candidate.candidate_code
    old_school_student_id = candidate.school_student_id
    released_school_student_id = f"EX-{old_school_student_id}" if old_school_student_id else None
    try:
        _record_ssn_candidate_change_audit(
            exam,
            candidate,
            "candidate_permanently_deleted_from_duplicates",
            {
                "candidate_code": candidate_code,
                "candidate_name": candidate_name,
                "previous_school_student_id": old_school_student_id,
                "released_school_student_id": released_school_student_id,
            },
        )
        _delete_ssn_candidate_snapshot(candidate)
        db.session.commit()
    except Exception:
        db.session.rollback()
        flash(
            f"Tirtiridda {candidate_name} way fashilantay; wax xog ah lama tirtirin. Mar kale isku day.",
            "danger",
        )
        return redirect(url_for("ssn_exam.duplicates", exam_id=exam.id))
    flash(
        f"{candidate_name} ({candidate_code}) si joogto ah ayaa looga tirtiray SSN. "
        "Student-ka Taysiir iyo reference-code ledger-ka lama taaban.",
        "success",
    )
    return redirect(url_for("ssn_exam.duplicates", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/schools/<int:exam_school_id>/candidates/delete")
@ssn_admin_required
def delete_school_candidates(exam_id, exam_school_id):
    """Permanently remove all SSN snapshots submitted by one school.

    The school membership and login remain available for a clean re-upload;
    Taysiir Students and the permanent reference-code ledger are untouched.
    """
    exam = SsnJointExam.query.get_or_404(exam_id)
    membership = SsnExamSchool.query.filter_by(
        id=exam_school_id,
        exam_id=exam.id,
    ).first_or_404()
    expected = (membership.school.name or "").strip().casefold()
    confirmation = " ".join((request.form.get("confirm_name") or "").split()).casefold()
    if confirmation != expected:
        flash("Tirtiridda lama fulin: geli magaca dugsiga si sax ah.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    candidates = list(
        SsnExamCandidate.query
        .filter(
            SsnExamCandidate.exam_school_id == membership.id,
            SsnExamCandidate.status != "deleted",
        )
        .all()
    )
    for candidate in candidates:
        _record_ssn_candidate_change_audit(
            exam,
            candidate,
            "candidate_permanently_deleted_school_cleanup",
            {
                "candidate_code": candidate.candidate_code,
                "candidate_name": candidate.full_name_snapshot,
                "reason": "School SSN roster cleanup",
            },
        )
        _delete_ssn_candidate_snapshot(candidate)
    db.session.commit()
    flash(
        f"{len(candidates)} imtixaan-gale oo ka tirsanaa {membership.school.name} "
        "si joogto ah ayaa looga tirtiray SSN exam-kan. Student-yada Taysiir lama taaban.",
        "success",
    )
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/schools/<int:exam_school_id>/delete")
@ssn_admin_required
def delete_school(exam_id, exam_school_id):
    """Permanently remove a school's SSN data and exam membership."""
    exam = SsnJointExam.query.get_or_404(exam_id)
    membership = SsnExamSchool.query.filter_by(
        id=exam_school_id,
        exam_id=exam.id,
    ).first_or_404()
    expected_name = " ".join((membership.school.name or "").split()).casefold()
    supplied_name = " ".join((request.form.get("confirm_name") or "").split()).casefold()
    confirmation = (request.form.get("confirm_action") or "").strip().upper()
    if supplied_name != expected_name or confirmation != "TIRTIR":
        flash("Tirtiridda lama fulin: geli magaca dugsiga iyo TIRTIR si sax ah.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    school_name = membership.school.name
    try:
        candidate_count, school_deleted = _delete_ssn_school_membership(membership)
        db.session.commit()
    except Exception:
        db.session.rollback()
        flash(
            f"Tirtiridda {school_name} way fashilantay; wax SSN xog ah lama tirtirin.",
            "danger",
        )
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))

    school_message = "record-ka dugsigana waa la tirtiray" if school_deleted else "membership-kan exam-ka ayaa la tirtiray; dugsigu exam kale ayuu ku jiraa"
    flash(
        f"{school_name} si rasmi ah ayaa looga tirtiray SSN exam-kan: {candidate_count} arday iyo dhammaan xogtii ku xirnayd. "
        f"{school_message}. Taysiir core Students lama taaban; reference codes lama soo celin.",
        "success",
    )
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


def _record_ssn_candidate_change_audit(exam, candidate, action, details):
    db.session.add(SsnAuditEvent(
        exam_id=exam.id,
        school_id=candidate.school_id if candidate else None,
        user_id=current_user.id if current_user.is_authenticated else None,
        event_type="candidate_workflow",
        module="SSN Candidate Registry",
        action=action,
        details_json=json.dumps(details, ensure_ascii=True, default=str),
        ip_address=request.remote_addr,
        user_agent=(request.user_agent.string or "")[:500],
    ))


def _approve_candidate_change_request_record(exam, change_request):
    """Apply the latest pending version and close the candidate's request chain."""
    candidate = change_request.candidate
    try:
        before = json.loads(change_request.before_json or "{}")
        proposed = json.loads(change_request.proposed_json or "{}")
    except (TypeError, ValueError) as exc:
        raise ValueError("Change Request-kan xogtiisu ma saxna.") from exc

    current = _candidate_change_snapshot(candidate)
    critical_fields = {"level_label", "class_label", "gender"}
    changed_critical = [field for field in critical_fields if current.get(field) != proposed.get(field)]
    _apply_candidate_change_snapshot(candidate, proposed)
    reset_seats = 0
    if changed_critical:
        reset_seats = SsnSeatAssignment.query.filter_by(
            exam_id=exam.id,
            candidate_id=candidate.id,
        ).delete(synchronize_session=False)
    pending_versions = (
        SsnCandidateChangeRequest.query
        .filter_by(exam_id=exam.id, candidate_id=candidate.id, status="pending")
        .all()
    )
    decided_at = datetime.utcnow()
    for version in pending_versions:
        version.status = "approved"
        version.decided_by_id = current_user.id
        version.decided_at = decided_at
    _record_ssn_candidate_change_audit(
        exam,
        candidate,
        "candidate_change_approved",
        {
            "change_request_id": change_request.id,
            "version_ids": [version.id for version in pending_versions],
            "before": current or before,
            "after": proposed,
            "seat_assignments_reset": reset_seats,
        },
    )
    return bool(changed_critical), reset_seats


@ssn_exam_bp.post("/<int:exam_id>/candidate-change-requests/<int:request_id>/approve")
@ssn_admin_required
def approve_candidate_change_request(exam_id, request_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    change_request = (
        SsnCandidateChangeRequest.query
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateChangeRequest.candidate_id)
        .filter(
            SsnCandidateChangeRequest.id == request_id,
            SsnCandidateChangeRequest.exam_id == exam.id,
            SsnCandidateChangeRequest.status == "pending",
        )
        .first_or_404()
    )
    latest_pending = (
        SsnCandidateChangeRequest.query
        .filter_by(exam_id=exam.id, candidate_id=change_request.candidate_id, status="pending")
        .order_by(SsnCandidateChangeRequest.created_at.desc(), SsnCandidateChangeRequest.id.desc())
        .first()
    )
    if not latest_pending or latest_pending.id != change_request.id:
        flash("Codsiga la ansixinayo waa latest-ka ardaygan; versions-kii hore history ayay yihiin.", "info")
        return redirect(url_for("ssn_exam.candidate_change_requests", exam_id=exam.id))
    try:
        changed_critical, reset_seats = _approve_candidate_change_request_record(exam, change_request)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    db.session.commit()
    message = "Change Request-ka waa la ansixiyey; xogta cusub hadda waxay ka muuqanaysaa dhammaan SSN modules-ka."
    if changed_critical and reset_seats:
        message += " Heer/fasal/jinsi ayaa isbeddelay, sidaas darteed kursigii hore waa la furay oo Seat Mixer ayaa dib loo samaynayaa."
    flash(message, "success")
    if request.form.get("return_to") == "change_requests":
        return redirect(url_for("ssn_exam.candidate_change_requests", exam_id=exam.id))
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/candidate-change-requests/approve-all")
@ssn_admin_required
def approve_all_candidate_change_requests(exam_id):
    """Approve pending requests within the school/search scope selected by admin."""
    exam = SsnJointExam.query.get_or_404(exam_id)
    selected_school_id = request.form.get("school_id", type=int)
    query_text = (request.form.get("q") or "").strip()
    if selected_school_id:
        school_exists = SsnExamSchool.query.filter_by(
            id=selected_school_id,
            exam_id=exam.id,
        ).first()
        if not school_exists:
            flash("Dugsiga la doortay exam-kan kuma xirna.", "warning")
            return redirect(url_for("ssn_exam.candidate_change_requests", exam_id=exam.id))

    request_query = (
        SsnCandidateChangeRequest.query
        .options(joinedload(SsnCandidateChangeRequest.candidate))
        .filter(
            SsnCandidateChangeRequest.exam_id == exam.id,
            SsnCandidateChangeRequest.status == "pending",
        )
    )
    if selected_school_id or query_text:
        request_query = request_query.join(SsnCandidateChangeRequest.candidate)
    if selected_school_id:
        request_query = request_query.filter(SsnExamCandidate.exam_school_id == selected_school_id)
    if query_text:
        pattern = f"%{query_text}%"
        request_query = (
            request_query
            .join(SsnExamCandidate.exam_school)
            .join(SsnExamSchool.school)
            .filter(or_(
                SsnExamCandidate.full_name_snapshot.ilike(pattern),
                SsnExamCandidate.school_student_id.ilike(pattern),
                SsnExamCandidate.candidate_code.ilike(pattern),
                SsnSchool.name.ilike(pattern),
            ))
        )
    pending_versions = request_query.order_by(
        SsnCandidateChangeRequest.created_at.desc(),
        SsnCandidateChangeRequest.id.desc(),
    ).all()
    latest_by_candidate = {}
    for change_request in pending_versions:
        latest_by_candidate.setdefault(change_request.candidate_id, change_request)
    change_requests = list(latest_by_candidate.values())
    if not change_requests:
        flash("Ma jiro Change Request sugaya oo ku jira filter-ka aad dooratay.", "warning")
        return redirect(url_for(
            "ssn_exam.candidate_change_requests",
            exam_id=exam.id,
            status="pending",
            q=query_text,
            school_id=selected_school_id or "",
        ))

    approved_count = 0
    skipped_count = 0
    reset_seat_count = 0
    for change_request in change_requests:
        try:
            _changed_critical, reset_seats = _approve_candidate_change_request_record(exam, change_request)
            approved_count += 1
            reset_seat_count += reset_seats
        except ValueError:
            skipped_count += 1
    if approved_count:
        db.session.commit()
    message = f"{approved_count} Change Request si wadajir ah ayaa loo ansixiyey."
    if reset_seat_count:
        message += f" {reset_seat_count} seat assignment ayaa dib loo furay sababtoo ah xog muhiim ah ayaa isbeddashay."
    if skipped_count:
        message += f" {skipped_count} request lama ansixin sababtoo ah xogtiisu ma saxna."
    flash(message, "success" if approved_count else "danger")
    return redirect(url_for(
        "ssn_exam.candidate_change_requests",
        exam_id=exam.id,
        status="pending",
        q=query_text,
        school_id=selected_school_id or "",
    ))


@ssn_exam_bp.post("/<int:exam_id>/candidate-change-requests/<int:request_id>/reject")
@ssn_admin_required
def reject_candidate_change_request(exam_id, request_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    change_request = (
        SsnCandidateChangeRequest.query
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateChangeRequest.candidate_id)
        .filter(
            SsnCandidateChangeRequest.id == request_id,
            SsnCandidateChangeRequest.exam_id == exam.id,
            SsnCandidateChangeRequest.status == "pending",
        )
        .first_or_404()
    )
    latest_pending = (
        SsnCandidateChangeRequest.query
        .filter_by(exam_id=exam.id, candidate_id=change_request.candidate_id, status="pending")
        .order_by(SsnCandidateChangeRequest.created_at.desc(), SsnCandidateChangeRequest.id.desc())
        .first()
    )
    if not latest_pending or latest_pending.id != change_request.id:
        flash("Codsiga la diidayo waa latest-ka ardaygan; versions-kii hore history ayay yihiin.", "info")
        return redirect(url_for("ssn_exam.candidate_change_requests", exam_id=exam.id))
    pending_versions = (
        SsnCandidateChangeRequest.query
        .filter_by(exam_id=exam.id, candidate_id=change_request.candidate_id, status="pending")
        .all()
    )
    decided_at = datetime.utcnow()
    for version in pending_versions:
        version.status = "rejected"
        version.decided_by_id = current_user.id
        version.decided_at = decided_at
    _record_ssn_candidate_change_audit(
        exam,
        change_request.candidate,
        "candidate_change_rejected",
        {
            "change_request_id": change_request.id,
            "version_ids": [version.id for version in pending_versions],
            "reason": (request.form.get("reason") or "Admin-ku ma ansixin").strip(),
        },
    )
    db.session.commit()
    flash("Change Request-ka waa la diiday; xogtii hore ayaa la ilaaliyey.", "success")
    if request.form.get("return_to") == "change_requests":
        return redirect(url_for("ssn_exam.candidate_change_requests", exam_id=exam.id))
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/candidates/registry/issue-cards")
@ssn_admin_required
def issue_candidate_cards(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    selected_ids = {int(value) for value in request.form.getlist("candidate_ids") if str(value).isdigit()}
    candidates_query = SsnExamCandidate.query.filter(
        SsnExamCandidate.exam_id == exam.id,
        SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
    )
    issue_all = request.form.get("issue_all") == "1"
    if issue_all:
        selected_ids = set()
    elif selected_ids:
        candidates_query = candidates_query.filter(SsnExamCandidate.id.in_(selected_ids))
    else:
        flash("Dooro imtixaan-galayaasha ama isticmaal Soo saar dhammaan active cards.", "warning")
        return redirect(url_for("ssn_exam.candidate_registry", exam_id=exam.id))
    candidates = candidates_query.all()
    issued = 0
    for candidate in candidates:
        before = SsnAdmissionCard.query.filter_by(candidate_id=candidate.id).first()
        issue_admission_card(exam=exam, candidate=candidate)
        if before is None:
            issued += 1
    db.session.commit()
    flash(f"{issued} kaar cusub ayaa la soo saaray; {len(candidates)} imtixaan-gale ayaa la hubiyey.", "success")
    return redirect(url_for("ssn_exam.candidate_registry", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/candidates/registry/print")
@ssn_admin_required
def print_candidate_cards(exam_id):
    """Issue selected cards and immediately render the printable card sheet."""
    exam = SsnJointExam.query.get_or_404(exam_id)
    selected_ids = {int(value) for value in request.form.getlist("candidate_ids") if str(value).isdigit()}
    issue_all = request.form.get("issue_all") == "1"
    candidates_query = SsnExamCandidate.query.filter(
        SsnExamCandidate.exam_id == exam.id,
        SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
    )
    if not issue_all:
        if not selected_ids:
            flash("Dooro ugu yaraan hal imtixaan-gale si kaarka loo soo saaro.", "warning")
            return redirect(url_for("ssn_exam.candidate_registry", exam_id=exam.id))
        candidates_query = candidates_query.filter(SsnExamCandidate.id.in_(selected_ids))
    candidates = candidates_query.order_by(SsnExamCandidate.full_name_snapshot.asc()).all()
    if not candidates:
        flash("Imtixaan-gale active ah lama helin.", "warning")
        return redirect(url_for("ssn_exam.candidate_registry", exam_id=exam.id))
    rows = []
    for candidate in candidates:
        card = issue_admission_card(exam=exam, candidate=candidate)
        rows.append({"candidate": candidate, "card": card, "qr_data": _candidate_qr_data(candidate)})
    db.session.commit()
    return render_template("admin/ssn_exams/admission_cards_print.html", exam=exam, rows=rows)


@ssn_exam_bp.get("/<int:exam_id>/candidates/<int:candidate_id>/admission-card")
@ssn_admin_required
def admission_card(exam_id, candidate_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    candidate = SsnExamCandidate.query.filter_by(id=candidate_id, exam_id=exam.id).first_or_404()
    card = SsnAdmissionCard.query.filter_by(exam_id=exam.id, candidate_id=candidate.id).first_or_404()
    if card.status == "revoked":
        abort(404)
    return render_template(
        "admin/ssn_exams/admission_card.html",
        exam=exam,
        candidate=candidate,
        card=card,
        qr_data=_candidate_qr_data(candidate),
    )


@ssn_exam_bp.post("/<int:exam_id>/import")
@ssn_admin_required
def admin_import_candidates(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    try:
        membership = SsnExamSchool.query.filter_by(
            id=int(request.form.get("exam_school_id")), exam_id=exam.id
        ).first_or_404()
    except (TypeError, ValueError):
        flash("Dugsiga SSN lama dooran.", "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    # Serialize imports for this exam/school on PostgreSQL. This closes the
    # race where two differently-formatted copies are uploaded simultaneously.
    membership = SsnExamSchool.query.filter_by(id=membership.id).with_for_update().one()
    uploaded = request.files.get("candidate_file")
    result = parse_candidate_file(uploaded) if uploaded else None
    errors = list(result.errors if result else ["File lama dooran."])
    if result and result.content_hash:
        previous_batch = SsnCandidateImportBatch.query.filter_by(
            exam_id=exam.id,
            school_id=membership.school_id,
            content_hash=result.content_hash,
        ).first()
        if previous_batch:
            errors.append("File-kan hore ayaa loogu soo geliyey dugsigan SSN exam-kan; duplicate lama kaydinayo.")
    if not errors:
        errors.extend(validate_against_exam(exam, result.rows, exam_school_id=membership.id))
    if errors:
        flash("Import lama kaydin: " + " | ".join(errors), "warning")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    try:
        batch = import_candidate_rows(
            exam=exam,
            exam_school=membership,
            rows=result.rows,
            source_type="admin_upload",
            imported_by_id=current_user.id,
            filename=uploaded.filename,
            content_hash=result.content_hash,
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        flash("Import-ku wuu fashilmay; wax row ah lama kaydin.", "danger")
        return redirect(url_for("ssn_exam.detail", exam_id=exam.id))
    flash(build_import_summary(result.rows), "ssn-import-success")
    return redirect(url_for("ssn_exam.detail", exam_id=exam.id))


@ssn_exam_bp.get("/<int:exam_id>/student-search")
@ssn_admin_required
def student_search(exam_id):
    SsnJointExam.query.get_or_404(exam_id)
    query_text = (request.args.get("q") or "").strip()
    if len(query_text) < 2:
        return jsonify(ok=True, students=[])
    students = (
        Student.query
        .filter(Student.is_active.is_(True))
        .filter(or_(Student.student_code.ilike(f"%{query_text}%"), Student.full_name.ilike(f"%{query_text}%")))
        .order_by(Student.full_name.asc())
        .limit(30)
        .all()
    )
    return jsonify(ok=True, students=[
        {
            "id": student.id,
            "student_code": student.student_code,
            "full_name": student.full_name,
            "level": student.level or "",
            "class_name": getattr(student.academic_class, "name", None) or "",
        }
        for student in students
    ])


def _submission_account():
    account_id = session.get("ssn_school_account_id")
    if not account_id:
        return None
    account = db.session.get(SsnSchoolAccount, account_id)
    membership = account.exam_school if account else None
    if (
        not account
        or not account.is_active
        or not membership
        or not membership.submission_enabled
        or membership.exam.status not in {"draft", "registration"}
    ):
        session.pop("ssn_school_account_id", None)
        return None
    return account


def _candidate_change_snapshot(candidate):
    """Return only the SSN-owned fields that a school may request to change."""
    return {
        "full_name": candidate.full_name_snapshot,
        "mother_name": candidate.mother_name_snapshot,
        "phone": candidate.phone_snapshot,
        "gender": candidate.gender_snapshot,
        "level_label": candidate.level_label,
        "class_label": candidate.class_label,
        "photo_path_snapshot": candidate.photo_path_snapshot,
    }


def _ssn_candidate_name_sort_key(candidate, snapshot=None):
    """Sort the school portal roster by the name users actually see."""
    snapshot = snapshot or {}
    display_name = snapshot.get("full_name") or candidate.full_name_snapshot or ""
    normalized_name = "".join(
        character
        for character in unicodedata.normalize("NFKD", str(display_name))
        if not unicodedata.combining(character)
    ).casefold()
    normalized_name = re.sub(r"\s+", " ", normalized_name).strip()
    return normalized_name, candidate.id or 0


def _candidate_change_request_row(change_request):
    """Normalize a request for both the exam detail and approval workspace."""
    try:
        before = json.loads(change_request.before_json or "{}")
        proposed = json.loads(change_request.proposed_json or "{}")
    except (TypeError, ValueError):
        before, proposed = {}, {}
    changed_fields = [
        (label, before.get(field), proposed.get(field))
        for field, label in (
            ("full_name", "Magaca"),
            ("mother_name", "Hooyada"),
            ("phone", "Teleefanka"),
            ("gender", "Jinsiga"),
            ("level_label", "Heerka"),
            ("class_label", "Fasalka"),
            ("photo_path_snapshot", "Sawirka"),
        )
        if before.get(field) != proposed.get(field)
    ]
    return {
        "request": change_request,
        "before": before,
        "proposed": proposed,
        "changed_fields": changed_fields,
    }


def _apply_candidate_change_snapshot(candidate, snapshot):
    candidate.full_name_snapshot = snapshot.get("full_name") or candidate.full_name_snapshot
    candidate.mother_name_snapshot = snapshot.get("mother_name") or None
    candidate.phone_snapshot = snapshot.get("phone") or None
    candidate.gender_snapshot = snapshot.get("gender") or None
    candidate.level_label = snapshot.get("level_label") or candidate.level_label
    candidate.class_label = snapshot.get("class_label") or candidate.class_label
    candidate.photo_path_snapshot = snapshot.get("photo_path_snapshot") or None


def _ssn_submission_class_options():
    """Return the fixed SSN-only level/class choices.

    SSN is an isolated exam workspace.  It must never read the legacy
    ``AcademicClass`` table because that table belongs to the original Taysiir
    system and may contain unrelated classes, sections, or school setup.
    """
    return [
        {"label": SSN_CLASS_FORM4, "scope": SSN_LEVEL_SECONDARY},
        {"label": SSN_CLASS_GRADE8, "scope": SSN_LEVEL_MIDDLE},
    ]


@ssn_submission_bp.route("/submit/login", methods=["GET", "POST"])
def submission_login():
    exam = None
    raw_exam_id = (request.values.get("exam_id") or "").strip()
    if raw_exam_id.isdigit():
        exam = SsnJointExam.query.filter_by(id=int(raw_exam_id)).first()
    organization = exam.organization if exam else SsnOrganization.query.filter_by(code="SSN", is_active=True).first()
    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password") or ""
        account = SsnSchoolAccount.query.filter_by(username=username, is_active=True).first()
        membership = account.exam_school if account else None
        if membership:
            exam = membership.exam
            organization = exam.organization
        if (
            not account
            or not account.check_password(password)
            or not membership
            or not membership.submission_enabled
            or membership.exam.status not in {"draft", "registration"}
            or (exam and membership.exam_id != exam.id)
        ):
            flash("Submission login-ku ma saxna.", "danger")
            return render_template("ssn_submission/login.html", exam=exam, organization=organization)
        account.last_login_at = datetime.utcnow()
        db.session.commit()
        session["ssn_school_account_id"] = account.id
        return redirect(url_for("ssn_submission.dashboard"))
    return render_template("ssn_submission/login.html", exam=exam, organization=organization)


@ssn_submission_bp.get("/submit")
def dashboard():
    account = _submission_account()
    if not account:
        return redirect(url_for("ssn_submission.submission_login"))
    membership = account.exam_school
    repaired_deleted_ids = repair_deleted_school_student_ids(
        organization_id=membership.exam.organization_id,
        school_id=membership.school_id,
    )
    if repaired_deleted_ids:
        db.session.commit()
    candidates = (
        SsnExamCandidate.query
        .filter(
            SsnExamCandidate.exam_school_id == membership.id,
            SsnExamCandidate.status != "deleted",
        )
        .order_by(
            func.lower(func.trim(SsnExamCandidate.full_name_snapshot)).asc(),
            SsnExamCandidate.id.asc(),
        )
        .all()
    )
    change_requests = (
        SsnCandidateChangeRequest.query
        .filter(
            SsnCandidateChangeRequest.exam_id == membership.exam_id,
            SsnCandidateChangeRequest.candidate_id.in_([candidate.id for candidate in candidates]),
        )
        .order_by(SsnCandidateChangeRequest.created_at.desc(), SsnCandidateChangeRequest.id.desc())
        .all()
    ) if candidates else []
    pending_change_requests = [
        change_request for change_request in change_requests
        if change_request.status == "pending"
    ]
    pending_change_ids = {row.candidate_id for row in pending_change_requests}
    pending_change_counts = {}
    pending_change_snapshots = {}
    pending_change_photo_paths = {}
    latest_change_statuses = {}
    for change_request in pending_change_requests:
        try:
            before = json.loads(change_request.before_json or "{}")
            proposed = json.loads(change_request.proposed_json or "{}")
        except (TypeError, ValueError):
            before, proposed = {}, {}
        pending_change_counts[change_request.candidate_id] = pending_change_counts.get(change_request.candidate_id, 0) + 1
        pending_change_snapshots.setdefault(change_request.candidate_id, proposed)
        proposed_photo = proposed.get("photo_path_snapshot")
        if proposed_photo and proposed_photo != before.get("photo_path_snapshot"):
            pending_change_photo_paths.setdefault(change_request.candidate_id, proposed_photo)
    for change_request in change_requests:
        latest_change_statuses.setdefault(change_request.candidate_id, change_request.status)
    # A pending edit changes the name shown on the card. Re-sort after loading
    # pending snapshots so the visible school roster remains A-to-Z as well.
    candidates.sort(
        key=lambda candidate: _ssn_candidate_name_sort_key(
            candidate,
            pending_change_snapshots.get(candidate.id),
        )
    )
    # Partition the roster once. Membership checks against the two lists made
    # the previous implementation quadratic for large school imports.
    form4_candidates = []
    grade8_candidates = []
    other_candidates = []
    for candidate in candidates:
        if is_secondary_level(candidate.level_label):
            form4_candidates.append(candidate)
        elif is_middle_level(candidate.level_label):
            grade8_candidates.append(candidate)
        else:
            other_candidates.append(candidate)
    def has_display_photo(candidate):
        pending_snapshot = pending_change_snapshots.get(candidate.id) or {}
        return bool(pending_snapshot.get("photo_path_snapshot") or candidate.photo_path_snapshot)

    form4_photo_count = sum(1 for candidate in form4_candidates if has_display_photo(candidate))
    grade8_photo_count = sum(1 for candidate in grade8_candidates if has_display_photo(candidate))
    return render_template(
        "ssn_submission/dashboard.html",
        account=account,
        membership=membership,
        candidates=candidates,
        form4_candidates=form4_candidates,
        grade8_candidates=grade8_candidates,
        other_candidates=other_candidates,
        pending_change_ids=pending_change_ids,
        pending_change_counts=pending_change_counts,
        pending_change_snapshots=pending_change_snapshots,
        pending_change_photo_paths=pending_change_photo_paths,
        latest_change_statuses=latest_change_statuses,
        form4_photo_count=form4_photo_count,
        form4_missing_photo_count=len(form4_candidates) - form4_photo_count,
        grade8_photo_count=grade8_photo_count,
        grade8_missing_photo_count=len(grade8_candidates) - grade8_photo_count,
        next_school_student_id=preview_next_school_student_id(membership),
        class_options=_ssn_submission_class_options(),
    )


@ssn_submission_bp.get("/submit/history")
def submission_history():
    """Show one school's SSN-only roster and activity history."""
    account = _submission_account()
    if not account:
        return redirect(url_for("ssn_submission.submission_login"))
    membership = account.exam_school
    candidates = (
        SsnExamCandidate.query
        .filter_by(exam_school_id=membership.id)
        .order_by(SsnExamCandidate.updated_at.desc(), SsnExamCandidate.id.desc())
        .all()
    )
    candidate_ids = [candidate.id for candidate in candidates]
    deleted_candidates = [candidate for candidate in candidates if candidate.status == "deleted"]
    change_requests = (
        SsnCandidateChangeRequest.query
        .filter(
            SsnCandidateChangeRequest.exam_id == membership.exam_id,
            SsnCandidateChangeRequest.candidate_id.in_(candidate_ids),
        )
        .order_by(SsnCandidateChangeRequest.created_at.desc(), SsnCandidateChangeRequest.id.desc())
        .limit(120)
        .all()
    ) if candidate_ids else []
    import_batches = (
        SsnCandidateImportBatch.query
        .filter_by(exam_id=membership.exam_id, school_id=membership.school_id)
        .order_by(SsnCandidateImportBatch.created_at.desc(), SsnCandidateImportBatch.id.desc())
        .limit(80)
        .all()
    )
    audit_events = (
        SsnAuditEvent.query
        .filter(
            SsnAuditEvent.exam_id == membership.exam_id,
            SsnAuditEvent.school_id == membership.school_id,
        )
        .order_by(SsnAuditEvent.created_at.desc(), SsnAuditEvent.id.desc())
        .limit(160)
        .all()
    )
    action_labels = {
        "candidate_soft_deleted": "Arday la tirtiray",
        "candidate_permanently_deleted_from_duplicates": "Arday si joogto ah looga saaray",
        "candidate_permanently_deleted_school_cleanup": "Roster-ka dugsiga laga saaray",
        "candidate_change_requested": "Change Request la diray",
        "candidate_change_approved": "Change Request la ansixiyey",
        "candidate_change_rejected": "Change Request la diiday",
        "saved_draft": "Natiijo Draft la kaydiyey",
        "submitted_for_review": "Natiijo Review loo diray",
        "returned_to_draft": "Natiijo Draft loogu celiyey",
        "approved": "Natiijo la ansixiyey",
        "published_and_locked": "Natiijo la xiray",
        "reopened_for_correction": "Natiijo Published dib loo furay",
    }
    candidate_by_id = {candidate.id: candidate for candidate in candidates}
    activity_rows = []
    for event in audit_events:
        try:
            details = json.loads(event.details_json or "{}")
        except (TypeError, ValueError):
            details = {}
        if not isinstance(details, dict):
            details = {}
        candidate_id = details.get("candidate_id")
        candidate = candidate_by_id.get(int(candidate_id)) if str(candidate_id or "").isdigit() else None
        activity_rows.append({
            "event": event,
            "candidate_name": candidate.full_name_snapshot if candidate else details.get("candidate_name") or details.get("full_name") or "Arday SSN",
            "candidate_code": candidate.candidate_code if candidate else details.get("candidate_code"),
            "action": action_labels.get(event.action, event.action or "SSN activity"),
        })
    return render_template(
        "ssn_submission/history.html",
        account=account,
        membership=membership,
        deleted_candidates=deleted_candidates,
        change_requests=change_requests,
        import_batches=import_batches,
        activity_rows=activity_rows,
    )


@ssn_submission_bp.post("/submit/candidates")
def submit_candidate():
    account = _submission_account()
    if not account:
        return redirect(url_for("ssn_submission.submission_login"))
    membership = account.exam_school
    full_name = (request.form.get("full_name") or "").strip()
    external_reference = (request.form.get("external_reference") or "").strip()
    level_label = (request.form.get("level_label") or "").strip()
    class_label = (request.form.get("class_label") or "").strip()
    gender = (request.form.get("gender") or "").strip()
    mother_name = (request.form.get("mother_name") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    candidate_fields, field_errors = validate_candidate_fields(
        full_name=full_name,
        external_reference=external_reference,
        level_label=level_label,
        class_label=class_label,
        gender=gender,
        mother_name=mother_name,
        require_mother_name=True,
    )
    if field_errors:
        flash("Imtixaan-galaha lama kaydin: " + ", ".join(field_errors), "warning")
        return redirect(url_for("ssn_submission.dashboard"))
    if not phone:
        flash("Teleefanka ardayga waa qasab.", "warning")
        return redirect(url_for("ssn_submission.dashboard"))
    if not candidate_fields.get("gender"):
        flash("Jinsiga waa qasab: dooro Wiil ama Gabar.", "warning")
        return redirect(url_for("ssn_submission.dashboard"))
    if validate_against_exam(membership.exam, [candidate_fields], exam_school_id=membership.id):
        flash("Reference-kan hore ayuu SSN exam-kan ugu jiraa.", "warning")
        return redirect(url_for("ssn_submission.dashboard"))
    photo_path = None
    uploaded_photo = request.files.get("photo")
    if not uploaded_photo or not uploaded_photo.filename:
        flash("Sawirka ardayga waa qasab.", "warning")
        return redirect(url_for("ssn_submission.dashboard"))
    if not allowed_file(uploaded_photo.filename, ALLOWED_PHOTOS):
        flash("Sawirka ardaygu waa inuu noqdaa JPG, PNG ama WEBP.", "warning")
        return redirect(url_for("ssn_submission.dashboard"))
    try:
        photo_path = upload_image(uploaded_photo, "ssn/candidates")
    except Exception:
        flash("Sawirka ardayga lama soo gelin karin. Hubi sawirka oo mar kale isku day.", "danger")
        return redirect(url_for("ssn_submission.dashboard"))
    try:
        create_external_snapshot(
            exam=membership.exam,
            exam_school=membership,
            full_name=candidate_fields["full_name"],
            mother_name=candidate_fields.get("mother_name"),
            phone=phone,
            external_reference=candidate_fields["external_reference"],
            level_label=candidate_fields["level_label"],
            class_label=candidate_fields["class_label"],
            gender=candidate_fields.get("gender"),
            photo_path=photo_path,
        )
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "warning")
        return redirect(url_for("ssn_submission.dashboard"))
    flash("Ardeyga si sax ah ayaa loo diiwaangeliyey", "success")
    return redirect(url_for("ssn_submission.dashboard"))


@ssn_submission_bp.post("/submit/candidates/<int:candidate_id>/edit")
def edit_submission_candidate(candidate_id):
    account = _submission_account()
    if not account:
        return redirect(url_for("ssn_submission.submission_login"))
    membership = account.exam_school
    candidate = SsnExamCandidate.query.filter_by(
        id=candidate_id,
        exam_school_id=membership.id,
    ).filter(SsnExamCandidate.status != "deleted").first_or_404()
    full_name = (request.form.get("full_name") or "").strip()
    mother_name = (request.form.get("mother_name") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    level_label = (request.form.get("level_label") or "").strip()
    class_label = (request.form.get("class_label") or "").strip()
    gender = (request.form.get("gender") or "").strip()
    candidate_fields, field_errors = validate_candidate_fields(
        full_name=full_name,
        mother_name=mother_name,
        external_reference=candidate.external_reference or "",
        level_label=level_label,
        class_label=class_label,
        gender=gender,
        require_mother_name=True,
    )
    if field_errors:
        flash("Xogta ardayga lama cusboonaysiin: " + ", ".join(field_errors), "warning")
        return redirect(url_for("ssn_submission.dashboard"))
    if not phone:
        flash("Teleefanka ardayga waa qasab.", "warning")
        return redirect(url_for("ssn_submission.dashboard"))

    pending_change_requests = (
        SsnCandidateChangeRequest.query
        .filter_by(
            exam_id=membership.exam_id,
            candidate_id=candidate.id,
            status="pending",
        )
        .order_by(SsnCandidateChangeRequest.created_at.desc(), SsnCandidateChangeRequest.id.desc())
        .all()
    )
    if len(pending_change_requests) >= 3:
        flash("Ardaygan wuxuu leeyahay 3 isbeddel oo sugaya; ilaa Admin-ku go'aan gaaro edit kale lama samayn karo.", "warning")
        return redirect(url_for("ssn_submission.dashboard"))
    latest_pending_snapshot = None
    if pending_change_requests:
        try:
            latest_pending_snapshot = json.loads(pending_change_requests[0].proposed_json or "{}")
        except (TypeError, ValueError):
            latest_pending_snapshot = None
    before = latest_pending_snapshot or _candidate_change_snapshot(candidate)

    uploaded_photo = request.files.get("photo")
    photo_path = before.get("photo_path_snapshot") or candidate.photo_path_snapshot
    if uploaded_photo and uploaded_photo.filename:
        if not allowed_file(uploaded_photo.filename, ALLOWED_PHOTOS):
            flash("Sawirka ardaygu waa inuu noqdaa JPG, PNG ama WEBP.", "warning")
            return redirect(url_for("ssn_submission.dashboard"))
        try:
            photo_path = upload_image(uploaded_photo, "ssn/candidates")
        except Exception:
            flash("Sawirka ardayga lama cusboonaysiin karin. Hubi sawirka oo mar kale isku day.", "danger")
            return redirect(url_for("ssn_submission.dashboard"))
    if not photo_path:
        flash("Sawirka ardayga waa qasab.", "warning")
        return redirect(url_for("ssn_submission.dashboard"))

    proposed = {
        "full_name": candidate_fields["full_name"],
        "mother_name": candidate_fields["mother_name"],
        "phone": phone,
        "gender": candidate_fields["gender"],
        "level_label": candidate_fields["level_label"],
        "class_label": candidate_fields["class_label"],
        "photo_path_snapshot": photo_path,
    }
    if before == proposed:
        return redirect(url_for("ssn_submission.dashboard"))
    db.session.add(SsnCandidateChangeRequest(
        exam_id=membership.exam_id,
        candidate_id=candidate.id,
        requested_by_account_id=account.id,
        before_json=json.dumps(before, ensure_ascii=True),
        proposed_json=json.dumps(proposed, ensure_ascii=True),
        reason="School portal candidate profile edit",
        status="pending",
    ))
    db.session.add(SsnAuditEvent(
        exam_id=membership.exam_id,
        school_id=candidate.school_id,
        user_id=None,
        event_type="candidate_workflow",
        module="SSN Candidate Registry",
        action="candidate_change_requested",
        details_json=json.dumps({"candidate_id": candidate.id, "before": before, "after": proposed}, ensure_ascii=True),
        ip_address=request.remote_addr,
        user_agent=(request.user_agent.string or "")[:500],
    ))
    db.session.commit()
    flash("Change Request-ka waa la diray; Admin ayaa ansixinaya ka hor inta aan xogta SSN la beddelin.", "success")
    return redirect(url_for("ssn_submission.dashboard"))


@ssn_submission_bp.post("/submit/candidates/import")
def import_submission_candidates():
    account = _submission_account()
    if not account:
        return redirect(url_for("ssn_submission.submission_login"))
    membership = account.exam_school
    # Keep concurrent uploads for one school/exam in one ordered queue.
    membership = SsnExamSchool.query.filter_by(id=membership.id).with_for_update().one()
    uploaded = request.files.get("candidate_file")
    result = parse_candidate_file(uploaded, require_mother_name=True, require_phone=True) if uploaded else None
    errors = list(result.errors if result else ["File lama dooran."])
    if result and result.content_hash:
        previous_batch = SsnCandidateImportBatch.query.filter_by(
            exam_id=membership.exam.id,
            school_id=membership.school_id,
            content_hash=result.content_hash,
        ).first()
        if previous_batch:
            errors.append("File-kan hore ayaa loogu soo geliyey dugsigan SSN exam-kan; duplicate lama kaydinayo.")
    if not errors:
        errors.extend(validate_against_exam(membership.exam, result.rows, exam_school_id=membership.id))
    if errors:
        flash("Import lama kaydin: " + " | ".join(errors), "warning")
        return redirect(url_for("ssn_submission.dashboard"))
    try:
        batch = import_candidate_rows(
            exam=membership.exam,
            exam_school=membership,
            rows=result.rows,
            source_type="school_upload",
            filename=uploaded.filename,
            content_hash=result.content_hash,
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        flash("Import-ku wuu fashilmay; wax row ah lama kaydin.", "danger")
        return redirect(url_for("ssn_submission.dashboard"))
    flash(build_import_summary(result.rows), "ssn-import-success")
    return redirect(url_for("ssn_submission.dashboard"))


def _template_download_filename(*, school_name=None, extension):
    cleaned = unicodedata.normalize("NFKD", str(school_name or "")).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9]+", " ", cleaned).strip()
    school_part = f" - {cleaned}" if cleaned else ""
    return f"SSN{school_part} - Diiwaanka Ardeyda.{extension}"


def _template_download_headers(*, filename):
    # This response is school-scoped; a shared CDN/browser cache must never
    # reuse one school's filename for another school's download.
    return {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "private, no-store, max-age=0",
        "Pragma": "no-cache",
        "Vary": "Cookie",
    }


def _csv_template_response(*, school_name=None):
    body = "full_name,mother_name,phone,external_reference,gender,level_label,class_label\nExample Student Name Here,Mother Name Here,+252 61 0000000,,Female,Dugsi Dhexe,8aad\n"
    return Response(
        body,
        mimetype="text/csv",
        headers=_template_download_headers(
            filename=_template_download_filename(school_name=school_name, extension="csv")
        ),
    )


def _xlsx_template_response(*, organization=None, school_name=None, exam_title=None):
    organization_name = getattr(organization, "name", None) or "SSN · Midowga Imtixaanka Dhexe"
    organization_logo_path = getattr(organization, "logo_path", None)
    return Response(
        create_ssn_candidate_template(
            organization_name=organization_name,
            organization_logo_path=organization_logo_path,
            school_name=school_name,
            exam_title=exam_title,
        ).getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=_template_download_headers(
            filename=_template_download_filename(school_name=school_name, extension="xlsx")
        ),
    )


@ssn_submission_bp.get("/submit/template.csv")
def submission_template():
    account = _submission_account()
    school_name = account.exam_school.school.name if account else None
    return _csv_template_response(school_name=school_name)


@ssn_submission_bp.get("/submit/template.xlsx")
def submission_template_xlsx():
    account = _submission_account()
    if not account:
        return _xlsx_template_response()
    membership = account.exam_school
    return _xlsx_template_response(
        organization=membership.exam.organization,
        school_name=membership.school.name,
        exam_title=membership.exam.title,
    )


@ssn_submission_bp.get("/verify/<token>")
def verify_candidate(token):
    candidate = SsnExamCandidate.query.filter(
        SsnExamCandidate.qr_token == token,
        SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
    ).first()
    card = SsnAdmissionCard.query.filter_by(candidate_id=candidate.id).first() if candidate else None
    valid = bool(candidate and card and card.status != "revoked")
    return render_template(
        "ssn_submission/verify.html",
        valid=valid,
        candidate=candidate if valid else None,
        card=card if valid else None,
        exam=candidate.exam if valid else None,
    )


def _ssn_paper_payload(paper):
    candidate = paper.candidate
    subject = paper.subject
    existing_result = SsnCandidateResult.query.filter_by(
        candidate_id=candidate.id,
        subject_id=subject.id,
    ).first()
    return {
        "paper_id": paper.id,
        "paper_code": paper.blind_code,
        "candidate_id": candidate.id,
        "candidate_code": candidate.candidate_code,
        "student_id": candidate.school_student_id or candidate.candidate_code,
        "full_name": candidate.full_name_snapshot,
        "mother_name": candidate.mother_name_snapshot,
        "phone": candidate.phone_snapshot,
        "gender": candidate.gender_snapshot,
        "school": candidate.exam_school.school.name if candidate.exam_school and candidate.exam_school.school else None,
        "level": candidate.level_label,
        "class": candidate.class_label,
        "subject_id": subject.id,
        "subject": subject.name,
        "max_score": float(ssn_subject_max_score(candidate.exam_id, subject, candidate.level_label)),
        "exam_id": candidate.exam_id,
        "exam_title": candidate.exam.title,
        "result_status": existing_result.status if existing_result else "not_started",
    }


def _require_ssn_scan_workspace():
    if not current_user.is_authenticated or not current_user.is_active:
        abort(403)
    teacher = getattr(current_user, "teacher_profile", None)
    if (
        current_workspace() != WORKSPACE_SSN
        and teacher
        and teacher.is_active
        and teacher.employment_status == "Active"
        and getattr(teacher, "user_id", None) == current_user.id
    ):
        session[WORKSPACE_SESSION_KEY] = WORKSPACE_SSN
    if current_workspace() != WORKSPACE_SSN:
        abort(403, description="SSN paper scan-ku wuxuu shaqeeyaa oo keliya SSN workspace-ka.")


def ssn_scan_teacher_required(view):
    """Send sticker QR scans to the isolated SSN teacher login.

    The generic Flask login decorator sends an anonymous scan to the admin
    login. A sticker is a teacher result-entry workflow, so it must preserve
    the scanned URL and use the SSN-branded teacher login instead.
    """
    @wraps(view)
    def wrapped(*args, **kwargs):
        teacher = getattr(current_user, "teacher_profile", None)
        if not (
            current_user.is_authenticated
            and current_user.is_active
            and teacher
            and teacher.is_active
            and teacher.employment_status == "Active"
            and getattr(teacher, "user_id", None) == current_user.id
        ):
            return redirect(url_for("teacher_portal.login", next=request.url))
        session[WORKSPACE_SESSION_KEY] = WORKSPACE_SSN
        return view(*args, **kwargs)

    return wrapped


def _active_teacher_ssn_assignment(exam_id):
    """Return the current teacher's exam assignment, if this is a teacher session."""
    teacher = getattr(current_user, "teacher_profile", None)
    if not teacher or not teacher.is_active or teacher.employment_status != "Active":
        return None
    if getattr(teacher, "user_id", None) != current_user.id:
        return None
    return SsnTeacherAssignment.query.filter_by(
        exam_id=exam_id,
        teacher_id=teacher.id,
        is_active=True,
    ).first()


def _ssn_result_kind(status):
    status = str(status or "")
    if "absent" in status:
        return "absent"
    if "withheld" in status:
        return "withheld"
    return "present"


def _ssn_result_phase(status):
    status = str(status or "")
    if status in {"absent", "withheld"}:
        return "draft"
    for phase in ("locked", "approved", "submitted", "draft"):
        if status == phase or status.endswith(f"_{phase}"):
            return phase
    return "draft"


def _ssn_result_status(kind, phase):
    return phase if kind == "present" else f"{kind}_{phase}"


def _record_ssn_result_audit(exam, candidate, action, details):
    db.session.add(SsnAuditEvent(
        exam_id=exam.id,
        school_id=candidate.school_id if candidate else None,
        user_id=current_user.id if current_user.is_authenticated else None,
        event_type="result_workflow",
        module="SSN Result Entry",
        action=action,
        details_json=json.dumps(details, ensure_ascii=True, default=str),
        ip_address=request.remote_addr,
        user_agent=(request.user_agent.string or "")[:500],
    ))


def _publish_ssn_result_to_core(result):
    """Project an approved SSN result into the existing EMS Result contract."""
    integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=result.exam_id).first()
    if not integration or not integration.core_exam:
        raise ValueError("SSN exam-kan core exam kuma xirna.")
    mapping = SsnCandidateCoreMap.query.filter_by(
        ssn_exam_id=result.exam_id,
        candidate_id=result.candidate_id,
    ).first()
    if not mapping or not mapping.core_student:
        raise ValueError("Ardaygan wali core Student identity looma diyaarin.")
    subject_name = (result.subject.name or "").strip()
    subject_maps = (
        SsnExamSubjectCoreMap.query
        .join(AcademicYearSubject, AcademicYearSubject.id == SsnExamSubjectCoreMap.core_year_subject_id)
        .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearSubject.academic_year_level_id)
        .filter(SsnExamSubjectCoreMap.ssn_subject_id == result.subject_id)
        .order_by(AcademicYearSubject.sort_order, AcademicYearSubject.id)
        .all()
    )
    core_subject_mapping = next(
        (
            item
            for item in subject_maps
            if item.core_subject
            and item.core_subject.is_active
            and item.core_year_subject.academic_year_level.legacy_level_id == mapping.core_student.academic_level_id
        ),
        None,
    )
    if not core_subject_mapping:
        raise ValueError(
            f"Maaddada {subject_name} si sax ah looguma xirin heerka ardaygan. "
            "Admin-ka ha sameeyo Sync Setup-ka core."
        )
    core_subject = core_subject_mapping.core_subject
    normalized_ssn_name = " ".join(subject_name.casefold().split())
    normalized_core_name = " ".join((core_subject.name or "").casefold().split())
    normalized_year_subject_name = " ".join((core_subject_mapping.core_year_subject.name or "").casefold().split())
    if normalized_ssn_name != normalized_core_name or normalized_ssn_name != normalized_year_subject_name:
        raise ValueError(
            f"Maaddada SSN '{subject_name}' waxay ku xiran tahay core '{core_subject_mapping.core_year_subject.name}'. "
            "Magacyadu waa inay is waafaqaan ka hor Publish & Lock."
        )
    core_max_score = resolve_subject_max_score(
        core_subject,
        exam=integration.core_exam,
        academic_year_level_id=core_subject_mapping.core_year_subject.academic_year_level_id,
        academic_level_id=mapping.core_student.academic_level_id,
    )

    core_result = Result.query.filter_by(
        student_id=mapping.core_student_id,
        exam_id=integration.core_exam_id,
        subject_id=core_subject.id,
    ).first()
    if not core_result:
        core_result = Result(
            student_id=mapping.core_student_id,
            exam_id=integration.core_exam_id,
            subject_id=core_subject.id,
        )
        db.session.add(core_result)
    kind = _ssn_result_kind(result.status)
    if result.points is None or core_max_score <= 0:
        core_result.score = Decimal("0")
    else:
        # Core Result stores the raw mark for its own configured maximum.
        # This keeps a legacy SSN 88/100 and a current SSN 8.8/10 identical
        # after publication, without rewriting the historical SSN snapshot.
        core_result.score = ssn_score_for_core(result.points, result.max_score, core_max_score)
    core_result.grade_override = {"absent": "Maqan", "withheld": "Withheld"}.get(kind)
    core_result.comment = f"SSN · {result.candidate.exam.title} · {kind}" if kind != "present" else f"SSN · {result.candidate.exam.title}"
    core_result.is_published = True
    return core_result


@ssn_submission_bp.get("/results/scan/<token>")
@ssn_scan_teacher_required
def scan_ssn_paper(token):
    _require_ssn_scan_workspace()
    paper = SsnCandidatePaper.query.filter_by(qr_token=token).first_or_404()
    if paper.candidate.status in {"withdrawn", "deleted"}:
        abort(410, description="Paper-kan waxaa laga saaray liiska SSN.")
    payload = _ssn_paper_payload(paper)
    if request.args.get("format") == "json":
        return jsonify(payload)
    return render_template(
        "ssn_submission/result_paper.html",
        paper=paper,
        payload=payload,
        scan_url=url_for("ssn_submission.scan_ssn_paper", token=paper.qr_token, _external=True),
    )


@ssn_submission_bp.get("/results/scan/candidate/<token>")
@ssn_scan_teacher_required
def scan_ssn_candidate(token):
    """Open a Seat Mixer sticker and choose the subject at scan time."""
    _require_ssn_scan_workspace()
    candidate = SsnExamCandidate.query.filter_by(qr_token=token).first_or_404()
    if candidate.status in {"withdrawn", "deleted"}:
        abort(410, description="Ardaygan waxaa laga saaray liiska SSN.")
    teacher = getattr(current_user, "teacher_profile", None)
    if teacher and teacher.is_active and teacher.employment_status == "Active":
        assignment = _active_teacher_ssn_assignment(candidate.exam_id)
        if not assignment:
            abort(403, description="Macallinkan looma xilsaarin SSN exam-kan.")
        return redirect(url_for(
            "teacher_portal.ssn_result_entry",
            qr_token=candidate.qr_token,
        ))

    subjects = ssn_subjects_for_level(candidate.exam_id, candidate.level_label)
    selected_subject = None
    selected_subject_id = request.args.get("subject_id", type=int)
    if selected_subject_id:
        selected_subject = next((item for item in subjects if item.id == selected_subject_id), None)
    existing_result = (
        SsnCandidateResult.query
        .filter_by(candidate_id=candidate.id, subject_id=selected_subject.id)
        .first()
        if selected_subject else None
    )
    subject_max_scores = {
        subject.id: ssn_subject_max_score(candidate.exam_id, subject, candidate.level_label)
        for subject in subjects
    }
    selected_max_score = subject_max_scores.get(selected_subject.id) if selected_subject else None
    existing_display_points = (
        ssn_rescale_score(existing_result.points, existing_result.max_score, selected_max_score)
        if existing_result and existing_result.points is not None and selected_max_score is not None
        else existing_result.points if existing_result and existing_result.points is not None else None
    )
    existing_grade = (
        ssn_grade_details(
            candidate.exam_id,
            existing_display_points,
            selected_max_score,
            level_label=candidate.level_label,
        )["grade"]
        if existing_result and existing_display_points is not None and selected_max_score and _ssn_result_kind(existing_result.status) == "present"
        else None
    )
    school = candidate.exam_school.school if candidate.exam_school else None
    payload = {
        "candidate_id": candidate.id,
        "candidate_code": candidate.candidate_code,
        "full_name": candidate.full_name_snapshot,
        "mother_name": candidate.mother_name_snapshot,
        "phone": candidate.phone_snapshot,
        "gender": candidate.gender_snapshot,
        "school": school.name if school else "-",
        "level": candidate.level_label,
        "class": candidate.class_label,
        "exam_id": candidate.exam_id,
        "exam_title": candidate.exam.title,
        "subjects": [
            {"id": subject.id, "name": subject.name, "max_score": float(subject_max_scores[subject.id])}
            for subject in subjects
        ],
        "selected_subject_id": selected_subject.id if selected_subject else None,
        "result_status": existing_result.status if existing_result else "not_started",
    }
    if request.args.get("format") == "json":
        return jsonify(payload)
    return render_template(
        "ssn_submission/result_candidate.html",
        candidate=candidate,
        school=school,
        subjects=subjects,
        selected_subject=selected_subject,
        existing_result=existing_result,
        existing_display_points=existing_display_points,
        existing_grade=existing_grade,
        subject_max_scores=subject_max_scores,
        selected_max_score=selected_max_score,
        scan_url=url_for("ssn_submission.scan_ssn_candidate", token=candidate.qr_token, _external=True),
    )


@ssn_submission_bp.post("/results/scan/candidate/<token>")
@ssn_scan_teacher_required
def save_ssn_candidate_result(token):
    """Save one scanned candidate/subject result as a SSN draft."""
    _require_ssn_scan_workspace()
    candidate = SsnExamCandidate.query.filter_by(qr_token=token).first_or_404()
    if candidate.status in {"withdrawn", "deleted"}:
        abort(410, description="Ardaygan waxaa laga saaray liiska SSN.")
    teacher = getattr(current_user, "teacher_profile", None)
    if teacher and teacher.is_active and teacher.employment_status == "Active":
        assignment = _active_teacher_ssn_assignment(candidate.exam_id)
        if not assignment:
            abort(403, description="Macallinkan looma xilsaarin SSN exam-kan.")
        return redirect(url_for(
            "teacher_portal.ssn_result_entry",
            assignment_id=assignment.id,
            candidate_id=candidate.id,
        ))
    try:
        subject_id = int(request.form.get("subject_id"))
    except (TypeError, ValueError):
        flash("Dooro maaddada natiijada.", "warning")
        return redirect(url_for("ssn_submission.scan_ssn_candidate", token=token))
    subject = SsnExamSubject.query.filter_by(
        id=subject_id,
        exam_id=candidate.exam_id,
        is_active=True,
    ).first()
    if not subject:
        flash("Maaddada la doortay kama tirsana SSN exam-kan.", "warning")
        return redirect(url_for("ssn_submission.scan_ssn_candidate", token=token))
    allowed_subject_ids = {item.id for item in ssn_subjects_for_level(candidate.exam_id, candidate.level_label)}
    if subject.id not in allowed_subject_ids:
        flash("Maaddadan kuma xirna heerka ardaygan. Dooro maadada heerka saxda ah.", "warning")
        return redirect(url_for("ssn_submission.scan_ssn_candidate", token=token))

    existing = SsnCandidateResult.query.filter_by(
        candidate_id=candidate.id,
        subject_id=subject.id,
    ).first()
    if existing and _ssn_result_phase(existing.status) in {"approved", "locked"}:
        flash("Natiijadan hore ayaa loo ansixiyey ama loo xiray; wax ka beddel cusub wuxuu u baahan yahay review request.", "warning")
        return redirect(url_for("ssn_submission.scan_ssn_candidate", token=token, subject_id=subject.id))

    result_state = (request.form.get("result_state") or "present").strip().lower()
    if result_state not in {"present", "absent", "withheld"}:
        flash("Xaaladda natiijada lama aqoonsan.", "warning")
        return redirect(url_for("ssn_submission.scan_ssn_candidate", token=token, subject_id=subject.id))

    configured_max_score = ssn_subject_max_score(candidate.exam_id, subject, candidate.level_label)
    # Grade Management is the live source of truth. An old /100 snapshot must
    # not allow the QR entry page to accept a new score above the current /10.
    max_score = configured_max_score
    points = None
    if result_state == "present":
        points, score_error = ssn_parse_score_input(request.form.get("points"), max_score)
        if score_error == "over_max":
            flash(f"Dhibcaha waa inay u dhexeeyaan 0 iyo {max_score}. ", "warning")
            return redirect(url_for("ssn_submission.scan_ssn_candidate", token=token, subject_id=subject.id))
        if score_error:
            flash("Dhibcaha waa inay noqdaan number sax ah oo leh ugu badnaan laba meelood oo jajab ah.", "warning")
            return redirect(url_for("ssn_submission.scan_ssn_candidate", token=token, subject_id=subject.id))

    if not existing:
        existing = SsnCandidateResult(
            exam_id=candidate.exam_id,
            candidate_id=candidate.id,
            subject_id=subject.id,
            entered_by_id=current_user.id,
        )
        db.session.add(existing)
    save_mode = (request.form.get("save_mode") or "draft").strip().lower()
    phase = "submitted" if save_mode == "submit" else "draft"
    existing.points = points
    existing.max_score = max_score
    existing.status = _ssn_result_status(result_state, phase)
    existing.entered_by_id = current_user.id
    existing.submitted_at = datetime.utcnow()
    existing.approved_by_id = None
    existing.approved_at = None
    existing.published_at = None
    _record_ssn_result_audit(
        candidate.exam,
        candidate,
        "submitted_for_review" if phase == "submitted" else "saved_draft",
        {"candidate_id": candidate.id, "subject_id": subject.id, "points": points, "state": result_state},
    )
    db.session.commit()
    label = {
        "present": f"{points} / {max_score}",
        "absent": "Maqan",
        "withheld": "Withheld",
    }[result_state]
    message = "waxaa loo gudbiyey Review" if phase == "submitted" else "waa la kaydiyey Draft"
    flash(f"Natiijada {candidate.full_name_snapshot} · {subject.name} {message}: {label}.", "success")
    return redirect(url_for("ssn_submission.scan_ssn_candidate", token=token, subject_id=subject.id))


@ssn_exam_bp.get("/<int:exam_id>/results/review")
@ssn_admin_required
def ssn_result_review(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    results = (
        SsnCandidateResult.query
        .options(
            selectinload(SsnCandidateResult.change_requests),
            joinedload(SsnCandidateResult.candidate)
            .joinedload(SsnExamCandidate.exam_school)
            .joinedload(SsnExamSchool.school),
            joinedload(SsnCandidateResult.subject),
        )
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateResult.candidate_id)
        .join(SsnExamSubject, SsnExamSubject.id == SsnCandidateResult.subject_id)
        .filter(
            SsnCandidateResult.exam_id == exam.id,
            SsnExamCandidate.status.notin_(("deleted", "withdrawn")),
        )
        .order_by(SsnCandidateResult.updated_at.desc(), SsnCandidateResult.id.desc())
        .all()
    )
    counts = {phase: sum(1 for item in results if _ssn_result_phase(item.status) == phase) for phase in ("draft", "submitted", "approved", "locked")}
    candidates = (
        SsnExamCandidate.query
        .filter(
            SsnExamCandidate.exam_id == exam.id,
            SsnExamCandidate.status.notin_(("deleted", "withdrawn")),
        )
        .options(
            joinedload(SsnExamCandidate.exam_school).joinedload(SsnExamSchool.school),
        )
        .order_by(SsnExamCandidate.full_name_snapshot.asc(), SsnExamCandidate.id.asc())
        .all()
    )
    active_subjects = (
        SsnExamSubject.query
        .filter_by(exam_id=exam.id, is_active=True)
        .order_by(SsnExamSubject.sort_order.asc(), SsnExamSubject.name.asc())
        .all()
    )
    subject_groups = ssn_subject_level_groups(exam.id, active_subjects)
    subject_ids_by_scope = {
        scope: {subject.id for subject in grouped}
        for scope, grouped in subject_groups.items()
    }
    assignments = (
        SsnTeacherAssignment.query
        .filter_by(exam_id=exam.id, is_active=True)
        .options(
            joinedload(SsnTeacherAssignment.teacher),
            joinedload(SsnTeacherAssignment.ssn_subject),
        )
        .order_by(SsnTeacherAssignment.id.asc())
        .all()
    )
    subject_teacher_names = {}
    for assignment in assignments:
        teacher_name = getattr(assignment.teacher, "full_name", None) or "Macallin aan la magacaabin"
        if assignment.ssn_subject_id:
            subject_teacher_names.setdefault(assignment.ssn_subject_id, set()).add(teacher_name)
        else:
            for subject in active_subjects:
                subject_teacher_names.setdefault(subject.id, set()).add(teacher_name)
    entered_by_ids = {item.entered_by_id for item in results if item.entered_by_id}
    entered_users = {
        user.id: user
        for user in User.query.filter(User.id.in_(entered_by_ids)).all()
    } if entered_by_ids else {}
    revision_user_ids = {
        revision.requested_by_id
        for item in results
        for revision in (item.change_requests or [])
        if revision.requested_by_id
    }
    revision_users = {
        user.id: user
        for user in User.query.filter(User.id.in_(revision_user_ids)).all()
    } if revision_user_ids else {}

    school_progress_map = {}
    for candidate in candidates:
        school = candidate.exam_school.school if candidate.exam_school else None
        school_name = school.name if school else "Dugsi aan la aqoon"
        item = school_progress_map.setdefault(school_name, {
            "name": school_name,
            "logo_path": getattr(school, "logo_path", None),
            "candidates": 0,
            "expected": 0,
            "entered": 0,
            "draft": 0,
            "review": 0,
            "approved": 0,
            "locked": 0,
        })
        item["candidates"] += 1
        scope = ssn_subject_level_key(candidate.level_label)
        item["expected"] += len(subject_ids_by_scope.get(scope, set()))

    result_by_key = {(item.candidate_id, item.subject_id): item for item in results}
    for candidate in candidates:
        school = candidate.exam_school.school if candidate.exam_school else None
        school_name = school.name if school else "Dugsi aan la aqoon"
        item = school_progress_map[school_name]
        scope = ssn_subject_level_key(candidate.level_label)
        for subject_id in subject_ids_by_scope.get(scope, set()):
            result = result_by_key.get((candidate.id, subject_id))
            if not result:
                continue
            item["entered"] += 1
            phase = _ssn_result_phase(result.status)
            item["review" if phase == "submitted" else phase] += 1

    school_progress = sorted(school_progress_map.values(), key=lambda item: item["name"].casefold())
    for item in school_progress:
        item["percent"] = round((item["entered"] / item["expected"]) * 100) if item["expected"] else 0

    candidate_scope_by_id = {
        candidate.id: ssn_subject_level_key(candidate.level_label)
        for candidate in candidates
    }
    # Keep the dashboard counters linear in the number of submitted rows.
    # The previous subject-by-subject list scan multiplied work by the number
    # of subjects for every review page request.
    result_by_subject_scope = {}
    for item in results:
        scope = candidate_scope_by_id.get(item.candidate_id)
        if scope:
            result_by_subject_scope.setdefault((scope, item.subject_id), []).append(item)

    subject_progress = []
    for scope in ("secondary", "middle"):
        for subject in subject_groups.get(scope, []):
            subject_results = result_by_subject_scope.get((scope, subject.id), [])
            subject_progress.append({
                "id": subject.id,
                "name": subject.name,
                "scope": scope,
                "teachers": sorted(subject_teacher_names.get(subject.id, set()), key=str.casefold),
                "entered": len(subject_results),
                "review": sum(1 for item in subject_results if _ssn_result_phase(item.status) == "submitted"),
                "approved": sum(1 for item in subject_results if _ssn_result_phase(item.status) == "approved"),
                "locked": sum(1 for item in subject_results if _ssn_result_phase(item.status) == "locked"),
            })
    expected_total = sum(item["expected"] for item in school_progress)
    entered_total = sum(
        len(subject_results)
        for subject_results in result_by_subject_scope.values()
    )
    overview = {
        "schools": len(school_progress),
        "candidates": len(candidates),
        "subjects": len(active_subjects),
        "secondary_subjects": len(subject_ids_by_scope.get("secondary", set())),
        "middle_subjects": len(subject_ids_by_scope.get("middle", set())),
        "assignments": len(assignments),
        "expected": expected_total,
        "entered": entered_total,
        "completion": round((entered_total / expected_total) * 100) if expected_total else 0,
        "teachers": len({item.teacher_id for item in assignments}),
    }
    review_rows = []
    for item in results:
        # The unique candidate/subject row is always the current/latest
        # version. Older teacher submissions remain visible only inside the
        # expandable history attached to that current row.
        change_history = sorted(
            list(item.change_requests or []),
            key=lambda entry: (entry.created_at or datetime.min, entry.id or 0),
            reverse=False,
        )
        phase = _ssn_result_phase(item.status)
        submission_count = int(item.submission_count or 0)
        if not submission_count and phase in {"submitted", "approved", "locked"}:
            submission_count = 1
        phase_labels = {
            "draft": "Qabyo",
            "submitted": "Review",
            "approved": "Approved",
            "locked": "Published",
        }

        def history_phase_label(reason, after=True, fallback="Qabyo"):
            text = str(reason or "").lower()
            if "xaalad" in text:
                text = text.split("xaalad", 1)[1]
            if "->" in text:
                text = text.split("->", 1)[1 if after else 0]
            if "locked" in text:
                return "Published"
            if "approved" in text:
                return "Approved"
            if "submitted" in text:
                return "Review"
            if "draft" in text:
                return "Qabyo"
            return fallback

        def history_attempt(reason):
            match = re.search(r"\((\d+)\s*/\s*5\)", str(reason or ""))
            return int(match.group(1)) if match else None

        def history_actor(user_id, fallback_user_id=None):
            user = revision_users.get(user_id) or entered_users.get(fallback_user_id)
            profile = getattr(user, "teacher_profile", None) if user else None
            return {
                "name": getattr(user, "full_name", None) or "Macallin aan la aqoon",
                "code": getattr(profile, "teacher_code", None),
                "photo_path": getattr(profile, "photo_path", None),
            }

        history = []
        if change_history:
            first_revision = change_history[0]
            initial_actor = history_actor(first_revision.requested_by_id, item.entered_by_id)
            history.append({
                "label": "Gelintii bilowga",
                "phase": history_phase_label(first_revision.reason, after=False),
                "submission_label": "—",
                "old_points": None,
                "new_points": first_revision.old_points,
                "reason": "Nooca ugu horreeyey ee macallinku kaydiyey.",
                "actor_name": initial_actor["name"],
                "actor_code": initial_actor["code"],
                "actor_photo_path": initial_actor["photo_path"],
                "created_at": item.created_at,
                "is_initial": True,
            })
            for revision_number, revision in enumerate(change_history, 1):
                actor = history_actor(revision.requested_by_id, item.entered_by_id)
                attempt = history_attempt(revision.reason)
                history.append({
                    "label": f"Isbeddelka {revision_number}aad",
                    "phase": history_phase_label(revision.reason),
                    "submission_label": f"Gudbin {attempt}" if attempt else "Sixitaan",
                    "old_points": revision.old_points,
                    "new_points": revision.new_points,
                    "reason": revision.reason,
                    "actor_name": actor["name"],
                    "actor_code": actor["code"],
                    "actor_photo_path": actor["photo_path"],
                    "created_at": revision.created_at,
                    "is_initial": False,
                })
        else:
            actor = history_actor(None, item.entered_by_id)
            history.append({
                "label": "Gelintii bilowga",
                "phase": phase_labels.get(phase, str(phase or "").capitalize()),
                "submission_label": f"Gudbin {submission_count}" if submission_count else "—",
                "old_points": None,
                "new_points": item.points,
                "reason": "Nooca hadda kaydsan.",
                "actor_name": actor["name"],
                "actor_code": actor["code"],
                "actor_photo_path": actor["photo_path"],
                "created_at": item.created_at,
                "is_initial": True,
            })
        grade_details = (
            ssn_grade_details(
                item.exam_id,
                item.points,
                item.max_score,
                level_label=item.candidate.level_label,
            )
            if _ssn_result_kind(item.status) == "present" and item.points is not None
            else {"percentage": None, "grade": None}
        )
        entered_teacher = getattr(entered_users.get(item.entered_by_id), "teacher_profile", None)
        review_rows.append({
            "result": item,
            "phase": phase,
            "kind": _ssn_result_kind(item.status),
            "percentage": grade_details["percentage"],
            "grade": grade_details["grade"],
            "submission_count": max(0, submission_count),
            "submission_limit": 5,
            "history": history,
            "teacher_name": (
                getattr(entered_users.get(item.entered_by_id), "full_name", None)
                or "Weli lama gudbin"
            ),
            "teacher_code": getattr(entered_teacher, "teacher_code", None),
            "teacher_photo_path": getattr(entered_teacher, "photo_path", None),
        })
    review_row_by_key = {
        (row["result"].candidate_id, row["result"].subject_id): row
        for row in review_rows
    }
    subject_by_id = {subject.id: subject for subject in active_subjects}
    candidate_groups = []
    for candidate in candidates:
        school = candidate.exam_school.school if candidate.exam_school else None
        scope = ssn_subject_level_key(candidate.level_label)
        expected_subject_ids = sorted(
            subject_ids_by_scope.get(scope, set()),
            key=lambda subject_id: (
                getattr(subject_by_id.get(subject_id), "sort_order", 0),
                getattr(subject_by_id.get(subject_id), "name", "").casefold(),
            ),
        )
        subject_cells = [
            {
                "subject": subject_by_id[subject_id],
                "row": review_row_by_key.get((candidate.id, subject_id)),
            }
            for subject_id in expected_subject_ids
            if subject_id in subject_by_id
        ]
        # Put submitted/result-bearing subjects first in the student dialog;
        # untouched subjects remain visible but are grouped at the bottom.
        subject_cells.sort(key=lambda cell: 0 if cell["row"] else 1)
        entered_count = sum(1 for cell in subject_cells if cell["row"])
        candidate_groups.append({
            "candidate": candidate,
            "school_name": school.name if school else "Dugsi aan la aqoon",
            "school_logo_path": getattr(school, "logo_path", None),
            "scope": scope or "unmapped",
            "subjects": subject_cells,
            "expected": len(subject_cells),
            "entered": entered_count,
            "review": sum(1 for cell in subject_cells if cell["row"] and cell["row"]["phase"] == "submitted"),
            "approved": sum(1 for cell in subject_cells if cell["row"] and cell["row"]["phase"] == "approved"),
            "locked": sum(1 for cell in subject_cells if cell["row"] and cell["row"]["phase"] == "locked"),
        })
    candidate_groups.sort(key=lambda item: item["candidate"].full_name_snapshot.casefold())
    return render_template(
        "admin/ssn_exams/result_review.html",
        exam=exam,
        results=results,
        review_rows=review_rows,
        counts=counts,
        integration=SsnCoreIntegration.query.filter_by(ssn_exam_id=exam.id).first(),
        overview=overview,
        school_progress=school_progress,
        subject_progress=subject_progress,
        assignment_count=len(assignments),
        candidate_groups=candidate_groups,
    )


@ssn_exam_bp.post("/<int:exam_id>/results/<int:result_id>/reject")
@ssn_admin_required
def reject_ssn_result(exam_id, result_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    result = (
        SsnCandidateResult.query
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateResult.candidate_id)
        .filter(SsnCandidateResult.id == result_id, SsnExamCandidate.exam_id == exam.id)
        .first_or_404()
    )
    current_phase = _ssn_result_phase(result.status)
    if current_phase not in {"submitted", "approved"}:
        flash("Kaliya natiijada Review ama Approved ku jirta ayaa dib loogu celin karaa Draft.", "warning")
        return redirect(url_for("ssn_exam.ssn_result_review", exam_id=exam.id))
    kind = _ssn_result_kind(result.status)
    result.status = _ssn_result_status(kind, "draft")
    result.approved_by_id = None
    result.approved_at = None
    _record_ssn_result_audit(
        exam,
        result.candidate,
        "returned_to_draft",
        {
            "result_id": result.id,
            "previous_phase": current_phase,
            "reason": (request.form.get("reason") or "Admin ayaa dib ugu celiyey Draft").strip(),
        },
    )
    db.session.commit()
    flash("Natiijada waxaa dib loogu celiyey Draft si loo saxo.", "success")
    return redirect(url_for("ssn_exam.ssn_result_review", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/results/<int:result_id>/approve")
@ssn_admin_required
def approve_ssn_result(exam_id, result_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    result = (
        SsnCandidateResult.query
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateResult.candidate_id)
        .filter(SsnCandidateResult.id == result_id, SsnExamCandidate.exam_id == exam.id)
        .first_or_404()
    )
    if _ssn_result_phase(result.status) != "submitted":
        flash("Natiijada waa inay marka hore ku jirtaa Review.", "warning")
        return redirect(url_for("ssn_exam.ssn_result_review", exam_id=exam.id))
    result.status = _ssn_result_status(_ssn_result_kind(result.status), "approved")
    result.approved_by_id = current_user.id
    result.approved_at = datetime.utcnow()
    _record_ssn_result_audit(exam, result.candidate, "approved", {"result_id": result.id, "points": result.points})
    db.session.commit()
    flash("Natiijada waa la ansixiyey. Hadda waa diyaar in la publish-gareeyo.", "success")
    return redirect(url_for("ssn_exam.ssn_result_review", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/results/<int:result_id>/publish-lock")
@ssn_admin_required
def publish_lock_ssn_result(exam_id, result_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    result = (
        SsnCandidateResult.query
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateResult.candidate_id)
        .filter(SsnCandidateResult.id == result_id, SsnExamCandidate.exam_id == exam.id)
        .first_or_404()
    )
    if _ssn_result_phase(result.status) != "approved":
        flash("Natiijada waa inay marka hore noqotaa Approved.", "warning")
        return redirect(url_for("ssn_exam.ssn_result_review", exam_id=exam.id))
    try:
        _publish_ssn_result_to_core(result)
    except ValueError as exc:
        db.session.rollback()
        flash(f"Publish lama samayn: {exc}", "warning")
        return redirect(url_for("ssn_exam.ssn_result_review", exam_id=exam.id))
    result.status = _ssn_result_status(_ssn_result_kind(result.status), "locked")
    result.published_at = datetime.utcnow()
    _record_ssn_result_audit(exam, result.candidate, "published_and_locked", {"result_id": result.id, "points": result.points})
    db.session.commit()
    flash("Natiijada waa la publish-gareeyey oo la xiray; portalka ardayga ayaa hadda ka akhrinaya core result-ka.", "success")
    return redirect(url_for("ssn_exam.ssn_result_review", exam_id=exam.id))


@ssn_exam_bp.post("/<int:exam_id>/results/<int:result_id>/reopen")
@ssn_admin_required
def reopen_ssn_result(exam_id, result_id):
    """Reopen a published SSN snapshot without mutating the original core workflow."""
    exam = SsnJointExam.query.get_or_404(exam_id)
    result = (
        SsnCandidateResult.query
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateResult.candidate_id)
        .filter(SsnCandidateResult.id == result_id, SsnExamCandidate.exam_id == exam.id)
        .first_or_404()
    )
    if _ssn_result_phase(result.status) != "locked":
        flash("Kaliya natiijada Published / Locked ah ayaa dib loo furi karaa.", "warning")
        return redirect(url_for("ssn_exam.ssn_result_review", exam_id=exam.id))
    reason = " ".join((request.form.get("reason") or "").split())
    if len(reason) < 5:
        flash("Sababta dib-u-furista waa khasab; geli ugu yaraan 5 xaraf.", "warning")
        return redirect(url_for("ssn_exam.ssn_result_review", exam_id=exam.id))
    previous_phase = _ssn_result_phase(result.status)
    result.status = _ssn_result_status(_ssn_result_kind(result.status), "draft")
    result.approved_by_id = None
    result.approved_at = None
    result.published_at = None
    _record_ssn_result_audit(
        exam,
        result.candidate,
        "reopened_for_correction",
        {
            "result_id": result.id,
            "previous_phase": previous_phase,
            "reason": reason,
            "points": result.points,
        },
    )
    db.session.commit()
    flash("Natiijada Published dib ayaa loogu furay Draft si loo saxo; portalka SSN kama muuqanayso ilaa mar kale la publish-gareeyo.", "success")
    return redirect(url_for("ssn_exam.ssn_result_review", exam_id=exam.id))


@ssn_submission_bp.get("/results/scan/<token>/qr")
@ssn_scan_teacher_required
def scan_ssn_paper_qr(token):
    _require_ssn_scan_workspace()
    paper = SsnCandidatePaper.query.filter_by(qr_token=token).first_or_404()
    import qrcode

    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=8, border=2)
    qr.add_data(url_for("ssn_submission.scan_ssn_paper", token=paper.qr_token, _external=True))
    qr.make(fit=True)
    image = qr.make_image(fill_color="#08244f", back_color="white").convert("RGB")
    output = io.BytesIO()
    image.save(output, format="PNG")
    return Response(output.getvalue(), mimetype="image/png", headers={"Cache-Control": "no-store"})


@ssn_exam_bp.get("/<int:exam_id>/template.csv")
@ssn_admin_required
def admin_template(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    school_name = None
    raw_school_id = (request.args.get("school_id") or "").strip()
    if raw_school_id.isdigit():
        membership = SsnExamSchool.query.filter_by(id=int(raw_school_id), exam_id=exam.id).first()
        school_name = membership.school.name if membership else None
    return _csv_template_response(school_name=school_name)


@ssn_exam_bp.get("/<int:exam_id>/template.xlsx")
@ssn_admin_required
def admin_template_xlsx(exam_id):
    exam = SsnJointExam.query.get_or_404(exam_id)
    school_name = None
    raw_school_id = (request.args.get("school_id") or "").strip()
    if raw_school_id.isdigit():
        membership = SsnExamSchool.query.filter_by(
            id=int(raw_school_id),
            exam_id=exam.id,
        ).first()
        school_name = membership.school.name if membership else None
    return _xlsx_template_response(
        organization=exam.organization,
        school_name=school_name,
        exam_title=exam.title,
    )


@ssn_submission_bp.post("/submit/logout")
def submission_logout():
    session.pop("ssn_school_account_id", None)
    return redirect(url_for("ssn_submission.submission_login"))
