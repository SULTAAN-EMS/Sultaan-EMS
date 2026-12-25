"""Regression coverage for SSN school cleanup and snapshot-backed results."""

import unittest
from decimal import Decimal

import json

from flask import g

from app import create_app, db
from app.models import User
from app.routes_ssn_exam import (
    _candidate_change_snapshot,
    _delete_ssn_candidate_snapshot,
    _delete_ssn_school_membership,
)
from app.ssn_exam_service import (
    create_external_snapshot,
    preview_next_school_student_id,
    repair_deleted_school_student_ids,
)
from app.ssn_import import validate_against_exam
from app.ssn_exam_models import (
    SsnCandidateChangeRequest,
    SsnCandidateImportBatch,
    SsnCandidateReferenceCode,
    SsnCandidateResult,
    SsnExamCandidate,
    SsnExamHall,
    SsnExamSchool,
    SsnExamSubject,
    SsnJointExam,
    SsnOrganization,
    SsnSchool,
    SsnSchoolAccount,
    SsnSeatAssignment,
    SsnStudentIdHistory,
)
from app.workspace_context import WORKSPACE_SESSION_KEY, WORKSPACE_SSN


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
        db.session.rollback()
        db.session.query(SsnStudentIdHistory).delete()
        db.session.query(SsnCandidateReferenceCode).delete()
        db.session.query(SsnCandidateImportBatch).delete()
        db.session.query(SsnCandidateChangeRequest).delete()
        db.session.query(SsnCandidateResult).delete()
        db.session.query(SsnSeatAssignment).delete()
        db.session.query(SsnExamCandidate).delete()
        db.session.query(SsnExamHall).delete()
        db.session.query(SsnExamSubject).delete()
        db.session.query(SsnSchoolAccount).delete()
        db.session.query(SsnExamSchool).delete()
        db.session.query(SsnJointExam).delete()
        db.session.query(SsnSchool).delete()
        db.session.query(SsnOrganization).delete()
        db.session.query(User).delete()
        db.session.commit()
        db.session.expunge_all()

    def tearDown(self):
        db.session.remove()
        g.pop("_login_user", None)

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
            photo_path_snapshot="ssn/candidates/existing.jpg",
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

    def test_duplicate_candidate_row_is_rejected_before_creation(self):
        candidate = self._candidate()

        errors = validate_against_exam(
            candidate.exam,
            [{
                "full_name": candidate.full_name_snapshot,
                "mother_name": candidate.mother_name_snapshot,
                "phone": candidate.phone_snapshot,
                "gender": candidate.gender_snapshot,
                "level_label": candidate.level_label,
                "class_label": candidate.class_label,
                "external_reference": "",
            }],
            exam_school_id=candidate.exam_school_id,
        )

        self.assertTrue(
            any("isla xogta mar labaad lama kaydinayo" in error for error in errors),
            errors,
        )

    def test_candidate_cleanup_keeps_core_boundary_and_reference_ledger(self):
        candidate = self._candidate()
        candidate_id = candidate.id
        code = candidate.candidate_code
        old_student_id = candidate.school_student_id

        _delete_ssn_candidate_snapshot(candidate)
        db.session.commit()

        self.assertIsNone(db.session.get(SsnExamCandidate, candidate_id))
        released = SsnStudentIdHistory.query.filter_by(student_id=old_student_id).one()
        self.assertEqual(released.released_id, f"EX-{old_student_id}")
        self.assertEqual(released.status, "released")
        self.assertIsNotNone(
            SsnCandidateReferenceCode.query.filter_by(reference_code=code).first()
        )

        replacement = create_external_snapshot(
            exam=released.exam,
            exam_school=released.exam.school_memberships[0],
            full_name="Arday Cusub Tijaabo",
            external_reference="NEW-001",
            level_label="Dugsi Sare",
            class_label="Form 4",
            gender="Male",
            mother_name="Hooyo Cusub",
            phone="+252 61 0000000",
        )
        self.assertEqual(replacement.school_student_id, old_student_id)
        self.assertEqual(replacement.global_student_serial, released.serial)
        self.assertEqual(released.status, "reused")

    def test_old_deleted_candidate_is_repaired_before_next_id_preview(self):
        candidate = self._candidate()
        membership = candidate.exam_school
        old_student_id = candidate.school_student_id
        candidate.status = "deleted"
        db.session.commit()

        repaired = repair_deleted_school_student_ids(
            organization_id=candidate.exam.organization_id,
            school_id=candidate.school_id,
        )
        db.session.commit()

        self.assertEqual(repaired, 1)
        self.assertEqual(candidate.school_student_id, f"EX-{old_student_id}")
        self.assertEqual(
            preview_next_school_student_id(membership),
            old_student_id,
        )

    def test_preview_uses_first_gap_when_deleted_rows_are_already_gone(self):
        candidate = self._candidate()
        candidate.school_student_id = "SSN-SOS-0003"
        candidate.school_student_serial = 3
        candidate.global_student_serial = 3
        candidate.exam.organization.next_candidate_serial = 4
        db.session.commit()

        self.assertEqual(
            preview_next_school_student_id(candidate.exam_school),
            "SSN-SOS-0001",
        )

    def test_school_delete_removes_the_full_ssn_graph_and_keeps_code_reservation(self):
        candidate = self._candidate()
        membership = candidate.exam_school
        school_id = membership.school_id
        exam_id = membership.exam_id
        candidate_id = candidate.id
        code = candidate.candidate_code
        account = SsnSchoolAccount(
            exam_school=membership,
            username="sos-school-delete",
        )
        account.set_password("safe-password")
        db.session.add(account)
        db.session.add(SsnCandidateImportBatch(
            exam_id=exam_id,
            school_id=school_id,
            original_filename="students.xlsx",
            row_count=1,
        ))
        db.session.commit()

        deleted_count, school_deleted = _delete_ssn_school_membership(membership)
        db.session.commit()

        self.assertEqual(deleted_count, 1)
        self.assertTrue(school_deleted)
        self.assertIsNone(db.session.get(SsnExamCandidate, candidate_id))
        self.assertIsNone(db.session.get(SsnExamSchool, membership.id))
        self.assertIsNone(db.session.get(SsnSchool, school_id))
        self.assertEqual(SsnSchoolAccount.query.filter_by(username="sos-school-delete").count(), 0)
        self.assertEqual(SsnCandidateImportBatch.query.filter_by(exam_id=exam_id, school_id=school_id).count(), 0)
        reserved = SsnCandidateReferenceCode.query.filter_by(reference_code=code).one()
        self.assertIsNone(reserved.candidate_id)
        self.assertIsNone(reserved.exam_id)

    def test_admin_candidate_delete_keeps_a_faded_ssn_tombstone(self):
        candidate = self._candidate()
        admin = User(
            username="ssn-delete-admin",
            full_name="SSN Delete Admin",
            role="super_admin",
            is_active=True,
        )
        admin.set_password("safe-delete-password")
        db.session.add(admin)
        db.session.commit()

        client = self.app.test_client()
        login_response = client.post(
            "/admin/login",
            data={"username": admin.username, "password": "safe-delete-password"},
            follow_redirects=False,
        )
        self.assertEqual(login_response.status_code, 302)
        with client.session_transaction() as session:
            session[WORKSPACE_SESSION_KEY] = WORKSPACE_SSN

        response = client.post(
            f"/admin/ssn-exams/{candidate.exam_id}/candidates/{candidate.id}/delete",
            data={"confirm_code": candidate.candidate_code},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        db.session.expire_all()
        deleted = db.session.get(SsnExamCandidate, candidate.id)
        self.assertIsNotNone(deleted)
        self.assertEqual(deleted.status, "deleted")
        self.assertIsNotNone(
            SsnCandidateReferenceCode.query.filter_by(reference_code=candidate.candidate_code).first()
        )
        self.assertEqual(deleted.school_student_id, "EX-SSN-SOS-0001")
        self.assertIsNone(deleted.global_student_serial)
        self.assertEqual(
            SsnStudentIdHistory.query.filter_by(student_id="SSN-SOS-0001").count(),
            1,
        )

    def test_school_edit_waits_for_admin_and_approval_propagates_snapshot(self):
        candidate = self._candidate()
        account = SsnSchoolAccount(
            exam_school=candidate.exam_school,
            username="sos-change-request",
        )
        account.set_password("safe-password")
        db.session.add(account)
        db.session.flush()
        hall = SsnExamHall(exam=candidate.exam, name="Hall A", capacity=30)
        db.session.add(hall)
        db.session.flush()
        db.session.add(SsnSeatAssignment(
            exam_id=candidate.exam_id,
            hall_id=hall.id,
            candidate_id=candidate.id,
            seat_number="A-01",
        ))
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as session:
            session["ssn_school_account_id"] = account.id
        edit_response = client.post(
            f"/ssn/submit/candidates/{candidate.id}/edit",
            data={
                "full_name": "Magac Cusub Ardayga Tijaabo",
                "mother_name": "Aamina Xasan Cabdi",
                "phone": "+252 61 0000000",
                "gender": "Female",
                "level_label": "Dugsi Dhexe",
                "class_label": "8aad",
            },
            follow_redirects=False,
        )
        self.assertEqual(edit_response.status_code, 302)
        db.session.expire_all()
        unchanged = db.session.get(SsnExamCandidate, candidate.id)
        self.assertEqual(unchanged.full_name_snapshot, "Cabdiraxmaan Cabdiraxiim Maxamed Maxamuud")
        self.assertEqual(unchanged.level_label, "Form 4")
        change_request = SsnCandidateChangeRequest.query.filter_by(candidate_id=candidate.id).one()
        self.assertEqual(change_request.status, "pending")

        admin = User(username="ssn-change-admin", full_name="SSN Change Admin", role="super_admin", is_active=True)
        admin.set_password("safe-admin-password")
        db.session.add(admin)
        db.session.commit()
        login_response = client.post(
            "/admin/login",
            data={"username": admin.username, "password": "safe-admin-password"},
            follow_redirects=False,
        )
        self.assertEqual(login_response.status_code, 302)
        with client.session_transaction() as session:
            session[WORKSPACE_SESSION_KEY] = WORKSPACE_SSN
        approve_response = client.post(
            f"/admin/ssn-exams/{candidate.exam_id}/candidate-change-requests/{change_request.id}/approve",
            follow_redirects=False,
        )
        self.assertEqual(approve_response.status_code, 302)
        self.assertIn("/admin/ssn-exams/", approve_response.headers.get("Location", ""))
        db.session.expire_all()
        updated = db.session.get(SsnExamCandidate, candidate.id)
        self.assertEqual(updated.full_name_snapshot, "Magac Cusub Ardayga Tijaabo")
        self.assertEqual(updated.level_label, "Dugsi Dhexe")
        self.assertEqual(updated.class_label, "8aad")
        self.assertEqual(updated.gender_snapshot, "Female")
        self.assertEqual(SsnSeatAssignment.query.filter_by(candidate_id=candidate.id).count(), 0)
        self.assertEqual(db.session.get(SsnCandidateChangeRequest, change_request.id).status, "approved")


if __name__ == "__main__":
    unittest.main()
