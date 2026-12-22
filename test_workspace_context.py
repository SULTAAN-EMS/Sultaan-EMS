import unittest

from flask import Flask, session

from app.workspace_context import (
    WORKSPACE_SSN,
    WORKSPACE_TAYSIIR,
    current_workspace,
    current_workspace_meta,
    set_current_workspace,
)


class WorkspaceContextTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "phase-1-test-key"

    def test_legacy_default_is_taysiir(self):
        with self.app.test_request_context("/"):
            self.assertEqual(current_workspace(), WORKSPACE_TAYSIIR)
            self.assertEqual(current_workspace_meta()["short_label"], "Taysiir")

    def test_ssn_is_explicit_session_choice(self):
        with self.app.test_request_context("/"):
            self.assertEqual(set_current_workspace(WORKSPACE_SSN), WORKSPACE_SSN)
            self.assertEqual(session["active_workspace"], WORKSPACE_SSN)
            self.assertEqual(current_workspace_meta()["short_label"], "SSN")

    def test_invalid_choice_falls_back_without_cross_scope(self):
        with self.app.test_request_context("/"):
            set_current_workspace(WORKSPACE_SSN)
            self.assertEqual(set_current_workspace("unknown"), WORKSPACE_TAYSIIR)
            self.assertEqual(current_workspace(), WORKSPACE_TAYSIIR)

    def test_workspace_metadata_has_two_explicit_scopes(self):
        from app.workspace_context import available_workspaces

        self.assertEqual(
            {item["code"] for item in available_workspaces()},
            {WORKSPACE_TAYSIIR, WORKSPACE_SSN},
        )


if __name__ == "__main__":
    unittest.main()
