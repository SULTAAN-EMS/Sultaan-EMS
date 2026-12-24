import unittest
from pathlib import Path

from app import create_app, db
from app.models import TeacherResultAssignment
from app.routes_teacher_portal import (
    SSN_RESULT_MAX_SUBMISSIONS,
    _ssn_teacher_result_kind,
    _ssn_teacher_result_phase,
    _ssn_teacher_result_status,
)
from app.ssn_exam_models import SsnCandidateResult, SsnTeacherAssignment


class SsnPhase3TeacherPortalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Config:
            TESTING = True
            SECRET_KEY = "ssn-phase3-teacher-test"
            SQLALCHEMY_DATABASE_URI = "sqlite://"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SQLALCHEMY_ENGINE_OPTIONS = {}
            AUTO_INIT_DB = False
            WTF_CSRF_ENABLED = False

        cls.app = create_app(Config)
        with cls.app.app_context():
            db.create_all()

    def test_ssn_teacher_routes_are_separate_from_legacy_entry(self):
        rules = {rule.rule for rule in self.app.url_map.iter_rules()}
        self.assertIn("/teacher/result-entry", rules)
        self.assertIn("/teacher/ssn-result-entry", rules)
        self.assertIn("/teacher/ssn-result-entry/save", rules)

    def test_ssn_teacher_records_use_ssn_tables_only(self):
        self.assertEqual(SsnTeacherAssignment.__tablename__, "ssn_teacher_assignments")
        self.assertEqual(SsnCandidateResult.__tablename__, "ssn_candidate_results")
        self.assertEqual(TeacherResultAssignment.__tablename__, "teacher_result_assignments")
        self.assertEqual(SSN_RESULT_MAX_SUBMISSIONS, 5)
        self.assertIn("submission_count", SsnCandidateResult.__table__.columns)

    def test_ssn_teacher_scope_is_exam_wide_and_subject_is_selected_after_scan(self):
        table = SsnTeacherAssignment.__table__
        self.assertTrue(table.c.exam_school_id.nullable)
        self.assertTrue(table.c.ssn_subject_id.nullable)
        self.assertTrue(table.c.academic_year_level_id.nullable)
        self.assertIn("assignment_key", table.c)
        unique_columns = {
            tuple(column.name for column in constraint.columns)
            for constraint in table.constraints
            if getattr(constraint, "name", "") == "uq_ssn_teacher_assignment_scope"
        }
        self.assertIn(
            (
                "exam_id",
                "teacher_id",
                "ssn_subject_id",
                "exam_school_id",
                "academic_year_level_id",
                "academic_year_class_id",
            ),
            unique_columns,
        )

    def test_ssn_assignment_keys_allow_shared_subjects_without_duplicates(self):
        first_teacher = SsnTeacherAssignment.make_assignment_key(1, 10, 20)
        second_teacher = SsnTeacherAssignment.make_assignment_key(1, 11, 20)
        second_subject = SsnTeacherAssignment.make_assignment_key(1, 10, 21)
        self.assertNotEqual(first_teacher, second_teacher)
        self.assertNotEqual(first_teacher, second_subject)
        self.assertEqual(first_teacher, SsnTeacherAssignment.make_assignment_key(1, 10, 20))

    def test_ssn_teacher_console_uses_scan_or_manual_lookup(self):
        source = Path("app/templates/teacher/ssn_result_entry.html").read_text(encoding="utf-8")
        self.assertIn("Fur QR scanner-ka", source)
        self.assertIn("SSN Reference Code", source)
        self.assertNotIn("ama magaca ardayga", source)
        self.assertIn("CODE: {{ candidate.candidate_code }}", source)
        self.assertNotIn("SSN-SOS-0001 ama magaca", source)
        self.assertIn("Maaddada SSN", source)
        self.assertNotIn("Dugsiga loo xilsaaray", source)

    def test_admin_review_keeps_latest_row_and_exposes_history(self):
        source = Path("app/templates/admin/ssn_exams/result_review.html").read_text(encoding="utf-8")
        self.assertIn("Natiijada ugu dambeysa", source)
        self.assertIn("History", source)
        self.assertIn("row.history", source)

    def test_ssn_result_login_has_ssn_brand_without_taysiir_background(self):
        response = self.app.test_client().get(
            "/teacher/login?next=http://localhost/teacher/ssn-result-entry"
        )
        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("SSN Results", html)
        self.assertNotIn("Taysiir International Schools", html)
        self.assertNotIn("tl-campus", html)

    def test_ssn_teacher_header_uses_ssn_workspace_branding(self):
        source = Path("app/templates/teacher/base.html").read_text(encoding="utf-8")
        self.assertIn("teacher-brand--ssn", source)
        self.assertIn("ssn_organization.name", source)
        self.assertIn("ssn_organization.logo_path", source)
        self.assertIn("SSN · Waaxda Natiijooyinka", source)

    def test_ssn_teacher_workflow_statuses_are_kind_aware(self):
        self.assertEqual(_ssn_teacher_result_status("present", "draft"), "draft")
        self.assertEqual(_ssn_teacher_result_status("absent", "submitted"), "absent_submitted")
        self.assertEqual(_ssn_teacher_result_kind("withheld_approved"), "withheld")
        self.assertEqual(_ssn_teacher_result_phase("absent_locked"), "locked")

    def test_ssn_teacher_page_requires_teacher_login(self):
        response = self.app.test_client().get("/teacher/ssn-result-entry", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/teacher/login", response.headers.get("Location", ""))


if __name__ == "__main__":
    unittest.main()
