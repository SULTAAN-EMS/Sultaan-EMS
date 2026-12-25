import re
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from flask import request
from flask_login import current_user

from . import db
from .models import AcademicClass, AcademicLevel, Result, Setting, Student, Subject, Teacher, TeacherActivity, TeacherCodeSequence, TeacherPermission, User
from .services import get_settings, grade_for
from .teacher_scope import exclude_ssn_mapped_students

TEACHER_PERMISSIONS = [
    ("view_dashboard", "View Dashboard"),
    ("view_students", "View Students"),
    ("view_student_profiles", "View Student Profiles"),
    ("view_student_results", "View Student Results"),
    ("view_assigned_subjects", "View Assigned Subjects"),
    ("view_assigned_classes", "View Assigned Classes"),
    ("view_examinations", "View Examinations"),
    ("generate_reports", "Generate Reports"),
    ("export_excel", "Export Excel"),
    ("export_pdf", "Export PDF"),
    ("print_reports", "Print Reports"),
    ("future_ai_features", "Future AI Features"),
    ("future_analysis_features", "Future Analysis Features"),
]

# Backward compatibility for teachers assigned legacy permission keys.
TEACHER_PERMISSION_GROUPS = {
    "view_dashboard": {
        "view_dashboard",
        "view_examination_results",
    },
    "view_students": {
        "view_students",
        "view_assigned_students",
    },
    "view_student_profiles": {
        "view_student_profiles",
        "student_analysis",
    },
    "view_student_results": {
        "view_student_results",
        "view_examination_results",
    },
    "view_assigned_subjects": {"view_assigned_subjects"},
    "view_assigned_classes": {"view_assigned_classes"},
    "view_examinations": {
        "view_examinations",
        "view_examination_results",
    },
    "generate_reports": {
        "generate_reports",
        "reports",
    },
    "export_excel": {
        "export_excel",
        "download_reports",
    },
    "export_pdf": {
        "export_pdf",
        "download_reports",
    },
    "print_reports": {
        "print_reports",
        "reports",
    },
    "future_ai_features": {
        "future_ai_features",
        "ai_insights",
    },
    "future_analysis_features": {
        "future_analysis_features",
        "subject_analysis",
        "exam_comparison",
        "grade_distribution",
        "performance_trends",
        "student_ranking",
        "weak_students",
        "top_performers",
    },
}

SCHOOL_LEVELS = ["Primary", "Middle", "Secondary", "High School"]
EMPLOYMENT_TYPES = ["Full Time", "Part Time", "Contract"]

DEFAULT_TEACHER_SETTINGS = {
    "teacher_code_auto_generate": "on",
    "teacher_code_format": "TC-{seq:04d}",
    "teacher_default_username_format": "{teacher_id}",
    "teacher_password_min_length": "4",
    "teacher_default_password_policy": "any",
    "teacher_theme": "light",
    "teacher_profile_photo_size": "medium",
    "teacher_max_upload_size": "5242880",
    "teacher_default_status": "Active",
    "teacher_card_style": "classic",
}


def get_teacher_settings():
    # get_settings() already contains the stored Setting rows and is cached for
    # this request.  Only fill missing defaults here instead of querying the
    # same settings table again on every teacher page.
    settings = dict(get_settings())
    for key, value in DEFAULT_TEACHER_SETTINGS.items():
        settings.setdefault(key, value)
    settings["teacher_password_min_length"] = "4"
    settings["teacher_default_password_policy"] = "any"
    return settings


def seed_teacher_settings():
    for key, value in DEFAULT_TEACHER_SETTINGS.items():
        if not db.session.get(Setting, key):
            db.session.add(Setting(key=key, value=value))


def teacher_permission_set(teacher):
    return {row.permission for row in teacher.permission_rows}


def teacher_permission_aliases(permission):
    return TEACHER_PERMISSION_GROUPS.get(permission, {permission})


