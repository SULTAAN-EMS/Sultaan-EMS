"""Seat Mixer — Exam Hall Seating Arrangement (v2).

A dedicated, isolated blueprint for the Seat Arrangement Mixer feature.
Uses ExamHall + ExamHallVersion + SeatMixerAssignment models.

Core concept: "Exam Halls" — each hall has its own independent versions,
each version has its own hall configuration, classes/students mix, and
seat assignments.
"""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import base64
import io
import json
import re
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import joinedload

from . import db
from .audit import audit
from .models import (
    AcademicClass,
    AcademicLevel,
    AcademicYear,
    AttendanceRecord,
    Exam,
    ExamHall,
    ExamHallEnrollment,
    ExamHallVersion,
    ExamSession,
    ExamType,
    IdCardIssue,
    SeatAssignment,
    SeatMixerAssignment,
    SeatMixerSaveSnapshot,
    Setting,
    Student,
)
from .enrollment_service import (
    EnrollmentValidationError,
    enrollment_placement_for_student,
    resolve_student_placements,
    student_enrollment_legacy_scope_query,
)
from .academic_hierarchy import year_classes, year_levels
from .permissions import enforce_endpoint_permission
from .verification import id_card_qr_payload
from .seat_mixer_layout import seat_row_placement
from .ssn_exam_models import (
    SsnCandidateCoreMap,
    SsnCandidateReferenceCode,
    SsnCoreIntegration,
    SsnExamCandidate,
    SsnJointExam,
    SsnSchool,
)
from .ssn_exam_service import default_ssn_exam_with_integration, ensure_candidate_reference_code
from .workspace_context import WORKSPACE_SSN, current_workspace

seat_mixer_bp = Blueprint("seat_mixer", __name__)

# Deterministic class color palette (stable across regenerations)
CLASS_PALETTE = [
    "#60A5FA", "#F472B6", "#34D399", "#FBBF24", "#A78BFA", "#22D3EE",
    "#FB923C", "#818CF8", "#F87171", "#4ADE80", "#FB7185", "#38BDF8",
]


def resolve_ssn_scope(ssn_exam_id, core_exam_id, academic_year_id):
    """Return the mapped Student ids for an SSN exam, or a precise error."""
    if not ssn_exam_id:
        return None, None
    if current_workspace() != WORKSPACE_SSN:
        return None, "SSN scope-ku wuxuu shaqeeyaa oo keliya marka SSN workspace la doorto."
    ssn_exam = db.session.get(SsnJointExam, ssn_exam_id)
    integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=ssn_exam_id).first() if ssn_exam else None
    if not ssn_exam or not integration:
        return None, "SSN exam-kan wali lama xirin core Exam rasmi ah."
    if integration.core_exam_id != core_exam_id:
        return None, "SSN scope-ku kuma waafaqsana Exam-ka la doortay."
    core_exam = db.session.get(Exam, core_exam_id)
    if not core_exam or core_exam.academic_year_id != academic_year_id:
        return None, "SSN core Exam-ku kuma jiro sannadka la doortay."
    mapped_rows = (
        db.session.query(
            SsnCandidateCoreMap.candidate_id,
            SsnCandidateCoreMap.core_student_id,
            SsnExamCandidate.school_id,
            SsnSchool.code,
            SsnSchool.name,
            SsnSchool.logo_path,
        )
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateCoreMap.candidate_id)
        .join(SsnSchool, SsnSchool.id == SsnExamCandidate.school_id)
        .filter(
            SsnCandidateCoreMap.ssn_exam_id == ssn_exam_id,
            SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
        )
        .all()
    )
    student_ids = {row.core_student_id for row in mapped_rows}
    active_candidate_ids = {
        row[0]
        for row in db.session.query(SsnExamCandidate.id)
        .filter(
            SsnExamCandidate.exam_id == ssn_exam_id,
            SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
        )
        .all()
    }
    mapped_candidate_ids = {row.candidate_id for row in mapped_rows}
    school_student_ids = defaultdict(set)
    school_meta = {}
    for row in mapped_rows:
        school_student_ids[str(row.school_id)].add(row.core_student_id)
        school_meta[row.school_id] = {
            "id": row.school_id,
            "code": row.code,
            "name": row.name,
            "logo_path": stored_photo_url(row.logo_path),
        }
    return {
        "id": ssn_exam.id,
        "code": ssn_exam.exam_code,
        "title": ssn_exam.title,
        "candidate_count": len(student_ids),
        "candidate_total_count": len(active_candidate_ids),
        "unmapped_count": len(active_candidate_ids - mapped_candidate_ids),
        "student_ids": student_ids,
        # Keep the school boundary explicit. A core class such as Form 4 can
        # exist in more than one SSN school, so class id alone is not a safe
        # grouping key for a joint examination.
        "school_student_ids": {
            school_id: sorted(student_ids)
            for school_id, student_ids in school_student_ids.items()
        },
        "schools": sorted(school_meta.values(), key=lambda item: (item["name"].lower(), item["id"])),
    }, None


def ssn_candidate_meta_for_students(ssn_exam_id, student_ids):
    """Return the SSN snapshot identity for mapped core students.

    The existing Seat Mixer uses the central Student row for compatibility
    with halls, attendance and saved layouts.  This projection adds the SSN
    snapshot values alongside it so the joint-exam identity is never replaced
    by a Taysiir-only label.
    """
    if not ssn_exam_id or not student_ids:
        return {}
    rows = (
        db.session.query(
            SsnCandidateCoreMap.core_student_id,
            SsnExamCandidate.candidate_code,
            SsnExamCandidate.school_student_id,
            SsnExamCandidate.full_name_snapshot,
            SsnExamCandidate.mother_name_snapshot,
            SsnExamCandidate.phone_snapshot,
            SsnExamCandidate.gender_snapshot,
            SsnExamCandidate.level_label,
            SsnExamCandidate.class_label,
            SsnExamCandidate.photo_path_snapshot,
            SsnSchool.id.label("school_id"),
            SsnSchool.code.label("school_code"),
            SsnSchool.name.label("school_name"),
            SsnSchool.logo_path.label("school_logo_path"),
        )
        .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateCoreMap.candidate_id)
        .join(SsnSchool, SsnSchool.id == SsnExamCandidate.school_id)
        .filter(
            SsnCandidateCoreMap.ssn_exam_id == ssn_exam_id,
            SsnCandidateCoreMap.core_student_id.in_(set(student_ids)),
            SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
        )
        .all()
    )
    return {
        row.core_student_id: {
            "ssn_id": row.candidate_code,
            "ssn_school_student_id": row.school_student_id,
            "ssn_school_id": row.school_id,
            "ssn_school_code": row.school_code,
            "ssn_school_name": row.school_name,
            "ssn_school_logo": stored_photo_url(row.school_logo_path),
            "ssn_full_name": row.full_name_snapshot,
            "ssn_mother_name": row.mother_name_snapshot,
            "ssn_phone": row.phone_snapshot,
            "ssn_gender": row.gender_snapshot,
            "ssn_level": row.level_label,
            "ssn_class": row.class_label,
            "ssn_photo_path": stored_photo_url(row.photo_path_snapshot),
        }
        for row in rows
    }


def get_class_color(class_id):
    """Deterministic color assignment based on class ID."""
    return CLASS_PALETTE[class_id % len(CLASS_PALETTE)]


SEAT_MIXER_CLASS_COLORS_PREFIX = "seat_mixer_class_colors_v1:"
SEAT_MIXER_CURRENT_SNAPSHOT_PREFIX = "seat_mixer_current_snapshot_v1:"
SEAT_MIXER_HISTORY_LIMIT = 10
HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
SELECTION_KEY_RE = re.compile(r"^\d+(?::\d+)?$")


def seat_mixer_class_color_key(version_id):
    return f"{SEAT_MIXER_CLASS_COLORS_PREFIX}{int(version_id)}"


def seat_mixer_current_snapshot_key(version_id):
    return f"{SEAT_MIXER_CURRENT_SNAPSHOT_PREFIX}{int(version_id)}"


def current_snapshot_id(version_id):
    setting = db.session.get(Setting, seat_mixer_current_snapshot_key(version_id))
    try:
        return int(setting.value) if setting and setting.value else None
    except (TypeError, ValueError):
        return None


def set_current_snapshot_id(version_id, snapshot_id):
    setting = db.session.get(Setting, seat_mixer_current_snapshot_key(version_id))
    setting = setting or Setting(key=seat_mixer_current_snapshot_key(version_id))
    setting.value = str(int(snapshot_id))
    db.session.add(setting)


def clear_current_snapshot_id(version_id):
    setting = db.session.get(Setting, seat_mixer_current_snapshot_key(version_id))
    if setting:
        db.session.delete(setting)


def version_class_colors(version_id):
    """Return validated per-class color overrides for one saved layout version."""
    setting = db.session.get(Setting, seat_mixer_class_color_key(version_id))
    try:
        raw_colors = json.loads(setting.value) if setting and setting.value else {}
    except (TypeError, ValueError):
        raw_colors = {}
    if not isinstance(raw_colors, dict):
        return {}
    return {
        str(class_id): color.upper()
        for class_id, color in raw_colors.items()
        if SELECTION_KEY_RE.fullmatch(str(class_id)) and isinstance(color, str) and HEX_COLOR_RE.fullmatch(color)
    }


def save_version_class_colors(version_id, colors):
    """Persist only validated color overrides; uncustomized classes use the palette."""
    setting = db.session.get(Setting, seat_mixer_class_color_key(version_id))
    if colors:
        setting = setting or Setting(key=seat_mixer_class_color_key(version_id))
        setting.value = json.dumps(colors, sort_keys=True)
        db.session.add(setting)
    elif setting:
        db.session.delete(setting)


def is_expired(hall):
    """Check if a hall's end time has passed."""
    if not hall.end_time:
        return False
    return hall.end_time < datetime.now()


def get_current_academic_year():
    """Get the current academic year."""
    return AcademicYear.query.filter_by(is_current=True).first()


def seat_mixer_hall_year_id(hall, fallback_year_id=None):
    """Resolve a hall's year without leaking legacy records across years."""
    if getattr(hall, "academic_year_id", None):
        return hall.academic_year_id
    if hall.exam and hall.exam.academic_year_id:
        return hall.exam.academic_year_id
    if hall.exam_type and hall.exam_type.academic_year_id:
        return hall.exam_type.academic_year_id
    return fallback_year_id


def seat_mixer_exams_for_year(academic_year_id):
    """Return active exams available for one Seat Mixer year scope."""
    if not academic_year_id:
        return []
    return (
        Exam.query
        .filter_by(academic_year_id=academic_year_id, is_active=True)
        .order_by(Exam.sort_order, Exam.name, Exam.id)
        .all()
    )


def seat_mixer_sessions_for_exam(academic_year_id, exam_id):
    """Return scheduled sittings for one official exam/year scope."""
    if not academic_year_id or not exam_id:
        return []
    return (
        ExamSession.query
        .filter(
            ExamSession.academic_year_id == academic_year_id,
            ExamSession.exam_id == exam_id,
        )
        .order_by(ExamSession.session_date, ExamSession.session_time, ExamSession.id)
        .all()
    )


def serialize_seat_mixer_session(session):
    if not session:
        return None
    date_label = session.session_date.strftime("%Y-%m-%d") if session.session_date else ""
    label = session.sitting_label or "Fadhi aan magac lahayn"
    if date_label:
        label = f"{date_label} · {label}"
    if session.session_time:
        label = f"{label} · {session.session_time.strftime('%H:%M')}"
    return {
        "id": session.id,
        "label": label,
        "sitting_label": session.sitting_label,
        "date": date_label,
        "time": session.session_time.strftime("%H:%M") if session.session_time else None,
    }


def seat_mixer_hall_exam_id(hall):
    """Return the canonical exam scope for a hall, if it has one."""
    return hall.exam_id or None


def seat_mixer_scope_error(hall, *, academic_year_id=None, exam_id=None, require_active_exam=False):
    """Return a precise error when a hall is not safely scoped to one exam/year."""
    if not hall:
        return "The selected exam hall does not exist."
    if not hall.exam_id or not hall.exam:
        return "This exam hall is not linked to an official exam type yet."
    hall_year_id = seat_mixer_hall_year_id(hall)
    if not hall_year_id or hall.exam.academic_year_id != hall_year_id:
        return "This exam hall has an inconsistent academic year and exam type scope."
    if academic_year_id and hall_year_id != academic_year_id:
        return "This exam hall belongs to a different academic year."
    if exam_id and hall.exam_id != exam_id:
        return "This exam hall belongs to a different exam type."
    if hall.exam_session_id:
        session = hall.exam_session
        if not session or session.academic_year_id != hall_year_id or session.exam_id != hall.exam_id:
            return "This exam hall has an inconsistent scheduled-sitting scope."
    if require_active_exam and not hall.exam.is_active:
        return "The selected exam type is inactive."
    return None


def validate_seat_mixer_students(student_ids, academic_year_id, *, include_ssn_mapped=False):
    """Reject saved seats that are not students in the selected year's roster."""
    student_ids = {int(student_id) for student_id in student_ids}
    if not student_ids:
        return
    eligible_ids = {
        student_id
        for (student_id,) in student_enrollment_legacy_scope_query(
            academic_year_id,
            include_ssn_mapped=include_ssn_mapped,
        )
        .filter(Student.id.in_(student_ids), Student.is_active.is_(True))
        .with_entities(Student.id)
        .all()
    }
    missing = sorted(student_ids - eligible_ids)
    if missing:
        raise ValueError(
            "One or more selected students do not belong to the selected academic year: "
            + ", ".join(str(student_id) for student_id in missing)
        )


def seat_mixer_levels_for_year(academic_year_id):
    """Serialize only the year-aware levels/classes for Seat Mixer selectors."""
    result = []
    for year_level in year_levels(academic_year_id):
        legacy_level = year_level.legacy_level
        if not legacy_level or not legacy_level.is_active or not year_level.legacy_level_id:
            continue
        scoped_classes = []
        for year_class in year_classes(year_level.id):
            legacy_class = year_class.legacy_class
            if legacy_class and legacy_class.is_active and year_class.legacy_class_id:
                scoped_classes.append({
                    "id": year_class.legacy_class_id,
                    "name": year_class.name,
                    "sort_order": year_class.sort_order,
                })
        result.append({
            "id": year_level.legacy_level_id,
            "name": year_level.name,
            "sort_order": year_level.sort_order,
            "classes": scoped_classes,
        })
    return result


