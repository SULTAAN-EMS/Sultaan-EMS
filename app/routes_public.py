import base64
import json
import secrets
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from mimetypes import guess_type
from pathlib import Path
import re
from time import perf_counter
from urllib.parse import parse_qs, urlparse
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrlRequest, urlopen

from flask import Blueprint, abort, current_app, flash, g, get_flashed_messages, jsonify, make_response, redirect, render_template, request, send_file, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from . import csrf, db
from .academic_hierarchy import year_subjects, year_subjects_for_class_scope
from .i18n import language_redirect
from .models import AcademicLevel, AcademicYear, AcademicYearSubject, AuditLog, Exam, ExamHall, ExamHallVersion, ExamInvigilator, IdCardIssue, IncidentAction, IncidentCategory, IncidentReport, IncidentReportCategory, ReportVerification, Result, SeatMixerAssignment, SeverityLevel, StaffIdCard, Student, StudentComplaint, StudentComplaintReply, StudentFeedback, StudentFeedbackReply, StudentEnrollment, Subject, Teacher, TeacherResultAssignment
from .services import attendance_uf_record, get_settings, grade_for, result_payload, result_success_overlay_config, scoped_legacy_subjects, top_students_for_class
from .attendance_rules import normalize_attendance_status
from .enrollment_service import (
    enrollment_placement_for_student,
    get_enrollment_for_student_year,
    resolve_student_academic_context,
    student_enrollment_scope_query,
)
from .verification import decode_temporary_card_qr, verification_payload
from .import_wizard import normalize_student_phone
from .student_identity import find_student_by_code
from .student_portal_access import (
    access_code_record,
    access_code_required,
    is_verified,
    mark_verified,
    normalize_access_code,
    verify_code,
)
from .student_staff_access import (
    consume_staff_access,
    current_staff_portal_access,
    end_staff_portal_session,
    staff_access_for_student,
    start_staff_portal_session,
)
from .models import AcademicYearClass, AcademicYearLevel, StudentPortalAccount
from .student_portal_account import (
    current_student_portal_account,
    end_student_account_session,
    select_student_for_account,
    selected_student_for_account,
    start_student_account_session,
    student_account_for_student,
)
from .student_audit import begin_student_audit_request, finish_student_audit_request, record_student_gps
from .seat_mixer_layout import seat_row_placement
from .pdf_rendering import html_report_to_pdf, html_report_to_png
from .report_card_png import render_report_card_png
from .routes_invigilator import current_invigilator, invigilator_login_required
from .student_results_portal import announcement_datetime_payload
from .student_results_visibility import (
    has_open_visibility_override,
    resolve_student_results_visibility,
)
from .cloudinary_service import cloudinary_thumbnail_url
from .ssn_exam_models import SsnCandidateCoreMap, SsnCandidateResult, SsnCoreIntegration, SsnExamCandidate
from .ssn_exam_service import ssn_grade_details

public_bp = Blueprint("public", __name__)


@public_bp.context_processor
def inject_staff_portal_access():
    return {
        "staff_portal_access": current_staff_portal_access(),
        "student_portal_account": current_student_portal_account(),
        "student_portal_account_student": selected_student_for_account(),
    }


def portal_access_is_authorized(student):
    """Allow normal verification, an admin view, or the assigned account."""
    return bool(
        student
        and (
            staff_access_for_student(student)
            or student_account_for_student(student)
            or is_verified(student)
        )
    )


def _resolve_ssn_card_context(issue):
    """Return SSN branding for a core ID card when it belongs to an SSN exam."""
    if not issue or not issue.exam_id or not issue.student_id:
        return None
    integration = SsnCoreIntegration.query.filter_by(core_exam_id=issue.exam_id).first()
    if not integration or not integration.ssn_exam:
        return None
    mapping = SsnCandidateCoreMap.query.filter_by(
        ssn_exam_id=integration.ssn_exam_id,
        core_student_id=issue.student_id,
    ).first()
    if not mapping or not mapping.candidate:
        return None
    candidate = mapping.candidate
    school = candidate.exam_school.school if candidate.exam_school else None
    organization = integration.ssn_exam.organization
    return {
        "exam": integration.ssn_exam,
        "organization": organization,
        "school": school,
        "candidate": candidate,
    }


def _ssn_portal_candidate(code):
    """Resolve the SSN school-facing ID without changing legacy Student lookup."""
    normalized = str(code or "").strip().upper()
    if not normalized:
        return None
    return (
        SsnExamCandidate.query
        .filter(
            db.or_(
                db.func.upper(SsnExamCandidate.school_student_id) == normalized,
                db.func.upper(SsnExamCandidate.candidate_code) == normalized,
            ),
            SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
        )
        .order_by(SsnExamCandidate.id.desc())
        .first()
    )


def _ssn_published_result_statuses():
    return ("locked", "absent_locked", "withheld_locked")


def _ssn_student_portal_top10(candidate):
    peers = (
        SsnExamCandidate.query
        .filter(
            SsnExamCandidate.exam_id == candidate.exam_id,
            SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
            SsnExamCandidate.level_label == candidate.level_label,
            SsnExamCandidate.class_label == candidate.class_label,
        )
        .order_by(SsnExamCandidate.full_name_snapshot.asc(), SsnExamCandidate.id.asc())
        .all()
    )
    if not peers:
        return []
    peer_ids = [item.id for item in peers]
    results = (
        SsnCandidateResult.query
        .filter(
            SsnCandidateResult.exam_id == candidate.exam_id,
            SsnCandidateResult.candidate_id.in_(peer_ids),
            SsnCandidateResult.status.in_(_ssn_published_result_statuses()),
        )
        .all()
    )
    grouped = {}
    for result in results:
        grouped.setdefault(result.candidate_id, []).append(result)
    ranked = []
    for peer in peers:
        rows = grouped.get(peer.id, [])
        if not rows:
            continue
        total = sum((row.points or Decimal("0") for row in rows), Decimal("0"))
        maximum = sum((row.max_score or Decimal("0") for row in rows), Decimal("0"))
        if maximum <= 0:
            continue
        ranked.append({
            "candidate_id": peer.id,
            "name": peer.full_name_snapshot,
            "school": peer.exam_school.school.name if peer.exam_school and peer.exam_school.school else "-",
            "average": float((total / maximum * Decimal("100")).quantize(Decimal("0.01"))),
            "photo": peer.photo_path_snapshot,
        })
    ranked.sort(key=lambda row: (-row["average"], row["name"].casefold()))
    for index, row in enumerate(ranked[:10], start=1):
        row["rank"] = index
    return ranked[:10]


def _ssn_student_portal_context(candidate):
    integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=candidate.exam_id).first()
    core_exam = integration.core_exam if integration else None
    published = (
        SsnCandidateResult.query
        .filter(
            SsnCandidateResult.exam_id == candidate.exam_id,
            SsnCandidateResult.candidate_id == candidate.id,
            SsnCandidateResult.status.in_(_ssn_published_result_statuses()),
        )
        .order_by(SsnCandidateResult.subject_id.asc())
        .all()
    )
    subject_rows = []
    total = Decimal("0")
    maximum = Decimal("0")
    for result in published:
        kind = "absent" if "absent" in result.status else "withheld" if "withheld" in result.status else "present"
        points = result.points if kind == "present" else None
        if points is not None:
            total += points
        maximum += result.max_score or Decimal("0")
        percentage = float((points / result.max_score * Decimal("100")).quantize(Decimal("0.01"))) if points is not None and result.max_score else None
        grade_details = (
            ssn_grade_details(
                candidate.exam_id,
                points,
                result.max_score,
                level_label=candidate.level_label,
            )
            if points is not None
            else {"percentage": None, "grade": None}
        )
        subject_rows.append({
            "name": result.subject.name if result.subject else "Maaddo",
            "points": float(points) if points is not None else None,
            "max_score": float(result.max_score or 0),
            "percentage": grade_details["percentage"] if grade_details["percentage"] is not None else percentage,
            "kind": kind,
            "grade": grade_details["grade"],
        })
    average = float((total / maximum * Decimal("100")).quantize(Decimal("0.01"))) if maximum else None
    core_student = None
    mapping = SsnCandidateCoreMap.query.filter_by(
        ssn_exam_id=candidate.exam_id,
        candidate_id=candidate.id,
    ).first()
    if mapping:
        core_student = mapping.core_student
    return {
        "candidate": candidate,
        "core_student": core_student,
        "exam": candidate.exam,
        "school": candidate.exam_school.school if candidate.exam_school else None,
        "organization": candidate.exam.organization,
        "subject_rows": subject_rows,
        "published": bool(subject_rows),
        "total": float(total),
        "maximum": float(maximum),
        "average": average,
        "overall_grade": (
            ssn_grade_details(
                candidate.exam_id,
                total,
                maximum,
                level_label=candidate.level_label,
            )["grade"]
            if maximum else None
        ),
        "top10": _ssn_student_portal_top10(candidate),
        "core_exam": core_exam,
    }

STUDENT_RESULT_PORTAL_ENDPOINTS = frozenset({
    "public.portal",
    "public.result",
    "public.result_view",
    "public.behavior_reading_view",
    "public.attendance_reading_view",
    "public.print_report",
    "public.download_report",
    "public.api_result",
    "public.feedback_result_summary",
    "public.feedback_mg_details",
    "public.api_top_students",
})

STUDENT_RESULTS_CLOSED_MESSAGE = (
    "Natiijooyinka imtixaanka si ku-meel-gaar ah ayaa loo xidhay. "
    "Fadlan la soco ogeysiiska dugsiga ama la xidhiidh Xafiiska Imtixaannada."
)


def _student_result_portal_is_enabled(student=None, exam=None, settings=None):
    settings = settings or get_settings()
    # An authenticated administrator opening the portal through the controlled
    # staff bridge may inspect the same student even when public visibility is
    # closed. The staff session is student-bound and short-lived.
    if student and staff_access_for_student(student):
        return True
    cache = getattr(g, "_student_result_visibility_cache", None)
    if cache is None:
        cache = {}
        g._student_result_visibility_cache = cache
    # Include the effective global/shift flags in the key.  This keeps the
    # decision correct even when a request context is preserved by a test
    # client or a long-lived integration worker while an admin toggles the
    # portal state.
    cache_key = (
        "decision",
        getattr(student, "id", None),
        getattr(exam, "id", None),
        settings.get("student_results_portal_enabled", "on"),
        settings.get("student_results_portal_enabled_morning", ""),
        settings.get("student_results_portal_enabled_afternoon", ""),
    )
    if cache_key in cache:
        return cache[cache_key]
    enabled = bool(resolve_student_results_visibility(student, exam=exam, settings=settings)["enabled"])
    cache[cache_key] = enabled
    return enabled


def _student_result_visibility_context():
    """Resolve the student/exam needed by the shift-aware portal guard."""
    cached = getattr(g, "_student_result_visibility_context", None)
    if cached is not None:
        return cached

    view_args = request.view_args or {}
    student_code = (
        request.args.get("student_id")
        or request.form.get("student_id")
        or view_args.get("student_code")
        or ""
    ).strip()
    # The audit before-request hook resolves the same student for portal
    # requests. Reuse that object so the visibility guard does not repeat the
    # lookup before the route itself loads the result.
    if getattr(g, "_student_audit_student_resolved", False):
        student = getattr(g, "_student_audit_student", None)
    else:
        student = find_student_by_code(student_code) if student_code else None
    exam_id = (
        request.args.get("exam_id", type=int)
        or request.form.get("exam_id", type=int)
        or view_args.get("exam_id")
    )
    exam = _published_exam_for_student(student, exam_id) if student and exam_id else None
    if student is not None and exam is None:
        exam = _published_exam_for_student(student)
    cached = (student, exam)
    g._student_result_visibility_context = cached
    return cached


def _student_result_portal_endpoint(endpoint):
    return endpoint in STUDENT_RESULT_PORTAL_ENDPOINTS


def _no_store(response):
    response.headers["Cache-Control"] = "private, no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


STUDENT_PHOTO_TOKEN_SALT = "student-photo-protection-v1"
STUDENT_PHOTO_TOKEN_MAX_AGE = 60 * 60


def _student_photo_serializer():
    secret_key = current_app.secret_key
    if not secret_key:
        raise RuntimeError("A secret key is required for protected student photos")
    return URLSafeTimedSerializer(secret_key, salt=STUDENT_PHOTO_TOKEN_SALT)


def _protected_student_photo_url(student, context="portal", access_token=None, variant=None):
    """Create a short-lived, signed same-origin URL for a student photo."""
    if not student or not student.photo_path:
        return ""
    payload = {
        "student_id": int(student.id),
        "context": str(context or "portal"),
    }
    if context == "portal":
        session_nonce = session.get("student_photo_session_nonce")
        if not session_nonce:
            session_nonce = secrets.token_urlsafe(24)
            session["student_photo_session_nonce"] = session_nonce
        payload["session_nonce"] = session_nonce
    if access_token:
        payload["access_token"] = str(access_token)
    if variant:
        payload["variant"] = str(variant)
    signed_token = _student_photo_serializer().dumps(payload)
    return url_for("public.student_photo", token=signed_token)


def _protected_local_photo_path(value):
    """Resolve only files below the application's static uploads directory."""
    normalized = str(value or "").strip().replace("\\", "/")
    static_root = (Path(current_app.root_path) / "static").resolve()
    uploads_root = (static_root / "uploads").resolve()
    if normalized.startswith("/static/"):
        relative = normalized[len("/static/"):]
        candidate = (static_root / relative).resolve()
    elif normalized.startswith("/uploads/"):
        candidate = (static_root / normalized.lstrip("/")).resolve()
    elif normalized.startswith("static/"):
        candidate = (static_root / normalized[len("static/"):]).resolve()
    elif normalized.startswith("uploads/"):
        candidate = (static_root / normalized).resolve()
    else:
        candidate = (uploads_root / normalized.lstrip("/")).resolve()
    if candidate != static_root and static_root not in candidate.parents:
        return None
    return candidate


def _read_protected_photo(source):
    """Read a local upload or approved Cloudinary URL without exposing it."""
    value = str(source or "").strip()
    if not value:
        return None, None

    if value.startswith("data:"):
        header, encoded = value.split(",", 1)
        content_type = header[5:].split(";", 1)[0] or "image/jpeg"
        if ";base64" in header.lower():
            data = base64.b64decode(encoded, validate=True)
        else:
            from urllib.parse import unquote_to_bytes
            data = unquote_to_bytes(encoded)
        return data, content_type

    parsed = urlparse(value)
    if parsed.scheme in {"http", "https"}:
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if hostname not in {"res.cloudinary.com", "cloudinary.com"}:
            return None, None
        try:
            request = UrlRequest(value, headers={"User-Agent": "SULTAAN-EMS protected photo"})
            with urlopen(request, timeout=8) as upstream:
                data = upstream.read(10 * 1024 * 1024 + 1)
                if len(data) > 10 * 1024 * 1024:
                    return None, None
                content_type = upstream.headers.get_content_type() or guess_type(value)[0] or "image/jpeg"
                return data, content_type
        except (HTTPError, URLError, TimeoutError, OSError):
            current_app.logger.warning("Protected student photo could not be fetched", exc_info=True)
            return None, None

    path = _protected_local_photo_path(value)
    if not path or not path.is_file():
        return None, None
    try:
        data = path.read_bytes()
    except OSError:
        return None, None
    return data, guess_type(path.name)[0] or "image/jpeg"


def _protected_student_photo_data_uri(student, variant="portal_thumbnail"):
    """Inline a report photo so server-side PDF rendering makes no nested request.

    The normal browser report intentionally uses a short-lived protected URL.
    A headless PDF renderer, however, can deadlock on that same-origin URL when
    production is running a single synchronous worker.  Inlining the approved
    image keeps the download self-contained without exposing the stored path.
    """
    if not student or not student.photo_path:
        return ""
    source = student.photo_path
    if variant in {"thumbnail", "portal_thumbnail"}:
        source = cloudinary_thumbnail_url(
            student.photo_path,
            width=640 if variant == "portal_thumbnail" else 320,
            height=640 if variant == "portal_thumbnail" else 320,
        )
    data, content_type = _read_protected_photo(source)
    if not data:
        return ""
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{content_type or 'image/jpeg'};base64,{encoded}"


