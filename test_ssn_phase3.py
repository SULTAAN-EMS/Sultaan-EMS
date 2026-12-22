import inspect
import unittest

from app import create_app
from app.import_wizard import process_result_import, result_entry_import_template
from app.routes_advanced_results import _resolve_ssn_result_scope
from app.routes_attendance import resolve_ssn_attendance_scope
from app.routes_seat_mixer import resolve_ssn_scope


class Phase3TestConfig:
    TESTING = True
    SECRET_KEY = "phase3-test-secret"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {}
    AUTO_INIT_DB = False
    WTF_CSRF_ENABLED = False


class SsnPhase3AdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(Phase3TestConfig)

    def test_missing_ssn_scope_keeps_legacy_result_entry_path(self):
        scope, error = _resolve_ssn_result_scope(None, None, None)
        self.assertIsNone(scope)
        self.assertIsNone(error)

    def test_result_import_contract_supports_an_explicit_student_boundary(self):
        self.assertIn("allowed_student_ids", inspect.signature(process_result_import).parameters)
        self.assertIn("allowed_student_ids", inspect.signature(result_entry_import_template).parameters)

    def test_ssn_admin_route_is_not_open_inside_taysiir(self):
        with self.app.test_client() as client:
            with client.session_transaction() as session:
                session["active_workspace"] = "taysiir"
            response = client.get("/admin/ssn-exams/", follow_redirects=False)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/admin/", response.headers.get("Location", ""))

    def test_shared_adapters_reject_ssn_scope_in_taysiir(self):
        with self.app.test_request_context("/"):
            for resolver, args in (
                (_resolve_ssn_result_scope, (1, None, None)),
                (resolve_ssn_scope, (1, None, None)),
                (resolve_ssn_attendance_scope, (1, None, None)),
            ):
                scope, error = resolver(*args)
                self.assertIsNone(scope)
                self.assertIn("SSN workspace", error)


if __name__ == "__main__":
    unittest.main()