def seat_mixer_levels_for_ssn_scope(academic_year_id, ssn_scope):
    """Return SSN schools and their mapped classes for Seat Mixer.

    The normal Seat Mixer selector is intentionally level-wide. An SSN exam is
    different: the four participating schools are the primary mixing boundary,
    while a school's core class remains a secondary roster selector. The
    ``key`` field prevents identical class names/ids from different schools
    colliding in the browser.
    """
    if not ssn_scope or not ssn_scope.get("student_ids"):
        return []

    class_catalog = {}
    for year_level in year_levels(academic_year_id):
        for year_class in year_classes(year_level.id):
            legacy_class = year_class.legacy_class
            if legacy_class and legacy_class.is_active and year_class.legacy_class_id:
                class_catalog[year_class.legacy_class_id] = {
                    "id": year_class.legacy_class_id,
                    "name": year_class.name,
                    "sort_order": year_class.sort_order,
                }

    result = []
    for school in ssn_scope.get("schools", []):
        school_id = str(school["id"])
        school_student_ids = set(ssn_scope.get("school_student_ids", {}).get(school_id, []))
        if not school_student_ids:
            continue
        class_rows = (
            student_enrollment_legacy_scope_query(
                academic_year_id,
                include_ssn_mapped=True,
            )
            .filter(
                Student.id.in_(school_student_ids),
                Student.is_active.is_(True),
            )
            .with_entities(Student.id, Student.academic_class_id)
            .all()
        )
        classes_by_id = defaultdict(list)
        for student_id, class_id in class_rows:
            if class_id in class_catalog:
                classes_by_id[class_id].append(student_id)

        scoped_classes = []
        for class_id, student_ids in classes_by_id.items():
            class_info = class_catalog[class_id]
            scoped_classes.append({
                **class_info,
                "key": f"{school_id}:{class_id}",
                "school_id": school["id"],
                "school_name": school["name"],
                "student_ids": sorted(set(student_ids)),
            })
        if scoped_classes:
            scoped_classes.sort(key=lambda item: (item["sort_order"], item["name"].lower(), item["id"]))
            result.append({
                "id": school["id"],
                "name": school["name"],
                "code": school.get("code") or "",
                "kind": "school",
                "sort_order": len(result),
                "classes": scoped_classes,
            })
    return result


def students_for_current_classes(current_year, class_ids, *, include_ssn_mapped=False):
    """Resolve Seat Mixer candidates through the selected year's enrollments."""
    student_ids = set()
    for class_id in class_ids:
        try:
            student_ids.update(
                student.id
                for student in student_enrollment_legacy_scope_query(
                    current_year.id,
                    legacy_class_id=class_id,
                    include_ssn_mapped=include_ssn_mapped,
                ).filter(Student.is_active.is_(True)).all()
            )
        except EnrollmentValidationError:
            continue
    return (
        Student.query.options(joinedload(Student.academic_class), joinedload(Student.academic_level))
        .filter(Student.id.in_(student_ids), Student.is_active.is_(True))
        .order_by(Student.full_name)
        .all()
        if student_ids else []
    )


def get_school_name():
    """Get school name from settings."""
    for key in ("school_name_so", "school_name"):
        setting = db.session.get(Setting, key)
        value = str(setting.value or "").strip() if setting else ""
        if value:
            return value
    return "Dugsiyada Caalamiga ah ee Taysiir"


def stored_photo_url(path):
    """Return a browser-safe student photo URL without duplicating media storage."""
    if not path:
        return None
    value = str(path).strip()
    if value.startswith(("http://", "https://", "data:", "/static/")):
        return value
    # SSN snapshots may be stored as either ``uploads/...`` or
    # ``/uploads/...``. Normalize the leading slash before handing the path to
    # Flask so it never becomes /static/uploads//uploads/....
    value = value.lstrip("/")
    if value.startswith("static/"):
        value = value[len("static/"):]
    if value.startswith("uploads/"):
        return url_for("static", filename=value)
    return url_for("static", filename=f"uploads/{value}")


