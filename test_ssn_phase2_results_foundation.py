import unittest

from app import create_app
from app.routes_ssn_exam import (
    _new_ssn_paper_code,
    _new_ssn_paper_token,
    _parse_ssn_max_score,
    _ssn_result_kind,
    _ssn_result_phase,
    _ssn_result_status,
)


class SsnPhase2ResultsFoundationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Config:
            TESTING = True
            SECRET_KEY = "ssn-phase2-results-test"
            SQLALCHEMY_DATABASE_URI = "sqlite://"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SQLALCHEMY_ENGINE_OPTIONS = {}
            AUTO_INIT_DB = False
            WTF_CSRF_ENABLED = False

        cls.app = create_app(Config)

    def test_ssn_score_validation_is_bounded(self):
        self.assertEqual(str(_parse_ssn_max_score("100")), "100.00")
        self.assertEqual(str(_parse_ssn_max_score("75.5")), "75.50")
        with self.assertRaises(ValueError):
            _parse_ssn_max_score("0")
        with self.assertRaises(ValueError):
            _parse_ssn_max_score("1001")

    def test_each_paper_gets_an_opaque_manual_code_and_qr_token(self):
        paper_code = _new_ssn_paper_code()
        qr_token = _new_ssn_paper_token()
        self.assertTrue(paper_code.startswith("PB-"))
        self.assertGreaterEqual(len(paper_code), 15)
        self.assertGreaterEqual(len(qr_token), 32)
        self.assertNotIn("/", paper_code)

    def test_ssn_result_scan_routes_exist_without_affecting_taysiir_routes(self):
        rules = {rule.rule for rule in self.app.url_map.iter_rules()}
        self.assertIn("/ssn/results/scan/<token>", rules)
        self.assertIn("/ssn/results/scan/<token>/qr", rules)
        self.assertIn("/admin/advanced-results/result-entry", rules)

    def test_ssn_result_workflow_statuses_are_monotonic_and_kind_aware(self):
        self.assertEqual(_ssn_result_status("present", "submitted"), "submitted")
        self.assertEqual(_ssn_result_status("absent", "approved"), "absent_approved")
        self.assertEqual(_ssn_result_phase("withheld_locked"), "locked")
        self.assertEqual(_ssn_result_kind("absent_submitted"), "absent")


if __name__ == "__main__":
    unittest.main()