@public_bp.get("/protected/student-photo/<token>")
def student_photo(token):
    """Serve a short-lived student photo without exposing its storage URL."""
    try:
        payload = _student_photo_serializer().loads(token, max_age=STUDENT_PHOTO_TOKEN_MAX_AGE)
        student_id = int(payload.get("student_id"))
    except (BadSignature, SignatureExpired, TypeError, ValueError, RuntimeError):
        abort(404)

    student = db.session.get(Student, student_id)
    if not student or not student.photo_path:
        abort(404)

    context = payload.get("context")
    access_token = payload.get("access_token")
    if context == "id_card":
        issue = IdCardIssue.query.filter_by(token=access_token, student_id=student.id).first()
        if not issue:
            abort(404)
    elif context == "report":
        record = ReportVerification.query.filter_by(token=access_token, student_id=student.id, is_valid=True).first()
        if not record:
            abort(404)
    elif context == "portal":
        expected_nonce = session.get("student_photo_session_nonce")
        if not expected_nonce or not secrets.compare_digest(
            str(payload.get("session_nonce") or ""),
            str(expected_nonce),
        ):
            abort(404)
    elif context not in {"portal", "scan"}:
        abort(404)

    source = student.photo_path
    if payload.get("variant") in {"thumbnail", "portal_thumbnail"}:
        from .cloudinary_service import cloudinary_thumbnail_url
        size = 640 if payload.get("variant") == "portal_thumbnail" else 320
        source = cloudinary_thumbnail_url(
            student.photo_path,
            width=size,
            height=size,
        )
    data, content_type = _read_protected_photo(source)
    if not data:
        abort(404)
    response = make_response(data)
    response.headers["Content-Type"] = content_type
    response.headers["Content-Disposition"] = "inline"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    return _no_store(response)


@public_bp.before_request
def enforce_student_account_scope():
    """Keep a dedicated account bound to its assigned student."""
    if not _student_result_portal_endpoint(request.endpoint):
        return None
    account = current_student_portal_account()
    if not account:
        return None
    requested_student_id = (
        request.args.get("student_id")
        or request.form.get("student_id")
        or (request.view_args or {}).get("student_code")
        or ""
    ).strip()
    if not requested_student_id:
        return None
    student = find_student_by_code(requested_student_id)
    if student and not student_account_for_student(student):
        flash("Marka hore ka dooro ardayga portalka visitor-ka.", "warning")
        return redirect(url_for("public.student_account_select"))
    return None


@public_bp.before_request
def enforce_student_results_portal_visibility():
    begin_student_audit_request()
    if request.endpoint in {"public.result", "public.result_view", "public.api_result"}:
        g._student_result_request_started_at = perf_counter()

    if not _student_result_portal_endpoint(request.endpoint):
        return None

    settings = get_settings()
    # The first /result request is the exam-selection screen. Do not resolve
    # the newest exam here, otherwise a closed latest exam hides the choices
    # for every other published exam before the student can select one.
    if request.endpoint == "public.result":
        requested_exam_id = (
            request.args.get("exam_id", type=int)
            or request.form.get("exam_id", type=int)
        )
        requested_student_id = (
            request.args.get("student_id")
            or request.form.get("student_id")
            or ""
        ).strip()
        # `/result?student_id=...` is still the exam-selection step.  Do not
        # resolve the student's newest published exam here: a rule that closes
        # that one exam must not hide the list of the student's other exams.
        if requested_exam_id is None:
            if not requested_student_id or has_open_visibility_override(settings):
                return None

    # The landing page is safe to show when an explicitly open class/level
    # override exists; the scoped decision is applied after the student ID is
    # submitted. Every result/report endpoint is checked against that exact
    # student scope below.
    if request.endpoint == "public.portal":
        if has_open_visibility_override(settings):
            return None
    else:
        student, exam = _student_result_visibility_context()
        if _student_result_portal_is_enabled(student, exam, settings):
            return None

    if request.path.startswith("/api/"):
        return _no_store(make_response(jsonify(
            ok=False,
            code="student_results_closed",
            message=STUDENT_RESULTS_CLOSED_MESSAGE,
        ), 423))

    return _no_store(make_response(render_template(
        "student_results_closed.html",
        settings=settings,
        message=STUDENT_RESULTS_CLOSED_MESSAGE,
        announcement=announcement_datetime_payload(
            settings.get("student_results_announcement_at_eat")
        ),
    )))


@public_bp.after_request
def prevent_student_result_portal_caching(response):
    finish_student_audit_request(response)
    started_at = getattr(g, "_student_result_request_started_at", None)
    if started_at is not None:
        elapsed_ms = (perf_counter() - started_at) * 1000
        if elapsed_ms >= 2000:
            current_app.logger.warning(
                "slow_student_result_request endpoint=%s elapsed_ms=%.0f status=%s",
                request.endpoint,
                elapsed_ms,
                response.status_code,
            )

    if _student_result_portal_endpoint(request.endpoint) or request.endpoint in {
        "public.qr_landing",
        "public.verify_report",
        "public.verify_id_card",
        "public.scan_landing",
        "public.scan_entry",
        "public.scan_student_entry",
        "public.incident_report_form",
        "public.student_photo",
    }:
        return _no_store(response)
    return response


@public_bp.route("/api/ping", methods=["GET", "HEAD"])
def ping():
    return jsonify(status="ok", timestamp=datetime.utcnow().isoformat()), 200


@public_bp.route("/api/audit/student/location", methods=["POST"])
@csrf.exempt
def student_audit_location():
    """Store an optional browser GPS decision for the verified portal session."""
    student_id = session.get("student_portal_notification_student_id")
    try:
        student = db.session.get(Student, int(student_id)) if student_id else None
    except (TypeError, ValueError):
        student = None
    if not student:
        return jsonify(ok=False, message="Student portal session lama helin."), 401
    payload = request.get_json(silent=True) or {}
    status = str(payload.get("status") or "unavailable").strip().lower()
    record_student_gps(
        student,
        status,
        latitude=payload.get("latitude"),
        longitude=payload.get("longitude"),
        accuracy_m=payload.get("accuracy_m"),
        details="Student Portal browser GPS permission/capture result",
        source="browser",
    )
    response = jsonify(ok=True, status=status)
    return _no_store(response)


@public_bp.route("/favicon.ico", methods=["GET", "HEAD"])
def favicon():
    response = current_app.send_static_file("favicon.ico")
    response.cache_control.max_age = 3600
    return response


def incident_bool_setting(settings_dict, key, default=False):
    return str(settings_dict.get(key, "true" if default else "false")).lower() == "true"


def incident_reference_prefix(settings_dict):
    raw = (settings_dict.get("incident_reference_prefix") or "INC").strip().upper()
    return "".join(ch for ch in raw if ch.isalnum())[:10] or "INC"


def parse_incident_date(value):
    value = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%d %B %Y", "%m/%d/%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError("Invalid incident date")


def parse_incident_time(value):
    value = (value or "").strip()
    for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p"):
        try:
            return datetime.strptime(value, fmt).time()
        except ValueError:
            continue
    raise ValueError("Invalid incident time")


def incident_json_request():
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def incident_form_error(message, errors=None, status=400):
    """Return a concrete error to the enhanced form and retain the legacy form flow."""
    errors = errors or [message]
    if incident_json_request():
        return jsonify(success=False, message=message, errors=errors), status
    for error in errors:
        flash(error, "danger")
    return redirect(request.url)


def is_other_lookup_value(value):
    return (value or "").strip().casefold() == "other"


def submitted_incident_category_ids():
    """Read multi-select categories while accepting legacy single-category forms."""
    raw_values = request.form.getlist("category_ids") or [request.form.get("category_id", "")]
    category_ids = []
    for raw_value in raw_values:
        try:
            category_id = int(raw_value)
        except (TypeError, ValueError):
            continue
        if category_id not in category_ids:
            category_ids.append(category_id)
    return category_ids


def incident_subjects_for_student(student, academic_year_id=None, placement=None):
    """Return only the configured subjects for the identified student's level."""
    if placement is None:
        placement = resolve_student_academic_context(student, academic_year_id) if academic_year_id else None
    if academic_year_id and not placement:
        return []
    enrollment = placement.get("enrollment") if placement else None
    level_id = placement.get("academic_level_id") if placement else student.academic_level_id
    if not level_id:
        return []
    if placement and placement.get("academic_year_level_id"):
        year_items = year_subjects_for_class_scope(
            academic_year_id,
            placement.get("academic_year_level_id"),
            placement.get("academic_year_class_id"),
            subject_kind="exam",
        )
        mapped_ids = [row.legacy_subject_id for row in year_items if row.legacy_subject_id]
        # A year-aware scope with no subject bridge is incomplete setup; do
        # not silently widen it to the global subject table.
        if not mapped_ids:
            return []
        scoped_by_id = {
            subject.id: subject for subject in scoped_legacy_subjects(year_items)
        }
        return [
            scoped_by_id[subject_id]
            for subject_id in mapped_ids
            if subject_id in scoped_by_id
        ]
    return (
        Subject.query
        .filter(Subject.academic_level_id == level_id)
        .order_by(Subject.sort_order, Subject.name)
        .all()
    )


@public_bp.post("/student-portal/access/exit")
@csrf.exempt
def exit_staff_student_portal():
    """End the public-cookie view and return to the already-authenticated admin."""
    marker = end_staff_portal_session()
    if marker:
        db.session.add(AuditLog(
            username=str(marker.get("actor_name") or "admin")[:80],
            ip_address=request.remote_addr,
            action="Student Portal Staff Access Ended",
            details=f"Closed student portal view for {marker.get('student_name', 'student')} ({marker.get('student_code', '-')})",
        ))
        db.session.commit()
    return redirect(url_for("admin.student_portal_access"))


def _student_account_safe_next(value):
    value = (value or "").strip()
    return value if value.startswith("/") and not value.startswith("//") else None


@public_bp.route("/student-account/login", methods=["GET", "POST"])
def student_account_login():
    """Sign in to the dedicated visitor account portal."""
    account = current_student_portal_account()
    if account:
        return redirect(url_for("public.student_account_select"))

    next_url = _student_account_safe_next(request.form.get("next") or request.args.get("next"))
    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password") or ""
        account = StudentPortalAccount.query.filter_by(username=username).first()
        if account and account.is_valid() and account.check_password(password):
            account.failed_attempts = 0
            account.last_login_at = datetime.utcnow()
            start_student_account_session(account)
            db.session.add(AuditLog(
                username=account.username[:80],
                ip_address=request.remote_addr,
                action="Student Portal Account Login",
                details=f"Visitor account opened the student portal selector: {account.username}",
            ))
            db.session.commit()
            return redirect(next_url or url_for("public.student_account_select"))
        if account and account.status == "active":
            account.failed_attempts = int(account.failed_attempts or 0) + 1
            if account.failed_attempts >= 8:
                account.status = "locked"
            db.session.commit()
        flash("Username-ka ama password-ku waa khalad, ama account-ku ma shaqaynayo.", "danger")
    return render_template(
        "student_account_login.html",
        next_url=next_url or "",
    )


@public_bp.route("/student-account/select", methods=["GET", "POST"])
def student_account_select():
    """Let an authenticated visitor choose the student portal to inspect."""
    account = current_student_portal_account()
    if not account:
        return redirect(url_for("public.student_account_login", next=request.full_path.rstrip("?")))

    current_year = AcademicYear.query.filter_by(is_current=True).order_by(AcademicYear.id.desc()).first()
    selected_level_id = request.args.get("level_id", type=int) or request.form.get("level_id", type=int)
    selected_class_id = request.args.get("class_id", type=int) or request.form.get("class_id", type=int)
    search = (request.args.get("q") or request.form.get("q") or "").strip()
    levels = (
        AcademicYearLevel.query.filter_by(academic_year_id=current_year.id, is_active=True)
        .order_by(AcademicYearLevel.sort_order, AcademicYearLevel.name)
        .all()
        if current_year else []
    )
    selected_level = db.session.get(AcademicYearLevel, selected_level_id) if selected_level_id else None
    if selected_level and (not current_year or selected_level.academic_year_id != current_year.id):
        selected_level = None
        selected_level_id = None
    classes_query = (
        AcademicYearClass.query
        .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
        .filter(AcademicYearLevel.academic_year_id == current_year.id, AcademicYearClass.is_active.is_(True))
        if current_year else AcademicYearClass.query.filter(db.false())
    )
    if selected_level:
        classes_query = classes_query.filter(AcademicYearClass.academic_year_level_id == selected_level.id)
    classes = classes_query.order_by(AcademicYearClass.sort_order, AcademicYearClass.name).all()
    selected_class = db.session.get(AcademicYearClass, selected_class_id) if selected_class_id else None
    if selected_class and (
        not current_year
        or not selected_class.academic_year_level
        or selected_class.academic_year_level.academic_year_id != current_year.id
        or (selected_level_id and selected_class.academic_year_level_id != selected_level_id)
    ):
        selected_class = None
        selected_class_id = None

    if current_year:
        query = student_enrollment_scope_query(
            current_year.id,
            academic_year_level_id=selected_level.id if selected_level else None,
            academic_year_class_id=selected_class.id if selected_class else None,
        ).filter(Student.is_active.is_(True))
    else:
        query = Student.query.filter(Student.is_active.is_(True))
    if search:
        term = f"%{search}%"
        query = query.filter(or_(Student.full_name.ilike(term), Student.student_code.ilike(term)))

    if request.method == "POST":
        student_id = request.form.get("student_id", type=int)
        student = query.filter(Student.id == student_id).first() if student_id else None
        if not student:
            flash("Dooro arday ku jira Heerka iyo Fasalka la doortay.", "danger")
        else:
            select_student_for_account(student)
            db.session.add(AuditLog(
                username=account.username[:80],
                ip_address=request.remote_addr,
                action="Student Portal Account Student Selected",
                details=f"Selected {student.full_name} ({student.student_code}) from the visitor portal selector",
            ))
            db.session.commit()
            return redirect(url_for("public.result", student_id=student.student_code))

    students = query.distinct().order_by(Student.full_name.asc(), Student.student_code.asc()).limit(300).all()
    rows = []
    for student in students:
        placement = enrollment_placement_for_student(student, current_year.id) if current_year else None
        placement = placement or {}
        scoped_class = None
        enrollment = placement.get("enrollment")
        if enrollment and enrollment.academic_year_class:
            scoped_class = enrollment.academic_year_class
        elif placement.get("academic_year_class_id"):
            scoped_class = db.session.get(AcademicYearClass, placement["academic_year_class_id"])
        shift_labels = {"morning": "Subax", "afternoon": "Galab"}
        rows.append({
            "student": student,
            "level_name": placement.get("level_name") or student.level or "-",
            "class_name": placement.get("class_name") or "-",
            "mother_name": student.mother_name or "-",
            "shift_name": shift_labels.get((scoped_class.school_shift if scoped_class else "") or "", "-")
                if scoped_class else "-",
        })
    return render_template(
        "student_account_select.html",
        account=account,
        current_year=current_year,
        rows=rows,
        levels=levels,
        classes=classes,
        search=search,
        selected_level_id=selected_level_id,
        selected_class_id=selected_class_id,
    )


@public_bp.post("/student-account/logout")
def student_account_logout():
    account = current_student_portal_account()
    marker = end_student_account_session()
    if account:
        account.last_logout_at = datetime.utcnow()
        db.session.add(AuditLog(
            username=account.username[:80],
            ip_address=request.remote_addr,
            action="Student Portal Account Logout",
            details=f"Visitor account closed the student portal: {account.username}",
        ))
        db.session.commit()
    elif marker:
        db.session.commit()
    return redirect(url_for("public.student_account_login"))


@public_bp.get("/student-portal/access/<string:token>")
def student_staff_portal_bridge(token):
    """Consume the one-time admin handoff and enter the existing student portal."""
    record = consume_staff_access(token)
    if not record or not record.student or not record.student.is_active:
        abort(403, description="Xiriirka gelitaanka maamulka wuu dhacay ama hore ayaa loo isticmaalay.")
    student = start_staff_portal_session(record)
    if not student:
        abort(403)
    actor_name = record.granted_by.full_name if record.granted_by else "Maamulka"
    actor_username = record.granted_by.username if record.granted_by else actor_name
    db.session.add(AuditLog(
        username=str(actor_username)[:80],
        ip_address=request.remote_addr,
        action="Student Portal Staff Access Started",
        details=f"Opened student portal for {student.full_name} ({student.student_code}) as {actor_name}",
    ))
    db.session.commit()
    return redirect(url_for("public.result", student_id=student.student_code))


@public_bp.route("/")
def portal():
    account = current_student_portal_account()
    if account:
        return redirect(url_for("public.student_account_select"))
    return render_template(
        "portal.html",
        settings=get_settings(),
        prefill_student_id=request.args.get("student_id", "").strip(),
    )


@public_bp.route("/language/<lang>")
def set_language(lang):
    return language_redirect(lang)