def _ssn_sticker_qr_data(scan_url):
    """Return a self-contained QR image for the SSN sticker print view."""
    import qrcode

    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=7, border=2)
    qr.add_data(scan_url)
    qr.make(fit=True)
    image = qr.make_image(fill_color="#08244f", back_color="white").convert("RGB")
    output = io.BytesIO()
    image.save(output, format="PNG")
    encoded = base64.b64encode(output.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def parse_optional_datetime(value, field_name):
    """Parse HTML datetime-local values with a useful API error."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {field_name} datetime") from exc


def format_seat_plan_date(value=None):
    timezone_mogadishu = ZoneInfo("Africa/Mogadishu")
    value = value or datetime.now(timezone_mogadishu)
    if value.tzinfo is not None:
        value = value.astimezone(timezone_mogadishu)
    weekdays = ("Isniin", "Talaado", "Arbaca", "Khamiis", "Jimco", "Sabti", "Axad")
    months = (
        "Janaayo", "Febraayo", "Maarso", "Abriil", "Maajo", "Juun",
        "Luulyo", "Ogosto", "Sebteembar", "Oktoober", "Nofeembar", "Diseembar",
    )
    return f"{weekdays[value.weekday()]}, {months[value.month - 1]} {value.day}, {value.year}"


SEAT_MIXER_APPEARANCE_KEY = "seat_mixer_appearance_v1"
SEAT_MIXER_APPEARANCE_DEFAULTS = {
    "seatSize": 92, "seatGap": 8, "mapZoom": 100, "photoSize": 42,
    "photoShape": "circle", "studentBorderWidth": 1, "fontFamily": "Inter",
    "fontSize": 12, "fontWeight": 700, "cornerRadius": 16,
    "cardPadding": 8, "shadow": "medium",
}

# Seat Mixer visual colors are intentionally defined only in static CSS.  These
# legacy keys are removed from persisted settings so an old administrator choice
# can never override the approved design palette after a refresh.
SEAT_MIXER_COLOR_SETTING_KEYS = {
    "textColor", "primaryColor", "secondaryColor", "backgroundColor",
    "cardColor", "headerColor", "buttonColor", "emptySeatColor",
    "occupiedSeatColor", "classColors",
}


def seat_mixer_appearance():
    """Return persisted non-color Seat Mixer preferences with safe defaults."""
    setting = db.session.get(Setting, SEAT_MIXER_APPEARANCE_KEY)
    try:
        saved = json.loads(setting.value) if setting and setting.value else {}
    except (TypeError, ValueError):
        saved = {}
    removed_color_settings = False
    for key in SEAT_MIXER_COLOR_SETTING_KEYS:
        if key in saved:
            saved.pop(key)
            removed_color_settings = True

    # Remove the marker used by the retired palette migration as well.
    palette_marker = db.session.get(Setting, "seat_mixer_appearance_palette_v2")
    if removed_color_settings or palette_marker:
        if setting:
            setting.value = json.dumps(saved)
            db.session.add(setting)
        if palette_marker:
            db.session.delete(palette_marker)
        db.session.commit()

    appearance = dict(SEAT_MIXER_APPEARANCE_DEFAULTS)
    appearance.update({key: value for key, value in saved.items() if key in appearance})
    return appearance


def hall_frequency_counts(student_ids, hall_id):
    """Count prior real examinations for each student in one physical hall.

    SeatMixerAssignment rows are saved layout revisions, not examinations; using
    them here would inflate the count. SeatAssignment is the exam-scoped history.
    """
    if not student_ids or not hall_id:
        return {}
    return dict(
        db.session.query(
            SeatAssignment.student_id,
            func.count(func.distinct(SeatAssignment.exam_id)),
        )
        .filter(
            SeatAssignment.student_id.in_(student_ids),
            SeatAssignment.exam_hall_id == hall_id,
        )
        .group_by(SeatAssignment.student_id)
        .all()
    )


def serialize_student(
    student,
    hall_frequency=0,
    elsewhere=None,
    academic_year_id=None,
    ssn_meta=None,
):
    """Seat Mixer student projection sourced directly from central Student records."""
    full_name = student.full_name or ""
    placement = enrollment_placement_for_student(student, academic_year_id) if academic_year_id else None
    class_id = (placement or {}).get("academic_class_id") or student.academic_class_id
    class_name = (placement or {}).get("class_name") or (student.academic_class.name if student.academic_class else "")
    level_name = (placement or {}).get("level_name") or (student.academic_level.name if student.academic_level else "")
    ssn_meta = ssn_meta or {}
    return {
        "id": student.id,
        "full_name": full_name,
        "first_name": full_name.split()[0] if full_name else "Student",
        "class_id": class_id,
        "class_name": class_name,
        "level": level_name,
        "gender": student.gender or "Not recorded",
        "class_color": get_class_color(class_id or student.id),
        "photo_path": ssn_meta.get("ssn_photo_path") or stored_photo_url(student.photo_path),
        # SSN snapshot identity is additive.  Core student values remain
        # available for the shared hall/attendance/result contracts.
        **ssn_meta,
        # Compatibility alias for existing clients. This is now the true
        # examination frequency in this physical hall, not a global layout count.
        "hall_assignment_count": hall_frequency,
        "hall_frequency": hall_frequency,
        "elsewhere": elsewhere,
    }


def normalized_layout_config(config):
    """Normalize the browser's camelCase layout contract once at the boundary."""
    config = config if isinstance(config, dict) else {}
    try:
        rows = int(config.get("rows", 3))
        tables_per_row = int(config.get("tablesPerRow", config.get("tables_per_row", 5)))
        seats_per_table = int(config.get("seatsPerTable", config.get("seats_per_table", 2)))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid hall layout configuration") from exc
    if not (1 <= rows <= 50 and 1 <= tables_per_row <= 100 and 1 <= seats_per_table <= 12):
        raise ValueError("Hall layout configuration is outside supported limits")
    return {
        "rows": rows,
        "tablesPerRow": tables_per_row,
        "seatsPerTable": seats_per_table,
    }


def normalized_assignments(assignments, config, validate_students=True):
    """Validate an incoming snapshot and return its compact persistent form."""
    if not isinstance(assignments, list):
        raise ValueError("Assignments must be a list")
    rows = config["rows"]
    tables_per_row = config["tablesPerRow"]
    seats_per_table = config["seatsPerTable"]
    student_ids = set()
    seat_positions = set()
    normalized = []
    for assignment in assignments:
        try:
            student_id = int(assignment["student_id"])
            row = int(assignment["row"])
            table = int(assignment["table"])
            seat = int(assignment["seat"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("One or more seat assignments are incomplete") from exc
        if not (0 <= row < rows and 0 <= table < tables_per_row and 0 <= seat < seats_per_table):
            raise ValueError("One or more seat positions are outside the hall layout")
        if student_id in student_ids or (row, table, seat) in seat_positions:
            raise ValueError("A student or seat was included more than once")
        student_ids.add(student_id)
        seat_positions.add((row, table, seat))
        normalized.append({"student_id": student_id, "row": row, "table": table, "seat": seat})

    if validate_students and student_ids:
        active_count = Student.query.filter(
            Student.id.in_(student_ids),
            Student.is_active.is_(True),
        ).count()
        if active_count != len(student_ids):
            raise ValueError("One or more selected students are no longer active")
    return normalized


def normalized_selected_students(raw_selection):
    """Keep selected-but-unplaced students inside a history snapshot as well."""
    if not isinstance(raw_selection, dict):
        return {}
    selected = {}
    for raw_class_id, raw_student_ids in raw_selection.items():
        class_key = str(raw_class_id or "").strip()
        # Taysiir keeps numeric class keys. SSN uses school:class keys so the
        # same Form 4/Grade 8 class from two schools remains distinguishable.
        if not (class_key.isdigit() or re.fullmatch(r"\d+:\d+", class_key)):
            continue
        if not isinstance(raw_student_ids, list):
            continue
        student_ids = []
        for raw_student_id in raw_student_ids:
            try:
                student_id = int(raw_student_id)
            except (TypeError, ValueError):
                continue
            if student_id not in student_ids:
                student_ids.append(student_id)
        if student_ids:
            selected[class_key] = student_ids
    return selected


def selected_class_id(class_key):
    """Return the core class id from either a legacy or SSN selection key."""
    value = str(class_key or "").strip()
    try:
        return int(value.rsplit(":", 1)[-1])
    except (TypeError, ValueError):
        raise ValueError("Fasal qorshaha ku jira ma laha aqoonsi sax ah.")


def optional_scope_id(value):
    """Parse a persisted scope ID without allowing malformed history to 500."""
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def seat_mixer_metrics(assignments, academic_year_id=None, ssn_exam_id=None):
    """Calculate the same class-separation metrics used by the live map."""
    student_ids = [item["student_id"] for item in assignments]
    class_ids = {}
    if student_ids:
        for student in Student.query.filter(Student.id.in_(student_ids)).all():
            placement = enrollment_placement_for_student(student, academic_year_id) if academic_year_id else None
            class_ids[student.id] = (placement or {}).get("academic_class_id") or student.academic_class_id
    school_ids = {}
    if ssn_exam_id and student_ids:
        school_ids = {
            student_id: school_id
            for student_id, school_id in db.session.query(
                SsnCandidateCoreMap.core_student_id,
                SsnExamCandidate.school_id,
            )
            .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateCoreMap.candidate_id)
            .filter(
                SsnCandidateCoreMap.ssn_exam_id == ssn_exam_id,
                SsnCandidateCoreMap.core_student_id.in_(student_ids),
            )
            .all()
        }
    grouped = {}
    for item in assignments:
        class_id = class_ids.get(item["student_id"])
        if class_id is not None:
            # In SSN, Form 4 at School A and Form 4 at School B are two
            # different source groups. The optimizer must be allowed to place
            # them together without falsely reporting a same-class violation.
            group_id = (school_ids.get(item["student_id"]), class_id) if ssn_exam_id else class_id
            grouped.setdefault(group_id, []).append(item)

    hard = adjacent = near = same_row = pairs = 0
    for placements in grouped.values():
        for index, left in enumerate(placements):
            for right in placements[index + 1:]:
                distance = abs(left["row"] - right["row"]) + abs(left["table"] - right["table"])
                if left["row"] == right["row"] and left["table"] == right["table"]:
                    distance += abs(left["seat"] - right["seat"]) * 0.15
                pairs += 1
                if distance < 0.5:
                    hard += 1
                elif distance <= 1.05:
                    adjacent += 1
                elif distance <= 2.05:
                    near += 1
                elif distance <= 3.05 and left["row"] == right["row"]:
                    same_row += 1

    return {
        "integrity_score": max(0, round(100 - hard * 25 - adjacent * 3 - near * 0.25 - same_row * 0.1)),
        "near_adjacency_count": adjacent,
        "placed_count": len(assignments),
    }


def replace_active_assignments(version_id, assignments, config):
    """Keep the active print/export layout aligned with the selected snapshot."""
    SeatMixerAssignment.query.filter_by(version_id=version_id).delete(synchronize_session="fetch")
    for assignment in assignments:
        db.session.add(SeatMixerAssignment(
            version_id=version_id,
            student_id=assignment["student_id"],
            row_number=assignment["row"],
            table_number=assignment["table"],
            seat_number=assignment["seat"],
            rows_config=config["rows"],
            tables_per_row_config=config["tablesPerRow"],
            seats_per_table_config=config["seatsPerTable"],
        ))


def active_assignments_elsewhere(student_ids, target_version_id, exam_id, exam_session_id=None):
    """Find placements in another hall within the same exam sitting scope."""
    if not student_ids:
        return []
    session_scope = (
        ExamHall.exam_session_id == exam_session_id
        if exam_session_id
        else ExamHall.exam_session_id.is_(None)
    )
    return (
        db.session.query(SeatMixerAssignment, ExamHallVersion, ExamHall)
        .join(ExamHallVersion, SeatMixerAssignment.version_id == ExamHallVersion.id)
        .join(ExamHall, ExamHallVersion.exam_hall_id == ExamHall.id)
        .filter(
            SeatMixerAssignment.student_id.in_(student_ids),
            SeatMixerAssignment.version_id != target_version_id,
            ExamHall.exam_id == exam_id,
            session_scope,
        )
        .with_for_update()
        .all()
    )


def create_layout_snapshot(version_id, assignments, config, selected_students, last_meta, academic_year_id, exam_id, ssn_exam_id=None):
    metrics = seat_mixer_metrics(
        assignments,
        academic_year_id=academic_year_id,
        ssn_exam_id=ssn_exam_id,
    )
    snapshot = SeatMixerSaveSnapshot(
        version_id=version_id,
        snapshot_json=json.dumps({
            "config": config,
            "assignments": assignments,
            "selected_students": selected_students,
            "last_meta": last_meta,
            "academic_year_id": academic_year_id,
            "exam_id": exam_id,
        }, separators=(",", ":"), sort_keys=True),
        integrity_score=metrics["integrity_score"],
        near_adjacency_count=metrics["near_adjacency_count"],
        placed_count=metrics["placed_count"],
    )
    db.session.add(snapshot)
    db.session.flush()
    set_current_snapshot_id(version_id, snapshot.id)

    expired_snapshots = (
        SeatMixerSaveSnapshot.query
        .filter_by(version_id=version_id)
        .order_by(SeatMixerSaveSnapshot.created_at.desc(), SeatMixerSaveSnapshot.id.desc())
        .offset(SEAT_MIXER_HISTORY_LIMIT)
        .all()
    )
    for expired_snapshot in expired_snapshots:
        db.session.delete(expired_snapshot)
    return snapshot, metrics


def snapshot_payload(snapshot):
    try:
        payload = json.loads(snapshot.snapshot_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        config = normalized_layout_config(payload.get("config", {}))
        assignments = normalized_assignments(payload.get("assignments", []), config, validate_students=False)
    except ValueError:
        return None
    return {
        "config": config,
        "assignments": assignments,
        "selected_students": normalized_selected_students(payload.get("selected_students", {})),
        "last_meta": str(payload.get("last_meta") or "Saved layout"),
        "academic_year_id": optional_scope_id(payload.get("academic_year_id")),
        "exam_id": optional_scope_id(payload.get("exam_id")),
    }


def seat_mixer_attendance_plan(version):
    """Resolve and validate the exact saved revision proposed for attendance."""
    hall = version.hall
    scope_error = seat_mixer_scope_error(hall, require_active_exam=True)
    if scope_error:
        raise ValueError(scope_error)
    if not hall.is_active:
        raise ValueError("Hall-kan imtixaanku hadda ma shaqaynayo.")

    snapshot_id = current_snapshot_id(version.id)
    if not snapshot_id:
        snapshot = (
            SeatMixerSaveSnapshot.query
            .filter_by(version_id=version.id)
            .order_by(SeatMixerSaveSnapshot.created_at.desc(), SeatMixerSaveSnapshot.id.desc())
            .first()
        )
        snapshot_id = snapshot.id if snapshot else None
    snapshot = SeatMixerSaveSnapshot.query.filter_by(
        id=snapshot_id,
        version_id=version.id,
    ).first() if snapshot_id else None
    if not snapshot:
        raise ValueError("Marka hore kaydi qorshaha kuraasta; qorshe aan la kaydin xaadirinta looma gudbin karo.")

    layout = snapshot_payload(snapshot)
    if not layout:
        raise ValueError("Qorshaha la kaydiyey lama akhrin karo. Dib u kaydi Seat Mixer-ka.")
    year_id = seat_mixer_hall_year_id(hall)
    if layout.get("academic_year_id") != year_id or layout.get("exam_id") != hall.exam_id:
        raise ValueError("Sannad-dugsiyeedka ama imtixaanka qorshuhu kuma waafaqsana hall-kan.")

    selected_students = layout["selected_students"]
    student_ids = []
    for class_key, class_student_ids in selected_students.items():
        class_id = selected_class_id(class_key)
        for student_id in class_student_ids:
            if student_id not in student_ids:
                student_ids.append(student_id)
    for assignment in layout["assignments"]:
        if assignment["student_id"] not in student_ids:
            student_ids.append(assignment["student_id"])
    if not student_ids:
        raise ValueError("Qorshaha la kaydiyey kuma jiraan arday. Xulo arday oo mar kale kaydi.")

    validate_seat_mixer_students(
        student_ids,
        year_id,
        include_ssn_mapped=current_workspace() == WORKSPACE_SSN,
    )
    students = Student.query.filter(Student.id.in_(student_ids)).all()
    students_by_id = {student.id: student for student in students}
    placements = resolve_student_placements((student, year_id) for student in students)
    valid_class_ids = {
        int(item["id"])
        for level in seat_mixer_levels_for_year(year_id)
        for item in level["classes"]
    }
    for class_key, class_student_ids in selected_students.items():
        class_id = selected_class_id(class_key)
        if class_id not in valid_class_ids:
            raise ValueError("Fasal qorshaha ku jira kama diiwaangashana sannad-dugsiyeedkan.")
        for student_id in class_student_ids:
            student = students_by_id.get(student_id)
            placement = placements.get((student_id, year_id)) or {}
            actual_class_id = placement.get("academic_class_id") or getattr(student, "academic_class_id", None)
            if actual_class_id and int(actual_class_id) != class_id:
                name = student.full_name if student else f"Arday #{student_id}"
                raise ValueError(f"{name} fasalka uu sanadkan ku jiro wuu ka duwan yahay fasalka qorshaha.")

    seats_by_student = {
        item["student_id"]: item
        for item in layout["assignments"]
    }
    return {
        "hall": hall,
        "version": version,
        "snapshot": snapshot,
        "year_id": year_id,
        "student_ids": student_ids,
        "students_by_id": students_by_id,
        "placements": placements,
        "seats_by_student": seats_by_student,
    }


def seat_mixer_same_exam_hall_filters(hall):
    """Match halls belonging to the same exam *and scheduled sitting*.

    A NULL session is the legacy scope. It remains isolated from explicit
    sittings so a new Thursday plan cannot move or conflict with old plans.
    """
    session_scope = (
        ExamHall.exam_session_id == hall.exam_session_id
        if hall.exam_session_id
        else ExamHall.exam_session_id.is_(None)
    )
    if hall.exam_id:
        filters = [and_(ExamHall.exam_id == hall.exam_id, session_scope)]
        if hall.exam:
            legacy_exam_type = ExamType.query.filter_by(
                academic_year_id=hall.exam.academic_year_id,
                name=hall.exam.name,
            ).first()
            if legacy_exam_type:
                filters.append(and_(
                    ExamHall.exam_id.is_(None),
                    ExamHall.exam_type_id == legacy_exam_type.id,
                    session_scope,
                ))
        return filters
    if hall.exam_type_id:
        return [and_(ExamHall.exam_type_id == hall.exam_type_id, session_scope)]
    return [ExamHall.id == hall.id]


def seat_mixer_attendance_sync_preview(plan):
    """Compare a saved layout with hall attendance enrollment without writes."""
    hall = plan["hall"]
    student_ids = plan["student_ids"]
    current_rows = ExamHallEnrollment.query.filter_by(exam_hall_id=hall.id).all()
    current_by_student = {row.student_id: row for row in current_rows}
    incoming = set(student_ids)
    other_rows = (
        ExamHallEnrollment.query
        .join(ExamHall, ExamHallEnrollment.exam_hall_id == ExamHall.id)
        .filter(
            ExamHallEnrollment.student_id.in_(student_ids),
            ExamHallEnrollment.exam_hall_id != hall.id,
            ExamHall.is_active.is_(True),
            or_(*seat_mixer_same_exam_hall_filters(hall)),
        )
        .options(joinedload(ExamHallEnrollment.exam_hall))
        .all()
    ) if student_ids else []
    other_pairs = {(row.student_id, row.exam_hall_id) for row in other_rows}
    other_record_pairs = set()
    if other_pairs:
        other_records = AttendanceRecord.query.filter(
            AttendanceRecord.student_id.in_({student_id for student_id, _ in other_pairs}),
            AttendanceRecord.exam_hall_id.in_({hall_id for _, hall_id in other_pairs}),
        ).all()
        other_record_pairs = {
            (record.student_id, record.exam_hall_id)
            for record in other_records
        }

    transfers = []
    blockers = []
    for row in other_rows:
        student = plan["students_by_id"].get(row.student_id)
        hall_name = row.exam_hall.name if row.exam_hall else f"Hall #{row.exam_hall_id}"
        item = {
            "student_id": row.student_id,
            "student_name": student.full_name if student else f"Arday #{row.student_id}",
            "hall_name": hall_name,
        }
        if (row.student_id, row.exam_hall_id) in other_record_pairs:
            blockers.append(item)
        else:
            transfers.append(item)

    extras = [
        {
            "student_id": row.student_id,
            "student_name": row.student.full_name if row.student else f"Arday #{row.student_id}",
        }
        for row in current_rows
        if row.student_id not in incoming
    ]
    academic_year = db.session.get(AcademicYear, plan["year_id"])
    return {
        "success": True,
        "hall_id": hall.id,
        "hall_name": hall.name,
        "academic_year_id": plan["year_id"],
        "academic_year_name": academic_year.name if academic_year else "",
        "exam_id": hall.exam_id,
        "exam_name": hall.exam.name,
        "exam_session_id": hall.exam_session_id,
        "exam_session": serialize_seat_mixer_session(hall.exam_session),
        "version_id": plan["version"].id,
        "version_label": plan["version"].label,
        "snapshot_id": plan["snapshot"].id,
        "student_count": len(student_ids),
        "seated_count": len(plan["seats_by_student"]),
        "unseated_count": len(student_ids) - len(plan["seats_by_student"]),
        "new_count": len(incoming - set(current_by_student)),
        "already_in_hall_count": len(incoming & set(current_by_student)),
        "transfer_count": len(transfers),
        "kept_outside_plan": extras,
        "transfer_students": transfers,
        "blocked_students": blockers,
        "students": [
            {
                "student_id": student_id,
                "student_code": getattr(plan["students_by_id"].get(student_id), "student_code", ""),
                "student_name": getattr(plan["students_by_id"].get(student_id), "full_name", f"Arday #{student_id}"),
                "class_name": (plan["placements"].get((student_id, plan["year_id"])) or {}).get("class_name", ""),
                "seat": plan["seats_by_student"].get(student_id),
                "already_in_hall": student_id in current_by_student,
            }
            for student_id in student_ids
        ],
        "can_sync": not blockers,
    }


def serialize_saved_assignments(hall, assignments, academic_year_id=None, ssn_exam_id=None):
    """Hydrate compact snapshot rows from the canonical Student records."""
    if academic_year_id is None:
        academic_year_id = seat_mixer_hall_year_id(hall)
    student_ids = [item["student_id"] for item in assignments]
    students = (
        Student.query
        .filter(Student.id.in_(student_ids))
        .options(joinedload(Student.academic_class), joinedload(Student.academic_level))
        .all()
    ) if student_ids else []
    student_map = {student.id: student for student in students}
    assignment_counts = hall_frequency_counts(student_ids, hall.id)
    ssn_meta_by_student = ssn_candidate_meta_for_students(ssn_exam_id, student_ids)
    saved_data = []
    for assignment in assignments:
        student = student_map.get(assignment["student_id"])
        if not student:
            continue
        saved_data.append({
            "student_id": student.id,
            **serialize_student(
                student,
                assignment_counts.get(student.id, 0),
                academic_year_id=academic_year_id,
                ssn_meta=ssn_meta_by_student.get(student.id),
            ),
            "row": assignment["row"],
            "table": assignment["table"],
            "seat": assignment["seat"],
        })
    return saved_data


def history_metadata(version_id):
    snapshots = (
        SeatMixerSaveSnapshot.query
        .filter_by(version_id=version_id)
        .order_by(SeatMixerSaveSnapshot.created_at.desc(), SeatMixerSaveSnapshot.id.desc())
        .limit(SEAT_MIXER_HISTORY_LIMIT)
        .all()
    )
    current_id = current_snapshot_id(version_id)
    if current_id is None and snapshots:
        current_id = snapshots[0].id
    return [{
        "id": snapshot.id,
        # Stored timestamps are UTC-naive. Mark them as UTC so the browser can
        # render the correct local date and time for the administrator.
        "created_at": snapshot.created_at.replace(tzinfo=timezone.utc).isoformat() if snapshot.created_at else None,
        "integrity_score": snapshot.integrity_score,
        "near_adjacency_count": snapshot.near_adjacency_count,
        "placed_count": snapshot.placed_count,
        "is_current": snapshot.id == current_id,
    } for snapshot in snapshots], current_id


@seat_mixer_bp.before_request
@login_required
def require_login():
    enforce_endpoint_permission()


@seat_mixer_bp.route("/")
def index():
    """Main page — single-page app with all 3 screens.

    Screen 1: Exam Halls list + create form
    Screen 2: Versions list per hall
    Screen 3: Builder (per Hall + Version)
    """
    academic_years = AcademicYear.query.order_by(
        AcademicYear.is_current.desc(), AcademicYear.name.desc(), AcademicYear.id.desc()
    ).all()
    current_year = get_current_academic_year() or (academic_years[0] if academic_years else None)
    requested_year_id = request.args.get("academic_year_id", type=int)
    selected_year = db.session.get(AcademicYear, requested_year_id) if requested_year_id else current_year
    if requested_year_id and not selected_year:
        abort(404)

    requested_exam_scope = request.args.get("exam_id")
    requested_ssn_exam_id = request.args.get("ssn_exam_id", type=int)
    if requested_ssn_exam_id is None and current_workspace() == WORKSPACE_SSN:
        default_exam = default_ssn_exam_with_integration()
        requested_ssn_exam_id = default_exam.id if default_exam else None
    ssn_scope = None
    if requested_ssn_exam_id:
        ssn_exam = db.session.get(SsnJointExam, requested_ssn_exam_id)
        integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=requested_ssn_exam_id).first() if ssn_exam else None
        if not integration:
            abort(409, description="SSN exam-kan wali lama xirin core Exam rasmi ah.")
        if requested_exam_scope and str(integration.core_exam_id) != str(requested_exam_scope):
            abort(409, description="SSN exam-ka iyo core Exam-ka la doortay isma waafaqaan.")
        requested_exam_scope = str(integration.core_exam_id)
        ssn_scope, scope_error = resolve_ssn_scope(requested_ssn_exam_id, integration.core_exam_id, selected_year.id if selected_year else None)
        if scope_error:
            abort(409, description=scope_error)
    exams = seat_mixer_exams_for_year(selected_year.id if selected_year else None)
    unassigned_exam_scope = requested_exam_scope == "unassigned"
    if unassigned_exam_scope:
        selected_exam = None
    elif requested_exam_scope:
        selected_exam_id = int(requested_exam_scope) if str(requested_exam_scope).isdigit() else None
        selected_exam = db.session.get(Exam, selected_exam_id) if selected_exam_id else None
        if not selected_exam or not selected_year or selected_exam.academic_year_id != selected_year.id:
            abort(404)
    else:
        selected_exam = exams[0] if exams else None

    requested_session_id = request.args.get("exam_session_id", type=int)
    session_options = seat_mixer_sessions_for_exam(
        selected_year.id if selected_year else None,
        selected_exam.id if selected_exam else None,
    )
    selected_session = next(
        (session for session in session_options if session.id == requested_session_id),
        None,
    )
    if requested_session_id and not selected_session:
        abort(404)

    # Legacy halls without an explicit scope remain visible only in the
    # current-year bucket. New halls always carry their selected year.
    legacy_fallback_year_id = current_year.id if current_year else None
    all_halls = (
        ExamHall.query
        .filter_by(is_active=True)
        .order_by(ExamHall.sort_order, ExamHall.name)
        .all()
    )
    if not requested_exam_scope and selected_year and selected_exam:
        has_selected_exam_hall = any(
            seat_mixer_hall_year_id(hall, legacy_fallback_year_id) == selected_year.id
            and seat_mixer_hall_exam_id(hall) == selected_exam.id
            for hall in all_halls
        )
        has_unassigned_hall = any(
            seat_mixer_hall_year_id(hall, legacy_fallback_year_id) == selected_year.id
            and seat_mixer_hall_exam_id(hall) is None
            for hall in all_halls
        )
        if not has_selected_exam_hall and has_unassigned_hall:
            unassigned_exam_scope = True
            selected_exam = None
    halls = [
        hall for hall in all_halls
        if seat_mixer_hall_year_id(hall, legacy_fallback_year_id) == (selected_year.id if selected_year else None)
        and (
            (unassigned_exam_scope and seat_mixer_hall_exam_id(hall) is None)
            or (not unassigned_exam_scope and selected_exam and seat_mixer_hall_exam_id(hall) == selected_exam.id)
        )
        and (not selected_session or hall.exam_session_id == selected_session.id)
    ]

    # The builder must use the year-aware hierarchy, not the global legacy
    # level/class tables. Keep every year's scoped options in the page so the
    # front-page selector can reload a clean year-specific hall list.
    levels_by_year = {
        str(academic_year.id): seat_mixer_levels_for_year(academic_year.id)
        for academic_year in academic_years
    }
    levels = levels_by_year.get(str(selected_year.id), []) if selected_year else []
    if ssn_scope and selected_year:
        levels = seat_mixer_levels_for_ssn_scope(selected_year.id, ssn_scope)
    # Serialize hall data
    hall_data = []
    for h in halls:
        hall_data.append({
            "id": h.id,
            "name": h.name,
            "code": h.code,
            "academic_year_id": seat_mixer_hall_year_id(h, legacy_fallback_year_id),
            "exam_id": seat_mixer_hall_exam_id(h),
            "exam_name": h.exam.name if h.exam else None,
            "exam_session_id": h.exam_session_id,
            "exam_session": serialize_seat_mixer_session(h.exam_session),
            "academic_year_name": (
                h.academic_year.name if h.academic_year else
                h.exam.academic_year.name if h.exam and h.exam.academic_year else
                h.exam_type.academic_year.name if h.exam_type and h.exam_type.academic_year else
                (current_year.name if current_year and seat_mixer_hall_year_id(h, legacy_fallback_year_id) == current_year.id else None)
            ),
            "start_time": h.start_time.strftime("%Y-%m-%dT%H:%M") if h.start_time else None,
            "end_time": h.end_time.strftime("%Y-%m-%dT%H:%M") if h.end_time else None,
            "version_count": len(h.versions),
            "is_expired": is_expired(h),
        })

    return render_template(
        "admin/seat_mixer_index.html",
        halls=hall_data,
        levels=levels,
        academic_years=[{"id": year.id, "name": year.name} for year in academic_years],
        academic_year_id=selected_year.id if selected_year else None,
        exams=[{"id": exam.id, "name": exam.name} for exam in exams],
        exam_id=selected_exam.id if selected_exam else None,
        exam_scope="unassigned" if unassigned_exam_scope else (str(selected_exam.id) if selected_exam else ""),
        sessions=[serialize_seat_mixer_session(session) for session in session_options],
        session_id=selected_session.id if selected_session else None,
        levels_by_year=levels_by_year,
        class_palette=CLASS_PALETTE,
        school_name=get_school_name(),
        ssn_scope=ssn_scope,
        ssn_exam_id=requested_ssn_exam_id,
    )


@seat_mixer_bp.route("/api/create-hall", methods=["POST"])
def api_create_hall():
    """Create a new exam hall with its first version."""
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    start = data.get("start")
    end = data.get("end")
    requested_year_id = data.get("academic_year_id")
    requested_exam_id = data.get("exam_id")
    requested_session_id = data.get("exam_session_id")
    requested_ssn_exam_id = data.get("ssn_exam_id")
    try:
        requested_year_id = int(requested_year_id) if requested_year_id else None
    except (TypeError, ValueError):
        requested_year_id = None
    try:
        requested_exam_id = int(requested_exam_id) if requested_exam_id else None
    except (TypeError, ValueError):
        requested_exam_id = None
    try:
        requested_session_id = int(requested_session_id) if requested_session_id else None
    except (TypeError, ValueError):
        requested_session_id = None
    try:
        requested_ssn_exam_id = int(requested_ssn_exam_id) if requested_ssn_exam_id else None
    except (TypeError, ValueError):
        requested_ssn_exam_id = None
    academic_year = db.session.get(AcademicYear, requested_year_id) if requested_year_id else get_current_academic_year()
    exam = db.session.get(Exam, requested_exam_id) if requested_exam_id else None
    session = db.session.get(ExamSession, requested_session_id) if requested_session_id else None

    if not name:
        return jsonify({"error": "Hall name is required"}), 400
    if not academic_year:
        return jsonify({"error": "Select a valid academic year before creating an exam hall."}), 400
    if not exam or exam.academic_year_id != academic_year.id or not exam.is_active:
        return jsonify({"error": "Select a valid exam type for the selected academic year."}), 400
    _, ssn_scope_error = resolve_ssn_scope(requested_ssn_exam_id, exam.id, academic_year.id)
    if ssn_scope_error:
        return jsonify({"error": ssn_scope_error}), 409
    if requested_session_id and (
        not session
        or session.academic_year_id != academic_year.id
        or session.exam_id != exam.id
    ):
        return jsonify({"error": "Select a valid scheduled sitting for the selected exam type."}), 400

    # Parse datetimes
    try:
        start_dt = parse_optional_datetime(start, "start")
        end_dt = parse_optional_datetime(end, "end")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if start_dt and end_dt and end_dt <= start_dt:
        return jsonify({"error": "End time must be after start time"}), 400

    # Generate unique code
    existing_count = ExamHall.query.count()
    code = f"HALL-{existing_count + 1}"
    while ExamHall.query.filter_by(code=code).first():
        existing_count += 1
        code = f"HALL-{existing_count + 1}"

    hall = ExamHall(
        name=name,
        code=code,
        start_time=start_dt,
        end_time=end_dt,
        sort_order=existing_count,
        academic_year_id=academic_year.id,
        exam_id=exam.id,
        exam_session_id=session.id if session else None,
    )
    db.session.add(hall)
    db.session.flush()

    # Create first version
    version = ExamHallVersion(
        exam_hall_id=hall.id,
        version_number=1,
        label="Version 1",
    )
    db.session.add(version)
    db.session.commit()

    audit("Seat Mixer", f"Created exam hall '{name}' (code: {code})")
    return jsonify({
        "success": True,
        "hall": {
            "id": hall.id,
            "name": hall.name,
            "code": hall.code,
            "academic_year_id": seat_mixer_hall_year_id(
                hall,
                get_current_academic_year().id if get_current_academic_year() else None,
            ),
            "academic_year_name": hall.academic_year.name if hall.academic_year else None,
            "exam_id": hall.exam_id,
            "exam_name": hall.exam.name if hall.exam else None,
            "exam_session_id": hall.exam_session_id,
            "exam_session": serialize_seat_mixer_session(hall.exam_session),
            "start_time": hall.start_time.strftime("%Y-%m-%dT%H:%M") if hall.start_time else None,
            "end_time": hall.end_time.strftime("%Y-%m-%dT%H:%M") if hall.end_time else None,
            "version_count": 1,
            "is_expired": is_expired(hall),
        },
        "version": {
            "id": version.id,
            "label": version.label,
            "version_number": version.version_number,
        },
    })


@seat_mixer_bp.route("/api/hall/<int:hall_id>", methods=["PATCH", "DELETE"])
def api_manage_hall(hall_id):
    """Rename, schedule, or remove an Exam Hall with a single persisted source."""
    hall = db.session.get(ExamHall, hall_id) or abort(404)

    if request.method == "DELETE":
        # The UI always asks for confirmation. Requiring this flag also protects
        # the API from accidental destructive calls.
        if not (request.get_json(silent=True) or {}).get("confirm"):
            return jsonify({"error": "Deletion must be explicitly confirmed"}), 400

        # Exam halls are shared by Seat Mixer and Attendance. A hard delete
        # cascades into the roster, attendance history, and saved seat plans.
        has_linked_data = any((
            ExamHallEnrollment.query.filter_by(exam_hall_id=hall.id).first(),
            AttendanceRecord.query.filter_by(exam_hall_id=hall.id).first(),
            SeatAssignment.query.filter_by(exam_hall_id=hall.id).first(),
            SeatMixerAssignment.query.join(ExamHallVersion).filter(
                ExamHallVersion.exam_hall_id == hall.id
            ).first(),
            SeatMixerSaveSnapshot.query.join(ExamHallVersion).filter(
                ExamHallVersion.exam_hall_id == hall.id
            ).first(),
        ))
        if has_linked_data:
            return jsonify({
                "error": (
                    "Hall-kan lama tirtirin karo: wuxuu leeyahay diiwaan arday, "
                    "xaadirin ama qorshe fadhi oo weli muhiim ah. Xogta waa la ilaaliyey."
                )
            }), 409

        name = hall.name
        for version in hall.versions:
            for key in (seat_mixer_class_color_key(version.id), seat_mixer_current_snapshot_key(version.id)):
                setting = db.session.get(Setting, key)
                if setting:
                    db.session.delete(setting)
        db.session.delete(hall)
        db.session.commit()
        audit("Seat Mixer", f"Deleted exam hall '{name}' and its saved versions")
        return jsonify({"success": True})

    data = request.get_json(silent=True) or {}
    name = (data.get("name") if "name" in data else hall.name) or ""
    name = name.strip()
    if not name:
        return jsonify({"error": "Hall name is required"}), 400
    try:
        start_dt = parse_optional_datetime(data.get("start") if "start" in data else hall.start_time, "start")
        end_dt = parse_optional_datetime(data.get("end") if "end" in data else hall.end_time, "end")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if start_dt and end_dt and end_dt <= start_dt:
        return jsonify({"error": "End time must be after start time"}), 400

    if "exam_id" in data:
        try:
            requested_exam_id = int(data.get("exam_id"))
        except (TypeError, ValueError):
            requested_exam_id = None
        exam = db.session.get(Exam, requested_exam_id) if requested_exam_id else None
        hall_year_id = seat_mixer_hall_year_id(hall)
        if not exam or exam.academic_year_id != hall_year_id or not exam.is_active:
            return jsonify({"error": "Select a valid exam type for this hall's academic year."}), 400
        if hall.exam_id != exam.id and any(
            SeatMixerAssignment.query.filter_by(version_id=version.id).first()
            or SeatMixerSaveSnapshot.query.filter_by(version_id=version.id).first()
            or SeatAssignment.query.filter_by(exam_hall_id=hall.id).first()
            for version in hall.versions
        ):
            return jsonify({
                "error": "A hall with saved seating cannot be moved to another exam type. Create a new hall for the new exam."
            }), 409
        hall.exam_id = exam.id

    if "exam_session_id" in data:
        raw_session_id = data.get("exam_session_id")
        try:
            requested_session_id = int(raw_session_id) if raw_session_id else None
        except (TypeError, ValueError):
            requested_session_id = None
        session = db.session.get(ExamSession, requested_session_id) if requested_session_id else None
        if session and (
            session.academic_year_id != seat_mixer_hall_year_id(hall)
            or session.exam_id != hall.exam_id
        ):
            return jsonify({"error": "Select a scheduled sitting belonging to this hall's exam and academic year."}), 400
        if hall.exam_session_id != requested_session_id and any(
            SeatMixerAssignment.query.filter_by(version_id=version.id).first()
            or SeatMixerSaveSnapshot.query.filter_by(version_id=version.id).first()
            or SeatAssignment.query.filter_by(exam_hall_id=hall.id).first()
            for version in hall.versions
        ):
            return jsonify({
                "error": "A hall with saved seating cannot be moved to another sitting. Create a new hall for the new sitting."
            }), 409
        hall.exam_session_id = requested_session_id

    hall.name = name
    hall.start_time = start_dt
    hall.end_time = end_dt
    db.session.commit()
    audit("Seat Mixer", f"Updated exam hall '{hall.name}'")
    return jsonify({
        "success": True,
        "hall": {
            "id": hall.id,
            "name": hall.name,
            "code": hall.code,
            "academic_year_id": seat_mixer_hall_year_id(
                hall,
                get_current_academic_year().id if get_current_academic_year() else None,
            ),
            "academic_year_name": hall.academic_year.name if hall.academic_year else None,
            "exam_id": hall.exam_id,
            "exam_name": hall.exam.name if hall.exam else None,
            "exam_session_id": hall.exam_session_id,
            "exam_session": serialize_seat_mixer_session(hall.exam_session),
            "start_time": hall.start_time.strftime("%Y-%m-%dT%H:%M") if hall.start_time else None,
            "end_time": hall.end_time.strftime("%Y-%m-%dT%H:%M") if hall.end_time else None,
            "version_count": len(hall.versions),
            "is_expired": is_expired(hall),
        },
    })


@seat_mixer_bp.route("/api/hall/<int:hall_id>/add-version", methods=["POST"])
def api_add_version(hall_id):
    """Add a new version to a hall."""
    hall = db.session.get(ExamHall, hall_id) or abort(404)

    version_number = len(hall.versions) + 1
    version = ExamHallVersion(
        exam_hall_id=hall.id,
        version_number=version_number,
        label=f"Version {version_number}",
    )
    db.session.add(version)
    db.session.commit()

    audit("Seat Mixer", f"Added version {version_number} to hall '{hall.name}'")
    return jsonify({
        "success": True,
        "version": {
            "id": version.id,
            "label": version.label,
            "version_number": version.version_number,
        },
    })


@seat_mixer_bp.route("/api/version/<int:version_id>", methods=["PATCH", "DELETE"])
def api_manage_version(version_id):
    """Rename or delete a single saved layout version."""
    version = db.session.get(ExamHallVersion, version_id) or abort(404)
    hall_name = version.hall.name
    if request.method == "DELETE":
        if not (request.get_json(silent=True) or {}).get("confirm"):
            return jsonify({"error": "Deletion must be explicitly confirmed"}), 400
        label = version.label
        for key in (seat_mixer_class_color_key(version.id), seat_mixer_current_snapshot_key(version.id)):
            setting = db.session.get(Setting, key)
            if setting:
                db.session.delete(setting)
        db.session.delete(version)
        db.session.commit()
        audit("Seat Mixer", f"Deleted layout version '{label}' from hall '{hall_name}'")
        return jsonify({"success": True})

    data = request.get_json(silent=True) or {}
    label = (data.get("label") or "").strip()
    if not label:
        return jsonify({"error": "Version name is required"}), 400
    version.label = label
    db.session.commit()
    audit("Seat Mixer", f"Renamed layout version to '{label}' in hall '{hall_name}'")
    return jsonify({"success": True, "version": {"id": version.id, "label": version.label}})


@seat_mixer_bp.route("/api/version/<int:version_id>/duplicate", methods=["POST"])
def api_duplicate_version(version_id):
    """Clone a saved layout into a separately manageable history version."""
    source = db.session.get(ExamHallVersion, version_id) or abort(404)
    next_number = (
        db.session.query(func.max(ExamHallVersion.version_number))
        .filter_by(exam_hall_id=source.exam_hall_id)
        .scalar()
        or 0
    ) + 1
    duplicate = ExamHallVersion(
        exam_hall_id=source.exam_hall_id,
        version_number=next_number,
        label=f"{source.label} copy",
    )
    db.session.add(duplicate)
    db.session.flush()
    for assignment in source.assignments:
        db.session.add(SeatMixerAssignment(
            version_id=duplicate.id,
            student_id=assignment.student_id,
            row_number=assignment.row_number,
            table_number=assignment.table_number,
            seat_number=assignment.seat_number,
            rows_config=assignment.rows_config,
            tables_per_row_config=assignment.tables_per_row_config,
            seats_per_table_config=assignment.seats_per_table_config,
        ))
    save_version_class_colors(duplicate.id, version_class_colors(source.id))
    db.session.commit()
    audit("Seat Mixer", f"Duplicated layout '{source.label}' in hall '{source.hall.name}'")
    return jsonify({"success": True, "version": {
        "id": duplicate.id,
        "label": duplicate.label,
        "version_number": duplicate.version_number,
    }})


@seat_mixer_bp.route("/api/appearance", methods=["GET", "PATCH"])
def api_appearance():
    """Persist dedicated Seat Mixer appearance preferences in existing settings."""
    if request.method == "GET":
        return jsonify({"appearance": seat_mixer_appearance()})
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"error": "Appearance settings must be an object"}), 400
    appearance = seat_mixer_appearance()
    for key in SEAT_MIXER_APPEARANCE_DEFAULTS:
        if key in payload:
            appearance[key] = payload[key]
    setting = db.session.get(Setting, SEAT_MIXER_APPEARANCE_KEY) or Setting(key=SEAT_MIXER_APPEARANCE_KEY)
    setting.value = json.dumps(appearance)
    db.session.add(setting)
    db.session.commit()
    audit("Seat Mixer", "Updated Seat Mixer appearance settings")
    return jsonify({"success": True, "appearance": appearance})


