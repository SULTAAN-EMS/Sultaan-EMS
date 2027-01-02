import json
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from types import SimpleNamespace

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for
from flask_login import current_user, login_required
from openpyxl import Workbook
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import joinedload
from werkzeug.security import check_password_hash
from werkzeug.utils import secure_filename

from . import db
from .audit import audit
from .cloudinary_service import upload_image
from .import_wizard import process_result_import, process_student_import, result_entry_import_template, student_template
from .models import AcademicLevel, AcademicClass, AcademicSection, AcademicYear, AcademicYearClass, AcademicYearClassSubjectExclusion, AcademicYearLevel, AcademicYearSubject, AttendanceRecord, AuditLog, Exam, ExamHall, ExamSession, ExamSessionSubject, ExamType, GradeScale, IncidentAction, IncidentAttachment, IncidentCategory, IncidentReport, IncidentReportCategory, PromotionEvaluation, PromotionOutcomeApplication, PromotionRule, PromotionRuleCriticalSubject, ReportVerification, Result, SchoolClass, SeverityLevel, Setting, Student, StudentEnrollment, StudentEnrollmentMovement, StudentComplaint, StudentComplaintReply, StudentFeedback, StudentFeedbackReply, Subject, User, Teacher, TeacherResultAssignment, TeacherResultSubmission, StudentPortalAccessCode, ExamInvigilator, InvigilatorLoginHistory, IncidentReportSettings, IdCardIssue, BehaviorAttendanceRecord, BehaviorEvent, BehaviorSession
from .academic_hierarchy import validate_year_level, year_classes, year_classes_for_year, year_levels, year_subjects
from .permissions import PERMISSIONS, can, enforce_endpoint_permission, permission_required
from .security import ALLOWED_AUDIO, ALLOWED_PHOTOS, ALLOWED_SHEETS, allowed_file
from .services import (
    PROMOTION_COPY_MARKERS,
    RESULT_SUCCESS_OVERLAY_LABEL_DEFAULTS,
    RESULT_SUCCESS_TEMPLATE_DEFAULTS,
    RESULT_SUCCESS_TEMPLATE_ORDER,
    get_settings,
    grade_for,
    result_payload,
    resolve_subject_max_score,
    resolved_subject_maxima,
    result_success_overlay_settings as get_result_success_overlay_settings,
    result_success_overlay_labels,
    result_success_position_tier,
    result_success_template_copy,
    subject_icon,
    validate_admin_password,
)
from .services import slug
from .enrollment_service import EnrollmentValidationError, enrollment_placement_for_student, student_enrollment_legacy_scope_query, student_enrollment_scope_query
from .deletion_service import PurgeValidationError, purge_academic_year, scan_dependencies
from .promotion_service import (
    PromotionValidationError,
    apply_academic_outcome,
    evaluate_promotion_scope,
    execute_evaluation_transition_plan,
    get_promotion_rule,
    is_final_academic_year_level,
    plan_evaluation_transition,
    promotion_consistency_audit,
    promotion_rules_enabled,
    promotion_scope_summary,
    set_promotion_rules_enabled,
    transition_applied_outcome,
    upsert_promotion_rule,
    valid_critical_subjects,
    valid_promotion_subjects,
    promotion_subject_maxima,
    verify_committed_evaluation_scope,
    verify_promotion_rule_persistence,
)
from .student_results_portal import result_portal_shift_states
from .student_staff_access import issue_staff_access
from .models import StudentPortalAccount, StudentPortalPasswordHistory
from .workspace_context import WORKSPACE_SSN, current_workspace, set_current_workspace

admin_bp = Blueprint("admin", __name__)


def _validated_result_score(raw_value, maximum):
    try:
        score = Decimal(str(raw_value).strip().replace(",", "."))
        maximum = Decimal(str(maximum))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not score.is_finite() or not maximum.is_finite() or maximum <= 0:
        return None
    return score if Decimal("0") <= score <= maximum else None


