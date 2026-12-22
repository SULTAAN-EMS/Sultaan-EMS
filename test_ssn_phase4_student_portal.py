import unittest
from pathlib import Path

from app import create_app
from app.routes_public import _ssn_published_result_statuses


class SsnPhase4StudentPortalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Config:
            TESTING = True
            SECRET_KEY = "ssn-phase4-student-portal-test"
            SQLALCHEMY_DATABASE_URI = "sqlite://"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SQLALCHEMY_ENGINE_OPTIONS = {}
            AUTO_INIT_DB = False
            WTF_CSRF_ENABLED = False

        cls.app = create_app(Config)

    def test_ssn_student_portal_routes_are_registered(self):
        rules = {rule.rule for rule in self.app.url_map.iter_rules()}
        self.assertIn("/ssn/student-result/<path:candidate_code>", rules)
        self.assertIn("/ssn/student-result/<path:candidate_code>/api", rules)
        self.assertIn("/ssn/student-result/<path:candidate_code>/pdf", rules)
        self.assertIn("/result", rules)

    def test_only_locked_ssn_rows_are_public(self):
        self.assertEqual(
            _ssn_published_result_statuses(),
            ("locked", "absent_locked", "withheld_locked"),
        )

    def test_ssn_portal_template_has_no_behavior_or_attendance_surface(self):
        template = Path("app/templates/ssn_student_result.html").read_text(encoding="utf-8").lower()
        self.assertNotIn("behavior", template)
        self.assertNotIn("attendance", template)
        self.assertIn("natiijooyinka ssn", template)
        self.assertIn("publish", template)

    def test_legacy_result_entry_remains_registered(self):
        rules = {rule.rule for rule in self.app.url_map.iter_rules()}
        self.assertIn("/result", rules)
        self.assertNotIn("/ssn/student-result/<student_code>", rules)


if __name__ == "__main__":
    unittest.main()
