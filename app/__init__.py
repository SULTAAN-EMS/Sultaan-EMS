import json
import secrets
from datetime import datetime, timedelta, timezone
from time import perf_counter
from zoneinfo import ZoneInfo

from flask import Flask, Request, current_app, flash, g, jsonify, redirect, request, session, url_for
from flask_login import LoginManager, current_user, logout_user
from flask_sqlalchemy import SQLAlchemy
from flask_wtf import CSRFProtect
from flask_wtf.csrf import CSRFError
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.routing import BuildError

from config import Config
from .portal_sessions import PortalScopedSessionInterface

db = SQLAlchemy()
csrf = CSRFProtect()
login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message_category = "warning"


class BooksUploadRequest(Request):
    @property
    def max_content_length(self):
        if self.endpoint in {"exam_registry_teacher.index", "exam_registry_teacher.resubmit"}:
            return int(current_app.config.get("EXAM_UPLOAD_REQUEST_BYTES", 60 * 1024 * 1024))
        if self.endpoint in {"books.admin_create", "books.admin_update"}:
            if current_app.config.get("BOOKS_STORAGE_BACKEND", "local") == "r2":
                cover_limit = int(current_app.config.get("BOOKS_MAX_COVER_BYTES", 5 * 1024 * 1024))
                return cover_limit + 2 * 1024 * 1024
            pdf_limit = int(current_app.config.get("BOOKS_MAX_UPLOAD_BYTES", 1024 * 1024 * 1024))
            cover_limit = int(current_app.config.get("BOOKS_MAX_COVER_BYTES", 5 * 1024 * 1024))
            return pdf_limit + cover_limit + 2 * 1024 * 1024
        return super().max_content_length