@seat_mixer_bp.route("/api/hall/<int:hall_id>/versions")
def api_versions(hall_id):
    """List all versions for a hall with their saved status."""
    hall = db.session.get(ExamHall, hall_id) or abort(404)
    selected_year_id = request.args.get("academic_year_id", type=int)
    selected_exam_id = request.args.get("exam_id", type=int)
    selected_session_id = request.args.get("exam_session_id", type=int)
    if selected_year_id:
        effective_year_id = seat_mixer_hall_year_id(
            hall,
            get_current_academic_year().id if get_current_academic_year() else None,
        )
        if effective_year_id != selected_year_id:
            return jsonify({"error": "This exam hall belongs to a different academic year."}), 409
    if selected_exam_id and hall.exam_id != selected_exam_id:
        return jsonify({"error": "This exam hall belongs to a different exam type."}), 409
    if selected_session_id and hall.exam_session_id != selected_session_id:
        return jsonify({"error": "This exam hall belongs to a different scheduled sitting."}), 409

    ordered_versions = sorted(
        hall.versions,
        key=lambda item: (item.updated_at or item.created_at or datetime.min, item.id),
        reverse=True,
    )
    latest_id = ordered_versions[0].id if ordered_versions else None
    versions = []
    for v in hall.versions:
        has_saved = db.session.query(
            SeatMixerAssignment.query.filter_by(version_id=v.id).exists()
        ).scalar() or db.session.query(
            SeatMixerSaveSnapshot.query.filter_by(version_id=v.id).exists()
        ).scalar()

        versions.append({
            "id": v.id,
            "label": v.label,
            "version_number": v.version_number,
            "has_saved": has_saved,
            "created_at": v.created_at.isoformat() if v.created_at else None,
            "updated_at": v.updated_at.isoformat() if v.updated_at else None,
            "assignment_count": SeatMixerAssignment.query.filter_by(version_id=v.id).count(),
            "is_latest": v.id == latest_id,
        })

    return jsonify({
        "hall": {
            "id": hall.id,
            "name": hall.name,
            "academic_year_id": seat_mixer_hall_year_id(
                hall,
                get_current_academic_year().id if get_current_academic_year() else None,
            ),
            "academic_year_name": hall.academic_year.name if hall.academic_year else None,
            "exam_id": hall.exam_id,
            "exam_name": hall.exam.name if hall.exam else None,
            "exam_session_id": hall.exam_session_id,
            "exam_session": serialize_seat_mixer_session(hall.exam_session),
            "start_time": hall.start_time.strftime("%Y-%m-%dT%H:%M") if hall.start_time else None,
            "end_time": hall.end_time.strftime("%Y-%m-%dT%H:%M") if hall.end_time else None,
            "is_expired": is_expired(hall),
        },
        "versions": versions,
    })