def _locked_exam_for_student(student, requested_exam_id=None):
    """Resolve the most relevant exam context for a locked student view."""
    query = (
        Exam.query.join(Result, Result.exam_id == Exam.id)
        .filter(Result.student_id == student.id)
    )
    if requested_exam_id:
        selected = query.filter(Exam.id == requested_exam_id).order_by(Exam.id.desc()).first()
        if selected:
            return selected
    selected = query.order_by(Exam.academic_year_id.desc(), Exam.id.desc()).first()
    if selected:
        return selected
    year_id = student.academic_year_id
    if not year_id:
        enrollment = (
            StudentEnrollment.query.filter_by(student_id=student.id)
            .order_by(StudentEnrollment.academic_year_id.desc(), StudentEnrollment.id.desc())
            .first()
        )
        year_id = enrollment.academic_year_id if enrollment else None
    if not year_id:
        return None
    return Exam.query.filter_by(academic_year_id=year_id).order_by(Exam.id.desc()).first()


def _locked_contact_links(settings):
    """Return icon-only contact links for the locked-result screen."""
    def clean_phone(value):
        raw = str(value or "").strip()
        if raw.lower().startswith("tel:"):
            raw = raw[4:]
        return re.sub(r"[^0-9+]", "", raw)

    def phone_link(value):
        value = clean_phone(value)
        return f"tel:{value}" if len(re.sub(r"[^0-9]", "", value)) >= 5 else ""

    def whatsapp_link(value):
        digits = re.sub(r"[^0-9]", "", str(value or ""))
        return f"https://wa.me/{digits}" if len(digits) >= 5 else ""

    def telegram_link(value):
        raw = str(value or "").strip()
        raw = re.sub(r"^https?://t\.me/", "", raw, flags=re.IGNORECASE)
        raw = raw.lstrip("@").split("?", 1)[0].strip("/")
        return f"https://t.me/{raw}" if raw else ""

    return [
        {"key": "whatsapp", "label": "WhatsApp", "class_name": "wa", "href": whatsapp_link(settings.get("whatsapp_url")), "icon": "whatsapp"},
        {"key": "mobile", "label": "Taleefan gacan", "class_name": "mb", "href": phone_link(settings.get("school_phone")), "icon": "mobile"},
        {"key": "landline", "label": "Land-line", "class_name": "ll", "href": phone_link(settings.get("call_url")), "icon": "landline"},
        {"key": "telegram", "label": "Telegram", "class_name": "tg", "href": telegram_link(settings.get("telegram_url")), "icon": "telegram"},
    ]


def locked_result_context(student, settings, requested_exam_id=None):
    """Build only real, optional data consumed by the locked-result design."""
    exam = _locked_exam_for_student(student, requested_exam_id)
    year_id = exam.academic_year_id if exam else student.academic_year_id
    placement = enrollment_placement_for_student(student, year_id) if year_id else None
    level_name = (
        placement.get("level_name") if placement else None
    ) or (student.academic_level.name if student.academic_level else None) or student.level or "-"
    class_name = (
        placement.get("class_name") if placement else None
    ) or (student.academic_class.name if student.academic_class else None) or (student.school_class.name if student.school_class else None) or "-"
    admin_reason = (student.lock_reason or "").strip()
    if admin_reason in {"", "Locked from advanced results.", "Outstanding clearance required."}:
        admin_reason = "Fadlan la xidhiidh xafiiska dugsiga ama maamulka si natiijadaada loo furo."
    guidance = "Fadlan la xidhiidh xafiiska dugsiga ama maamulka si natiijadaada loo furo."
    message_date = student.updated_at or datetime.utcnow()
    weekdays = ("Isniin", "Talaado", "Arbaca", "Khamiis", "Jimce", "Sabti", "Axad")
    admin_message = {
        "text": admin_reason,
        "from": settings.get("school_name") or "Maamulka Dugsiga",
        "date": f"{weekdays[message_date.weekday()]}, {message_date.strftime('%B %d, %Y - %I:%M %p')}",
    }

    return {
        "name": student.full_name or "-",
        "id": student.student_code or "-",
        "level": level_name,
        "klass": class_name,
        "photo": _protected_student_photo_url(student, context="portal", variant="portal_thumbnail"),
        "reason": guidance,
        "adminMessage": admin_message,
        "schoolName": settings.get("school_name") or "SULTAAN EMS",
        "schoolLogo": _public_asset_url(settings.get("logo_path")),
        "contacts": _locked_contact_links(settings),
    }


# =========================
# RESULT SUBMIT (MAIN FIX)
# =========================
@public_bp.route("/result", methods=["GET", "POST"])
def result():
    # Use POST -> Redirect -> GET so refreshing the result page never repeats
    # the lookup form submission.
    if request.method == "POST":
        ssn_candidate = _ssn_portal_candidate(request.form.get("student_id"))
        if ssn_candidate:
            return redirect(url_for(
                "public.ssn_student_result",
                candidate_code=ssn_candidate.school_student_id or ssn_candidate.candidate_code,
            ))
        redirect_values = {
            "student_id": request.form.get("student_id", "").strip(),
            "phone": request.form.get("phone", "").strip(),
        }
        if request.form.get("access_code_form") == "1":
            student_id = redirect_values["student_id"]
            student = find_student_by_code(student_id)
            settings = get_settings()
            record = access_code_record(student) if student else None
            if student and verify_code(record, request.form.get("access_code")):
                mark_verified(student)
                if record:
                    record.last_used_at = datetime.utcnow()
                    record.failed_attempts = 0
                    db.session.commit()
                for field in ("year_id", "exam_id"):
                    value = request.form.get(field, type=int)
                    if value is not None:
                        redirect_values[field] = value
                return redirect(url_for("public.result", **redirect_values))
            if record:
                record.failed_attempts = (record.failed_attempts or 0) + 1
                db.session.commit()
            return render_template(
                "portal.html",
                settings=settings,
                access_code_challenge={
                    "student_id": student_id,
                    "phone": redirect_values["phone"],
                    "year_id": request.form.get("year_id", type=int),
                    "exam_id": request.form.get("exam_id", type=int),
                    "student": student,
                },
                access_code_error="Lambar-sireedku ma'aha mid sax ah ee fadlan isku day mar kale.",
            )
        for field in ("year_id", "exam_id"):
            value = request.form.get(field, type=int)
            if value is not None:
                redirect_values[field] = value
        return redirect(url_for("public.result", **redirect_values))

    student_id = request.args.get("student_id", "").strip()
    settings = get_settings()
    phone = request.args.get("phone", "").strip()
    selected_year_id = request.args.get("year_id", type=int)
    selected_exam_id = request.args.get("exam_id", type=int)

    ssn_candidate = _ssn_portal_candidate(student_id)
    if ssn_candidate:
        return redirect(url_for(
            "public.ssn_student_result",
            candidate_code=ssn_candidate.school_student_id or ssn_candidate.candidate_code,
        ))

    portal_context = getattr(g, "_student_result_visibility_context", None)
    student = (
        portal_context[0]
        if portal_context and portal_context[0] and portal_context[0].student_code == student_id
        else find_student_by_code(student_id)
    )

    if not student:
        session.pop("student_portal_notification_student_id", None)
        return render_template(
            "portal.html",
            settings=get_settings(),
            invalid_student_id=student_id,
        )

    if settings.get("enable_phone_verification") == "on":
        submitted_phone = normalize_student_phone(phone)
        stored_phone = normalize_student_phone(student.phone)
        if not submitted_phone or stored_phone != submitted_phone:
            return render_template(
                "portal.html",
                settings=settings,
                error="Phone number verification failed."
            )

    required_year_id = selected_year_id
    if selected_exam_id:
        requested_exam = (
            portal_context[1]
            if portal_context and portal_context[1] and portal_context[1].id == selected_exam_id
            else db.session.get(Exam, selected_exam_id)
        )
        if requested_exam:
            required_year_id = requested_exam.academic_year_id
    if access_code_required(student, settings, required_year_id) and not portal_access_is_authorized(student):
        session.pop("student_portal_notification_student_id", None)
        return render_template(
            "portal.html",
            settings=settings,
            access_code_challenge={
                "student_id": student.student_code,
                "phone": phone,
                "year_id": selected_year_id,
                "exam_id": selected_exam_id,
                "student": student,
            },
        )

    session["student_portal_notification_student_id"] = str(student.id)
    session.modified = True

    if student.is_result_locked:
        return render_template(
            "locked_result.html",
            settings=get_settings(),
            student=student,
            locked_result=locked_result_context(student, settings, selected_exam_id),
        )

    if selected_exam_id:
        selected_exam = _published_exam_for_student(student, selected_exam_id)
        if selected_exam and selected_year_id and selected_exam.academic_year_id != selected_year_id:
            selected_exam = None
        available_exams = [selected_exam] if selected_exam else []
    else:
        available_exams = (
            Exam.query.join(Result, Result.exam_id == Exam.id)
            .options(joinedload(Exam.academic_year))
            .filter(Result.student_id == student.id, Result.is_published.is_(True))
            .order_by(Exam.academic_year_id.desc(), Exam.id.desc())
            .distinct()
            .all()
        )

    if not available_exams:
        return render_template(
            "portal.html",
            settings=settings,
            unpublished_result=True,
            unpublished_student_id=student.student_code,
        )

    if not selected_exam_id:
        years = []
        seen_years = set()
        for exam_option in available_exams:
            if exam_option.academic_year and exam_option.academic_year_id not in seen_years:
                years.append(exam_option.academic_year)
                seen_years.add(exam_option.academic_year_id)
        return render_template(
            "portal.html",
            settings=settings,
            result_options={
                "student": student,
                "years": years,
                "exams": available_exams,
                "selected_year_id": selected_year_id or (years[0].id if years else None),
                "phone": phone,
            },
            student_photo_url=_protected_student_photo_url(student, context="portal", variant="portal_thumbnail"),
        )

    exam = next(
        (
            item for item in available_exams
            if item.id == selected_exam_id
            and (not selected_year_id or item.academic_year_id == selected_year_id)
        ),
        None,
    )

    payload = result_payload(student, exam=exam, public_only=True) if exam else None

    if not payload or not (payload.get("subjects") or payload.get("behavior_reports")):
        return render_template(
            "portal.html",
            settings=get_settings(),
            unpublished_result=True,
            unpublished_student_id=student.student_code,
        )

    result_scope = public_result_scope(student, exam)

    return render_template(
        "portal.html",
        settings=get_settings(),
        result=payload,
        student_photo_url=_protected_student_photo_url(student, context="portal", variant="portal_thumbnail"),
        result_scope=result_scope,
        result_back_url=url_for("public.portal", student_id=student.student_code),
        generated_at=datetime.now(),
        feedback_access_token=feedback_access_token(student, exam),
        result_success_overlay=result_success_overlay_config(
            exam,
            payload.get("rank"),
            payload.get("average"),
            settings,
            letter_grade=(payload.get("overall_grade") or {}).get("grade") if isinstance(payload.get("overall_grade"), dict) else None,
        ),
    )


@public_bp.route("/ssn/student-result/<path:candidate_code>")
def ssn_student_result(candidate_code):
    """Read-only SSN result portal, keyed by the SSN school-facing ID.

    The SSN portal is intentionally backed by the isolated candidate snapshot.
    A core Student mapping is useful for grade-scale/photo enrichment, but it
    must not block an SSN candidate from reading a published SSN result.
    """
    candidate = _ssn_portal_candidate(candidate_code) or abort(404)
    context = _ssn_student_portal_context(candidate)
    mapping = SsnCandidateCoreMap.query.filter_by(
        ssn_exam_id=candidate.exam_id,
        candidate_id=candidate.id,
    ).first()
    context["student_photo_url"] = (
        _protected_student_photo_url(
            mapping.core_student,
            context="portal",
            variant="portal_thumbnail",
        )
        if mapping and mapping.core_student
        else None
    )
    context["settings"] = get_settings()
    return render_template("ssn_student_result.html", **context)


@public_bp.route("/ssn/student-result/<path:candidate_code>/api")
def ssn_student_result_api(candidate_code):
    candidate = _ssn_portal_candidate(candidate_code) or abort(404)
    context = _ssn_student_portal_context(candidate)
    return jsonify({
        "ok": True,
        "published": context["published"],
        "student": {
            "id": candidate.school_student_id or candidate.candidate_code,
            "name": candidate.full_name_snapshot,
            "mother_name": candidate.mother_name_snapshot,
            "school": context["school"].name if context["school"] else None,
            "level": candidate.level_label,
            "class": candidate.class_label,
        },
        "exam": context["exam"].title,
        "subjects": context["subject_rows"],
        "total": context["total"],
        "max_total": context["maximum"],
        "average": context["average"],
        "grade": context["overall_grade"],
        "top10": context["top10"],
    })


@public_bp.route("/ssn/student-result/<path:candidate_code>/pdf")
def ssn_student_result_pdf(candidate_code):
    candidate = _ssn_portal_candidate(candidate_code) or abort(404)
    context = _ssn_student_portal_context(candidate)
    if not context["published"]:
        return redirect(url_for("public.ssn_student_result", candidate_code=candidate_code))
    mapping = SsnCandidateCoreMap.query.filter_by(
        ssn_exam_id=candidate.exam_id,
        candidate_id=candidate.id,
    ).first()
    context["student_photo_url"] = (
        _protected_student_photo_url(
            mapping.core_student,
            context="portal",
            variant="portal_thumbnail",
        )
        if mapping and mapping.core_student
        else None
    )
    context["settings"] = get_settings()
    context["pdf_mode"] = True
    html = render_template("ssn_student_result.html", **context)
    pdf_bytes = html_report_to_pdf(html, request.url_root)
    filename = _safe_pdf_filename_part(
        f"{candidate.full_name_snapshot} - SSN Natiijooyinka",
        "SSN Natiijooyinka",
    ) + ".pdf"
    return send_file(
        BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=filename,
        max_age=0,
    )


@public_bp.route("/result/view/<student_code>/<int:exam_id>")
def result_view(student_code, exam_id):
    """Open the published Student Result Portal for a specific student/exam."""
    student = find_student_by_code(student_code)
    if not student:
        abort(404)
    settings = get_settings()
    if student.is_result_locked:
        return render_template(
            "locked_result.html",
            settings=settings,
            student=student,
            locked_result=locked_result_context(student, settings, exam_id),
        ), 403

    exam = _published_exam_for_student(student, exam_id) or abort(404)
    if access_code_required(student, settings, exam.academic_year_id) and not portal_access_is_authorized(student):
        return render_template(
            "portal.html",
            settings=settings,
            access_code_challenge={
                "student_id": student.student_code,
                "phone": "",
                "year_id": exam.academic_year_id,
                "exam_id": exam.id,
                "student": student,
            },
        ), 403
    payload = result_payload(student, exam=exam, public_only=True)
    if not payload or not (payload.get("subjects") or payload.get("behavior_reports")):
        abort(404)
    result_scope = public_result_scope(student, exam)
    return render_template(
        "portal.html",
        settings=settings,
        result=payload,
        student_photo_url=_protected_student_photo_url(student, context="portal", variant="portal_thumbnail"),
        result_scope=result_scope,
        result_back_url=url_for("public.portal", student_id=student.student_code),
        generated_at=datetime.now(),
        feedback_access_token=feedback_access_token(student, exam),
        result_success_overlay=result_success_overlay_config(
            exam,
            payload.get("rank"),
            payload.get("average"),
            settings,
            letter_grade=(payload.get("overall_grade") or {}).get("grade")
            if isinstance(payload.get("overall_grade"), dict)
            else None,
        ),
    )


# =========================
# PRINT REPORT
# =========================
def _published_exam_for_student(student, requested_exam_id=None):
    """Resolve a published exam without using the student's mutable legacy year."""
    cache = getattr(g, "_published_exam_cache", None)
    if cache is None:
        cache = {}
        g._published_exam_cache = cache
    cache_key = (student.id, requested_exam_id or None)
    if cache_key in cache:
        return cache[cache_key]

    query = (
        Exam.query.join(Result, Result.exam_id == Exam.id)
        .options(joinedload(Exam.academic_year))
        .filter(Result.student_id == student.id, Result.is_published.is_(True))
    )
    if requested_exam_id:
        selected = query.filter(Exam.id == requested_exam_id).order_by(Exam.id.desc()).first()
        cache[cache_key] = selected
        return selected

    year_ids = [
        year_id
        for year_id, in (
            StudentEnrollment.query
            .filter_by(student_id=student.id)
            .with_entities(StudentEnrollment.academic_year_id)
            .order_by(StudentEnrollment.academic_year_id.desc(), StudentEnrollment.id.desc())
            .all()
        )
        if year_id
    ]
    if student.academic_year_id and student.academic_year_id not in year_ids:
        year_ids.append(student.academic_year_id)
    for year_id in year_ids:
        exam = query.filter(Exam.academic_year_id == year_id).order_by(Exam.id.desc()).first()
        if exam:
            cache[cache_key] = exam
            return exam
    selected = query.order_by(Exam.id.desc()).first()
    cache[cache_key] = selected
    return selected