def teacher_has_permission(teacher, permission):
    assigned = teacher_permission_set(teacher)
    if not assigned:
        return True
    granted = set()
    for key in assigned:
        granted.update(teacher_permission_aliases(key))
    required = teacher_permission_aliases(permission)
    return bool(granted & required)


def set_teacher_permissions(teacher, permissions):
    TeacherPermission.query.filter_by(teacher_id=teacher.id).delete()
    for permission in sorted(set(permissions or [])):
        db.session.add(TeacherPermission(teacher_id=teacher.id, permission=permission))


def log_teacher_activity(teacher, action, details=""):
    forwarded_for = request.headers.get("X-Forwarded-For", "") if request else ""
    ip_address = forwarded_for.split(",")[0].strip() or (request.remote_addr if request else "")
    db.session.add(
        TeacherActivity(
            teacher_id=teacher.id,
            action=action,
            details=details,
            ip_address=ip_address,
        )
    )
    from .teacher_audit import teacher_audit_event

    normalized_action = str(action or "Activity")
    action_key = normalized_action.casefold()
    audit_action = normalized_action
    if action_key == "login":
        event_type = "login"
    elif action_key == "logout":
        event_type = "logout"
    elif action_key in {"analysis", "page view"}:
        event_type = "page_view"
        viewed_page = str(details or "").strip()
        audit_action = viewed_page if viewed_page.casefold().startswith("viewed ") else "Page viewed"
    elif action_key in {"download", "report generated"}:
        event_type = "export"
    elif action_key == "settings":
        event_type = "settings_change"
    elif action_key in {"password changed by teacher", "password reset requested"}:
        event_type = "password_security"
    else:
        event_type = "action"
    teacher_audit_event(
        teacher=teacher,
        event_type=event_type,
        action=audit_action,
        details=details,
        status="completed",
    )


def parse_code_format(format_string):
    match = re.search(r"\{seq:(\d+)d\}", format_string or "")
    if not match:
        return format_string or "TC-{seq:04d}", 4
    width = int(match.group(1))
    prefix = format_string[: match.start()]
    suffix = format_string[match.end() :]
    return prefix, width, suffix


def generate_teacher_code(manual_code=None):
    settings = get_teacher_settings()
    if manual_code:
        code = manual_code.strip()
        if Teacher.query.filter_by(teacher_code=code).first():
            raise ValueError(f"Teacher code already exists: {code}")
        return code
    if settings.get("teacher_code_auto_generate") != "on":
        raise ValueError("Teacher code is required when auto-generation is disabled.")
    format_string = settings.get("teacher_code_format") or "TC-{seq:04d}"
    match = re.search(r"\{seq:(\d+)d\}", format_string)
    if not match:
        raise ValueError("Teacher code format must include {seq:04d} style placeholder.")
    width = int(match.group(1))
    prefix = format_string[: match.start()]
    suffix = format_string[match.end() :]
    sequence = TeacherCodeSequence.query.filter_by(prefix=prefix).first()
    if not sequence:
        sequence = TeacherCodeSequence(prefix=prefix, last_number=0)
        db.session.add(sequence)
        db.session.flush()
    sequence.last_number += 1
    for _ in range(100):
        code = f"{prefix}{sequence.last_number:0{width}d}{suffix}"
        if not Teacher.query.filter_by(teacher_code=code).first():
            return code
        sequence.last_number += 1
    raise ValueError("Unable to generate a unique teacher code.")


def default_teacher_username(teacher):
    settings = get_teacher_settings()
    pattern = str(settings.get("teacher_default_username_format") or "{teacher_id}")
    teacher_id = str(getattr(teacher, "teacher_id", None) or "")
    teacher_code = str(getattr(teacher, "teacher_code", None) or "")
    email_username = (getattr(teacher, "email", None) or "").split("@")[0]
    return (
        pattern.replace("{teacher_id}", teacher_id)
        .replace("{teacher_code}", teacher_code)
        .replace("{email}", email_username)
        .strip()
        .lower()
    )


