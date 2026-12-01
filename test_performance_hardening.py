"""Regression coverage for local assets and speed-sensitive runtime helpers."""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import runpy

from sqlalchemy import event

from app import create_app, db
from app.academic_hierarchy import year_levels
from app import pdf_rendering
from app import tenant_context
from app import services
from app.i18n import active_translations
from flask import session
from app.models import (
    AttendanceRecord,
    BehaviorAttendanceRecord,
    BehaviorEvent,
    Result,
    StudentEnrollment,
    TeacherResultAssignment,
)


ROOT = Path(__file__).resolve().parent


class TestPerformanceHardening(unittest.TestCase):
    class TestConfig:
        TESTING = True
        SECRET_KEY = "performance-hardening"
        SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
        SQLALCHEMY_TRACK_MODIFICATIONS = False
        WTF_CSRF_ENABLED = False

    def setUp(self):
        self.app = create_app(self.TestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.session.remove()
        db.drop_all()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def test_core_shared_assets_are_served_locally(self):
        assets = (
            "app/static/vendor/bootstrap/css/bootstrap.min.css",
            "app/static/vendor/bootstrap/js/bootstrap.bundle.min.js",
            "app/static/vendor/fontawesome/css/all.min.css",
            "app/static/vendor/fontawesome/webfonts/fa-solid-900.woff2",
            "app/static/vendor/chartjs/chart.umd.min.js",
            "app/static/vendor/html2pdf/html2pdf.bundle.min.js",
            "app/static/vendor/sweetalert2/sweetalert2.all.min.js",
            "app/static/vendor/html2canvas/html2canvas.min.js",
            "app/static/vendor/jspdf/jspdf.umd.min.js",
            "app/static/vendor/three/three.min.js",
            "app/static/images/taysiir-campus-banner-preview.webp",
        )
        for relative_path in assets:
            self.assertTrue((ROOT / relative_path).is_file(), relative_path)

        checked_templates = (
            "app/templates/base.html",
            "app/templates/teacher/base.html",
            "app/templates/print_report.html",
            "app/templates/admin/login.html",
            "app/templates/teacher/login.html",
            "app/templates/verify.html",
            "app/templates/verify_id.html",
            "app/templates/admin/attendance_print.html",
            "app/templates/admin/id_card_print.html",
            "app/templates/admin/teachers/result_entry_change_request.html",
            "app/templates/admin/teachers/result_entry_print.html",
            "app/templates/admin/result_entry.html",
            "app/templates/admin/grade_management.html",
            "app/templates/admin/student_verification.html",
            "app/templates/admin/student_verification_class_list.html",
            "app/templates/admin/attendance.html",
            "app/templates/admin/analytics_results_report.html",
            "app/templates/admin/books.html",
            "app/templates/admin/books_centers.html",
            "app/templates/admin/exam_timetable.html",
            "app/templates/admin/feedback_complaints.html",
            "app/templates/admin/hall_roster.html",
            "app/templates/admin/invigilator_history.html",
            "app/templates/admin/seat_arrangement_builder.html",
            "app/templates/admin/seat_arrangement_index.html",
            "app/templates/admin/seat_mixer_index.html",
            "app/templates/books/public.html",
            "app/templates/locked_result.html",
            "app/templates/qr_landing.html",
            "app/templates/scan_landing.html",
            "app/templates/scan_student.html",
            "app/templates/invigilator/login.html",
            "app/templates/invigilator/forgot_password.html",
            "app/templates/invigilator/reset_password.html",
            "app/templates/invigilator/change_password.html",
            "app/templates/errors/500.html",
        )
        remote_hosts = ("cdn.jsdelivr.net", "cdnjs.cloudflare.com")
        for relative_path in checked_templates:
            contents = (ROOT / relative_path).read_text(encoding="utf-8")
            self.assertFalse(any(host in contents for host in remote_hosts), relative_path)

        for relative_path in (
            "app/templates/admin/login.html",
            "app/templates/teacher/login.html",
        ):
            contents = (ROOT / relative_path).read_text(encoding="utf-8")
            self.assertIn("taysiir-campus-banner-preview.webp", contents)
            self.assertIn("data-fallback-src", contents)

        app_script = (ROOT / "app/static/js/app.js").read_text(encoding="utf-8")
        self.assertIn(
            "Object.keys(window.APP_TRANSLATIONS).length > 0",
            app_script,
        )

        self.assertNotIn(
            "cdnjs.cloudflare.com",
            (ROOT / "app/static/js/top10-tunnel.js").read_text(encoding="utf-8"),
        )
        widget = (ROOT / "app/static/falcelin-cabasho-widget.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("fonts.googleapis.com", widget)
        self.assertNotIn("cdnjs.cloudflare.com", widget)

    def test_production_static_assets_receive_cache_headers(self):
        class ProductionLikeConfig(self.TestConfig):
            AUTO_INIT_DB = False

        production_app = create_app(ProductionLikeConfig)
        response = production_app.test_client().get(
            "/static/vendor/bootstrap/css/bootstrap.min.css"
        )
        try:
            self.assertEqual(response.status_code, 200)
            self.assertIn("max-age=86400", response.headers.get("Cache-Control", ""))
        finally:
            response.close()

    def test_dynamic_responses_expose_server_timing(self):
        response = self.app.test_client().get("/admin/login")
        try:
            self.assertEqual(response.status_code, 200)
            self.assertRegex(response.headers.get("Server-Timing", ""), r"^app;dur=\d+\.\d$")
        finally:
            response.close()

    def test_gunicorn_config_uses_bounded_threaded_workers(self):
        config = runpy.run_path(str(ROOT / "gunicorn.conf.py"))
        self.assertEqual(config["worker_class"], "gthread")
        self.assertGreaterEqual(config["workers"], 1)
        self.assertGreaterEqual(config["threads"], 1)
        self.assertFalse(config["sendfile"])

    def test_shared_performance_indexes_are_declared(self):
        expected = {
            StudentEnrollment.__table__: "idx_student_enrollment_scope_status",
            Result.__table__: "idx_results_exam_published_student",
            TeacherResultAssignment.__table__: "idx_teacher_result_assignment_active_lookup",
            BehaviorAttendanceRecord.__table__: "idx_behavior_attendance_monthly_scope",
            BehaviorEvent.__table__: "idx_behavior_event_session_scope",
            AttendanceRecord.__table__: "idx_attendance_result_scope",
        }
        for table, index_name in expected.items():
            self.assertIn(index_name, {index.name for index in table.indexes})

    def test_chrome_binary_lookup_is_cached_per_worker(self):
        original_binary = pdf_rendering._CHROME_BINARY
        original_looked_up = pdf_rendering._CHROME_BINARY_LOOKED_UP
        pdf_rendering._CHROME_BINARY = None
        pdf_rendering._CHROME_BINARY_LOOKED_UP = False
        try:
            with patch("app.pdf_rendering.os.environ.get", return_value=None), patch(
                "app.pdf_rendering.shutil.which", return_value=None
            ) as which, patch("app.pdf_rendering.Path.exists", return_value=False):
                self.assertIsNone(pdf_rendering._find_chrome_binary())
                self.assertIsNone(pdf_rendering._find_chrome_binary())
            self.assertEqual(which.call_count, 4)
        finally:
            pdf_rendering._CHROME_BINARY = original_binary
            pdf_rendering._CHROME_BINARY_LOOKED_UP = original_looked_up

    def test_active_school_is_resolved_once_per_request(self):
        user = SimpleNamespace(is_authenticated=True, role="admin")
        school = SimpleNamespace(id=73)
        membership = SimpleNamespace(school_id=73, user_id=11)
        with self.app.test_request_context("/admin"):
            with patch.object(
                tenant_context, "accessible_schools", return_value=[school]
            ) as accessible, patch.object(
                tenant_context, "school_membership_for_user", return_value=membership
            ) as membership_lookup:
                self.assertIs(tenant_context.active_school(user), school)
                self.assertIs(tenant_context.active_school(user), school)
            self.assertEqual(accessible.call_count, 1)
            self.assertEqual(membership_lookup.call_count, 1)

    def test_hierarchy_reads_are_cached_for_a_get_request(self):
        statements = []

        def record_statement(*_args):
            statements.append(True)

        with self.app.test_request_context("/admin/advanced-results/class-roster"):
            event.listen(db.engine, "before_cursor_execute", record_statement)
            try:
                year_levels(999999)
                first_read_count = len(statements)
                year_levels(999999)
            finally:
                event.remove(db.engine, "before_cursor_execute", record_statement)

        self.assertGreater(first_read_count, 0)
        self.assertEqual(len(statements), first_read_count)

    def test_english_pages_skip_noop_translation_payload(self):
        with self.app.test_request_context("/"):
            session["language"] = "en"
            self.assertEqual(active_translations(), {})
            session["language"] = "so"
            self.assertGreater(len(active_translations()), 0)

    def test_subject_maxima_resolves_one_scope_configuration(self):
        subjects = [SimpleNamespace(id=index, max_score=10) for index in range(1, 13)]
        configuration = SimpleNamespace(default_full_marks=9)
        with patch.object(
            services,
            "get_exam_marking_configuration",
            return_value=configuration,
        ) as lookup:
            maxima = services.resolved_subject_maxima(
                subjects,
                exam=SimpleNamespace(academic_year_id=1),
                academic_year_level_id=4,
            )
        self.assertEqual(lookup.call_count, 1)
        self.assertEqual(maxima, {index: services.Decimal("9") for index in range(1, 13)})


if __name__ == "__main__":
    unittest.main()