def public_result_scope(student, exam):
    """Return the student's placement for the selected exam year only."""
    placement = enrollment_placement_for_student(student, exam.academic_year_id) or {}
    return {
        "class_name": placement.get("class_name") or "-",
        "level_name": placement.get("level_name") or "-",
        "academic_year_name": exam.academic_year.name if exam.academic_year else "-",
    }


def _portal_behavior_report_scope(student, exam, config_id, session_id):
    """Resolve one published student's exact Behavior session without widening scope."""
    from .behavior_reporting import get_behavior_report_data

    enrollment = get_enrollment_for_student_year(student.id, exam.academic_year_id)
    if not enrollment or enrollment.status not in {"active", "completed"}:
        abort(404)

    report = next(
        (
            item
            for item in get_behavior_report_data(student, exam)
            if item.get("configuration_id") == config_id
            and item.get("session_id") == session_id
            and item.get("available")
        ),
        None,
    )
    if not report:
        abort(404)
    return enrollment, report


def _render_portal_behavior_report(
    student_code, exam_id, config_id, session_id, report_kind, pdf_download=False
):
    """Render the existing report template for a published student result.

    This deliberately dispatches to the established report views in a nested
    request context. The browser view and the downloadable PDF therefore share
    the exact same template, report assembly, and canonical scoring projection.
    """
    student = find_student_by_code(student_code)
    if not student:
        abort(404)
    if student.is_result_locked:
        abort(403)
    exam = _published_exam_for_student(student, exam_id) or abort(404)
    if access_code_required(student, get_settings(), exam.academic_year_id) and not portal_access_is_authorized(student):
        abort(403)
    enrollment, report = _portal_behavior_report_scope(student, exam, config_id, session_id)

    back_url = url_for("public.result_view", student_code=student.student_code, exam_id=exam.id)
    endpoint = (
        "public.behavior_reading_view"
        if report_kind == "behavior"
        else "public.attendance_reading_view"
    )
    download_url = url_for(
        endpoint,
        student_code=student.student_code,
        exam_id=exam.id,
        config_id=config_id,
        session_id=session_id,
        download=1,
        **(
            {"attendance_date": request.args.get("attendance_date")}
            if report_kind == "attendance" and request.args.get("attendance_date")
            else {}
        ),
    )
    route_args = {
        "year_id": exam.academic_year_id,
        "level_id": report["academic_year_level_id"],
        "class_id": enrollment.academic_year_class_id,
        "config_id": config_id,
        "session_id": session_id,
        "portal_read_only": 1,
        "portal_back_url": back_url,
        "portal_download_url": download_url,
    }
    if report_kind == "attendance":
        requested_date = request.args.get("attendance_date")
        selected_date = date.today()
        if requested_date:
            try:
                selected_date = date.fromisoformat(requested_date)
            except ValueError:
                selected_date = date.today()
        route_args["attendance_date"] = selected_date.isoformat()
        from .models import BehaviorAttendanceRecord

        attendance_records = (
            BehaviorAttendanceRecord.query.filter_by(
                student_enrollment_id=enrollment.id,
                behavior_configuration_id=config_id,
                behavior_session_id=session_id,
                status="active",
            )
            .with_entities(BehaviorAttendanceRecord.attendance_date)
            .order_by(BehaviorAttendanceRecord.attendance_date)
            .all()
        )
        month_keys = sorted(
            {(item.attendance_date.year, item.attendance_date.month) for item in attendance_records}
        )
        route_args["portal_download_filename"] = _attendance_download_filename(
            student,
            exam,
            selected_date,
            month_keys=month_keys,
        )
        target = url_for("behavior.attendance_report", enrollment_id=enrollment.id)
    else:
        target = url_for("behavior.student_report", enrollment_id=enrollment.id)
    if request.args.get("download") == "1":
        route_args["print"] = 1

    # The admin routes already own canonical report assembly. Calling the view
    # directly avoids a second student-facing reporting/calculation path while
    # keeping public access restricted to this published student's own scope.
    with current_app.test_request_context(target, query_string=route_args):
        if report_kind == "attendance":
            from .routes_behavior import attendance_report

            response = attendance_report(enrollment.id)
            if pdf_download:
                response = make_response(response)
                pdf_bytes = _html_report_to_pdf(
                    response.get_data(as_text=True),
                    request.url_root,
                )
                return send_file(
                    BytesIO(pdf_bytes),
                    as_attachment=True,
                    download_name=route_args["portal_download_filename"],
                    mimetype="application/pdf",
                    max_age=0,
                )
            return response
        from .routes_behavior import student_report

        response = make_response(student_report(enrollment.id))
        if pdf_download:
            pdf_bytes = _html_report_to_pdf(
                response.get_data(as_text=True),
                request.url_root,
            )
            return send_file(
                BytesIO(pdf_bytes),
                as_attachment=True,
                download_name=_behavior_download_filename(student, exam),
                mimetype="application/pdf",
                max_age=0,
            )
        return response


@public_bp.route("/behavior/<student_code>/<int:exam_id>/<int:config_id>/<int:session_id>/read")
def behavior_reading_view(student_code, exam_id, config_id, session_id):
    """Student read-only view of the exact Behavior PDF report."""
    return _render_portal_behavior_report(
        student_code,
        exam_id,
        config_id,
        session_id,
        "behavior",
        pdf_download=request.args.get("download") == "1",
    )


@public_bp.route("/behavior/<student_code>/<int:exam_id>/<int:config_id>/<int:session_id>/attendance/read")
def attendance_reading_view(student_code, exam_id, config_id, session_id):
    """Student read-only view of the exact Attendance PDF report."""
    if request.args.get("download") == "1":
        return _render_portal_behavior_report(
            student_code,
            exam_id,
            config_id,
            session_id,
            "attendance",
            pdf_download=True,
        )
    return _render_portal_behavior_report(
        student_code, exam_id, config_id, session_id, "attendance"
    )


@public_bp.route("/print/<student_code>")
def print_report(student_code):
    student_code = student_code.strip()
    settings = get_settings()
    requested_exam_id = request.args.get("exam_id", type=int)

    student = find_student_by_code(student_code)
    if not student:
        abort(404)

    if student.is_result_locked:
        return render_template(
            "locked_result.html",
            settings=settings,
            student=student,
            locked_result=locked_result_context(student, settings, requested_exam_id),
        ), 403

    exam = _published_exam_for_student(student, requested_exam_id) or abort(404)
    if access_code_required(student, settings, exam.academic_year_id) and not portal_access_is_authorized(student):
        return render_template(
            "portal.html",
            settings=settings,
            access_code_challenge={"student_id": student.student_code, "phone": "", "year_id": exam.academic_year_id, "exam_id": exam.id, "student": student},
        ), 403

    payload = result_payload(student, exam=exam, public_only=True)
    payload["verification"] = verification_payload(student, exam)
    payload["generated_at"] = datetime.now()
    result_scope = public_result_scope(student, exam)

    return render_template(
        "print_report.html",
        result=payload,
        student_photo_url=_protected_student_photo_url(student, context="portal"),
        result_scope=result_scope,
        settings=settings,
        feedback_token=feedback_access_token(student, exam),
    )


def _safe_pdf_filename_part(value, fallback):
    invalid = '<>:"/\\|?*'
    cleaned = "".join(" " if ch in invalid or ord(ch) < 32 else ch for ch in str(value or ""))
    cleaned = " ".join(cleaned.split()).strip(" .")
    return cleaned or fallback


def _attendance_download_filename(student, exam, report_date, month_keys=None):
    """Build the stable, mobile-friendly filename for a portal attendance PDF."""
    month_abbreviations = (
        "Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    )
    month_keys = month_keys or [(report_date.year, report_date.month)]
    month_label = "-".join(
        month_abbreviations[month - 1]
        for _year, month in month_keys
    )
    name_parts = (student.full_name or "Student").split()[:2]
    student_name = _safe_pdf_filename_part(" ".join(name_parts), "Student")
    year_name = _safe_pdf_filename_part(
        exam.academic_year.name if exam.academic_year else None,
        "Academic Year",
    )
    return (
        f"{student_name} - Diiwaanka Xaadirka - "
        f"{month_label} - ({year_name}).pdf"
    )


def _behavior_download_filename(student, exam):
    """Build the stable filename used by the portal Behavior PDF."""
    name_parts = (student.full_name or "Student").split()[:2]
    student_name = _safe_pdf_filename_part(" ".join(name_parts), "Student")
    year_name = _safe_pdf_filename_part(
        exam.academic_year.name if exam.academic_year else None,
        "Academic Year",
    )
    return f"{student_name} - Diiwaanka Hab-dhaqanka - ({year_name}).pdf"


def _report_card_filename(student, exam, extension):
    """Build one stable filename for the canonical report-card formats."""
    name_parts = (student.full_name or "Student").split()[:2]
    student_name = _safe_pdf_filename_part(" ".join(name_parts), "Student")
    exam_name = _safe_pdf_filename_part(exam.name, "Exam")
    year_name = _safe_pdf_filename_part(
        exam.academic_year.name if exam.academic_year else None,
        "Academic Year",
    )
    return f"{student_name} - {exam_name} ({year_name}).{extension.lstrip('.')}"


def _html_report_to_pdf(html_text, base_url, fallback_pdf_factory=None):
    """Keep the historical helper name while using the shared renderer."""
    return html_report_to_pdf(
        html_text,
        base_url,
        fallback_pdf_factory=fallback_pdf_factory,
    )


def _report_card_pdf_fallback(payload, student, exam, settings):
    """Build a reliable report-card PDF when the browser renderer is absent.

    Render's Python image does not guarantee a Chromium binary.  The fallback
    uses the same server-calculated payload as the styled report template, so
    it cannot invent marks or bypass published-result rules.
    """
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape

    body_font = "Helvetica"
    body_bold_font = "Helvetica-Bold"
    font_root = Path(current_app.static_folder) / "fonts"
    regular_font_path = font_root / "NotoSansArabic-Regular.ttf"
    bold_font_path = font_root / "NotoSansArabic-Bold.ttf"
    if regular_font_path.is_file() and bold_font_path.is_file():
        try:
            pdfmetrics.registerFont(TTFont("NotoSansArabic", str(regular_font_path)))
            pdfmetrics.registerFont(TTFont("NotoSansArabic-Bold", str(bold_font_path)))
            body_font = "NotoSansArabic"
            body_bold_font = "NotoSansArabic-Bold"
        except Exception:
            current_app.logger.warning("Report fallback Arabic font could not be registered", exc_info=True)

    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
    except ImportError:
        arabic_reshaper = None
        get_display = None

    def shape_rtl(value):
        if not value or not arabic_reshaper or not get_display:
            return value
        value = str(value)
        if not any("\u0600" <= character <= "\u06ff" for character in value):
            return value
        return get_display(arabic_reshaper.reshape(value))

    def text(value, fallback="-"):
        value = shape_rtl(str(value or "").strip())
        return escape(value or fallback)

    def number(value):
        try:
            numeric = Decimal(str(value or 0))
            return f"{numeric:.0f}" if numeric == numeric.to_integral() else f"{numeric:.2f}".rstrip("0").rstrip(".")
        except (TypeError, ValueError, ArithmeticError):
            return "0"

    styles = getSampleStyleSheet()
    school_style = ParagraphStyle(
        "fallback-school",
        parent=styles["Title"],
        fontName=body_bold_font,
        fontSize=16,
        leading=19,
        textColor=colors.HexColor("#102A5C"),
        alignment=TA_CENTER,
        spaceAfter=3,
    )
    title_style = ParagraphStyle(
        "fallback-title",
        parent=styles["Heading2"],
        fontName=body_bold_font,
        fontSize=12,
        leading=15,
        textColor=colors.HexColor("#102A5C"),
        alignment=TA_CENTER,
        spaceAfter=9,
    )
    body_style = ParagraphStyle(
        "fallback-body",
        parent=styles["BodyText"],
        fontName=body_font,
        fontSize=8.5,
        leading=11,
        textColor=colors.HexColor("#1E293B"),
    )
    header_style = ParagraphStyle(
        "fallback-header",
        parent=body_style,
        fontName=body_bold_font,
        textColor=colors.white,
        alignment=TA_CENTER,
    )

    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=14 * mm,
        leftMargin=14 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
        title=f"{student.full_name} - {exam.name}",
        author=str(settings.get("school_name") or "SULTAAN EMS"),
    )
    story = [
        Paragraph(text(settings.get("school_name"), "SULTAAN EMS"), school_style),
        Paragraph(text(f"{exam.name} - {exam.academic_year.name if exam.academic_year else ''}"), title_style),
    ]

    student_info = [
        [Paragraph("Ardayga", body_style), Paragraph(text(student.full_name), body_style), Paragraph("ID", body_style), Paragraph(text(student.student_code), body_style)],
        [Paragraph("Heer / Fasalka", body_style), Paragraph(text(getattr(student.academic_level, "name", None) or getattr(student, "level", None)), body_style), Paragraph("Sanad", body_style), Paragraph(text(exam.academic_year.name if exam.academic_year else None), body_style)],
    ]
    info_table = Table(student_info, colWidths=[27 * mm, 68 * mm, 20 * mm, 60 * mm])
    info_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F7F5EF")),
        ("BOX", (0, 0), (-1, -1), .7, colors.HexColor("#D8CDAE")),
        ("INNERGRID", (0, 0), (-1, -1), .35, colors.HexColor("#E7E2D4")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7), ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.extend([info_table, Spacer(1, 7 * mm)])

    rows = [[
        Paragraph("No.", header_style),
        Paragraph("Maaddo", header_style),
        Paragraph("Full Marks", header_style),
        Paragraph("Dhibco", header_style),
        Paragraph("Darajo", header_style),
        Paragraph("Faallo", header_style),
    ]]
    for index, item in enumerate(payload.get("subjects", []), 1):
        grade = item.get("grade") or {}
        missing = item.get("is_missing")
        uf = item.get("is_uf")
        rows.append([
            str(index),
            Paragraph(text(item.get("subject")), body_style),
            number(item.get("max_score")),
            "MG" if uf else ("--" if missing else number(item.get("score"))),
            "MG" if uf else ("--" if missing else text(grade.get("grade"))),
            Paragraph("--" if missing else text(grade.get("comment")), body_style),
        ])

    for behavior in payload.get("behavior_reports", []):
        sessions = behavior.get("current_sessions") or []
        current = sessions[0] if sessions else {}
        final_score = current.get("final_score")
        rows.append([
            str(len(rows)),
            Paragraph(text(behavior.get("subject_name")), body_style),
            number(current.get("maximum_score")) if current else "-",
            number(final_score) if final_score is not None else "--",
            text((behavior.get("grade") or {}).get("grade")),
            Paragraph(text((behavior.get("grade") or {}).get("description")), body_style),
        ])

    result_table = Table(rows, colWidths=[12 * mm, 64 * mm, 27 * mm, 27 * mm, 24 * mm, 40 * mm], repeatRows=1)
    result_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#102A5C")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), .45, colors.HexColor("#DCE3EC")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, -1), "CENTER"), ("ALIGN", (2, 0), (-1, -1), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.extend([result_table, Spacer(1, 7 * mm)])

    overall = payload.get("overall_grade") or {}
    summary = Table([
        [Paragraph("Wadarta", body_style), Paragraph("Boqolley", body_style), Paragraph("Darajo", body_style), Paragraph("Kaalin", body_style)],
        [
            f"{number(payload.get('total'))}/{number(payload.get('max_total'))}",
            f"{number(payload.get('average'))}%",
            text(overall.get("grade")),
            f"{text(payload.get('rank'))}aad" if payload.get("rank") else "-",
        ],
    ], colWidths=[47.5 * mm] * 4)
    summary.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E4EEF7")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#102A5C")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), .45, colors.HexColor("#C9D7E6")),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, -1), 7), ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.extend([summary, Spacer(1, 7 * mm), Paragraph(text(payload.get("comment")), body_style)])
    document.build(story)
    buffer.seek(0)
    return buffer.getvalue()


