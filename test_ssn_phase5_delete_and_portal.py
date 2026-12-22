"""Regression coverage for SSN school cleanup and snapshot-backed results."""

import unittest
from decimal import Decimal

from app import create_app, db
from app.routes_ssn_exam import _delete_ssn_candidate_snapshot
from app.ssn_exam_models import (
    SsnCandidateReferenceCode,
    SsnCandidateResult,
    SsnExamCandidate,
    SsnExamSchool,
    SsnExamSubject,
    SsnJointExam,
    SsnOrganization,
    SsnSchool,
)


class SsnPhase5DeleteAndPortalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Config:
            TESTING = True
            SECRET_KEY = "ssn-phase5-delete-portal-test"
            SQLALCHEMY_DATABASE_URI = "sqlite://"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SQLALCHEMY_ENGINE_OPTIONS = {}
            AUTO_INIT_DB = False
            WTF_CSRF_ENABLED = False

        cls.app = create_app(Config)
        cls.context = cls.app.app_context()
        cls.context.push()
        db.create_all()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.context.pop()

    def setUp(self):
        db.session.query(SsnCandidateReferenceCode).delete()
        db.session.query(SsnCandidateResult).delete()
        db.session.query(SsnExamCandidate).delete()
        db.session.query(SsnExamSubject).delete()
        db.session.query(SsnExamSchool).delete()
        db.session.query(SsnJointExam).delete()
        db.session.query(SsnSchool).delete()
        db.session.query(SsnOrganization).delete()
        db.session.commit()

    def _candidate(self):
        organization = SsnOrganization(code="SSN", name="Somalia Schools Network")
        school = SsnSchool(
            organization=organization,
            code="SOS",
            name="Dugsiga SOS",
            student_id_prefix="SOS",
        )
        exam = SsnJointExam(
            organization=organization,
            exam_code="SSN-EXAM-1",
            title="Mid-term Exam",
            status="registration",
        )
        membership = SsnExamSchool(exam=exam, school=school, submission_enabled=True)
        subject = SsnExamSubject(exam=exam, name="Xisaab", max_score=100, is_active=True)
        db.session.add_all([organization, school, exam, membership, subject])
        db.session.flush()
        candidate = SsnExamCandidate(
            exam=exam,
            exam_school=membership,
            school_id=school.id,
            candidate_code="SSN-A1B2C3D4",
            school_student_id="SSN-SOS-0001",
            school_student_serial=1,
            global_student_serial=1,
            qr_token="qr-token-1",
            full_name_snapshot="Cabdiraxmaan Cabdiraxiim Maxamed Maxamuud",
            mother_name_snapshot="Aamina Xasan Cabdi",
            level_label="Form 4",
            class_label="Form 4",
            gender_snapshot="Male",
            source_type="external",
        )
        db.session.add(candidate)
        db.session.flush()
        db.session.add(SsnCandidateReferenceCode(
            reference_code=candidate.candidate_code,
            candidate_id=candidate.id,
            exam_id=exam.id,
        ))
        db.session.add(SsnCandidateResult(
            exam_id=exam.id,
            candidate_id=candidate.id,
            subject_id=subject.id,
            points=Decimal("88.00"),
            max_score=Decimal("100.00"),
            status="locked",
        ))
        db.session.commit()
        return candidate

    def test_ssn_portal_reads_locked_snapshot_without_core_mapping(self):
        candidate = self._candidate()

        response = self.app.test_client().get(
            f"/ssn/student-result/{candidate.school_student_id}"
        )

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Cabdiraxmaan Cabdiraxiim Maxamed Maxamuud", body)
        self.assertIn("88.0", body)
        self.assertIn("La publish-gareeyey", body)

    def test_candidate_cleanup_keeps_core_boundary_and_reference_ledger(self):
        candidate = self._candidate()
        candidate_id = candidate.id
        code = candidate.candidate_code

        _delete_ssn_candidate_snapshot(candidate)
        db.session.commit()

        self.assertIsNone(db.session.get(SsnExamCandidate, candidate_id))
        self.assertIsNotNone(
            SsnCandidateReferenceCode.query.filter_by(reference_code=code).first()
        )


if __name__ == "__main__":
    unittest.main()
