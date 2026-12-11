"""Platform-owner console routes, isolated from school administration."""

from datetime import datetime

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from . import db
from .audit import audit
from .models import AuditLog, School, SchoolMembership, User


owner_bp = Blueprint("owner", __name__)


def _safe_next(value):
    value = str(value or "").strip()
    return value if value.startswith("/") and not value.startswith("//") else url_for("owner.dashboard")


def _is_teacher_account(user):
    teacher = getattr(user, "teacher_profile", None)
    return bool(teacher and teacher.user_id == user.id and teacher.is_active and teacher.employment_status == "Active")


@owner_bp.before_request
def require_platform_owner():
    if request.endpoint in {"owner.login", "owner.session_expired"}:
        return None
    if not current_user.is_authenticated:
        return redirect(url_for("owner.login", next=request.full_path))
    if current_user.role != "super_admin":
        abort(403, description="Boggan waxaa geli kara oo keliya mulkiilaha platform-ka.")
    return None


@owner_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        if current_user.role == "super_admin":
            return redirect(_safe_next(request.args.get("next") or request.form.get("next")))
        logout_user()
        session.clear()

    next_url = _safe_next(request.args.get("next") or request.form.get("next"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = User.query.filter_by(username=username, is_active=True).first()
        if not user or not user.check_password(password):
            audit("Failed Owner Login", f"Failed owner-console login for username {username}")
            db.session.commit()
            flash("Magaca isticmaalaha ama erayga sirta ahi waa khalad.", "danger")
        elif _is_teacher_account(user) or user.role != "super_admin":
            audit("Denied Owner Login", f"Non-owner account {username} attempted owner-console login")
            db.session.commit()
            flash("Boggan waxaa geli kara oo keliya milkiilaha platform-ka.", "danger")
        else:
            login_user(user, remember=False)
            session["owner_last_activity"] = datetime.utcnow().isoformat()
            session["owner_session_timeout_minutes"] = 15
            session.pop("admin_last_activity", None)
            session.pop("admin_session_timeout_minutes", None)
            audit("Owner Login", f"Platform owner {username} entered the owner console")
            db.session.commit()
            return redirect(next_url)
    return render_template("owner/login.html", next_url=next_url)


@owner_bp.route("/session-expired")
def session_expired():
    if current_user.is_authenticated:
        logout_user()
    session.clear()
    flash("Fadhiga mulkiilaha wuu dhacay. Fadlan mar kale gal.", "warning")
    return redirect(url_for("owner.login"))


@owner_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    if current_user.role == "super_admin":
        audit("Owner Logout", f"Platform owner {current_user.username} left the owner console")
        db.session.commit()
    logout_user()
    session.clear()
    return redirect(url_for("owner.login"))


@owner_bp.route("/")
@login_required
def dashboard():
    if current_user.role != "super_admin":
        abort(403)
    schools = School.query.order_by(School.name.asc()).all()
    return render_template(
        "owner/dashboard.html",
        schools=schools,
        active_schools=sum(1 for school in schools if school.is_active),
        members=SchoolMembership.query.count(),
        users=User.query.filter_by(is_active=True).count(),
        audit_count=AuditLog.query.count(),
    )


@owner_bp.route("/schools", methods=["GET", "POST"])
def schools():
    """Use the existing school-management workflow inside Owner Console."""
    from .routes_admin import schools as admin_schools

    return admin_schools()


@owner_bp.route("/schools/<int:school_id>/settings", methods=["GET", "POST"])
def school_settings(school_id):
    from .routes_admin import school_settings as admin_school_settings

    return admin_school_settings(school_id)


@owner_bp.route("/schools/members", methods=["POST"])
@owner_bp.route("/schools/<int:school_id>/members", methods=["POST"])
def add_school_member(school_id=None):
    from .routes_admin import add_school_member as admin_add_school_member

    return admin_add_school_member(school_id)