@public_bp.route("/download/<student_code>")
def download_report(student_code):
    """Render the canonical report and let the browser download it as PDF."""
    student_code = student_code.strip()
    settings = get_settings()
    requested_exam_id = request.args.get("exam_id", type=int)
    student = find_student_by_code(student_code)
    if not student:
        abort(404)
    if student.is_result_locked:
        return render_template(
            "locked_result.html",
            settings=settings,
            student=student,
            locked_result=locked_result_context(student, settings, requested_exam_id),
        ), 403

    exam = _published_exam_for_student(student, requested_exam_id) or abort(404)
    if access_code_required(student, settings, exam.academic_year_id) and not portal_access_is_authorized(student):
        return render_template(
            "portal.html",
            settings=settings,
            access_code_challenge={"student_id": student.student_code, "phone": "", "year_id": exam.academic_year_id, "exam_id": exam.id, "student": student},
        ), 403
    payload = result_payload(student, exam=exam, public_only=True)
    result_scope = public_result_scope(student, exam)
    payload["verification"] = verification_payload(student, exam)
    payload["generated_at"] = datetime.now()
    filename = _report_card_filename(student, exam, "pdf")
    rendered_report = render_template(
        "print_report.html",
        result=payload,
        student_photo_url=_protected_student_photo_data_uri(student),
        result_scope=result_scope,
        settings=settings,
        feedback_token=feedback_access_token(student, exam),
        download_mode=True,
        server_pdf_mode=True,
        download_filename=filename,
    )
    pdf_data = _html_report_to_pdf(
        rendered_report,
        request.url_root,
        fallback_pdf_factory=lambda: _report_card_pdf_fallback(
            payload,
            student,
            exam,
            settings,
        ),
    )
    return send_file(
        BytesIO(pdf_data),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=filename,
        max_age=0,
    )


@public_bp.route("/image/<student_code>")
def download_report_image(student_code):
    """Render the canonical print sheet and download it as a PNG image."""
    student_code = student_code.strip()
    settings = get_settings()
    requested_exam_id = request.args.get("exam_id", type=int)
    student = find_student_by_code(student_code)
    if not student:
        abort(404)
    if student.is_result_locked:
        return render_template(
            "locked_result.html",
            settings=settings,
            student=student,
            locked_result=locked_result_context(student, settings, requested_exam_id),
        ), 403

    exam = _published_exam_for_student(student, requested_exam_id) or abort(404)
    if access_code_required(student, settings, exam.academic_year_id) and not portal_access_is_authorized(student):
        return render_template(
            "portal.html",
            settings=settings,
            access_code_challenge={
                "student_id": student.student_code,
                "phone": "",
                "year_id": exam.academic_year_id,
                "exam_id": exam.id,
                "student": student,
            },
        ), 403

    payload = result_payload(student, exam=exam, public_only=True)
    result_scope = public_result_scope(student, exam)
    payload["verification"] = verification_payload(student, exam)
    payload["generated_at"] = datetime.now()
    report_context = dict(
        result=payload,
        student_photo_url=_protected_student_photo_data_uri(student),
        result_scope=result_scope,
        settings=settings,
        feedback_token=feedback_access_token(student, exam),
        download_mode=True,
        image_mode=True,
        server_png_mode=True,
        download_filename=_report_card_filename(student, exam, "png"),
    )
    rendered_report = render_template(
        "print_report.html",
        **report_context,
    )
    try:
        png_data = html_report_to_png(
            rendered_report,
            request.url_root,
            fallback_png_factory=lambda: render_report_card_png(
                payload,
                student,
                exam,
                settings,
                result_scope,
                student_photo_url=report_context["student_photo_url"],
            ),
            fallback_pdf_factory=lambda: _report_card_pdf_fallback(
                payload,
                student,
                exam,
                settings,
            ),
        )
    except RuntimeError:
        current_app.logger.exception("Report PNG server renderer unavailable")
        abort(503, description="PNG-ga warbixinta lama abuuri karin hadda.")
    return send_file(
        BytesIO(png_data),
        mimetype="image/png",
        as_attachment=True,
        download_name=report_context["download_filename"],
        max_age=0,
    )


# =========================
# API ENDPOINT
# =========================
@public_bp.route("/api/results/<student_code>")
def api_result(student_code):
    student_code = student_code.strip()

    student = find_student_by_code(student_code)

    if not student:
        return jsonify({"ok": False, "message": "Student ID not found."}), 404

    if student.is_result_locked:
        return jsonify({
            "ok": False,
            "locked": True,
            "message": "Result temporarily withheld.",
            "reason": student.lock_reason
        }), 423

    exam = _published_exam_for_student(student)

    if not exam:
        return jsonify({"ok": False, "message": "No published result."}), 404

    settings = get_settings()
    if access_code_required(student, settings, exam.academic_year_id) and not portal_access_is_authorized(student):
        return jsonify({"ok": False, "message": "Student access verification is required."}), 403

    payload = result_payload(student, exam=exam, public_only=True)
    from .behavior_reporting import serialize_behavior_reports

    result_scope = public_result_scope(student, exam)
    return jsonify({
        "ok": True,
        "student": {
            "id": student.student_code,
            "name": student.full_name,
            "mother_name": student.mother_name,
            "class": result_scope["class_name"],
            "academic_year": result_scope["academic_year_name"],
        },
        "exam": payload["exam"].name if payload.get("exam") else None,
        "subjects": payload["subjects"],
        "behavior_reports": serialize_behavior_reports(payload.get("behavior_reports", [])),
        "total": payload["total"],
        "average": payload["average"],
        "status": payload["status"],
        "grade": payload["overall_grade"],
    })


def _public_asset_url(path):
    """Build a browser-safe asset URL without exposing storage details."""
    if not path:
        return ""
    value = str(path)
    if value.startswith(("http://", "https://", "data:", "/static/")):
        return value
    return url_for("static", filename=value if value.startswith("uploads/") else f"uploads/{value}")


def _top10_teacher_wall_photos(exam, placement, settings):
    if str(settings.get("top10_tunnel_teacher_walls_enabled", "on") or "on").strip().lower() != "on":
        return []
    show_teacher_names = str(settings.get("top10_tunnel_teacher_names_enabled", "on") or "on").strip().lower() == "on"
    class_id = placement.get("academic_class_id") if placement else None
    if not class_id:
        return []
    try:
        excluded_ids = {
            int(value)
            for value in json.loads(settings.get("top10_tunnel_teacher_excluded_ids", "[]") or "[]")
        }
    except (TypeError, ValueError, json.JSONDecodeError):
        excluded_ids = set()

    assigned_teachers = (
        Teacher.query.join(TeacherResultAssignment, TeacherResultAssignment.teacher_id == Teacher.id)
        .filter(
            TeacherResultAssignment.academic_year_id == exam.academic_year_id,
            TeacherResultAssignment.exam_id == exam.id,
            TeacherResultAssignment.class_id == class_id,
            TeacherResultAssignment.is_active.is_(True),
            TeacherResultAssignment.deleted_at.is_(None),
            Teacher.is_active.is_(True),
            Teacher.employment_status == "Active",
            Teacher.photo_path.isnot(None),
            Teacher.photo_path != "",
        )
        .distinct()
        .order_by(Teacher.full_name, Teacher.id)
        .limit(24)
        .all()
    )
    teacher_photos = []
    seen_teacher_ids = set()
    for teacher in assigned_teachers:
        if teacher.id in seen_teacher_ids or teacher.id in excluded_ids:
            continue
        seen_teacher_ids.add(teacher.id)
        photo_url = _public_asset_url(teacher.photo_path)
        if photo_url:
            teacher_photos.append({"photo": photo_url, "name": teacher.full_name if show_teacher_names else ""})
    return teacher_photos


def _feedback_serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="sultaan-feedback-result-view")


def feedback_access_token(student, exam):
    """Grant the already-authorised public result viewer short-lived feedback access."""
    return _feedback_serializer().dumps({"student_id": student.id, "exam_id": exam.id})


def _feedback_context_from_request():
    token = (request.args.get("token") or (request.get_json(silent=True) or {}).get("token") or "").strip()
    if not token:
        return None, None, (jsonify(ok=False, message="Falcelinta lama xaqiijin karo."), 403)
    try:
        payload = _feedback_serializer().loads(token, max_age=60 * 60 * 4)
        student_id = int(payload.get("student_id"))
        exam_id = int(payload.get("exam_id"))
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None, None, (jsonify(ok=False, message="Xiriirka Falcelinta wuu dhacay. Fadlan dib u fur natiijada."), 403)

    student = db.session.get(Student, student_id)
    exam = db.session.get(Exam, exam_id)
    has_published_result = bool(
        student and exam and Result.query.filter_by(student_id=student_id, exam_id=exam_id, is_published=True).first()
    )
    # Admin-generated class sheets can include an MG attendance record even
    # when that student has no published Result row yet. The signed token is
    # still required; only an authenticated admin may inspect that context.
    if not has_published_result and not current_user.is_authenticated:
        return None, None, (jsonify(ok=False, message="Natiijadan looma heli karo Falcelin."), 404)
    if student and staff_access_for_student(student) and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        return None, None, (jsonify(ok=False, message="Aragtida maamulka waa akhris-keliya."), 403)
    if student and exam and access_code_required(student, get_settings(), exam.academic_year_id) and not portal_access_is_authorized(student):
        return None, None, (jsonify(ok=False, message="Marka hore xaqiiji lambarka sireed ee ardayga."), 403)
    return student, exam, None


def _validate_student_signature(value):
    signature = str(value or "").strip()
    if signature and not signature.startswith("data:image/png;base64,"):
        return None, "Saxeexa lama aqoonsan."
    if len(signature) > 2_500_000:
        return None, "Saxeexu aad buu u weyn yahay."
    return signature, None


@public_bp.route("/api/falcelin/signature", methods=["GET"])
def get_feedback_signature():
    student, _exam, error = _feedback_context_from_request()
    if error:
        return error
    return jsonify(ok=True, signature=student.saved_signature_data or "")


@public_bp.route("/api/falcelin/signature", methods=["POST", "DELETE"])
@csrf.exempt
def save_feedback_signature():
    student, _exam, error = _feedback_context_from_request()
    if error:
        return error
    if request.method == "DELETE":
        student.saved_signature_data = None
        db.session.commit()
        return jsonify(ok=True, signature="")

    payload = request.get_json(silent=True) or {}
    signature, validation_error = _validate_student_signature(payload.get("signature"))
    if validation_error or not signature:
        return jsonify(ok=False, message=validation_error or "Fadlan marka hore ku saxiix."), 400
    student.saved_signature_data = signature
    db.session.commit()
    return jsonify(ok=True, signature=signature)


def _feedback_ref(prefix, model):
    year = datetime.utcnow().year
    for _ in range(12):
        ref = f"{prefix}-{year}-{secrets.token_hex(3).upper()}"
        if not model.query.filter_by(ref_number=ref).first():
            return ref
    return f"{prefix}-{year}-{secrets.token_hex(6).upper()}"


def _feedback_date(value):
    return value.strftime("%d %b %Y") if value else ""


def _feedback_iso(value):
    return f"{value.isoformat()}Z" if value else ""


def _feedback_clock(value):
    return value.strftime("%I:%M %p").lstrip("0") if value else ""


def _feedback_reply_payload(reply):
    if not reply:
        return None
    settings = get_settings()
    logo_path = settings.get("logo_path") or ""
    if logo_path and not str(logo_path).startswith(("http://", "https://", "data:")):
        logo_path = url_for("static", filename=str(logo_path).replace("\\", "/"))
    return {
        "office": reply.office_name or "Xafiiska Waxbarashada",
        "date": _feedback_date(reply.created_at),
        "created_at": _feedback_iso(reply.created_at),
        "time": _feedback_clock(reply.created_at),
        "message": reply.message,
        "logo": logo_path,
    }


def _feedback_item(entry):
    is_complaint = isinstance(entry, StudentComplaint)
    latest_reply = entry.replies[-1] if entry.replies else None
    if is_complaint:
        subject = entry.subject_name or None
        excerpt = (entry.details or "").strip()
        status = "answered" if latest_reply else "pending"
        item_type = "cabasho"
    else:
        subject = None
        reaction = (entry.reaction or "").replace("_", " ").title()
        excerpt = f"{entry.rating} star · {reaction}"
        if entry.comment:
            excerpt += f' — "{entry.comment.strip()}"'
        status = "answered" if latest_reply else "received"
        item_type = "falcelin"
    return {
        "ref": entry.ref_number,
        "type": item_type,
        "date": _feedback_date(entry.created_at),
        "created_at": _feedback_iso(entry.created_at),
        "subject": subject,
        "excerpt": excerpt[:260],
        "details": (entry.details if is_complaint else entry.comment) or "",
        "status": status,
        "delivery_status": "read" if entry.read_at else "delivered" if entry.delivered_at else "sent",
        "reply": _feedback_reply_payload(latest_reply),
    }


def _feedback_subject_names(student, exam):
    """Return only subjects valid for this student's published exam scope."""
    placement = resolve_student_academic_context(student, exam.academic_year_id)
    if not placement:
        return []
    mapped_ids = []
    year_items = []
    if placement.get("academic_year_level_id"):
        year_items = year_subjects_for_class_scope(
            exam.academic_year_id,
            placement.get("academic_year_level_id"),
            placement.get("academic_year_class_id"),
            subject_kind="exam",
        )
        mapped_ids = [row.legacy_subject_id for row in year_items if row.legacy_subject_id]
        behavior_items = AcademicYearSubject.query.filter_by(
                academic_year_id=exam.academic_year_id,
                academic_year_level_id=placement.get("academic_year_level_id"),
                subject_kind="behavior",
                is_active=True,
            ).order_by(
                AcademicYearSubject.sort_order,
                AcademicYearSubject.name,
                AcademicYearSubject.id,
            ).all()
    else:
        behavior_items = []
    level_id = placement.get("academic_level_id")
    if not level_id:
        return []
    subject_query = (
        Subject.query.join(Result, Result.subject_id == Subject.id)
        .filter(
            Result.student_id == student.id,
            Result.exam_id == exam.id,
            Result.is_published.is_(True),
            Subject.is_active.is_(True),
        )
    )
    if placement.get("academic_year_level_id"):
        if mapped_ids:
            subject_query = subject_query.filter(Subject.id.in_(mapped_ids))
        else:
            subject_query = subject_query.filter(db.false())
    elif level_id:
        subject_query = subject_query.filter(Subject.academic_level_id == level_id)
    else:
        return []
    subjects = subject_query.order_by(Subject.sort_order, Subject.name).distinct().all()
    if year_items and mapped_ids:
        scoped_by_id = {
            subject.id: subject for subject in scoped_legacy_subjects(year_items)
        }
        subjects = [scoped_by_id[subject.id] for subject in subjects if subject.id in scoped_by_id]

    subject_entries = [
        (getattr(subject, "sort_order", 0) or 0, subject.name)
        for subject in subjects
        if subject.name
    ]
    subject_entries.extend(
        (item.sort_order or 0, item.name)
        for item in behavior_items
        if item.name
    )
    subject_entries.sort(key=lambda entry: (entry[0], entry[1].casefold()))
    names = []
    seen_names = set()
    for _sort_order, name in subject_entries:
        normalized_name = name.strip()
        name_key = normalized_name.casefold()
        if normalized_name and name_key not in seen_names:
            names.append(normalized_name)
            seen_names.add(name_key)
    return names


@public_bp.route("/api/falcelin/subjects")
def feedback_subjects():
    student, exam, error = _feedback_context_from_request()
    if error:
        return error
    return jsonify(ok=True, subjects=_feedback_subject_names(student, exam))


@public_bp.route("/api/falcelin/result-summary")
def feedback_result_summary():
    student, exam, error = _feedback_context_from_request()
    if error:
        return error
    payload = result_payload(student, exam=exam, public_only=True)
    rows = []
    for item in payload.get("subjects", []):
        grade = item.get("grade") or {}
        rows.append({
            "subject": item.get("subject") or "",
            "score": item.get("score"),
            "max_score": item.get("max_score"),
            "grade": grade.get("grade") if isinstance(grade, dict) else str(grade or ""),
            "is_uf": bool(item.get("is_uf")),
        })
    for behavior in payload.get("behavior_reports", []):
        grade = behavior.get("grade") or {}
        score = behavior.get("session_score")
        maximum = behavior.get("session_maximum")
        rows.append({
            "subject": behavior.get("subject_name") or "HAB-DHAQAN",
            "score": float(score) if score is not None else None,
            "max_score": float(maximum) if maximum is not None else None,
            "grade": grade.get("grade") if isinstance(grade, dict) else str(grade or ""),
            "is_uf": False,
        })
    overall = payload.get("overall_grade") or {}
    return jsonify(ok=True, subjects=rows, total=payload.get("total"), max_total=payload.get("max_total"), average=payload.get("average"), grade=overall.get("grade") if isinstance(overall, dict) else str(overall or ""))