@admin_bp.after_request
def prevent_cached_promotion_pages(response):
    """Always show the latest evaluation/history state after an admin action."""
    if request.path.startswith("/admin/promotion-rules/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


def _top10_tunnel_tracks(raw_value):
    """Read the small, persistent Top 10 music library defensively."""
    try:
        payload = json.loads(raw_value or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(payload, list):
        return []
    tracks = []
    for entry in payload:
        if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
            continue
        tracks.append({
            "url": entry["url"],
            "name": str(entry.get("name") or "Tunnel music"),
            "uploaded_at": str(entry.get("uploaded_at") or ""),
        })
    return tracks


INCIDENT_SETTING_DEFAULTS = [
    ("invigilator_password_type", "letters_numbers", "string", "security", "Invigilator password character type"),
    ("invigilator_password_min_length", "6", "integer", "security", "Invigilator password minimum length"),
    ("allow_signature_reuse", "true", "boolean", "security", "Allow invigilators to reuse saved digital signatures"),
    ("reset_require_username", "true", "boolean", "security", "Require username for invigilator password reset"),
    ("reset_require_invigilator_id", "true", "boolean", "security", "Require Invigilator ID for password reset"),
    ("reset_require_phone", "false", "boolean", "security", "Require phone number for password reset when available"),
    ("invigilator_session_timeout", "30", "integer", "security", "Invigilator session timeout in minutes"),
    ("invigilator_idle_timeout", "30", "integer", "security", "Invigilator idle timeout in minutes"),
    ("invigilator_remember_duration", "1440", "integer", "security", "Remember login duration in minutes"),
    ("incident_reference_prefix", "INC", "string", "general", "Incident reference prefix"),
    ("incident_image_display_size", "medium", "string", "general", "Incident image display size"),
    ("require_category", "true", "boolean", "requirements", "Incident Category"),
    ("require_severity", "true", "boolean", "requirements", "Severity Level"),
    ("require_description", "true", "boolean", "requirements", "Description"),
    ("require_signature", "false", "boolean", "requirements", "Digital Signature"),
    ("require_evidence", "false", "boolean", "requirements", "Evidence Upload"),
    ("require_subject", "false", "boolean", "requirements", "Subject"),
    ("require_actions_taken", "false", "boolean", "requirements", "Actions Taken"),
    ("require_incident_date", "true", "boolean", "requirements", "Incident Date"),
    ("require_incident_time", "true", "boolean", "requirements", "Incident Time"),
]


def ensure_incident_setting_defaults():
    changed = False
    for key, value, setting_type, category, description in INCIDENT_SETTING_DEFAULTS:
        if not IncidentReportSettings.query.filter_by(setting_key=key).first():
            db.session.add(IncidentReportSettings(
                setting_key=key,
                setting_value=value,
                setting_type=setting_type,
                category=category,
                description=description,
            ))
            changed = True
    if changed:
        db.session.commit()


def incident_setting_value(key, default=None):
    row = IncidentReportSettings.query.filter_by(setting_key=key).first()
    return row.setting_value if row else default


def incident_bool_setting(key, default=False):
    return str(incident_setting_value(key, "true" if default else "false")).lower() == "true"


def validate_invigilator_password(password):
    policy_type = incident_setting_value("invigilator_password_type", "letters_numbers")
    min_length = int(incident_setting_value("invigilator_password_min_length", "6") or 6)
    if len(password or "") < min_length:
        return False, f"Password must be at least {min_length} characters."
    if policy_type == "numbers" and not password.isdigit():
        return False, "Password must contain numbers only."
    if policy_type == "letters" and not password.isalpha():
        return False, "Password must contain letters only."
    if policy_type == "letters_numbers" and not password.isalnum():
        return False, "Password must contain letters and numbers only."
    return True, ""


def generate_invigilator_password():
    import random
    import string

    policy_type = incident_setting_value("invigilator_password_type", "letters_numbers")
    min_length = int(incident_setting_value("invigilator_password_min_length", "6") or 6)
    alphabet = string.ascii_letters + string.digits
    if policy_type == "numbers":
        alphabet = string.digits
    elif policy_type == "letters":
        alphabet = string.ascii_letters
    return "".join(random.choice(alphabet) for _ in range(max(4, min_length)))


@admin_bp.before_request
@login_required
def require_login():
    # Legacy admin pages must never be opened under the SSN workspace. The
    # explicit switch route is the only exception; SSN has its own blueprint.
    if current_workspace() == WORKSPACE_SSN and request.endpoint != "admin.switch_workspace":
        return redirect(url_for("ssn_exam.index"))
    enforce_endpoint_permission()


@admin_bp.route("/student-portal-access")
def student_portal_access():
    """Choose one active student and open the existing portal as a read-only admin view."""
    search = request.args.get("q", "").strip()
    selected_level_id = request.args.get("level_id", type=int)
    selected_class_id = request.args.get("class_id", type=int)
    current_year = AcademicYear.query.filter_by(is_current=True).order_by(AcademicYear.id.desc()).first()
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
        query = query.filter(
            or_(
                Student.full_name.ilike(term),
                Student.student_code.ilike(term),
                Student.mother_name.ilike(term),
            )
        )
    total = query.distinct().count()
    students = (
        query.distinct()
        .order_by(Student.full_name.asc(), Student.student_code.asc())
        .limit(200)
        .all()
    )
    rows = []
    for student in students:
        placement = enrollment_placement_for_student(student, current_year.id) if current_year else None
        rows.append({
            "student": student,
            "level_name": (placement or {}).get("level_name") or student.level or "-",
            "class_name": (placement or {}).get("class_name") or "-",
        })
    return render_template(
        "admin/student_portal_access.html",
        rows=rows,
        total=total,
        search=search,
        current_year=current_year,
        levels=levels,
        classes=classes,
        selected_level_id=selected_level_id,
        selected_class_id=selected_class_id,
    )


@admin_bp.post("/student-portal-access/<int:student_id>/open")
def open_student_portal_access(student_id):
    """Issue a short-lived one-time handoff to the existing student portal."""
    student = db.session.get(Student, student_id)
    if not student or not student.is_active:
        abort(404)
    raw_token, _record = issue_staff_access(
        student_id=student.id,
        granted_by_id=current_user.id,
        source_ip=request.remote_addr,
    )
    audit(
        "Student Portal Staff Access Issued",
        f"Admin {current_user.username} opened student portal for {student.full_name} ({student.student_code})",
    )
    db.session.commit()
    return redirect(url_for(
        "public.student_staff_portal_bridge",
        token=raw_token,
    ))


def _student_portal_account_password_error(password):
    password = str(password or "")
    if len(password) < 4:
        return "Password-ku waa inuu ka kooban yahay ugu yaraan 4 xaraf ama tiro."
    if not password.isalnum():
        return "Password-ku wuxuu isticmaali karaa xarfo iyo tirooyin oo keliya."
    return None


def _student_portal_password_was_used(account, password):
    if not password:
        return False
    if account and account.check_password(password):
        return True
    return any(
        check_password_hash(history.password_hash, password)
        for history in StudentPortalPasswordHistory.query.all()
    )


def _student_portal_account_rows(search=""):
    query = StudentPortalAccount.query.options(joinedload(StudentPortalAccount.student))
    if search:
        term = f"%{search}%"
        query = query.outerjoin(Student).filter(
            or_(
                StudentPortalAccount.username.ilike(term),
                StudentPortalAccount.full_name.ilike(term),
                Student.full_name.ilike(term),
                Student.student_code.ilike(term),
            )
        )
    return query.order_by(StudentPortalAccount.created_at.desc()).all()


@admin_bp.route("/student-portal-accounts", methods=["GET", "POST"])
def student_portal_accounts():
    """Manage visitor credentials for the student portal selector."""
    password_reveal = None
    search = request.args.get("q", "").strip()
    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        account_name = (request.form.get("account_name") or "").strip()
        password = request.form.get("password") or ""
        password_confirm = request.form.get("password_confirm") or ""
        account_photo = request.files.get("account_photo")
        password_error = _student_portal_account_password_error(password)
        photo_error = None
        if account_photo and account_photo.filename and not allowed_file(account_photo.filename, ALLOWED_PHOTOS):
            photo_error = "Sawirka waa inuu noqdaa JPG, JPEG, PNG ama WEBP."
        if len(username) < 3 or not username.replace("_", "").replace("-", "").isalnum():
            flash("Username-ku waa inuu ka kooban yahay ugu yaraan 3 xaraf ama tiro.", "danger")
        elif password_error:
            flash(password_error, "danger")
        elif password != password_confirm:
            flash("Labada password waa inay isku mid noqdaan.", "danger")
        elif _student_portal_password_was_used(None, password):
            flash("Password-kan hore ayaa loogu isticmaalay account kale. Dooro password cusub.", "danger")
        elif photo_error:
            flash(photo_error, "danger")
        elif StudentPortalAccount.query.filter_by(username=username).first():
            flash("Username-kan hore ayaa loogu isticmaalay student portal account.", "danger")
        elif User.query.filter_by(username=username).first():
            flash("Username-kan wuxuu hore ugu jiraa accounts-ka maamulka.", "danger")
        else:
            photo_path = None
            if account_photo and account_photo.filename:
                try:
                    photo_path = upload_image(account_photo, "school/student-portal-accounts")
                except Exception:
                    current_app.logger.exception("Student portal account photo upload failed")
                    flash("Sawirka lama kaydin karin. Fadlan mar kale isku day.", "danger")
                    return redirect(url_for("admin.student_portal_accounts", q=search))
            account = StudentPortalAccount(
                username=username,
                full_name=account_name or "Visitor Portal Account",
                photo_path=photo_path,
                status="active",
                created_by_id=current_user.id,
            )
            account.set_password(password)
            db.session.add(account)
            db.session.flush()
            db.session.add(StudentPortalPasswordHistory(
                account_id=account.id,
                password_hash=account.password_hash,
            ))
            db.session.add(AuditLog(
                username=current_user.username[:80],
                ip_address=request.remote_addr,
                action="Student Portal Account Created",
                details=f"Created global visitor account {username} for the student portal",
            ))
            db.session.commit()
            password_reveal = {
                "username": username,
                "password": password,
                "account_name": account.full_name,
            }
            flash("Student portal account waa la sameeyey.", "success")

    return render_template(
        "admin/student_portal_accounts.html",
        accounts=_student_portal_account_rows(search),
        search=search,
        password_reveal=password_reveal,
    )


@admin_bp.post("/student-portal-accounts/<int:account_id>/edit")
def edit_student_portal_account(account_id):
    account = db.session.get(StudentPortalAccount, account_id) or abort(404)
    full_name = (request.form.get("full_name") or "").strip()
    username = (request.form.get("username") or "").strip().lower()
    account_photo = request.files.get("account_photo")

    photo_error = None
    if account_photo and account_photo.filename and not allowed_file(account_photo.filename, ALLOWED_PHOTOS):
        photo_error = "Sawirka waa inuu noqdaa JPG, JPEG, PNG ama WEBP."
    if not full_name:
        flash("Magaca qofka waa lama huraan.", "danger")
    elif len(username) < 3 or not username.replace("_", "").replace("-", "").isalnum():
        flash("Username-ku waa inuu ka kooban yahay ugu yaraan 3 xaraf ama tiro.", "danger")
    elif StudentPortalAccount.query.filter(
        StudentPortalAccount.username == username,
        StudentPortalAccount.id != account.id,
    ).first():
        flash("Username-kan hore ayaa loogu isticmaalay student portal account.", "danger")
    elif User.query.filter_by(username=username).first():
        flash("Username-kan wuxuu hore ugu jiraa accounts-ka maamulka.", "danger")
    elif photo_error:
        flash(photo_error, "danger")
    else:
        photo_path = account.photo_path
        if account_photo and account_photo.filename:
            try:
                photo_path = upload_image(account_photo, "school/student-portal-accounts")
            except Exception:
                current_app.logger.exception("Student portal account photo update failed")
                flash("Sawirka lama kaydin karin. Fadlan mar kale isku day.", "danger")
                return redirect(url_for("admin.student_portal_accounts"))
        old_username = account.username
        account.full_name = full_name
        account.username = username
        account.photo_path = photo_path
        db.session.add(AuditLog(
            username=current_user.username[:80],
            ip_address=request.remote_addr,
            action="Student Portal Account Updated",
            details=f"Updated visitor account {old_username} to {username}",
        ))
        db.session.commit()
        flash("Xogta account-ka waa la cusbooneysiiyey.", "success")
    return redirect(url_for("admin.student_portal_accounts"))


@admin_bp.post("/student-portal-accounts/<int:account_id>/password")
def reset_student_portal_account_password(account_id):
    account = db.session.get(StudentPortalAccount, account_id) or abort(404)
    password = request.form.get("password") or ""
    password_confirm = request.form.get("password_confirm") or ""
    error = _student_portal_account_password_error(password)
    if error:
        flash(error, "danger")
    elif password != password_confirm:
        flash("Labada password waa inay isku mid noqdaan.", "danger")
    elif _student_portal_password_was_used(account, password):
        flash("Password-kan account-kan hore ayaa loogu isticmaalay. Dooro password cusub.", "danger")
    else:
        account.set_password(password)
        account.failed_attempts = 0
        account.status = "active"
        db.session.add(StudentPortalPasswordHistory(
            account_id=account.id,
            password_hash=account.password_hash,
        ))
        db.session.add(AuditLog(
            username=current_user.username[:80],
            ip_address=request.remote_addr,
            action="Student Portal Account Password Reset",
            details=f"Reset password for visitor account {account.username}",
        ))
        db.session.commit()
        flash("Password-ka account-ka waa la cusbooneysiiyey.", "success")
    return redirect(url_for("admin.student_portal_accounts"))


@admin_bp.post("/student-portal-accounts/<int:account_id>/password-availability")
def student_portal_account_password_availability(account_id):
    account = db.session.get(StudentPortalAccount, account_id) or abort(404)
    password = request.form.get("password") or ""
    error = _student_portal_account_password_error(password)
    if error:
        return jsonify({"available": False, "message": error})
    if _student_portal_password_was_used(account, password):
        return jsonify({
            "available": False,
            "message": "Password-kan hore ayaa loogu isticmaalay account-kan.",
        })
    return jsonify({"available": True, "message": "Password-kan waa diyaar."})


@admin_bp.post("/student-portal-accounts/password-availability")
def student_portal_new_password_availability():
    password = request.form.get("password") or ""
    error = _student_portal_account_password_error(password)
    if error:
        return jsonify({"available": False, "message": error})
    if _student_portal_password_was_used(None, password):
        return jsonify({
            "available": False,
            "message": "Password-kan hore ayaa loogu isticmaalay account kale.",
        })
    return jsonify({"available": True, "message": "Password-kan waa diyaar."})


@admin_bp.post("/student-portal-accounts/<int:account_id>/status")
def toggle_student_portal_account_status(account_id):
    account = db.session.get(StudentPortalAccount, account_id) or abort(404)
    account.status = "inactive" if account.status == "active" else "active"
    if account.status == "active":
        account.failed_attempts = 0
    db.session.add(AuditLog(
        username=current_user.username[:80],
        ip_address=request.remote_addr,
        action="Student Portal Account Status Changed",
        details=f"Set {account.username} status to {account.status}",
    ))
    db.session.commit()
    flash("Xaaladda account-ka waa la cusbooneysiiyey.", "success")
    return redirect(url_for("admin.student_portal_accounts"))


@admin_bp.post("/workspace/switch")
def switch_workspace():
    """Switch the explicit admin workspace without changing school data."""
    if current_user.role not in {"admin", "super_admin"}:
        abort(403)
    workspace = set_current_workspace(request.form.get("workspace"))
    return redirect(url_for("ssn_exam.index" if workspace == "ssn" else "admin.dashboard"))


@admin_bp.route("/")
def dashboard():
    current_year = AcademicYear.query.filter_by(is_current=True).order_by(AcademicYear.id.desc()).first()
    if current_year:
        student_scope = student_enrollment_scope_query(current_year.id).filter(
            Student.is_active.is_(True)
        )
        current_year_levels = AcademicYearLevel.query.filter_by(
            academic_year_id=current_year.id,
            is_active=True,
        )
        current_year_level_ids = current_year_levels.with_entities(AcademicYearLevel.id).subquery()
        assignment_scope = TeacherResultAssignment.query.filter_by(academic_year_id=current_year.id)
        pending_submissions = (
            TeacherResultSubmission.query
            .join(TeacherResultAssignment, TeacherResultSubmission.assignment_id == TeacherResultAssignment.id)
            .filter(
                TeacherResultAssignment.academic_year_id == current_year.id,
                TeacherResultSubmission.status.in_(("submitted", "reopened")),
            )
            .count()
        )
        exam_total, published_exam_total = (
            db.session.query(
                func.count(Exam.id),
                func.coalesce(
                    func.sum(case((Exam.is_published.is_(True), 1), else_=0)),
                    0,
                ),
            )
            .filter(Exam.academic_year_id == current_year.id)
            .one()
        )
        result_total, published_result_total = (
            db.session.query(
                func.count(Result.id),
                func.coalesce(
                    func.sum(case((Result.is_published.is_(True), 1), else_=0)),
                    0,
                ),
            )
            .join(Exam, Result.exam_id == Exam.id)
            .filter(Exam.academic_year_id == current_year.id)
            .one()
        )
        stats = {
            "students": student_scope.with_entities(func.count(func.distinct(Student.id))).scalar() or 0,
            "classes": AcademicYearClass.query.filter(
                AcademicYearClass.academic_year_level_id.in_(select(current_year_level_ids.c.id)),
                AcademicYearClass.is_active.is_(True),
            ).count(),
            "exams": int(exam_total or 0),
            "published": int(published_exam_total or 0),
            "subjects": AcademicYearSubject.query.filter_by(
                academic_year_id=current_year.id,
                is_active=True,
            ).count(),
            "locked": student_scope.filter(
                Student.is_result_locked.is_(True)
            ).with_entities(func.count(func.distinct(Student.id))).scalar() or 0,
            "results": int(result_total or 0),
            "published_results": int(published_result_total or 0),
            "teachers": Teacher.query.filter_by(is_active=True, employment_status="Active").count(),
            "attendance": AttendanceRecord.query.filter_by(academic_year_id=current_year.id).count(),
            "active_assignments": assignment_scope.filter(TeacherResultAssignment.is_active.is_(True)).count(),
            "pending_submissions": pending_submissions,
            "portal_codes_pending": StudentPortalAccessCode.query.filter(
                StudentPortalAccessCode.status.in_(("draft", "pending"))
            ).count(),
        }
        try:
            from .models import SchoolExamSubmission
            stats["pending_exam_papers"] = SchoolExamSubmission.query.filter(
                SchoolExamSubmission.status.in_(("submitted", "under_review", "returned"))
            ).count()
        except Exception:
            stats["pending_exam_papers"] = 0
        latest_results = (
            Result.query
            .options(
                joinedload(Result.student),
                joinedload(Result.exam),
                joinedload(Result.subject),
            )
            .join(Exam, Result.exam_id == Exam.id)
            .filter(Exam.academic_year_id == current_year.id)
            .order_by(Result.updated_at.desc())
            .limit(10)
            .all()
        )
    else:
        stats = {
            "students": 0, "classes": 0, "exams": 0, "published": 0, "subjects": 0, "locked": 0,
            "results": 0, "published_results": 0, "teachers": 0, "attendance": 0,
            "active_assignments": 0, "pending_submissions": 0, "portal_codes_pending": 0,
            "pending_exam_papers": 0,
        }
        latest_results = []

    def endpoint_available(endpoint):
        return endpoint in current_app.view_functions

    def dashboard_link(endpoint, permission=None, **params):
        if permission and not can(permission):
            return None
        if not endpoint_available(endpoint):
            return None
        return url_for(endpoint, **params)

    quick_actions = []
    quick_action_specs = [
        ("Ku dar arday", "Diiwaangeli arday cusub", "fa-user-plus", "gold", "admin.student_form", "students"),
        ("Natiijooyin", "Dib u eeg oo ansixi", "fa-square-poll-vertical", "blue", "admin_advanced_results.new_dashboard", "results"),
        ("Xaadirin", "Maamul fadhiyada imtixaanka", "fa-user-check", "teal", "admin_attendance.dashboard", "attendance"),
        ("Warbixin", "Falanqee xogta waxbarashada", "fa-chart-pie", "violet", "admin_advanced_results.analytics", "advanced_results"),
    ]
    for title, description, icon, tone, endpoint, permission in quick_action_specs:
        href = dashboard_link(endpoint, permission)
        if href:
            quick_actions.append({"title": title, "description": description, "icon": icon, "tone": tone, "href": href})

    module_cards = []
    module_specs = [
        ("Diiwaannada Waxbarashada", "Natiijooyinka, setup-ka iyo falanqaynta", "fa-graduation-cap", "blue", "admin_advanced_results.new_dashboard", "results", stats["results"], "natiijo"),
        ("Waaxda Macallimiinta", "Xilsaaris, gudbin iyo ansixin", "fa-chalkboard-user", "violet", "admin_teachers.dashboard", "teachers", stats["teachers"], "macallin"),
        ("Anshaxa iyo Xaadirka", "Dhacdooyin, xaadirin iyo warbixinno", "fa-person-chalkboard", "teal", "behavior.dashboard", "behavior.view", stats["attendance"], "diiwaan"),
        ("Fadhiga Imtixaanka", "Halls, kuraas iyo qorshaha fadhi", "fa-chair", "gold", "seat_mixer.index", "seat_arrangement", stats["classes"], "fasal"),
        ("Kaadhadhka Aqoonsiga", "Samee, xaqiiji oo daabac cards", "fa-id-card-clip", "rose", "admin_id_cards.dashboard", "id_cards", stats["students"], "arday"),
        ("Warbixinta Xaadirinta", "Diiwaanka iyo PDF-yada xaadirka", "fa-calendar-check", "cyan", "admin_attendance.summary_report", "attendance", stats["attendance"], "diiwaan"),
        ("Qaab-dhismeedka Nidaamka", "Sanad, heerar, fasallo iyo maaddooyin", "fa-sitemap", "indigo", "admin.config_center", "manage_academic_structure", stats["classes"], "fasal"),
    ]
    for title, description, icon, tone, endpoint, permission, count, count_label in module_specs:
        href = dashboard_link(endpoint, permission)
        if href:
            module_cards.append({
                "title": title,
                "description": description,
                "icon": icon,
                "tone": tone,
                "href": href,
                "count": count,
                "count_label": count_label,
            })
    attention_items = []
    if stats["pending_submissions"]:
        attention_items.append({"title": f"{stats['pending_submissions']} gudbin macallin ayaa sugaysa", "description": "Dib u eeg oo ansixi natiijooyinka la soo gudbiyey.", "icon": "fa-file-signature", "tone": "violet", "href": dashboard_link("admin_teachers.dashboard", "teachers")})
    if stats["exams"] > stats["published"]:
        attention_items.append({"title": f"{stats['exams'] - stats['published']} imtixaan lama daabicin", "description": "Hubi imtixaannada aan weli portalka ardayga ka muuqan.", "icon": "fa-eye-slash", "tone": "gold", "href": dashboard_link("admin.exams", "exams")})
    if stats["locked"]:
        attention_items.append({"title": f"{stats['locked']} arday natiijadoodu way xiran tahay", "description": "Fur ama hubi sababta xannibaadda natiijada.", "icon": "fa-lock", "tone": "rose", "href": dashboard_link("admin.students", "students")})
    if stats["portal_codes_pending"]:
        attention_items.append({"title": f"{stats['portal_codes_pending']} lambar sireed ayaa sugaya", "description": "Dib u eeg oo ansixi codes-ka portalka.", "icon": "fa-key", "tone": "cyan", "href": dashboard_link("admin_advanced_results.settings", "settings")})
    if not attention_items:
        attention_items.append({"title": "Wax hawl degdeg ah ma sugna", "description": "Nidaamku wuxuu u muuqdaa inuu diyaar yahay.", "icon": "fa-circle-check", "tone": "green", "href": dashboard_link("admin.dashboard", "dashboard")})

    published_exam_rate = round((stats["published"] / stats["exams"]) * 100) if stats["exams"] else 0
    published_result_rate = round((stats["published_results"] / stats["results"]) * 100) if stats["results"] else 0
    return render_template(
        "admin/dashboard.html",
        stats=stats,
        current_year=current_year,
        latest_results=latest_results,
        quick_actions=quick_actions,
        module_cards=module_cards,
        attention_items=attention_items,
        published_exam_rate=published_exam_rate,
        published_result_rate=published_result_rate,
        dashboard_date=date.today(),
    )


def _incident_int_filter(value):
    """Parse optional incident filters without turning bad URLs into 500s."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


@admin_bp.route("/incidents")
def incidents():
    """Incident Reports Dashboard"""
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "")
    severity_filter = request.args.get("severity", "")
    category_filter = request.args.get("category", "")
    room_filter = request.args.get("room", "").strip()
    subject_filter = request.args.get("subject", "").strip()
    session_filter = request.args.get("exam_session", "").strip()
    academic_year_filter = request.args.get("academic_year_id", "").strip()
    exam_filter = request.args.get("exam_id", "").strip()
    level_filter = request.args.get("level_id", "")
    class_filter = request.args.get("class_id", "")
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")

    academic_year_id = _incident_int_filter(academic_year_filter)
    exam_id = _incident_int_filter(exam_filter)
    session_id = _incident_int_filter(session_filter)
    level_id = _incident_int_filter(level_filter)
    class_id = _incident_int_filter(class_filter)

    selected_exam = db.session.get(Exam, exam_id) if exam_id else None
    selected_session = db.session.get(ExamSession, session_id) if session_id else None
    scope_year_id = academic_year_id or (selected_exam.academic_year_id if selected_exam else None)
    if selected_session and not scope_year_id:
        scope_year_id = selected_session.academic_year_id

    query = (
        IncidentReport.query
        .outerjoin(IncidentReport.student)
        .outerjoin(IncidentReport.exam)
        .outerjoin(IncidentReport.category_links)
    )

    if q:
        query = query.filter(
            or_(
                Student.student_code.like(f"%{q}%"),
                Student.full_name.like(f"%{q}%")
            )
        )

    if status_filter:
        query = query.filter(IncidentReport.status == status_filter)

    severity_id = _incident_int_filter(severity_filter)
    category_id = _incident_int_filter(category_filter)
    if severity_id:
        query = query.filter(IncidentReport.severity_id == severity_id)

    if category_id:
        query = query.filter(
            or_(
                IncidentReport.category_id == category_id,
                IncidentReportCategory.category_id == category_id,
            )
        )

    if room_filter:
        query = query.filter(IncidentReport.exam_room.like(f"%{room_filter}%"))

    if subject_filter:
        query = query.filter(IncidentReport.subject.has(Subject.name.like(f"%{subject_filter}%")))

    if academic_year_id:
        query = query.filter(Exam.academic_year_id == academic_year_id)

    if exam_id:
        query = query.filter(IncidentReport.exam_id == exam_id)

    if session_id:
        # Incident reports persist the canonical Exam ID.  A session can be
        # used as a filter only when it is linked to that same canonical exam.
        if selected_session and selected_session.exam_id:
            query = query.filter(IncidentReport.exam_id == selected_session.exam_id)
        else:
            query = query.filter(IncidentReport.id == -1)

    if date_from:
        query = query.filter(IncidentReport.incident_date >= datetime.strptime(date_from, "%Y-%m-%d").date())

    if date_to:
        query = query.filter(IncidentReport.incident_date <= datetime.strptime(date_to, "%Y-%m-%d").date())

    reports = query.distinct().order_by(IncidentReport.created_at.desc()).all()
    report_level_scopes = set()
    report_class_scopes = set()
    for report in reports:
        if not report.exam or not report.student:
            continue
        report_year_id = report.exam.academic_year_id
        placement = enrollment_placement_for_student(report.student, report_year_id) or {}
        report_level_id = placement.get("academic_level_id") or report.exam.academic_level_id
        report_class_id = placement.get("academic_class_id") or report.exam.academic_class_id
        if report_level_id:
            report_level_scopes.add((report_year_id, report_level_id))
        if report_class_id:
            report_class_scopes.add((report_year_id, report_class_id))
    if level_filter or class_filter:
        selected_level_id = level_id
        selected_class_id = class_id

        def matches_historical_placement(report):
            year_id = (
                report.exam.academic_year_id if report.exam
                else (academic_year_id if academic_year_id else report.student.academic_year_id)
            )
            placement = enrollment_placement_for_student(report.student, year_id) if year_id else None
            placement = placement or {}
            report_exam = report.exam
            return (
                (selected_level_id is None or placement.get("academic_level_id") == selected_level_id)
                and (selected_class_id is None or placement.get("academic_class_id") == selected_class_id)
                and (selected_level_id is None or not report_exam or not report_exam.academic_level_id or report_exam.academic_level_id == selected_level_id)
                and (selected_class_id is None or not report_exam or not report_exam.academic_class_id or report_exam.academic_class_id == selected_class_id)
            )

        reports = [report for report in reports if matches_historical_placement(report)]
    # Statistics reflect the currently filtered report set.
    stats = {
        "total": len(reports),
        "critical": sum(1 for r in reports if r.severity and r.severity.name.lower() == "critical"),
        "serious": sum(1 for r in reports if r.severity and r.severity.name.lower() == "serious"),
        "moderate": sum(1 for r in reports if r.severity and r.severity.name.lower() == "moderate"),
        "minor": sum(1 for r in reports if r.severity and r.severity.name.lower() == "minor"),
        "resolved": sum(1 for r in reports if r.status == "Resolved"),
    }
    categories = IncidentCategory.query.order_by(IncidentCategory.sort_order).all()
    severities = SeverityLevel.query.order_by(SeverityLevel.sort_order).all()
    academic_years = AcademicYear.query.order_by(AcademicYear.name.desc()).all()

    # Keep the filter controls aligned to the selected academic scope.  The
    # report table stores the legacy level/class IDs for compatibility, so the
    # year-aware mapping is converted back to those IDs for submitted filters.
    exams_query = Exam.query.filter(Exam.is_active.is_(True)).order_by(Exam.id.desc())
    if scope_year_id:
        exams_query = exams_query.filter(Exam.academic_year_id == scope_year_id)
    exams = exams_query.all()

    year_level_query = AcademicYearLevel.query.filter_by(is_active=True)
    if scope_year_id:
        year_level_query = year_level_query.filter_by(academic_year_id=scope_year_id)
    year_level_scopes = year_level_query.order_by(
        AcademicYearLevel.academic_year_id,
        AcademicYearLevel.sort_order,
        AcademicYearLevel.name,
    ).all()
    year_level_scopes = [
        item for item in year_level_scopes
        if (item.academic_year_id, item.legacy_level_id) in report_level_scopes
    ]
    if selected_exam and selected_exam.academic_level_id:
        year_level_scopes = [
            item for item in year_level_scopes
            if item.legacy_level_id in (None, selected_exam.academic_level_id)
        ]
    level_options = {}
    for item in year_level_scopes:
        if not item.legacy_level_id:
            continue
        option = level_options.setdefault(
            item.legacy_level_id,
            {"names": set(), "sort_order": item.sort_order or 0},
        )
        option["names"].add(item.name or (item.legacy_level.name if item.legacy_level else ""))
        option["sort_order"] = min(option["sort_order"], item.sort_order or 0)
    levels = [
        SimpleNamespace(
            id=legacy_id,
            name=" / ".join(sorted(name for name in option["names"] if name)) or "Heer aan la magacaabin",
            sort_order=option["sort_order"],
        )
        for legacy_id, option in level_options.items()
    ]
    levels.sort(key=lambda item: (item.sort_order, item.name, item.id))

    year_class_scopes = []
    for year_level in year_level_scopes:
        if level_id and year_level.legacy_level_id != level_id:
            continue
        year_class_scopes.extend(
            AcademicYearClass.query.filter_by(
                academic_year_level_id=year_level.id,
                is_active=True,
            ).order_by(AcademicYearClass.sort_order, AcademicYearClass.name).all()
        )
    year_class_scopes = [
        item for item in year_class_scopes
        if (item.academic_year_level.academic_year_id, item.legacy_class_id) in report_class_scopes
    ]
    if selected_exam and selected_exam.academic_class_id:
        year_class_scopes = [
            item for item in year_class_scopes
            if item.legacy_class_id in (None, selected_exam.academic_class_id)
        ]
    class_options = {}
    for item in year_class_scopes:
        if not item.legacy_class_id:
            continue
        option = class_options.setdefault(
            item.legacy_class_id,
            {"names": set(), "sort_order": item.sort_order or 0},
        )
        option["names"].add(item.name or (item.legacy_class.name if item.legacy_class else ""))
        option["sort_order"] = min(option["sort_order"], item.sort_order or 0)
    classes = [
        SimpleNamespace(
            id=legacy_id,
            name=" / ".join(sorted(name for name in option["names"] if name)) or "Fasal aan la magacaabin",
            sort_order=option["sort_order"],
        )
        for legacy_id, option in class_options.items()
    ]
    classes.sort(key=lambda item: (item.sort_order, item.name, item.id))

    exam_sessions_query = ExamSession.query.order_by(ExamSession.session_date.desc(), ExamSession.id.desc())
    if scope_year_id:
        exam_sessions_query = exam_sessions_query.filter(ExamSession.academic_year_id == scope_year_id)
    if exam_id:
        exam_sessions_query = exam_sessions_query.filter(ExamSession.exam_id == exam_id)
    exam_sessions = exam_sessions_query.all()

    return render_template(
        "admin/incidents.html",
        reports=reports,
        stats=stats,
        categories=categories,
        severities=severities,
        academic_years=academic_years,
        exams=exams,
        levels=levels,
        classes=classes,
        exam_sessions=exam_sessions,
        session_filter=session_filter,
        academic_year_filter=academic_year_filter,
        exam_filter=exam_filter,
        level_filter=level_filter,
        class_filter=class_filter,
        room_filter=room_filter,
        subject_filter=subject_filter,
        q=q,
        status_filter=status_filter,
        severity_filter=severity_filter,
        category_filter=category_filter,
        date_from=date_from,
        date_to=date_to
    )


@admin_bp.route("/incidents/<int:report_id>")
def incident_view(report_id):
    """View single incident report details"""
    ensure_incident_setting_defaults()
    report = IncidentReport.query.get_or_404(report_id)
    categories = IncidentCategory.query.order_by(IncidentCategory.sort_order).all()
    severities = SeverityLevel.query.order_by(SeverityLevel.sort_order).all()
    image_display_size = incident_setting_value("incident_image_display_size", "medium")
    return render_template(
        "admin/incident_view.html",
        report=report,
        categories=categories,
        severities=severities,
        image_display_size=image_display_size,
    )


@admin_bp.route("/incidents/<int:report_id>/edit", methods=["GET", "POST"])
def incident_edit(report_id):
    """Edit incident report"""
    report = IncidentReport.query.get_or_404(report_id)

    if request.method == "POST":
        category_ids = []
        for raw_value in request.form.getlist("category_ids") or [request.form.get("category_id", "")]:
            try:
                category_id = int(raw_value)
            except (TypeError, ValueError):
                continue
            if category_id not in category_ids:
                category_ids.append(category_id)
        selected_categories = IncidentCategory.query.filter(IncidentCategory.id.in_(category_ids)).all() if category_ids else []
        categories_by_id = {category.id: category for category in selected_categories}
        if not category_ids or len(categories_by_id) != len(category_ids):
            flash("Please select at least one valid category.", "danger")
            return redirect(request.url)
        report.category_id = category_ids[0]
        report.category_links = [IncidentReportCategory(category_id=category_id) for category_id in category_ids]
        report.severity_id = int(request.form.get("severity_id"))
        report.exam_room = request.form.get("exam_room", "")
        report.description = request.form.get("description", "")
        report.actions_taken = request.form.get("actions_taken", "")
        report.status = request.form.get("status", "Pending Review")
        report.reviewed_by_id = current_user.id
        report.reviewed_at = datetime.utcnow()
        report.review_notes = request.form.get("review_notes", "")

        db.session.commit()
        audit("Incident Report Updated", f"Updated report {report.report_number}")
        flash("Incident report updated successfully.", "success")
        return redirect(url_for("admin.incidents"))

    categories = IncidentCategory.query.order_by(IncidentCategory.sort_order).all()
    severities = SeverityLevel.query.order_by(SeverityLevel.sort_order).all()
    return render_template("admin/incident_edit.html", report=report, categories=categories, severities=severities)


@admin_bp.route("/incidents/<int:report_id>/delete", methods=["POST"])
def incident_delete(report_id):
    """Delete incident report"""
    report = IncidentReport.query.get_or_404(report_id)
    report_number = report.report_number
    db.session.delete(report)
    db.session.commit()
    audit("Incident Report Deleted", f"Deleted report {report_number}")
    flash("Incident report deleted successfully.", "success")
    return redirect(url_for("admin.incidents"))


@admin_bp.route("/students")
def students():
    return redirect(url_for("admin_advanced_results.students_management", **request.args.to_dict(flat=True)))


@admin_bp.route("/students/new", methods=["GET", "POST"])
@admin_bp.route("/students/<int:student_id>/edit", methods=["GET", "POST"])
def student_form(student_id=None):
    endpoint = "admin_advanced_results.student_form"
    target = url_for(endpoint, student_id=student_id) if student_id else url_for(endpoint)
    return redirect(target, code=307 if request.method == "POST" else 302)


@admin_bp.route("/students/<int:student_id>/delete", methods=["POST"])
def delete_student(student_id):
    return redirect(url_for("admin_advanced_results.delete_student", student_id=student_id), code=307)


@admin_bp.route("/students/<int:student_id>/toggle-lock", methods=["POST"])
def toggle_student_lock(student_id):
    return redirect(url_for("admin_advanced_results.toggle_student_lock", student_id=student_id), code=307)


@admin_bp.route("/students/import", methods=["POST"])
def import_students():
    return redirect(url_for("admin_advanced_results.import_students"), code=307)


@admin_bp.route("/students/import/confirm", methods=["POST"])
def confirm_student_import():
    return redirect(url_for("admin_advanced_results.confirm_student_import"), code=307)


@admin_bp.route("/students/import/template")
def student_import_template():
    return redirect(url_for("admin_advanced_results.student_import_template"))


@admin_bp.route("/students/export")
def export_students():
    return redirect(url_for("admin_advanced_results.export_students"))


@admin_bp.route("/results")
def results():
    """Redirect to new Results dashboard - old view retired"""
    return redirect(url_for("admin_advanced_results.new_dashboard"))


@admin_bp.route("/results/save", methods=["POST"])
def save_results():
    student = db.session.get(Student, int(request.form["student_id"])) or abort_404()
    exam = db.session.get(Exam, int(request.form["exam_id"])) or abort_404()
    placement = enrollment_placement_for_student(student, exam.academic_year_id) or {}
    from .routes_advanced_results import subjects_for_scope

    subjects = subjects_for_scope(
        exam,
        level_id=placement.get("academic_level_id"),
        class_id=placement.get("academic_class_id"),
    )
    changes = []
    errors = []
    for subject in subjects:
        field_name = f"subject_{subject.id}"
        if field_name not in request.form:
            continue
        raw = request.form.get(field_name, "").strip()
        result = Result.query.filter_by(student_id=student.id, exam_id=exam.id, subject_id=subject.id).first()
        if raw == "":
            if result:
                changes.append((subject, result, None))
            continue
        max_score = resolve_subject_max_score(
            subject,
            exam=exam,
            academic_year_level_id=placement.get("academic_year_level_id"),
            academic_level_id=placement.get("academic_level_id"),
        )
        score = _validated_result_score(raw, max_score)
        if score is None:
            errors.append(subject.name)
            continue
        changes.append((subject, result, score))

    if errors:
        flash("Waxba lama kaydin. Hubi dhibcaha maaddooyinkan: %s" % ", ".join(errors[:6]), "danger")
        return redirect(url_for("admin_advanced_results.new_dashboard"))

    transitions = []
    for subject, result, score in changes:
        previous_score = result.score if result else None
        if score is None:
            db.session.delete(result)
            transitions.append({
                "student_code": student.student_code,
                "student_name": student.full_name,
                "subject": subject.name,
                "before": str(previous_score),
                "after": None,
            })
            continue
        if result is None:
            result = Result(student=student, exam=exam, subject=subject)
        result.score = score
        result.is_published = bool(request.form.get("is_published"))
        db.session.add(result)
        transitions.append({
            "student_code": student.student_code,
            "student_name": student.full_name,
            "subject": subject.name,
            "before": str(previous_score) if previous_score is not None else None,
            "after": str(score),
        })
    audit(
        "Result Publishing",
        f"Saved results for student {student.student_code} exam {exam.name}; "
        f"transitions={json.dumps(transitions, ensure_ascii=False)}",
    )
    db.session.commit()
    flash("Results saved.", "success")
    return redirect(url_for("admin_advanced_results.new_dashboard"))


@admin_bp.route("/results/<int:result_id>/delete", methods=["POST"])
def delete_result(result_id):
    result = db.session.get(Result, result_id) or abort_404()
    db.session.delete(result)
    audit("Result Publishing", f"Deleted result row {result_id}")
    db.session.commit()
    flash("Result row deleted.", "success")
    return redirect(url_for("admin_advanced_results.new_dashboard"))


@admin_bp.route("/results/<int:student_id>/<int:exam_id>/edit", methods=["GET", "POST"])
def edit_result_set(student_id, exam_id):
    student = db.session.get(Student, student_id) or abort_404()
    exam = db.session.get(Exam, exam_id) or abort_404()
    existing = {row.subject_id: row for row in Result.query.filter_by(student_id=student.id, exam_id=exam.id).all()}
    placement = enrollment_placement_for_student(student, exam.academic_year_id) or {}
    from .routes_advanced_results import subjects_for_scope

    subjects = subjects_for_scope(
        exam,
        level_id=placement.get("academic_level_id"),
        class_id=placement.get("academic_class_id"),
    )
    if request.method == "POST":
        change_log = []
        planned_changes = []
        validation_errors = []
        for subject in subjects:
            score_key = f"score_{subject.id}"
            if score_key not in request.form:
                continue
            raw = request.form.get(score_key, "").strip()
            result = existing.get(subject.id)
            if raw == "":
                if result:
                    planned_changes.append((subject, result, None))
                continue
            max_score = resolve_subject_max_score(
                subject,
                exam=exam,
                academic_year_level_id=placement.get("academic_year_level_id"),
                academic_level_id=placement.get("academic_level_id"),
            )
            score = _validated_result_score(raw, max_score)
            if score is None:
                validation_errors.append(subject.name)
                continue
            planned_changes.append((subject, result, score))

        if validation_errors:
            flash("Waxba lama kaydin. Hubi dhibcaha maaddooyinkan: %s" % ", ".join(validation_errors[:6]), "danger")
            return redirect(url_for("admin.edit_result_set", student_id=student.id, exam_id=exam.id))

        for subject, result, score in planned_changes:
            if score is None:
                db.session.delete(result)
                change_log.append(f"{subject.name}: result deleted")
                continue
            if not result:
                result = Result(student=student, exam=exam, subject_id=subject.id)
            old_score = float(result.score) if result.id and result.score is not None else None
            old_grade = result.grade_override or ""
            old_comment = result.comment or ""
            result.score = score
            grade_key = f"grade_{subject.id}"
            comment_key = f"comment_{subject.id}"
            if grade_key in request.form:
                result.grade_override = request.form.get(grade_key, "").strip() or None
            if comment_key in request.form:
                result.comment = request.form.get(comment_key, "").strip() or None
            result.is_published = bool(request.form.get(f"published_{subject.id}"))
            db.session.add(result)
            if old_score != score or old_grade != (result.grade_override or "") or old_comment != (result.comment or ""):
                change_log.append(f"{subject.name}: {old_score} -> {score}")
        audit("Result Publishing", f"Edited result set for {student.student_code} / {exam.name}: {', '.join(change_log) or 'no score changes'}")
        db.session.commit()
        flash("Result changes saved. Totals, averages, grades, and status recalculated automatically.", "success")
        return redirect(url_for("admin.edit_result_set", student_id=student.id, exam_id=exam.id))
    payload = result_payload(student, exam=exam, public_only=False)
    subject_maxima = {
        subject.id: resolve_subject_max_score(
            subject,
            exam=exam,
            academic_year_level_id=placement.get("academic_year_level_id"),
            academic_level_id=placement.get("academic_level_id"),
        )
        for subject in subjects
    }
    subject_previews = {}
    for subject in subjects:
        row = existing.get(subject.id)
        max_score = resolve_subject_max_score(
            subject,
            exam=exam,
            academic_year_level_id=placement.get("academic_year_level_id"),
            academic_level_id=placement.get("academic_level_id"),
        )
        percentage = round(float(row.score) / float(max_score) * 100, 2) if row and max_score else 0
        subject_previews[subject.id] = grade_for(percentage, exam_id=exam.id)
    return render_template(
        "admin/result_edit.html",
        student=student,
        exam=exam,
        subjects=subjects,
        existing=existing,
        subject_previews=subject_previews,
        subject_maxima=subject_maxima,
        payload=payload,
        scales=GradeScale.query.order_by(GradeScale.min_score.desc()).all(),
    )


@admin_bp.route("/results/import", methods=["POST"])
def import_results():
    return redirect(url_for("admin_advanced_results.import_results"), code=307)


@admin_bp.route("/results/import/template")
def result_import_template():
    return redirect(url_for("admin_advanced_results.result_import_template"))


@admin_bp.route("/results/export")
def export_results():
    wb = Workbook()
    ws = wb.active
    ws.title = "Results"
    ws.append(["student_id", "student_name", "exam", "subject", "score", "published"])
    for r in Result.query.join(Result.student).order_by(Student.full_name).all():
        ws.append([r.student.student_code, r.student.full_name, r.exam.name, r.subject.name, float(r.score), r.is_published])
    return workbook_response(wb, "results.xlsx")


@admin_bp.route("/reports/<int:student_id>/<int:exam_id>")
def admin_print_report(student_id, exam_id):
    student = db.session.get(Student, student_id) or abort_404()
    exam = db.session.get(Exam, exam_id) or abort_404()
    payload = result_payload(student, exam=exam, public_only=False)
    from .verification import verification_payload

    payload["verification"] = verification_payload(student, exam)
    payload["generated_at"] = datetime.now()
    from .routes_public import feedback_access_token, public_result_scope

    db.session.commit()
    return render_template(
        "print_report.html",
        result=payload,
        result_scope=public_result_scope(student, exam),
        feedback_token=feedback_access_token(student, exam),
    )


@admin_bp.route("/classes", methods=["GET", "POST"])
def classes():
    if request.method == "POST":
        cls = db.session.get(SchoolClass, int(request.form.get("id") or 0)) or SchoolClass()
        cls.name = request.form["name"].strip()
        cls.description = request.form.get("description", "").strip()
        db.session.add(cls)
        db.session.commit()
        flash("Class saved.", "success")
        return redirect(url_for("admin_advanced_results.new_dashboard"))
    return redirect(url_for("admin_advanced_results.new_dashboard"))


@admin_bp.route("/subjects", methods=["GET", "POST"])
def subjects():
    if request.method == "POST":
        subject = db.session.get(Subject, int(request.form.get("id") or 0)) or Subject()
        is_new = subject.id is None
        subject.name = request.form["name"].strip()
        # Setup no longer edits Max Score. Preserve existing ordinary values
        # and keep the legacy default for a newly-created subject.
        if request.form.get("max_score") not in (None, ""):
            subject.max_score = float(request.form["max_score"])
        elif is_new:
            subject.max_score = 100
        subject.sort_order = int(request.form.get("sort_order", 0))
        db.session.add(subject)
        db.session.commit()
        flash("Subject saved.", "success")
        return redirect(url_for("admin_advanced_results.new_setup"))
    return redirect(url_for("admin_advanced_results.new_setup"))


@admin_bp.route("/exams", methods=["GET", "POST"])
def exams():
    if request.method == "POST":
        exam = db.session.get(Exam, int(request.form.get("id") or 0)) or Exam()
        exam.name = request.form["name"].strip()
        exam.short_code = request.form.get("short_code", "").strip()
        exam.academic_year_id = int(request.form["academic_year_id"])
        exam.weight_percentage = float(request.form.get("weight_percentage", 0))
        exam.sort_order = int(request.form.get("sort_order", 0))
        exam.is_active = bool(request.form.get("is_active"))
        exam.is_published = bool(request.form.get("is_published"))
        db.session.add(exam)
        db.session.commit()
        flash("Exam saved.", "success")
        return redirect(url_for("admin_advanced_results.new_setup"))
    return redirect(url_for("admin_advanced_results.new_setup"))


@admin_bp.route("/exams/<int:row_id>/delete", methods=["POST"])
def delete_exam(row_id):
    return delete_row(Exam, row_id, "admin_advanced_results.new_setup")


@admin_bp.route("/exams/<int:row_id>/toggle", methods=["POST"])
def toggle_exam(row_id):
    exam = db.session.get(Exam, row_id) or abort_404()
    exam.is_published = not exam.is_published
    Result.query.filter_by(exam_id=exam.id).update({"is_published": exam.is_published})
    db.session.commit()
    flash("Publish status updated.", "success")
    return redirect(url_for("admin_advanced_results.new_setup"))


@admin_bp.route("/academic-years", methods=["GET", "POST"])
def academic_years():
    if request.method == "POST":
        year = db.session.get(AcademicYear, int(request.form.get("id") or 0)) or AcademicYear()
        year.name = request.form["name"].strip()
        db.session.add(year)
        db.session.commit()
        flash("Academic year saved.", "success")
        return redirect(url_for("admin_advanced_results.new_dashboard"))
    return redirect(url_for("admin_advanced_results.new_dashboard"))


@admin_bp.route("/academic-years/<int:row_id>/current", methods=["POST"])
def switch_year(row_id):
    AcademicYear.query.update({"is_current": False})
    year = db.session.get(AcademicYear, row_id) or abort_404()
    year.is_current = True
    db.session.commit()
    flash("Current academic year switched.", "success")
    return redirect(url_for("admin_advanced_results.new_dashboard"))


@admin_bp.route("/users", methods=["GET", "POST"])
@permission_required("users")
def users():
    if request.method == "POST":
        user = db.session.get(User, int(request.form.get("id") or 0)) or User()
        user.username = request.form["username"].strip()
        user.full_name = request.form["full_name"].strip()
        user.role = request.form["role"]
        user.is_active = bool(request.form.get("is_active"))
        photo = request.files.get("photo")
        if photo and photo.filename:
            if not allowed_file(photo.filename, ALLOWED_PHOTOS):
                flash("Admin photo must be JPG, PNG, or WEBP.", "danger")
                return redirect(url_for("admin.users"))
            photo_url = upload_image(photo, "school/admins")
            user.photo_path = photo_url
        password = request.form.get("password", "")
        if password:
            valid_password, password_error = validate_admin_password(password)
            if not valid_password:
                flash(password_error, "danger")
                return redirect(url_for("admin.users"))
            user.set_password(password)
        elif not user.id:
            flash("Password is required for new users.", "danger")
            return redirect(url_for("admin.users"))
        db.session.add(user)
        db.session.flush()
        posted_permissions = request.form.getlist("permissions")
        user.set_permissions(posted_permissions)
        audit("Admin Updates", f"Saved admin {user.username}")
        audit("Permission Changes", f"Updated permissions for {user.username}: {', '.join(posted_permissions)}")
        db.session.commit()
        flash("User saved.", "success")
        return redirect(url_for("admin.users"))
    return render_template("admin/users.html", rows=User.query.order_by(User.username).all(), permissions=PERMISSIONS)


@admin_bp.route("/users/<int:row_id>/reset", methods=["POST"])
@permission_required("users")
def reset_user_password(row_id):
    user = db.session.get(User, row_id) or abort_404()
    password = request.form.get("password", "")
    valid_password, password_error = validate_admin_password(password)
    if not valid_password:
        flash(password_error, "danger")
    else:
        user.set_password(password)
        audit("Admin Updates", f"Reset password for {user.username}")
        db.session.commit()
        flash("Password reset.", "success")
    return redirect(url_for("admin.users"))


@admin_bp.route("/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        editable_keys = [
            "school_name",
            "school_name_ar",
            "school_name_so",
            "school_address",
            "school_phone",
            "school_email",
            "school_website",
            "school_motto",
            "principal_name",
            "school_footer",
            "teacher_analytics_low_average_pct",
            "teacher_analytics_low_pass_rate_pct",
            "teacher_analytics_missing_results_pct",
            "teacher_portal_default_exam_id",
            "dashboard_title",
            "dashboard_subtitle",
            "dashboard_theme",
            "primary_color",
            "secondary_color",
            "sidebar_color",
            "visible_cards",
            "homepage_widgets",
            "search_footer_text",
            "search_footer_font_size",
            "search_footer_font_weight",
            "search_footer_text_color",
            "search_footer_background_color",
            "search_footer_border_color",
            "search_footer_visibility",
            "typography_page_title_size",
            "typography_subtitle_size",
            "typography_input_label_size",
            "typography_input_placeholder_size",
            "typography_button_size",
            "typography_footer_size",
            "typography_copyright_size",
            "typography_student_info_size",
            "typography_dashboard_heading_size",
            "typography_table_text_size",
            "default_language",
            "whatsapp_url",
            "facebook_url",
            "school_tiktok_url",
            "instagram_url",
            "telegram_url",
            "twitter_url",
            "email_url",
            "call_url",
            "maps_url",
            "owner_name",
            "owner_tagline",
            "owner_phone",
            "owner_whatsapp_url",
            "owner_facebook_url",
            "owner_tiktok_url",
            "enable_phone_verification",
            "report_header_style",
            "report_footer_text",
            "report_primary_color",
            "report_accent_color",
            "report_font_family",
            "report_border_style",
            "report_background",
            "report_watermark",
            "report_logo_position",
            "report_qr_position",
            "report_photo_position",
            "report_signature_position",
            "report_comment_box",
            "report_table_style",
            "principal_comment",
            "student_photo_shape",
            "student_photo_size",
            "student_photo_border",
            "student_photo_shadow",
            "attendance_color_present",
            "attendance_color_absent",
            "attendance_color_late",
            "attendance_color_excused",
            "attendance_color_medical_leave",
            "attendance_color_blocked",
            "attendance_icon_present",
            "attendance_icon_absent",
            "attendance_icon_late",
            "attendance_icon_excused",
            "attendance_icon_medical_leave",
            "attendance_icon_blocked",
            "result_page_primary_color",
            "result_page_accent_color",
            "result_dashboard_primary_color",
            "result_dashboard_secondary_color",
            "result_dashboard_accent_color",
            "result_dashboard_background_color",
            "result_dashboard_card_color",
            "result_dashboard_button_color",
            "result_dashboard_header_color",
            "result_dashboard_footer_color",
            "result_dashboard_table_header_color",
            "result_dashboard_text_color",
            "result_dashboard_muted_text_color",
            "result_dashboard_font_family",
            "result_dashboard_base_font_size",
            "result_dashboard_font_weight",
            "result_dashboard_line_height",
            "result_dashboard_border_radius",
            "result_dashboard_card_spacing",
            "result_dashboard_shadow",
            "result_dashboard_padding",
            "result_dashboard_margin",
            "result_dashboard_show_student_photo",
            "result_dashboard_show_school_logo",
            "result_dashboard_show_qr",
            "result_dashboard_show_sidebar",
            "result_dashboard_show_grade_scale",
            "result_dashboard_show_performance",
            "result_dashboard_show_teacher_remarks",
            "result_dashboard_show_summary",
            "result_dashboard_show_footer",
            "result_dashboard_show_social_icons",
            "result_dashboard_show_download_button",
            "result_dashboard_show_print_button",
            "result_dashboard_show_share_button",
            "result_dashboard_show_top10_button",
            "result_sidebar_theme",
            "result_sidebar_student_name_size",
            "result_sidebar_student_name_weight",
            "result_sidebar_label_size",
            "result_sidebar_value_size",
            "result_sidebar_title_size",
            "result_sidebar_school_name_size",
            "result_sidebar_school_motto_size",
            "result_sidebar_photo_border_width",
            "result_sidebar_photo_border_color",
            "result_sidebar_photo_border_style",
            "result_sidebar_photo_border_radius",
            "result_sidebar_photo_width",
            "result_sidebar_photo_height",
            "result_sidebar_photo_object_fit",
            "result_sidebar_photo_object_position",
            "result_sidebar_photo_shadow",
            "result_sidebar_label_color",
            "result_sidebar_label_font_weight",
            "result_sidebar_label_letter_spacing",
            "result_sidebar_label_text_transform",
            "result_sidebar_value_color",
            "result_sidebar_value_weight",
            "result_sidebar_show_student_photo",
            "result_sidebar_show_school_logo",
            "result_sidebar_show_overlay_logo",
            "result_sidebar_show_student_name",
            "result_sidebar_show_student_class",
            "result_sidebar_show_parent_name",
            "result_sidebar_show_student_id",
            "result_sidebar_show_exam_name",
            "result_sidebar_show_download_date",
            "result_sidebar_show_percentage",
            "result_sidebar_show_school_name",
            "result_sidebar_show_school_motto",
            "result_table_style",
            "result_card_style",
            "result_button_style",
            "result_icon_style",
            "result_online_title_primary",
            "result_online_title_accent",
            "result_online_quote",
            "result_label_mother_name",
            "result_label_student_id",
            "result_label_student_class",
            "result_label_exam_type",
            "result_label_date_issued",
            "result_label_subject_percentage",
            "result_academic_summary_title",
            "result_teacher_remarks_title",
            "result_footer_owner",
            "download_datetime_format",
            "print_brand_code",
            "print_report_title",
            "print_exam_banner_text",
            "print_subtitle",
            "print_student_heading",
            "print_marks_heading",
            "print_qr_label",
            "print_comments_heading",
            "print_signature_title",
            "print_signature_subtitle",
            "print_footer_owner",
            "print_layout_header_color",
            "print_layout_banner_color",
            "print_layout_banner_accent",
            "print_layout_table_header_color",
            "print_layout_border_color",
            "print_layout_background_color",
            "print_layout_text_color",
            "print_layout_font_family",
            "print_layout_font_size",
            "print_layout_font_weight",
            "print_layout_margin",
            "print_layout_padding",
            "print_layout_radius",
            "print_layout_shadow",
            "print_layout_table_row_height",
            "print_layout_table_font_size",
            "print_layout_page_spacing",
            "print_show_school_logo",
            "print_show_school_name",
            "print_show_academic_year_badge",
            "print_show_exam_banner",
            "print_show_student_photo",
            "print_show_qr_code",
            "print_show_download_date",
            "print_show_teacher_signature",
            "print_show_principal_signature",
            "print_show_footer",
            "print_show_watermark",
            "verify_page_enabled",
            "verify_page_title",
            "verify_page_subtitle",
            "verify_page_footer_text",
            "verify_page_copyright_text",
            "verify_success_message",
            "verify_badge_style",
            "verify_theme",
            "verify_school_motto",
            "verify_primary_color",
            "verify_secondary_color",
            "verify_accent_color",
            "verify_background_color",
            "verify_card_color",
            "verify_success_color",
            "verify_text_color",
            "verify_muted_text_color",
            "verify_button_color",
            "verify_border_color",
            "verify_icon_color",
            "verify_font_family",
            "verify_font_size",
            "verify_font_weight",
            "verify_card_radius",
            "verify_card_shadow",
            "verify_spacing",
            "verify_page_width",
            "verify_section_order",
            "verify_show_student_photo",
            "verify_show_school_logo",
            "verify_show_badge",
            "verify_show_digital_seal",
            "verify_show_result_summary",
            "verify_show_details",
            "verify_show_footer",
            "verify_fields_student_name",
            "verify_fields_student_id",
            "verify_fields_class",
            "verify_fields_exam",
            "verify_fields_academic_year",
            "verify_fields_total_marks",
            "verify_fields_percentage",
            "verify_fields_grade",
            "verify_fields_rank",
            "verify_fields_status",
            "verify_message",
            "verify_badge_text",
            "verify_status_text",
            "verify_id_prefix",
            "verify_footer_heading",
            "verify_animation_success",
            "verify_animation_loading",
            "verify_design_preset",
            "verify_animation_fade",
            "verify_animation_zoom",
            "verify_animation_slide",
            "verify_animation_bounce",
            "verify_animation_ripple",
            "verify_animation_glow",
            "verify_custom_css",
            "verify_custom_js",
            "verify_id_header_primary",
            "verify_id_header_secondary",
            "verify_id_badge_primary",
            "verify_id_badge_secondary",
            "verify_id_logo_size",
            "verify_id_header_padding",
            "verify_id_photo_size",
            "verify_id_photo_border_width",
            "verify_id_photo_border_color",
            "verify_id_photo_radius",
            "verify_id_card_radius",
            "verify_id_card_padding",
            "verify_id_card_spacing",
            "verify_id_stamp_size",
            "verify_id_stamp_color",
            "verify_id_status_color",
            "verify_id_status_dark",
            "verify_id_badge_radius",
            "verify_id_badge_animation",
            "verify_id_glass_effect",
            "verify_id_show_watermark",
            "verify_id_photo_shadow",
            "verify_id_show_header",
            "verify_id_show_badge",
            "verify_id_show_status_card",
            "verify_id_show_verification_area",
            "verify_id_show_footer",
            "verify_id_show_icons",
            "verify_id_show_background_decorations",
            "verify_id_show_logo",
            "verify_id_show_photo",
            "verify_id_show_student_name",
            "verify_id_show_student_id",
            "verify_id_show_mother_name",
            "verify_id_show_class",
            "verify_id_show_section",
            "verify_id_show_academic_year",
            "verify_id_show_exam_type",
            "verify_id_show_issue_date",
            "verify_id_show_expiry_date",
            "verify_id_show_stamp",
            "verify_id_show_verification_code",
            "verify_id_show_date_time",
            "verify_id_font_family",
            "verify_id_font_size",
            "verify_id_font_weight",
            "verify_id_text_color",
            "verify_id_letter_spacing",
            "verify_id_line_height",
            "verify_id_text_align",
            "verify_id_header_font_size",
            "verify_id_name_font_size",
            "verify_id_label_font_size",
            "verify_id_value_font_size",
            "verify_id_bg_color",
            "verify_id_card_bg",
            "verify_id_border_color",
            "verify_id_footer_bg",
            "verify_id_footer_text_color",
            "verify_id_badge_text_color",
            "verify_id_status_text_color",
            "verify_id_shadow_color",
            "verify_id_template_style",
        ]
        configured_default_exam_id = ""
        raw_default_exam_id = (request.form.get("teacher_portal_default_exam_id") or "").strip()
        if raw_default_exam_id:
            try:
                candidate_exam_id = int(raw_default_exam_id)
            except (TypeError, ValueError):
                candidate_exam_id = None
            if candidate_exam_id and Exam.query.filter_by(id=candidate_exam_id, is_active=True).first():
                configured_default_exam_id = str(candidate_exam_id)
        for key in editable_keys:
            setting = db.session.get(Setting, key) or Setting(key=key)
            setting.value = (
                configured_default_exam_id
                if key == "teacher_portal_default_exam_id"
                else request.form.get(key, "").strip()
            )
            db.session.add(setting)
        upload_fields = {
            "logo": "logo_path",
            "admin_logo": "admin_logo_path",
            "owner_logo": "owner_logo_path",
            "dashboard_background": "dashboard_background",
            "principal_signature": "principal_signature_path",
            "vice_principal_signature": "vice_principal_signature_path",
            "exam_officer_signature": "exam_officer_signature_path",
            "school_stamp": "school_stamp_path",
            "login_background_image": "login_background_path",
            "result_dashboard_background_image": "result_dashboard_background_image",
            "result_dashboard_default_avatar": "result_dashboard_default_avatar",
            "result_dashboard_footer_logo": "result_dashboard_footer_logo",
            "print_background_image": "print_background_image",
            "print_watermark_image": "print_watermark_image",
            "print_footer_logo": "print_footer_logo",
            "verify_background_image": "verify_background_image",
            "verify_default_student_photo": "verify_default_student_photo",
            "footer_logo": "footer_logo_path",
        }
        for field_name, setting_key in upload_fields.items():
            upload = request.files.get(field_name)
            if not upload or not upload.filename:
                continue
            if not allowed_file(upload.filename, ALLOWED_PHOTOS):
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return jsonify({"success": False, "message": "Uploaded images must be JPG, PNG, or WEBP."}), 400
                flash("Uploaded images must be JPG, PNG, or WEBP.", "danger")
                return redirect(url_for("admin.settings"))
            image_url = upload_image(upload, "school/settings")
            setting = db.session.get(Setting, setting_key) or Setting(key=setting_key)
            setting.value = image_url
            db.session.add(setting)
        music_upload = request.files.get("top10_tunnel_background_music")
        if music_upload and music_upload.filename:
            if not allowed_file(music_upload.filename, ALLOWED_AUDIO):
                message = "Tunnel background music must be an MP3 or WAV file."
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return jsonify({"success": False, "message": message}), 400
                flash(message, "danger")
                return redirect(url_for("admin.settings"))
            music_upload.stream.seek(0, 2)
            music_size = music_upload.stream.tell()
            music_upload.stream.seek(0)
            if music_size > 10 * 1024 * 1024:
                message = "Tunnel background music must be 10 MB or smaller."
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return jsonify({"success": False, "message": message}), 400
                flash(message, "danger")
                return redirect(url_for("admin.settings"))
            music_url = upload_image(music_upload, "school/top10-tunnel")
            setting = db.session.get(Setting, "top10_tunnel_music_path") or Setting(key="top10_tunnel_music_path")
            previous_music_url = setting.value
            setting.value = music_url
            db.session.add(setting)
            library_setting = db.session.get(Setting, "top10_tunnel_music_tracks") or Setting(key="top10_tunnel_music_tracks")
            tracks = _top10_tunnel_tracks(library_setting.value)
            # Preserve an old single-track setup when the library is introduced.
            if not tracks and previous_music_url and previous_music_url != music_url:
                tracks.append({"url": previous_music_url, "name": "Existing custom track", "uploaded_at": ""})
            tracks.append({
                "url": music_url,
                "name": secure_filename(music_upload.filename) or "Tunnel music",
                "uploaded_at": datetime.now().strftime("%B %d, %Y %H:%M"),
            })
            # Retain a deliberate, ordered library without unbounded settings data.
            library_setting.value = json.dumps(tracks[-10:])
            db.session.add(library_setting)
        for subject in Subject.query.order_by(Subject.name).all():
            field_name = f"subject_icon_{subject.id}"
            upload = request.files.get(field_name)
            if not upload or not upload.filename:
                continue
            if not allowed_file(upload.filename, ALLOWED_PHOTOS):
                if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                    return jsonify({"success": False, "message": "Uploaded subject icons must be JPG, PNG, or WEBP."}), 400
                flash("Uploaded subject icons must be JPG, PNG, or WEBP.", "danger")
                return redirect(url_for("admin.settings"))
            image_url = upload_image(upload, "school/subjects")
            setting_key = f"subject_icon_{slug(subject.name)}"
            setting = db.session.get(Setting, setting_key) or Setting(key=setting_key)
            setting.value = image_url
            db.session.add(setting)
        # NOTE: Grade Management (GradeScale) is saved by its own dedicated
        # route. It must NEVER be written here — the settings form does not
        # contain grade fields, so any attempt to read them from request.form
        # would silently corrupt every grade record (is_pass → False,
        # is_active → False, etc.) on every Admin Settings save.

        audit("Settings Changes", "Updated system settings")
        db.session.commit()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"success": True, "message": "Settings saved."})
        flash("Settings saved.", "success")
        return redirect(url_for("admin.settings"))
    current_settings = get_settings()
    teacher_default_exams = (
        Exam.query
        .join(AcademicYear, Exam.academic_year_id == AcademicYear.id)
        .filter(Exam.is_active.is_(True))
        .order_by(
            AcademicYear.is_current.desc(),
            AcademicYear.name.desc(),
            Exam.created_at.desc(),
            Exam.id.desc(),
        )
        .all()
    )
    return render_template(
        "admin/settings.html",
        settings=current_settings,
        teacher_default_exams=teacher_default_exams,
        top10_tunnel_tracks=_top10_tunnel_tracks(current_settings.get("top10_tunnel_music_tracks")),
        scales=GradeScale.query.order_by(GradeScale.sort_order.asc(), GradeScale.min_score.desc()).all(),
        subjects=Subject.query.order_by(Subject.name).all(),
        slug=slug,
    )


@admin_bp.route("/settings/student-results-portal", methods=["POST"])
@permission_required("system_settings")
def update_student_results_portal_visibility():
    """Show or hide published results for one or both school shifts."""
    enabled = (request.form.get("enabled") or "").strip().lower()
    if enabled not in {"on", "off"}:
        abort(400)

    shift_scope = (request.form.get("shift_scope") or "both").strip().lower()
    if shift_scope not in {"morning", "afternoon", "both"}:
        abort(400)

    settings = get_settings()
    current_states = result_portal_shift_states(settings)
    selected_shifts = ("morning", "afternoon") if shift_scope == "both" else (shift_scope,)
    next_states = dict(current_states)
    for shift in selected_shifts:
        next_states[shift] = enabled == "on"

    # Persist both effective states whenever a scoped change is made. This
    # prevents the legacy global fallback from reopening the unselected shift.
    for shift, is_open in next_states.items():
        setting_key = f"student_results_portal_enabled_{shift}"
        setting = db.session.get(Setting, setting_key) or Setting(key=setting_key)
        setting.value = "on" if is_open else "off"
        db.session.add(setting)

    global_setting = db.session.get(Setting, "student_results_portal_enabled") or Setting(
        key="student_results_portal_enabled"
    )
    old_global_value = (global_setting.value or "on").strip().lower() or "on"
    global_setting.value = "on" if any(next_states.values()) else "off"
    db.session.add(global_setting)
    audit(
        "Student Results Portal Visibility",
        f"Student-facing results scope={shift_scope} changed from {old_global_value} to {enabled}; states={next_states}.",
    )
    db.session.commit()
    cached_settings = getattr(g, "_sultaan_settings", None)
    if cached_settings is not None:
        cached_settings["student_results_portal_enabled"] = global_setting.value
        for shift, is_open in next_states.items():
            cached_settings[f"student_results_portal_enabled_{shift}"] = "on" if is_open else "off"
    scope_label = {
        "morning": "Gelinka Hore",
        "afternoon": "Gelinka Dambe",
        "both": "Labada gelin",
    }[shift_scope]
    flash(
        f"Natiijooyinka {scope_label} waa la fasaxay." if enabled == "on"
        else f"Natiijooyinka {scope_label} waa la xidhay.",
        "success",
    )
    return redirect(url_for("admin_advanced_results.results_settings"))


@admin_bp.route("/settings/student-results-announcement", methods=["POST"])
@permission_required("system_settings")
def update_student_results_announcement():
    raw_value = (request.form.get("announcement_at_eat") or "").strip()
    if raw_value:
        try:
            announcement_at = datetime.strptime(raw_value, "%Y-%m-%dT%H:%M")
        except ValueError:
            flash("Geli taariikh iyo saacad sax ah oo ku salaysan waqtiga EAT.", "error")
            return redirect(url_for("admin_advanced_results.results_settings"))
        new_value = announcement_at.strftime("%Y-%m-%dT%H:%M")
    else:
        new_value = ""

    setting_key = "student_results_announcement_at_eat"
    setting = db.session.get(Setting, setting_key)
    old_value = (setting.value if setting else "") or ""
    if old_value == new_value:
        flash("Waqtiga shaacinta wax isbeddel ah laguma samayn.", "info")
        return redirect(url_for("admin_advanced_results.results_settings"))

    setting = setting or Setting(key=setting_key)
    setting.value = new_value
    db.session.add(setting)
    audit(
        "Student Results Announcement Time",
        f"Announcement time changed from {old_value or 'not set'} to {new_value or 'not set'} EAT.",
    )
    db.session.commit()
    cached_settings = getattr(g, "_sultaan_settings", None)
    if cached_settings is not None:
        cached_settings[setting_key] = new_value
    flash(
        "Waqtiga shaacinta natiijooyinka waa la kaydiyey." if new_value else "Waqtiga shaacinta natiijooyinka waa la tirtiray.",
        "success",
    )
    return redirect(url_for("admin_advanced_results.results_settings"))


@admin_bp.route("/settings/top10-tunnel-music/reset", methods=["POST"])
@permission_required("settings")
def reset_top10_tunnel_music():
    """Revert the public tunnel to the bundled default music track."""
    setting = db.session.get(Setting, "top10_tunnel_music_path") or Setting(key="top10_tunnel_music_path")
    setting.value = ""
    db.session.add(setting)
    # Also clear the tracks library so the tunnel stops reading uploaded tracks
    library_setting = db.session.get(Setting, "top10_tunnel_music_tracks") or Setting(key="top10_tunnel_music_tracks")
    library_setting.value = "[]"
    db.session.add(library_setting)
    audit("Tunnel Music Reset", "Restored the default Top 10 tunnel background music")
    db.session.commit()
    return jsonify(success=True, message="Default tunnel music restored.")


@admin_bp.route("/settings/top10-tunnel-music/delete-track", methods=["POST"])
@permission_required("settings")
def delete_top10_tunnel_track():
    """Permanently remove an uploaded track from the tunnel music library."""
    track_url = request.json.get("url", "").strip() if request.is_json else ""
    if not track_url:
        return jsonify(success=False, message="No track URL provided."), 400

    library_setting = db.session.get(Setting, "top10_tunnel_music_tracks") or Setting(key="top10_tunnel_music_tracks")
    tracks = _top10_tunnel_tracks(library_setting.value)
    original_count = len(tracks)
    tracks = [t for t in tracks if t["url"] != track_url]
    if len(tracks) == original_count:
        return jsonify(success=False, message="Track not found in library."), 404

    library_setting.value = json.dumps(tracks)
    db.session.add(library_setting)

    # If the deleted track was the active one, clear the active path
    path_setting = db.session.get(Setting, "top10_tunnel_music_path") or Setting(key="top10_tunnel_music_path")
    if path_setting.value == track_url:
        path_setting.value = tracks[-1]["url"] if tracks else ""
        db.session.add(path_setting)

    # Try to delete from Cloudinary storage
    try:
        import cloudinary
        import cloudinary.uploader
        from flask import current_app
        if current_app.config.get("CLOUDINARY_CLOUD_NAME"):
            cloudinary.config(
                cloud_name=current_app.config["CLOUDINARY_CLOUD_NAME"],
                api_key=current_app.config["CLOUDINARY_API_KEY"],
                api_secret=current_app.config["CLOUDINARY_API_SECRET"],
                secure=True,
            )
            # Extract public_id from the Cloudinary URL
            # URL format: https://res.cloudinary.com/<cloud>/video/upload/v.../folder/filename.ext
            parts = track_url.split("/upload/")
            if len(parts) == 2:
                public_id = parts[1].rsplit(".", 1)[0]  # Remove file extension
                if "/" in public_id:
                    public_id = "/".join(public_id.split("/")[1:])  # Remove version segment
                cloudinary.uploader.destroy(public_id, resource_type="video")
    except Exception:
        pass  # Best-effort deletion from storage; track is already removed from library

    audit("Tunnel Music Track Deleted", f"Removed track from library: {track_url}")
    db.session.commit()
    return jsonify(success=True, message="Track permanently deleted.")


LOADER_DESIGN_IDS = (20, 36, 38, 42)
LOADER_LOCKED_DESIGN_ID = 42
LOADER_DELETABLE_DESIGN_IDS = frozenset({20, 36, 38})


def _normalise_loader_configuration(settings):
    """Keep persisted loader preferences inside the supported four-design catalog."""
    try:
        deleted = {int(item) for item in json.loads(settings.get("admin_loader_deleted_designs") or "[]")}
    except (TypeError, ValueError, json.JSONDecodeError):
        deleted = set()
    try:
        pool = {int(item) for item in json.loads(settings.get("admin_loader_rotation_pool") or "[]")}
    except (TypeError, ValueError, json.JSONDecodeError):
        pool = set()

    # Sultan Royal Badge is the durable fallback and can never be removed.
    deleted &= LOADER_DELETABLE_DESIGN_IDS
    available = [design_id for design_id in LOADER_DESIGN_IDS if design_id not in deleted]
    requested_active = str(settings.get("admin_loader_design") or "").strip()
    active = int(requested_active) if requested_active.isdigit() else LOADER_LOCKED_DESIGN_ID
    if active not in available:
        active = LOADER_LOCKED_DESIGN_ID
    pool = [design_id for design_id in LOADER_DESIGN_IDS if design_id in pool and design_id in available]

    return {
        "active": active,
        "available": available,
        "deleted": sorted(deleted),
        "pool": pool,
    }


@admin_bp.route("/loading-animations")
@permission_required("settings")
def loading_animations():
    """Manage the global loader without coupling it to the general Settings form."""
    settings = get_settings()
    config = _normalise_loader_configuration(settings)
    # Retire the legacy 42-design catalog the first time its settings page is opened.
    # Settings remain key/value records, so this is compatible with existing databases.
    normalised_values = {
        "admin_loader_design": str(config["active"]),
        "admin_loader_rotation_pool": json.dumps(config["pool"]),
        "admin_loader_deleted_designs": json.dumps(config["deleted"]),
    }
    if any(settings.get(key) != value for key, value in normalised_values.items()):
        for key, value in normalised_values.items():
            setting = db.session.get(Setting, key) or Setting(key=key)
            setting.value = value
            db.session.add(setting)
        db.session.commit()
    return render_template(
        "admin/loading_animations.html",
        available_designs=config["available"],
        active_design=str(config["active"]),
        rotation_enabled=settings.get("admin_loader_rotation_enabled") == "on",
        rotation_pool=config["pool"],
        deleted_designs=config["deleted"],
    )


@admin_bp.route("/loading-animations/autosave", methods=["POST"])
@permission_required("settings")
def autosave_loading_animations():
    """Persist loader selection, rotation pool and removals atomically."""
    payload = request.get_json(silent=True) or request.form
    try:
        deleted = sorted({int(item) for item in payload.get("deleted_designs", [])}) if isinstance(payload.get("deleted_designs"), list) else sorted({int(item) for item in json.loads(payload.get("deleted_designs", "[]"))})
        pool = sorted({int(item) for item in payload.get("rotation_pool", [])}) if isinstance(payload.get("rotation_pool"), list) else sorted({int(item) for item in json.loads(payload.get("rotation_pool", "[]"))})
    except (TypeError, ValueError, json.JSONDecodeError):
        return jsonify({"success": False, "message": "Invalid loading animation selection."}), 400

    valid = set(LOADER_DESIGN_IDS)
    if not set(deleted).issubset(valid) or not set(pool).issubset(valid):
        return jsonify({"success": False, "message": "Invalid loading animation design."}), 400

    if LOADER_LOCKED_DESIGN_ID in deleted:
        return jsonify({"success": False, "message": "Sultan Royal Badge is the protected default and cannot be removed."}), 400

    deleted = sorted(set(deleted) & LOADER_DELETABLE_DESIGN_IDS)
    available = valid - set(deleted)
    if not available:
        return jsonify({"success": False, "message": "At least one loading animation must remain available."}), 400

    rotation_enabled = str(payload.get("rotation_enabled", "off")) == "on"
    pool = [design_id for design_id in pool if design_id in available]
    requested_active = str(payload.get("active_design", "")).strip()
    active_design = int(requested_active) if requested_active.isdigit() else LOADER_LOCKED_DESIGN_ID
    if active_design not in available:
        active_design = LOADER_LOCKED_DESIGN_ID
    if rotation_enabled and not pool:
        pool = [active_design]

    values = {
        "admin_loader_design": str(active_design),
        "admin_loader_rotation_enabled": "on" if rotation_enabled else "off",
        "admin_loader_rotation_pool": json.dumps(pool),
        "admin_loader_deleted_designs": json.dumps(deleted),
    }
    for key, value in values.items():
        setting = db.session.get(Setting, key) or Setting(key=key)
        setting.value = value
        db.session.add(setting)
    audit("Loading Animation Settings", "Updated global loading animation configuration")
    db.session.commit()
    return jsonify({"success": True, "message": "Loading animation saved.", "config": values})




def _result_success_overlay_setting(key, value):
    setting = db.session.get(Setting, key) or Setting(key=key)
    setting.value = str(value)
    db.session.add(setting)
    return setting


def _non_final_overlay_copy_is_safe(template_key, title, subtitle):
    if template_key == "final":
        return True
    copy = f"{title} {subtitle}".casefold()
    return not any(marker in copy for marker in PROMOTION_COPY_MARKERS)


@admin_bp.route("/result-success-overlay")
@permission_required("results")
def result_success_overlay_settings():
    """Manage persistent result-success overlay copy and behavior."""
    settings = get_settings()
    overlay_settings = get_result_success_overlay_settings(settings)
    templates = []
    for template_key in RESULT_SUCCESS_TEMPLATE_ORDER:
        defaults = RESULT_SUCCESS_TEMPLATE_DEFAULTS[template_key]
        copy = result_success_template_copy(template_key, settings)
        templates.append({
            "key": template_key,
            "name": defaults["name"],
            "title": copy["title"],
            "subtitle": copy["subtitle"],
            "title_override": str(settings.get(f"result_success_overlay_{template_key}_title") or "").strip(),
            "subtitle_override": str(settings.get(f"result_success_overlay_{template_key}_subtitle") or "").strip(),
            "is_active": overlay_settings["active_template"] == template_key,
        })
    return render_template(
        "admin/result_success_overlay_settings.html",
        templates=templates,
        overlay_settings=overlay_settings,
        template_defaults=RESULT_SUCCESS_TEMPLATE_DEFAULTS,
        shared_labels=result_success_overlay_labels(settings),
        shared_label_defaults=RESULT_SUCCESS_OVERLAY_LABEL_DEFAULTS,
        preview_tiers={str(position): result_success_position_tier(position, settings) for position in range(1, 22)},
    )


@admin_bp.route("/result-success-overlay/template/<string:template_key>", methods=["POST"])
@permission_required("results")
def update_result_success_overlay_template(template_key):
    if template_key not in RESULT_SUCCESS_TEMPLATE_DEFAULTS:
        return _result_success_overlay_response(False, "Unknown exam template.", 404)

    title = (request.form.get("title") or "").strip()
    subtitle = (request.form.get("subtitle") or "").strip()
    if len(title) > 180 or len(subtitle) > 280:
        return _result_success_overlay_response(False, "Overlay title or subtitle is too long.", 400)
    if not _non_final_overlay_copy_is_safe(template_key, title, subtitle):
        return _result_success_overlay_response(
            False,
            "Promotion wording is reserved for the Final exam template.",
            400,
        )

    settings = get_settings()
    old_title = str(settings.get(f"result_success_overlay_{template_key}_title") or "")
    old_subtitle = str(settings.get(f"result_success_overlay_{template_key}_subtitle") or "")
    _result_success_overlay_setting(f"result_success_overlay_{template_key}_title", title)
    _result_success_overlay_setting(f"result_success_overlay_{template_key}_subtitle", subtitle)
    audit(
        "Result Success Overlay Copy Updated",
        f"Template {template_key}: title {old_title!r} -> {title!r}; subtitle {old_subtitle!r} -> {subtitle!r}",
    )
    db.session.commit()
    resolved_copy = result_success_template_copy(template_key, get_settings())
    return _result_success_overlay_response(True, "Template copy saved.", template_key=template_key, copy=resolved_copy)


@admin_bp.route("/result-success-overlay/labels", methods=["POST"])
@permission_required("results")
def update_result_success_overlay_labels():
    settings = get_settings()
    changes = []
    for key, default in RESULT_SUCCESS_OVERLAY_LABEL_DEFAULTS.items():
        value = (request.form.get(key) or "").strip()
        if len(value) > 90:
            return _result_success_overlay_response(False, "Shared overlay labels must be 90 characters or fewer.", 400)
        resolved_value = value or default
        setting_key = f"result_success_overlay_label_{key}"
        previous = str(settings.get(setting_key) or "")
        if previous != resolved_value:
            _result_success_overlay_setting(setting_key, resolved_value)
            changes.append(f"{key}: {previous!r} -> {resolved_value!r}")
    if changes:
        audit("Result Success Overlay Labels Updated", "; ".join(changes))
        db.session.commit()
    return _result_success_overlay_response(
        True,
        "Shared overlay labels saved.",
        labels=result_success_overlay_labels(get_settings()),
    )


@admin_bp.route("/result-success-overlay/activate", methods=["POST"])
@permission_required("results")
def activate_result_success_overlay_template():
    template_key = (request.form.get("template_key") or "").strip().casefold()
    if template_key not in RESULT_SUCCESS_TEMPLATE_DEFAULTS:
        return _result_success_overlay_response(False, "Choose a valid exam template.", 400)

    settings = get_settings()
    old_template = str(settings.get("result_success_overlay_active_template") or "m1")
    _result_success_overlay_setting("result_success_overlay_active_template", template_key)
    audit(
        "Result Success Overlay Template Activated",
        f"Active template {old_template!r} -> {template_key!r}",
    )
    db.session.commit()
    return _result_success_overlay_response(True, "Active exam template updated.", active_template=template_key)


@admin_bp.route("/result-success-overlay/timing", methods=["POST"])
@permission_required("results")
def update_result_success_overlay_timing():
    try:
        duration = int(request.form.get("duration_seconds", 8))
    except (TypeError, ValueError):
        return _result_success_overlay_response(False, "Overlay duration must be a whole number.", 400)
    if not 3 <= duration <= 60:
        return _result_success_overlay_response(False, "Overlay duration must be between 3 and 60 seconds.", 400)

    show_progress = "on" if request.form.get("show_progress_bar") in {"on", "true", "1"} else "off"
    allow_close = "on" if request.form.get("allow_manual_close") in {"on", "true", "1"} else "off"
    settings = get_settings()
    previous = get_result_success_overlay_settings(settings)
    _result_success_overlay_setting("result_success_overlay_duration_seconds", duration)
    _result_success_overlay_setting("result_success_overlay_show_progress_bar", show_progress)
    _result_success_overlay_setting("result_success_overlay_allow_manual_close", allow_close)
    audit(
        "Result Success Overlay Timing Updated",
        "Timing "
        f"{previous['duration_seconds']}s -> {duration}s; progress {previous['show_progress_bar']} -> {show_progress}; "
        f"manual close {previous['allow_manual_close']} -> {allow_close}",
    )
    db.session.commit()
    return _result_success_overlay_response(
        True,
        "Overlay timing saved.",
        settings=get_result_success_overlay_settings(get_settings()),
    )


@admin_bp.route("/settings/grade-scale/<int:grade_id>/delete", methods=["POST"])
@permission_required("settings")
def delete_grade_scale(grade_id):
    # Redirect to Results Hub Grade Management (consolidated grade scale operations)
    flash("Grade Scale Management has been moved to Results → Grade Management", "info")
    return redirect(url_for("admin_advanced_results.grade_management"))


@admin_bp.route("/audit-logs")
def audit_logs():
    rows = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(500).all()
    return render_template("admin/audit_logs.html", rows=rows)


@admin_bp.route("/falcelin-cabasho")
@permission_required("settings")
def feedback_complaints():
    """Education Office inbox for result-portal feedback and complaints."""
    query = request.args.get("q", "").strip()
    class_id = request.args.get("class_id", type=int)
    status = request.args.get("status", "").strip().lower()
    complaint_type = request.args.get("type", "").strip().lower()
    sort_order = request.args.get("sort", "newest").strip().lower()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()

    feedback_query = StudentFeedback.query.join(StudentFeedback.student).order_by(StudentFeedback.created_at.desc())
    complaint_query = StudentComplaint.query.join(StudentComplaint.student).order_by(StudentComplaint.created_at.desc())
    if query:
        search = f"%{query}%"
        feedback_query = feedback_query.filter(or_(Student.full_name.ilike(search), Student.student_code.ilike(search), StudentFeedback.ref_number.ilike(search)))
        complaint_query = complaint_query.filter(or_(Student.full_name.ilike(search), Student.student_code.ilike(search), StudentComplaint.ref_number.ilike(search)))
    if complaint_type:
        complaint_query = complaint_query.filter(StudentComplaint.complaint_type == complaint_type)
    if date_from:
        try:
            parsed = datetime.strptime(date_from, "%Y-%m-%d")
            feedback_query = feedback_query.filter(StudentFeedback.created_at >= parsed)
            complaint_query = complaint_query.filter(StudentComplaint.created_at >= parsed)
        except ValueError:
            pass
    if date_to:
        try:
            parsed = datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)
            feedback_query = feedback_query.filter(StudentFeedback.created_at < parsed)
            complaint_query = complaint_query.filter(StudentComplaint.created_at < parsed)
        except ValueError:
            pass

    ordering = StudentFeedback.created_at.asc() if sort_order == "oldest" else StudentFeedback.created_at.desc()
    complaint_ordering = StudentComplaint.created_at.asc() if sort_order == "oldest" else StudentComplaint.created_at.desc()
    feedback_rows = feedback_query.order_by(ordering).all()
    complaint_rows = complaint_query.order_by(complaint_ordering).all()
    # Resolve every entry through the year-aware enrollment hierarchy before
    # filtering or building the dropdown.  The legacy AcademicClass table is
    # intentionally not used here: it contains historical rows from other
    # academic years and can therefore expose classes that are not part of the
    # current setup.
    all_entries = [*feedback_rows, *complaint_rows]
    entry_placements = {}
    class_options_by_id = {}
    for entry in all_entries:
        year_id = entry.exam.academic_year_id if entry.exam else entry.student.academic_year_id
        placement = enrollment_placement_for_student(entry.student, year_id) if year_id else None
        entry._display_placement = placement or {}
        entry_placements[(type(entry), entry.id)] = entry._display_placement
        year_class_id = (placement or {}).get("academic_year_class_id")
        if not year_class_id:
            continue
        year_class = db.session.get(AcademicYearClass, year_class_id)
        year_level = year_class.academic_year_level if year_class else None
        year = year_level.academic_year if year_level else None
        if (
            not year_class
            or not year_class.is_active
            or not year_level
            or not year_level.is_active
            or not year
        ):
            continue
        class_options_by_id[year_class.id] = {
            "id": year_class.id,
            "name": year_class.name,
            "level_name": year_level.name,
            "year_name": year.name,
            "sort_order": year_class.sort_order or 0,
            "level_sort_order": year_level.sort_order or 0,
            "year_id": year.id,
        }

    def matches_selected_class(entry):
        return (entry_placements.get((type(entry), entry.id)) or {}).get("academic_year_class_id") == class_id

    if class_id:
        feedback_rows = [entry for entry in feedback_rows if matches_selected_class(entry)]
        complaint_rows = [entry for entry in complaint_rows if matches_selected_class(entry)]
    if status == "pending":
        complaint_rows = [item for item in complaint_rows if not item.replies]
        feedback_rows = [item for item in feedback_rows if not item.replies]
    elif status == "answered":
        complaint_rows = [item for item in complaint_rows if item.replies]
        feedback_rows = [item for item in feedback_rows if item.replies]

    # Loading the authorized office inbox is the delivery event.  It does not
    # mark anything read; that is recorded only by the explicit view endpoint.
    delivered_now = datetime.utcnow()
    delivered_changed = False
    for entry in [*feedback_rows, *complaint_rows]:
        if entry.delivered_at is None:
            entry.delivered_at = delivered_now
            delivered_changed = True
    if delivered_changed:
        db.session.commit()

    # Keep one durable inbox card per student. A student can submit several
    # feedback items and complaints over time; grouping prevents a newer
    # message from hiding the older conversation from the office view while
    # preserving the existing filters and per-message actions.
    ordered_entries = sorted(
        [*feedback_rows, *complaint_rows],
        key=lambda entry: entry.created_at or datetime.min,
        reverse=sort_order != "oldest",
    )
    student_threads_by_id = {}
    for entry in ordered_entries:
        thread = student_threads_by_id.setdefault(
            entry.student_id,
            {
                "student": entry.student,
                "placement": entry._display_placement or {},
                "entries": [],
                "latest_at": entry.created_at,
            },
        )
        if not thread["placement"]:
            thread["placement"] = entry._display_placement or {}
        thread["entries"].append(
            {
                "row": entry,
                "entry_type": "complaint" if isinstance(entry, StudentComplaint) else "feedback",
                "label": "Cabasho" if isinstance(entry, StudentComplaint) else "Falcelin",
            }
        )
        if not thread["latest_at"] or (entry.created_at and entry.created_at > thread["latest_at"]):
            thread["latest_at"] = entry.created_at
    student_threads = list(student_threads_by_id.values())
    student_threads.sort(
        key=lambda thread: thread["latest_at"] or datetime.min,
        reverse=sort_order != "oldest",
    )

    classes = sorted(
        class_options_by_id.values(),
        key=lambda item: (
            item["year_id"],
            item["level_sort_order"],
            item["sort_order"],
            item["name"].casefold(),
            item["id"],
        ),
    )
    return render_template(
        "admin/feedback_complaints.html",
        feedback_rows=feedback_rows,
        complaint_rows=complaint_rows,
        student_threads=student_threads,
        student_thread_count=len(student_threads),
        classes=classes,
        filters={"q": query, "class_id": class_id, "status": status, "type": complaint_type, "sort": sort_order},
    )


@admin_bp.route("/falcelin-cabasho/delivered", methods=["POST"])
@permission_required("settings")
def mark_feedback_delivered():
    """Keep delivery state current while an authorized office inbox is open."""
    now = datetime.utcnow()
    changed = 0
    for model in (StudentFeedback, StudentComplaint):
        for entry in model.query.filter(model.delivered_at.is_(None)).all():
            entry.delivered_at = now
            changed += 1
    if changed:
        db.session.commit()
    return jsonify(ok=True, delivered=changed)


@admin_bp.route("/falcelin-cabasho/<string:entry_type>/<int:entry_id>/reply", methods=["POST"])
@permission_required("settings")
def reply_feedback_complaint(entry_type, entry_id):
    payload = request.get_json(silent=True) or request.form
    message = str(payload.get("message") or "").strip()
    office_name = str(payload.get("office_name") or "Xafiiska Waxbarashada").strip()[:150] or "Xafiiska Waxbarashada"
    if not message:
        return jsonify(ok=False, message="Fadlan qor jawaabta."), 400
    if len(message) > 5000:
        return jsonify(ok=False, message="Jawaabtu aad bay u dheertahay."), 400
    if entry_type == "complaint":
        entry = db.session.get(StudentComplaint, entry_id)
        if not entry:
            return jsonify(ok=False, message="Cabashada lama helin."), 404
        entry.replies.append(StudentComplaintReply(admin_id=current_user.id, office_name=office_name, message=message))
        entry.status = "answered"
        entry.read_by_student = False
        entry.delivered_at = entry.delivered_at or datetime.utcnow()
        entry.read_at = entry.read_at or datetime.utcnow()
        reference = entry.ref_number
    elif entry_type == "feedback":
        entry = db.session.get(StudentFeedback, entry_id)
        if not entry:
            return jsonify(ok=False, message="Falcelinta lama helin."), 404
        entry.replies.append(StudentFeedbackReply(admin_id=current_user.id, office_name=office_name, message=message))
        entry.read_by_student = False
        entry.delivered_at = entry.delivered_at or datetime.utcnow()
        entry.read_at = entry.read_at or datetime.utcnow()
        reference = entry.ref_number
    else:
        return jsonify(ok=False, message="Nooca fariinta lama aqoonsan."), 404
    audit("Falcelin/Cabasho Reply", f"Reply sent for {reference}")
    db.session.commit()
    return jsonify(ok=True, message="Jawaabta waa la diray, ardayguna wuu arki karaa.")


@admin_bp.route("/falcelin-cabasho/<string:entry_type>/<int:entry_id>/read", methods=["POST"])
@permission_required("settings")
def read_feedback_complaint(entry_type, entry_id):
    """Persist the read event when an authorized office user views a message."""
    if entry_type == "complaint":
        entry = db.session.get(StudentComplaint, entry_id)
    elif entry_type == "feedback":
        entry = db.session.get(StudentFeedback, entry_id)
    else:
        return jsonify(ok=False, message="Nooca fariinta lama aqoonsan."), 404
    if not entry:
        return jsonify(ok=False, message="Fariinta lama helin."), 404
    if entry.delivered_at is None:
        entry.delivered_at = datetime.utcnow()
    if entry.read_at is None:
        entry.read_at = datetime.utcnow()
    audit("Falcelin/Cabasho Read", f"Message viewed for {entry.ref_number}")
    db.session.commit()
    return jsonify(ok=True, status="read", read_at=entry.read_at.isoformat() + "Z")


@admin_bp.route("/falcelin-cabasho/<string:entry_type>/<int:entry_id>/delete", methods=["POST"])
@permission_required("settings")
def delete_feedback_complaint(entry_type, entry_id):
    model = StudentComplaint if entry_type == "complaint" else StudentFeedback if entry_type == "feedback" else None
    if model is None:
        return jsonify(ok=False, message="Nooca fariinta lama aqoonsan."), 400
    entry = db.session.get(model, entry_id)
    if not entry:
        return jsonify(ok=False, message="Fariinta lama helin."), 404
    reference = entry.ref_number
    db.session.delete(entry)
    audit("Falcelin/Cabasho Delete", f"Deleted {reference}")
    db.session.commit()
    return jsonify(ok=True, message="Fariinta si guul leh ayaa loo tirtiray.")


@admin_bp.route("/classes/<int:row_id>/delete", methods=["POST"])
def delete_class(row_id):
    return delete_row(SchoolClass, row_id, "admin_advanced_results.new_dashboard")


@admin_bp.route("/subjects/<int:row_id>/delete", methods=["POST"])
def delete_subject(row_id):
    return delete_row(Subject, row_id, "admin_advanced_results.new_setup")


@admin_bp.route("/academic-years/<int:row_id>/delete", methods=["POST"])
def delete_academic_year(row_id):
    return delete_row(AcademicYear, row_id, "admin_advanced_results.new_setup")


def simple_crud(model, template, fields):
    if request.method == "POST":
        row = db.session.get(model, int(request.form.get("id") or 0)) or model()
        for field in fields:
            setattr(row, field, request.form.get(field, "").strip())
        db.session.add(row)
        db.session.commit()
        flash("Saved successfully.", "success")
        return redirect(url_for(f"admin.{template}"))
    return render_template(f"admin/{template}.html", rows=model.query.order_by(model.id.desc()).all())


def delete_row(model, row_id, endpoint):
    row = db.session.get(model, row_id) or abort_404()
    if model is Exam:
        # An exam-scoped QR must never survive as an unscoped card after its
        # canonical exam is deleted; remove only cards bound to this exam.
        IdCardIssue.query.filter_by(exam_id=row_id).delete(synchronize_session=False)
    db.session.delete(row)
    audit("Admin Updates", f"Deleted {model.__name__} {row_id}")
    db.session.commit()
    flash("Deleted successfully.", "success")
    return redirect(url_for(endpoint))


def get_or_create(model, **kwargs):
    row = model.query.filter_by(**kwargs).first()
    if row:
        return row
    row = model(**kwargs)
    db.session.add(row)
    db.session.flush()
    return row


def workbook_response(workbook, filename):
    from tempfile import NamedTemporaryFile

    tmp = NamedTemporaryFile(delete=False, suffix=".xlsx")
    workbook.save(tmp.name)
    tmp.close()
    return send_file(tmp.name, as_attachment=True, download_name=filename, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def current_app_config(key):
    from flask import current_app

    return current_app.config[key]


def abort_404():
    from flask import abort

    abort(404)


# =========================
# INVIGILATOR MANAGEMENT
# =========================

@admin_bp.route("/invigilators")
def invigilators():
    """Manage Exam Invigilators"""
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "")
    role_filter = request.args.get("role", "")
    school_filter = request.args.get("school", "")
    validity_filter = request.args.get("validity", "")

    query = ExamInvigilator.query

    if q:
        query = query.filter(
            or_(
                ExamInvigilator.full_name.like(f"%{q}%"),
                ExamInvigilator.username.like(f"%{q}%"),
                ExamInvigilator.invigilator_id.like(f"%{q}%"),
                ExamInvigilator.mobile_number.like(f"%{q}%")
            )
        )

    if status_filter:
        query = query.filter(ExamInvigilator.status == status_filter)

    if role_filter:
        query = query.filter(ExamInvigilator.role == role_filter)

    if school_filter:
        query = query.filter(ExamInvigilator.school.like(f"%{school_filter}%"))

    if validity_filter:
        today = date.today()
        if validity_filter == "active":
            query = query.filter(ExamInvigilator.active_from <= today, ExamInvigilator.active_until >= today)
        elif validity_filter == "expiring_soon":
            query = query.filter(ExamInvigilator.active_until.between(today, today + timedelta(days=7)))
        elif validity_filter == "expired":
            query = query.filter(ExamInvigilator.active_until < today)

    invigilators = query.order_by(ExamInvigilator.created_at.desc()).all()

    # Statistics
    today = date.today()
    week_from_now = today + timedelta(days=7)

    stats = {
        "total": ExamInvigilator.query.count(),
        "active": ExamInvigilator.query.filter_by(status="Active").count(),
        "inactive": ExamInvigilator.query.filter_by(status="Inactive").count(),
        "expiring_soon": ExamInvigilator.query.filter(
            ExamInvigilator.active_until.between(today, week_from_now)
        ).count(),
        "supervisors": ExamInvigilator.query.filter(ExamInvigilator.role.in_(["Supervisor", "Chief Invigilator"])).count(),
        "administrators": ExamInvigilator.query.filter_by(role="Administrator").count(),
    }

    return render_template(
        "admin/invigilators.html",
        invigilators=invigilators,
        stats=stats,
        q=q,
        status_filter=status_filter,
        role_filter=role_filter,
        school_filter=school_filter,
        validity_filter=validity_filter
    )


@admin_bp.route("/invigilators/<int:invigilator_id>/share-info")
@permission_required("system_settings")
def invigilator_share_info(invigilator_id):
    """Return credential-sharing data only after an authenticated admin asks for it."""
    invigilator = ExamInvigilator.query.get_or_404(invigilator_id)
    settings = get_settings()

    def asset_url(path):
        value = str(path or "").strip().replace("\\", "/")
        if not value:
            return ""
        if value.startswith("//"):
            return f"https:{value}"
        if value.startswith(("http://", "https://", "data:")):
            return value
        if value.startswith("/uploads/"):
            return url_for("static", filename=value.lstrip("/"))
        if value.startswith("/"):
            return value
        if value.startswith("static/"):
            value = value[len("static/"):]
        return url_for("static", filename=value)

    logo_path = asset_url(settings.get("logo_path"))

    hall_options = []
    halls = ExamHall.query.filter_by(is_active=True).order_by(ExamHall.sort_order, ExamHall.name).all()
    for hall in halls:
        exam = hall.exam
        exam_type = hall.exam_type
        year = hall.academic_year or (exam.academic_year if exam else None) or (exam_type.academic_year if exam_type else None)
        exam_name = (exam.name if exam else None) or (exam_type.name if exam_type else None) or ""
        class_name = hall.academic_class.name if hall.academic_class else hall.name
        hall_options.append({
            "id": hall.id,
            "hall": hall.name,
            "class_name": class_name,
            "exam_name": exam_name,
            "year_name": year.name if year else "",
        })

    response = jsonify({
        "full_name": invigilator.full_name,
        "invigilator_id": invigilator.invigilator_id,
        "username": invigilator.username,
        "password": invigilator.visible_password or "",
        "photo_url": asset_url(invigilator.photo_path),
        "role": invigilator.role,
        "school_name": settings.get("school_name_so") or settings.get("school_name") or "Dugsiga",
        "school_logo": logo_path,
        "login_url": url_for("invigilator.login", _external=True),
        "halls": hall_options,
    })
    response.headers["Cache-Control"] = "private, no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@admin_bp.route("/invigilators/add", methods=["GET", "POST"])
def invigilator_add():
    """Add new invigilator"""
    if request.method == "POST":
        invigilator_id = request.form.get("invigilator_id", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        full_name = request.form.get("full_name", "").strip()
        mobile_number = request.form.get("mobile_number", "").strip()
        role = request.form.get("role", "Invigilator")
        school = request.form.get("school", "").strip()
        notes = request.form.get("notes", "").strip()
        active_from = request.form.get("active_from", "")
        active_until = request.form.get("active_until", "")

        # Validate required fields
        if not all([invigilator_id, username, password, full_name]):
            flash("Invigilator ID, username, password, and full name are required.", "danger")
            return render_template("admin/invigilator_form.html", invigilator=None)
        is_valid_password, password_error = validate_invigilator_password(password)
        if not is_valid_password:
            flash(password_error, "danger")
            return render_template("admin/invigilator_form.html", invigilator=None)

        # Check if invigilator_id or username already exists
        if ExamInvigilator.query.filter_by(invigilator_id=invigilator_id).first():
            flash("Invigilator ID already exists.", "danger")
            return render_template("admin/invigilator_form.html", invigilator=None)

        if ExamInvigilator.query.filter_by(username=username).first():
            flash("Username already exists.", "danger")
            return render_template("admin/invigilator_form.html", invigilator=None)

        # Create invigilator
        invigilator = ExamInvigilator(
            invigilator_id=invigilator_id,
            username=username,
            full_name=full_name,
            mobile_number=mobile_number,
            role=role,
            school=school,
            notes=notes,
            active_from=datetime.strptime(active_from, "%Y-%m-%d").date() if active_from else None,
            active_until=datetime.strptime(active_until, "%Y-%m-%d").date() if active_until else None
        )
        invigilator.set_password(password)
        invigilator.visible_password = password

        db.session.add(invigilator)
        db.session.commit()

        audit("Invigilator Created", f"Created invigilator {invigilator.full_name} ({invigilator.invigilator_id})")
        flash(f"Invigilator {full_name} added successfully!", "success")
        return redirect(url_for("admin.invigilators"))

    return render_template("admin/invigilator_form.html", invigilator=None)


@admin_bp.route("/invigilators/<int:invigilator_id>/edit", methods=["GET", "POST"])
def invigilator_edit(invigilator_id):
    """Edit invigilator"""
    invigilator = ExamInvigilator.query.get_or_404(invigilator_id)

    if request.method == "POST":
        invigilator.invigilator_id = request.form.get("invigilator_id", "").strip()
        invigilator.username = request.form.get("username", "").strip()
        invigilator.full_name = request.form.get("full_name", "").strip()
        invigilator.mobile_number = request.form.get("mobile_number", "").strip()
        invigilator.role = request.form.get("role", "Invigilator")
        invigilator.school = request.form.get("school", "").strip()
        invigilator.notes = request.form.get("notes", "").strip()
        invigilator.status = request.form.get("status", "Active")
        invigilator.active_from = datetime.strptime(request.form.get("active_from", ""), "%Y-%m-%d").date() if request.form.get("active_from") else None
        invigilator.active_until = datetime.strptime(request.form.get("active_until", ""), "%Y-%m-%d").date() if request.form.get("active_until") else None

        # Update password if provided
        new_password = request.form.get("new_password", "")
        if new_password:
            is_valid_password, password_error = validate_invigilator_password(new_password)
            if not is_valid_password:
                flash(password_error, "danger")
                return render_template("admin/invigilator_form.html", invigilator=invigilator)
            invigilator.set_password(new_password)
            invigilator.visible_password = new_password

        # Handle photo upload
        if request.files.get("photo") and request.files["photo"].filename:
            photo = request.files["photo"]
            if allowed_file(photo.filename, ALLOWED_PHOTOS):
                photo_url = upload_image(photo, "invigilators")
                invigilator.photo_path = photo_url

        db.session.commit()

        audit("Invigilator Updated", f"Updated invigilator {invigilator.full_name} ({invigilator.invigilator_id})")
        flash(f"Invigilator {invigilator.full_name} updated successfully!", "success")
        return redirect(url_for("admin.invigilators"))

    return render_template("admin/invigilator_form.html", invigilator=invigilator)


@admin_bp.route("/invigilators/<int:invigilator_id>/delete", methods=["POST"])
def invigilator_delete(invigilator_id):
    """Delete invigilator"""
    invigilator = ExamInvigilator.query.get_or_404(invigilator_id)

    full_name = invigilator.full_name
    invigilator_id_str = invigilator.invigilator_id

    db.session.delete(invigilator)
    db.session.commit()

    audit("Invigilator Deleted", f"Deleted invigilator {full_name} ({invigilator_id_str})")
    flash(f"Invigilator {full_name} deleted successfully!", "success")
    return redirect(url_for("admin.invigilators"))


@admin_bp.route("/invigilators/<int:invigilator_id>/toggle-status", methods=["POST"])
def invigilator_toggle_status(invigilator_id):
    """Toggle invigilator active status"""
    invigilator = ExamInvigilator.query.get_or_404(invigilator_id)

    invigilator.is_active = not invigilator.is_active
    if not invigilator.is_active:
        invigilator.status = "Inactive"
    else:
        invigilator.status = "Active"

    db.session.commit()

    status_text = "activated" if invigilator.is_active else "deactivated"
    audit("Invigilator Status Changed", f"{status_text.capitalize()} invigilator {invigilator.full_name}")
    flash(f"Invigilator {invigilator.full_name} {status_text} successfully!", "success")
    return redirect(url_for("admin.invigilators"))


@admin_bp.route("/invigilators/<int:invigilator_id>/reset-password", methods=["POST"])
def invigilator_reset_password(invigilator_id):
    """Reset invigilator password and force change"""
    invigilator = ExamInvigilator.query.get_or_404(invigilator_id)

    temp_password = generate_invigilator_password()
    invigilator.set_password(temp_password)
    invigilator.visible_password = temp_password
    invigilator.force_password_change = True
    db.session.commit()

    audit("Invigilator Password Reset", f"Reset password for {invigilator.full_name}")
    flash(f"Temporary password for {invigilator.full_name}: {temp_password}", "info")
    return redirect(url_for("admin.invigilators"))


@admin_bp.route("/invigilators/<int:invigilator_id>/history")
def invigilator_history(invigilator_id):
    """View invigilator login history"""
    invigilator = ExamInvigilator.query.get_or_404(invigilator_id)
    history = InvigilatorLoginHistory.query.filter_by(invigilator_id=invigilator_id).order_by(InvigilatorLoginHistory.login_time.desc()).limit(50).all()

    return render_template("admin/invigilator_history.html", invigilator=invigilator, history=history)


# =========================
# INCIDENT REPORT SETTINGS
# =========================

@admin_bp.route("/incident-settings")
def incident_settings():
    """Manage Incident Report Settings"""
    ensure_incident_setting_defaults()
    settings = IncidentReportSettings.query.order_by(IncidentReportSettings.category, IncidentReportSettings.setting_key).all()
    categories = IncidentCategory.query.order_by(IncidentCategory.sort_order, IncidentCategory.name).all()
    severities = SeverityLevel.query.order_by(SeverityLevel.sort_order, SeverityLevel.name).all()
    actions = IncidentAction.query.order_by(IncidentAction.sort_order, IncidentAction.name).all()

    # Group settings by category
    grouped_settings = {}
    for setting in settings:
        if setting.category not in grouped_settings:
            grouped_settings[setting.category] = []
        grouped_settings[setting.category].append(setting)

    return render_template(
        "admin/incident_settings.html",
        grouped_settings=grouped_settings,
        categories=categories,
        severities=severities,
        actions=actions,
    )


@admin_bp.route("/incident-settings/update", methods=["POST"])
def incident_settings_update():
    """Update incident report settings"""
    ensure_incident_setting_defaults()
    # Get all settings first to handle unchecked checkboxes
    all_settings = IncidentReportSettings.query.all()

    for setting in all_settings:
        form_key = f"setting_{setting.setting_key}"

        if setting.setting_type == 'boolean':
            # Checkboxes only send 'on' when checked, so we need to handle unchecked case
            if form_key in request.form:
                setting.setting_value = 'true'
            else:
                setting.setting_value = 'false'
        else:
            # For non-boolean settings, use the form value if present
            if form_key in request.form:
                value = request.form[form_key]
                if setting.setting_key == "incident_reference_prefix":
                    value = "".join(ch for ch in value.strip().upper() if ch.isalnum())[:10] or "INC"
                setting.setting_value = value

    # Handle footer logo upload
    upload = request.files.get("setting_footer_logo_path")
    if upload and upload.filename:
        if allowed_file(upload.filename, ALLOWED_PHOTOS):
            image_url = upload_image(upload, "school/settings")
            setting = IncidentReportSettings.query.filter_by(setting_key="footer_logo_path").first()
            if setting:
                setting.setting_value = image_url

    db.session.commit()

    audit("Incident Settings Updated", "Updated incident report form settings")
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"status": "success", "message": "Incident settings saved."})
    flash("Incident report settings updated successfully!", "success")
    return redirect(url_for("admin.incident_settings"))


def incident_lookup_model(kind):
    models = {
        "category": IncidentCategory,
        "severity": SeverityLevel,
        "action": IncidentAction,
    }
    return models.get(kind)


def incident_lookup_redirect():
    return redirect(url_for("admin.incident_settings", _anchor="incident-management"))


def incident_lookup_response(message, category="success", status=200):
    """Serve JSON to the enhanced settings UI and keep the classic redirect workflow."""
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify(success=category == "success", message=message), status
    flash(message, category)
    return incident_lookup_redirect()


def safe_lookup_sort_order(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def normalize_lookup_color(value):
    color = (value or "").strip()
    if len(color) == 7 and color.startswith("#") and all(ch in "0123456789abcdefABCDEF" for ch in color[1:]):
        return color
    return "#64748b"


def lookup_name_conflict(model, name, row_id=None):
    """Return an existing lookup with the same label, ignoring the edited row."""
    query = model.query.filter(model.name.ilike(name))
    if row_id is not None:
        query = query.filter(model.id != row_id)
    return query.first()


def record_incident_lookup_audit(action, details):
    """Auditing must not turn a successful lookup write into a failed user action."""
    try:
        audit(action, details)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Incident lookup audit could not be saved")


@admin_bp.route("/incident-settings/<kind>/create", methods=["POST"])
def incident_lookup_create(kind):
    model = incident_lookup_model(kind)
    if not model:
        abort(404)
    name = request.form.get("name", "").strip()
    if not name:
        return incident_lookup_response("Name is required.", "danger", 400)
    if lookup_name_conflict(model, name):
        return incident_lookup_response(f"A {kind} named '{name}' already exists.", "danger", 409)
    row = model(name=name)
    if hasattr(row, "description") and "description" in request.form:
        row.description = request.form.get("description", "").strip()
    if hasattr(row, "color"):
        row.color = normalize_lookup_color(request.form.get("color"))
    row.sort_order = safe_lookup_sort_order(request.form.get("sort_order"))
    # Retained only for schema compatibility; Master Data has no activation state.
    row.is_active = True
    db.session.add(row)
    try:
        db.session.commit()
        record_incident_lookup_audit("Incident Settings Updated", f"Created incident {kind}: {name}")
        return incident_lookup_response(f"{kind.title()} created successfully.")
    except IntegrityError:
        db.session.rollback()
        current_app.logger.warning("Incident %s create rejected because the name already exists: %s", kind, name)
        return incident_lookup_response(f"Unable to save {kind}: that name already exists.", "danger", 409)
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.exception("Incident %s create failed: %s", kind, exc)
        return incident_lookup_response(f"Unable to save {kind}. Please try again.", "danger", 500)


@admin_bp.route("/incident-settings/<kind>/<int:row_id>/update", methods=["POST"])
def incident_lookup_update(kind, row_id):
    model = incident_lookup_model(kind)
    if not model:
        abort(404)
    row = model.query.get_or_404(row_id)
    name = request.form.get("name", "").strip()
    if not name:
        return incident_lookup_response("Name is required.", "danger", 400)
    if lookup_name_conflict(model, name, row.id):
        return incident_lookup_response(f"Unable to save {kind}: a record named '{name}' already exists.", "danger", 409)
    row.name = name
    if hasattr(row, "description") and "description" in request.form:
        row.description = request.form.get("description", "").strip()
    if hasattr(row, "color"):
        row.color = normalize_lookup_color(request.form.get("color"))
    row.sort_order = safe_lookup_sort_order(request.form.get("sort_order"))
    # Retained only for schema compatibility; Master Data has no activation state.
    row.is_active = True
    db.session.add(row)
    try:
        db.session.commit()
        record_incident_lookup_audit("Incident Settings Updated", f"Updated incident {kind}: {name}")
        return incident_lookup_response(f"{kind.title()} saved successfully.")
    except IntegrityError:
        db.session.rollback()
        current_app.logger.warning("Incident %s update rejected because the name already exists: %s", kind, name)
        return incident_lookup_response(f"Unable to save {kind}: that name already exists.", "danger", 409)
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.exception("Incident %s update failed for row %s: %s", kind, row_id, exc)
        return incident_lookup_response(f"Unable to save {kind}. Please try again.", "danger", 500)


@admin_bp.route("/incident-settings/<kind>/<int:row_id>/delete", methods=["POST"])
def incident_lookup_delete(kind, row_id):
    model = incident_lookup_model(kind)
    if not model:
        abort(404)
    row = model.query.get_or_404(row_id)
    name = row.name
    referenced = False
    if kind == "category":
        referenced = (
            IncidentReport.query.filter_by(category_id=row.id).first() is not None
            or IncidentReportCategory.query.filter_by(category_id=row.id).first() is not None
        )
    elif kind == "severity":
        referenced = IncidentReport.query.filter_by(severity_id=row.id).first() is not None

    try:
        if referenced:
            return incident_lookup_response(
                f"{kind.title()} is used by existing reports and cannot be deleted.",
                "danger",
                409,
            )
        db.session.delete(row)
        message = f"{kind.title()} deleted successfully."
        db.session.commit()
        record_incident_lookup_audit("Incident Settings Updated", f"Deleted incident {kind}: {name}")
        return incident_lookup_response(message)
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.exception("Incident %s delete failed for row %s: %s", kind, row_id, exc)
        return incident_lookup_response(f"Unable to delete {kind}. It was not changed.", "danger", 500)


CONFIG_CENTER_SECTIONS = {
    'academic-years': {
        'title': 'Academic Years',
        'description': 'Manage academic calendar years and their status',
        'columns': ['Academic Year', 'Status', 'Type', 'Start Date', 'End Date', 'Created By']
    },
    'exam-types': {
        'title': 'Exam Types',
        'description': 'Manage examination types and their configurations',
        'columns': ['Exam Type', 'Status', 'Final Evaluation', 'Code', 'Weight %', 'Academic Year', 'Created By']
    },
    'levels': {
        'title': 'Levels & Classes',
        'description': 'Manage academic levels, classes, and sections as one hierarchy',
        'columns': ['Level / Class', 'School Stage', 'Status', 'Type', 'Students', 'Sections', 'Created By']
    },
    'subjects': {
        'title': 'Subjects',
        'description': 'Manage subject offerings and their level assignments',
        'columns': ['Subject', 'Status', 'Level', 'Classes', 'Created By']
    },
    'audit-logs': {
        'title': 'Audit Logs',
        'description': 'View all system configuration changes',
        'columns': ['Date/Time', 'Action', 'User', 'Module', 'Details', 'IP Address']
    },
    'archive': {
        'title': 'Archive',
        'description': 'View and restore safely archived configuration items',
        'columns': ['Item', 'Type', 'Archived Date', 'Archived By', 'Reason']
    }
}


CONFIG_CENTER_MODEL_MAP = {
    'academic-years': AcademicYear,
    'exam-types': Exam,
    'levels': AcademicYearLevel,
    'classes': AcademicYearClass,
    'subjects': AcademicYearSubject,
}

CONFIG_CENTER_MUTABLE_TYPES = {'academic-years', 'exam-types', 'levels', 'classes', 'subjects'}

SCHOOL_STAGE_LABELS = {
    'secondary': 'Dugsi Sare',
    'upper_primary': 'Dugsi Dhexe',
    'lower_primary': 'Dugsi Hoose',
    'kindergarten': 'Xannaano',
}


def _config_center_auth_valid():
    if not session.get('config_center_authenticated'):
        return False
    expiry = session.get('config_center_auth_expiry')
    if expiry:
        try:
            expiry_dt = datetime.fromisoformat(expiry)
        except (TypeError, ValueError):
            return False
        if datetime.utcnow() > expiry_dt:
            session.pop('config_center_authenticated', None)
            session.pop('config_center_auth_time', None)
            session.pop('config_center_auth_expiry', None)
            return False
    return True


def config_center_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if _config_center_auth_valid():
            return fn(*args, **kwargs)
        if request.path.startswith('/admin/config-center/api') or request.path.endswith('/confirm-password'):
            return jsonify({'success': False, 'message': 'Configuration Center authentication is required.'}), 403
        flash('Please authenticate from Results Hub Setup before opening Configuration Center.', 'warning')
        return redirect(url_for('admin_advanced_results.new_setup'))
    return wrapper


def _item_display_name(item):
    return getattr(item, 'name', None) or getattr(item, 'key', None) or str(getattr(item, 'id', 'item'))


def _config_item_is_active(item_type, item):
    if item_type == 'academic-years':
        return bool(getattr(item, 'is_current', False))
    if hasattr(item, 'is_active'):
        return bool(item.is_active)
    return bool(getattr(item, 'status', 'active') == 'active')


def _config_dependencies(item_type, item_id):
    dependencies = []
    if item_type == 'academic-years':
        def add_statused(label, query, status_column=None, active_column=None, historical=False):
            total = query.count()
            if not total:
                return
            if active_column is not None:
                active_count = query.filter(active_column.is_(True)).count()
                archived_count = total - active_count
                dependencies.append(f'{label}: {total} ({active_count} active, {archived_count} archived)')
                return
            if status_column is not None:
                status_rows = query.with_entities(status_column, func.count()).group_by(status_column).all()
                breakdown = ', '.join(
                    f'{status or "unknown"}={count}' for status, count in status_rows
                )
                dependencies.append(f'{label}: {total} ({breakdown})')
                return
            suffix = ' (historical)' if historical else ''
            dependencies.append(f'{label}: {total}{suffix}')

        # Keep archived rows in the audit. CASCADE relationships are still
        # real database dependencies until the administrator removes them.
        add_statused(
            'Academic Levels',
            AcademicYearLevel.query.filter_by(academic_year_id=item_id),
            active_column=AcademicYearLevel.is_active,
        )
        add_statused(
            'Academic Classes',
            AcademicYearClass.query.join(
                AcademicYearLevel,
                AcademicYearClass.academic_year_level_id == AcademicYearLevel.id,
            ).filter(AcademicYearLevel.academic_year_id == item_id),
            active_column=AcademicYearClass.is_active,
        )
        add_statused(
            'Academic Subjects',
            AcademicYearSubject.query.filter_by(academic_year_id=item_id),
            active_column=AcademicYearSubject.is_active,
        )
        add_statused(
            'Exam Types',
            ExamType.query.filter_by(academic_year_id=item_id),
            active_column=ExamType.is_active,
        )
        add_statused(
            'Exams',
            Exam.query.filter_by(academic_year_id=item_id),
            active_column=Exam.is_active,
        )
        add_statused('Exam Sessions', ExamSession.query.filter_by(academic_year_id=item_id), historical=True)
        add_statused(
            'Promotion Rules',
            PromotionRule.query.filter_by(academic_year_id=item_id),
            active_column=PromotionRule.is_active,
        )
        add_statused(
            'Critical Subject Links',
            PromotionRuleCriticalSubject.query.join(
                AcademicYearSubject,
                PromotionRuleCriticalSubject.academic_year_subject_id == AcademicYearSubject.id,
            ).filter(AcademicYearSubject.academic_year_id == item_id),
            historical=True,
        )

        # These are historical/operational records and must never disappear
        # merely because the source year was archived.
        add_statused(
            'Student Enrollments',
            StudentEnrollment.query.filter_by(academic_year_id=item_id),
            status_column=StudentEnrollment.status,
            historical=True,
        )
        add_statused(
            'Enrollment Movements',
            StudentEnrollmentMovement.query.filter(or_(
                StudentEnrollmentMovement.from_academic_year_id == item_id,
                StudentEnrollmentMovement.to_academic_year_id == item_id,
            )),
            historical=True,
        )
        add_statused(
            'Promotion Evaluation History',
            PromotionEvaluation.query.filter_by(academic_year_id=item_id),
            status_column=PromotionEvaluation.evaluation_status,
            historical=True,
        )
        year_enrollment_ids = StudentEnrollment.query.with_entities(StudentEnrollment.id).filter_by(
            academic_year_id=item_id,
        )
        add_statused(
            'Promotion Outcome Applications',
            PromotionOutcomeApplication.query.filter(or_(
                PromotionOutcomeApplication.source_enrollment_id.in_(year_enrollment_ids),
                PromotionOutcomeApplication.destination_enrollment_id.in_(year_enrollment_ids),
            )),
            status_column=PromotionOutcomeApplication.application_status,
            historical=True,
        )

        add_statused(
            'Students',
            Student.query.filter_by(academic_year_id=item_id),
            active_column=Student.is_active,
        )
        add_statused('Attendance Records', AttendanceRecord.query.filter_by(academic_year_id=item_id), historical=True)
        add_statused('ID Card Issues', IdCardIssue.query.filter_by(academic_year_id=item_id), historical=True)
        add_statused('Exam Halls', ExamHall.query.filter_by(academic_year_id=item_id), historical=True)

        # Show records reached through an exam so the administrator can see
        # the actual historical blocker, not only the parent Exam count.
        exams_for_year = Exam.query.with_entities(Exam.id).filter_by(academic_year_id=item_id)
        add_statused('Results', Result.query.filter(Result.exam_id.in_(exams_for_year)), historical=True)
        add_statused('Report Verifications', ReportVerification.query.filter(ReportVerification.exam_id.in_(exams_for_year)), historical=True)
        add_statused('Grade Scales', GradeScale.query.filter(GradeScale.exam_id.in_(exams_for_year)), historical=True)
        add_statused('Incident Reports', IncidentReport.query.filter(IncidentReport.exam_id.in_(exams_for_year)), historical=True)
    elif item_type == 'exam-types':
        result_count = Result.query.filter_by(exam_id=item_id).count()
        verification_count = ReportVerification.query.filter_by(exam_id=item_id).count()
        incident_count = IncidentReport.query.filter_by(exam_id=item_id).count()
        grade_count = GradeScale.query.filter_by(exam_id=item_id).count()
        if result_count:
            dependencies.append(f'Results: {result_count}')
        if verification_count:
            dependencies.append(f'Report Verifications: {verification_count}')
        if incident_count:
            dependencies.append(f'Incident Reports: {incident_count}')
        if grade_count:
            dependencies.append(f'Grade Scales: {grade_count}')
    elif item_type == 'levels':
        class_count = AcademicYearClass.query.filter_by(academic_year_level_id=item_id).count()
        subject_count = AcademicYearSubject.query.filter_by(academic_year_level_id=item_id).count()
        item = db.session.get(AcademicYearLevel, item_id)
        student_count = 0
        if item:
            try:
                student_count = student_enrollment_scope_query(
                    item.academic_year_id,
                    academic_year_level_id=item.id,
                ).count()
            except EnrollmentValidationError:
                student_count = 0
        if class_count:
            dependencies.append(f'Classes: {class_count}')
        if student_count:
            dependencies.append(f'Students: {student_count}')
        if subject_count:
            dependencies.append(f'Subjects: {subject_count}')
    elif item_type == 'classes':
        item = db.session.get(AcademicYearClass, item_id)
        legacy_class_id = item.legacy_class_id if item else None
        section_count = AcademicSection.query.filter_by(academic_class_id=legacy_class_id).count() if legacy_class_id else 0
        try:
            student_count = student_enrollment_scope_query(
                item.academic_year_level.academic_year_id,
                academic_year_class_id=item.id,
            ).count() if item else 0
        except EnrollmentValidationError:
            student_count = 0
        exam_count = Exam.query.filter_by(academic_year_id=item.academic_year_level.academic_year_id, academic_class_id=legacy_class_id).count() if item and legacy_class_id else 0
        if section_count:
            dependencies.append(f'Sections: {section_count}')
        if student_count:
            dependencies.append(f'Students: {student_count}')
        if exam_count:
            dependencies.append(f'Exams: {exam_count}')
    elif item_type == 'subjects':
        item = db.session.get(AcademicYearSubject, item_id)
        legacy_subject_id = item.legacy_subject_id if item else None
        year_id = item.academic_year_id if item else None
        result_count = Result.query.join(Exam, Result.exam_id == Exam.id).filter(Result.subject_id == legacy_subject_id, Exam.academic_year_id == year_id).count() if legacy_subject_id else 0
        incident_count = IncidentReport.query.filter_by(subject_id=legacy_subject_id).count() if legacy_subject_id else 0
        if result_count:
            dependencies.append(f'Results: {result_count}')
        if incident_count:
            dependencies.append(f'Incident Reports: {incident_count}')
    return dependencies


def _config_model(item_type):
    return CONFIG_CENTER_MODEL_MAP.get(item_type)


def _foreign_key_references(target_fullname, target_id, excluded_table=None, excluded_id=None):
    """Return live database references to one legacy configuration identity."""
    references = []
    for table in db.metadata.tables.values():
        for column in table.columns:
            subject_fk = any(
                fk.target_fullname == target_fullname
                for fk in column.foreign_keys
            )
            if not subject_fk:
                continue

            statement = select(func.count()).select_from(table).where(
                column == target_id
            )
            if (
                table.name == excluded_table
                and excluded_id is not None
                and "id" in table.c
            ):
                statement = statement.where(table.c.id != excluded_id)

            count = db.session.execute(statement).scalar_one()
            if count:
                references.append({
                    "table": table.name,
                    "column": column.name,
                    "count": int(count),
                })
    return references


def _remove_orphaned_legacy_record(model, target_fullname, record_id, excluded_table, excluded_id):
    """Remove a legacy bridge only after the selected mapping is gone.

    A shared legacy record is intentionally retained. It is not an orphan and
    deleting it would damage historical data or another year scope.
    """
    if not record_id:
        return False, []

    references = _foreign_key_references(
        target_fullname,
        record_id,
        excluded_table=excluded_table,
        excluded_id=excluded_id,
    )
    if references:
        return False, references

    legacy_record = db.session.get(model, record_id)
    if legacy_record is None:
        return False, []
    db.session.delete(legacy_record)
    db.session.flush()
    return True, []


def _get_or_create_legacy_class(name, academic_level_id, sort_order):
    """Resolve the same-level legacy class bridge for an academic-year class."""
    if not academic_level_id:
        return None
    legacy_class = AcademicClass.query.filter_by(
        name=name,
        academic_level_id=academic_level_id,
    ).first()
    if legacy_class:
        return legacy_class
    legacy_class = AcademicClass(
        name=name,
        academic_level_id=academic_level_id,
        sort_order=sort_order,
        is_active=True,
    )
    db.session.add(legacy_class)
    db.session.flush()
    return legacy_class


def _repair_legacy_class_scope(year_class, name, academic_level_id, sort_order):
    """Keep an existing class bridge's level aligned without splitting its ID."""
    if not academic_level_id:
        return year_class.legacy_class, None

    legacy_class = year_class.legacy_class
    if legacy_class is None:
        return _get_or_create_legacy_class(name, academic_level_id, sort_order), None
    if legacy_class.academic_level_id == academic_level_id:
        return legacy_class, None

    other_scopes = AcademicYearClass.query.filter(
        AcademicYearClass.legacy_class_id == legacy_class.id,
        AcademicYearClass.id != year_class.id,
    ).all()
    if any(
        not scope.academic_year_level
        or scope.academic_year_level.legacy_level_id != academic_level_id
        for scope in other_scopes
    ):
        return None, "Fasalkan wuxuu la wadaagaa xiriir heer kale. Kala saar fasallada ka hor beddelidda heerka."

    duplicate = AcademicClass.query.filter_by(
        name=name,
        academic_level_id=academic_level_id,
    ).filter(AcademicClass.id != legacy_class.id).first()
    if duplicate:
        return None, "Fasalkan waxaa jira xiriir kale oo heerkan saxda ah ku jira; xiriirrada xogta dib ha loo eego ka hor isku-xiridda."

    legacy_class.academic_level_id = academic_level_id
    if not other_scopes:
        legacy_class.name = name
    legacy_class.sort_order = sort_order
    return legacy_class, None


def _get_or_create_legacy_subject(name, academic_level_id, max_score, sort_order):
    """Resolve the legacy Subject bridge while preserving existing result IDs."""
    legacy_subject = Subject.query.filter_by(
        name=name,
        academic_level_id=academic_level_id,
    ).first()
    if legacy_subject:
        return legacy_subject

    conflicts = Subject.query.filter_by(name=name).order_by(Subject.id).all()
    shared_subject = next(
        (item for item in conflicts if item.academic_level_id is None),
        None,
    )
    if shared_subject:
        return shared_subject

    referenced_conflicts = []
    for conflicting_subject in conflicts:
        references = _foreign_key_references(
            "subjects.id",
            conflicting_subject.id,
        )
        if references:
            referenced_conflicts.append(conflicting_subject)
        else:
            db.session.delete(conflicting_subject)

    if len(referenced_conflicts) == 1:
        # Older schemas have a global unique key on Subject.name. Mark this
        # referenced identity as shared instead of linking a new level to a
        # subject that the teacher portal will correctly reject as wrong-level.
        referenced_conflicts[0].academic_level_id = None
        db.session.flush()
        return referenced_conflicts[0]

    if conflicts:
        db.session.flush()

    legacy_subject = Subject(
        name=name,
        academic_level_id=academic_level_id,
        max_score=max_score,
        sort_order=sort_order,
    )
    db.session.add(legacy_subject)
    db.session.flush()
    return legacy_subject


def _legacy_subject_bridge_needs_repair(year_subject, new_name, academic_level_id):
    """Return whether a renamed subject needs a separate Result identity."""
    legacy_subject = (
        db.session.get(Subject, year_subject.legacy_subject_id)
        if year_subject.legacy_subject_id
        else None
    )
    return (
        legacy_subject is None
        or legacy_subject.academic_level_id != academic_level_id
        or " ".join(str(legacy_subject.name or "").strip().casefold().split())
        != " ".join(str(new_name or "").strip().casefold().split())
    )


def _cascade_delete_config_item(item_type, item_id):
    """Recursively delete dependent records for force delete override"""
    if item_type == 'academic-years':
        # AttendanceRecords
        AttendanceRecord.query.filter_by(academic_year_id=item_id).delete()
        # IdCardIssues
        IdCardIssue.query.filter_by(academic_year_id=item_id).delete()
        # Exams and their dependencies (Result, ReportVerification, IncidentReport, GradeScale)
        exams = Exam.query.filter_by(academic_year_id=item_id).all()
        for exam in exams:
            _cascade_delete_config_item('exam-types', exam.id)
            db.session.delete(exam)
        # Students and their dependencies (Results, etc.)
        students = Student.query.filter_by(academic_year_id=item_id).all()
        for student in students:
            Result.query.filter_by(student_id=student.id).delete()
            AttendanceRecord.query.filter_by(student_id=student.id).delete()
            IdCardIssue.query.filter_by(student_id=student.id).delete()
            IncidentReport.query.filter_by(student_id=student.id).delete()
            db.session.delete(student)

    elif item_type == 'exam-types':
        IdCardIssue.query.filter_by(exam_id=item_id).delete(synchronize_session=False)
        Result.query.filter_by(exam_id=item_id).delete()
        ReportVerification.query.filter_by(exam_id=item_id).delete()
        IncidentReport.query.filter_by(exam_id=item_id).delete()
        GradeScale.query.filter_by(exam_id=item_id).delete()

    elif item_type == 'levels':
        # Phase 1D removes only year-scoped mapping records. Legacy records and
        # their historical results remain untouched.
        classes = AcademicYearClass.query.filter_by(academic_year_level_id=item_id).all()
        for cls in classes:
            _cascade_delete_config_item('classes', cls.id)
            db.session.delete(cls)
        subjects = AcademicYearSubject.query.filter_by(academic_year_level_id=item_id).all()
        for subj in subjects:
            db.session.delete(subj)

    elif item_type == 'classes':
        # A year-scoped class is a mapping only in Phase 1. Do not delete
        # legacy sections, students, exams, or results from another year.
        return

    elif item_type == 'subjects':
        # Historical results are bridged through legacy_subject_id and are
        # never cascade-deleted by a Phase 1 hierarchy action.
        return


def _config_status(item_type, item):
    return 'active' if _config_item_is_active(item_type, item) else 'archived'


def _parse_int(value, default=None):
    if value in (None, ''):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_float(value, default=None):
    if value in (None, ''):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _duplicate_exists(model, filters, exclude_id=None):
    query = model.query.filter_by(**filters)
    if exclude_id:
        query = query.filter(model.id != exclude_id)
    return query.first() is not None


def _audit_config_change(action, item_type, item, old_value=None, new_value=None, reason=None):
    details = {
        'item_type': item_type,
        'item_id': getattr(item, 'id', None),
        'item_name': _item_display_name(item),
        'old_value': old_value,
        'new_value': new_value,
        'reason': reason,
        'device': request.headers.get('User-Agent', '')[:180],
    }
    audit(action, str(details))


@admin_bp.before_request
def enforce_config_center_access():
    if not request.path.startswith('/admin/config-center'):
        return None
    if request.endpoint == 'admin.config_center_authenticate':
        return None
    if _config_center_auth_valid():
        return None
    if request.path.startswith('/admin/config-center/api') or request.endpoint == 'admin.config_center_confirm_password':
        return jsonify({'success': False, 'message': 'Configuration Center authentication is required.'}), 403
    flash('Please authenticate from Results Hub Setup before opening Configuration Center.', 'warning')
    return redirect(url_for('admin_advanced_results.new_setup'))


# Configuration Center Routes
@admin_bp.route("/config-center")
@login_required
@config_center_required
def config_center():
    """Configuration Center Main Page"""
    section = request.args.get('section', 'academic-years')
    if section not in CONFIG_CENTER_SECTIONS or section == 'grade-system':
        section = 'academic-years'
    info = CONFIG_CENTER_SECTIONS.get(section, CONFIG_CENTER_SECTIONS['academic-years'])

    classes_by_level = {}
    class_student_counts = {}
    subject_class_map = {}
    subject_class_exclusion_map = {}
    subject_icons = {}
    selected_subject_year_id = _parse_int(request.args.get("year_id"))
    selected_subject_level_id = _parse_int(request.args.get("level_id"))
    settings = get_settings()
    if not selected_subject_year_id:
        latest_year = AcademicYear.query.order_by(AcademicYear.is_current.desc(), AcademicYear.name.desc(), AcademicYear.id.desc()).first()
        selected_subject_year_id = latest_year.id if latest_year else None

    # Get data based on section
    items = []
    if section == 'academic-years':
        items = AcademicYear.query.order_by(AcademicYear.name.desc()).all()
    elif section == 'exam-types':
        items = Exam.query.order_by(Exam.academic_year_id.desc(), Exam.sort_order, Exam.name).all()
    elif section == 'levels':
        items = year_levels(selected_subject_year_id)
        classes = []
        classes_by_level = {level.id: [] for level in items}
        for level in items:
            level_classes = year_classes(level.id)
            classes.extend(level_classes)
            classes_by_level[level.id] = level_classes
            for year_class in level_classes:
                legacy_class_id = year_class.legacy_class_id
                try:
                    class_student_counts[year_class.id] = student_enrollment_scope_query(
                        selected_subject_year_id,
                        academic_year_class_id=year_class.id,
                    ).count()
                except EnrollmentValidationError:
                    class_student_counts[year_class.id] = 0
    elif section == 'subjects':
        items = year_subjects(selected_subject_year_id, selected_subject_level_id)
        for subject in items:
            subject_icons[subject.id] = subject_icon(subject.name, settings)
            subject_class_map[subject.id] = year_classes(subject.academic_year_level_id)
        active_class_ids_by_subject = {
            subject.id: {year_class.id for year_class in subject_class_map.get(subject.id, [])}
            for subject in items
        }
        subject_ids = [subject.id for subject in items]
        if subject_ids:
            exclusions = AcademicYearClassSubjectExclusion.query.filter(
                AcademicYearClassSubjectExclusion.academic_year_subject_id.in_(subject_ids)
            ).all()
            for exclusion in exclusions:
                if exclusion.academic_year_class_id in active_class_ids_by_subject.get(exclusion.academic_year_subject_id, set()):
                    subject_class_exclusion_map.setdefault(exclusion.academic_year_subject_id, set()).add(
                        exclusion.academic_year_class_id
                    )
    elif section == 'audit-logs':
        items = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(50).all()
    elif section == 'archive':
        items = []
        for item in AcademicYear.query.filter_by(is_current=False).order_by(AcademicYear.name.desc()).all():
            items.append({'id': item.id, 'item_type': 'academic-years', 'name': item.name, 'status': 'archived', 'archived_at': item.updated_at})
        for item in Exam.query.filter_by(is_active=False).order_by(Exam.updated_at.desc()).all():
            items.append({'id': item.id, 'item_type': 'exam-types', 'name': item.name, 'status': 'archived', 'archived_at': item.updated_at})
        for item in AcademicYearLevel.query.filter_by(is_active=False).order_by(AcademicYearLevel.academic_year_id, AcademicYearLevel.sort_order, AcademicYearLevel.name).all():
            items.append({'id': item.id, 'item_type': 'levels', 'name': item.name, 'status': 'archived', 'archived_at': item.updated_at})
        for item in AcademicYearClass.query.filter_by(is_active=False).order_by(AcademicYearClass.academic_year_level_id, AcademicYearClass.sort_order, AcademicYearClass.name).all():
            items.append({'id': item.id, 'item_type': 'classes', 'name': item.name, 'status': 'archived', 'archived_at': item.updated_at})
        for item in AcademicYearSubject.query.filter_by(is_active=False).order_by(AcademicYearSubject.academic_year_id, AcademicYearSubject.sort_order, AcademicYearSubject.name).all():
            items.append({'id': item.id, 'item_type': 'subjects', 'name': item.name, 'status': 'archived', 'archived_at': item.updated_at})

    # Calculate counts
    total_count = len(items)
    if section == 'archive':
        active_count = 0
    else:
        active_count = len([item for item in items if _config_item_is_active(section, item)])
    archived_count = total_count - active_count

    return render_template('admin/config_center.html',
                         section=section,
                         section_title=info['title'],
                         section_description=info['description'],
                         table_columns=info['columns'],
                         items=items,
                         total_count=total_count,
                         active_count=active_count,
                         archived_count=archived_count,
                         filter_status='all',
                         years=AcademicYear.query.order_by(AcademicYear.name.desc()).all(),
                         levels=year_levels(selected_subject_year_id),
                         classes_by_level=classes_by_level,
                         class_student_counts=class_student_counts,
                         subject_class_map=subject_class_map,
                         subject_class_exclusion_map=subject_class_exclusion_map,
                         subject_icons=subject_icons,
                         school_stage_labels=SCHOOL_STAGE_LABELS,
                         selected_subject_year_id=selected_subject_year_id,
                         selected_subject_level_id=selected_subject_level_id)


@admin_bp.route("/config-center/authenticate", methods=["POST"])
@login_required
def config_center_authenticate():
    """Authenticate administrator for Configuration Center access"""
    data = request.get_json(silent=True) or {}
    password = data.get('password', '')
    remember_duration = int(data.get('remember_duration', 0))

    # Verify administrator password
    # In production, use proper password hashing
    admin_user = User.query.filter_by(id=current_user.id).first()

    # Simple password verification (replace with proper hashing in production)
    if admin_user and admin_user.check_password(password):
        # Set session flag for Configuration Center access
        session['config_center_authenticated'] = True
        session['config_center_auth_time'] = datetime.utcnow().isoformat()

        if remember_duration > 0:
            session['config_center_auth_expiry'] = (datetime.utcnow() + timedelta(minutes=remember_duration)).isoformat()
        else:
            session['config_center_auth_expiry'] = (datetime.utcnow() + timedelta(minutes=5)).isoformat()

        audit("Configuration Center Access", f"Administrator {current_user.username} accessed Configuration Center")
        return jsonify({'success': True})
    else:
        return jsonify({'success': False, 'message': 'Invalid password'})


@admin_bp.route("/config-center/confirm-password", methods=["POST"])
@login_required
def config_center_confirm_password():
    """Confirm password for dangerous actions"""
    data = request.get_json(silent=True) or {}
    password = data.get('password', '')
    action = data.get('action', '')
    item_id = data.get('item_id')

    # Verify administrator password
    admin_user = User.query.filter_by(id=current_user.id).first()

    if admin_user and admin_user.check_password(password):
        # Log the action
        audit(f"Configuration Action: {action}", f"User {current_user.username} confirmed action on item {item_id}")
        return jsonify({'success': True})
    else:
        return jsonify({'success': False, 'message': 'Invalid password'})


@admin_bp.route("/config-center/academic-years")
@login_required
def config_academic_years():
    """Academic Years Management"""
    return redirect(url_for('admin.config_center', section='academic-years'))


@admin_bp.route("/config-center/exam-types")
@login_required
def config_exam_types():
    """Exam Types Management"""
    return redirect(url_for('admin.config_center', section='exam-types'))


@admin_bp.route("/config-center/levels")
@login_required
def config_levels():
    """Levels & Classes Management"""
    return redirect(url_for('admin.config_center', section='levels', year_id=request.args.get('year_id') or None))


@admin_bp.route("/config-center/subjects")
@login_required
def config_subjects():
    """Subjects Management"""
    return redirect(url_for(
        'admin.config_center',
        section='subjects',
        year_id=request.args.get('year_id') or None,
        level_id=request.args.get('level_id') or None,
    ))


@admin_bp.route("/config-center/promotion-rules")
@login_required
def config_promotion_rules():
    """Compatibility entry point for the dedicated Promotion Rules module."""
    return promotion_rules_dashboard()


def _promotion_rules_years():
    return AcademicYear.query.order_by(
        AcademicYear.is_current.desc(),
        AcademicYear.name.desc(),
        AcademicYear.id.desc(),
    ).all()


@admin_bp.route("/promotion-rules")
@login_required
@config_center_required
def promotion_rules_dashboard():
    """Dedicated Promotion Rules landing page and scope overview."""
    years = _promotion_rules_years()
    selected_year_id = request.args.get("year_id", type=int)
    selected_level_id = request.args.get("level_id", type=int)
    selected_class_id = request.args.get("class_id", type=int)
    selected_exam_id = request.args.get("exam_id", type=int)
    selected_year = db.session.get(AcademicYear, selected_year_id) if selected_year_id else None
    if selected_year is None and years:
        selected_year = years[0]
        selected_year_id = selected_year.id
    levels = year_levels(selected_year_id) if selected_year_id else []
    selected_level = next((level for level in levels if level.id == selected_level_id), None)
    if selected_level_id and selected_level is None:
        selected_level_id = None
    classes = year_classes(selected_level_id) if selected_level_id else []
    selected_class = next((item for item in classes if item.id == selected_class_id), None)
    if selected_class_id and selected_class is None:
        selected_class_id = None
    exams = (
        Exam.query.filter_by(academic_year_id=selected_year_id, is_active=True)
        .order_by(Exam.sort_order, Exam.name, Exam.id).all()
        if selected_year_id else []
    )
    selected_exam = next((exam for exam in exams if exam.id == selected_exam_id), None)
    if selected_exam_id and selected_exam is None:
        selected_exam_id = None
    if selected_exam_id and not any(exam.id == selected_exam_id for exam in exams):
        selected_exam_id = None
    summary = None
    summary_error = None
    if selected_year_id and selected_level_id:
        try:
            summary = promotion_scope_summary(
                selected_year_id,
                selected_level_id,
                academic_year_class_id=selected_class_id,
                exam_id=selected_exam_id,
            )
        except PromotionValidationError as exc:
            summary_error = str(exc)
    rules = PromotionRule.query.order_by(
        PromotionRule.academic_year_id.desc(),
        PromotionRule.academic_year_level_id,
    ).all()
    modal_subjects = (
        valid_promotion_subjects(selected_year_id, selected_level_id)
        if selected_year_id and selected_level_id else []
    )
    modal_subject_maxima = promotion_subject_maxima(
        modal_subjects,
        exam=selected_exam,
        academic_year_level_id=selected_level_id,
    )
    modal_rule = next((rule for rule in rules if (
        rule.academic_year_id == selected_year_id
        and rule.academic_year_level_id == selected_level_id
        and rule.exam_id == selected_exam_id
    )), None)
    modal_selected_subject_ids = {
        item.academic_year_subject_id for item in modal_rule.critical_subjects
    } if modal_rule else set()
    recent_evaluations = PromotionEvaluation.query.order_by(
        PromotionEvaluation.evaluated_at.desc(),
        PromotionEvaluation.id.desc(),
    ).limit(8).all()
    return render_template(
        "admin/promotion_rules_dashboard.html",
        years=years,
        selected_year=selected_year,
        selected_year_id=selected_year_id,
        levels=levels,
        selected_level=selected_level,
        selected_level_id=selected_level_id,
        classes=classes,
        selected_class=selected_class,
        selected_class_id=selected_class_id,
        exams=exams,
        selected_exam=selected_exam,
        selected_exam_id=selected_exam_id,
        summary=summary,
        summary_error=summary_error,
        rules=rules,
        modal_subjects=modal_subjects,
        modal_subject_maxima=modal_subject_maxima,
        modal_rule=modal_rule,
        modal_selected_subject_ids=modal_selected_subject_ids,
        recent_evaluations=recent_evaluations,
        rules_enabled=promotion_rules_enabled(),
        total_rules=len(rules),
        active_rules=sum(1 for rule in rules if rule.is_active),
        evaluation_count=PromotionEvaluation.query.count(),
    )


@admin_bp.route("/promotion-rules/api/scope", methods=["GET"])
@login_required
@config_center_required
def promotion_rules_scope_data():
    """Return the exact year-aware data used by the Create Rule modal."""
    year_id = request.args.get("year_id", type=int)
    level_id = request.args.get("level_id", type=int)
    exam_id = request.args.get("exam_id", type=int)
    year = db.session.get(AcademicYear, year_id) if year_id else None
    if not year:
        return jsonify({"success": False, "message": "Academic year is required."}), 400

    levels = year_levels(year.id)
    level = next((item for item in levels if item.id == level_id), None)
    exams = Exam.query.filter_by(
        academic_year_id=year.id,
        is_active=True,
    ).order_by(Exam.sort_order, Exam.name, Exam.id).all()
    exam = next((item for item in exams if item.id == exam_id), None)
    subjects = valid_promotion_subjects(year.id, level.id) if level else []
    maxima = promotion_subject_maxima(
        subjects,
        exam=exam,
        academic_year_level_id=level.id if level else None,
    )
    rule = None
    if level and exam:
        try:
            rule = get_promotion_rule(year.id, level.id, exam_id=exam.id)
        except PromotionValidationError:
            rule = None
    return jsonify({
        "success": True,
        "year_id": year.id,
        "levels": [{"id": item.id, "name": item.name} for item in levels],
        "exams": [{"id": item.id, "name": item.name, "is_final_evaluation": bool(item.is_final_evaluation)} for item in exams],
        "subjects": [{
            "id": item.id,
            "name": item.name,
            "subject_kind": item.subject_kind or "exam",
            "max_score": float(maxima.get(item.id, 0)),
        } for item in subjects],
        "rule": {
            "overall_pass_threshold": float(rule.overall_pass_threshold),
            "critical_subject_pass_threshold": float(rule.critical_subject_pass_threshold),
            "is_active": bool(rule.is_active),
            "critical_subject_ids": [entry.academic_year_subject_id for entry in rule.critical_subjects],
        } if rule else None,
    })


@admin_bp.route("/promotion-rules/audit")
@login_required
@config_center_required
def promotion_rules_audit():
    """Read-only historical consistency audit for promotion linkages."""
    years = _promotion_rules_years()
    selected_year_id = request.args.get("year_id", type=int)
    selected_level_id = request.args.get("level_id", type=int)
    selected_year = db.session.get(AcademicYear, selected_year_id) if selected_year_id else None
    if selected_year_id and selected_year is None:
        selected_year_id = None
    levels = year_levels(selected_year_id) if selected_year_id else []
    if selected_level_id and not any(level.id == selected_level_id for level in levels):
        selected_level_id = None
    audit_result = promotion_consistency_audit(
        academic_year_id=selected_year_id,
        academic_year_level_id=selected_level_id,
    )
    return render_template(
        "admin/promotion_rules_audit.html",
        years=years,
        levels=levels,
        selected_year=selected_year,
        selected_year_id=selected_year_id,
        selected_level_id=selected_level_id,
        audit_result=audit_result,
        rules_enabled=promotion_rules_enabled(),
    )


@admin_bp.route("/promotion-rules/global-settings", methods=["GET", "POST"])
@login_required
@config_center_required
def promotion_rules_global_settings():
    """Dedicated page for the one global Promotion Rules feature switch."""
    if request.method == "POST":
        try:
            enabled = str(request.form.get("enabled", "")).strip().lower() in {
                "1", "true", "yes", "on"
            }
            set_promotion_rules_enabled(enabled)
            audit("Promotion Rules", f"Global feature {'enabled' if enabled else 'disabled'}")
            db.session.commit()
            flash(
                "Promotion Rules are now ON." if enabled else "Promotion Rules are now OFF; baseline evaluation remains active.",
                "success",
            )
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Promotion Rules global setting failed")
            flash("The Promotion Rules global setting could not be saved.", "danger")
        return redirect(url_for("admin.promotion_rules_global_settings"))
    return render_template(
        "admin/promotion_rules_global_settings.html",
        rules_enabled=promotion_rules_enabled(),
    )


@admin_bp.route("/promotion-rules/configure", methods=["GET", "POST"])
@login_required
@config_center_required
def promotion_rules_configure():
    """Configure one rule using the selected year + level + exam scope."""
    years = _promotion_rules_years()
    selected_year_id = request.args.get("year_id", type=int)
    selected_level_id = request.args.get("level_id", type=int)
    selected_exam_id = request.args.get("exam_id", type=int)
    if request.method == "POST":
        selected_year_id = request.form.get("academic_year_id", type=int)
        selected_level_id = request.form.get("academic_year_level_id", type=int)
        selected_exam_id = request.form.get("exam_id", type=int)
        try:
            critical_subject_ids = request.form.getlist("critical_subject_ids")
            upsert_promotion_rule(
                selected_year_id,
                selected_level_id,
                exam_id=selected_exam_id,
                is_active=str(request.form.get("is_active", "")).strip().lower() in {
                    "1", "true", "yes", "on"
                },
                overall_pass_threshold=request.form.get("overall_pass_threshold"),
                critical_subject_pass_threshold=request.form.get("critical_subject_pass_threshold"),
                critical_subject_ids=critical_subject_ids,
            )
            audit(
                "Promotion Rules",
                f"Saved rule for academic year {selected_year_id}, year level {selected_level_id}",
            )
            db.session.commit()
            verify_promotion_rule_persistence(
                selected_year_id,
                selected_level_id,
                selected_exam_id,
                critical_subject_ids,
            )
            flash("Promotion Rule saved for the selected Academic Year and Level.", "success")
            return redirect(url_for(
                "admin.promotion_rules_configure",
                year_id=selected_year_id,
                level_id=selected_level_id,
                exam_id=selected_exam_id,
            ))
        except (PromotionValidationError, ValueError) as exc:
            db.session.rollback()
            flash(str(exc), "danger")
        except Exception as exc:
            db.session.rollback()
            current_app.logger.exception("Promotion Rule save failed")
            flash(
                "The Promotion Rule could not be saved. No unverified success was reported. "
                f"Reason: {exc}",
                "danger",
            )

    selected_year = db.session.get(AcademicYear, selected_year_id) if selected_year_id else None
    if selected_year is None and years:
        selected_year = years[0]
        selected_year_id = selected_year.id
    levels = year_levels(selected_year_id) if selected_year_id else []
    selected_level = next((level for level in levels if level.id == selected_level_id), None)
    exams = (
        Exam.query.filter_by(academic_year_id=selected_year_id, is_active=True)
        .order_by(Exam.sort_order, Exam.name, Exam.id).all()
        if selected_year_id else []
    )
    selected_exam = next((exam for exam in exams if exam.id == selected_exam_id), None)
    if selected_exam_id and selected_exam is None:
        selected_exam_id = None
    subjects = valid_promotion_subjects(selected_year_id, selected_level_id) if selected_level else []
    subject_maxima = promotion_subject_maxima(
        subjects,
        exam=selected_exam,
        academic_year_level_id=selected_level_id,
    )
    rule = get_promotion_rule(
        selected_year_id,
        selected_level_id,
        exam_id=selected_exam_id,
    ) if selected_level and selected_exam else None
    selected_subject_ids = {
        item.academic_year_subject_id for item in rule.critical_subjects
    } if rule else set()
    return render_template(
        "admin/promotion_rules_configure.html",
        years=years,
        levels=levels,
        exams=exams,
        subjects=subjects,
        selected_year=selected_year,
        selected_level=selected_level,
        selected_exam=selected_exam,
        selected_exam_id=selected_exam_id,
        subject_maxima=subject_maxima,
        rule=rule,
        selected_subject_ids=selected_subject_ids,
        rules_enabled=promotion_rules_enabled(),
    )


@admin_bp.route("/promotion-rules/rules/<int:rule_id>/toggle", methods=["POST"])
@login_required
@config_center_required
def promotion_rules_toggle(rule_id):
    """Activate/deactivate a rule without touching historical snapshots."""
    rule = db.session.get(PromotionRule, rule_id)
    if not rule:
        flash("Promotion Rule not found.", "danger")
        return redirect(url_for("admin.promotion_rules_dashboard"))
    rule.is_active = not rule.is_active
    audit("Promotion Rules", f"{'Activated' if rule.is_active else 'Deactivated'} rule {rule.id}")
    db.session.commit()
    flash("Promotion Rule status updated. Existing evaluations were not changed.", "success")
    return redirect(url_for(
        "admin.promotion_rules_configure",
        year_id=rule.academic_year_id,
        level_id=rule.academic_year_level_id,
        exam_id=rule.exam_id,
    ))


def _promotion_evaluation_page_data(year_id=None, level_id=None, exam_id=None, class_id=None):
    """Build strictly year-aware selector data for the Phase 3C page."""
    years = _promotion_rules_years()
    selected_year = db.session.get(AcademicYear, year_id) if year_id else None
    if year_id is None and years:
        selected_year = years[0]
        year_id = selected_year.id
    levels = year_levels(year_id) if year_id else []
    selected_level = next((level for level in levels if level.id == level_id), None)
    if level_id and selected_level is None:
        level_id = None
    if level_id and not validate_year_level(year_id, level_id):
        level_id = None
        class_id = None
    classes = year_classes_for_year(year_id, level_id) if level_id else []
    selected_class = next((item for item in classes if item.id == class_id), None)
    if class_id and selected_class is None:
        class_id = None
    exams = []
    if year_id:
        exams = (
            Exam.query
            .filter_by(academic_year_id=year_id, is_active=True)
            .order_by(Exam.sort_order, Exam.name, Exam.id)
            .all()
        )
    selected_exam = next((exam for exam in exams if exam.id == exam_id), None)
    subjects = valid_promotion_subjects(year_id, level_id) if selected_level else []
    if selected_class:
        available_subject_ids = {
            subject.id
            for subject in year_subjects(
                year_id,
                level_id,
                academic_year_class_id=selected_class.id,
            )
        }
        subjects = [subject for subject in subjects if subject.id in available_subject_ids]
    subject_maxima = promotion_subject_maxima(
        subjects,
        exam=selected_exam,
        academic_year_level_id=level_id,
    )
    rule = get_promotion_rule(
        year_id,
        level_id,
        exam_id=selected_exam.id,
        active_only=True,
    ) if selected_level and selected_exam else None
    default_subject_ids = {
        subject.id for subject in subjects
        if (getattr(subject, "subject_kind", "exam") or "exam") != "behavior"
    }
    if rule:
        default_subject_ids.update(
            item.academic_year_subject_id for item in rule.critical_subjects
        )
    if selected_class:
        default_subject_ids.intersection_update({subject.id for subject in subjects})
    return {
        "years": years,
        "selected_year": selected_year,
        "levels": levels,
        "selected_level": selected_level,
        "classes": classes,
        "selected_class": selected_class,
        "exams": exams,
        "selected_exam": selected_exam,
        "subjects": subjects,
        "selected_year_id": year_id,
        "selected_level_id": level_id,
        "selected_exam_id": exam_id,
        "selected_class_id": class_id,
        "subject_maxima": subject_maxima,
        "default_subject_ids": default_subject_ids,
    }


@admin_bp.route("/promotion-rules/evaluate", methods=["GET", "POST"])
@login_required
@config_center_required
def promotion_rules_evaluate():
    """Preview or explicitly persist one Year + Level + Exam evaluation run."""
    if request.method == "POST":
        year_id = request.form.get("academic_year_id", type=int)
        level_id = request.form.get("academic_year_level_id", type=int)
        exam_id = request.form.get("exam_id", type=int)
        class_id = request.form.get("academic_year_class_id", type=int)
        raw_subject_ids = request.form.getlist("subject_ids")
        subject_ids = raw_subject_ids if "subject_ids" in request.form else None
        action = request.form.get("action", "preview")
        if action == "execute":
            # Keep older bookmarked/forms compatible with the new explicit
            # default mode.
            action = "execute_new"
        reevaluate_enrollment_ids = request.form.getlist("reevaluate_enrollment_ids")
        reevaluation_reason = request.form.get("reevaluation_reason", "").strip()
    else:
        year_id = request.args.get("year_id", type=int)
        level_id = request.args.get("level_id", type=int)
        exam_id = request.args.get("exam_id", type=int)
        class_id = request.args.get("class_id", type=int)
        subject_ids = request.args.getlist("subject_id") or None
        # A selected exam on a GET is a read-only preview request.  This keeps
        # the evaluation list current when a result is entered later and the
        # evaluator page is opened again, without persisting anything.
        action = "preview" if (request.args.get("preview") or exam_id) else None
        reevaluate_enrollment_ids = []
        reevaluation_reason = ""

    page_data = _promotion_evaluation_page_data(year_id, level_id, exam_id, class_id)
    preview_result = None
    error_message = None
    warning_message = None
    save_confirmed = False
    if action in {"preview", "execute_new", "reevaluate_selected"}:
        try:
            if not page_data["selected_year_id"]:
                raise PromotionValidationError("Academic Year is required. Select the year whose enrollments should be evaluated.")
            if not page_data["selected_level_id"]:
                raise PromotionValidationError("Academic Level is required. Select a level configured inside the selected Academic Year.")
            if not exam_id:
                raise PromotionValidationError("Exact Exam is required. Select the exam whose results should be evaluated.")
            if not page_data["selected_exam"] or page_data["selected_exam"].id != exam_id:
                raise PromotionValidationError("The selected Exam does not belong to the selected Academic Year. Choose an exam from that year.")
            if action == "reevaluate_selected" and not reevaluation_reason:
                raise PromotionValidationError("A reason is required for re-evaluation.")
            preview_result = evaluate_promotion_scope(
                page_data["selected_year_id"],
                page_data["selected_level_id"],
                exam_id,
                academic_year_class_id=class_id,
                subject_ids=subject_ids,
                persist=action != "preview",
                evaluation_mode="reevaluate" if action == "reevaluate_selected" else "new",
                reevaluate_enrollment_ids=reevaluate_enrollment_ids,
                reevaluation_reason=reevaluation_reason,
            )
            if action in {"execute_new", "reevaluate_selected"}:
                counts = preview_result["counts"]
                if action == "reevaluate_selected" and counts["reevaluated"] == 0:
                    raise PromotionValidationError(
                        "Select at least one previously evaluated student to re-evaluate."
                    )
                if action == "execute_new" and counts["new_evaluated"] == 0:
                    db.session.rollback()
                    warning_message = (
                        "There are no new students to evaluate. Previously evaluated students were not changed."
                    )
                elif counts["eligible"] == 0:
                    raise PromotionValidationError(
                        "No eligible StudentEnrollments were found for the selected Academic Year + Level + Class scope."
                    )
                else:
                    audit(
                        "Promotion Evaluation",
                        f"Evaluated {counts['new_evaluated']} new and {counts['reevaluated']} re-evaluated students for exam {exam_id}",
                    )
                    for row in preview_result["reevaluated_rows"]:
                        previous = row["existing_evaluation"]
                        current = row["evaluation"]
                        audit(
                            "Promotion Evaluation Re-evaluation",
                            f"Student {row['student'].student_code}; scope year={current.academic_year_id}, level={current.academic_year_level_id}, exam={current.exam_id}; "
                            f"previous outcome={previous.final_outcome or previous.evaluation_status} at {previous.evaluated_at.isoformat()}; "
                            f"new outcome={current.final_outcome or current.evaluation_status} at {current.evaluated_at.isoformat()}",
                        )
                    for correction in preview_result["outcome_corrections"]:
                        audit(
                            "Promotion Academic Outcome Correction",
                            f"Student {correction['student'].student_code}; "
                            f"academic outcome {correction['previous_outcome']} -> {correction['new_outcome']} "
                            f"after re-evaluation for exam {exam_id}; reason={correction['reason']}",
                        )
                    db.session.commit()
                    verify_committed_evaluation_scope(
                        preview_result,
                        require_final_outcomes=page_data["selected_exam"].is_final_evaluation,
                    )
                    save_confirmed = True
                    if action == "reevaluate_selected":
                        flash(
                            "Re-evaluation completed successfully: "
                            f"{counts['reevaluated']} student evaluation(s) updated; previous snapshots remain in history.",
                            "success",
                        )
                    else:
                        flash(
                            "Evaluation saved successfully: "
                            f"{counts['new_evaluated']} new student(s) evaluated; "
                            f"{counts['pass']} GUDBAY / {counts['fail']} HADHAY. "
                            "Previously evaluated students were not changed." if not page_data["selected_exam"].is_final_evaluation else
                            "Evaluation saved successfully: "
                            f"{counts['new_evaluated']} new student(s) evaluated; "
                            f"{counts['pass']} GUDBAY / {counts['fail']} HADHAY; "
                            f"{counts['outcomes_confirmed']} matching academic outcome(s) confirmed. "
                            "Apply Outcomes is now available for this exact Final Evaluation.",
                            "success",
                        )
        except (PromotionValidationError, ValueError) as exc:
            db.session.rollback()
            error_message = str(exc)
            preview_result = None
        except Exception as exc:
            db.session.rollback()
            current_app.logger.exception("Promotion evaluation failed")
            error_message = (
                "Evaluation failed to save. No unverified success was reported. "
                f"Reason: {exc}"
            )
            preview_result = None
    if error_message:
        flash(error_message, "danger")
    if warning_message:
        flash(warning_message, "info")
    return render_template(
        "admin/promotion_rules_evaluate.html",
        **page_data,
        preview_result=preview_result,
        error_message=error_message,
        warning_message=warning_message,
        save_confirmed=save_confirmed,
        rules_enabled=promotion_rules_enabled(),
    )


@admin_bp.route("/promotion-rules/evaluations")
@login_required
@config_center_required
def promotion_rules_evaluations():
    """Read-only historical PromotionEvaluation snapshot history."""
    year_id = request.args.get("year_id", type=int)
    level_id = request.args.get("level_id", type=int)
    exam_id = request.args.get("exam_id", type=int)
    student_id = request.args.get("student_id", type=int)
    evaluation_status = request.args.get("evaluation_status", "")
    base_outcome = request.args.get("base_outcome", "")
    final_outcome = request.args.get("final_outcome", "")
    years = _promotion_rules_years()
    levels = year_levels(year_id) if year_id else []
    if level_id and not any(level.id == level_id for level in levels):
        level_id = None
    query = PromotionEvaluation.query
    if year_id:
        query = query.filter_by(academic_year_id=year_id)
    if level_id:
        query = query.filter_by(academic_year_level_id=level_id)
    if exam_id:
        query = query.filter_by(exam_id=exam_id)
    if student_id:
        query = query.filter_by(student_id=student_id)
    if evaluation_status:
        query = query.filter_by(evaluation_status=evaluation_status)
    if base_outcome in {"PASS", "FAIL"}:
        query = query.filter_by(base_outcome=base_outcome)
    if final_outcome in {"PASS", "FAIL"}:
        query = query.filter_by(final_outcome=final_outcome)
    evaluations = query.order_by(
        PromotionEvaluation.evaluated_at.desc(),
        PromotionEvaluation.id.desc(),
    ).limit(200).all()
    evaluation_reasons = {}
    for evaluation in evaluations:
        try:
            context_snapshot = json.loads(evaluation.evaluation_context_json or "{}")
        except (TypeError, ValueError):
            context_snapshot = {}
        evaluation_reasons[evaluation.id] = context_snapshot.get("reevaluation_reason")
    return render_template(
        "admin/promotion_rules_evaluations.html",
        years=years,
        levels=levels,
        selected_year_id=year_id,
        selected_level_id=level_id,
        selected_exam_id=exam_id,
        selected_student_id=student_id,
        selected_evaluation_status=evaluation_status,
        selected_base_outcome=base_outcome,
        selected_final_outcome=final_outcome,
        exams=(Exam.query.filter_by(academic_year_id=year_id, is_active=True).order_by(Exam.sort_order, Exam.name).all() if year_id else []),
        evaluations=evaluations,
        evaluation_reasons=evaluation_reasons,
    )


@admin_bp.route("/promotion-rules/evaluations/<int:evaluation_id>")
@login_required
@config_center_required
def promotion_rules_evaluation_detail(evaluation_id):
    """Show one immutable snapshot and its explicit Phase 3D action controls."""
    evaluation = db.session.get(PromotionEvaluation, evaluation_id)
    if not evaluation:
        abort(404)
    try:
        critical_results = json.loads(evaluation.critical_subject_results_json or "[]")
    except (TypeError, ValueError):
        critical_results = []
    try:
        rule_snapshot = json.loads(evaluation.promotion_rule_snapshot_json or "{}")
    except (TypeError, ValueError):
        rule_snapshot = {}
    try:
        context_snapshot = json.loads(evaluation.evaluation_context_json or "{}")
    except (TypeError, ValueError):
        context_snapshot = {}
    application = PromotionOutcomeApplication.query.filter_by(
        promotion_evaluation_id=evaluation.id,
    ).first()
    return render_template(
        "admin/promotion_rules_evaluation_detail.html",
        evaluation=evaluation,
        application=application,
        is_final_level=is_final_academic_year_level(evaluation.academic_year_level_id),
        is_final_evaluation=bool(evaluation.exam and evaluation.exam.is_final_evaluation),
        destination_years=_promotion_rules_years(),
        destination_levels=AcademicYearLevel.query.filter_by(is_active=True).order_by(AcademicYearLevel.academic_year_id, AcademicYearLevel.sort_order, AcademicYearLevel.name).all(),
        destination_classes=AcademicYearClass.query.filter_by(is_active=True).order_by(AcademicYearClass.academic_year_level_id, AcademicYearClass.sort_order, AcademicYearClass.name).all(),
        critical_results=critical_results,
        rule_snapshot=rule_snapshot,
        context_snapshot=context_snapshot,
    )


@admin_bp.route("/promotion-rules/evaluations/<int:evaluation_id>/apply", methods=["POST"])
@login_required
@config_center_required
def promotion_rules_apply_outcome(evaluation_id):
    """Apply only the evaluated PASS/FAIL outcome; never move enrollment."""
    try:
        apply_academic_outcome(
            evaluation_id,
            applied_by=current_user.id if current_user.is_authenticated else None,
            notes=request.form.get("notes") or None,
        )
        audit("Promotion Outcome", f"Applied evaluation {evaluation_id}; enrollment was not transitioned")
        db.session.commit()
        flash("Academic outcome applied. Enrollment was not moved; choose an explicit next action.", "success")
    except (PromotionValidationError, ValueError) as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Promotion outcome application failed")
        flash("The academic outcome could not be applied. No changes were saved.", "danger")
    return redirect(url_for("admin.promotion_rules_evaluation_detail", evaluation_id=evaluation_id))


@admin_bp.route("/promotion-rules/evaluations/<int:evaluation_id>/transition", methods=["POST"])
@login_required
@config_center_required
def promotion_rules_transition_outcome(evaluation_id):
    """Execute promotion, repeat, or final-level graduation after approval."""
    action = (request.form.get("action") or "").strip().lower()
    try:
        transition_applied_outcome(
            evaluation_id,
            action=action,
            destination_academic_year_id=request.form.get("destination_academic_year_id", type=int),
            destination_academic_year_level_id=request.form.get("destination_academic_year_level_id", type=int),
            destination_academic_year_class_id=request.form.get("destination_academic_year_class_id", type=int),
            destination_academic_section_id=request.form.get("destination_academic_section_id", type=int),
            performed_by=current_user.id if current_user.is_authenticated else None,
            notes=request.form.get("notes") or None,
        )
        audit("Promotion Transition", f"Executed {action} from evaluation {evaluation_id}")
        db.session.commit()
        flash("The approved academic outcome was executed and recorded.", "success")
    except (PromotionValidationError, ValueError) as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Promotion outcome transition failed")
        flash("The academic transition could not be completed. No changes were saved.", "danger")
    return redirect(url_for("admin.promotion_rules_evaluation_detail", evaluation_id=evaluation_id))


@admin_bp.route("/promotion-rules/bulk-transition", methods=["GET", "POST"])
@login_required
@config_center_required
def promotion_rules_bulk_transition():
    """Preview and atomically execute exact-evaluation whole-class outcomes."""
    values = request.form if request.method == "POST" else request.args
    year_id = values.get("source_academic_year_id", type=int)
    level_id = values.get("source_academic_year_level_id", type=int)
    class_id = values.get("source_academic_year_class_id", type=int)
    exam_id = values.get("exam_id", type=int)
    action = (values.get("action") or "promotion").strip().lower()
    destination_year_id = values.get("destination_academic_year_id", type=int)
    destination_level_id = values.get("destination_academic_year_level_id", type=int)
    destination_class_id = values.get("destination_academic_year_class_id", type=int)
    destination_section_id = values.get("destination_academic_section_id", type=int)
    years = _promotion_rules_years()
    levels = year_levels(year_id) if year_id else []
    classes = year_classes_for_year(year_id, level_id) if level_id else []
    exams = (
        Exam.query.filter_by(academic_year_id=year_id, is_active=True)
        .order_by(Exam.sort_order, Exam.name, Exam.id).all()
        if year_id else []
    )
    destination_levels = year_levels(destination_year_id) if destination_year_id else []
    destination_classes = year_classes_for_year(destination_year_id, destination_level_id) if destination_level_id else []
    plan = None
    error_message = None
    mode = values.get("mode")
    has_scope = year_id and level_id and class_id and exam_id and (
        action == "graduation" or (destination_year_id and destination_level_id and destination_class_id)
    )
    if mode in {"preview", "execute"} and has_scope:
        try:
            plan = plan_evaluation_transition(
                year_id, level_id, class_id, exam_id,
                action=action,
                destination_academic_year_id=destination_year_id,
                destination_academic_year_level_id=destination_level_id,
                destination_academic_year_class_id=destination_class_id,
                destination_academic_section_id=destination_section_id,
            )
            if mode == "execute":
                if request.form.get("confirm_transition") != "on":
                    raise PromotionValidationError("Confirm the reviewed exact-evaluation list before execution")
                created = execute_evaluation_transition_plan(
                    plan,
                    performed_by=current_user.id if current_user.is_authenticated else None,
                    notes=request.form.get("notes") or None,
                )
                audit("Promotion Bulk Outcome", f"Executed {action} for {len(created)} students from exam {exam_id}")
                db.session.commit()
                flash(f"{len(created)} exact evaluated outcome(s) were executed atomically.", "success")
                return redirect(url_for("admin.promotion_rules_bulk_transition"))
        except (PromotionValidationError, ValueError) as exc:
            db.session.rollback()
            error_message = str(exc)
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Bulk evaluation transition failed")
            error_message = "The reviewed bulk outcome could not be completed. No records were changed."
    elif mode in {"preview", "execute"}:
        error_message = "Select the complete source scope, exact exam, action, and destination where required."
    if error_message:
        flash(error_message, "danger")
    return render_template(
        "admin/promotion_rules_bulk_transition.html",
        years=years,
        levels=levels,
        classes=classes,
        exams=exams,
        destination_levels=destination_levels,
        destination_classes=destination_classes,
        plan=plan,
        error_message=error_message,
        values={
            "year_id": year_id,
            "level_id": level_id,
            "class_id": class_id,
            "exam_id": exam_id,
            "action": action,
            "destination_year_id": destination_year_id,
            "destination_level_id": destination_level_id,
            "destination_class_id": destination_class_id,
            "destination_section_id": destination_section_id,
        },
    )


@admin_bp.route("/config-center/result-settings")
@login_required
def config_result_settings():
    """Result Settings Management"""
    return redirect(url_for('admin.config_center', section='result-settings'))


@admin_bp.route("/config-center/system-defaults")
@login_required
def config_system_defaults():
    """System Defaults Management"""
    return redirect(url_for('admin.config_center', section='system-defaults'))


@admin_bp.route("/config-center/audit-logs")
@login_required
def config_audit_logs():
    """Audit Logs View"""
    return redirect(url_for('admin.config_center', section='audit-logs'))


@admin_bp.route("/config-center/archive")
@login_required
def config_archive():
    """Archive Management"""
    return redirect(url_for('admin.config_center', section='archive'))


# Configuration Center CRUD API Endpoints
@admin_bp.route("/config-center/api/academic-years", methods=["POST"])
@login_required
def config_create_academic_year():
    """Create new academic year"""
    from flask import jsonify

    data = request.get_json(silent=True) or {}
    name = data.get('name', '').strip()

    if not name:
        return jsonify({'success': False, 'message': 'Name is required'})

    try:
        # Check if academic year already exists
        existing = AcademicYear.query.filter_by(name=name).first()
        if existing:
            return jsonify({'success': False, 'message': 'Academic year already exists'})

        academic_year = AcademicYear(
            name=name,
            is_current=False
        )
        db.session.add(academic_year)
        db.session.commit()

        audit("Configuration Center", f"Created academic year: {name}")
        return jsonify({'success': True, 'message': 'Academic year created successfully', 'data': {'id': academic_year.id, 'name': academic_year.name}})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/academic-years/<int:year_id>", methods=["PUT"])
@login_required
def config_update_academic_year(year_id):
    """Update academic year"""
    from flask import jsonify

    data = request.get_json(silent=True) or {}
    year = AcademicYear.query.get_or_404(year_id)
    name = data.get('name', year.name).strip()
    if not name:
        return jsonify({'success': False, 'message': 'Name is required'})
    if _duplicate_exists(AcademicYear, {'name': name}, exclude_id=year.id):
        return jsonify({'success': False, 'message': 'Academic year already exists'})
    old_name = year.name
    year.name = name

    try:
        db.session.commit()
        _audit_config_change("Configuration Center Updated", "academic-years", year, old_value=old_name, new_value=year.name)
        return jsonify({'success': True, 'message': 'Academic year updated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/academic-years/<int:year_id>/activate", methods=["POST"])
@login_required
def config_activate_academic_year(year_id):
    """Set academic year as current"""
    from flask import jsonify

    year = AcademicYear.query.get_or_404(year_id)

    try:
        # Deactivate all other years
        AcademicYear.query.update({'is_current': False})

        # Activate this year
        year.is_current = True
        db.session.commit()

        audit("Configuration Center", f"Activated academic year: {year.name}")
        return jsonify({'success': True, 'message': 'Academic year activated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/academic-years/<int:year_id>/deactivate", methods=["POST"])
@login_required
def config_deactivate_academic_year(year_id):
    """Deactivate academic year"""
    from flask import jsonify

    year = AcademicYear.query.get_or_404(year_id)

    try:
        year.is_current = False
        db.session.commit()

        audit("Configuration Center", f"Deactivated academic year: {year.name}")
        return jsonify({'success': True, 'message': 'Academic year deactivated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/exam-types", methods=["POST"])
@login_required
def config_create_exam_type():
    """Create new exam type"""
    from flask import jsonify

    data = request.get_json(silent=True) or {}
    name = data.get('name', '').strip()
    short_code = data.get('short_code', '').strip()
    weight_percentage = _parse_float(data.get('weight_percentage'), 0.0)
    academic_year_id = _parse_int(data.get('academic_year_id'))
    is_final_evaluation = data.get('is_final_evaluation') in {True, 1, '1', 'true', 'on', 'yes'}

    if not name:
        return jsonify({'success': False, 'message': 'Name is required'})
    if not academic_year_id or not AcademicYear.query.get(academic_year_id):
        return jsonify({'success': False, 'message': 'Academic year is required'})

    try:
        if _duplicate_exists(Exam, {'name': name, 'academic_year_id': academic_year_id}):
            return jsonify({'success': False, 'message': 'Exam type already exists for this academic year'})
        exam = Exam(
            name=name,
            short_code=short_code,
            weight_percentage=weight_percentage,
            academic_year_id=academic_year_id,
            is_active=True,
            is_final_evaluation=is_final_evaluation,
        )
        db.session.add(exam)
        db.session.commit()

        audit("Configuration Center", f"Created exam type: {name}")
        return jsonify({'success': True, 'message': 'Exam type created successfully', 'data': {'id': exam.id, 'name': exam.name}})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/year-levels", methods=["GET"])
@login_required
def config_year_levels():
    """Return year-scoped levels for cascading Setup forms."""
    year_id = _parse_int(request.args.get("year_id"))
    if not year_id or not db.session.get(AcademicYear, year_id):
        return jsonify({'success': False, 'message': 'Academic year is required', 'data': []}), 400
    return jsonify({
        'success': True,
        'data': [
            {
                'id': item.id,
                'name': item.name,
                'academic_year_id': item.academic_year_id,
                'school_stage': item.school_stage,
                'classes': [
                    {'id': cls.id, 'name': cls.name, 'school_shift': cls.school_shift}
                    for cls in year_classes(item.id)
                ],
            }
            for item in year_levels(year_id)
        ],
    })


def _validated_subject_available_class_ids(payload, year_level):
    if "available_class_ids" not in payload:
        return None, None
    raw_ids = payload.get("available_class_ids")
    if not isinstance(raw_ids, list):
        return None, "Xogta fasallada lama aqbalin."
    try:
        available_ids = {int(value) for value in raw_ids}
    except (TypeError, ValueError):
        return None, "Aqoonsiga fasalku sax ma aha."
    valid_ids = {item.id for item in year_classes(year_level.id)}
    if not available_ids.issubset(valid_ids):
        return None, "Fasallada la doortay kuma wada jiraan heerka maaddadan."
    return available_ids, None


def _sync_subject_class_exclusions(subject, year_level, available_ids):
    """Apply class availability without dropping exclusions for inactive sibling classes."""
    active_classes = year_classes(year_level.id)
    active_ids = {item.id for item in active_classes}
    existing = AcademicYearClassSubjectExclusion.query.filter_by(
        academic_year_subject_id=subject.id
    ).all()
    existing_class_ids = {row.academic_year_class_id for row in existing}
    class_rows = {
        item.id: item
        for item in AcademicYearClass.query.filter(
            AcademicYearClass.id.in_(existing_class_ids or {-1})
        ).all()
    }
    kept_ids = set()
    for row in existing:
        linked_class = class_rows.get(row.academic_year_class_id)
        if not linked_class or linked_class.academic_year_level_id != year_level.id:
            db.session.delete(row)
        elif row.academic_year_class_id in active_ids and row.academic_year_class_id in available_ids:
            db.session.delete(row)
        else:
            kept_ids.add(row.academic_year_class_id)

    for class_id in active_ids - available_ids - kept_ids:
        db.session.add(AcademicYearClassSubjectExclusion(
            academic_year_class_id=class_id,
            academic_year_subject_id=subject.id,
        ))


@admin_bp.route("/config-center/api/exam-types/<int:exam_id>", methods=["PUT"])
@login_required
def config_update_exam_type(exam_id):
    """Update exam type"""
    from flask import jsonify

    data = request.get_json(silent=True) or {}
    exam = Exam.query.get_or_404(exam_id)

    name = data.get('name', exam.name).strip()
    academic_year_id = _parse_int(data.get('academic_year_id'), exam.academic_year_id)
    if not name:
        return jsonify({'success': False, 'message': 'Name is required'})
    if not academic_year_id or not AcademicYear.query.get(academic_year_id):
        return jsonify({'success': False, 'message': 'Academic year is required'})
    if _duplicate_exists(Exam, {'name': name, 'academic_year_id': academic_year_id}, exclude_id=exam.id):
        return jsonify({'success': False, 'message': 'Exam type already exists for this academic year'})

    is_final_evaluation = data.get(
        'is_final_evaluation', exam.is_final_evaluation
    ) in {True, 1, '1', 'true', 'on', 'yes'}
    old_value = {
        'name': exam.name,
        'academic_year_id': exam.academic_year_id,
        'short_code': exam.short_code,
        'weight_percentage': exam.weight_percentage,
        'is_final_evaluation': exam.is_final_evaluation,
    }
    exam.name = name
    exam.short_code = data.get('short_code', exam.short_code)
    exam.weight_percentage = _parse_float(data.get('weight_percentage'), exam.weight_percentage)
    exam.academic_year_id = academic_year_id
    exam.is_final_evaluation = is_final_evaluation

    try:
        db.session.commit()
        _audit_config_change(
            "Configuration Center Updated",
            "exam-types",
            exam,
            old_value=old_value,
            new_value={
                'name': exam.name,
                'academic_year_id': exam.academic_year_id,
                'short_code': exam.short_code,
                'weight_percentage': exam.weight_percentage,
                'is_final_evaluation': exam.is_final_evaluation,
            },
        )
        return jsonify({'success': True, 'message': 'Exam type updated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/exam-types/<int:exam_id>/activate", methods=["POST"])
@login_required
def config_activate_exam_type(exam_id):
    """Activate exam type"""
    exam = Exam.query.get_or_404(exam_id)
    try:
        exam.is_active = True
        db.session.commit()
        _audit_config_change("Configuration Center Activated", "exam-types", exam)
        return jsonify({'success': True, 'message': 'Exam type activated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/exam-types/<int:exam_id>/deactivate", methods=["POST"])
@login_required
def config_deactivate_exam_type(exam_id):
    """Deactivate exam type before archive/delete"""
    exam = Exam.query.get_or_404(exam_id)
    try:
        exam.is_active = False
        db.session.commit()
        _audit_config_change("Configuration Center Deactivated", "exam-types", exam)
        return jsonify({'success': True, 'message': 'Exam type deactivated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/levels", methods=["POST"])
@login_required
def config_create_level():
    """Create new academic level"""
    from flask import jsonify

    data = request.get_json(silent=True) or {}
    name = data.get('name', '').strip()
    sort_order = _parse_int(data.get('sort_order'))
    academic_year_id = _parse_int(data.get('academic_year_id'))
    school_stage = str(data.get('school_stage', '')).strip().lower()

    if not name:
        return jsonify({'success': False, 'message': 'Name is required'})
    if not academic_year_id or not db.session.get(AcademicYear, academic_year_id):
        return jsonify({'success': False, 'message': 'Academic year is required'})
    if school_stage not in AcademicYearLevel.SCHOOL_STAGE_VALUES:
        return jsonify({'success': False, 'message': 'School stage is required'})

    try:
        from sqlalchemy import func
        if _duplicate_exists(AcademicYearLevel, {'name': name, 'academic_year_id': academic_year_id}):
            return jsonify({'success': False, 'message': 'Academic level already exists for this academic year'})
        max_sort = db.session.query(func.max(AcademicYearLevel.sort_order)).filter_by(academic_year_id=academic_year_id).scalar() or 0

        level = AcademicLevel.query.filter_by(name=name).first()
        if not level:
            level = AcademicLevel(
                name=name, is_active=True, sort_order=sort_order if sort_order is not None else max_sort + 1
            )
            db.session.add(level)
            db.session.flush()
        year_level = AcademicYearLevel(
            academic_year_id=academic_year_id,
            legacy_level_id=level.id,
            name=name,
            school_stage=school_stage,
            is_active=True,
            sort_order=sort_order if sort_order is not None else max_sort + 1,
        )
        db.session.add(year_level)
        db.session.commit()

        audit("Configuration Center", f"Created academic level: {name}")
        return jsonify({'success': True, 'message': 'Academic level created successfully', 'data': {'id': year_level.id, 'name': year_level.name, 'school_stage': year_level.school_stage}})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/levels/<int:level_id>", methods=["PUT"])
@login_required
def config_update_level(level_id):
    """Update academic level"""
    from flask import jsonify

    data = request.get_json(silent=True) or {}
    level = AcademicYearLevel.query.get_or_404(level_id)

    name = data.get('name', level.name).strip()
    academic_year_id = _parse_int(data.get('academic_year_id'), level.academic_year_id)
    school_stage = str(data.get('school_stage', level.school_stage or '')).strip().lower()
    if not name:
        return jsonify({'success': False, 'message': 'Name is required'})
    if not academic_year_id or not db.session.get(AcademicYear, academic_year_id):
        return jsonify({'success': False, 'message': 'Academic year is required'})
    if school_stage not in AcademicYearLevel.SCHOOL_STAGE_VALUES:
        return jsonify({'success': False, 'message': 'School stage is required'})
    if academic_year_id != level.academic_year_id and (
        AcademicYearClass.query.filter_by(academic_year_level_id=level.id).first()
        or AcademicYearSubject.query.filter_by(academic_year_level_id=level.id).first()
    ):
        return jsonify({
            'success': False,
            'message': 'Academic level with mapped classes or subjects cannot move to another academic year',
        })
    if _duplicate_exists(AcademicYearLevel, {'name': name, 'academic_year_id': academic_year_id}, exclude_id=level.id):
        return jsonify({'success': False, 'message': 'Academic level already exists for this academic year'})
    old_value = {'name': level.name, 'school_stage': level.school_stage, 'sort_order': level.sort_order, 'is_active': level.is_active}
    level.name = name
    level.school_stage = school_stage
    level.academic_year_id = academic_year_id
    if 'sort_order' in data:
        level.sort_order = _parse_int(data.get('sort_order'), level.sort_order)
    if 'is_active' in data:
        level.is_active = bool(data.get('is_active'))

    try:
        db.session.commit()
        _audit_config_change("Configuration Center Updated", "levels", level, old_value=old_value, new_value={'name': level.name, 'school_stage': level.school_stage, 'sort_order': level.sort_order, 'is_active': level.is_active})
        return jsonify({'success': True, 'message': 'Academic level updated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/levels/<int:level_id>/activate", methods=["POST"])
@login_required
def config_activate_level(level_id):
    """Activate academic level"""
    from flask import jsonify

    level = AcademicYearLevel.query.get_or_404(level_id)

    try:
        level.is_active = True
        db.session.commit()

        audit("Configuration Center", f"Activated academic level: {level.name}")
        return jsonify({'success': True, 'message': 'Academic level activated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/levels/<int:level_id>/deactivate", methods=["POST"])
@login_required
def config_deactivate_level(level_id):
    """Deactivate academic level"""
    from flask import jsonify

    level = AcademicYearLevel.query.get_or_404(level_id)

    try:
        level.is_active = False
        db.session.commit()

        audit("Configuration Center", f"Deactivated academic level: {level.name}")
        return jsonify({'success': True, 'message': 'Academic level deactivated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/classes", methods=["POST"])
@login_required
def config_create_class():
    """Create new academic class inside a level"""
    data = request.get_json(silent=True) or {}
    name = data.get('name', '').strip()
    academic_year_id = _parse_int(data.get('academic_year_id'))
    year_level_id = _parse_int(data.get('academic_year_level_id'))
    sort_order = _parse_int(data.get('sort_order'))
    school_shift = str(data.get('school_shift') or '').strip().lower() or None

    if not name:
        return jsonify({'success': False, 'message': 'Class name is required'})
    if school_shift not in {None, 'morning', 'afternoon'}:
        return jsonify({'success': False, 'message': 'Choose gelin hore, gelin dambe, or leave the class unassigned.'})
    year_level = validate_year_level(academic_year_id, year_level_id)
    if not year_level:
        return jsonify({'success': False, 'message': 'Academic year and matching academic level are required'})

    try:
        if _duplicate_exists(AcademicYearClass, {'name': name, 'academic_year_level_id': year_level.id}):
            return jsonify({'success': False, 'message': 'Class already exists in this academic year level'})
        from sqlalchemy import func
        max_sort = db.session.query(func.max(AcademicYearClass.sort_order)).filter_by(academic_year_level_id=year_level.id).scalar() or 0
        legacy_class = _get_or_create_legacy_class(
            name,
            year_level.legacy_level_id,
            sort_order if sort_order is not None else max_sort + 1,
        )
        academic_class = AcademicYearClass(
            name=name,
            academic_year_level_id=year_level.id,
            school_shift=school_shift,
            legacy_class_id=legacy_class.id if legacy_class else None,
            sort_order=sort_order if sort_order is not None else max_sort + 1,
            is_active=True,
        )
        db.session.add(academic_class)
        db.session.commit()
        _audit_config_change("Configuration Center Created", "classes", academic_class)
        return jsonify({'success': True, 'message': 'Class created successfully', 'data': {'id': academic_class.id, 'name': academic_class.name}})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/classes/<int:class_id>", methods=["PUT"])
@login_required
def config_update_class(class_id):
    """Update academic class"""
    data = request.get_json(silent=True) or {}
    academic_class = AcademicYearClass.query.get_or_404(class_id)
    name = data.get('name', academic_class.name).strip()
    academic_year_id = _parse_int(data.get('academic_year_id'), academic_class.academic_year_level.academic_year_id)
    year_level_id = _parse_int(data.get('academic_year_level_id'), academic_class.academic_year_level_id)

    if not name:
        return jsonify({'success': False, 'message': 'Class name is required'})
    year_level = validate_year_level(academic_year_id, year_level_id)
    if not year_level:
        return jsonify({'success': False, 'message': 'Academic year and matching academic level are required'})
    if _duplicate_exists(AcademicYearClass, {'name': name, 'academic_year_level_id': year_level.id}, exclude_id=academic_class.id):
        return jsonify({'success': False, 'message': 'Class already exists in this academic year level'})

    school_shift = str(data.get('school_shift', academic_class.school_shift) or '').strip().lower() or None
    if school_shift not in {None, 'morning', 'afternoon'}:
        return jsonify({'success': False, 'message': 'Choose gelin hore, gelin dambe, or leave the class unassigned.'})
    if school_shift != academic_class.school_shift:
        enrollment_ids = db.session.query(StudentEnrollment.id).filter_by(
            academic_year_class_id=academic_class.id
        )
        scoped_history = (
            db.session.query(BehaviorEvent.id)
            .join(BehaviorSession, BehaviorSession.id == BehaviorEvent.behavior_session_id)
            .filter(
                BehaviorEvent.student_enrollment_id.in_(enrollment_ids),
                BehaviorSession.applicable_shift != 'all',
            )
            .first()
            or db.session.query(BehaviorAttendanceRecord.id)
            .join(BehaviorSession, BehaviorSession.id == BehaviorAttendanceRecord.behavior_session_id)
            .filter(
                BehaviorAttendanceRecord.student_enrollment_id.in_(enrollment_ids),
                BehaviorSession.applicable_shift != 'all',
            )
            .first()
        )
        if scoped_history:
            return jsonify({
                'success': False,
                'message': 'Fasalkan gelinkiisa lama beddeli karo; wuxuu leeyahay xog Behavior/Attendance oo session gelin gaar ah ku xiran.',
            }), 409
    sort_order = _parse_int(data.get('sort_order'), academic_class.sort_order)
    legacy_class, bridge_error = _repair_legacy_class_scope(
        academic_class,
        name,
        year_level.legacy_level_id,
        sort_order,
    )
    if bridge_error:
        return jsonify({'success': False, 'message': bridge_error}), 409

    old_value = {'name': academic_class.name, 'academic_year_level_id': academic_class.academic_year_level_id, 'school_shift': academic_class.school_shift, 'sort_order': academic_class.sort_order, 'is_active': academic_class.is_active}
    academic_class.name = name
    academic_class.academic_year_level_id = year_level.id
    academic_class.school_shift = school_shift
    academic_class.legacy_class_id = legacy_class.id if legacy_class else None
    academic_class.sort_order = sort_order
    if 'is_active' in data:
        academic_class.is_active = bool(data.get('is_active'))

    try:
        db.session.commit()
        _audit_config_change("Configuration Center Updated", "classes", academic_class, old_value=old_value, new_value={'name': academic_class.name, 'academic_year_level_id': academic_class.academic_year_level_id, 'school_shift': academic_class.school_shift, 'sort_order': academic_class.sort_order, 'is_active': academic_class.is_active})
        return jsonify({'success': True, 'message': 'Class updated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/classes/<int:class_id>/activate", methods=["POST"])
@login_required
def config_activate_class(class_id):
    academic_class = AcademicYearClass.query.get_or_404(class_id)
    try:
        academic_class.is_active = True
        db.session.commit()
        _audit_config_change("Configuration Center Activated", "classes", academic_class)
        return jsonify({'success': True, 'message': 'Class activated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/classes/<int:class_id>/deactivate", methods=["POST"])
@login_required
def config_deactivate_class(class_id):
    academic_class = AcademicYearClass.query.get_or_404(class_id)
    try:
        academic_class.is_active = False
        db.session.commit()
        _audit_config_change("Configuration Center Deactivated", "classes", academic_class)
        return jsonify({'success': True, 'message': 'Class deactivated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/subjects/<int:subject_id>/activate", methods=["POST"])
@login_required
def config_activate_subject(subject_id):
    subject = AcademicYearSubject.query.get_or_404(subject_id)
    try:
        subject.is_active = True
        db.session.commit()
        _audit_config_change("Configuration Center Activated", "subjects", subject)
        return jsonify({'success': True, 'message': 'Subject activated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/subjects/<int:subject_id>/deactivate", methods=["POST"])
@login_required
def config_deactivate_subject(subject_id):
    subject = AcademicYearSubject.query.get_or_404(subject_id)
    try:
        subject.is_active = False
        db.session.commit()
        _audit_config_change("Configuration Center Deactivated", "subjects", subject)
        return jsonify({'success': True, 'message': 'Subject deactivated (archived) successfully. You can now delete it permanently if needed.'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/subjects/<int:subject_id>/class-availability", methods=["PUT"])
@login_required
def config_update_subject_class_availability(subject_id):
    """Save class-specific availability without changing the level offering."""
    subject = db.session.get(AcademicYearSubject, subject_id)
    if not subject:
        return jsonify({'success': False, 'message': 'Maaddada lama helin.'}), 404
    if not subject.is_active or subject.subject_kind != 'exam':
        return jsonify({'success': False, 'message': 'Kaliya maaddo imtixaan oo firfircoon ayaa fasal-gaar looga maamuli karaa.'}), 409

    payload = request.get_json(silent=True) or {}
    raw_ids = payload.get('available_class_ids')
    if not isinstance(raw_ids, list):
        return jsonify({'success': False, 'message': 'Xogta fasallada lama aqbalin.'}), 400
    try:
        available_ids = {int(value) for value in raw_ids}
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'Aqoonsiga fasalku sax ma aha.'}), 400

    active_classes = year_classes(subject.academic_year_level_id)
    active_class_ids = {item.id for item in active_classes}
    if not available_ids.issubset(active_class_ids):
        return jsonify({'success': False, 'message': 'Fasallada la doortay kuma wada jiraan heerka maaddadan.'}), 400

    existing = {
        row.academic_year_class_id: row
        for row in AcademicYearClassSubjectExclusion.query.filter(
            AcademicYearClassSubjectExclusion.academic_year_subject_id == subject.id,
            AcademicYearClassSubjectExclusion.academic_year_class_id.in_(active_class_ids or {-1}),
        ).all()
    }
    previous_available = sorted(active_class_ids - set(existing))
    expected_excluded = active_class_ids - available_ids
    if expected_excluded == set(existing):
        return jsonify({'success': True, 'message': 'Isbeddel cusub ma jiro.'})

    try:
        for class_id, exclusion in existing.items():
            if class_id in available_ids:
                db.session.delete(exclusion)
        for class_id in expected_excluded - set(existing):
            db.session.add(AcademicYearClassSubjectExclusion(
                academic_year_class_id=class_id,
                academic_year_subject_id=subject.id,
            ))
        _audit_config_change(
            'Configuration Center Subject Class Availability Updated',
            'subjects',
            subject,
            old_value={'available_class_ids': previous_available},
            new_value={'available_class_ids': sorted(available_ids)},
            reason='Class-specific subject availability; saved results and existing records are retained.',
        )
        db.session.commit()
        return jsonify({'success': True, 'message': 'Helitaanka maaddada fasallada waa la kaydiyey.'})
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception('Could not update class-specific subject availability')
        return jsonify({'success': False, 'message': 'Isbeddelka lama kaydin. Dib u eeg fasalka iyo maaddada.'}), 500


@admin_bp.route("/config-center/api/subjects", methods=["POST"])
@login_required
def config_create_subject():
    """Create new subject"""
    from flask import jsonify

    data = request.get_json(silent=True) or {}
    name = data.get('name', '').strip()
    pdf_short_name = str(data.get('pdf_short_name') or '').strip()
    academic_year_id = _parse_int(data.get('academic_year_id'))
    year_level_id = _parse_int(data.get('academic_year_level_id'))
    subject_kind = str(data.get('subject_kind') or 'exam').strip().lower()
    max_score = _parse_float(data.get('max_score'), 100.0)
    sort_order = _parse_int(data.get('sort_order'))

    if not name:
        return jsonify({'success': False, 'message': 'Name is required'})
    if len(pdf_short_name) > 40:
        return jsonify({'success': False, 'message': 'Magaca gaaban ee PDF-ku kama badnaan karo 40 xaraf.'})
    if subject_kind not in ('exam', 'behavior'):
        return jsonify({'success': False, 'message': 'Subject kind must be exam or behavior'})
    year_level = validate_year_level(academic_year_id, year_level_id)
    if not year_level:
        return jsonify({'success': False, 'message': 'Academic year and matching academic level are required'})
    available_class_ids = None
    if subject_kind == 'exam':
        available_class_ids, selection_error = _validated_subject_available_class_ids(data, year_level)
        if selection_error:
            return jsonify({'success': False, 'message': selection_error}), 400
        if available_class_ids is None:
            available_class_ids = {item.id for item in year_classes(year_level.id)}

    try:
        from sqlalchemy import func
        if _duplicate_exists(AcademicYearSubject, {'name': name, 'academic_year_id': academic_year_id, 'academic_year_level_id': year_level.id}):
            return jsonify({'success': False, 'message': 'Subject already exists for this academic year level'})
        max_sort_query = db.session.query(func.max(AcademicYearSubject.sort_order)).filter_by(academic_year_id=academic_year_id, academic_year_level_id=year_level.id)
        max_sort = max_sort_query.scalar() or 0

        legacy_subject = None
        if subject_kind == 'exam' and year_level.legacy_level_id:
            legacy_subject = _get_or_create_legacy_subject(
                name,
                year_level.legacy_level_id,
                max_score,
                sort_order if sort_order is not None else max_sort + 1,
            )
        subject = AcademicYearSubject(
            name=name,
            pdf_short_name=pdf_short_name or None,
            academic_year_id=academic_year_id,
            academic_year_level_id=year_level.id,
            subject_kind=subject_kind,
            legacy_subject_id=legacy_subject.id if legacy_subject else None,
            max_score=0 if subject_kind == 'behavior' else max_score,
            sort_order=sort_order if sort_order is not None else max_sort + 1,
        )
        db.session.add(subject)
        db.session.flush()
        if subject_kind == 'exam':
            _sync_subject_class_exclusions(subject, year_level, available_class_ids)
        db.session.commit()

        audit("Configuration Center", f"Created subject: {name}; available classes: {sorted(available_class_ids) if subject_kind == 'exam' else 'not applicable'}")
        return jsonify({'success': True, 'message': 'Subject created successfully', 'data': {'id': subject.id, 'name': subject.name, 'pdf_short_name': subject.pdf_short_name, 'subject_kind': subject.subject_kind}})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/subjects/<int:subject_id>", methods=["PUT"])
@login_required
def config_update_subject(subject_id):
    """Update subject"""
    from flask import jsonify

    data = request.get_json(silent=True) or {}
    subject = AcademicYearSubject.query.get_or_404(subject_id)

    name = str(data.get('name', subject.name) or '').strip()
    pdf_short_name = str(data.get('pdf_short_name', getattr(subject, 'pdf_short_name', None)) or '').strip()
    academic_year_id = _parse_int(data.get('academic_year_id'), subject.academic_year_id)
    year_level_id = _parse_int(data.get('academic_year_level_id'), subject.academic_year_level_id)
    if not name:
        return jsonify({'success': False, 'message': 'Name is required'})
    if len(pdf_short_name) > 40:
        return jsonify({'success': False, 'message': 'Magaca gaaban ee PDF-ku kama badnaan karo 40 xaraf.'})
    year_level = validate_year_level(academic_year_id, year_level_id)
    if not year_level:
        return jsonify({'success': False, 'message': 'Academic year and matching academic level are required'})
    if _duplicate_exists(AcademicYearSubject, {'name': name, 'academic_year_id': academic_year_id, 'academic_year_level_id': year_level.id}, exclude_id=subject.id):
        return jsonify({'success': False, 'message': 'Subject already exists for this academic year level'})

    subject_kind = str(data.get('subject_kind', getattr(subject, 'subject_kind', 'exam')) or 'exam').strip().lower()
    if subject_kind not in ('exam', 'behavior'):
        return jsonify({'success': False, 'message': 'Subject kind must be exam or behavior'})
    available_class_ids = None
    if subject_kind == 'exam':
        available_class_ids, selection_error = _validated_subject_available_class_ids(data, year_level)
        if selection_error:
            return jsonify({'success': False, 'message': selection_error}), 400
    old_year_level_id = subject.academic_year_level_id
    old_subject_kind = getattr(subject, 'subject_kind', 'exam')
    old_class_ids = {item.id for item in year_classes(old_year_level_id)} if old_subject_kind == 'exam' else set()
    old_excluded_ids = {
        row.academic_year_class_id
        for row in AcademicYearClassSubjectExclusion.query.filter_by(
            academic_year_subject_id=subject.id
        ).all()
    }
    old_value = {
        'name': subject.name,
        'pdf_short_name': getattr(subject, 'pdf_short_name', None),
        'academic_year_id': subject.academic_year_id,
        'academic_year_level_id': old_year_level_id,
        'subject_kind': old_subject_kind,
        'max_score': float(subject.max_score or 0),
        'sort_order': subject.sort_order,
        'available_class_ids': sorted(old_class_ids - old_excluded_ids) if old_subject_kind == 'exam' else None,
    }
    subject.name = name
    subject.pdf_short_name = pdf_short_name or None
    subject.academic_year_id = academic_year_id
    subject.academic_year_level_id = year_level.id
    subject.subject_kind = subject_kind
    subject.max_score = (
        0 if subject_kind == 'behavior'
        else _parse_float(data.get('max_score'), float(subject.max_score or 100))
    )
    subject.sort_order = _parse_int(data.get('sort_order'), subject.sort_order)

    try:
        # A subject moved to another level must not retain a legacy Subject
        # from its former level. Results still reference the legacy bridge,
        # so repair/create it before committing the year-aware edit. Keep the
        # whole bridge operation inside this transaction so a conflict rolls
        # back the pending year-aware changes and returns a useful response.
        existing_results = Result.query.filter_by(subject_id=subject.legacy_subject_id).count() if subject.legacy_subject_id else 0
        if subject_kind == 'behavior' and subject.legacy_subject_id and existing_results:
            db.session.rollback()
            return jsonify({'success': False, 'message': 'This examination subject has recorded results and cannot be converted to a behavior subject. Create a new behavior subject instead.'})
        if subject_kind == 'behavior':
            subject.legacy_subject_id = None
        elif year_level.legacy_level_id:
            if _legacy_subject_bridge_needs_repair(
                subject,
                name,
                year_level.legacy_level_id,
            ):
                legacy_subject = _get_or_create_legacy_subject(
                    name,
                    year_level.legacy_level_id,
                    subject.max_score,
                    subject.sort_order,
                )
                subject.legacy_subject_id = legacy_subject.id

        if subject_kind == 'behavior':
            AcademicYearClassSubjectExclusion.query.filter_by(
                academic_year_subject_id=subject.id
            ).delete(synchronize_session=False)
        elif available_class_ids is not None:
            _sync_subject_class_exclusions(subject, year_level, available_class_ids)
        elif old_year_level_id != year_level.id:
            _sync_subject_class_exclusions(
                subject,
                year_level,
                {item.id for item in year_classes(year_level.id)},
            )

        if subject_kind == 'exam':
            new_class_ids = {item.id for item in year_classes(year_level.id)}
            new_excluded_ids = {
                row.academic_year_class_id
                for row in AcademicYearClassSubjectExclusion.query.filter_by(
                    academic_year_subject_id=subject.id
                ).all()
            }
            new_available_class_ids = sorted(
                available_class_ids if available_class_ids is not None
                else new_class_ids - new_excluded_ids
            )
        else:
            new_available_class_ids = None

        db.session.commit()
        _audit_config_change("Configuration Center Updated", "subjects", subject, old_value=old_value, new_value={'name': subject.name, 'pdf_short_name': subject.pdf_short_name, 'academic_year_id': subject.academic_year_id, 'academic_year_level_id': subject.academic_year_level_id, 'subject_kind': subject.subject_kind, 'max_score': float(subject.max_score or 0), 'sort_order': subject.sort_order, 'available_class_ids': new_available_class_ids})
        return jsonify({
            'success': True,
            'message': 'Subject updated successfully',
            'data': {
                'id': subject.id,
                'name': subject.name,
                'pdf_short_name': subject.pdf_short_name,
                'max_score': float(subject.max_score or 0),
                'sort_order': subject.sort_order,
                'academic_year_id': subject.academic_year_id,
                'academic_year_level_id': subject.academic_year_level_id,
                'subject_kind': subject.subject_kind,
            },
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/<string:item_type>/<int:item_id>/delete", methods=["POST"])
@login_required
def config_delete_item(item_type, item_id):
    """Delete configuration item (with dependency check)"""
    Model = _config_model(item_type)
    if not Model:
        return jsonify({'success': False, 'message': 'Invalid item type'})

    item = Model.query.get_or_404(item_id)
    force = request.args.get('force') == 'true'

    # The old query-string force bypass is intentionally retired.  Normal
    # delete remains unchanged; irreversible purges use the authenticated,
    # dependency-aware HUGE FORCE DELETE endpoint below.
    if force:
        return jsonify({
            'success': False,
            'message': 'Use HUGE FORCE DELETE from the archived record actions.'
        }), 400

    if not force:
        if _config_item_is_active(item_type, item):
            return jsonify({'success': False, 'message': 'Active item protected. Deactivate this item before archive or permanent delete.'})

        dependencies = _config_dependencies(item_type, item_id)
        if dependencies:
            return jsonify({
                'success': False,
                'message': 'Cannot delete item with dependencies',
                'dependencies': dependencies
            })

    try:
        item_name = _item_display_name(item)
        legacy_bridge = None
        if item_type == 'subjects' and isinstance(item, AcademicYearSubject):
            legacy_bridge = (
                Subject,
                "subjects.id",
                item.legacy_subject_id,
                AcademicYearSubject.__tablename__,
            )
        elif item_type == 'levels' and isinstance(item, AcademicYearLevel):
            legacy_bridge = (
                AcademicLevel,
                "academic_levels.id",
                item.legacy_level_id,
                AcademicYearLevel.__tablename__,
            )
        elif item_type == 'classes' and isinstance(item, AcademicYearClass):
            legacy_bridge = (
                AcademicClass,
                "academic_classes.id",
                item.legacy_class_id,
                AcademicYearClass.__tablename__,
            )
        db.session.delete(item)
        # Surface FK/dependency failures before any success response is
        # possible. The session rollback below restores the full operation.
        db.session.flush()

        legacy_bridge_deleted = False
        retained_references = []
        if legacy_bridge:
            legacy_bridge_deleted, retained_references = _remove_orphaned_legacy_record(
                *legacy_bridge,
                item_id,
            )
        audit_details = f"Deleted {item_type}: {item_name} (Force={force})"
        if retained_references:
            audit_details += "; shared legacy bridge retained"
        audit("Configuration Center", audit_details)
        db.session.commit()

        # Verify the committed state with a fresh SQL statement, rather than
        # trusting the ORM identity map or a UI success message.
        remaining = db.session.execute(
            select(func.count()).select_from(Model.__table__).where(
                Model.__table__.c.id == item_id
            )
        ).scalar_one()
        if remaining:
            raise RuntimeError(
                f"Permanent deletion verification failed for {item_type} {item_id}."
            )
        if legacy_bridge_deleted:
            legacy_model, _, legacy_bridge_id, _ = legacy_bridge
            bridge_remaining = db.session.execute(
                select(func.count()).select_from(legacy_model.__table__).where(
                    legacy_model.__table__.c.id == legacy_bridge_id
                )
            ).scalar_one()
            if bridge_remaining:
                raise RuntimeError(
                    f"Permanent deletion verification failed for legacy bridge {legacy_model.__tablename__} {legacy_bridge_id}."
                )

        message = 'Item deleted successfully'
        if retained_references:
            message += ' The shared legacy record was retained because other records still use it.'
        return jsonify({'success': True, 'message': message})
    except Exception as e:
        db.session.rollback()
        # Log full stack trace server-side for developer reference
        current_app.logger.exception(f"Force delete error for {item_type} ID {item_id}: {str(e)}")
        # Return a clean, non-technical message to the user
        return jsonify({
            'success': False,
            'message': 'Deletion blocked by database constraints. Some active dependencies could not be safely cleared.'
        })


@admin_bp.route("/config-center/api/<string:item_type>/<int:item_id>/archive", methods=["POST"])
@login_required
def config_archive_item(item_type, item_id):
    """Archive configuration item (soft delete)"""
    Model = _config_model(item_type)
    if not Model:
        return jsonify({'success': False, 'message': 'Invalid item type'})

    item = Model.query.get_or_404(item_id)
    if _config_item_is_active(item_type, item):
        return jsonify({'success': False, 'message': 'Active configuration cannot be archived. Deactivate it first.'})
    if not hasattr(item, 'is_current') and not hasattr(item, 'is_active'):
        return jsonify({'success': False, 'message': 'Archive is not supported for this item type with the current database model.'})

    try:
        # Archive by setting is_active/is_current to False
        if hasattr(item, 'is_current'):
            item.is_current = False
        if hasattr(item, 'is_active'):
            item.is_active = False

        db.session.commit()

        _audit_config_change("Configuration Center Archived", item_type, item)
        return jsonify({'success': True, 'message': 'Item archived successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/<string:item_type>/<int:item_id>/restore", methods=["POST"])
@login_required
def config_restore_item(item_type, item_id):
    """Restore archived configuration item"""
    Model = _config_model(item_type)
    if not Model:
        return jsonify({'success': False, 'message': 'Invalid item type'})

    item = Model.query.get_or_404(item_id)
    if item_type == 'academic-years':
        return jsonify({'success': False, 'message': 'Academic years are restored by using Set as Current.'})
    if not hasattr(item, 'is_active'):
        return jsonify({'success': False, 'message': 'Restore is not supported for this item type with the current database model.'})

    try:
        # Restore by setting is_active to True
        if hasattr(item, 'is_active'):
            item.is_active = True

        db.session.commit()

        _audit_config_change("Configuration Center Restored", item_type, item)
        return jsonify({'success': True, 'message': 'Item restored successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@admin_bp.route("/config-center/api/<string:item_type>/<int:item_id>/dependencies", methods=["GET"])
@login_required
def config_item_dependencies(item_type, item_id):
    """Return real dependency information for configuration lifecycle decisions."""
    Model = _config_model(item_type)
    if not Model:
        return jsonify({'success': False, 'message': 'Invalid item type'}), 404
    item = Model.query.get_or_404(item_id)
    dependencies = _config_dependencies(item_type, item_id)
    return jsonify({
        'success': True,
        'item': {'id': item.id, 'name': _item_display_name(item), 'status': _config_status(item_type, item)},
        'dependencies': dependencies,
        'has_dependencies': bool(dependencies),
        'is_active': _config_item_is_active(item_type, item),
    })


@admin_bp.route(
    "/config-center/api/<string:item_type>/<int:item_id>/huge-force-delete/scan",
    methods=["GET"],
)
@login_required
def config_huge_force_delete_scan(item_type, item_id):
    """Run the read-only dependency report for the final purge stage."""
    if current_user.role not in {"admin", "super_admin"}:
        return jsonify({'success': False, 'message': 'Administrator authorization is required.'}), 403
    try:
        report = scan_dependencies(item_type, item_id)
        return jsonify({'success': True, 'report': report})
    except PurgeValidationError as exc:
        return jsonify({'success': False, 'message': str(exc)}), 400
    except Exception:
        current_app.logger.exception("HUGE FORCE DELETE dependency scan failed")
        return jsonify({'success': False, 'message': 'Dependency scan failed. No data was changed.'}), 500


@admin_bp.route(
    "/config-center/api/<string:item_type>/<int:item_id>/huge-force-delete",
    methods=["POST"],
)
@login_required
def config_huge_force_delete(item_type, item_id):
    """Permanently purge one archived configuration entity atomically."""
    if current_user.role not in {"admin", "super_admin"}:
        return jsonify({'success': False, 'message': 'Administrator authorization is required.'}), 403

    data = request.get_json(silent=True) or {}
    if data.get('acknowledged') is not True:
        return jsonify({'success': False, 'message': 'You must acknowledge that this operation cannot be undone.'}), 400
    if str(data.get('confirmation', '')).strip().upper() != 'HUGE FORCE DELETE':
        return jsonify({'success': False, 'message': 'Type HUGE FORCE DELETE exactly to continue.'}), 400

    password = str(data.get('password', '') or '')
    if not password or not current_user.check_password(password):
        return jsonify({'success': False, 'message': 'Administrator password is incorrect.'}), 400

    item = _config_model(item_type)
    if item is None:
        return jsonify({'success': False, 'message': 'Invalid item type.'}), 404
    if item_type != 'academic-years':
        return jsonify({
            'success': False,
            'message': 'HUGE FORCE DELETE is currently available for archived Academic Years only.'
        }), 400
    target = item.query.get_or_404(item_id)
    target_name = _item_display_name(target)

    try:
        report, deleted_count = purge_academic_year(item_id)
        audit(
            "HUGE FORCE DELETE",
            json.dumps({
                'status': 'success',
                'entity_type': item_type,
                'entity_id': item_id,
                'target_name': target_name,
                'deleted_record_count': deleted_count,
                'dependency_categories': {
                    item['category']: item['count']
                    for item in report['dependencies']
                    if not item['retained']
                },
            }),
        )
        db.session.commit()
        return jsonify({
            'success': True,
            'message': f'Permanent purge completed successfully. {deleted_count:,} related records were permanently deleted.',
            'deleted_record_count': deleted_count,
        })
    except PurgeValidationError as exc:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception("HUGE FORCE DELETE failed for %s/%s", item_type, item_id)
        try:
            audit(
                "HUGE FORCE DELETE",
                json.dumps({
                    'status': 'failed',
                    'entity_type': item_type,
                    'entity_id': item_id,
                    'target_name': target_name,
                }),
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({
            'success': False,
            'message': 'Permanent purge failed and the entire transaction was rolled back. No partial deletion was committed.',
        }), 500