def validate_teacher_password(password):
    if len(password or "") < 4:
        return "Password must be at least 4 characters."
    return None


def create_or_update_teacher_user(teacher, username, password, account_active, force_change):
    if not username and not teacher.user_id:
        return None
    user = db.session.get(User, teacher.user_id) if teacher.user_id else User()
    if username:
        existing = User.query.filter(User.username == username, User.id != user.id).first()
        if existing:
            raise ValueError(f"Username already exists: {username}")
        user.username = username.strip()
    user.full_name = teacher.full_name
    user.role = "staff"
    user.is_active = account_active
    if password:
        error = validate_teacher_password(password)
        if error:
            raise ValueError(error)
        user.set_password(password)
    elif not user.id:
        raise ValueError("Password is required for new teacher accounts.")
    db.session.add(user)
    db.session.flush()
    teacher.user_id = user.id
    teacher.force_password_change = force_change
    return user


def teacher_list_query(filters):
    query = Teacher.query
    if filters.get("q"):
        q = f"%{filters['q']}%"
        query = query.filter(
            db.or_(
                Teacher.teacher_id.like(q),
                Teacher.teacher_code.like(q),
                Teacher.full_name.like(q),
                Teacher.phone.like(q),
                Teacher.email.like(q),
                Teacher.department.like(q),
            )
        )
    if filters.get("department"):
        query = query.filter(Teacher.department == filters["department"])
    if filters.get("school_level") in SCHOOL_LEVELS:
        query = query.filter(Teacher.school_level == filters["school_level"])
    if filters.get("academic_level_id") and str(filters["academic_level_id"]).isdigit():
        level_id = int(filters["academic_level_id"])
        query = query.filter(
            db.or_(
                Teacher.academic_levels.any(AcademicLevel.id == level_id),
                Teacher.classes.any(AcademicClass.academic_level_id == level_id),
            )
        )
    if filters.get("employment_status") in ("Active", "Inactive"):
        query = query.filter(Teacher.employment_status == filters["employment_status"])
    if filters.get("subject_id") and str(filters["subject_id"]).isdigit():
        query = query.filter(Teacher.subjects.any(Subject.id == int(filters["subject_id"])))
    if filters.get("class_id") and str(filters["class_id"]).isdigit():
        query = query.filter(Teacher.classes.any(AcademicClass.id == int(filters["class_id"])))
    if filters.get("account_status") == "linked":
        query = query.filter(Teacher.user_id.isnot(None))
    elif filters.get("account_status") == "enabled":
        query = query.filter(
            Teacher.is_active.is_(True),
            Teacher.employment_status == "Active",
            Teacher.user.has(User.is_active.is_(True)),
        )
    elif filters.get("account_status") == "disabled":
        query = query.filter(
            Teacher.user_id.isnot(None),
            db.or_(
                Teacher.is_active.is_(False),
                Teacher.employment_status != "Active",
                Teacher.user.has(User.is_active.is_(False)),
            ),
        )
    elif filters.get("account_status") == "missing":
        query = query.filter(Teacher.user_id.is_(None))
    return query.order_by(Teacher.full_name.asc())