@public_bp.route("/api/falcelin/mg-details")
def feedback_mg_details():
    """Return the real attendance context behind one Ma Gelin subject."""
    student, exam, error = _feedback_context_from_request()
    if error:
        return error

    placement = resolve_student_academic_context(student, exam.academic_year_id)
    if not placement:
        return jsonify(ok=False, message="Ardaygani kuma jiro sanadkan natiijada."), 404
    enrollment = placement.get("enrollment")
    student_level_id = placement.get("academic_level_id")
    subject_id = request.args.get("subject_id", type=int)
    year_items = []
    scoped_subject_by_id = {}
    if placement.get("academic_year_level_id"):
        year_items = year_subjects_for_class_scope(
            exam.academic_year_id,
            placement.get("academic_year_level_id"),
            placement.get("academic_year_class_id"),
            subject_kind="exam",
        )
        scoped_subject_by_id = {
            item.id: item for item in scoped_legacy_subjects(year_items)
        }
    subject = db.session.get(Subject, subject_id) if subject_id else None
    mapped_subject_ids = {
        row.legacy_subject_id for row in year_items
        if row.legacy_subject_id
    } if placement.get("academic_year_level_id") else set()
    if not subject and request.args.get("subject") and student_level_id:
        requested_subject_name = request.args.get("subject").strip().casefold()
        subject = next(
            (
                item for item in scoped_subject_by_id.values()
                if (item.name or "").strip().casefold() == requested_subject_name
            ),
            None,
        )
        if subject is None:
            subject = (
                Subject.query
                .filter(
                    Subject.academic_level_id == student_level_id,
                    Subject.name == request.args.get("subject").strip(),
                )
                .order_by(Subject.id.asc())
                .first()
            )
    # Keep legacy setup rows usable when their old nullable flag is NULL.
    if not subject or subject.is_active is False:
        return jsonify(ok=False, message="Macluumaadka maaddadan lama heli karo."), 404

    if mapped_subject_ids and subject.id not in mapped_subject_ids:
        return jsonify(ok=False, message="Maaddadani kuma jirto sanadkan iyo heerka ardeygan."), 404
    if placement.get("academic_year_level_id") and not mapped_subject_ids:
        return jsonify(ok=False, message="Maaddooyinka sanadkan lama dejin."), 404
    if not mapped_subject_ids and (not student_level_id or subject.academic_level_id != student_level_id):
        return jsonify(ok=False, message="Maaddadani kuma jirto heerka ardeygan."), 404

    if scoped_subject_by_id:
        subject = scoped_subject_by_id.get(subject.id, subject)

    record = attendance_uf_record(exam, student.id, subject.id)
    if not record:
        return jsonify(ok=False, message="Attendance record-ka Ma Gelin lama helin."), 404

    status_labels = {
        "absent": "Maqnaansho / Ma aaddan soo xaadirin",
        "sick": "Xanuun / Cudur daar",
        "emergency": "Xaalad degdeg ah",
        "excused": "Fasax la oggolaaday",
    }
    status_key = normalize_attendance_status(record.status)
    session = record.exam_session
    exam_date = session.session_date if session else record.attendance_date
    hall = record.exam_hall.name if record.exam_hall else None
    if not hall and record.school_class:
        hall = record.school_class.name
    somali_weekdays = ("Isniin", "Talaada", "Arabaca", "Khamiis", "Jumca", "Sabti", "Axad")
    somali_months = (
        "Janaayo", "Febraayo", "Maarso", "Abriil", "May", "Juun",
        "Luulyo", "Agoosto", "Sebtembar", "Oktoobar", "Nofeember", "Diseembar",
    )
    exam_date_text = (
        f"{somali_weekdays[exam_date.weekday()]}, {somali_months[exam_date.month - 1]} {exam_date.day}, {exam_date.year}."
        if exam_date else "Taariikh aan la cayimin"
    )
    return jsonify(
        ok=True,
        subject_name=subject.name,
        session=session.sitting_label if session else "Fadhi aan la cayimin",
        exam_date=exam_date_text,
        exam_room=hall or "Fasal-imtixaan aan la cayimin",
        absence_reason=(record.note or "").strip() or status_labels.get(status_key, status_key.title()),
        registered_by=(record.marked_by.full_name if record.marked_by else "Attendance"),
        recorded_time=record.recorded_at.strftime("%H:%M") if record.recorded_at else "",
    )


@public_bp.route("/api/falcelin", methods=["POST"])
@csrf.exempt
def submit_feedback():
    student, exam, error = _feedback_context_from_request()
    if error:
        return error
    payload = request.get_json(silent=True) or {}
    try:
        rating = int(payload.get("rating"))
    except (TypeError, ValueError):
        rating = 0
    reaction = str(payload.get("reaction") or "").strip().lower()
    comment = str(payload.get("comment") or "").strip()
    if rating not in {1, 2, 3, 4, 5} or reaction not in {"like", "love", "care", "wow"} or not comment:
        return jsonify(ok=False, message="Fadlan buuxi xiddigaha, falcelinta, iyo faallada."), 400
    if len(comment) > 2000:
        return jsonify(ok=False, message="Faalladu aad bay u dheertahay."), 400
    entry = StudentFeedback(
        student_id=student.id,
        exam_id=exam.id,
        ref_number=_feedback_ref("FLC", StudentFeedback),
        rating=rating,
        reaction=reaction,
        comment=comment,
    )
    db.session.add(entry)
    db.session.commit()
    g._student_audit_submission = {
        "submission_type": "falcelin",
        "submission_ref": entry.ref_number,
    }
    return jsonify(ok=True, ref=entry.ref_number, date=_feedback_date(entry.created_at))


@public_bp.route("/api/cabasho", methods=["POST"])
@csrf.exempt
def submit_complaint():
    student, exam, error = _feedback_context_from_request()
    if error:
        return error
    payload = request.get_json(silent=True) or {}
    complaint_type = str(payload.get("type") or "").strip().lower()
    subject_name = str(payload.get("subject") or "").strip()
    details = str(payload.get("details") or "").strip()
    signature = str(payload.get("signature") or "").strip() or (student.saved_signature_data or "")
    valid_types = {"maaddo", "wadar", "celcelis", "system", "kale"}
    if complaint_type not in valid_types or not details:
        return jsonify(ok=False, message="Fadlan buuxi dhammaan xogta cabashada."), 400
    signature, signature_error = _validate_student_signature(signature)
    if signature_error:
        return jsonify(ok=False, message=signature_error), 400
    if complaint_type == "maaddo" and not subject_name:
        return jsonify(ok=False, message="Fadlan dooro maaddada cabashada."), 400
    if complaint_type == "maaddo":
        allowed_subjects = _feedback_subject_names(student, exam)
        canonical_subject = next(
            (name for name in allowed_subjects if name.casefold() == subject_name.casefold()),
            None,
        )
        if not canonical_subject:
            return jsonify(ok=False, message="Maaddadani kama jirto natiijadaada imtixaankan."), 400
        subject_name = canonical_subject
    if len(details) > 5000 or len(signature) > 2_500_000:
        return jsonify(ok=False, message="Cabashada ama saxeexu aad bay u weyn yihiin."), 400
    entry = StudentComplaint(
        student_id=student.id,
        exam_id=exam.id,
        ref_number=_feedback_ref("CAB", StudentComplaint),
        complaint_type=complaint_type,
        subject_name=subject_name if complaint_type == "maaddo" else None,
        details=details,
        signature_data=signature,
        status="pending",
    )
    db.session.add(entry)
    db.session.commit()
    g._student_audit_submission = {
        "submission_type": "cabasho",
        "submission_ref": entry.ref_number,
    }
    return jsonify(ok=True, ref=entry.ref_number, date=_feedback_date(entry.created_at))


@public_bp.route("/api/falcelin/replies")
def feedback_replies():
    student, exam, error = _feedback_context_from_request()
    if error:
        return error
    feedback_entries = StudentFeedback.query.filter_by(student_id=student.id, exam_id=exam.id).all()
    complaints = StudentComplaint.query.filter_by(student_id=student.id, exam_id=exam.id).all()
    entries = sorted([*feedback_entries, *complaints], key=lambda entry: entry.created_at, reverse=True)
    unread = sum(1 for entry in entries if entry.replies and not entry.read_by_student)
    return jsonify(ok=True, items=[_feedback_item(entry) for entry in entries], unread_count=unread)


@public_bp.route("/api/falcelin/replies/read", methods=["PATCH"])
@csrf.exempt
def mark_feedback_replies_read():
    student, exam, error = _feedback_context_from_request()
    if error:
        return error
    for entry in StudentFeedback.query.filter_by(student_id=student.id, exam_id=exam.id).all():
        if entry.replies:
            entry.read_by_student = True
    for entry in StudentComplaint.query.filter_by(student_id=student.id, exam_id=exam.id).all():
        if entry.replies:
            entry.read_by_student = True
    db.session.commit()
    return jsonify(ok=True)


@public_bp.route("/api/top-students/<student_code>")
def api_top_students(student_code):
    """Return the published Top 10 for the viewer's class and chosen exam."""
    normalized_code = student_code.strip()
    student = find_student_by_code(normalized_code)
    exam_id = request.args.get("exam_id", type=int)
    if not student or not exam_id:
        return jsonify(ok=False, message="Student and examination are required."), 404
    if student.is_result_locked:
        return jsonify(ok=False, message="Result temporarily withheld."), 423

    exam = (
        Exam.query.join(Result, Result.exam_id == Exam.id)
        .filter(Exam.id == exam_id, Result.student_id == student.id, Result.is_published.is_(True))
        .first()
    )
    if not exam:
        return jsonify(ok=False, message="Published examination not found."), 404

    settings = get_settings()
    if access_code_required(student, settings, exam.academic_year_id) and not portal_access_is_authorized(student):
        return jsonify(ok=False, message="Student access verification is required."), 403

    placement = resolve_student_academic_context(student, exam.academic_year_id)
    if not placement:
        return jsonify(ok=False, message="Ardaygani kuma jiro sanadkan natiijada."), 404

    students = top_students_for_class(student, exam)
    top_student_codes = {
        entry.get("student_id")
        for entry in students
        if entry.get("photo_path") and entry.get("student_id")
    }
    top_students_by_code = {
        item.student_code: item
        for item in Student.query.filter(Student.student_code.in_(top_student_codes)).all()
    } if top_student_codes else {}
    for entry in students:
        photo_path = entry.pop("photo_path", "")
        top_student = top_students_by_code.get(entry.get("student_id")) if photo_path else None
        entry["photo"] = (
            _protected_student_photo_url(top_student, context="portal", variant="portal_thumbnail")
            if top_student
            else _public_asset_url(settings.get("result_dashboard_default_avatar"))
        )
    teacher_photos = _top10_teacher_wall_photos(exam, placement, settings)
    class_name = students[0]["class_name"] if students else (
        placement.get("class_name") or placement.get("level_name") or "Class"
    )
    return jsonify(
        ok=True,
        class_name=class_name,
        academic_year=exam.academic_year.name if exam.academic_year else "",
        exam_type=exam.name,
        students=students,
        teachers=teacher_photos,
        teacher_names_enabled=str(settings.get("top10_tunnel_teacher_names_enabled", "on") or "on").strip().lower() == "on",
    )


@public_bp.route("/verify/<token>")
def verify_report(token):
    settings = get_settings()
    if settings.get("verify_page_enabled") != "on":
        return render_template("verify.html", settings=settings, verified=False, disabled=True), 403
    record = ReportVerification.query.filter_by(token=token, is_valid=True).first()
    if not record:
        return render_template("verify.html", settings=settings, verified=False), 404
    payload = result_payload(record.student, exam=record.exam, public_only=True)
    return render_template(
        "verify.html",
        settings=settings,
        verified=True,
        result=payload,
        verification=record,
        student_photo_url=_protected_student_photo_url(record.student, context="report", access_token=token),
    )


@public_bp.route("/temporary-card/verify/<token>")
def verify_temporary_card(token):
    """Show the public verification page for a signed temporary-card QR."""
    payload = decode_temporary_card_qr(token)
    settings = get_settings()
    if not payload:
        return render_template(
            "temporary_card_verify.html",
            settings=settings,
            verified=False,
            school_display_name=settings.get("school_name_so") or settings.get("school_name") or "TAYSIIR INTERNATIONAL SCHOOL",
        ), 404

    student = db.session.get(Student, payload.get("student_id"))
    academic_year = db.session.get(AcademicYear, payload.get("academic_year_id"))
    if not student or not academic_year:
        return render_template(
            "temporary_card_verify.html",
            settings=settings,
            verified=False,
            school_display_name=settings.get("school_name_so") or settings.get("school_name") or "TAYSIIR INTERNATIONAL SCHOOL",
        ), 404

    valid_until = str(payload.get("valid_until") or "")
    expired = False
    try:
        expired = date.today() > date.fromisoformat(valid_until)
    except ValueError:
        expired = True

    placement = resolve_student_academic_context(student, academic_year.id) or {}
    exam = db.session.get(Exam, payload.get("exam_id")) if payload.get("exam_id") else None
    logo_path = settings.get("logo_path") or settings.get("admin_logo_path")
    return render_template(
        "temporary_card_verify.html",
        settings=settings,
        verified=True,
        expired=expired,
        student=student,
        academic_year=academic_year,
        exam=exam,
        placement=placement,
        issue_date=payload.get("issue_date"),
        valid_until=valid_until,
        temporary_number=payload.get("temporary_number"),
        school_display_name=settings.get("school_name_so") or settings.get("school_name") or "TAYSIIR INTERNATIONAL SCHOOL",
        logo_path=logo_path,
        student_photo_url=_protected_student_photo_url(student, context="scan"),
    )


@public_bp.route("/verify-id/<token>")
def verify_id_card(token):
    import logging
    logger = logging.getLogger(__name__)
    
    settings = get_settings()
    issue = IdCardIssue.query.filter_by(token=token).first()
    if not issue:
        return render_template(
            "verify_id.html",
            settings=settings,
            verified=False,
            scan_return_url=(
                url_for("public.scan_student_entry", new=1)
                if request.args.get("from_scan") == "student"
                else url_for("public.scan_entry")
                if request.args.get("from_scan") == "1"
                else None
            ),
        ), 404
    # Printed QR codes from older cards point here directly. Route those scans
    # through the action chooser while keeping its verification action direct.
    if request.args.get("action") != "verify":
        exam_id = issue.exam_id or request.args.get("exam_id", type=int)
        landing_args = {"token": token}
        if exam_id:
            landing_args["exam_id"] = exam_id
        return redirect(url_for("public.qr_landing", **landing_args))

    from .routes_id_cards import effective_issue_status, ensure_issue_dates, format_issue_validity
    if ensure_issue_dates(issue, settings=settings):
        db.session.commit()
    status = effective_issue_status(issue)
    ssn_context = _resolve_ssn_card_context(issue)
    placement = resolve_student_academic_context(issue.student, issue.academic_year_id) or {}
    if not placement and issue.student.academic_year_id == issue.academic_year_id:
        placement = {
            "source": "legacy",
            "academic_year_id": issue.academic_year_id,
            "class_name": issue.student.academic_class.name if issue.student.academic_class else issue.student.school_class.name if issue.student.school_class else None,
            "level_name": issue.student.academic_level.name if issue.student.academic_level else issue.student.level,
            "section_name": issue.student.academic_section.name if issue.student.academic_section else issue.student.section,
        }
    status_details = {
        "Active": {
            "label": "Firfircoon",
            "message": "Ardeygan waqti xaadirkan wuu firfircoon yahay.",
            "class_name": "status-active",
            "icon": "fa-shield-halved",
        },
        "Scheduled": {
            "label": "Weli ma dhaqan gelin",
            "message": "Kaarkani wuxuu shaqayn doonaa marka la gaaro waqtiga bilowga loo dejiyey.",
            "class_name": "status-scheduled",
            "icon": "fa-calendar-clock",
        },
        "Expired": {
            "label": "Wuu dhacay",
            "message": "Muddadii ansaxnimada kaarkani way dhammaatay.",
            "class_name": "status-expired",
            "icon": "fa-clock-rotate-left",
        },
        "Inactive": {
            "label": "Aan firfircoonayn",
            "message": "Kaarkani hadda ma aha mid firfircoon.",
            "class_name": "status-inactive",
            "icon": "fa-circle-pause",
        },
        "Blocked": {
            "label": "La xannibay",
            "message": "Kaarkani waxaa si ku meel gaar ah loo xannibay.",
            "class_name": "status-blocked",
            "icon": "fa-ban",
        },
    }.get(status, {
        "label": status,
        "message": "Xaaladda kaarkani lama xaqiijin.",
        "class_name": "status-unknown",
        "icon": "fa-circle-question",
    })
    
    # A bound ID-card exam is authoritative. Older general cards may use an
    # explicitly supplied, same-year exam, but must never guess the current
    # active exam because that could attach the wrong seating plan.
    requested_exam_id = request.args.get("exam_id", type=int)
    exam = issue.exam if issue.exam_id else (
        Exam.query.filter_by(id=requested_exam_id, academic_year_id=issue.academic_year_id).first()
        if requested_exam_id else None
    )

    seating = None
    if exam:
        seating_row = (
            SeatMixerAssignment.query
            .join(ExamHallVersion, SeatMixerAssignment.version_id == ExamHallVersion.id)
            .join(ExamHall, ExamHallVersion.exam_hall_id == ExamHall.id)
            .options(joinedload(SeatMixerAssignment.version).joinedload(ExamHallVersion.hall))
            .filter(
                SeatMixerAssignment.student_id == issue.student_id,
                ExamHall.exam_id == exam.id,
            )
            .order_by(SeatMixerAssignment.updated_at.desc(), SeatMixerAssignment.id.desc())
            .first()
        )
        if seating_row and seating_row.version and seating_row.version.hall:
            side, _ = seat_row_placement(
                seating_row.row_number,
                seating_row.rows_config,
            )
            seating = {
                "hall_name": seating_row.version.hall.name,
                "seat_label": f"Safka {seating_row.row_number + 1}aad ee {side} · Miis {seating_row.table_number + 1} · Kursi {seating_row.seat_number + 1}",
            }
    
    if not exam:
        logger.warning(
            "ID-card verification exam not found (issue_id=%s, requested_exam_id=%s, academic_year_id=%s)",
            issue.id,
            requested_exam_id,
            issue.academic_year_id,
        )
    
    return render_template(
        "verify_id.html",
        settings=settings,
        verified=True,
        issue=issue,
        placement=placement,
        display_status=status,
        status_details=status_details,
        id_card_valid_from_label=format_issue_validity(issue, "from") if issue.valid_from_at else None,
        id_card_valid_until_label=format_issue_validity(issue, "until") if issue.expires_at else None,
        exam=exam,
        ssn_context=ssn_context,
        seating=seating,
        student_photo_url=_protected_student_photo_url(issue.student, context="id_card", access_token=issue.token),
        scan_return_url=(
            url_for("public.scan_student_entry", new=1)
            if request.args.get("from_scan") == "student"
            else url_for("public.scan_entry")
            if request.args.get("from_scan") == "1"
            else None
        ),
    )


