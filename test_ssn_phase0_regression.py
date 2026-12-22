"""Phase 0 additive/regression checks for the SSN workspace foundation."""

import unittest

from sqlalchemy import inspect

import app as app_module
from app import create_app, db
from app.models import Exam, Result, Student


class Phase0TestConfig:
    TESTING = True
    SECRET_KEY = "phase0-test-secret"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {}
    AUTO_INIT_DB = False
    WTF_CSRF_ENABLED = False


class SsnPhase0RegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(Phase0TestConfig)
        cls.app_context = cls.app.app_context()
        cls.app_context.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.app_context.pop()

    def test_ssn_tables_are_additive(self):
        tables = set(inspect(db.engine).get_table_names())
        self.assertIn("students", tables)
        self.assertIn("exams", tables)
        self.assertIn("results", tables)
        self.assertIn("ssn_joint_exams", tables)
        self.assertIn("ssn_exam_candidates", tables)
        self.assertIn("ssn_core_integrations", tables)
        self.assertIn("ssn_candidate_core_maps", tables)

    def test_core_models_and_legacy_columns_remain_available(self):
        self.assertIsNotNone(Student.__table__.columns.get("student_code"))
        self.assertIsNotNone(Student.__table__.columns.get("academic_year_id"))
        self.assertIsNotNone(Exam.__table__.columns.get("academic_year_id"))
        self.assertIsNotNone(Result.__table__.columns.get("student_id"))
        self.assertIsNotNone(Result.__table__.columns.get("exam_id"))

    def test_existing_core_routes_remain_registered(self):
        rules = {rule.rule for rule in self.app.url_map.iter_rules()}
        self.assertIn("/admin/advanced-results/result-entry", rules)
        self.assertIn("/admin/attendance/", rules)
        self.assertIn("/admin/seat-mixer/", rules)

    def test_ssn_routes_are_registered_separately(self):
        rules = {rule.rule for rule in self.app.url_map.iter_rules()}
        self.assertIn("/admin/ssn-exams/", rules)
        self.assertTrue(any(rule.startswith("/admin/ssn-exams/") for rule in rules))


if __name__ == "__main__":
    unittest.main()