def teacher_performance_data(teacher=None):
    teachers = [teacher] if teacher else Teacher.query.filter_by(employment_status="Active").order_by(Teacher.full_name).all()
    payloads = []
    for item in teachers:
        class_ids = [school_class.id for school_class in item.classes]
        subject_ids = [subject.id for subject in item.subjects]
        students = (
            exclude_ssn_mapped_students(
                Student.query.filter(Student.class_id.in_(class_ids))
            ).all()
            if class_ids else []
        )
        student_ids = [student.id for student in students]
        results = (
            Result.query.filter(Result.student_id.in_(student_ids), Result.subject_id.in_(subject_ids))
            .all()
            if student_ids and subject_ids
            else []
        )
        student_averages = {}
        for result in results:
            percentage = round(float(Decimal(result.score) / Decimal(result.subject.max_score) * 100), 2) if result.subject.max_score else 0
            student_averages.setdefault(result.student_id, []).append(percentage)
        pass_count = 0
        fail_count = 0
        for averages in student_averages.values():
            overall = sum(averages) / len(averages) if averages else Decimal("0")
            if grade_for(float(overall)).get("is_pass"):
                pass_count += 1
            else:
                fail_count += 1
        subject_totals = defaultdict(list)
        class_totals = defaultdict(list)
        for result in results:
            percentage = round(float(Decimal(result.score) / Decimal(result.subject.max_score) * 100), 2) if result.subject.max_score else 0.0
            subject_totals[result.subject.name].append(percentage)
            class_totals[result.student.school_class.name].append(percentage)
        subject_averages = {name: round(sum(values) / len(values), 2) for name, values in subject_totals.items() if values}
        class_averages = {name: round(sum(values) / len(values), 2) for name, values in class_totals.items() if values}
        best_class = max(class_averages, key=class_averages.get) if class_averages else None
        lowest_class = min(class_averages, key=class_averages.get) if class_averages else None
        total_students = len(student_averages)
        payloads.append(
            {
                "teacher": item,
                "assigned_subjects": [subject.name for subject in item.subjects],
                "assigned_classes": [school_class.name for school_class in item.classes],
                "pass_rate": round(pass_count / total_students * 100, 2) if total_students else 0,
                "fail_rate": round(fail_count / total_students * 100, 2) if total_students else 0,
                "subject_average": round(sum(subject_averages.values()) / len(subject_averages), 2) if subject_averages else 0,
                "subject_averages": subject_averages,
                "best_class": best_class,
                "lowest_class": lowest_class,
                "class_averages": class_averages,
                "student_count": total_students,
            }
        )
    return payloads


def teacher_activity_summary(teacher):
    activities = teacher.activities[:20]
    latest_by_action = {}
    for activity in teacher.activities:
        latest_by_action.setdefault(activity.action, activity)
    return {
        "teacher": teacher,
        "last_login": teacher.last_login_at,
        "last_logout": teacher.last_logout_at,
        "recent_actions": activities,
        "last_analysis": latest_by_action.get("Analysis"),
        "last_report": latest_by_action.get("Report Generated"),
        "last_download": latest_by_action.get("Download"),
    }


def parse_teacher_form_dates(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date() if value else None
    except ValueError:
        return None


def audit_teacher_action(action, details):
    from .audit import audit

    username = current_user.username if current_user.is_authenticated else "system"
    audit(action, details)
    return username


def authenticate_teacher_login(username, password):
    user = User.query.filter_by(username=username.strip(), is_active=True).first()
    if not user or not user.check_password(password):
        return None, None, "Invalid username or password."
    teacher = getattr(user, "teacher_profile", None)
    if not teacher or teacher.user_id != user.id:
        return None, None, "This account is not authorized for the Teacher Portal."
    if not teacher.is_active or teacher.employment_status != "Active":
        return None, None, "Your account is inactive. Please contact the school administrator."
    return user, teacher, None


def record_teacher_login(teacher):
    teacher.last_login_at = datetime.utcnow()
    log_teacher_activity(teacher, "Login", "Teacher signed in to the portal")


def record_teacher_logout(teacher):
    teacher.last_logout_at = datetime.utcnow()
    log_teacher_activity(teacher, "Logout", "Teacher signed out of the portal")


def request_teacher_password_reset(username, teacher_id):
    username = (username or "").strip()
    teacher_id = (teacher_id or "").strip()
    if not username or not teacher_id:
        return None
    user = User.query.filter_by(username=username).first()
    teacher = getattr(user, "teacher_profile", None) if user else None
    if (
        teacher
        and teacher.user_id == user.id
        and teacher.teacher_id.casefold() == teacher_id.casefold()
    ):
        log_teacher_activity(
            teacher,
            "Password Reset Requested",
            "Macallinku wuxuu codsaday in maamulka dib uga dejiyo furaha gelitaanka.",
        )
        return teacher
    return None