@public_bp.route("/verify-staff-card/<token>")
def verify_staff_card(token):
    """Public, read-only QR verification for a staff identity card."""
    settings = get_settings()
    card = StaffIdCard.query.filter_by(token=token).first()
    if not card:
        return render_template("staff_card_verify.html", settings=settings, card=None), 404
    status_labels = {
        "Active": ("Firfircoon", "Kaadhkani wuxuu ka tirsan yahay hawl-wadeenka ku qoran.", "active"),
        "Lost": ("La waayey", "Kaadhkani waa la soo sheegay inuu lumay; fadlan la xiriir xafiiska.", "danger"),
        "Damaged": ("Waxyeelloobay", "Kaadhkani wuxuu u baahan yahay in dib loo soo saaro.", "warning"),
        "Faulty": ("Cilladaysan", "Kaadhkani wuxuu leeyahay cillad; xaqiijinta xafiiska la xiriir.", "warning"),
        "Replaced": ("La beddelay", "Kaadhkani ma aha kaadhka ugu dambeeya ee shaqaynaya.", "muted"),
    }
    status_label, status_message, status_class = status_labels.get(
        card.status, (card.status, "Xaaladda kaadhkan hubi xafiiska.", "muted")
    )
    return render_template(
        "staff_card_verify.html",
        settings=settings,
        card=card,
        status_label=status_label,
        status_message=status_message,
        status_class=status_class,
    )


@public_bp.route("/qr/<token>")
def qr_landing(token):
    """QR Landing Page with two action cards"""
    settings = get_settings()
    issue = IdCardIssue.query.filter_by(token=token).first()
    if not issue:
        return render_template("qr_landing.html", settings=settings, token=token, student=None), 404
    from .routes_id_cards import effective_issue_status, ensure_issue_dates, format_issue_validity
    if ensure_issue_dates(issue, settings=settings):
        db.session.commit()
    requested_exam_id = request.args.get("exam_id", type=int)
    qr_exam = (
        issue.exam if issue.exam_id else
        Exam.query.filter_by(id=requested_exam_id, academic_year_id=issue.academic_year_id).first()
        if (issue.exam_id or requested_exam_id) else None
    )
    student_photo_url = _protected_student_photo_url(issue.student, context="id_card", access_token=issue.token)
    ssn_context = _resolve_ssn_card_context(issue)
    return render_template(
        "qr_landing.html",
        settings=settings,
        token=token,
        student=issue.student,
        student_photo_url=student_photo_url,
        id_card_status=effective_issue_status(issue),
        id_card_expiry_label=issue.expiry_date.strftime("%d/%m/%Y") if issue.expiry_date else None,
        id_card_valid_from_label=format_issue_validity(issue, "from") if issue.valid_from_at else None,
        id_card_valid_until_label=format_issue_validity(issue, "until") if issue.expires_at else None,
        qr_exam_id=qr_exam.id if qr_exam else None,
        ssn_context=ssn_context,
    )


def _parse_scan_payload(value):
    """Extract a card token and optional exam scope from a printed QR payload."""
    raw = str(value or "").strip()
    if not raw:
        return None, None

    parsed = urlparse(raw)
    segments = [part for part in parsed.path.split("/") if part]
    token = None
    for route_name in ("qr", "verify-id"):
        if route_name in segments:
            route_index = segments.index(route_name)
            if route_index + 1 < len(segments):
                token = segments[route_index + 1]
                break
    if token is None and not parsed.scheme and "/" not in raw and "?" not in raw:
        token = raw

    exam_id = None
    try:
        exam_id = int(parse_qs(parsed.query).get("exam_id", [""])[0]) or None
    except (TypeError, ValueError):
        pass
    return token, exam_id


def _scan_issue_query():
    """Load the scan card and its display data in one bounded query."""
    return IdCardIssue.query.options(
        joinedload(IdCardIssue.student).joinedload(Student.school_class),
        joinedload(IdCardIssue.student).joinedload(Student.academic_year),
        joinedload(IdCardIssue.student).joinedload(Student.academic_level),
        joinedload(IdCardIssue.student).joinedload(Student.academic_class),
        joinedload(IdCardIssue.student).joinedload(Student.academic_section),
        joinedload(IdCardIssue.exam).joinedload(Exam.academic_year),
    )


def _scan_issue_choices(student):
    """Return active cards for this student, or the newest card for verification."""
    from .routes_id_cards import effective_issue_status, ensure_issue_dates

    issues = (
        _scan_issue_query()
        .filter_by(student_id=student.id)
        .order_by(IdCardIssue.issue_date.desc(), IdCardIssue.id.desc())
        .all()
    )
    dates_changed = False
    for issue in issues:
        dates_changed = ensure_issue_dates(issue) or dates_changed
    if dates_changed:
        db.session.commit()
    active_issues = [issue for issue in issues if effective_issue_status(issue) == "Active"]
    return active_issues or issues[:1]


def _preferred_student_scan_issue(student, issues, requested_exam_id=None):
    """Choose the exam card matching a live seat plan, or the general card."""
    if not issues:
        return None, None

    issues_by_scope = {
        (issue.academic_year_id, issue.exam_id): issue
        for issue in issues
    }
    year_ids = {issue.academic_year_id for issue in issues}
    seat_assignments = (
        SeatMixerAssignment.query
        .join(ExamHallVersion, SeatMixerAssignment.version_id == ExamHallVersion.id)
        .join(ExamHall, ExamHallVersion.exam_hall_id == ExamHall.id)
        .join(Exam, ExamHall.exam_id == Exam.id)
        .options(
            joinedload(SeatMixerAssignment.version)
            .joinedload(ExamHallVersion.hall)
            .joinedload(ExamHall.exam)
        )
        .filter(
            SeatMixerAssignment.student_id == student.id,
            ExamHall.is_active.is_(True),
            Exam.is_active.is_(True),
            Exam.academic_year_id.in_(year_ids),
        )
        .order_by(SeatMixerAssignment.updated_at.desc(), SeatMixerAssignment.id.desc())
        .all()
    )
    if requested_exam_id:
        seat_assignments.sort(
            key=lambda assignment: assignment.version.hall.exam_id != requested_exam_id
        )

    for assignment in seat_assignments:
        hall = assignment.version.hall if assignment.version else None
        if not hall or not hall.exam_id:
            continue
        year_id = hall.exam.academic_year_id if hall.exam else None
        matching_exam_issue = issues_by_scope.get((year_id, hall.exam_id))
        if matching_exam_issue:
            return matching_exam_issue, None
        general_issue = issues_by_scope.get((year_id, None))
        if general_issue:
            return general_issue, hall.exam_id

    general_issues = [issue for issue in issues if issue.exam_id is None]
    if general_issues:
        return general_issues[0], None
    return issues[0], None


def _student_scan_verify_redirect(issue, requested_exam_id=None):
    verify_args = {"token": issue.token, "action": "verify", "from_scan": "student"}
    exam_id = issue.exam_id
    if requested_exam_id and not exam_id:
        valid_exam_id = Exam.query.filter_by(
            id=requested_exam_id,
            academic_year_id=issue.academic_year_id,
        ).with_entities(Exam.id).scalar()
        if valid_exam_id:
            exam_id = valid_exam_id
    if exam_id:
        verify_args["exam_id"] = exam_id
    return redirect(url_for("public.verify_id_card", **verify_args), code=303)


@public_bp.route("/scan", methods=["GET"])
def scan_landing():
    return render_template("scan_landing.html", settings=get_settings())


@public_bp.route("/scan/student", methods=["GET", "POST"])
def scan_student_entry():
    student_code = (session.get("public_scan_student_code") or "").strip()
    scan_error = None

    if request.args.get("new") == "1":
        session.pop("public_scan_student_id", None)
        session.pop("public_scan_student_code", None)
        student_code = ""

    if request.method == "POST":
        selected_issue_id = request.form.get("issue_choice_id", type=int)
        selected_student_id = request.form.get("selected_student_id", type=int)
        scan_value = request.form.get("scan_value", "").strip()

        if scan_value:
            token, requested_exam_id = _parse_scan_payload(scan_value)
            issue = _scan_issue_query().filter_by(token=token).first() if token else None
            if not issue:
                flash("QR code-kan laguma helin kaadh arday oo sax ah.", "student_scan_error")
            else:
                return _student_scan_verify_redirect(issue, requested_exam_id)
        elif selected_issue_id and selected_student_id:
            issue = IdCardIssue.query.filter_by(
                id=selected_issue_id,
                student_id=selected_student_id,
            ).first()
            if issue:
                session.pop("public_scan_student_id", None)
                return _student_scan_verify_redirect(issue)
            flash("Kaadhka la doortay lama helin. Fadlan mar kale raadi ardayga.", "student_scan_error")
        else:
            student_code = request.form.get("student_code", "").strip()
            session["public_scan_student_code"] = student_code
            if not student_code:
                flash("Geli tira-taxanaha ardayga.", "student_scan_error")
            else:
                student = find_student_by_code(student_code)
                if not student:
                    flash("Ardayga leh tira-taxanahan lama helin.", "student_scan_error")
                else:
                    issue_choices = _scan_issue_choices(student)
                    issue, seating_exam_id = _preferred_student_scan_issue(
                        student,
                        issue_choices,
                        request.args.get("exam_id", type=int),
                    )
                    if not issue:
                        flash("Ardaygan Kaadh Aqoonsi oo looma diiwaangelin.", "student_scan_error")
                    else:
                        session.pop("public_scan_student_id", None)
                        return _student_scan_verify_redirect(issue, seating_exam_id)

        return redirect(url_for("public.scan_student_entry"), code=303)

    scan_errors = get_flashed_messages(category_filter=["student_scan_error"])
    scan_error = scan_errors[-1] if scan_errors else None
    student = None
    issue_choices = []
    selected_student_id = session.get("public_scan_student_id")
    if selected_student_id:
        student = db.session.get(Student, selected_student_id)
        if student:
            issue_choices = _scan_issue_choices(student)
            issue, seating_exam_id = _preferred_student_scan_issue(
                student,
                issue_choices,
                request.args.get("exam_id", type=int),
            )
            if issue:
                session.pop("public_scan_student_id", None)
                return _student_scan_verify_redirect(issue, seating_exam_id)
        if not student or not issue_choices:
            session.pop("public_scan_student_id", None)
            student = None
            scan_error = scan_error or "Kaadh aqoonsi oo ardaygan u diiwaangashan lama helin."

    return render_template(
        "scan_student.html",
        settings=get_settings(),
        student_code=student_code,
        scan_error=scan_error,
        qr_scanner_version="1.4.2",
    )


@public_bp.route("/scan/staff", methods=["GET", "POST"])
@invigilator_login_required
def scan_entry():
    """Staff-only QR or student-code entry point for exam verification."""
    invigilator = current_invigilator()
    if not invigilator:
        session["invigilator_next"] = url_for("public.scan_entry")
        return redirect(url_for("invigilator.login"))
    if invigilator.force_password_change or session.get("invigilator_requires_password_change"):
        return redirect(url_for("invigilator.change_password"))

    student = None
    issue_choices = []
    selected_issue = None
    exam_id_override = None
    scan_error = None
    student_code = (session.get("invigilator_last_student_code") or "").strip()

    if request.method == "POST":
        session.pop("invigilator_scan_target", None)
        scan_value = request.form.get("scan_value", "").strip()
        selected_issue_id = request.form.get("issue_choice_id", type=int)
        selected_student_id = request.form.get("selected_student_id", type=int)

        if scan_value:
            token, requested_exam_id = _parse_scan_payload(scan_value)
            selected_issue = _scan_issue_query().filter_by(token=token).first() if token else None
            if not selected_issue:
                scan_error = "QR code-kan laguma helin kaadh arday oo sax ah."
            elif requested_exam_id and not selected_issue.exam_id:
                exam_id_override = Exam.query.filter_by(
                    id=requested_exam_id,
                    academic_year_id=selected_issue.academic_year_id,
                ).with_entities(Exam.id).scalar()
            student = selected_issue.student if selected_issue else None
        elif selected_issue_id and selected_student_id:
            student = db.session.get(Student, selected_student_id)
            selected_issue = _scan_issue_query().filter_by(
                id=selected_issue_id,
                student_id=selected_student_id,
            ).first()
            if not selected_issue:
                student = None
                scan_error = "Kaadhka la doortay lama helin. Fadlan mar kale raadi ardayga."
        else:
            student_code = request.form.get("student_code", "").strip()
            if student_code:
                session["invigilator_last_student_code"] = student_code
            if not student_code:
                scan_error = "Geli tira-taxanaha ardayga."
            else:
                student = find_student_by_code(student_code)
                if not student:
                    scan_error = "Ardayga leh tira-taxanahan lama helin."
                else:
                    issue_choices = _scan_issue_choices(student)
                    if not issue_choices:
                        scan_error = "Ardayga waa la helay, balse kaadh ID oo diiwaangashan looma helin."
                    elif len(issue_choices) == 1:
                        selected_issue = issue_choices[0]

        if scan_error:
            flash(scan_error, "scan_error")
            return redirect(url_for("public.scan_entry"), code=303)

        if selected_issue:
            session["invigilator_scan_target"] = {
                "token": selected_issue.token,
                "exam_id": exam_id_override,
            }
        elif student and issue_choices:
            session["invigilator_scan_target"] = {"student_id": student.id}
        else:
            flash("Geli QR sax ah ama tira-taxanaha ardayga.", "scan_error")
        return redirect(url_for("public.scan_entry"), code=303)

    if request.args.get("new") == "1":
        session.pop("invigilator_scan_target", None)
        return redirect(url_for("public.scan_entry"), code=303)

    scan_errors = get_flashed_messages(category_filter=["scan_error"])
    scan_error = scan_errors[-1] if scan_errors else None
    scan_target = session.get("invigilator_scan_target") or {}
    if scan_target.get("token"):
        selected_issue = _scan_issue_query().filter_by(token=scan_target["token"]).first()
        if selected_issue:
            student = selected_issue.student
            requested_exam_id = scan_target.get("exam_id")
            if requested_exam_id and not selected_issue.exam_id:
                exam_id_override = Exam.query.filter_by(
                    id=requested_exam_id,
                    academic_year_id=selected_issue.academic_year_id,
                ).with_entities(Exam.id).scalar()
        else:
            session.pop("invigilator_scan_target", None)
            scan_error = "Kaadhka ardayga lama helin. Mar kale scan garee ama geli tira-taxanaha."
    elif scan_target.get("student_id"):
        student = db.session.get(Student, scan_target["student_id"])
        if student:
            student_code = student.student_code
            issue_choices = _scan_issue_choices(student)
            if not issue_choices:
                session.pop("invigilator_scan_target", None)
                student = None
                student_code = ""
                scan_error = "Ardayga hadda kaadh ID diiwaangashan uma jiro."
            elif len(issue_choices) == 1:
                selected_issue = issue_choices[0]
                session["invigilator_scan_target"] = {"token": selected_issue.token}
        else:
            session.pop("invigilator_scan_target", None)
            scan_error = "Ardayga lama helin. Mar kale isku day."

    placement = (
        resolve_student_academic_context(student, selected_issue.academic_year_id) or {}
        if student and selected_issue
        else {}
    )
    ssn_context = _resolve_ssn_card_context(selected_issue) if selected_issue else None
    issue_status = None
    verify_url = None
    incident_url = None
    issue_choice_data = []
    if issue_choices:
        from .routes_id_cards import effective_issue_status

        issue_choice_data = [
            {"issue": issue, "status": effective_issue_status(issue)}
            for issue in issue_choices
        ]
    if selected_issue:
        from .routes_id_cards import effective_issue_status

        issue_status = effective_issue_status(selected_issue)
        if selected_issue.exam_id:
            exam_id_override = None
        route_exam_id = selected_issue.exam_id or exam_id_override
        verify_args = {"token": selected_issue.token, "action": "verify", "from_scan": 1}
        incident_args = {"token": selected_issue.token, "from_scan": 1}
        if route_exam_id:
            verify_args["exam_id"] = route_exam_id
            incident_args["exam_id"] = route_exam_id
        verify_url = url_for("public.verify_id_card", **verify_args)
        incident_url = url_for("public.incident_report_form", **incident_args)

    student_photo_url = (
        _protected_student_photo_url(
            student,
            context="id_card",
            access_token=selected_issue.token,
        )
        if student and selected_issue and student.photo_path
        else _protected_student_photo_url(student, context="scan")
        if student and student.photo_path
        else ""
    )
    return render_template(
        "invigilator/scan.html",
        settings=get_settings(),
        invigilator=invigilator,
        student=student,
        student_code=student_code,
        issue_choices=issue_choice_data,
        selected_issue=selected_issue,
        issue_status=issue_status,
        exam_id_override=exam_id_override,
        verify_url=verify_url,
        incident_url=incident_url,
        placement=placement,
        student_photo_url=student_photo_url,
        ssn_context=ssn_context,
        scan_error=scan_error,
        qr_scanner_version="1.4.2",
    )