@seat_mixer_bp.route("/api/students")
def api_students():
    """Fetch real students for selected classes — scoped by selected academic year.

    Also returns where each student is already assigned within the selected
    exam sitting (if anywhere).
    """
    class_ids = request.args.getlist("class_ids", type=int)
    hall_id = request.args.get("hall_id", type=int)
    exam_id = request.args.get("exam_id", type=int)
    requested_school_id = request.args.get("school_id", type=int)
    requested_session_id = request.args.get("exam_session_id", type=int)
    requested_ssn_exam_id = request.args.get("ssn_exam_id", type=int)

    if not class_ids or not exam_id:
        return jsonify({"students": []})

    academic_year_id = request.args.get("academic_year_id", type=int)
    current_year = db.session.get(AcademicYear, academic_year_id) if academic_year_id else get_current_academic_year()
    if not current_year:
        return jsonify({"error": "No current academic year found"}), 400

    selected_exam = db.session.get(Exam, exam_id)
    if not selected_exam or selected_exam.academic_year_id != current_year.id or not selected_exam.is_active:
        return jsonify({"error": "Select an active exam type from the selected academic year."}), 400
    ssn_scope, ssn_scope_error = resolve_ssn_scope(requested_ssn_exam_id, selected_exam.id, current_year.id)
    if ssn_scope_error:
        return jsonify({"error": ssn_scope_error}), 409
    selected_hall = db.session.get(ExamHall, hall_id) if hall_id else None
    if hall_id:
        scope_error = seat_mixer_scope_error(
            selected_hall,
            academic_year_id=current_year.id,
            exam_id=selected_exam.id,
            require_active_exam=True,
        )
        if scope_error:
            return jsonify({"error": scope_error}), 409

    # A student's placement is unique per exam sitting, not per exam type.
    # When the builder is opened for a new sitting, assignments from another
    # sitting under the same exam must remain available instead of triggering
    # the transfer dialog. Use the hall's persisted scope as a fallback so a
    # stale/missing client query parameter cannot broaden this boundary.
    if selected_hall:
        if requested_session_id and selected_hall.exam_session_id != requested_session_id:
            return jsonify({"error": "This exam hall belongs to a different scheduled sitting."}), 409
        selected_session_id = selected_hall.exam_session_id
    else:
        selected_session_id = requested_session_id

    if selected_session_id:
        selected_session = db.session.get(ExamSession, selected_session_id)
        if (
            not selected_session
            or selected_session.academic_year_id != current_year.id
            or selected_session.exam_id != selected_exam.id
        ):
            return jsonify({"error": "Select a scheduled sitting belonging to the selected exam type."}), 400

    # Single query with eager loading — no N+1
    students = students_for_current_classes(
        current_year,
        class_ids,
        include_ssn_mapped=ssn_scope is not None,
    )
    if ssn_scope is not None:
        if requested_school_id:
            school_student_ids = set(
                ssn_scope.get("school_student_ids", {}).get(str(requested_school_id), [])
            )
            students = [student for student in students if student.id in school_student_ids]
        else:
            students = [student for student in students if student.id in ssn_scope["student_ids"]]

    # The live roster remains the source of truth. Hall frequency is queried
    # separately against exam-scoped history for the currently selected hall.
    student_ids = [s.id for s in students]
    if not student_ids:
        return jsonify({"students": []})

    ssn_meta = ssn_candidate_meta_for_students(requested_ssn_exam_id, student_ids)

    counts = hall_frequency_counts(student_ids, hall_id)
    existing = (
        db.session.query(
            SeatMixerAssignment.student_id,
            ExamHall.name.label("hall_name"),
            ExamHall.id.label("hall_id"),
            ExamHallVersion.label.label("version_label"),
            ExamHallVersion.id.label("version_id"),
        )
        .join(ExamHallVersion, SeatMixerAssignment.version_id == ExamHallVersion.id)
        .join(ExamHall, ExamHallVersion.exam_hall_id == ExamHall.id)
        .join(Exam, Exam.id == ExamHall.exam_id)
        .filter(
            SeatMixerAssignment.student_id.in_(student_ids),
            ExamHall.exam_id == exam_id,
            Exam.academic_year_id == current_year.id,
            (
                ExamHall.exam_session_id == selected_session_id
                if selected_session_id
                else ExamHall.exam_session_id.is_(None)
            ),
        )
        .all()
    )
    assignment_map = {}
    for row in existing:
        assignment_map[row.student_id] = {
            "hall_name": row.hall_name,
            "hall_id": row.hall_id,
            "version_label": row.version_label,
            "version_id": row.version_id,
        }

    student_data = [
        serialize_student(
            s,
            counts.get(s.id, 0),
            assignment_map.get(s.id),
            current_year.id,
            ssn_meta.get(s.id),
        )
        for s in students
    ]

    return jsonify({"students": student_data, "ssn_scope": ssn_scope and {key: value for key, value in ssn_scope.items() if key != "student_ids"}})


