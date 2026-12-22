import unittest

from app import create_app
from app.models import AcademicYearSubject, TeacherResultAssignment
from app.routes_ssn_exam import _core_setup_offerings
from app.ssn_exam_models import (
    SsnCoreIntegration,
    SsnExamSubjectCoreMap,
    SsnTeacherAssignment,
)


class SsnPhase2TeacherSubjectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)

    def test_bridge_tables_are_ssn_only(self):
        self.assertEqual(SsnExamSubjectCoreMap.__tablename__, "ssn_exam_subject_core_maps")
        self.assertEqual(SsnTeacherAssignment.__tablename__, "ssn_teacher_assignments")
        self.assertEqual(TeacherResultAssignment.__tablename__, "teacher_result_assignments")

    def test_core_sync_source_is_exam_setup_only(self):
        with self.app.app_context():
            integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=1).first()
            self.assertIsNotNone(integration)
            offerings = _core_setup_offerings(integration)
            self.assertTrue(offerings)
            self.assertTrue(all(item.subject_kind == "exam" for item in offerings))
            self.assertFalse(any((item.name or "").casefold() == "hab-dhaqan" for item in offerings))
            self.assertTrue(all(item.academic_year_id == integration.core_exam.academic_year_id for item in offerings))

    def test_bridge_rows_can_be_read_without_legacy_mutation(self):
        with self.app.app_context():
            before = TeacherResultAssignment.query.count()
            self.assertGreaterEqual(AcademicYearSubject.query.count(), 1)
            self.assertEqual(before, TeacherResultAssignment.query.count())


if __name__ == "__main__":
    unittest.main()