@public_bp.route("/incident-report/<token>", methods=["GET", "POST"])
def incident_report_form(token):
    """Incident Report Form - Requires invigilator authentication"""
    from .routes_invigilator import current_invigilator, invigilator_login_required

    issue = (
        IdCardIssue.query
        .options(
            joinedload(IdCardIssue.student).joinedload(Student.school_class),
            joinedload(IdCardIssue.student).joinedload(Student.academic_year),
            joinedload(IdCardIssue.exam),
        )
        .filter_by(token=token)
        .first()
    )
    
    if not issue:
        settings = get_settings()
        return render_template("qr_landing.html", settings=settings, token=token, student=None), 404

    from .routes_id_cards import effective_issue_status, ensure_issue_dates
    if ensure_issue_dates(issue):
        db.session.commit()
    if effective_issue_status(issue) != "Active":
        return redirect(url_for("public.verify_id_card", token=token))

    # Authenticate before loading placement, subjects, exams, or settings. A
    # stale/unauthenticated QR request should finish with one lightweight
    # lookup instead of building the entire reporting form first.
    invigilator = current_invigilator()
    if not invigilator:
        from flask import session
        session["invigilator_next"] = request.url
        return redirect(url_for("invigilator.login"))

    from_scan = request.args.get("from_scan") == "1" or request.form.get("from_scan") == "1"
    scan_return_url = url_for("public.scan_entry") if from_scan else None

    settings = get_settings()
    from .models import IncidentReportSettings
    settings_dict = {
        setting.setting_key: setting.setting_value
        for setting in IncidentReportSettings.query.all()
    }
    allow_signature_reuse = incident_bool_setting(settings_dict, "allow_signature_reuse", True)
    has_saved_signature = False
    if request.method == "GET" and allow_signature_reuse:
        has_saved_signature = bool(
            db.session.query(ExamInvigilator.signature_data.isnot(None))
            .filter_by(id=invigilator.id)
            .scalar()
        )

    student = issue.student
    ssn_context = _resolve_ssn_card_context(issue)
    student_photo_url = _protected_student_photo_url(
        student,
        context="id_card",
        access_token=token,
        variant="thumbnail",
    )
    invigilator_photo_url = cloudinary_thumbnail_url(invigilator.photo_path)
    subject_is_shown = settings_dict.get("show_subject") == "true"
    subject_is_required = incident_bool_setting(settings_dict, "require_subject", False)
    submitted_subject_id = request.form.get("subject_id", type=int) if request.method == "POST" else None
    placement = resolve_student_academic_context(student, issue.academic_year_id) or {}
    student_subjects = []
    if subject_is_shown or subject_is_required or submitted_subject_id:
        student_subjects = incident_subjects_for_student(
            student,
            issue.academic_year_id,
            placement=placement,
        )
    student_subject_ids = {subject.id for subject in student_subjects}

    # Preserve the exam scope when the form posts back without query-string
    # parameters. The hidden field is validated against the ID-card year
    # before it is used, so a tampered exam cannot cross academic years.
    requested_exam_id = issue.exam_id or request.args.get("exam_id", type=int) or request.form.get("exam_id", type=int)
    exam = (
        issue.exam if issue.exam and issue.exam.academic_year_id == issue.academic_year_id
        else Exam.query.filter_by(id=requested_exam_id, academic_year_id=issue.academic_year_id).first()
        if requested_exam_id else None
    )

    if request.method == "POST":
        # Generate report number
        from .models import IncidentReport
        import random
        import string
        category_ids = submitted_incident_category_ids()
        severity_id = request.form.get("severity_id")
        description = request.form.get("description", "").strip()
        actions_list = request.form.getlist("actions_taken")
        evidence_files = [file for file in request.files.getlist("evidence") if file and file.filename]
        signature_data = request.form.get("signature_data", "").strip()
        category_description = request.form.get("category_description", "").strip()
        action_description = request.form.get("action_description", "").strip()
        other_description = request.form.get("other_description", "").strip()
        if not signature_data and allow_signature_reuse:
            signature_data = invigilator.signature_data or ""

        validation_errors = []
        if incident_bool_setting(settings_dict, "require_category", True) and not category_ids:
            validation_errors.append("Fadlan xulo Qodob.")
        if incident_bool_setting(settings_dict, "require_severity", True) and not severity_id:
            validation_errors.append("Fadlan xulo Heerka Cakkirnaanta Xaaladda.")
        if incident_bool_setting(settings_dict, "require_description", True) and not description:
            validation_errors.append("Faafahinta dhacdada waa loo baahan yahay.")
        if incident_bool_setting(settings_dict, "require_signature", False) and not signature_data:
            validation_errors.append("Saxeexu waa loo baahan yahay.")
        if incident_bool_setting(settings_dict, "require_evidence", False) and not evidence_files:
            validation_errors.append("Fadlan soo geli daliil.")
        if incident_bool_setting(settings_dict, "require_subject", False) and not request.form.get("subject_id"):
            validation_errors.append("Fadlan xulo Maaddada.")
        if incident_bool_setting(settings_dict, "require_actions_taken", False) and not actions_list:
            validation_errors.append("Fadlan xulo ugu yaraan hal Ficil oo la Qaaday.")
        if incident_bool_setting(settings_dict, "require_incident_date", True) and not request.form.get("incident_date"):
            validation_errors.append("Taariikhda dhacdada waa loo baahan yahay.")
        if incident_bool_setting(settings_dict, "require_incident_time", True) and not request.form.get("incident_time"):
            validation_errors.append("Waqtiga dhacdada waa loo baahan yahay.")
        if validation_errors:
            return incident_form_error("Fadlan sax meelaha la calaamadeeyey.", validation_errors)

        subject_id = request.form.get("subject_id", type=int)
        if subject_id and subject_id not in student_subject_ids:
            return incident_form_error("Fadlan xulo maaddo loo qoondeeyey heerka ardeygan.")

        if not category_ids:
            default_category = IncidentCategory.query.order_by(IncidentCategory.sort_order, IncidentCategory.id).first()
            category_ids = [default_category.id] if default_category else []
        if not severity_id:
            default_severity = SeverityLevel.query.order_by(SeverityLevel.sort_order, SeverityLevel.id).first()
            severity_id = default_severity.id if default_severity else None
        if not category_ids or not severity_id:
            return incident_form_error("Qodobada dhacdada iyo heerarka cakkirnaanta waa in la habeeyaa ka hor gudbinta warbixinta.")
        if not description:
            description = "No description provided."

        try:
            categories_by_id = {
                category.id: category
                for category in IncidentCategory.query.filter(IncidentCategory.id.in_(category_ids)).all()
            }
            severity = SeverityLevel.query.filter_by(id=int(severity_id)).first()
        except (TypeError, ValueError):
            categories_by_id = {}
            severity = None
        selected_categories = [categories_by_id.get(category_id) for category_id in category_ids]
        if len(selected_categories) != len(category_ids) or any(category is None for category in selected_categories):
            return incident_form_error("Fadlan xulo Qodob dhacdo oo sax ah.")
        if not severity:
            return incident_form_error("Fadlan xulo Heerka Cakkirnaanta Xaaladda oo sax ah.")

        category_is_other = any(is_other_lookup_value(category.name) for category in selected_categories)
        action_has_other = any(is_other_lookup_value(action) for action in actions_list)

        if category_is_other and not category_description and not other_description:
            return incident_form_error("Fadlan faahfaahi Qodobka gaarka ah.")
        if action_has_other and not action_description and not other_description:
            return incident_form_error("Fadlan faahfaahi Ficilka gaarka ah.")

        if len(category_description) > 500:
            return incident_form_error("Faahfaahinta Qodobku waa inaysan ka badnaan 500 xaraf.")
        if len(action_description) > 500:
            return incident_form_error("Faahfaahinta Ficilku waa inaysan ka badnaan 500 xaraf.")
        if len(other_description) > 500:
            return incident_form_error("Faahfaahintu waa inaysan ka badnaan 500 xaraf.")

        # Legacy fallback if old form submitted single other_description
        if not category_description and category_is_other and other_description:
            category_description = other_description
        if not action_description and action_has_other and other_description:
            action_description = other_description

        # Combined fallback for other_description field for legacy queries
        legacy_other_combined = other_description or (" / ".join(filter(None, [category_description, action_description]))) or None

        if incident_bool_setting(settings_dict, "require_exam", False) and not exam:
            return incident_form_error("Ardeygan looma helin imtixaan firfircoon.")
        try:
            incident_date = parse_incident_date(request.form.get("incident_date"))
            incident_time = parse_incident_time(request.form.get("incident_time"))
        except ValueError:
            return incident_form_error("Fadlan geli taariikh iyo waqti dhacdo oo sax ah.")
        
        report_num = f"{incident_reference_prefix(settings_dict)}-{datetime.now().strftime('%Y%m%d')}-{''.join(random.choices(string.digits, k=4))}"
        
        # Handle actions taken as comma-separated string from checkboxes
        actions_taken = ", ".join(actions_list) if actions_list else ""
        
        # Create incident report
        report = IncidentReport(
            report_number=report_num,
            student_id=student.id,
            invigilator_id=invigilator.id,
            teacher_id=None,
            user_id=None,
            # Keep the first selected category as the legacy primary category.
            category_id=selected_categories[0].id,
            severity_id=severity.id,
            exam_id=exam.id if exam else None,
            subject_id=subject_id,
            exam_room=request.form.get("exam_room", ""),
            incident_date=incident_date,
            incident_time=incident_time,
            description=description,
            actions_taken=actions_taken,
            category_description=category_description or None,
            action_description=action_description or None,
            other_description=legacy_other_combined,
            signature_data=signature_data or None,
            status="Pending Review"
        )

        try:
            db.session.add(report)
            db.session.flush()
            db.session.add_all(
                [IncidentReportCategory(report_id=report.id, category_id=category.id) for category in selected_categories]
            )
            if signature_data and allow_signature_reuse:
                invigilator.signature_data = signature_data
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception("Incident report submission failed")
            return incident_form_error("Warbixinta lama kaydin. Fadlan mar kale isku day.", status=500)
        
        # Handle file uploads if any (optional - report saves even if upload fails)
        if evidence_files:
            try:
                from .cloudinary_service import upload_image
                for file in evidence_files:
                    try:
                        file.stream.seek(0, 2)
                        file_size = file.stream.tell()
                        file.stream.seek(0)
                        file_path = upload_image(file, "incident/evidence")
                        from .models import IncidentAttachment
                        attachment = IncidentAttachment(
                            report_id=report.id,
                            file_path=file_path,
                            file_name=file.filename,
                            file_type=file.content_type or "application/octet-stream",
                            file_size=file_size,
                            uploaded_by_id=current_user.id if getattr(current_user, "is_authenticated", False) else None
                        )
                        db.session.add(attachment)
                    except Exception as upload_error:
                        # Log error but continue - report saves even if upload fails
                        current_app.logger.error(f"Failed to upload evidence file {file.filename}: {str(upload_error)}")
                db.session.commit()
            except Exception as e:
                # Log error but don't fail the entire report submission
                current_app.logger.error(f"File upload processing failed: {str(e)}")
        
        if incident_json_request():
            success_args = {"token": token, "report_id": report.id}
            if from_scan:
                success_args["from_scan"] = 1
            return jsonify(
                success=True,
                report_number=report.report_number,
                success_url=url_for("public.incident_report_success", **success_args),
            )
        success_args = {"token": token, "report_id": report.id}
        if from_scan:
            success_args["from_scan"] = 1
        return redirect(url_for("public.incident_report_success", **success_args), code=303)
    
    # GET request - show form
    categories = IncidentCategory.query.order_by(IncidentCategory.sort_order).all()
    other_category_ids = [category.id for category in categories if is_other_lookup_value(category.name)]
    severities = SeverityLevel.query.order_by(SeverityLevel.sort_order).all()
    actions = IncidentAction.query.order_by(IncidentAction.sort_order).all()
    subjects = student_subjects
    
    # Pre-compute current date/time for form defaults
    now = datetime.now()
    somali_months = ('Janaayo', 'Febraayo', 'Maarso', 'Abriil', 'May', 'Juun', 'Luulyo', 'Agoosto', 'Sebtembar', 'Oktoobar', 'Nofeember', 'Diseembar')
    current_date = f"{somali_months[now.month - 1]} {now.day:02d}, {now.year}"
    current_time = now.strftime('%I:%M %p')
    current_date_iso = now.strftime('%Y-%m-%d')
    current_time_24 = now.strftime('%H:%M')
    
    # Generate preview report number
    import random
    import string
    preview_report_num = f"{incident_reference_prefix(settings_dict)}-{datetime.now().strftime('%Y%m%d')}-{''.join(random.choices(string.digits, k=4))}"
    
    return render_template(
        "incident_form.html",
        settings=settings,
        incident_settings=settings_dict,
        token=token,
        student=student,
        student_photo_url=student_photo_url,
        invigilator_photo_url=invigilator_photo_url,
        categories=categories,
        other_category_ids=other_category_ids,
        severities=severities,
        actions=actions,
        subjects=subjects,
        current_date=current_date,
        current_time=current_time,
        current_date_iso=current_date_iso,
        current_time_24=current_time_24,
        preview_report_num=preview_report_num,
        current_user=current_user,
        invigilator=invigilator,
        allow_signature_reuse=allow_signature_reuse,
        has_saved_signature=has_saved_signature,
        scan_return_url=scan_return_url,
        exam=exam,  # Pass the active exam to the template
        ssn_context=ssn_context,
    )


@public_bp.route("/api/invigilator/signature", methods=["GET"])
@invigilator_login_required
def invigilator_saved_signature():
    """Load the current invigilator's reusable signature only when requested."""
    invigilator = current_invigilator()
    if not invigilator:
        return jsonify(success=False, message="Fadlan mar kale gal akoonka."), 401
    if invigilator.force_password_change or session.get("invigilator_requires_password_change"):
        return jsonify(success=False, message="Marka hore beddel password-ka."), 403
    response = jsonify(signature_data=invigilator.signature_data or "")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@public_bp.route("/incident-report/<token>/success/<int:report_id>")
def incident_report_success(token, report_id):
    """Completion view for enhanced submissions, protected by the QR token and invigilator session."""
    from .routes_invigilator import current_invigilator

    issue = IdCardIssue.query.filter_by(token=token).first_or_404()
    invigilator = current_invigilator()
    if not invigilator:
        return redirect(url_for("invigilator.login"))
    report = IncidentReport.query.filter_by(
        id=report_id,
        student_id=issue.student_id,
        invigilator_id=invigilator.id,
    ).first_or_404()
    ssn_context = _resolve_ssn_card_context(issue)
    return render_template(
        "incident_success.html",
        settings=get_settings(),
        report=report,
        student=issue.student,
        ssn_context=ssn_context,
        token=token,
        scan_return_url=url_for("public.scan_entry") if request.args.get("from_scan") == "1" else None,
    )