@seat_mixer_bp.route("/api/version/<int:version_id>/data")
def api_version_data(version_id):
    """Load the active saved revision (or a requested history preview)."""
    version = db.session.get(ExamHallVersion, version_id) or abort(404)
    hall = version.hall
    scope_error = seat_mixer_scope_error(hall)
    if scope_error:
        return jsonify({"error": scope_error}), 409
    hall_exam = hall.exam
    hall_exam_type = hall.exam_type
    hall_scope_year_id = seat_mixer_hall_year_id(hall)
    default_academic_year_id = hall_scope_year_id or (
        get_current_academic_year().id if get_current_academic_year() else None
    )
    academic_year_id = default_academic_year_id
    requested_snapshot_id = request.args.get("snapshot_id", type=int)
    requested_ssn_exam_id = request.args.get("ssn_exam_id", type=int)
    current_id = current_snapshot_id(version_id)
    snapshot = None
    if requested_snapshot_id:
        snapshot = SeatMixerSaveSnapshot.query.filter_by(
            id=requested_snapshot_id,
            version_id=version_id,
        ).first() or abort(404)
    elif current_id:
        snapshot = SeatMixerSaveSnapshot.query.filter_by(
            id=current_id,
            version_id=version_id,
        ).first()
    if snapshot is None:
        snapshot = (
            SeatMixerSaveSnapshot.query
            .filter_by(version_id=version_id)
            .order_by(SeatMixerSaveSnapshot.created_at.desc(), SeatMixerSaveSnapshot.id.desc())
            .first()
        )

    selected_students = {}
    last_meta = "Loaded (saved)"
    if snapshot:
        saved_layout = snapshot_payload(snapshot)
        if saved_layout:
            if saved_layout.get("academic_year_id") and int(saved_layout["academic_year_id"]) != hall_scope_year_id:
                return jsonify({"error": "This saved seating revision belongs to a different academic year."}), 409
            if saved_layout.get("exam_id") and int(saved_layout["exam_id"]) != hall.exam_id:
                return jsonify({"error": "This saved seating revision belongs to a different exam type."}), 409
            config = saved_layout["config"]
            assignment_rows = saved_layout["assignments"]
            selected_students = saved_layout["selected_students"]
            last_meta = saved_layout["last_meta"]
            # An explicitly scoped hall is authoritative. Only legacy halls
            # may recover their year from an older snapshot.
            academic_year_id = hall_scope_year_id or saved_layout.get("academic_year_id") or default_academic_year_id
        else:
            config = normalized_layout_config({})
            assignment_rows = []
    else:
        # Backward-compatible path for layouts saved before history snapshots.
        assignments = SeatMixerAssignment.query.filter_by(version_id=version_id).all()
        config = normalized_layout_config({
            "rows": assignments[0].rows_config if assignments else 3,
            "tablesPerRow": assignments[0].tables_per_row_config if assignments else 5,
            "seatsPerTable": assignments[0].seats_per_table_config if assignments else 2,
        })
        assignment_rows = [{
            "student_id": assignment.student_id,
            "row": assignment.row_number,
            "table": assignment.table_number,
            "seat": assignment.seat_number,
        } for assignment in assignments]

    try:
        ssn_scope, ssn_scope_error = resolve_ssn_scope(requested_ssn_exam_id, hall.exam_id, academic_year_id)
        if ssn_scope_error:
            return jsonify({"error": ssn_scope_error}), 409
        scoped_ids = ssn_scope["student_ids"] if ssn_scope is not None else None
        saved_ids = {item["student_id"] for item in assignment_rows} | {student_id for student_ids in selected_students.values() for student_id in student_ids}
        if scoped_ids is not None and not saved_ids.issubset(scoped_ids):
            return jsonify({"error": "Qorshahan hore looma samayn SSN roster-kan."}), 409
        validate_seat_mixer_students(
            [item["student_id"] for item in assignment_rows]
            + [student_id for student_ids in selected_students.values() for student_id in student_ids],
            academic_year_id,
            include_ssn_mapped=ssn_scope is not None,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 422

    config["classColors"] = version_class_colors(version_id)

    return jsonify({
        "version_id": version_id,
        "hall_id": hall.id,
        "hall_name": hall.name,
        "exam_id": hall.exam_id,
        "exam_name": hall.exam.name if hall.exam else None,
        "exam_session_id": hall.exam_session_id,
        "exam_session": serialize_seat_mixer_session(hall.exam_session),
        "version_label": version.label,
        "is_expired": is_expired(hall),
        "config": config,
        "saved_data": serialize_saved_assignments(
            hall,
            assignment_rows,
            academic_year_id,
            requested_ssn_exam_id,
        ),
        "selected_students": selected_students,
        "academic_year_id": academic_year_id,
        "snapshot_id": snapshot.id if snapshot else None,
        "is_preview": bool(requested_snapshot_id and snapshot and snapshot.id != current_id),
        "last_meta": last_meta,
    })


@seat_mixer_bp.route("/api/version/<int:version_id>/class-colors", methods=["PATCH"])
def api_version_class_colors(version_id):
    """Persist one manual color override without changing the seating layout."""
    version = db.session.get(ExamHallVersion, version_id) or abort(404)
    if is_expired(version.hall):
        return jsonify({"error": "Cannot change an expired hall layout"}), 400

    payload = request.get_json(silent=True) or {}
    class_key = str(payload.get("selection_key") or payload.get("class_id") or "").strip()
    color = payload.get("color")
    try:
        class_id = selected_class_id(class_key)
    except (TypeError, ValueError):
        return jsonify({"error": "A valid class is required"}), 400
    if not SELECTION_KEY_RE.fullmatch(class_key):
        return jsonify({"error": "A valid class selection is required"}), 400
    if not db.session.get(AcademicClass, class_id):
        return jsonify({"error": "The selected class no longer exists"}), 404
    if not isinstance(color, str) or not HEX_COLOR_RE.fullmatch(color):
        return jsonify({"error": "Color must use #RRGGBB format"}), 400
    color = color.upper()

    selected_ids = payload.get("selected_class_ids", [])
    if not isinstance(selected_ids, list):
        selected_ids = []
    selected_ids = {str(item) for item in selected_ids if SELECTION_KEY_RE.fullmatch(str(item))}
    selected_ids.add(class_key)
    colors = version_class_colors(version_id)
    for other_id in selected_ids:
        if other_id == class_key:
            continue
        other_color = colors.get(other_id, get_class_color(selected_class_id(other_id)))
        if other_color.upper() == color:
            return jsonify({"error": "That color is already assigned to another selected class"}), 409

    colors[class_key] = color
    try:
        save_version_class_colors(version_id, colors)
        db.session.commit()
        audit("Seat Mixer", f"Updated class color for layout '{version.label}'")
        return jsonify({"success": True, "class_colors": colors})
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 500


@seat_mixer_bp.route("/api/save", methods=["POST"])
def api_save():
    """Create a new immutable save revision and make it the active layout."""
    data = request.get_json(silent=True) or {}
    version_id = data.get("version_id")
    assignments = data.get("assignments", [])
    config = data.get("config", {})

    if not version_id:
        return jsonify({"error": "Missing version_id"}), 400

    version = db.session.get(ExamHallVersion, version_id) or abort(404)
    hall = version.hall

    # Don't allow saving to expired halls
    if is_expired(hall):
        return jsonify({"error": "Cannot save to an expired hall"}), 400

    try:
        normalized_config = normalized_layout_config(config)
        normalized_rows = normalized_assignments(assignments, normalized_config)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    selected_students = normalized_selected_students(data.get("selected_students", {}))
    raw_transfer_ids = data.get("transfer_student_ids", [])
    if not isinstance(raw_transfer_ids, list):
        return jsonify({"error": "Transfer confirmations must be a list of student IDs."}), 400
    transfer_student_ids = set()
    try:
        for student_id in raw_transfer_ids:
            if isinstance(student_id, bool):
                raise ValueError
            transfer_student_ids.add(int(student_id))
    except (TypeError, ValueError):
        return jsonify({"error": "Transfer confirmations contain an invalid student ID."}), 400

    incoming_student_ids = {
        item["student_id"] for item in normalized_rows
    } | {
        student_id
        for student_ids in selected_students.values()
        for student_id in student_ids
    }
    if transfer_student_ids - incoming_student_ids:
        return jsonify({"error": "A confirmed student transfer is not included in this layout."}), 400

    last_meta = str(data.get("last_meta") or "Saved layout").strip()[:160] or "Saved layout"
    requested_academic_year_id = data.get("academic_year_id")
    requested_exam_id = data.get("exam_id")
    try:
        requested_academic_year_id = int(requested_academic_year_id) if requested_academic_year_id else None
    except (TypeError, ValueError):
        requested_academic_year_id = None
    try:
        requested_exam_id = int(requested_exam_id) if requested_exam_id else None
    except (TypeError, ValueError):
        requested_exam_id = None

    hall_scope_year_id = seat_mixer_hall_year_id(hall)
    if hall_scope_year_id and requested_academic_year_id and requested_academic_year_id != hall_scope_year_id:
        return jsonify({"error": "This exam hall is scoped to a different academic year."}), 400
    academic_year_id = hall_scope_year_id or requested_academic_year_id or (
        get_current_academic_year().id if get_current_academic_year() else None
    )
    if not academic_year_id or not db.session.get(AcademicYear, academic_year_id):
        return jsonify({"error": "Select a valid academic year before saving the arrangement."}), 400
    if not requested_exam_id or hall.exam_id != requested_exam_id:
        return jsonify({"error": "Select the exam type assigned to this hall before saving the arrangement."}), 400
    scope_error = seat_mixer_scope_error(
        hall,
        academic_year_id=academic_year_id,
        exam_id=requested_exam_id,
        require_active_exam=True,
    )
    if scope_error:
        return jsonify({"error": scope_error}), 400
    requested_ssn_exam_id = data.get("ssn_exam_id")
    try:
        requested_ssn_exam_id = int(requested_ssn_exam_id) if requested_ssn_exam_id else None
    except (TypeError, ValueError):
        requested_ssn_exam_id = None
    ssn_scope, ssn_scope_error = resolve_ssn_scope(requested_ssn_exam_id, requested_exam_id, academic_year_id) if requested_ssn_exam_id else (None, None)
    if ssn_scope_error:
        return jsonify({"error": ssn_scope_error}), 409
    if ssn_scope is not None and ssn_scope.get("unmapped_count"):
        return jsonify({
            "error": (
                f"{ssn_scope['unmapped_count']} SSN imtixaan-gale wali core identity ma leh. "
                "Marka hore dhammee mapping-ka; seat plan aan dhammeystirnayn lama kaydin karo."
            )
        }), 409
    if ssn_scope is not None and not incoming_student_ids.issubset(ssn_scope["student_ids"]):
        return jsonify({"error": "SSN scope-ka wuxuu diiday arday aan ku jirin roster-ka SSN."}), 409
    try:
        validate_seat_mixer_students(
            [item["student_id"] for item in normalized_rows]
            + [student_id for student_ids in selected_students.values() for student_id in student_ids],
            academic_year_id,
            include_ssn_mapped=ssn_scope is not None,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 422

    other_assignments = active_assignments_elsewhere(
        incoming_student_ids,
        version_id,
        requested_exam_id,
        hall.exam_session_id,
    )
    conflicting_student_ids = {row.student_id for row, _, _ in other_assignments}
    unconfirmed_ids = conflicting_student_ids - transfer_student_ids
    if unconfirmed_ids:
        return jsonify({
            "error": "Arday la doortay wuxuu hore ugu jiraa qorshe hall kale. Xaqiiji wareejinta ka hor kaydinta.",
            "conflicts": [
                {
                    "student_id": row.student_id,
                    "hall_name": other_hall.name,
                    "version_label": other_version.label,
                }
                for row, other_version, other_hall in other_assignments
                if row.student_id in unconfirmed_ids
            ],
        }), 409
    stale_transfer_ids = transfer_student_ids - conflicting_student_ids
    if stale_transfer_ids:
        return jsonify({
            "error": "Qorshaha ardaygu wuu isbeddelay. Dib u cusboonaysii hall-ka oo mar kale isku day.",
        }), 409

    try:
        transfers_by_version = {}
        for row, source_version, source_hall in other_assignments:
            if row.student_id in transfer_student_ids:
                transfers_by_version.setdefault(source_version.id, set()).add(row.student_id)

        for source_version_id, moved_ids in transfers_by_version.items():
            source_version = db.session.get(ExamHallVersion, source_version_id)
            source_snapshot = db.session.get(
                SeatMixerSaveSnapshot,
                current_snapshot_id(source_version_id),
            )
            source_layout = snapshot_payload(source_snapshot) if source_snapshot else None
            active_source_rows = SeatMixerAssignment.query.filter_by(version_id=source_version_id).all()
            if source_layout:
                source_config = source_layout["config"]
                source_selected = source_layout["selected_students"]
            else:
                source_config = normalized_layout_config({
                    "rows": active_source_rows[0].rows_config if active_source_rows else 3,
                    "tablesPerRow": active_source_rows[0].tables_per_row_config if active_source_rows else 5,
                    "seatsPerTable": active_source_rows[0].seats_per_table_config if active_source_rows else 2,
                })
                source_selected = {}

            remaining_source_rows = [
                {
                    "student_id": row.student_id,
                    "row": row.row_number,
                    "table": row.table_number,
                    "seat": row.seat_number,
                }
                for row in active_source_rows
                if row.student_id not in moved_ids
            ]
            remaining_source_selected = {
                class_id: [student_id for student_id in student_ids if student_id not in moved_ids]
                for class_id, student_ids in source_selected.items()
            }
            remaining_source_selected = {
                class_id: student_ids
                for class_id, student_ids in remaining_source_selected.items()
                if student_ids
            }
            replace_active_assignments(source_version_id, remaining_source_rows, source_config)
            create_layout_snapshot(
                source_version_id,
                remaining_source_rows,
                source_config,
                remaining_source_selected,
                f"Updated after transfer to {hall.name} / {version.label}"[:160],
                academic_year_id,
                requested_exam_id,
                requested_ssn_exam_id,
            )

        replace_active_assignments(version_id, normalized_rows, normalized_config)
        snapshot, metrics = create_layout_snapshot(
            version_id=version_id,
            assignments=normalized_rows,
            config=normalized_config,
            selected_students=selected_students,
            last_meta=last_meta,
            academic_year_id=academic_year_id,
            exam_id=requested_exam_id,
            ssn_exam_id=requested_ssn_exam_id,
        )
        db.session.commit()
        audit(
            "Seat Mixer",
            f"Saved layout revision for '{hall.name}' / '{version.label}' ({len(normalized_rows)} seats)",
        )
        history, _ = history_metadata(version_id)
        return jsonify({
            "success": True,
            "count": len(normalized_rows),
            "snapshot_id": snapshot.id,
            "metrics": metrics,
            "history": history,
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


@seat_mixer_bp.route("/api/version/<int:version_id>/attendance-sync", methods=["GET", "POST"])
def api_attendance_sync(version_id):
    """Preview or explicitly sync a saved seating roster into hall attendance."""
    version = db.session.get(ExamHallVersion, version_id) or abort(404)
    requested_ssn_exam_id = request.args.get("ssn_exam_id", type=int)
    try:
        plan = seat_mixer_attendance_plan(version)
    except (ValueError, EnrollmentValidationError) as exc:
        return jsonify({"success": False, "error": str(exc)}), 409

    if requested_ssn_exam_id:
        ssn_scope, ssn_scope_error = resolve_ssn_scope(
            requested_ssn_exam_id,
            version.hall.exam_id,
            plan["year_id"],
        )
        if ssn_scope_error:
            return jsonify({"success": False, "error": ssn_scope_error}), 409
        if ssn_scope.get("unmapped_count"):
            return jsonify({
                "success": False,
                "error": (
                    f"{ssn_scope['unmapped_count']} SSN imtixaan-gale wali core identity ma leh. "
                    "Dhammee mapping-ka ka hor intaadan xaadirinta hall-ka u gudbin."
                ),
            }), 409
        if not set(plan["student_ids"]).issubset(ssn_scope["student_ids"]):
            return jsonify({"success": False, "error": "Qorshaha kuraastu wuxuu leeyahay arday aan ku jirin SSN roster-ka."}), 409

    preview = seat_mixer_attendance_sync_preview(plan)
    if request.method == "GET":
        return jsonify(preview)

    data = request.get_json(silent=True) or {}
    try:
        requested_snapshot_id = int(data.get("snapshot_id"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Dib u eeg qorshaha kuraasta ka hor xaqiijinta."}), 400
    if requested_snapshot_id != plan["snapshot"].id:
        return jsonify({"success": False, "error": "Qorshaha kuraastu wuu isbeddelay. Dib u fur hordhaca oo mar kale xaqiiji."}), 409

    hall = plan["hall"]
    same_exam_filters = seat_mixer_same_exam_hall_filters(hall)
    locked_halls = (
        ExamHall.query
        .filter(ExamHall.is_active.is_(True), or_(*same_exam_filters))
        .order_by(ExamHall.id.asc())
        .with_for_update()
        .all()
    )
    if hall.id not in {item.id for item in locked_halls}:
        return jsonify({"success": False, "error": "Hall-kan imtixaanku hadda ma shaqaynayo."}), 409
    if current_snapshot_id(version.id) != requested_snapshot_id:
        db.session.rollback()
        return jsonify({"success": False, "error": "Qorshaha la kaydiyey wuu isbeddelay intii hordhacu furnaa. Dib u eeg qorshaha cusub."}), 409

    # Attendance writers take the same hall-row lock, so this recheck cannot
    # race with a mark being saved while an unmarked enrollment is transferred.
    preview = seat_mixer_attendance_sync_preview(plan)
    if preview["blocked_students"]:
        names = ", ".join(item["student_name"] for item in preview["blocked_students"][:5])
        suffix = " iyo arday kale" if len(preview["blocked_students"]) > 5 else ""
        return jsonify({
            "success": False,
            "error": f"Isku-waafajintu way istaagtay: arday leh xaadirin hore ayaa hall kale ku jira ({names}{suffix}). Diiwaankaas marka hore si gaar ah u eeg.",
            "blocked_students": preview["blocked_students"],
        }), 409

    transfer_rows = (
        ExamHallEnrollment.query
        .join(ExamHall, ExamHallEnrollment.exam_hall_id == ExamHall.id)
        .filter(
            ExamHallEnrollment.student_id.in_(plan["student_ids"]),
            ExamHallEnrollment.exam_hall_id != hall.id,
            ExamHall.is_active.is_(True),
            or_(*same_exam_filters),
        )
        .with_for_update()
        .all()
    )
    transfer_pairs = {(row.student_id, row.exam_hall_id) for row in transfer_rows}
    if transfer_pairs:
        existing_records = AttendanceRecord.query.filter(
            AttendanceRecord.student_id.in_({student_id for student_id, _ in transfer_pairs}),
            AttendanceRecord.exam_hall_id.in_({hall_id for _, hall_id in transfer_pairs}),
        ).with_for_update().all()
        existing_record_pairs = {
            (record.student_id, record.exam_hall_id)
            for record in existing_records
        }
        if transfer_pairs & existing_record_pairs:
            db.session.rollback()
            return jsonify({
                "success": False,
                "error": "Isku-waafajintu way istaagtay: xaadirin ayaa la diiwaangeliyey intii hordhacu furnaa. Dib u eeg xogta hall-ka kale.",
            }), 409

    try:
        for row in transfer_rows:
            db.session.delete(row)

        existing_target = {
            row.student_id: row
            for row in ExamHallEnrollment.query
            .filter_by(exam_hall_id=hall.id)
            .with_for_update()
            .all()
        }
        added_count = 0
        for student_id in plan["student_ids"]:
            enrollment = existing_target.get(student_id)
            if enrollment is None:
                enrollment = ExamHallEnrollment(exam_hall_id=hall.id, student_id=student_id)
                db.session.add(enrollment)
                added_count += 1
            seat = plan["seats_by_student"].get(student_id)
            enrollment.seat_plan_version_id = version.id
            enrollment.seat_plan_snapshot_id = plan["snapshot"].id
            enrollment.seat_row_number = seat["row"] if seat else None
            enrollment.seat_table_number = seat["table"] if seat else None
            enrollment.seat_number = seat["seat"] if seat else None

        hall.attendance_seat_plan_version_id = version.id
        hall.attendance_seat_plan_snapshot_id = plan["snapshot"].id
        audit(
            "Seat Mixer Attendance",
            f"Synced saved plan {plan['snapshot'].id} for '{hall.name}' to attendance: {len(plan['student_ids'])} students, {added_count} added, {len(transfer_rows)} moved.",
        )
        db.session.commit()
        return jsonify({
            "success": True,
            "snapshot_id": plan["snapshot"].id,
            "student_count": len(plan["student_ids"]),
            "added_count": added_count,
            "transferred_count": len(transfer_rows),
            "kept_outside_plan_count": len(preview["kept_outside_plan"]),
            "unseated_count": preview["unseated_count"],
            "attendance_url": url_for(
                "admin_attendance.dashboard",
                academic_year_id=plan["year_id"],
                exam_id=hall.exam_id,
                exam_hall_id=hall.id,
                exam_session_id=hall.exam_session_id,
                ssn_exam_id=requested_ssn_exam_id,
            ),
        })
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Seat Mixer attendance sync failed for version %s", version_id)
        return jsonify({"success": False, "error": "Qorshaha xaadirinta lama isku-waafajin. Xogtii hore lama beddelin; fadlan mar kale isku day."}), 500


@seat_mixer_bp.route("/api/version/<int:version_id>/history")
def api_version_history(version_id):
    """List the rolling save history for one layout version."""
    version = db.session.get(ExamHallVersion, version_id) or abort(404)
    scope_error = seat_mixer_scope_error(version.hall)
    if scope_error:
        return jsonify({"error": scope_error}), 409
    history, current_id = history_metadata(version_id)
    return jsonify({"history": history, "current_snapshot_id": current_id})


@seat_mixer_bp.route("/api/version/<int:version_id>/history/<int:snapshot_id>")
def api_history_snapshot(version_id, snapshot_id):
    """Return one historical layout in the same shape as the active builder data."""
    version = db.session.get(ExamHallVersion, version_id) or abort(404)
    scope_error = seat_mixer_scope_error(version.hall)
    if scope_error:
        return jsonify({"error": scope_error}), 409
    snapshot = SeatMixerSaveSnapshot.query.filter_by(
        id=snapshot_id,
        version_id=version_id,
    ).first() or abort(404)
    layout = snapshot_payload(snapshot)
    if not layout:
        return jsonify({"error": "This saved layout is no longer valid"}), 422
    if layout.get("academic_year_id") and int(layout["academic_year_id"]) != seat_mixer_hall_year_id(version.hall):
        return jsonify({"error": "This saved seating revision belongs to a different academic year."}), 409
    if layout.get("exam_id") and int(layout["exam_id"]) != version.hall.exam_id:
        return jsonify({"error": "This saved seating revision belongs to a different exam type."}), 409
    try:
        validate_seat_mixer_students(
            [item["student_id"] for item in layout["assignments"]]
            + [student_id for student_ids in layout["selected_students"].values() for student_id in student_ids],
            seat_mixer_hall_year_id(version.hall),
            include_ssn_mapped=bool(request.args.get("ssn_exam_id", type=int)),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 422
    config = dict(layout["config"])
    config["classColors"] = version_class_colors(version_id)
    return jsonify({
        "version_id": version_id,
        "hall_id": version.exam_hall_id,
        "hall_name": version.hall.name,
        "version_label": version.label,
        "is_expired": is_expired(version.hall),
        "config": config,
        "saved_data": serialize_saved_assignments(
            version.hall,
            layout["assignments"],
            seat_mixer_hall_year_id(version.hall),
            request.args.get("ssn_exam_id", type=int),
        ),
        "selected_students": layout["selected_students"],
        "snapshot_id": snapshot.id,
        "is_preview": snapshot.id != current_snapshot_id(version_id),
        "last_meta": layout["last_meta"],
    })


@seat_mixer_bp.route("/api/version/<int:version_id>/history/<int:snapshot_id>/restore", methods=["POST"])
def api_restore_history_snapshot(version_id, snapshot_id):
    """Make one saved revision the active layout without discarding history."""
    version = db.session.get(ExamHallVersion, version_id) or abort(404)
    scope_error = seat_mixer_scope_error(version.hall, require_active_exam=True)
    if scope_error:
        return jsonify({"error": scope_error}), 409
    if is_expired(version.hall):
        return jsonify({"error": "Cannot restore an expired hall layout"}), 400
    snapshot = SeatMixerSaveSnapshot.query.filter_by(
        id=snapshot_id,
        version_id=version_id,
    ).first() or abort(404)
    layout = snapshot_payload(snapshot)
    if not layout:
        return jsonify({"error": "This saved layout is no longer valid"}), 422
    if layout.get("academic_year_id") and int(layout["academic_year_id"]) != seat_mixer_hall_year_id(version.hall):
        return jsonify({"error": "This saved seating revision belongs to a different academic year."}), 409
    if layout.get("exam_id") and int(layout["exam_id"]) != version.hall.exam_id:
        return jsonify({"error": "This saved seating revision belongs to a different exam type."}), 409
    try:
        restorable_rows = normalized_assignments(layout["assignments"], layout["config"])
        validate_seat_mixer_students(
            [item["student_id"] for item in restorable_rows]
            + [student_id for student_ids in layout["selected_students"].values() for student_id in student_ids],
            seat_mixer_hall_year_id(version.hall),
            include_ssn_mapped=bool(request.args.get("ssn_exam_id", type=int)),
        )
        restore_student_ids = {
            item["student_id"] for item in restorable_rows
        } | {
            student_id
            for student_ids in layout["selected_students"].values()
            for student_id in student_ids
        }
        restore_conflicts = active_assignments_elsewhere(
            restore_student_ids,
            version_id,
            version.hall.exam_id,
        )
        if restore_conflicts:
            return jsonify({
                "error": "Qorshahan hore kuma soo celin kartid: arday ayaa hadda hall kale ugu qoran. Marka hore ka wareeji qorshaha kale.",
                "conflicts": [
                    {
                        "student_id": row.student_id,
                        "hall_name": other_hall.name,
                        "version_label": other_version.label,
                    }
                    for row, other_version, other_hall in restore_conflicts
                ],
            }), 409
        replace_active_assignments(version_id, restorable_rows, layout["config"])
        set_current_snapshot_id(version_id, snapshot.id)
        db.session.commit()
        audit("Seat Mixer", f"Restored save revision {snapshot.id} for '{version.hall.name}' / '{version.label}'")
        history, _ = history_metadata(version_id)
        return jsonify({"success": True, "snapshot_id": snapshot.id, "history": history})
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 500


@seat_mixer_bp.route("/api/version/<int:version_id>/history/<int:snapshot_id>", methods=["DELETE"])
def api_delete_history_snapshot(version_id, snapshot_id):
    """Permanently remove one unneeded layout revision without touching others."""
    version = db.session.get(ExamHallVersion, version_id) or abort(404)
    scope_error = seat_mixer_scope_error(version.hall)
    if scope_error:
        return jsonify({"error": scope_error}), 409
    if not (request.get_json(silent=True) or {}).get("confirm"):
        return jsonify({"error": "Deletion must be explicitly confirmed"}), 400
    snapshot = SeatMixerSaveSnapshot.query.filter_by(
        id=snapshot_id,
        version_id=version_id,
    ).first() or abort(404)

    try:
        was_current = snapshot.id == current_snapshot_id(version_id)
        if was_current:
            replacement = (
                SeatMixerSaveSnapshot.query
                .filter(
                    SeatMixerSaveSnapshot.version_id == version_id,
                    SeatMixerSaveSnapshot.id != snapshot.id,
                )
                .order_by(SeatMixerSaveSnapshot.created_at.desc(), SeatMixerSaveSnapshot.id.desc())
                .first()
            )
            if replacement:
                layout = snapshot_payload(replacement)
                if not layout:
                    return jsonify({"error": "The replacement saved layout is no longer valid"}), 422
                replacement_rows = normalized_assignments(layout["assignments"], layout["config"])
                replace_active_assignments(version_id, replacement_rows, layout["config"])
                set_current_snapshot_id(version_id, replacement.id)
            else:
                SeatMixerAssignment.query.filter_by(version_id=version_id).delete(synchronize_session=False)
                clear_current_snapshot_id(version_id)

        db.session.delete(snapshot)
        db.session.commit()
        audit("Seat Mixer", f"Deleted save revision {snapshot_id} for '{version.hall.name}' / '{version.label}'")
        history, active_snapshot_id = history_metadata(version_id)
        return jsonify({
            "success": True,
            "history": history,
            "current_snapshot_id": active_snapshot_id,
        })
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 500


@seat_mixer_bp.route("/api/class-students")
def api_class_students():
    """Get students from same class for replacement modal — single query."""
    class_id = request.args.get("class_id", type=int)
    version_id = request.args.get("version_id", type=int)
    hall_id = request.args.get("hall_id", type=int)
    current_student_id = request.args.get("current_student_id", type=int)
    requested_school_id = request.args.get("school_id", type=int)
    requested_ssn_exam_id = request.args.get("ssn_exam_id", type=int)

    if not class_id:
        return jsonify({"error": "Missing class_id"}), 400

    academic_year_id = request.args.get("academic_year_id", type=int)
    current_year = db.session.get(AcademicYear, academic_year_id) if academic_year_id else get_current_academic_year()
    if not current_year:
        return jsonify({"error": "No current academic year found"}), 400

    version = db.session.get(ExamHallVersion, version_id) if version_id else None
    hall = version.hall if version else (db.session.get(ExamHall, hall_id) if hall_id else None)
    if version and hall_id and version.exam_hall_id != hall_id:
        return jsonify({"error": "The selected version does not belong to this exam hall."}), 409
    scope_error = seat_mixer_scope_error(hall, academic_year_id=current_year.id) if hall else None
    if scope_error:
        return jsonify({"error": scope_error}), 409

    # Single query for students in this class
    ssn_scope, ssn_scope_error = resolve_ssn_scope(requested_ssn_exam_id, hall.exam_id if hall and hall.exam_id else 0, current_year.id)
    if ssn_scope_error:
        return jsonify({"error": ssn_scope_error}), 409
    students = students_for_current_classes(
        current_year,
        [class_id],
        include_ssn_mapped=ssn_scope is not None,
    )
    if ssn_scope is not None:
        if requested_school_id:
            school_student_ids = set(
                ssn_scope.get("school_student_ids", {}).get(str(requested_school_id), [])
            )
            students = [student for student in students if student.id in school_student_ids]
        else:
            students = [student for student in students if student.id in ssn_scope["student_ids"]]

    # Single query for existing seat positions in this version
    seat_positions = {}
    if version:
        existing = (
            SeatMixerAssignment.query
            .filter_by(version_id=version_id)
            .all()
        )
        for sa in existing:
            seat_positions[sa.student_id] = {
                "row": sa.row_number,
                "table": sa.table_number,
                "seat": sa.seat_number,
            }

    student_ids = [s.id for s in students]
    assignment_counts = hall_frequency_counts(student_ids, hall_id)
    ssn_meta = ssn_candidate_meta_for_students(requested_ssn_exam_id, student_ids)

    student_data = []
    for s in students:
        pos = seat_positions.get(s.id)
        if pos:
            position = {
                "row": pos["row"],
                "table": pos["table"],
                "seat": pos["seat"],
                "label": f"R{pos['row']+1} T{pos['table']+1} S{pos['seat']+1}",
            }
        else:
            position = {"row": None, "table": None, "seat": None, "label": "Not Assigned"}

        student_data.append({
            **serialize_student(
                s,
                assignment_counts.get(s.id, 0),
                academic_year_id=current_year.id,
                ssn_meta=ssn_meta.get(s.id),
            ),
            "position": position,
            "is_current": s.id == current_student_id,
        })

    return jsonify({"students": student_data})


@seat_mixer_bp.route("/print")
def print_arrangement():
    """Dedicated plain print/export view for one version."""
    version_id = request.args.get("version_id", type=int)
    orientation = request.args.get("orientation", "portrait").lower()
    requested_ssn_exam_id = request.args.get("ssn_exam_id", type=int)
    document_type = request.args.get("document", "seating").strip().lower()
    print_subject = request.args.get("subject", "").strip()
    attendance_date = request.args.get("attendance_date", "").strip()
    attendance_date_label = attendance_date
    if attendance_date:
        try:
            parsed_attendance_date = datetime.strptime(attendance_date, "%Y-%m-%d")
            weekday_names = {
                "Monday": "Isniin",
                "Tuesday": "Talaado",
                "Wednesday": "Arbaco",
                "Thursday": "Khamiis",
                "Friday": "Jimco",
                "Saturday": "Sabti",
                "Sunday": "Axad",
            }
            attendance_date_label = (
                f"{weekday_names.get(parsed_attendance_date.strftime('%A'), parsed_attendance_date.strftime('%A'))}, "
                f"{parsed_attendance_date.strftime('%B')} {parsed_attendance_date.day}, {parsed_attendance_date.year}."
            )
        except ValueError:
            attendance_date_label = attendance_date
    if orientation not in {"portrait", "landscape"}:
        orientation = "landscape"
    if document_type not in {"seating", "student_list", "attendance", "stickers"}:
        document_type = "seating"
    if document_type in {"student_list", "attendance", "stickers"} and not requested_ssn_exam_id:
        return jsonify({"error": "Liiska imtixaan-galayaasha wuxuu u baahan yahay SSN exam scope."}), 409
    if document_type == "stickers":
        orientation = "portrait"

    if not version_id:
        flash("Missing version ID.", "danger")
        return redirect(url_for("seat_mixer.index"))

    version = db.session.get(ExamHallVersion, version_id) or abort(404)
    scope_error = seat_mixer_scope_error(version.hall)
    if scope_error:
        return jsonify({"error": scope_error}), 409
    hall = version.hall
    if not hall.exam_id:
        flash("Hall-kan ma laha Exam Type rasmi ah. Ku xiro Exam Type ka hor intaadan daabicin seating plan.", "warning")
        return redirect(url_for(
            "seat_mixer.index",
            academic_year_id=seat_mixer_hall_year_id(hall),
        ))

    # Load saved assignments with eager-loaded student data
    assignments = (
        SeatMixerAssignment.query
        .filter_by(version_id=version_id)
        .options(joinedload(SeatMixerAssignment.student))
        .order_by(
            SeatMixerAssignment.row_number,
            SeatMixerAssignment.table_number,
            SeatMixerAssignment.seat_number,
        )
        .all()
    )

    if not assignments:
        flash("No saved arrangement found for this version.", "warning")
        return redirect(url_for("seat_mixer.index"))

    rows = assignments[0].rows_config or 3
    tables_per_row = assignments[0].tables_per_row_config or 5
    seats_per_table = assignments[0].seats_per_table_config or 2
    compact_portrait = (
        orientation == "portrait"
        and rows == 3
        and tables_per_row == 5
        and seats_per_table == 2
    )
    seat_map = {(item.row_number, item.table_number, item.seat_number): item for item in assignments}
    print_columns = [
        {"side": side, "rows": []}
        for side in ("MIDIG", "DHEXE", "BIDIX")
    ]
    for row_number in range(rows):
        tables = []
        for table_number in range(tables_per_row):
            tables.append({
                "row": row_number,
                "table": table_number,
                "seats": [seat_map.get((row_number, table_number, seat_number)) for seat_number in range(seats_per_table)],
            })
        side, grid_column = seat_row_placement(row_number, rows)
        print_columns[grid_column - 1]["rows"].append({
            "number": row_number + 1,
            "side": side,
            "tables": tables,
        })
    hall_exam = hall.exam
    hall_exam_type = hall.exam_type
    academic_year_id = seat_mixer_hall_year_id(
        hall,
        get_current_academic_year().id if get_current_academic_year() else None,
    )
    ssn_exam = None
    ssn_organization = None
    if requested_ssn_exam_id:
        _, ssn_scope_error = resolve_ssn_scope(
            requested_ssn_exam_id,
            hall.exam_id,
            academic_year_id,
        )
        if ssn_scope_error:
            return jsonify({"error": ssn_scope_error}), 409
        ssn_exam = db.session.get(SsnJointExam, requested_ssn_exam_id)
        ssn_organization = ssn_exam.organization if ssn_exam else None
    print_placements = {}
    print_classes = {}
    class_counts = {}
    for assignment in assignments:
        student = assignment.student
        if student:
            placement = enrollment_placement_for_student(student, academic_year_id) or {}
            print_placements[student.id] = placement
            class_id = placement.get("academic_class_id") or student.academic_class_id
            class_name = placement.get("class_name") or (student.academic_class.name if student.academic_class else "")
            if class_id and class_name:
                print_classes.setdefault(class_id, class_name)
                class_counts[class_id] = class_counts.get(class_id, 0) + 1

    class_colors = version_class_colors(version_id)
    # Reuse the ID-card verification token/QR mechanism. Existing active
    # issues are preferred; missing issues are created through the same helper
    # used by ID Cards so every printed student receives a valid destination.
    from .routes_id_cards import get_or_create_issue, resolve_id_card_year_id
    student_qr = {}
    issues_created = False
    if document_type != "stickers":
        for assignment in assignments:
            student = assignment.student
            if not student or student.id in student_qr:
                continue
            issue_year_id = resolve_id_card_year_id(student, academic_year_id)
            # The shared helper repairs missing dates, expires stale Active rows,
            # and creates a fresh issue when the previous card has expired.
            issue = get_or_create_issue(student, academic_year_id=issue_year_id, exam_id=hall.exam_id)
            issues_created = True
            student_qr[str(student.id)] = id_card_qr_payload(issue, exam_id=hall.exam_id)
    if issues_created:
        db.session.commit()

    academic_year = db.session.get(AcademicYear, academic_year_id) if academic_year_id else None
    academic_year_name = academic_year.name if academic_year else ""
    exam_name = hall_exam.name if hall_exam else hall_exam_type.name if hall_exam_type else ""
    logo_setting = db.session.get(Setting, "logo_path")
    if ssn_organization:
        print_name = (ssn_organization.name or "SSN").upper()
        print_logo_path = ssn_organization.logo_path or (ssn_exam.logo_path if ssn_exam else None)
        print_logo = stored_photo_url(print_logo_path) if print_logo_path else None
    else:
        print_name = get_school_name().upper()
        print_logo = stored_photo_url(logo_setting.value) if logo_setting and logo_setting.value else None
    ssn_print_groups = []
    ssn_meta_by_student = {}
    if requested_ssn_exam_id:
        assigned_students = [item.student for item in assignments if item.student]
        ssn_meta_by_student = ssn_candidate_meta_for_students(
            requested_ssn_exam_id,
            [student.id for student in assigned_students],
        )
        grouped_by_school = {}
        for student in assigned_students:
            meta = ssn_meta_by_student.get(student.id, {})
            school_name = meta.get("ssn_school_name") or "Dugsi aan la cayimin"
            placement = print_placements.get(student.id, {})
            class_name = (
                meta.get("ssn_class")
                or placement.get("class_name")
                or (student.academic_class.name if student.academic_class else "Fasal aan la cayimin")
            )
            school_group = grouped_by_school.setdefault(school_name, {})
            school_group[class_name] = school_group.get(class_name, 0) + 1
        for school_name, classes in sorted(grouped_by_school.items(), key=lambda item: item[0].lower()):
            ssn_print_groups.append({
                "school_name": school_name,
                "classes": [
                    {"name": class_name, "count": count}
                    for class_name, count in sorted(classes.items(), key=lambda item: item[0].lower())
                ],
            })
    if document_type == "stickers":
        student_ids = [assignment.student.id for assignment in assignments if assignment.student]
        mapped_rows = (
            db.session.query(
                SsnCandidateCoreMap.core_student_id,
                SsnExamCandidate,
                SsnSchool,
            )
            .join(SsnExamCandidate, SsnExamCandidate.id == SsnCandidateCoreMap.candidate_id)
            .join(SsnSchool, SsnSchool.id == SsnExamCandidate.school_id)
            .filter(
                SsnCandidateCoreMap.ssn_exam_id == requested_ssn_exam_id,
                SsnCandidateCoreMap.core_student_id.in_(student_ids or [-1]),
                SsnExamCandidate.status.notin_(("withdrawn", "deleted")),
            )
            .all()
        )
        candidate_by_student = {
            row.core_student_id: (row[1], row[2])
            for row in mapped_rows
        }
        missing_students = [student_id for student_id in student_ids if student_id not in candidate_by_student]
        if missing_students:
            return jsonify({
                "error": "Qaar ka mid ah ardayda Seat Mixer-ka kuma laha SSN candidate mapping; sticker lama daabici karo.",
            }), 409

        # Reference codes belong to the SSN candidate, not to a hall or Seat
        # Mixer version. Repair only legacy ledger gaps here; never regenerate
        # a code because a sticker is being printed.
        ledger_repaired = False
        sticker_rows = []
        for assignment in assignments:
            student = assignment.student
            if not student:
                continue
            candidate, school = candidate_by_student[student.id]
            current_code = (candidate.candidate_code or "").strip().upper()
            had_reservation = bool(
                current_code
                and SsnCandidateReferenceCode.query.filter_by(reference_code=current_code).first()
            )
            ensure_candidate_reference_code(candidate)
            if not had_reservation:
                ledger_repaired = True
            scan_url = url_for(
                "ssn_submission.scan_ssn_candidate",
                token=candidate.qr_token,
                _external=True,
            )
            placement = print_placements.get(student.id, {})
            sticker_rows.append({
                # The school ID is shown as supporting data; the SSN reference
                # code is the official sticker/result-entry identity.
                "candidate_id": candidate.id,
                "student_id": candidate.school_student_id or candidate.candidate_code,
                "candidate_code": candidate.candidate_code,
                "full_name": candidate.full_name_snapshot,
                "school_name": school.name,
                "school_logo": stored_photo_url(school.logo_path),
                "level": candidate.level_label,
                "class_name": candidate.class_label or placement.get("class_name") or "-",
                "gender": candidate.gender_snapshot or "-",
                "photo": stored_photo_url(candidate.photo_path_snapshot) or stored_photo_url(student.photo_path),
                "qr": _ssn_sticker_qr_data(scan_url),
                "scan_url": scan_url,
            })
        if ledger_repaired:
            db.session.commit()
        level_counts = Counter()
        class_counts = Counter()
        school_counts = Counter()
        gender_counts = {"Wiilal": 0, "Gabdho": 0}
        for item in sticker_rows:
            raw_level = str(item.get("level") or "").strip()
            normalized_level = " ".join(raw_level.casefold().replace("-", " ").split())
            if any(token in normalized_level for token in ("sare", "secondary", "form 4", "form4")):
                level_name = "Dugsi Sare"
            elif any(token in normalized_level for token in ("dhexe", "middle", "primary", "grade 8", "8aad", "8 aad")):
                level_name = "Dugsi Dhexe"
            else:
                level_name = raw_level or "Heer aan la cayimin"
            level_counts[level_name] += 1
            class_counts[str(item.get("class_name") or "Fasal aan la cayimin").strip()] += 1
            school_counts[str(item.get("school_name") or "Dugsi aan la cayimin").strip()] += 1
            gender = str(item.get("gender") or "").casefold()
            if gender in {"male", "wiil", "wiilal", "m"}:
                gender_counts["Wiilal"] += 1
            elif gender in {"female", "gabar", "gabdho", "f"}:
                gender_counts["Gabdho"] += 1

        def summary_text(counts):
            return " · ".join(
                f"{name} ({count})"
                for name, count in sorted(counts.items(), key=lambda item: item[0].casefold())
            ) or "-"

        exam_class_name = (
            getattr(hall.academic_class, "name", None)
            or hall.name
            or version.label
            or "Fasal imtixaan"
        )
        sticker_summary = [
            {"label": "Fasal imtixaanka", "value": exam_class_name, "icon": "fa-layer-group", "tone": "primary"},
            {"label": "Wadarta ardayda", "value": str(len(sticker_rows)), "icon": "fa-users", "tone": "teal"},
            {"label": "Heerarka", "value": summary_text(level_counts), "icon": "fa-school-flag", "tone": "blue", "wide": True},
            {"label": "Fasallada", "value": summary_text(class_counts), "icon": "fa-chalkboard-user", "tone": "gold", "wide": True},
            {"label": "Wiilal", "value": str(gender_counts["Wiilal"]), "icon": "fa-person", "tone": "blue"},
            {"label": "Gabdho", "value": str(gender_counts["Gabdho"]), "icon": "fa-person-dress", "tone": "pink"},
            {"label": "Dugsiyada", "value": summary_text(school_counts), "icon": "fa-building-columns", "tone": "purple", "wide": True},
            {"label": "Reference Codes", "value": str(len(sticker_rows)), "icon": "fa-key", "tone": "green"},
        ]
        sticker_pages = [sticker_rows[index:index + 30] for index in range(0, len(sticker_rows), 30)]
        sticker_front_pages = []
        sticker_back_pages = []
        for page in sticker_pages:
            padded_page = list(page) + [None] * (30 - len(page))
            sticker_front_pages.append(padded_page)
            back_page = []
            for row_start in range(0, 30, 3):
                back_page.extend(reversed(padded_page[row_start:row_start + 3]))
            sticker_back_pages.append(back_page)
        return render_template(
            "admin/seat_mixer_stickers_print.html",
            organization_name=(ssn_organization.name if ssn_organization else "SSN · Midowga Imtixaanka Dhexe"),
            organization_logo=(stored_photo_url(ssn_organization.logo_path) if ssn_organization and ssn_organization.logo_path else None),
            exam=ssn_exam,
            hall=hall,
            version=version,
            sticker_front_pages=sticker_front_pages,
            sticker_back_pages=sticker_back_pages,
            total_stickers=len(sticker_rows),
            sticker_summary=sticker_summary,
            back_url=url_for(
                "seat_mixer.index",
                academic_year_id=academic_year_id,
                exam_id=hall.exam_id,
                ssn_exam_id=requested_ssn_exam_id,
            ),
        )
    if document_type in {"student_list", "attendance"}:
        list_rows = []
        for number, assignment in enumerate(assignments, start=1):
            student = assignment.student
            if not student:
                continue
            meta = ssn_meta_by_student.get(student.id, {})
            placement = print_placements.get(student.id, {})
            gender = meta.get("ssn_gender") or student.gender or ""
            gender_label = {
                "Male": "Wiil",
                "Female": "Gabar",
            }.get(gender, gender or "-")
            list_rows.append({
                "number": number,
                "serial": meta.get("ssn_school_student_id") or meta.get("ssn_id") or student.student_code or "-",
                "name": meta.get("ssn_full_name") or student.full_name or "-",
                "gender": gender_label,
                "mother_name": meta.get("ssn_mother_name") or student.mother_name or "-",
                "school_name": meta.get("ssn_school_name") or "-",
                "school_logo": meta.get("ssn_school_logo"),
                "class_name": (
                    meta.get("ssn_class")
                    or placement.get("class_name")
                    or (student.academic_class.name if student.academic_class else "-")
                ),
                "phone": meta.get("ssn_phone") or student.phone or "-",
            })
        list_template = (
            "admin/seat_mixer_attendance_print.html"
            if document_type == "attendance"
            else "admin/seat_mixer_list_print.html"
        )
        school_class_counts = defaultdict(lambda: defaultdict(int))
        school_logos = {}
        for row in list_rows:
            school_class_counts[row["school_name"]][row["class_name"]] += 1
            if row.get("school_logo"):
                school_logos.setdefault(row["school_name"], row["school_logo"])
        school_summary = [
            {
                "name": school_name,
                "logo": school_logos.get(school_name),
                "class_text": " · ".join(
                    f"{class_name} ({count})"
                    for class_name, count in sorted(classes.items(), key=lambda item: item[0].lower())
                ),
            }
            for school_name, classes in sorted(school_class_counts.items(), key=lambda item: item[0].lower())
        ]
        # Keep the attendance footer meaningful when the browser print engine
        # does not expose CSS page counters. A4 portrait comfortably fits
        # The print layout is compacted and tested for 35 attendance rows per
        # A4 portrait page, including the final signature block.
        page_count = max(1, (len(list_rows) + 34) // 35)
        return render_template(
            list_template,
            organization_name=print_name,
            organization_logo=print_logo,
            exam_name=exam_name,
            academic_year_name=academic_year_name,
            hall=hall,
            version=version,
            list_rows=list_rows,
            # The SSN candidate list is deliberately fixed to A4 portrait so
            # all eight requested columns remain readable on one page width.
            orientation="portrait",
            subject=print_subject,
            attendance_date=attendance_date,
            attendance_date_label=attendance_date_label,
            school_summary=school_summary,
            page_count=page_count,
        )
    return render_template(
        "admin/seat_mixer_print.html",
        hall=hall,
        version=version,
        assignments=assignments,
        print_columns=print_columns,
        print_classes=sorted(print_classes.items(), key=lambda item: item[1]),
        class_counts=class_counts,
        seats_per_table=seats_per_table,
        class_color=lambda class_id: class_colors.get(str(class_id), get_class_color(class_id)),
        photo_url=stored_photo_url,
        qr_payload=lambda student_id: student_qr.get(str(student_id)),
        placement_for_student=lambda student_id: print_placements.get(student_id, {}),
        ssn_meta_for_student=lambda student_id: ssn_meta_by_student.get(student_id, {}),
        ssn_print_groups=ssn_print_groups,
        school_name=print_name,
        school_logo=print_logo,
        academic_year_name=academic_year_name,
        exam_name=exam_name,
        exam_session=hall.exam_session,
        exam_session_label=serialize_seat_mixer_session(hall.exam_session)["label"] if hall.exam_session else None,
        hall_start_time=hall.start_time,
        plan_date_label=format_seat_plan_date(hall.start_time),
        orientation=orientation,
        compact_portrait=compact_portrait,
    )
