import unittest

from app import create_app, db
from app.enrollment_service import create_enrollment, student_enrollment_scope_query
from app.models import (
    AcademicClass,
    AcademicLevel,
    AcademicYear,
    AcademicYearClass,
    AcademicYearLevel,
    Student,
)
from app.ssn_exam_models import (
    SsnCandidateCoreMap,
    SsnExamCandidate,
    SsnExamSchool,
    SsnJointExam,
    SsnOrganization,
    SsnSchool,
)


class TestSsnTaysiirIsolation(unittest.TestCase):
    class TestConfig:
        TESTING = True
        SECRET_KEY = "ssn-taysiir-isolation-test"
        SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
        SQLALCHEMY_TRACK_MODIFICATIONS = False
        AUTO_INIT_DB = False
        WTF_CSRF_ENABLED = False

    def setUp(self):
        self.app = create_app(self.TestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.session.remove()
        db.drop_all()
        db.create_all()

        self.year = AcademicYear(name="2026-2027", is_current=True)
        level = AcademicLevel(name="Secondary", sort_order=1)
        legacy_class = AcademicClass(academic_level=level, name="Form Four", sort_order=1)
        db.session.add_all([self.year, level, legacy_class])
        db.session.flush()
        year_level = AcademicYearLevel(
            academic_year_id=self.year.id,
            legacy_level_id=level.id,
            name="Secondary",
            sort_order=1,
        )
        db.session.add(year_level)
        db.session.flush()
        self.year_class = AcademicYearClass(
            academic_year_level_id=year_level.id,
            legacy_class_id=legacy_class.id,
            name="Form Four",
            sort_order=1,
        )
        db.session.add(self.year_class)
        db.session.flush()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def _student(self, code, name, note=None):
        student = Student(
            student_code=code,
            full_name=name,
            mother_name="Hooyo Xasan",
            is_active=True,
            note=note,
        )
        db.session.add(student)
        db.session.flush()
        create_enrollment(
            student.id,
            self.year.id,
            self.year_class.academic_year_level_id,
            self.year_class.id,
            enrollment_source="manual",
        )
        return student

    def test_legacy_taysiir_scope_excludes_ssn_projections_only(self):
        normal = self._student("TIS-001", "Taysiir Student")
        copied_source = self._student("TIS-002", "Copied Source Student")
        mapped_projection = self._student("CORE-SSN-001", "SSN Projection")
        orphan_projection = self._student(
            "SSN-ORPHAN-001",
            "Old SSN Projection",
            note="SSN projection · old exam",
        )

        organization = SsnOrganization(code="SSN", name="Somalia Schools Network")
        school = SsnSchool(organization=organization, code="TIS", name="SSN Test School")
        exam = SsnJointExam(
            organization=organization,
            exam_code="SSN-TEST-1",
            title="SSN Test Exam",
            status="registration",
        )
        membership = SsnExamSchool(exam=exam, school=school, submission_enabled=True)
        db.session.add_all([organization, school, exam, membership])
        db.session.flush()

        projection_candidate = SsnExamCandidate(
            exam=exam,
            exam_school=membership,
            school_id=school.id,
            source_type="external",
            candidate_code="SSN-PROJECTION-001",
            qr_token="qr-projection-001",
            full_name_snapshot=mapped_projection.full_name,
            level_label="Dugsi Sare",
            class_label="Form 4",
        )
        copied_candidate = SsnExamCandidate(
            exam=exam,
            exam_school=membership,
            school_id=school.id,
            source_type="copied",
            source_student_id=copied_source.id,
            candidate_code="SSN-COPIED-001",
            qr_token="qr-copied-001",
            full_name_snapshot=copied_source.full_name,
            level_label="Dugsi Sare",
            class_label="Form 4",
        )
        db.session.add_all([projection_candidate, copied_candidate])
        db.session.flush()
        db.session.add_all([
            SsnCandidateCoreMap(
                ssn_exam_id=exam.id,
                candidate_id=projection_candidate.id,
                core_student_id=mapped_projection.id,
                mapping_source="ssn_projection",
            ),
            SsnCandidateCoreMap(
                ssn_exam_id=exam.id,
                candidate_id=copied_candidate.id,
                core_student_id=copied_source.id,
                mapping_source="copied_source",
            ),
        ])
        db.session.commit()

        visible = {
            student.id
            for student in student_enrollment_scope_query(self.year.id).all()
        }
        self.assertIn(normal.id, visible)
        self.assertIn(copied_source.id, visible)
        self.assertNotIn(mapped_projection.id, visible)
        self.assertNotIn(orphan_projection.id, visible)

        ssn_scope = {
            student.id
            for student in student_enrollment_scope_query(
                self.year.id,
                include_ssn_mapped=True,
            ).all()
        }
        self.assertIn(mapped_projection.id, ssn_scope)


if __name__ == "__main__":
    unittest.main()
