"""Taysiir core school-exam paper registry.

The module is intentionally separate from SSN routes and models.  Teachers
submit exam papers here; authorised reviewers return or approve them; the
printing queue exposes approved papers only.
"""

from datetime import datetime
from functools import wraps
from io import BytesIO
import json
from pathlib import Path
import re
from time import perf_counter
from uuid import uuid4

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, send_file, session, url_for
from flask_login import current_user, login_required
from sqlalchemy import and_, false, func, or_, true
from sqlalchemy.orm import defer, joinedload, selectinload
from werkzeug.utils import secure_filename

from . import db
from .books_storage import R2_PREFIX, r2_bucket, r2_client, r2_enabled, r2_key
from .models import (
    AcademicClass,
    AcademicLevel,
    AcademicYear,
    AcademicYearClass,
    AcademicYearLevel,
    AcademicYearSubject,
    Exam,
    SchoolExamPortalAccount,
    SchoolExamSubmissionAttachment,
    SchoolExamReviewerScope,
    SchoolExamSubmission,
    SchoolExamSubmissionEvent,
    SchoolExamTeacherAssignment,
    Subject,
    Teacher,
)
from .teacher_portal import get_current_teacher, teacher_login_required, teacher_theme
from .teacher_services import get_teacher_settings
from .services import get_exam_marking_configuration
from .workspace_context import WORKSPACE_SSN, current_workspace


exam_registry_teacher_bp = Blueprint("exam_registry_teacher", __name__)
exam_registry_admin_bp = Blueprint("exam_registry_admin", __name__)
exam_review_portal_bp = Blueprint("exam_review_portal", __name__)
exam_print_portal_bp = Blueprint("exam_print_portal", __name__)

REVIEW_SESSION_KEY = "school_exam_reviewer_account_id"
PRINT_SESSION_KEY = "school_exam_printer_account_id"

ALLOWED_PAPER_EXTENSIONS = {"pdf", "doc", "docx", "ppt", "pptx"}
MAX_PAPER_BYTES = 50 * 1024 * 1024
MAX_PAPER_BATCH_BYTES = 50 * 1024 * 1024
PORTAL_PASSWORD_PATTERN = re.compile(r"^[A-Za-z0-9]+$")
PAPER_STATUS_LABELS = {
    "draft": "Qabyo",
    "submitted": "La gudbiyey",
    "under_review": "Dib-u-eegis",
    "returned": "Loo celiyey",
    "approved": "La ansixiyey",
    "printed": "La daabacay",
    "archived": "La tirtiray",
}
PAPER_STATUS_TONES = {
    "draft": "neutral",
    "submitted": "blue",
    "under_review": "violet",
    "returned": "amber",
    "approved": "green",
    "printed": "teal",
    "archived": "slate",
}


def _now():
    return datetime.utcnow()


def _storage_root():
    root = Path(current_app.instance_path) / "exam_registry_papers"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _exam_paper_r2_enabled():
    """Use object storage for papers when production has it configured.

    Books and exam papers have separate rollout switches. The automatic mode
    intentionally detects a complete R2 configuration so an old books setting
    cannot force every exam upload into a large PostgreSQL binary column.
    """
    backend = str(current_app.config.get("EXAM_PAPER_STORAGE_BACKEND", "auto")).strip().lower()
    if backend == "db":
        return False
    configured = all(current_app.config.get(key) for key in (
        "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME",
    ))
    if backend == "r2":
        return configured
    return configured or r2_enabled()


def _safe_paper_path(submission):
    """Return a readable paper source from persistent or legacy storage."""
    if not submission.storage_path:
        abort(404)
    # A legacy row may already have been backfilled without changing its old
    # path. Prefer the durable copy whenever it exists.
    if submission.file_blob:
        return BytesIO(bytes(submission.file_blob))
    if submission.storage_path.startswith("db:"):
        abort(404)
    if submission.storage_path.startswith(R2_PREFIX):
        try:
            response = r2_client().get_object(
                Bucket=r2_bucket(),
                Key=r2_key(submission.storage_path),
            )
            return BytesIO(response["Body"].read())
        except Exception:
            current_app.logger.warning("Unable to read exam paper from R2", exc_info=True)
            abort(404)
    root = _storage_root().resolve()
    path = (Path(current_app.instance_path) / submission.storage_path).resolve()
    if root not in path.parents or not path.is_file():
        abort(404)
    # Preserve papers created before the persistent-storage fix when their
    # legacy local file is still present on this instance.
    try:
        submission.file_blob = path.read_bytes()
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.warning("Unable to backfill legacy exam paper", exc_info=True)
    return path


def _file_details(upload):
    if not upload or not upload.filename:
        return None, "Faylka imtixaanka waa qasab."
    original = secure_filename(upload.filename)[:255]
    suffix = Path(original).suffix.lower().lstrip(".")
    if suffix not in ALLOWED_PAPER_EXTENSIONS:
        return None, "Faylka waa inuu noqdaa PDF, DOC, DOCX, PPT ama PPTX."
    try:
        upload.stream.seek(0, 2)
        size = upload.stream.tell()
        upload.stream.seek(0)
    except (AttributeError, OSError):
        size = 0
    if size <= 0:
        return None, "Faylka aad gelisay waa madhan yahay."
    if size > MAX_PAPER_BYTES:
        return None, "Fayl kasta kama weynaan karo 50 MB."
    return {"original": original, "suffix": suffix, "size": size, "upload": upload}, None


def _file_details_list(uploads):
    """Validate a multi-file exam upload as one bounded submission."""
    uploads = [upload for upload in (uploads or []) if upload and upload.filename]
    if not uploads:
        return None, "Ugu yaraan hal fayl imtixaan waa qasab."
    details = []
    total_size = 0
    for upload in uploads:
        info, error = _file_details(upload)
        if error:
            return None, error
        details.append(info)
        total_size += info["size"]
    if total_size > MAX_PAPER_BATCH_BYTES:
        return None, "Wadarta faylasha hal gudbin kama weynaan karto 50 MB."
    return details, None


def _save_paper(upload_info):
    started = perf_counter()
    name = f"{uuid4().hex}.{upload_info['suffix']}"
    upload = upload_info["upload"]
    upload.stream.seek(0)
    body = upload.stream.read(MAX_PAPER_BYTES + 1)
    if len(body) > MAX_PAPER_BYTES:
        raise ValueError("Fayl kasta kama weynaan karo 50 MB.")
    if _exam_paper_r2_enabled():
        key = f"exam-registry/papers/{name}"
        r2_client().put_object(
            Bucket=r2_bucket(),
            Key=key,
            Body=body,
            ContentType=upload.mimetype or "application/octet-stream",
        )
        path = f"{R2_PREFIX}{key}"
        current_app.logger.info(
            "exam_registry_upload storage=r2 bytes=%d elapsed_ms=%.1f",
            len(body), (perf_counter() - started) * 1000,
        )
        return path, None

    # Render's instance filesystem is ephemeral. Store the bounded upload
    # paper in PostgreSQL when R2 is not configured so metadata and file cannot
    # become separated after a restart or deploy. Production should configure
    # R2; this fallback is deliberately retained for local and recovery paths.
    current_app.logger.warning(
        "exam_registry_upload storage=postgres_blob bytes=%d elapsed_ms=%.1f; configure EXAM_PAPER_STORAGE_BACKEND=r2 for faster production uploads",
        len(body), (perf_counter() - started) * 1000,
    )
    return f"db:{uuid4().hex}", body


def _save_upload_set(upload_infos):
    """Save the primary file and any additional files, cleaning up on failure."""
    saved = []
    try:
        for info in upload_infos:
            storage_path, file_blob = _save_paper(info)
            saved.append((info, storage_path, file_blob))
    except Exception:
        for _, storage_path, _ in saved:
            _delete_paper(storage_path)
        raise
    return saved


def _submission_file_source(submission, file_id=None):
    """Return the primary file or an authorized additional attachment."""
    if file_id is None:
        return submission
    attachment = next((item for item in submission.attachments if item.id == file_id), None)
    return attachment or abort(404)


def _delete_paper(storage_path):
    if not storage_path:
        return
    if storage_path.startswith(R2_PREFIX):
        try:
            r2_client().delete_object(Bucket=r2_bucket(), Key=r2_key(storage_path))
        except Exception:
            current_app.logger.warning("Unable to remove replaced exam paper from R2", exc_info=True)
        return
    if storage_path.startswith("db:"):
        return
    try:
        path = (Path(current_app.instance_path) / storage_path).resolve()
        root = _storage_root().resolve()
        if root in path.parents and path.is_file():
            path.unlink()
    except OSError:
        current_app.logger.warning("Unable to remove replaced exam paper", exc_info=True)


def _add_event(
    submission,
    event_type,
    actor_user=None,
    actor_teacher=None,
    actor_portal_account=None,
    status_from=None,
    status_to=None,
    note=None,
):
    actor_name = None
    if actor_user:
        actor_name = actor_user.full_name or actor_user.username
    elif actor_teacher:
        actor_name = actor_teacher.full_name
    elif actor_portal_account:
        actor_name = actor_portal_account.full_name or actor_portal_account.username
    db.session.add(SchoolExamSubmissionEvent(
        submission=submission,
        actor_user_id=getattr(actor_user, "id", None),
        actor_teacher_id=getattr(actor_teacher, "id", None),
        actor_exam_portal_account_id=getattr(actor_portal_account, "id", None),
        event_type=event_type,
        status_from=status_from,
        status_to=status_to,
        note=(note or "")[:1000] or None,
        actor_name=actor_name,
    ))


def _teacher_context(teacher, page_title):
    return {
        "teacher": teacher,
        "page_title": page_title,
        "active_endpoint": request.endpoint,
        "teacher_can": lambda permission: True,
        "teacher_theme": teacher_theme(),
        "teacher_settings": get_teacher_settings(),
    }