def create_app(config_class=Config):
    app = Flask(__name__)
    app.request_class = BooksUploadRequest
    app.config.from_object(config_class)
    books_backend = str(app.config.get("BOOKS_STORAGE_BACKEND", "local")).strip().lower()
    if books_backend not in {"local", "r2"}:
        raise RuntimeError("BOOKS_STORAGE_BACKEND must be either 'local' or 'r2'")
    if books_backend == "r2" and not all(app.config.get(key) for key in (
        "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME"
    )):
        raise RuntimeError("R2 storage is enabled but its credentials or bucket configuration are incomplete")
    app.config["BOOKS_STORAGE_BACKEND"] = books_backend

    # Local development should reflect template and static-file edits on the
    # next browser refresh instead of serving an old browser-cached asset.
    # Deployed processes keep their provider-controlled caching behavior.
    if app.config.get("AUTO_INIT_DB", True):
        app.config["TEMPLATES_AUTO_RELOAD"] = True
        app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
    else:
        # WhiteNoise is the normal production static-file server, but Flask's
        # fallback should keep the same browser cache behavior if WhiteNoise
        # is unavailable during a recovery or provider transition.
        app.config["SEND_FILE_MAX_AGE_DEFAULT"] = (
            app.config.get("SEND_FILE_MAX_AGE_DEFAULT") or 86400
        )

    db.init_app(app)
    csrf.init_app(app)
    login_manager.init_app(app)
    app.session_interface = PortalScopedSessionInterface()

    @login_manager.unauthorized_handler
    def route_unauthorized_users():
        is_teacher_route = (
            request.blueprint == "teacher_portal"
            or request.path == "/teacher"
            or request.path.startswith("/teacher/")
        )
        endpoint = "teacher_portal.login" if is_teacher_route else "auth.login"
        if login_manager.login_message:
            flash(login_manager.login_message, login_manager.login_message_category)
        return redirect(url_for(endpoint, next=request.url))

    @app.teardown_appcontext
    def cleanup_database_session(exception=None):
        try:
            if exception is not None:
                db.session.rollback()
        except Exception:
            pass
        finally:
            db.session.remove()

    from .models import User, Setting
    # Register the isolated SSN joint-exam models before local db.create_all().
    # They intentionally live outside the school's existing result workflow.
    from .ssn_exam_models import SsnCandidateCoreMap, SsnCoreIntegration, SsnOrganization
    from .permissions import can
    from .services import format_academic_number, get_settings, seed_grade_scales, seed_missing_settings
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

    @app.template_filter("academic_number")
    def academic_number_filter(value, settings=None):
        return format_academic_number(value, settings=settings)

    @app.template_filter("ssn_somalia_datetime")
    def ssn_somalia_datetime_filter(value):
        """Render SSN timestamps in Somalia local time without a fake zone label."""
        if not value:
            return "-"
        if not isinstance(value, datetime):
            return str(value)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        local_value = value.astimezone(ZoneInfo("Africa/Mogadishu"))
        somali_weekdays = {
            "Monday": "Isniin",
            "Tuesday": "Talaado",
            "Wednesday": "Arbaco",
            "Thursday": "Khamiis",
            "Friday": "Jimco",
            "Saturday": "Sabti",
            "Sunday": "Axad",
        }
        somali_months = {
            "January": "Janaayo",
            "February": "Febraayo",
            "March": "Maarso",
            "April": "Abriil",
            "May": "May",
            "June": "Juun",
            "July": "Luulyo",
            "August": "Agoosto",
            "September": "Sebtembar",
            "October": "Oktoobar",
            "November": "Nofeembar",
            "December": "Diseembar",
        }
        weekday = somali_weekdays[local_value.strftime("%A")]
        month = somali_months[local_value.strftime("%B")]
        date_label = f"{weekday}, {month} {local_value.day:02d}, {local_value.year}"
        time_label = local_value.strftime("%I:%M %p").lstrip("0")
        return f"{date_label} · {time_label}"

    @app.template_filter("arabic_tatweel")
    def arabic_tatweel_filter(value):
        """Add one display-only Kashida to each Arabic word when it can stretch."""
        if value in (None, ""):
            return ""
        text = str(value).strip()
        if not text:
            return ""

        right_joining_only = set("اأإآؤدذرزووةى")

        def is_arabic(character):
            return "\u0600" <= character <= "\u06ff"

        def stretch_word(word):
            characters = list(word)
            candidates = [
                index
                for index in range(len(characters) - 1)
                if is_arabic(characters[index])
                and is_arabic(characters[index + 1])
                and characters[index] not in right_joining_only
            ]
            if not candidates:
                return word
            index = candidates[len(candidates) // 2]
            return "".join(characters[: index + 1]) + "ـ" + "".join(characters[index + 1 :])

        return " ".join(stretch_word(word) for word in text.split())

    @app.template_filter("behavior_points")
    def behavior_points_filter(value):
        """Render Behavior points without hiding thousandth-level attendance values."""
        if value in (None, ""):
            return "-"
        if isinstance(value, str) and (" / " in value or value == "INCOMPLETE"):
            return value
        try:
            number = Decimal(str(value)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        except (InvalidOperation, TypeError, ValueError):
            return "-"
        rendered = f"{number:.3f}".rstrip("0").rstrip(".")
        return rendered or "0"

    @app.template_filter("behavior_levels")
    def behavior_levels_filter(configuration):
        """Render every Academic Year Level served by a Behavior configuration."""
        if not configuration:
            return "-"
        memberships = getattr(configuration, "academic_year_levels", None) or []
        names = []
        for membership in memberships:
            level = getattr(membership, "academic_year_level", None)
            name = getattr(level, "name", None)
            if name and name not in names:
                names.append(name)
        # Legacy configurations created before the normalized membership table
        # remain readable until their memberships are repaired or migrated.
        if not names:
            level = getattr(configuration, "academic_year_level", None)
            name = getattr(level, "name", None)
            if name:
                names.append(name)
        return ", ".join(names) or "-"

    @app.template_filter("fromjson")
    def fromjson_filter(value):
        try:
            parsed = json.loads(value or "[]")
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id))

    @app.errorhandler(Exception)
    def handle_unhandled_exception(error):
        from werkzeug.exceptions import HTTPException

        if isinstance(error, HTTPException):
            return error

        reference_id = secrets.token_hex(4).upper()
        app.logger.error(
            "UNHANDLED SERVER EXCEPTION ref=%s [%s %s]",
            reference_id,
            request.method,
            request.path,
            exc_info=True,
        )
        if isinstance(error, BuildError):
            title = "Bogga lama diyaarin"
            if error.endpoint == "behavior.bulk_events":
                message = (
                    "Bogga diiwaangelinta bulk-ga ayaa la codsaday, laakiin server-ka local-ka "
                    "ee hadda socda ma hayo qaybtaas. Dib u bilow server-ka mashruuca, dabadeed "
                    "bogga dib u fur."
                )
            else:
                message = (
                    "Bogga ama ficilka la codsaday kuma jiro server-ka hadda socda. "
                    "Dib u bilow server-ka local-ka ama cusboonaysii koodhka, dabadeed mar kale isku day."
                )
        elif isinstance(error, SQLAlchemyError):
            title = "Xogta lama soo qaadi karin"
            message = (
                "Adeegga xogta ayaa diiday codsiga. Hubi in kaydka xogtu shaqaynayo; "
                "haddii fariintani soo noqoto, maamulka ha baadho lambarka tixraaca."
            )
        else:
            title = "Codsiga lama dhammaystirin"
            message = (
                "Cilad farsamo ayaa dhacday intii codsiga la fulinayey. Isku day mar kale; "
                "haddii ay soo noqoto, maamulka sii lambarka tixraaca si uu log-ga uga hubiyo sababta."
            )
        if request.headers.get("X-Requested-With") == "XMLHttpRequest" or \
           "application/json" in request.headers.get("Accept", "") or \
           request.is_json:
            response = jsonify({
                "success": False,
                "error": title,
                "message": message,
                "reference": reference_id,
            })
        else:
            error_html = current_app.jinja_env.get_template("errors/500.html").render(
                error_title=title,
                error_message=message,
                error_reference=reference_id,
                request_path=request.path,
            )
            response = current_app.response_class(error_html, mimetype="text/html")
        response.status_code = 500
        response.headers["X-Error-Reference"] = reference_id
        return response

    @app.before_request
    def start_request_timing():
        """Track dynamic request duration without timing static-file delivery."""
        if not request.path.startswith("/static/"):
            g._request_started_at = perf_counter()

    @app.after_request
    def secure_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        started_at = getattr(g, "_request_started_at", None)
        if started_at is not None:
            elapsed_ms = (perf_counter() - started_at) * 1000
            response.headers["Server-Timing"] = f"app;dur={elapsed_ms:.1f}"
            slow_request_ms = int(current_app.config.get("SLOW_REQUEST_LOG_MS", 1200))
            if elapsed_ms >= slow_request_ms:
                current_app.logger.warning(
                    "SLOW REQUEST method=%s endpoint=%s path=%s duration_ms=%.1f status=%s",
                    request.method,
                    request.endpoint or "unknown",
                    request.path,
                    elapsed_ms,
                    response.status_code,
                )
        return response

    @app.before_request
    def enforce_admin_session_timeout():
        """Enforce separate idle timeouts for administrator and teacher sessions."""
        if request.endpoint in {
            "static",
            "auth.login",
            "auth.logout",
            "auth.session_expired",
            "teacher_portal.login",
            "teacher_portal.logout",
            "teacher_portal.session_expired",
        } or not current_user.is_authenticated:
            return None
        is_teacher = getattr(current_user, "teacher_profile", None) is not None
        if is_teacher:
            # Teacher portal sessions must not inherit stale administrator activity timestamps.
            session.pop("admin_last_activity", None)
            session.pop("admin_session_timeout_minutes", None)
            timeout_minutes = 30
            activity_key = "teacher_last_activity"
            login_endpoint = "teacher_portal.login"
            expired_message = "Fadhiga macallinka wuu dhacay. Fadlan mar kale gal."
        else:
            # Reuse the request-local settings snapshot instead of issuing a
            # second settings query on every authenticated admin request.
            timeout_value = get_settings().get("admin_session_timeout_minutes", "15")
            try:
                timeout_minutes = max(5, min(1440, int(timeout_value)))
            except (TypeError, ValueError):
                timeout_minutes = 15
            activity_key = "admin_last_activity"
            login_endpoint = "auth.login"
            expired_message = "Your security session expired. Please sign in again."
        now = datetime.utcnow()
        previous = session.get(activity_key)
        try:
            last_activity = datetime.fromisoformat(previous) if previous else now
        except (TypeError, ValueError):
            last_activity = now
        if now - last_activity > timedelta(minutes=timeout_minutes):
            username = current_user.username
            logout_user()
            session.clear()
            flash(expired_message, "warning")
            account_type = "teacher" if is_teacher else "admin"
            app.logger.info("%s session expired for %s", account_type, username)
            return redirect(url_for(login_endpoint, next=request.url))
        session[activity_key] = now.isoformat()
        return None

    @app.errorhandler(CSRFError)
    def handle_csrf_error(error):
        """Turn stale-tab/session CSRF failures into a recoverable login flow."""
        path = request.path or "/"
        login_endpoints = {
            "/admin": "auth.login",
            "/teacher": "teacher_portal.login",
            "/exam-review": "exam_review_portal.review_portal_login",
            "/exam-print": "exam_print_portal.print_portal_login",
            "/ssn": "ssn_submission.submission_login",
            "/invigilator": "invigilator.login",
        }
        login_endpoint = next(
            (
                endpoint
                for prefix, endpoint in login_endpoints.items()
                if path == prefix or path.startswith(f"{prefix}/")
            ),
            None,
        )
        is_login_request = request.endpoint in {
            "auth.login",
            "teacher_portal.login",
            "exam_review_portal.review_portal_login",
            "exam_print_portal.print_portal_login",
            "ssn_submission.submission_login",
            "invigilator.login",
        }
        next_url = request.full_path.rstrip("?")

        # Clear only the currently selected portal's session cookie. The
        # other portal tabs keep their own login and CSRF state intact.
        if current_user.is_authenticated:
            logout_user()
        session.clear()

        if request.headers.get("X-Requested-With") == "XMLHttpRequest" or \
           "application/json" in request.headers.get("Accept", "") or request.is_json:
            target = (
                url_for(login_endpoint, next=next_url)
                if login_endpoint and not is_login_request
                else url_for(login_endpoint)
                if login_endpoint
                else request.path
            )
            return jsonify({
                "success": False,
                "error": "csrf_session_expired",
                "message": "Fadhiga bogga wuu dhacay. Dib u gal si aad u sii waddo.",
                "login_url": target,
            }), 419

        if login_endpoint:
            flash("Fadhiga bogga wuu dhacay. Fadlan mar kale gal.", "warning")
            if not is_login_request:
                return redirect(url_for(login_endpoint, next=next_url))
            return redirect(url_for(login_endpoint))

        flash("Fadhiga bogga wuu dhacay. Bogga dib ayaa loo furayaa.", "warning")
        return redirect(request.full_path.rstrip("?"))

    if app.config.get("AUTO_INIT_DB", True):
        with app.app_context():
            try:
                from .schema_compat import ensure_schema_compatibility
                ensure_schema_compatibility()
            except Exception as ex:
                app.logger.error("Automatic schema compatibility sync failed on startup: %s", str(ex), exc_info=True)
    else:
        app.logger.info("Automatic database schema sync is disabled for this deployed process; use the explicit migration process.")

    @app.context_processor
    def inject_ui_settings():
        from .i18n import active_translations, current_language, translate
        from .services import get_settings
        from .workspace_context import available_workspaces, current_workspace, current_workspace_meta

        settings = get_settings()
        lang = current_language(settings.get("default_language", "en"))

        def asset_url(path):
            if not path:
                return ""
            value = str(path).strip().replace("\\", "/")
            if value.startswith(("http://", "https://", "data:")):
                return value
            if value.startswith("//"):
                return f"https:{value}"
            if value.startswith("/static/"):
                return value
            if value.startswith("/uploads/"):
                return url_for("static", filename=value.lstrip("/"))
            if value.startswith("/"):
                return value
            if value.startswith("static/"):
                value = value[len("static/"):]
            return url_for("static", filename=value)

        return {
            "ui_settings": settings,
            "settings": settings,
            "_": translate,
            "active_translations": active_translations(),
            "current_language": lang,
            "text_direction": "rtl" if lang == "ar" else "ltr",
            "can": can,
            "asset_url": asset_url,
            "active_workspace": current_workspace(),
            "active_workspace_meta": current_workspace_meta(),
            "available_workspaces": available_workspaces(),
        }

    from .routes_admin import admin_bp
    from .routes_advanced_results import advanced_results_bp
    from .routes_attendance import attendance_bp
    from .routes_auth import auth_bp
    from .routes_behavior import behavior_bp
    from .routes_id_cards import id_cards_bp
    from .routes_staff_id_cards import staff_id_cards_bp
    from .routes_student_audit import student_audit_bp
    from .routes_ssn_exam import ssn_exam_bp, ssn_submission_bp
    from .routes_public import public_bp
    from .routes_teacher_portal import teacher_portal_bp
    from .routes_exam_registry import (
        exam_registry_teacher_bp,
        exam_registry_admin_bp,
        exam_review_portal_bp,
        exam_print_portal_bp,
    )
    from .routes_teachers import teachers_bp
    from .routes_academic_structure import academic_bp
    from .routes_invigilator import invigilator_bp
    from .routes_seat_arrangement import seat_arrangement_bp
    from .routes_seat_mixer import seat_mixer_bp
    from .routes_books import books_bp
    from .central_notifications import central_notifications_bp

    app.register_blueprint(public_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp, url_prefix="/admin")
    app.register_blueprint(attendance_bp, url_prefix="/admin/attendance")
    app.register_blueprint(behavior_bp, url_prefix="/admin/behavior")
    app.register_blueprint(id_cards_bp, url_prefix="/admin/id-cards")
    app.register_blueprint(staff_id_cards_bp, url_prefix="/admin/id-cards/staff")
    app.register_blueprint(student_audit_bp, url_prefix="/admin/students/audit")
    app.register_blueprint(ssn_exam_bp, url_prefix="/admin/ssn-exams")
    app.register_blueprint(ssn_submission_bp, url_prefix="/ssn")
    app.register_blueprint(advanced_results_bp, url_prefix="/admin/advanced-results")
    app.register_blueprint(teachers_bp, url_prefix="/admin/teachers")
    app.register_blueprint(teacher_portal_bp, url_prefix="/teacher")
    app.register_blueprint(exam_registry_teacher_bp, url_prefix="/teacher/exam-registry")
    app.register_blueprint(exam_registry_admin_bp, url_prefix="/admin/exam-registry")
    app.register_blueprint(exam_review_portal_bp, url_prefix="/exam-review")
    app.register_blueprint(exam_print_portal_bp, url_prefix="/exam-print")
    app.register_blueprint(academic_bp, url_prefix="/admin/academic-structure")
    app.register_blueprint(invigilator_bp, url_prefix="/invigilator")
    app.register_blueprint(seat_arrangement_bp, url_prefix="/admin/seat-arrangement")
    app.register_blueprint(seat_mixer_bp, url_prefix="/admin/seat-mixer")
    app.register_blueprint(books_bp)
    app.register_blueprint(central_notifications_bp)

    try:
        import os
        from whitenoise import WhiteNoise
        static_dir = os.path.join(app.root_path, "static")
        if os.path.isdir(static_dir):
            is_local_development = bool(app.config.get("AUTO_INIT_DB", True))
            app.wsgi_app = WhiteNoise(
                app.wsgi_app,
                root=static_dir,
                prefix="static/",
                # Local pages must reflect edits immediately.  Production
                # browsers can safely reuse static assets for repeat visits.
                autorefresh=is_local_development,
                max_age=0 if is_local_development else 86400,
            )
    except Exception as ex:
        app.logger.warning("WhiteNoise initialization skipped: %s", ex)

    register_cli(app)

    # Production startup must not depend on an implicit schema create/seed
    # transaction. Run the explicit migration/init process separately.
    if not app.config.get("AUTO_INIT_DB", True):
        app.logger.info("Automatic database bootstrap is disabled for production startup.")
        # The student portal access-code tables are small feature tables. Keep
        # them available even when a hosting provider starts Gunicorn directly
        # and bypasses the migration command in Procfile.
        try:
            from .models import StudentPortalAccessCode, StudentPortalAccessPolicy

            with app.app_context():
                StudentPortalAccessCode.__table__.create(bind=db.engine, checkfirst=True)
                StudentPortalAccessPolicy.__table__.create(bind=db.engine, checkfirst=True)
        except Exception:
            app.logger.exception("Student portal access-code schema check failed during production startup.")
        try:
            # The admin-to-student portal handoff is a small feature table and
            # must also be present when production skips the full bootstrap.
            from .models import StudentPortalStaffAccess

            with app.app_context():
                StudentPortalStaffAccess.__table__.create(bind=db.engine, checkfirst=True)
        except Exception:
            app.logger.exception("Student portal staff-access schema check failed during production startup.")
        try:
            # Dedicated student credentials are independent from admin and
            # public access-code sessions, so make the small feature table
            # available even when production starts without the migration CLI.
            from .models import StudentPortalAccount

            with app.app_context():
                StudentPortalAccount.__table__.create(bind=db.engine, checkfirst=True)
        except Exception:
            app.logger.exception("Student portal account schema check failed during production startup.")
        try:
            from .schema_compat import ensure_grade_scale_comment_color

            with app.app_context():
                ensure_grade_scale_comment_color()
        except Exception:
            app.logger.exception("Grade comment colour schema check failed during production startup.")
        try:
            # Keep the Student Portal audit compatibility check on startup,
            # never on the first admin dashboard request.
            from .student_audit_models import ensure_student_audit_schema

            with app.app_context():
                ensure_student_audit_schema()
        except Exception:
            app.logger.exception("Student audit schema check failed during production startup.")
        try:
            # Scoped result visibility rules must exist before the first
            # public portal request reaches the visibility engine.
            from .student_results_visibility import ensure_student_results_visibility_schema

            with app.app_context():
                ensure_student_results_visibility_schema()
        except Exception:
            app.logger.exception("Student results visibility schema check failed during production startup.")
        return app

    # =========================
    # FIX: AUTO CREATE EVERYTHING
    # =========================
    with app.app_context():
        db.create_all()
        from .schema_compat import ensure_schema_compatibility

        ensure_schema_compatibility()

        # seed missing settings only; never overwrite production values
        if seed_missing_settings:
            seed_missing_settings()
            seed_grade_scales()
            from .teacher_services import seed_teacher_settings

            seed_teacher_settings()
            db.session.commit()

        # 🔥 AUTO ADMIN FIX (IMPORTANT)
        from .models import User

        admin = User.query.filter_by(username="admin").first()
        if not admin:
            admin = User(
                username="admin",
                full_name="System Administrator",
                role="super_admin",
                is_active=True
            )
            admin.set_password("Admin@12345")
            db.session.add(admin)
            db.session.commit()

        # 🔥 AUTO INCIDENT DATA SEEDING
        from .models import IncidentCategory, SeverityLevel, IncidentAction

        if not SeverityLevel.query.first():
            severities = [
                {"name": "Minor", "color": "#22c55e", "description": "Minor incident with minimal impact", "sort_order": 1},
                {"name": "Moderate", "color": "#eab308", "description": "Moderate incident requiring attention", "sort_order": 2},
                {"name": "Serious", "color": "#f97316", "description": "Serious incident with significant impact", "sort_order": 3},
                {"name": "Critical", "color": "#ef4444", "description": "Critical incident requiring immediate action", "sort_order": 4},
            ]
            for s in severities:
                db.session.add(SeverityLevel(**s))

        if not IncidentCategory.query.first():
            categories = [
                {"name": "Talking During Exam", "description": "Student was talking during examination", "sort_order": 1},
                {"name": "Cheating Attempt", "description": "Attempted to cheat during exam", "sort_order": 2},
                {"name": "Using Mobile Phone", "description": "Used mobile phone during examination", "sort_order": 3},
                {"name": "Possession of Unauthorized Materials", "description": "Had unauthorized materials during exam", "sort_order": 4},
                {"name": "Disturbing Other Students", "description": "Disturbed other students during exam", "sort_order": 5},
                {"name": "Disrespecting Invigilator", "description": "Showed disrespect to exam invigilator", "sort_order": 6},
                {"name": "Late Arrival", "description": "Arrived late to examination", "sort_order": 7},
                {"name": "Seat Switching", "description": "Switched seats without permission", "sort_order": 8},
                {"name": "Impersonation", "description": "Attempted to impersonate another student", "sort_order": 9},
                {"name": "Other", "description": "Other type of incident", "sort_order": 10},
            ]
            for c in categories:
                db.session.add(IncidentCategory(**c))

        if not IncidentAction.query.first():
            actions = [
                {"name": "Warning Given", "description": "Verbal or written warning issued", "sort_order": 1},
                {"name": "Seat Changed", "description": "Student moved to different seat", "sort_order": 2},
                {"name": "Answer Sheet Collected", "description": "Answer sheet was collected", "sort_order": 3},
                {"name": "Mobile Phone Confiscated", "description": "Mobile phone was confiscated", "sort_order": 4},
                {"name": "Student Removed From Exam", "description": "Student was removed from examination", "sort_order": 5},
                {"name": "Sent to Administration", "description": "Student sent to administration office", "sort_order": 6},
                {"name": "Exam Cancelled", "description": "Examination was cancelled", "sort_order": 7},
                {"name": "Other", "description": "Other action taken", "sort_order": 8},
            ]
            for a in actions:
                db.session.add(IncidentAction(**a))

        # 🔥 AUTO INCIDENT REPORT SETTINGS SEEDING
        from .models import IncidentReportSettings

        default_settings = [
            # Field visibility settings
            {"setting_key": "show_student_photo", "setting_value": "true", "setting_type": "boolean", "category": "fields", "description": "Show student photo in incident form"},
            {"setting_key": "show_student_info", "setting_value": "true", "setting_type": "boolean", "category": "fields", "description": "Show student information section"},
            {"setting_key": "show_exam_room", "setting_value": "true", "setting_type": "boolean", "category": "fields", "description": "Show exam room field"},
            {"setting_key": "show_exam", "setting_value": "true", "setting_type": "boolean", "category": "fields", "description": "Show exam selection"},
            {"setting_key": "show_subject", "setting_value": "true", "setting_type": "boolean", "category": "fields", "description": "Show subject selection"},
            {"setting_key": "show_teacher_info", "setting_value": "true", "setting_type": "boolean", "category": "fields", "description": "Show teacher information fields"},
            {"setting_key": "show_evidence_upload", "setting_value": "true", "setting_type": "boolean", "category": "fields", "description": "Show evidence upload section"},

            # Field requirement settings
            {"setting_key": "require_exam_room", "setting_value": "false", "setting_type": "boolean", "category": "requirements", "description": "Require exam room field"},
            {"setting_key": "require_exam", "setting_value": "false", "setting_type": "boolean", "category": "requirements", "description": "Require exam selection"},
            {"setting_key": "require_subject", "setting_value": "false", "setting_type": "boolean", "category": "requirements", "description": "Require subject selection"},
            {"setting_key": "require_teacher_name", "setting_value": "false", "setting_type": "boolean", "category": "requirements", "description": "Require teacher name"},
            {"setting_key": "require_teacher_id", "setting_value": "false", "setting_type": "boolean", "category": "requirements", "description": "Require teacher ID"},
            {"setting_key": "require_evidence", "setting_value": "false", "setting_type": "boolean", "category": "requirements", "description": "Require evidence upload"},

            # Custom labels
            {"setting_key": "label_exam_room", "setting_value": "Exam Room", "setting_type": "string", "category": "labels", "description": "Label for exam room field"},
            {"setting_key": "label_teacher_name", "setting_value": "Invigilator Name", "setting_type": "string", "category": "labels", "description": "Label for teacher name field"},
            {"setting_key": "label_teacher_id", "setting_value": "Invigilator ID", "setting_type": "string", "category": "labels", "description": "Label for teacher ID field"},
            {"setting_key": "label_description", "setting_value": "Incident Description", "setting_type": "string", "category": "labels", "description": "Label for description field"},
            {"setting_key": "label_actions_taken", "setting_value": "Actions Taken", "setting_type": "string", "category": "labels", "description": "Label for actions taken field"},

            # Styling settings
            {"setting_key": "template", "setting_value": "premium", "setting_type": "string", "category": "styling", "description": "Form template (classic, premium, modern, government, university)"},
            {"setting_key": "primary_color", "setting_value": "#3b82f6", "setting_type": "string", "category": "styling", "description": "Primary color"},
            {"setting_key": "secondary_color", "setting_value": "#1e40af", "setting_type": "string", "category": "styling", "description": "Secondary color"},
            {"setting_key": "background_color", "setting_value": "#f8fafc", "setting_type": "string", "category": "styling", "description": "Background color"},
            {"setting_key": "card_background", "setting_value": "#ffffff", "setting_type": "string", "category": "styling", "description": "Card background color"},
            {"setting_key": "font_family", "setting_value": "Segoe UI", "setting_type": "string", "category": "styling", "description": "Font family"},
            {"setting_key": "font_size", "setting_value": "16", "setting_type": "integer", "category": "styling", "description": "Base font size in pixels"},

            # Header settings
            {"setting_key": "show_header", "setting_value": "true", "setting_type": "boolean", "category": "header", "description": "Show form header"},
            {"setting_key": "header_title", "setting_value": "Incident Report", "setting_type": "string", "category": "header", "description": "Header title"},
            {"setting_key": "header_subtitle", "setting_value": "Submit examination incident report", "setting_type": "string", "category": "header", "description": "Header subtitle"},

            # Footer settings
            {"setting_key": "show_footer", "setting_value": "true", "setting_type": "boolean", "category": "footer", "description": "Show form footer"},
            {"setting_key": "footer_text", "setting_value": "© 2024 Examination System", "setting_type": "string", "category": "footer", "description": "Footer text"},
            {"setting_key": "footer_copyright_text", "setting_value": "© SULTAAN EMS", "setting_type": "string", "category": "footer", "description": "Copyright prefix"},
            {"setting_key": "footer_org_name", "setting_value": "Sultaan Administration", "setting_type": "string", "category": "footer", "description": "Organization name"},
            {"setting_key": "footer_year", "setting_value": "2026", "setting_type": "string", "category": "footer", "description": "Copyright year"},
            {"setting_key": "footer_bg_start", "setting_value": "#071931", "setting_type": "string", "category": "footer", "description": "Footer background start color"},
            {"setting_key": "footer_bg_end", "setting_value": "#0c3366", "setting_type": "string", "category": "footer", "description": "Footer background end color"},
            {"setting_key": "footer_gold", "setting_value": "#C9A227", "setting_type": "string", "category": "footer", "description": "Footer gold accent color"},
            {"setting_key": "footer_teal", "setting_value": "#1B998B", "setting_type": "string", "category": "footer", "description": "Footer teal accent color"},
            {"setting_key": "footer_logo_path", "setting_value": "", "setting_type": "string", "category": "footer", "description": "Footer logo path"},
            {"setting_key": "footer_shimmer_enabled", "setting_value": "true", "setting_type": "boolean", "category": "footer", "description": "Enable text shimmer animation"},
        ]

        for setting in default_settings:
            if not IncidentReportSettings.query.filter_by(setting_key=setting["setting_key"]).first():
                db.session.add(IncidentReportSettings(
                    setting_key=setting["setting_key"],
                    setting_value=setting["setting_value"],
                    setting_type=setting["setting_type"],
                    category=setting["category"],
                    description=setting["description"]
                ))

        db.session.commit()

    return app


def register_cli(app):
    import click

    from .models import AcademicYear, GradeScale, Setting, User
    from .services import seed_grade_scales, seed_missing_settings

    @app.cli.command("init-db")
    def init_db_command():
        db.create_all()
        from .schema_compat import ensure_schema_compatibility

        ensure_schema_compatibility()

        seed_missing_settings()

        seed_grade_scales()
        from .teacher_services import seed_teacher_settings

        seed_teacher_settings()

        if not AcademicYear.query.first():
            db.session.add(AcademicYear(name="2024-2025", is_current=True))

        if not User.query.filter_by(username="admin").first():
            admin = User(
                username="admin",
                full_name="System Administrator",
                role="super_admin",
                is_active=True
            )
            admin.set_password("Admin@12345")
            db.session.add(admin)

        db.session.commit()
        click.echo("Database initialized. Default login: admin / Admin@12345")