def _form_options(teacher):
    assignments = SchoolExamTeacherAssignment.query.filter_by(
        teacher_id=teacher.id,
        is_active=True,
    ).options(
        joinedload(SchoolExamTeacherAssignment.academic_level),
        joinedload(SchoolExamTeacherAssignment.school_class).joinedload(AcademicClass.academic_level),
        joinedload(SchoolExamTeacherAssignment.subject),
    ).order_by(SchoolExamTeacherAssignment.id).all()
    years = AcademicYear.query.order_by(AcademicYear.is_current.desc(), AcademicYear.id.desc()).all()
    # The canonical ``Exam`` rows are the exam types used by this registry.
    # Do not expose every active exam to a teacher: only exams present in an
    # active exact assignment may be selected in the teacher portal.
    assigned_exam_ids = {assignment.exam_id for assignment in assignments}
    exams = Exam.query.filter(
        Exam.is_active.is_(True),
        Exam.id.in_(assigned_exam_ids or {-1}),
    ).order_by(Exam.sort_order, Exam.name).all()
    # The class is the authoritative bridge for the level. Older teacher
    # assignments may retain a stale level id after a core class was repaired;
    # never let that stale value put a class name into the Heerka selector.
    canonical_levels = {
        item.school_class.academic_level_id: item.school_class.academic_level
        for item in assignments
        if item.school_class and item.school_class.academic_level
    }
    classes_by_id = {item.academic_class_id: item.school_class for item in assignments if item.school_class}
    subjects_by_id = {item.subject_id: item.subject for item in assignments if item.subject}
    levels = sorted(canonical_levels.values(), key=lambda item: (item.sort_order, item.name))
    classes = sorted(classes_by_id.values(), key=lambda item: (item.sort_order, item.name))
    subjects = sorted(subjects_by_id.values(), key=lambda item: (item.sort_order, item.name))
    year_scope_names = {
        (item.academic_year_id, item.legacy_level_id): item.name
        for item in AcademicYearLevel.query.filter(
            AcademicYearLevel.academic_year_id.in_({assignment.academic_year_id for assignment in assignments}),
            AcademicYearLevel.is_active.is_(True),
        ).all()
        if item.legacy_level_id and item.name
    }
    assignment_scopes = []
    for assignment in assignments:
        school_class = assignment.school_class
        canonical_level = school_class.academic_level if school_class else None
        if not school_class or not canonical_level:
            current_app.logger.warning(
                "school_exam_assignment_missing_class_level assignment_id=%s class_id=%s",
                assignment.id,
                assignment.academic_class_id,
            )
            continue
        assignment_scopes.append({
            "id": assignment.id,
            "year_id": assignment.academic_year_id,
            "exam_id": assignment.exam_id,
            "level_id": canonical_level.id,
            "class_id": assignment.academic_class_id,
            "subject_id": assignment.subject_id,
            "level_name": year_scope_names.get(
                (assignment.academic_year_id, canonical_level.id),
                canonical_level.name,
            ),
            "class_name": school_class.name,
            "subject_name": assignment.subject.name if assignment.subject else "",
            "max_marks": _marking_limit_for_scope(
                assignment.academic_year,
                assignment.exam,
                school_class,
                assignment.subject,
            ),
        })
    return years, exams, levels, classes, subjects, assignment_scopes


def _selected_scope(teacher):
    try:
        year_id = int(request.form.get("academic_year_id", "0"))
        exam_id = int(request.form.get("exam_id", "0"))
        class_id = int(request.form.get("academic_class_id", "0"))
        subject_id = int(request.form.get("subject_id", "0"))
    except (TypeError, ValueError):
        raise ValueError("Dooro sanad, imtixaan, fasal iyo maaddo sax ah.")
    year = db.session.get(AcademicYear, year_id)
    exam = db.session.get(Exam, exam_id)
    school_class = db.session.get(AcademicClass, class_id)
    subject = db.session.get(Subject, subject_id)
    if not all((year, exam, school_class, subject)):
        raise ValueError("Mid ka mid ah xogta scope-ka ma jiro.")
    if not exam.is_active or exam.academic_year_id != year.id:
        raise ValueError("Imtixaanka iyo sannad-dugsiyeedka isma laha.")
    assignment = SchoolExamTeacherAssignment.query.filter_by(
        teacher_id=teacher.id,
        academic_year_id=year.id,
        exam_id=exam.id,
        academic_class_id=school_class.id,
        subject_id=subject.id,
        is_active=True,
    ).first()
    if not assignment:
        raise ValueError("Isku-darkan heerka, fasalka iyo maaddada kuma jiro xilsaaristaada macallin.")
    selected_level = (request.form.get("academic_level_id") or "").strip()
    if selected_level:
        try:
            if int(selected_level) != school_class.academic_level_id:
                raise ValueError("Heerka iyo fasalka la doortay isma laha.")
        except (TypeError, ValueError) as error:
            if isinstance(error, ValueError) and str(error) == "Heerka iyo fasalka la doortay isma laha.":
                raise
            raise ValueError("Dooro heer iyo fasal sax ah.")
    if assignment.academic_level_id != school_class.academic_level_id:
        current_app.logger.warning(
            "school_exam_assignment_level_repaired_on_use assignment_id=%s old_level_id=%s new_level_id=%s class_id=%s",
            assignment.id,
            assignment.academic_level_id,
            school_class.academic_level_id,
            school_class.id,
        )
        assignment.academic_level_id = school_class.academic_level_id
        db.session.flush()
    return year, exam, school_class, subject


def _marking_limit_for_scope(year, exam, school_class, subject):
    """Resolve the authoritative maximum for this exact core exam scope."""
    cache = getattr(g, "_exam_marking_limit_cache", None)
    if cache is None:
        cache = g._exam_marking_limit_cache = {}
    cache_key = (
        getattr(exam, "id", None),
        getattr(school_class, "academic_level_id", None),
        getattr(subject, "id", None),
    )
    if cache_key in cache:
        return cache[cache_key]
    configuration = get_exam_marking_configuration(
        exam,
        academic_level_id=school_class.academic_level_id if school_class else None,
    )
    if configuration and configuration.default_full_marks:
        result = float(configuration.default_full_marks)
    else:
        subject_max = float(getattr(subject, "max_score", 0) or 0)
        result = subject_max if subject_max > 0 else 100.0
    cache[cache_key] = result
    return result


def _form_structure(max_marks_limit=None):
    """Validate and normalize the reference form's sections and other marks."""
    sections_raw = (request.form.get("sections_json") or "").strip()
    extras_raw = (request.form.get("other_marks_json") or "").strip()
    if not sections_raw:
        value = float((request.form.get("max_marks") or str(max_marks_limit or 100)).replace(",", "."))
        if value <= 0 or value > 1000:
            raise ValueError("Wadarta dhibcuhu waa inay u dhexeeyaan 0 iyo 1000.")
        if max_marks_limit is not None:
            if value > max_marks_limit + 0.0001:
                raise ValueError(f"Wadarta dhibcuhu kama badnaan karto xadka maamulka ee {max_marks_limit:.2f}.")
            if value < max_marks_limit - 0.0001:
                raise ValueError(
                    f"Wadarta dhibcuhu waa inay si buuxda u noqotaa {max_marks_limit:.2f}. "
                    f"Hadda waa {value:.2f}; waxaa ka dhiman {max_marks_limit - value:.2f}."
                )
        return [], [], value
    try:
        sections = json.loads(sections_raw)
        extras = json.loads(extras_raw or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        raise ValueError("Qaab-dhismeedka imtixaanka lama akhrin karo.")
    if not isinstance(sections, list) or not 1 <= len(sections) <= 10:
        raise ValueError("Dooro 1 ilaa 10 qaybood oo imtixaan ah.")
    if not isinstance(extras, list):
        raise ValueError("Darajooyinka kale qaab sax ah kuma jiraan.")
    section_total = 0.0
    for section in sections:
        if not isinstance(section, dict) or not (section.get("question_type") or "").strip():
            raise ValueError("Qayb kasta dooro nooca su'aasha.")
        try:
            questions = int(section.get("questions"))
            marks = float(str(section.get("marks_per_question")).replace(",", "."))
        except (TypeError, ValueError):
            raise ValueError("Tirada su'aalaha iyo dhibcaha qayb kasta waa inay sax noqdaan.")
        if questions < 1 or questions > 1000 or marks <= 0 or marks > 1000:
            raise ValueError("Tirada su'aalaha iyo dhibcaha qayb kasta waa inay noqdaan kuwo macquul ah.")
        section_total += questions * marks
    other_total = 0.0
    normalized_extras = []
    for extra in extras:
        if not isinstance(extra, dict):
            raise ValueError("Darajooyinka kale qaab sax ah kuma jiraan.")
        name = str(extra.get("name") or "").strip()
        try:
            raw_marks = extra.get("marks")
            value = 0.0 if raw_marks in (None, "") else float(str(raw_marks).replace(",", "."))
        except (TypeError, ValueError):
            raise ValueError("Dhibcaha darajooyinka kale waa inay sax noqdaan.")
        if value < 0 or value > 1000:
            raise ValueError("Dhibcaha darajooyinka kale waa inay u dhexeeyaan 0 iyo 1000.")
        # Safafka darajooyinka kale waa ikhtiyaari. Saf gebi ahaan madhan ha
        # noqon qalad; magac ayaa loo baahan yahay marka dhibco la geliyo.
        if not name and value == 0:
            continue
        if not name:
            raise ValueError("Darajo kasta oo dhibco leh magac sii ama ka saar.")
        normalized_extras.append({"name": name, "marks": value})
        other_total += value
    total = section_total + other_total
    if total <= 0 or total > 1000:
        raise ValueError("Wadarta guud waa inay u dhexeyso 0 iyo 1000.")
    if max_marks_limit is not None:
        if total > max_marks_limit + 0.0001:
            raise ValueError(f"Wadarta dhibcuhu kama badnaan karto xadka maamulka ee {max_marks_limit:.2f}.")
        if total < max_marks_limit - 0.0001:
            difference = max_marks_limit - total
            raise ValueError(
                f"Wadarta dhibcuhu waa inay si buuxda u noqotaa {max_marks_limit:.2f}. "
                f"Hadda waa {total:.2f}; waxaa ka dhiman {difference:.2f}."
            )
    return sections, normalized_extras, total


def _exam_form_state_from_request():
    """Keep the teacher's inputs visible when server-side validation fails."""
    def parsed_list(field):
        try:
            value = json.loads((request.form.get(field) or "[]").strip() or "[]")
            return value if isinstance(value, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            return []

    return {
        "academic_year_id": (request.form.get("academic_year_id") or "").strip(),
        "exam_id": (request.form.get("exam_id") or "").strip(),
        "academic_level_id": (request.form.get("academic_level_id") or "").strip(),
        "academic_class_id": (request.form.get("academic_class_id") or "").strip(),
        "subject_id": (request.form.get("subject_id") or "").strip(),
        "duration_minutes": (request.form.get("duration_minutes") or "").strip(),
        "title": (request.form.get("title") or "").strip(),
        "sections": parsed_list("sections_json"),
        "other_marks": parsed_list("other_marks_json"),
    }


def _form_total_marks():
    return _form_structure()[2]


def _submission_query_for_teacher(teacher, *, include_archived=False):
    query = SchoolExamSubmission.query.options(
        defer(SchoolExamSubmission.file_blob),
        joinedload(SchoolExamSubmission.exam),
        joinedload(SchoolExamSubmission.academic_year),
        joinedload(SchoolExamSubmission.school_class).joinedload(AcademicClass.academic_level),
        joinedload(SchoolExamSubmission.subject),
        selectinload(SchoolExamSubmission.attachments).defer(SchoolExamSubmissionAttachment.file_blob),
        selectinload(SchoolExamSubmission.events),
    ).filter_by(teacher_id=teacher.id)
    if not include_archived:
        query = query.filter(SchoolExamSubmission.status != "archived")
    return query


def _teacher_reviewer_rows(teacher):
    """Return active reviewer accounts whose scopes cover this teacher's papers."""
    assignments = SchoolExamTeacherAssignment.query.filter_by(
        teacher_id=teacher.id,
        is_active=True,
    ).options(
        joinedload(SchoolExamTeacherAssignment.academic_year),
        joinedload(SchoolExamTeacherAssignment.exam),
        joinedload(SchoolExamTeacherAssignment.academic_level),
        joinedload(SchoolExamTeacherAssignment.school_class),
        joinedload(SchoolExamTeacherAssignment.subject),
    ).all()
    if not assignments:
        return []

    accounts = SchoolExamPortalAccount.query.filter_by(
        portal_type="reviewer",
        status="active",
    ).all()
    scopes = SchoolExamReviewerScope.query.filter_by(is_active=True).all()
    scopes_by_account = {}
    for scope in scopes:
        scopes_by_account.setdefault(scope.portal_account_id, []).append(scope)

    rows = []
    for account in accounts:
        matched_assignments = []
        if account.access_scope == "all":
            matched_assignments = assignments
        else:
            account_scopes = scopes_by_account.get(account.id, [])
            for assignment in assignments:
                canonical_level_id = (
                    assignment.school_class.academic_level_id
                    if assignment.school_class and assignment.school_class.academic_level
                    else assignment.academic_level_id
                )
                if any(
                    (scope.teacher_id is None or scope.teacher_id == teacher.id)
                    and (scope.academic_year_id is None or scope.academic_year_id == assignment.academic_year_id)
                    and (scope.exam_id is None or scope.exam_id == assignment.exam_id)
                    and (scope.academic_level_id is None or scope.academic_level_id == canonical_level_id)
                    and (scope.academic_class_id is None or scope.academic_class_id == assignment.academic_class_id)
                    and (scope.subject_id is None or scope.subject_id == assignment.subject_id)
                    for scope in account_scopes
                ):
                    matched_assignments.append(assignment)
        if not matched_assignments:
            continue

        labels = []
        for assignment in matched_assignments:
            label = " · ".join(
                item for item in (
                    assignment.exam.name if assignment.exam else None,
                    assignment.school_class.name if assignment.school_class else None,
                    assignment.subject.name if assignment.subject else None,
                )
                if item
            )
            if label and label not in labels:
                labels.append(label)
        rows.append({
            "account": account,
            "assignment_count": len(matched_assignments),
            "labels": labels,
            "is_all": account.access_scope == "all",
        })
    return rows


def _teacher_has_exact_assignment(teacher, submission):
    """Return whether the teacher still owns this exact resubmission scope."""
    return bool(SchoolExamTeacherAssignment.query.filter_by(
        teacher_id=teacher.id,
        academic_year_id=submission.academic_year_id,
        exam_id=submission.exam_id,
        academic_class_id=submission.academic_class_id,
        subject_id=submission.subject_id,
        is_active=True,
    ).first())


@exam_registry_teacher_bp.before_request
def _teacher_workspace_guard():
    if current_workspace() == WORKSPACE_SSN:
        return redirect(url_for("ssn_exam.index"))


@exam_registry_teacher_bp.route("/", methods=["GET", "POST"], strict_slashes=False)
@teacher_login_required
def index():
    teacher = get_current_teacher()
    if request.method == "POST":
        request_started = perf_counter()
        form_state = _exam_form_state_from_request()
        try:
            year, exam, school_class, subject = _selected_scope(teacher)
            upload_infos, error = _file_details_list(request.files.getlist("paper"))
            if error:
                raise ValueError(error)
            title = (request.form.get("title") or "").strip()[:180]
            title = title or f"{exam.name} · {subject.name} · {school_class.name}"
            duration_raw = (request.form.get("duration_minutes") or "").strip()
            duration = int(duration_raw) if duration_raw else None
            if duration is not None and not 1 <= duration <= 600:
                raise ValueError("Waqtiga imtixaanku waa inuu u dhexeeyaa 1 iyo 600 daqiiqo.")
            marking_limit = _marking_limit_for_scope(year, exam, school_class, subject)
            sections, other_marks, max_marks = _form_structure(marking_limit)
            saved_files = _save_upload_set(upload_infos)
            primary_info, storage_path, file_blob = saved_files[0]
            storage_ready = perf_counter()
            submission = SchoolExamSubmission(
                teacher_id=teacher.id,
                academic_year_id=year.id,
                exam_id=exam.id,
                academic_level_id=school_class.academic_level_id,
                academic_class_id=school_class.id,
                subject_id=subject.id,
                title=title,
                # The selected canonical Exam is the only allowed exam type.
                # Keep the stored snapshot aligned with the assignment even
                # when an old client sends an arbitrary exam_type field.
                exam_type=(exam.name or "Imtixaan").strip()[:40] or "Imtixaan",
                term=(request.form.get("term") or "").strip()[:40] or None,
                duration_minutes=duration,
                max_marks=max_marks,
                sections_json=json.dumps(sections, ensure_ascii=False),
                other_marks_json=json.dumps(other_marks, ensure_ascii=False),
                storage_path=storage_path,
                original_filename=primary_info["original"],
                mime_type=primary_info["upload"].mimetype,
                file_size_bytes=primary_info["size"],
                file_blob=file_blob,
                status="submitted",
                submitted_at=_now(),
            )
            db.session.add(submission)
            db.session.flush()
            for sort_order, (info, attachment_path, attachment_blob) in enumerate(saved_files[1:], start=2):
                submission.attachments.append(SchoolExamSubmissionAttachment(
                    sort_order=sort_order,
                    storage_path=attachment_path,
                    original_filename=info["original"],
                    mime_type=info["upload"].mimetype,
                    file_size_bytes=info["size"],
                    file_blob=attachment_blob,
                ))
            _add_event(submission, "submitted", actor_user=current_user, actor_teacher=teacher, status_to="submitted")
            db_started = perf_counter()
            db.session.commit()
            current_app.logger.info(
                "exam_registry_submit status=submitted storage=%s bytes=%d storage_ms=%.1f db_commit_ms=%.1f total_ms=%.1f",
                "r2" if storage_path.startswith(R2_PREFIX) else "postgres_blob",
                sum(info["size"] for info in upload_infos),
                (storage_ready - request_started) * 1000,
                (perf_counter() - db_started) * 1000,
                (perf_counter() - request_started) * 1000,
            )
            flash("Imtixaanka si guul leh ayaa loogu gudbiyey guddiga dib-u-eegista.", "success")
            return redirect(url_for("exam_registry_teacher.index", submitted="1"))
        except (ValueError, TypeError) as error:
            db.session.rollback()
            context = _teacher_index_context(
                teacher,
                form_state=form_state,
                form_error=str(error),
                open_exam_upload=True,
            )
            return render_template("exam_registry/teacher_index.html", **context)

    context = _teacher_index_context(
        teacher,
        open_exam_upload=request.args.get("upload") == "1",
        exam_submitted=request.args.get("submitted") == "1",
    )
    return render_template("exam_registry/teacher_index.html", **context)


def _teacher_index_context(teacher, *, form_state=None, form_error=None, open_exam_upload=False, exam_submitted=False, trash_mode=False):
    """Build the teacher dashboard context, including the upload modal state."""
    all_submissions = _submission_query_for_teacher(teacher, include_archived=True)
    if trash_mode:
        submissions_query = all_submissions.filter(SchoolExamSubmission.status == "archived")
    else:
        submissions_query = all_submissions.filter(SchoolExamSubmission.status != "archived")
    submissions = submissions_query.order_by(SchoolExamSubmission.updated_at.desc()).all()
    trash_count = all_submissions.filter(SchoolExamSubmission.status == "archived").count()
    years, exams, levels, classes, subjects, assignment_scopes = _form_options(teacher)
    reviewer_rows = _teacher_reviewer_rows(teacher)
    context = _teacher_context(teacher, "Qashinka warqadaha" if trash_mode else "Diiwaanka imtixaannada")
    context.update({
        "submissions": submissions,
        "status_labels": PAPER_STATUS_LABELS,
        "status_tones": PAPER_STATUS_TONES,
        "years": years,
        "exams": exams,
        "levels": levels,
        "classes": classes,
        "subjects": subjects,
        "assignment_scopes": assignment_scopes,
        "reviewer_rows": reviewer_rows,
        "form_state": form_state or {},
        "form_error": form_error,
        "open_exam_upload": open_exam_upload,
        "exam_submitted": exam_submitted,
        "trash_mode": trash_mode,
        "trash_count": trash_count,
    })
    return context


@exam_registry_teacher_bp.route("/trash", strict_slashes=False)
@teacher_login_required
def trash():
    """Show only the teacher's archived papers; files and audit history remain intact."""
    teacher = get_current_teacher()
    context = _teacher_index_context(teacher, trash_mode=True)
    return render_template("exam_registry/teacher_index.html", **context)


@exam_registry_teacher_bp.route("/<int:submission_id>")
@teacher_login_required
def detail(submission_id):
    teacher = get_current_teacher()
    submission = _submission_query_for_teacher(teacher, include_archived=True).filter_by(id=submission_id).first_or_404()
    context = _teacher_context(teacher, "Faahfaahinta imtixaanka")
    context.update({"submission": submission, "events": submission.events, "status_labels": PAPER_STATUS_LABELS, "status_tones": PAPER_STATUS_TONES})
    return render_template("exam_registry/teacher_detail.html", **context)


@exam_registry_teacher_bp.route("/<int:submission_id>/delete", methods=["POST"])
@teacher_login_required
def delete_submission(submission_id):
    """Archive a teacher-owned paper without deleting its file or audit trail."""
    teacher = get_current_teacher()
    submission = _submission_query_for_teacher(teacher, include_archived=True).filter_by(id=submission_id).first_or_404()
    if submission.status == "archived":
        flash("Warqaddan hore ayaa loo tirtiray.", "warning")
        return redirect(url_for("exam_registry_teacher.index"))
    old_status = submission.status
    submission.status = "archived"
    _add_event(
        submission,
        "deleted",
        actor_user=current_user,
        actor_teacher=teacher,
        status_from=old_status,
        status_to="archived",
        note="Macallinku wuxuu tirtiray warqadda. History-ga iyo faylka waa la ilaaliyey.",
    )
    db.session.commit()
    flash("Warqadda waa la tirtiray; history-geeda iyo faylkeedu way sii jiraan.", "success")
    return redirect(url_for("exam_registry_teacher.index"))


@exam_registry_teacher_bp.route("/<int:submission_id>/read")
@teacher_login_required
def read_teacher_paper(submission_id):
    teacher = get_current_teacher()
    submission = _submission_query_for_teacher(teacher, include_archived=True).filter_by(id=submission_id).first_or_404()
    return render_template(
        "exam_registry/paper_reader.html",
        submission=submission,
        portal_title="Akhri imtixaanka",
        back_url=url_for("exam_registry_teacher.index"),
        download_url=url_for("exam_registry_teacher.download_teacher_paper", submission_id=submission.id),
        is_deleted=submission.status == "archived",
    )


@exam_registry_teacher_bp.route("/<int:submission_id>/resubmit", methods=["GET", "POST"])
@teacher_login_required
def resubmit(submission_id):
    teacher = get_current_teacher()
    submission = _submission_query_for_teacher(teacher, include_archived=True).filter_by(id=submission_id).first_or_404()
    if not _teacher_has_exact_assignment(teacher, submission):
        flash("Admin-ku mar dambe uma oggola xilsaarista Heer + Fasal + Maaddo ee paper-kan.", "danger")
        return redirect(url_for("exam_registry_teacher.detail", submission_id=submission.id))
    if submission.status != "returned":
        flash("Kaliya paper loo celiyey ayaa dib loo gudbin karaa.", "warning")
        return redirect(url_for("exam_registry_teacher.detail", submission_id=submission.id))
    years, exams, levels, classes, subjects, assignment_scopes = _form_options(teacher)
    form_state = {}
    form_error = None
    if request.method == "POST":
        form_state = _exam_form_state_from_request()
        try:
            upload_infos, error = _file_details_list(request.files.getlist("paper"))
            if error:
                raise ValueError(error)
            marking_limit = _marking_limit_for_scope(
                submission.academic_year,
                submission.exam,
                submission.school_class,
                submission.subject,
            )
            sections, other_marks, max_marks = _form_structure(marking_limit)
            old_status = submission.status
            old_path = submission.storage_path
            old_attachment_paths = [item.storage_path for item in submission.attachments]
            saved_files = _save_upload_set(upload_infos)
            primary_info, submission.storage_path, submission.file_blob = saved_files[0]
            submission.original_filename = primary_info["original"]
            submission.mime_type = primary_info["upload"].mimetype
            submission.file_size_bytes = primary_info["size"]
            submission.sections_json = json.dumps(sections, ensure_ascii=False)
            submission.other_marks_json = json.dumps(other_marks, ensure_ascii=False)
            submission.max_marks = max_marks
            submission.attachments.clear()
            for sort_order, (info, attachment_path, attachment_blob) in enumerate(saved_files[1:], start=2):
                submission.attachments.append(SchoolExamSubmissionAttachment(
                    sort_order=sort_order,
                    storage_path=attachment_path,
                    original_filename=info["original"],
                    mime_type=info["upload"].mimetype,
                    file_size_bytes=info["size"],
                    file_blob=attachment_blob,
                ))
            submission.status = "submitted"
            submission.version_number += 1
            submission.submitted_at = _now()
            submission.reviewed_at = None
            submission.reviewer_id = None
            submission.reviewer_portal_account_id = None
            submission.review_note = None
            _add_event(submission, "resubmitted", actor_user=current_user, actor_teacher=teacher, status_from=old_status, status_to="submitted")
            db.session.commit()
            _delete_paper(old_path)
            for attachment_path in old_attachment_paths:
                _delete_paper(attachment_path)
            flash("Nuqulka cusub waa la gudbiyey; guddiga ayaa dib u eegi doona.", "success")
            return redirect(url_for("exam_registry_teacher.detail", submission_id=submission.id))
        except (ValueError, TypeError) as error:
            db.session.rollback()
            form_error = str(error)
    context = _teacher_context(teacher, "Dib u gudbi imtixaanka")
    context.update({"years": years, "exams": exams, "levels": levels, "classes": classes, "subjects": subjects, "assignment_scopes": assignment_scopes, "submission": submission, "form_state": form_state, "form_error": form_error})
    return render_template("exam_registry/teacher_form.html", **context)


@exam_registry_teacher_bp.route("/<int:submission_id>/download")
@teacher_login_required
def download_teacher_paper(submission_id):
    teacher = get_current_teacher()
    submission = _submission_query_for_teacher(teacher, include_archived=True).filter_by(id=submission_id).first_or_404()
    paper = _submission_file_source(submission, request.args.get("file_id", type=int))
    return send_file(
        _safe_paper_path(paper),
        as_attachment=request.args.get("inline") != "1",
        download_name=paper.original_filename,
        mimetype=paper.mime_type or "application/octet-stream",
    )


@exam_registry_admin_bp.before_request
def _admin_guard():
    if not current_user.is_authenticated:
        return redirect(url_for("auth.login", next=request.url))
    if current_workspace() == WORKSPACE_SSN:
        return redirect(url_for("ssn_exam.index"))
    if getattr(current_user, "role", None) not in {"admin", "super_admin", "staff"}:
        abort(403)


def _require_admin_permission(*permissions):
    if current_user.role == "super_admin":
        return
    if not any(current_user.has_permission(permission) for permission in permissions):
        abort(403)


def _admin_submission_query():
    return SchoolExamSubmission.query.options(
        joinedload(SchoolExamSubmission.teacher),
        joinedload(SchoolExamSubmission.academic_year),
        joinedload(SchoolExamSubmission.exam),
        joinedload(SchoolExamSubmission.school_class),
        joinedload(SchoolExamSubmission.subject),
        joinedload(SchoolExamSubmission.reviewer),
        selectinload(SchoolExamSubmission.attachments).defer(SchoolExamSubmissionAttachment.file_blob),
    )


@exam_registry_admin_bp.route("/", strict_slashes=False)
def index_admin():
    return redirect(url_for("exam_registry_admin.portal_accounts"))


@exam_registry_admin_bp.route("/review")
def review_queue():
    return redirect(url_for("exam_review_portal.review_portal_login", next=request.path))


@exam_registry_admin_bp.route("/review/<int:submission_id>")
def review_detail(submission_id):
    return redirect(url_for("exam_review_portal.review_portal_login", next=request.path))


@exam_registry_admin_bp.route("/review/<int:submission_id>/action", methods=["POST"])
def review_action(submission_id):
    abort(404)


@exam_registry_admin_bp.route("/print")
def print_queue():
    return redirect(url_for("exam_print_portal.print_portal_login", next=request.path))


@exam_registry_admin_bp.route("/<int:submission_id>/download")
def download_paper(submission_id):
    return redirect(url_for("exam_print_portal.print_portal_login", next=request.path))


@exam_registry_admin_bp.route("/<int:submission_id>/mark-printed", methods=["POST"])
def mark_printed(submission_id):
    abort(404)


# ---------------------------------------------------------------------------
# Isolated reviewer and printer portals
# ---------------------------------------------------------------------------
# These portals deliberately use their own account table and session keys.
# They never call Flask-Login, so a reviewer/printer account cannot inherit an
# administrator session or reach the admin navigation.


def _portal_session_key(portal_type):
    return REVIEW_SESSION_KEY if portal_type == "reviewer" else PRINT_SESSION_KEY


def _portal_login_endpoint(portal_type):
    return (
        "exam_review_portal.review_portal_login"
        if portal_type == "reviewer"
        else "exam_print_portal.print_portal_login"
    )


def _get_portal_account(portal_type):
    account_id = session.get(_portal_session_key(portal_type))
    if not account_id:
        return None
    account = db.session.get(SchoolExamPortalAccount, account_id)
    if not account or not account.is_valid_for(portal_type):
        session.pop(_portal_session_key(portal_type), None)
        return None
    return account


def _portal_required(portal_type):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            account = _get_portal_account(portal_type)
            if not account:
                return redirect(url_for(_portal_login_endpoint(portal_type), next=request.path))
            return view(account, *args, **kwargs)
        return wrapped
    return decorator


def _safe_next_url(value, fallback):
    value = (value or "").strip()
    return value if value.startswith("/") and not value.startswith("//") else fallback


def _portal_login(portal_type, title, subtitle, endpoint_name, next_url=None):
    account = _get_portal_account(portal_type)
    if account:
        return redirect(_safe_next_url(next_url, url_for(endpoint_name)))
    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password") or ""
        account = SchoolExamPortalAccount.query.filter_by(username=username, portal_type=portal_type).first()
        if account and account.is_valid_for(portal_type) and account.check_password(password):
            account.last_login_at = _now()
            session[_portal_session_key(portal_type)] = account.id
            session.modified = True
            db.session.commit()
            return redirect(_safe_next_url(request.form.get("next"), url_for(endpoint_name)))
        flash("Magaca isticmaalaha ama erayga sirta ah waa khalad, ama account-ku wuu xiran yahay.", "danger")
    return render_template(
        "exam_registry/portal_login.html",
        portal_type=portal_type,
        page_title=title,
        portal_subtitle=subtitle,
        next_url=next_url or request.args.get("next", ""),
    )


def _portal_logout(portal_type):
    account = _get_portal_account(portal_type)
    if account:
        account.last_logout_at = _now()
        db.session.commit()
    session.pop(_portal_session_key(portal_type), None)
    return redirect(url_for(_portal_login_endpoint(portal_type)))


def _portal_submission_query():
    return SchoolExamSubmission.query.options(
        defer(SchoolExamSubmission.file_blob),
        joinedload(SchoolExamSubmission.teacher),
        joinedload(SchoolExamSubmission.academic_year),
        joinedload(SchoolExamSubmission.exam),
        joinedload(SchoolExamSubmission.school_class),
        joinedload(SchoolExamSubmission.subject),
        joinedload(SchoolExamSubmission.reviewer_portal_account),
        joinedload(SchoolExamSubmission.printed_by_portal_account),
        selectinload(SchoolExamSubmission.attachments).defer(SchoolExamSubmissionAttachment.file_blob),
    )


def _reviewer_submission_query(account):
    """Apply an account's OR-ed reviewer scopes to the core queue.

    A NULL field in a scope is a deliberate wildcard. An account marked
    restricted with no scope rows sees nothing, which is the secure default
    for newly created reviewer accounts.
    """
    query = _portal_submission_query()
    if account.access_scope == "all":
        return query
    scopes = SchoolExamReviewerScope.query.filter_by(
        portal_account_id=account.id,
        is_active=True,
    ).all()
    if not scopes:
        return query.filter(false())
    scope_conditions = []
    columns = {
        "teacher_id": SchoolExamSubmission.teacher_id,
        "academic_year_id": SchoolExamSubmission.academic_year_id,
        "exam_id": SchoolExamSubmission.exam_id,
        "academic_level_id": SchoolExamSubmission.academic_level_id,
        "academic_class_id": SchoolExamSubmission.academic_class_id,
        "subject_id": SchoolExamSubmission.subject_id,
    }
    for scope in scopes:
        terms = [
            column == getattr(scope, field)
            for field, column in columns.items()
            if getattr(scope, field) is not None
        ]
        scope_conditions.append(and_(*terms) if terms else true())
    return query.filter(or_(*scope_conditions))


def _admin_account_guard():
    if not current_user.is_authenticated:
        return redirect(url_for("auth.login", next=request.url))
    if current_workspace() == WORKSPACE_SSN:
        return redirect(url_for("ssn_exam.index"))
    if getattr(current_user, "role", None) not in {"admin", "super_admin", "staff"}:
        abort(403)
    if current_user.role != "super_admin" and not (
        current_user.has_permission("exam_review") or current_user.has_permission("exam_print")
    ):
        abort(403)
    return None


def _portal_password_error(password):
    if len(password) < 4:
        return "Erayga sirta ah waa inuu ka kooban yahay ugu yaraan 4 xaraf ama tiro."
    if not PORTAL_PASSWORD_PATTERN.fullmatch(password):
        return "Erayga sirta ah wuxuu isticmaali karaa xarfo iyo tirooyin oo keliya."
    return None


def _portal_accounts_for_admin():
    return SchoolExamPortalAccount.query.order_by(
        SchoolExamPortalAccount.portal_type,
        SchoolExamPortalAccount.full_name,
    ).all()


@exam_registry_admin_bp.route("/accounts", methods=["GET", "POST"])
def portal_accounts():
    denied = _admin_account_guard()
    if denied:
        return denied
    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        full_name = (request.form.get("full_name") or "").strip()
        portal_type = (request.form.get("portal_type") or "").strip()
        password = request.form.get("password") or ""
        if portal_type not in SchoolExamPortalAccount.PORTAL_TYPES:
            flash("Dooro portal sax ah: qiimeeye ama daabace.", "danger")
        elif len(username) < 3 or len(full_name) < 2:
            flash("Username-ka iyo magaca oo buuxa waa qasab.", "danger")
        elif _portal_password_error(password):
            flash(_portal_password_error(password), "danger")
        elif SchoolExamPortalAccount.query.filter_by(username=username).first():
            flash("Username-kan hore ayaa loo isticmaalay.", "danger")
        else:
            account = SchoolExamPortalAccount(
                username=username,
                full_name=full_name,
                portal_type=portal_type,
                status="active",
            )
            account.set_password(password)
            db.session.add(account)
            db.session.commit()
            return render_template(
                "exam_registry/admin_accounts.html",
                accounts=_portal_accounts_for_admin(),
                password_reveal={"username": account.username, "password": password, "action": "created"},
            )
    return render_template(
        "exam_registry/admin_accounts.html",
        accounts=_portal_accounts_for_admin(),
    )


@exam_registry_admin_bp.route("/accounts/<int:account_id>/password", methods=["POST"])
def reset_portal_account_password(account_id):
    denied = _admin_account_guard()
    if denied:
        return denied
    account = db.session.get(SchoolExamPortalAccount, account_id) or abort(404)
    password = request.form.get("password") or ""
    error = _portal_password_error(password)
    if error:
        flash(error, "danger")
        return redirect(url_for("exam_registry_admin.portal_accounts"))
    account.set_password(password)
    account.force_password_change = False
    db.session.commit()
    return render_template(
        "exam_registry/admin_accounts.html",
        accounts=_portal_accounts_for_admin(),
        password_reveal={"username": account.username, "password": password, "action": "reset"},
    )


def _exam_review_admin_guard():
    denied = _admin_account_guard()
    if denied:
        return denied
    _require_admin_permission("exam_review")
    return None


def _posted_int(name, *, required=True):
    value = (request.form.get(name) or "").strip()
    if not value:
        if required:
            raise ValueError("Foomka xogtiisa oo dhan buuxi.")
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError("Xulashada foomka ma aha mid sax ah.")


def _assignment_admin_options():
    # Reviewer scopes must use the same year-aware setup source as teacher
    # assignments. Legacy rows that are not mapped to an active year setup are
    # intentionally excluded because they cannot identify a real submission.
    year_levels = AcademicYearLevel.query.filter(
        AcademicYearLevel.is_active.is_(True),
        AcademicYearLevel.legacy_level_id.isnot(None),
    ).options(
        joinedload(AcademicYearLevel.legacy_level),
    ).order_by(
        AcademicYearLevel.academic_year_id,
        AcademicYearLevel.sort_order,
        AcademicYearLevel.name,
    ).all()
    year_classes = AcademicYearClass.query.join(
        AcademicYearLevel,
        AcademicYearClass.academic_year_level_id == AcademicYearLevel.id,
    ).filter(
        AcademicYearClass.is_active.is_(True),
        AcademicYearClass.legacy_class_id.isnot(None),
        AcademicYearLevel.is_active.is_(True),
        AcademicYearLevel.legacy_level_id.isnot(None),
    ).options(
        joinedload(AcademicYearClass.academic_year_level).joinedload(AcademicYearLevel.legacy_level),
        joinedload(AcademicYearClass.legacy_class),
    ).order_by(
        AcademicYearLevel.academic_year_id,
        AcademicYearLevel.sort_order,
        AcademicYearClass.sort_order,
        AcademicYearClass.name,
    ).all()
    year_subjects = AcademicYearSubject.query.join(
        AcademicYearLevel,
        AcademicYearSubject.academic_year_level_id == AcademicYearLevel.id,
    ).filter(
        AcademicYearSubject.is_active.is_(True),
        AcademicYearSubject.subject_kind == "exam",
        AcademicYearSubject.legacy_subject_id.isnot(None),
        AcademicYearLevel.is_active.is_(True),
        AcademicYearLevel.legacy_level_id.isnot(None),
    ).options(
        joinedload(AcademicYearSubject.academic_year_level).joinedload(AcademicYearLevel.legacy_level),
        joinedload(AcademicYearSubject.legacy_subject),
    ).order_by(
        AcademicYearLevel.academic_year_id,
        AcademicYearLevel.sort_order,
        AcademicYearSubject.sort_order,
        AcademicYearSubject.name,
    ).all()
    return {
        "teachers": Teacher.query.filter_by(is_active=True).order_by(Teacher.full_name).all(),
        "years": AcademicYear.query.order_by(AcademicYear.is_current.desc(), AcademicYear.id.desc()).all(),
        "exams": Exam.query.filter_by(is_active=True).order_by(Exam.sort_order, Exam.name).all(),
        "year_levels": year_levels,
        "year_classes": year_classes,
        "year_subjects": year_subjects,
    }


def _teacher_assignment_options():
    """Use the year-aware core setup as the only assignment source."""
    return {
        "teachers": Teacher.query.filter_by(is_active=True).order_by(Teacher.full_name).all(),
        "years": AcademicYear.query.order_by(AcademicYear.is_current.desc(), AcademicYear.id.desc()).all(),
        "exams": Exam.query.filter_by(is_active=True).order_by(Exam.sort_order, Exam.name).all(),
        "year_levels": AcademicYearLevel.query.filter_by(is_active=True).order_by(
            AcademicYearLevel.academic_year_id,
            AcademicYearLevel.sort_order,
            AcademicYearLevel.name,
        ).all(),
        "year_classes": AcademicYearClass.query.filter_by(is_active=True).options(
            joinedload(AcademicYearClass.academic_year_level)
        ).order_by(AcademicYearClass.academic_year_level_id, AcademicYearClass.sort_order, AcademicYearClass.name).all(),
        "year_subjects": AcademicYearSubject.query.filter_by(
            is_active=True,
            subject_kind="exam",
        ).options(joinedload(AcademicYearSubject.academic_year_level)).order_by(
            AcademicYearSubject.academic_year_level_id,
            AcademicYearSubject.sort_order,
            AcademicYearSubject.name,
        ).all(),
    }


@exam_registry_admin_bp.route("/teacher-assignments", methods=["GET", "POST"])
def teacher_assignments():
    denied = _exam_review_admin_guard()
    if denied:
        return denied
    if request.method == "POST":
        try:
            assignment_id = _posted_int("assignment_id", required=False)
            teacher_id = _posted_int("teacher_id")
            teacher = db.session.get(Teacher, teacher_id)
            if not teacher or not teacher.is_active:
                raise ValueError("Macallinka lama helin ama ma active aha.")

            field_names = ("academic_year_id", "exam_id", "academic_level_id", "academic_class_id", "subject_id")
            if assignment_id:
                raw_scopes = [{field: request.form.get(field, "") for field in field_names}]
            else:
                scope_lists = {field: request.form.getlist(field) for field in field_names}
                scope_count = len(scope_lists["academic_year_id"])
                if scope_count < 1 or any(len(values) != scope_count for values in scope_lists.values()):
                    raise ValueError("Ugu yaraan hal scope oo dhammeystiran dooro.")
                raw_scopes = [
                    {field: scope_lists[field][index] for field in field_names}
                    for index in range(scope_count)
                ]

            if not all(raw_scope.values() for raw_scope in raw_scopes):
                raise ValueError("Scope kasta waa inuu leeyahay sanad, imtixaan, heer, fasal iyo maaddo.")

            editing_assignment = db.session.get(SchoolExamTeacherAssignment, assignment_id) if assignment_id else None
            if assignment_id and not editing_assignment:
                raise ValueError("Xilsaarista la tafatirayo lama helin.")

            seen_scopes = set()
            saved_count = 0
            for raw_scope in raw_scopes:
                try:
                    year_id, exam_id, year_level_id, year_class_id, year_subject_id = (
                        int(raw_scope[field]) for field in field_names
                    )
                except (TypeError, ValueError):
                    raise ValueError("Scope kasta doorashooyin sax ah ha lahaado.")

                year = db.session.get(AcademicYear, year_id)
                exam = db.session.get(Exam, exam_id)
                year_level = db.session.get(AcademicYearLevel, year_level_id)
                year_class = db.session.get(AcademicYearClass, year_class_id)
                year_subject = db.session.get(AcademicYearSubject, year_subject_id)
                if not all((year, exam, year_level, year_class, year_subject)):
                    raise ValueError("Mid ka mid ah xulashooyinka scope-ka lama helin.")
                if not exam.is_active or not year_class.is_active or not year_subject.is_active or not year_level.is_active:
                    raise ValueError("Imtixaanka, heerka, fasalka ama maaddadu ma active aha.")
                if exam.academic_year_id != year.id:
                    raise ValueError("Imtixaanka iyo sannad-dugsiyeedka isma laha.")
                if year_level.academic_year_id != year.id or year_class.academic_year_level_id != year_level.id or year_subject.academic_year_level_id != year_level.id:
                    raise ValueError("Sanadka, heerka, fasalka iyo maaddadu isku setup ma aha.")
                if not all((year_level.legacy_level_id, year_class.legacy_class_id, year_subject.legacy_subject_id)):
                    raise ValueError("Setup-kan wali lama xiriirin xogta core ee legacy-ga; admin-ka ha dhammaystiro mapping-ka.")
                level = db.session.get(AcademicLevel, year_level.legacy_level_id)
                school_class = db.session.get(AcademicClass, year_class.legacy_class_id)
                subject = db.session.get(Subject, year_subject.legacy_subject_id)
                if not all((level, school_class, subject)):
                    raise ValueError("Mapping-ka heerka, fasalka ama maaddada core-ka lama helin.")

                scope_key = (year.id, exam.id, level.id, school_class.id, subject.id)
                if scope_key in seen_scopes:
                    raise ValueError("Isla scope-ka laba jeer laguma dari karo.")
                seen_scopes.add(scope_key)

                current_assignment = editing_assignment if assignment_id else None
                conflict_query = SchoolExamTeacherAssignment.query.filter_by(
                    academic_year_id=year.id,
                    exam_id=exam.id,
                    academic_level_id=level.id,
                    academic_class_id=school_class.id,
                    subject_id=subject.id,
                )
                if current_assignment:
                    conflict_query = conflict_query.filter(SchoolExamTeacherAssignment.id != current_assignment.id)
                conflict = conflict_query.first()
                if conflict and conflict.teacher_id != teacher.id:
                    raise ValueError("Maaddadan isku-darkan hore ayaa loogu xilsaaray macallin kale.")
                if conflict and conflict.teacher_id == teacher.id:
                    conflict.is_active = True
                    conflict.created_by_id = current_user.id
                    saved_count += 1
                    continue

                if not current_assignment:
                    current_assignment = SchoolExamTeacherAssignment.query.filter_by(
                        teacher_id=teacher.id,
                        academic_year_id=year.id,
                        exam_id=exam.id,
                        academic_level_id=level.id,
                        academic_class_id=school_class.id,
                        subject_id=subject.id,
                    ).first()
                if current_assignment:
                    current_assignment.teacher_id = teacher.id
                    current_assignment.academic_year_id = year.id
                    current_assignment.exam_id = exam.id
                    current_assignment.academic_level_id = level.id
                    current_assignment.academic_class_id = school_class.id
                    current_assignment.subject_id = subject.id
                    current_assignment.is_active = True
                    current_assignment.created_by_id = current_user.id
                else:
                    db.session.add(SchoolExamTeacherAssignment(
                        teacher_id=teacher.id,
                        academic_year_id=year.id,
                        exam_id=exam.id,
                        academic_level_id=level.id,
                        academic_class_id=school_class.id,
                        subject_id=subject.id,
                        is_active=True,
                        created_by_id=current_user.id,
                    ))
                saved_count += 1
            db.session.commit()
            flash(f"{saved_count} scope{'s' if saved_count != 1 else ''} oo sax ah ayaa hal mar la kaydiyey.", "success")
            return redirect(url_for("exam_registry_admin.teacher_assignments"))
        except (TypeError, ValueError) as error:
            db.session.rollback()
            flash(str(error), "danger")
    editing_assignment = None
    editing_scope = {}
    edit_id = request.args.get("edit", type=int)
    if edit_id:
        editing_assignment = db.session.get(SchoolExamTeacherAssignment, edit_id)
        if editing_assignment:
            canonical_edit_level_id = (
                editing_assignment.school_class.academic_level_id
                if editing_assignment.school_class and editing_assignment.school_class.academic_level
                else editing_assignment.academic_level_id
            )
            edit_year_level = AcademicYearLevel.query.filter_by(
                academic_year_id=editing_assignment.academic_year_id,
                legacy_level_id=canonical_edit_level_id,
                is_active=True,
            ).first()
            edit_year_class = AcademicYearClass.query.filter_by(
                academic_year_level_id=edit_year_level.id if edit_year_level else None,
                legacy_class_id=editing_assignment.academic_class_id,
                is_active=True,
            ).first() if edit_year_level else None
            edit_year_subject = AcademicYearSubject.query.filter_by(
                academic_year_level_id=edit_year_level.id if edit_year_level else None,
                legacy_subject_id=editing_assignment.subject_id,
                is_active=True,
            ).first() if edit_year_level else None
            editing_scope = {
                "teacher_id": editing_assignment.teacher_id,
                "academic_year_id": editing_assignment.academic_year_id,
                "exam_id": editing_assignment.exam_id,
                "academic_level_id": edit_year_level.id if edit_year_level else None,
                "academic_class_id": edit_year_class.id if edit_year_class else None,
                "subject_id": edit_year_subject.id if edit_year_subject else None,
            }
        else:
            flash("Xilsaarista la tafatirayo lama helin.", "danger")

    assignments = SchoolExamTeacherAssignment.query.options(
        joinedload(SchoolExamTeacherAssignment.teacher),
        joinedload(SchoolExamTeacherAssignment.academic_year),
        joinedload(SchoolExamTeacherAssignment.exam),
        joinedload(SchoolExamTeacherAssignment.academic_level),
        joinedload(SchoolExamTeacherAssignment.school_class),
        joinedload(SchoolExamTeacherAssignment.subject),
    ).order_by(SchoolExamTeacherAssignment.is_active.desc(), SchoolExamTeacherAssignment.updated_at.desc()).all()
    reserved_assignment_keys = [
        f"{item.academic_year_id}:{item.exam_id}:{item.academic_level_id}:{item.academic_class_id}:{item.subject_id}"
        for item in assignments
        if item.id != edit_id
    ]
    teacher_groups = {}
    for assignment in assignments:
        group = teacher_groups.setdefault(assignment.teacher_id, {
            "teacher": assignment.teacher,
            "assignments": [],
        })
        group["assignments"].append(assignment)
    teacher_cards = sorted(
        teacher_groups.values(),
        key=lambda item: (item["teacher"].full_name or "").casefold(),
    )
    for card in teacher_cards:
        card["last_updated"] = max(
            (item.updated_at for item in card["assignments"] if item.updated_at),
            default=None,
        )
        card["assignments"].sort(
            key=lambda item: (
                not item.is_active,
                (item.academic_year.name if item.academic_year else "").casefold(),
                (item.exam.name if item.exam else "").casefold(),
                (
                    item.school_class.academic_level.name
                    if item.school_class and item.school_class.academic_level
                    else item.academic_level.name if item.academic_level else ""
                ).casefold(),
                (item.school_class.name if item.school_class else "").casefold(),
                (item.subject.name if item.subject else "").casefold(),
            )
        )
    return render_template(
        "exam_registry/teacher_assignments.html",
        assignments=assignments,
        teacher_cards=teacher_cards,
        editing_assignment=editing_assignment,
        editing_scope=editing_scope,
        reserved_assignment_keys=reserved_assignment_keys,
        **_teacher_assignment_options(),
    )


@exam_registry_admin_bp.route("/teacher-assignments/<int:assignment_id>/toggle", methods=["POST"])
def toggle_teacher_assignment(assignment_id):
    denied = _exam_review_admin_guard()
    if denied:
        return denied
    assignment = db.session.get(SchoolExamTeacherAssignment, assignment_id) or abort(404)
    assignment.is_active = not assignment.is_active
    db.session.commit()
    flash("Xaaladda xilsaarista macallinka waa la cusboonaysiiyey.", "success")
    return redirect(url_for("exam_registry_admin.teacher_assignments"))


@exam_registry_admin_bp.route("/teacher-assignments/<int:assignment_id>/delete", methods=["POST"])
def delete_teacher_assignment(assignment_id):
    denied = _exam_review_admin_guard()
    if denied:
        return denied
    assignment = db.session.get(SchoolExamTeacherAssignment, assignment_id) or abort(404)
    db.session.delete(assignment)
    db.session.commit()
    flash("Xilsaarista macallinka waa la tirtiray.", "success")
    return redirect(url_for("exam_registry_admin.teacher_assignments"))


@exam_registry_admin_bp.route("/reviewer-scopes/<int:account_id>", methods=["GET", "POST"])
def reviewer_scopes(account_id):
    denied = _exam_review_admin_guard()
    if denied:
        return denied
    account = db.session.get(SchoolExamPortalAccount, account_id) or abort(404)
    if account.portal_type != "reviewer":
        abort(404)
    if request.method == "POST":
        action = (request.form.get("action") or "add_scope").strip()
        try:
            if action == "set_mode":
                mode = (request.form.get("access_scope") or "restricted").strip()
                if mode not in {"all", "restricted"}:
                    raise ValueError("Qaabka reviewer-ka ma aha mid sax ah.")
                account.access_scope = mode
                db.session.commit()
                flash("Xadka portalka qiimeeyaha waa la cusboonaysiiyey.", "success")
                return redirect(url_for("exam_registry_admin.reviewer_scopes", account_id=account.id))

            teacher_id = _posted_int("teacher_id", required=False)
            year_id = _posted_int("academic_year_id", required=False)
            exam_id = _posted_int("exam_id", required=False)
            level_id = _posted_int("academic_level_id", required=False)
            class_id = _posted_int("academic_class_id", required=False)
            subject_id = _posted_int("subject_id", required=False)
            teacher = db.session.get(Teacher, teacher_id) if teacher_id else None
            year = db.session.get(AcademicYear, year_id) if year_id else None
            exam = db.session.get(Exam, exam_id) if exam_id else None
            level = db.session.get(AcademicLevel, level_id) if level_id else None
            school_class = db.session.get(AcademicClass, class_id) if class_id else None
            subject = db.session.get(Subject, subject_id) if subject_id else None
            if teacher_id and not teacher:
                raise ValueError("Macallinka lama helin.")
            if year_id and not year:
                raise ValueError("Sannad-dugsiyeedka lama helin.")
            if exam_id and not exam:
                raise ValueError("Imtixaanka lama helin.")
            if level_id and not level:
                raise ValueError("Heerka lama helin.")
            if class_id and not school_class:
                raise ValueError("Fasalka lama helin.")
            if subject_id and not subject:
                raise ValueError("Maaddada lama helin.")
            if exam and year and exam.academic_year_id != year.id:
                raise ValueError("Imtixaanka iyo sannad-dugsiyeedka isma laha.")
            if school_class and level and school_class.academic_level_id != level.id:
                raise ValueError("Heerka iyo fasalka isma laha.")
            if subject and level and subject.academic_level_id and subject.academic_level_id != level.id:
                raise ValueError("Maaddada iyo heerka isma laha.")
            if school_class and not level:
                level_id = school_class.academic_level_id
            if subject and school_class and subject.academic_level_id and subject.academic_level_id != school_class.academic_level_id:
                raise ValueError("Maaddada iyo fasalka isma laha.")
            if year:
                year_level_scope = AcademicYearLevel.query.filter_by(
                    academic_year_id=year.id,
                    legacy_level_id=level.id if level else None,
                    is_active=True,
                ).first() if level else None
                year_class_scope = AcademicYearClass.query.join(
                    AcademicYearLevel,
                    AcademicYearClass.academic_year_level_id == AcademicYearLevel.id,
                ).filter(
                    AcademicYearClass.legacy_class_id == school_class.id if school_class else false(),
                    AcademicYearClass.is_active.is_(True),
                    AcademicYearLevel.academic_year_id == year.id,
                    AcademicYearLevel.is_active.is_(True),
                ).first() if school_class else None
                year_subject_scope = AcademicYearSubject.query.join(
                    AcademicYearLevel,
                    AcademicYearSubject.academic_year_level_id == AcademicYearLevel.id,
                ).filter(
                    AcademicYearSubject.legacy_subject_id == subject.id if subject else false(),
                    AcademicYearSubject.subject_kind == "exam",
                    AcademicYearSubject.is_active.is_(True),
                    AcademicYearLevel.academic_year_id == year.id,
                    AcademicYearLevel.is_active.is_(True),
                ).first() if subject else None
                if level and not year_level_scope:
                    raise ValueError("Heerka la doortay kuma jiro setup-ka sannadkan.")
                if school_class and not year_class_scope:
                    raise ValueError("Fasalka la doortay kuma jiro setup-ka sannadkan.")
                if subject and not year_subject_scope:
                    raise ValueError("Maaddada la doortay kuma jirto setup-ka sannadkan.")
                if year_class_scope and level and year_class_scope.academic_year_level.legacy_level_id != level.id:
                    raise ValueError("Heerka iyo fasalka sanadkan isma laha.")
                if year_subject_scope and level and year_subject_scope.academic_year_level.legacy_level_id != level.id:
                    raise ValueError("Heerka iyo maaddadu sanadkan isma laha.")
                if year_subject_scope and year_class_scope and year_subject_scope.academic_year_level_id != year_class_scope.academic_year_level_id:
                    raise ValueError("Maaddada iyo fasalka sanadkan isma laha.")
            if not any((teacher_id, year_id, exam_id, level_id, class_id, subject_id)):
                raise ValueError("Scope-ka xaddidan ugu yaraan hal shuruud dooro; dhammaan waxaa laga maamulaa qaabka All.")
            existing = SchoolExamReviewerScope.query.filter_by(
                portal_account_id=account.id,
                teacher_id=teacher_id,
                academic_year_id=year_id,
                exam_id=exam_id,
                academic_level_id=level_id,
                academic_class_id=class_id,
                subject_id=subject_id,
            ).first()
            if existing:
                existing.is_active = True
                existing.created_by_id = current_user.id
            else:
                db.session.add(SchoolExamReviewerScope(
                    portal_account_id=account.id,
                    teacher_id=teacher_id,
                    academic_year_id=year_id,
                    exam_id=exam_id,
                    academic_level_id=level_id,
                    academic_class_id=class_id,
                    subject_id=subject_id,
                    is_active=True,
                    created_by_id=current_user.id,
                ))
            account.access_scope = "restricted"
            db.session.commit()
            flash("Xadka qiimeeyaha waa la kaydiyey.", "success")
            return redirect(url_for("exam_registry_admin.reviewer_scopes", account_id=account.id))
        except (TypeError, ValueError) as error:
            db.session.rollback()
            flash(str(error), "danger")
    return render_template(
        "exam_registry/reviewer_scopes.html",
        account=account,
        scopes=SchoolExamReviewerScope.query.filter_by(portal_account_id=account.id).options(
            joinedload(SchoolExamReviewerScope.teacher),
            joinedload(SchoolExamReviewerScope.academic_year),
            joinedload(SchoolExamReviewerScope.exam),
            joinedload(SchoolExamReviewerScope.academic_level),
            joinedload(SchoolExamReviewerScope.school_class),
            joinedload(SchoolExamReviewerScope.subject),
        ).order_by(SchoolExamReviewerScope.is_active.desc(), SchoolExamReviewerScope.id.desc()).all(),
        **_assignment_admin_options(),
    )


@exam_registry_admin_bp.route("/reviewer-scopes/<int:account_id>/<int:scope_id>/toggle", methods=["POST"])
def toggle_reviewer_scope(account_id, scope_id):
    denied = _exam_review_admin_guard()
    if denied:
        return denied
    scope = SchoolExamReviewerScope.query.filter_by(id=scope_id, portal_account_id=account_id).first_or_404()
    scope.is_active = not scope.is_active
    db.session.commit()
    flash("Xaaladda scope-ka qiimeeyaha waa la cusboonaysiiyey.", "success")
    return redirect(url_for("exam_registry_admin.reviewer_scopes", account_id=account_id))


@exam_registry_admin_bp.route("/accounts/<int:account_id>/toggle", methods=["POST"])
def toggle_portal_account(account_id):
    denied = _admin_account_guard()
    if denied:
        return denied
    account = db.session.get(SchoolExamPortalAccount, account_id) or abort(404)
    account.status = "inactive" if account.status == "active" else "active"
    db.session.commit()
    flash("Xaaladda account-ka waa la cusboonaysiiyey.", "success")
    return redirect(url_for("exam_registry_admin.portal_accounts"))


@exam_review_portal_bp.route("/login", methods=["GET", "POST"])
def review_portal_login():
    return _portal_login(
        "reviewer",
        "WAAXDA QIIMEYNTA IMTIXAANNADA",
        "Hubinta, qiimeynta iyo ansixinta imtixaannada dugsiga",
        "exam_review_portal.review_portal_index",
        request.args.get("next"),
    )


@exam_review_portal_bp.route("/logout")
def review_portal_logout():
    return _portal_logout("reviewer")


@exam_review_portal_bp.route("/", strict_slashes=False)
@_portal_required("reviewer")
def review_portal_index(account):
    status = (request.args.get("status") or "").strip()
    search = (request.args.get("q") or "").strip()
    query = _reviewer_submission_query(account)
    if status in PAPER_STATUS_LABELS:
        query = query.filter_by(status=status)
    else:
        # Deleted papers live in the explicit archived/trash view. They must
        # never mix into the evaluator's operational queue by default.
        query = query.filter(SchoolExamSubmission.status.in_(("submitted", "under_review", "returned", "approved", "printed")))
    if search:
        term = f"%{search}%"
        query = (
            query.join(Exam, SchoolExamSubmission.exam)
            .join(Subject, SchoolExamSubmission.subject)
            .join(AcademicClass, SchoolExamSubmission.school_class)
            .filter(
                or_(
                    SchoolExamSubmission.title.ilike(term),
                    SchoolExamSubmission.original_filename.ilike(term),
                    Exam.name.ilike(term),
                    Subject.name.ilike(term),
                    AcademicClass.name.ilike(term),
                )
            )
        )
    rows = query.order_by(SchoolExamSubmission.updated_at.desc(), SchoolExamSubmission.id.desc()).all()
    stat_keys = ("submitted", "under_review", "returned", "approved", "printed", "archived")
    stats = {key: 0 for key in stat_keys}
    grouped_stats = (
        _reviewer_submission_query(account)
        .enable_eagerloads(False)
        .with_entities(SchoolExamSubmission.status, func.count(SchoolExamSubmission.id))
        .filter(SchoolExamSubmission.status.in_(stat_keys))
        .group_by(SchoolExamSubmission.status)
        .all()
    )
    stats.update({status: int(count) for status, count in grouped_stats})
    return render_template(
        "exam_registry/review_portal_index.html",
        account=account,
        rows=rows,
        stats=stats,
        active_status=status,
        status_labels=PAPER_STATUS_LABELS,
        status_tones=PAPER_STATUS_TONES,
    )


@exam_review_portal_bp.route("/<int:submission_id>")
@_portal_required("reviewer")
def review_portal_detail(account, submission_id):
    submission = _reviewer_submission_query(account).filter_by(id=submission_id).first_or_404()
    return render_template(
        "exam_registry/review_portal_detail.html",
        account=account,
        submission=submission,
        events=submission.events,
        status_labels=PAPER_STATUS_LABELS,
        status_tones=PAPER_STATUS_TONES,
        review_started=request.args.get("confirm_review") == "1",
    )


@exam_review_portal_bp.route("/<int:submission_id>/action", methods=["POST"])
@_portal_required("reviewer")
def review_portal_action(account, submission_id):
    submission = _reviewer_submission_query(account).filter_by(id=submission_id).first_or_404()
    action = (request.form.get("action") or "").strip().lower()
    note = (request.form.get("note") or "").strip()[:1000]
    old_status = submission.status
    if submission.status == "archived":
        flash("Warqad la tirtiray lama ansixin karo, lama celin karo, lamana bilaabi karo.", "warning")
        return redirect(url_for("exam_review_portal.review_portal_detail", submission_id=submission.id))
    if action == "start_review" and submission.status in {"submitted", "returned"}:
        submission.status = "under_review"
        event_type = "review_started"
        message = "Dib-u-eegistu way bilaabatay."
    elif action == "approve" and submission.status in {"submitted", "under_review"}:
        submission.status = "approved"
        submission.reviewed_at = _now()
        submission.review_note = note or None
        event_type = "approved"
        message = "Imtixaanka waa la ansixiyey; wuxuu galay portalka daabacaadda."
    elif action == "return" and submission.status in {"submitted", "under_review"}:
        if not note:
            flash("Sababta dib loogu celinayo waa qasab.", "danger")
            return redirect(url_for("exam_review_portal.review_portal_detail", submission_id=submission.id))
        submission.status = "returned"
        submission.reviewed_at = _now()
        submission.review_note = note
        event_type = "returned"
        message = "Imtixaanka macallinka ayaa dib loogu celiyey sixid."
    else:
        flash("Isbeddelkaas lama samayn karo xaaladda hadda jirta.", "warning")
        return redirect(url_for("exam_review_portal.review_portal_detail", submission_id=submission.id))
    submission.reviewer_id = None
    submission.reviewer_portal_account_id = account.id
    _add_event(
        submission,
        event_type,
        actor_portal_account=account,
        status_from=old_status,
        status_to=submission.status,
        note=note,
    )
    db.session.commit()
    flash(message, "success")
    return redirect(url_for("exam_review_portal.review_portal_detail", submission_id=submission.id))


@exam_review_portal_bp.route("/<int:submission_id>/download")
@_portal_required("reviewer")
def review_portal_download(account, submission_id):
    submission = _reviewer_submission_query(account).filter_by(id=submission_id).first_or_404()
    paper = _submission_file_source(submission, request.args.get("file_id", type=int))
    return send_file(
        _safe_paper_path(paper),
        as_attachment=request.args.get("inline") != "1",
        download_name=paper.original_filename,
        mimetype=paper.mime_type or "application/octet-stream",
    )


@exam_review_portal_bp.route("/<int:submission_id>/read")
@_portal_required("reviewer")
def review_portal_read(account, submission_id):
    submission = _reviewer_submission_query(account).filter_by(id=submission_id).first_or_404()
    return render_template(
        "exam_registry/paper_reader.html",
        submission=submission,
        portal_title="Akhri imtixaanka",
        back_url=url_for("exam_review_portal.review_portal_detail", submission_id=submission.id),
        download_url=url_for("exam_review_portal.review_portal_download", submission_id=submission.id),
        is_deleted=submission.status == "archived",
    )


@exam_print_portal_bp.route("/login", methods=["GET", "POST"])
def print_portal_login():
    return _portal_login(
        "printer",
        "Portalka Daabacaha",
        "Soo dejinta iyo calaamadeynta warqadaha la ansixiyey",
        "exam_print_portal.print_portal_index",
        request.args.get("next"),
    )


@exam_print_portal_bp.route("/logout")
def print_portal_logout():
    return _portal_logout("printer")


@exam_print_portal_bp.route("/", strict_slashes=False)
@_portal_required("printer")
def print_portal_index(account):
    status = (request.args.get("status") or "approved").strip()
    if status not in {"approved", "printed", "archived"}:
        status = "approved"
    rows = _portal_submission_query().filter_by(status=status).order_by(SchoolExamSubmission.reviewed_at.desc(), SchoolExamSubmission.id.desc()).all()
    return render_template(
        "exam_registry/print_portal_index.html",
        account=account,
        rows=rows,
        active_status=status,
        status_labels=PAPER_STATUS_LABELS,
        status_tones=PAPER_STATUS_TONES,
    )


@exam_print_portal_bp.route("/<int:submission_id>/download")
@_portal_required("printer")
def print_portal_download(account, submission_id):
    submission = db.session.get(SchoolExamSubmission, submission_id) or abort(404)
    if submission.status not in {"approved", "printed", "archived"}:
        abort(403)
    paper = _submission_file_source(submission, request.args.get("file_id", type=int))
    return send_file(
        _safe_paper_path(paper),
        as_attachment=request.args.get("inline") != "1",
        download_name=paper.original_filename,
        mimetype=paper.mime_type or "application/octet-stream",
    )


@exam_print_portal_bp.route("/<int:submission_id>")
@_portal_required("printer")
def print_portal_detail(account, submission_id):
    submission = _portal_submission_query().filter(
        SchoolExamSubmission.id == submission_id,
        SchoolExamSubmission.status.in_(("approved", "printed", "archived")),
    ).first_or_404()
    return render_template(
        "exam_registry/paper_reader.html",
        submission=submission,
        portal_title="Akhri imtixaanka",
        back_url=url_for("exam_print_portal.print_portal_index", status=request.args.get("status", "approved")),
        download_url=url_for("exam_print_portal.print_portal_download", submission_id=submission.id),
        is_deleted=submission.status == "archived",
    )


@exam_print_portal_bp.route("/<int:submission_id>/mark-printed", methods=["POST"])
@_portal_required("printer")
def mark_printed_portal(account, submission_id):
    submission = db.session.get(SchoolExamSubmission, submission_id) or abort(404)
    if submission.status != "approved":
        flash("Kaliya imtixaan la ansixiyey ayaa la calaamadin karaa inuu daabacmay.", "warning")
        return redirect(url_for("exam_print_portal.print_portal_index"))
    old_status = submission.status
    submission.status = "printed"
    submission.printed_at = _now()
    submission.printed_by_id = None
    submission.printed_by_portal_account_id = account.id
    _add_event(
        submission,
        "printed",
        actor_portal_account=account,
        status_from=old_status,
        status_to="printed",
    )
    db.session.commit()
    flash("Imtixaanka waxaa loo calaamadeeyey inuu daabacmay.", "success")
    return redirect(url_for("exam_print_portal.print_portal_index", status="approved"))
