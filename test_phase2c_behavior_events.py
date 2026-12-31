import json
import unittest
from datetime import date, datetime
from decimal import Decimal

from flask_login import login_user, logout_user

from app import create_app, db
from app.audit import audit
from app.behavior_service import (
    BehaviorValidationError,
    calculate_session_score,
    edit_event,
    record_event,
    validate_enrollment_scope,
    validate_session_scope,
    void_event,
)
from app.models import (
    AcademicYear,
    AcademicYearClass,
    AcademicYearLevel,
    AcademicYearSubject,
    BehaviorAction,
    BehaviorActionChoice,
    BehaviorCategory,
    BehaviorConfiguration,
    BehaviorEvent,
    BehaviorSession,
    BehaviorSubCategory,
    ExamType,
    Student,
    StudentEnrollment,
    User,
)


class TestPhase2CBehaviorEvents(unittest.TestCase):
    class TestConfig:
        TESTING = True
        SECRET_KEY = "phase-2c-test"
        WTF_CSRF_ENABLED = False
        SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
        SQLALCHEMY_TRACK_MODIFICATIONS = False

    def setUp(self):
        self.app = create_app(self.TestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.session.remove()
        db.drop_all()
        db.create_all()

        self.admin = User(username="phase2c-admin", full_name="Phase 2C Admin", role="admin", is_active=True)
        self.admin.set_password("test-password")
        self.admin.set_permissions([
            "behavior.view", "behavior.record", "behavior.edit", "behavior.void", "behavior.configure",
        ])
        self.staff = User(username="phase2c-staff", full_name="Phase 2C Staff", role="admin", is_active=True)
        self.staff.set_password("test-password")
        self.year_one = AcademicYear(name="2026-2027", is_current=True)
        self.year_two = AcademicYear(name="2027-2028", is_current=False)
        db.session.add_all([self.admin, self.staff, self.year_one, self.year_two])
        db.session.flush()

        self.level_one = AcademicYearLevel(name="Form One", academic_year_id=self.year_one.id)
        self.level_two = AcademicYearLevel(name="Form One", academic_year_id=self.year_two.id)
        self.class_one = AcademicYearClass(name="1A", academic_year_level=self.level_one)
        self.subject_one = AcademicYearSubject(
            name="Dabeecad", subject_kind="behavior", max_score=0,
            academic_year=self.year_one, academic_year_level=self.level_one,
        )
        self.subject_two = AcademicYearSubject(
            name="Dabeecad", subject_kind="behavior", max_score=0,
            academic_year=self.year_two, academic_year_level=self.level_two,
        )
        self.student_one = Student(student_code="BHV-C-001", full_name="Behavior One", is_active=True)
        self.student_two = Student(student_code="BHV-C-002", full_name="Behavior Two", is_active=True)
        db.session.add_all([
            self.level_one, self.level_two, self.class_one,
            self.subject_one, self.subject_two, self.student_one, self.student_two,
        ])
        db.session.flush()
        self.enrollment_one = StudentEnrollment(
            student_id=self.student_one.id, academic_year_id=self.year_one.id,
            academic_year_level_id=self.level_one.id, academic_year_class_id=self.class_one.id,
            status="active", academic_outcome="pending", enrollment_source="manual",
        )
        self.enrollment_two = StudentEnrollment(
            student_id=self.student_two.id, academic_year_id=self.year_one.id,
            academic_year_level_id=self.level_one.id, academic_year_class_id=self.class_one.id,
            status="active", academic_outcome="pending", enrollment_source="manual",
        )
        db.session.add_all([self.enrollment_one, self.enrollment_two])
        db.session.flush()

        self.config_one = BehaviorConfiguration(
            academic_year_id=self.year_one.id, academic_year_level_id=self.level_one.id,
            academic_year_subject_id=self.subject_one.id, frequency="monthly", status="active",
        )
        self.config_two = BehaviorConfiguration(
            academic_year_id=self.year_two.id, academic_year_level_id=self.level_two.id,
            academic_year_subject_id=self.subject_two.id, frequency="monthly", status="active",
        )
        db.session.add_all([self.config_one, self.config_two])
        db.session.flush()

        self.exam_a = ExamType(academic_year_id=self.year_one.id, name="1st Monthly", sort_order=1)
        self.exam_b = ExamType(academic_year_id=self.year_one.id, name="2nd Monthly", sort_order=2)
        self.exam_other_year = ExamType(academic_year_id=self.year_two.id, name="1st Monthly", sort_order=1)
        db.session.add_all([self.exam_a, self.exam_b, self.exam_other_year])
        db.session.flush()
        self.session_a = BehaviorSession(
            behavior_configuration_id=self.config_one.id, exam_type_id=self.exam_a.id,
            session_label="1st Monthly", maximum_score=17, sort_order=1, is_active=True,
        )
        self.session_b = BehaviorSession(
            behavior_configuration_id=self.config_one.id, exam_type_id=self.exam_b.id,
            session_label="2nd Monthly", maximum_score=15, sort_order=2, is_active=True,
        )
        self.session_other_year = BehaviorSession(
            behavior_configuration_id=self.config_two.id, exam_type_id=self.exam_other_year.id,
            session_label="1st Monthly", maximum_score=20, sort_order=1, is_active=True,
        )
        self.positive = BehaviorCategory(behavior_configuration_id=self.config_one.id, name="Positive", polarity="positive", is_active=True)
        self.negative = BehaviorCategory(behavior_configuration_id=self.config_one.id, name="Negative", polarity="negative", is_active=True)
        self.positive_other_year = BehaviorCategory(behavior_configuration_id=self.config_two.id, name="Positive", polarity="positive", is_active=True)
        self.positive_action = BehaviorAction(category=self.positive, name="Helpful", level_number=1, points=2, frequency="ad_hoc", is_active=True)
        self.positive_subcategory = BehaviorSubCategory(
            category=self.positive,
            name="Respectful Conduct",
            sort_order=1,
            is_active=True,
        )
        self.subcategory_action = BehaviorAction(
            category=self.positive,
            subcategory=self.positive_subcategory,
            name="Respectful Communication",
            level_number=1,
            points=1,
            frequency="ad_hoc",
            is_active=True,
        )
        self.high_positive_action = BehaviorAction(category=self.positive, name="Outstanding", level_number=2, points=20, frequency="ad_hoc", is_active=True)
        self.negative_action = BehaviorAction(category=self.negative, name="Late", level_number=1, points=1, frequency="daily", is_active=True)
        self.high_negative_action = BehaviorAction(category=self.negative, name="Serious", level_number=2, points=20, frequency="ad_hoc", is_active=True)
        self.other_year_action = BehaviorAction(category=self.positive_other_year, name="Helpful", level_number=1, points=3, frequency="ad_hoc", is_active=True)
        db.session.add_all([
            self.session_a, self.session_b, self.session_other_year,
            self.positive, self.negative, self.positive_other_year,
            self.positive_action, self.high_positive_action,
            self.positive_subcategory, self.subcategory_action,
            self.negative_action, self.high_negative_action, self.other_year_action,
        ])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def _login(self, user):
        with self.app.test_request_context("/"):
            login_user(user)

    def test_no_events_base_and_percentage_use_session_maximum(self):
        score_a = calculate_session_score(self.config_one, self.session_a, self.enrollment_one)
        score_b = calculate_session_score(self.config_one, self.session_b, self.enrollment_one)
        self.assertEqual(score_a["base_score"], Decimal("8.500"))
        self.assertEqual(score_a["final_score"], Decimal("8.500"))
        self.assertEqual(score_a["percentage"], Decimal("50.000"))
        self.assertEqual(score_b["base_score"], Decimal("7.500"))
        self.assertEqual(score_b["percentage"], Decimal("50.000"))

    def test_positive_negative_separation_capacity_and_floor(self):
        record_event(self.config_one, self.enrollment_one, self.session_a, self.positive, self.positive_action, idempotency_key="sep-1")
        record_event(self.config_one, self.enrollment_one, self.session_a, self.negative, self.negative_action, idempotency_key="sep-2")
        db.session.commit()
        score = calculate_session_score(self.config_one, self.session_a, self.enrollment_one)
        self.assertEqual(score["positive_raw_points"], Decimal("2.000"))
        self.assertEqual(score["positive_applied_points"], Decimal("2.000"))
        self.assertEqual(score["negative_points"], Decimal("1.000"))
        self.assertEqual(score["final_score"], Decimal("9.500"))

        with self.assertRaises(BehaviorValidationError):
            record_event(
                self.config_one,
                self.enrollment_two,
                self.session_a,
                self.positive,
                self.high_positive_action,
                idempotency_key="too-large-1",
            )
        self.high_positive_action.points = Decimal("8.500")
        self.high_negative_action.points = Decimal("8.500")
        record_event(self.config_one, self.enrollment_two, self.session_a, self.positive, self.high_positive_action, idempotency_key="cap-1")
        record_event(self.config_one, self.enrollment_two, self.session_a, self.positive, self.high_positive_action, idempotency_key="cap-2")
        record_event(self.config_one, self.enrollment_two, self.session_a, self.negative, self.high_negative_action, idempotency_key="floor-1")
        record_event(self.config_one, self.enrollment_two, self.session_a, self.negative, self.high_negative_action, idempotency_key="floor-2")
        db.session.commit()
        capped = calculate_session_score(self.config_one, self.session_a, self.enrollment_two)
        self.assertEqual(capped["positive_raw_points"], Decimal("17.000"))
        self.assertEqual(capped["positive_applied_points"], Decimal("8.500"))
        self.assertEqual(capped["final_score"], Decimal("0.000"))

    def test_session_isolation(self):
        record_event(self.config_one, self.enrollment_one, self.session_a, self.positive, self.positive_action, idempotency_key="session-a")
        db.session.commit()
        score_b = calculate_session_score(self.config_one, self.session_b, self.enrollment_one)
        self.assertEqual(score_b["event_count"], 0)
        self.assertEqual(score_b["final_score"], Decimal("7.500"))

    def test_year_and_enrollment_isolation(self):
        with self.assertRaises(BehaviorValidationError):
            validate_enrollment_scope(self.config_two, self.enrollment_one.id)
        with self.assertRaises(BehaviorValidationError):
            validate_session_scope(self.config_one, self.exam_other_year.id)
        with self.assertRaises(BehaviorValidationError):
            calculate_session_score(self.config_two, self.session_other_year, self.enrollment_one)

    def test_duplicate_submission_returns_existing_event(self):
        first = record_event(self.config_one, self.enrollment_one, self.session_a, self.positive, self.positive_action, idempotency_key="same-submit")
        db.session.commit()
        second = record_event(self.config_one, self.enrollment_one, self.session_a, self.positive, self.positive_action, idempotency_key="same-submit")
        self.assertEqual(first.id, second.id)
        self.assertEqual(BehaviorEvent.query.filter_by(idempotency_key="same-submit").count(), 1)

    def test_snapshot_void_edit_and_audit(self):
        event = record_event(
            self.config_one, self.enrollment_one, self.session_a,
            self.positive, self.positive_action,
            occurred_at=datetime(2026, 8, 29, 12, 0), idempotency_key="history-1",
        )
        db.session.commit()
        self.positive_action.points = 9
        db.session.commit()
        db.session.refresh(event)
        self.assertEqual(event.points_applied, Decimal("2.000"))
        self.assertEqual(event.action_level_snapshot, 1)

        edited_action = BehaviorAction(
            behavior_category_id=self.positive.id, name="Revised", level_number=3,
            points=4, frequency="ad_hoc", is_active=True,
        )
        db.session.add(edited_action)
        db.session.flush()
        _, old_values, new_values = edit_event(
            event, self.config_one, self.enrollment_one, self.session_a,
            self.positive, edited_action, occurred_at=event.occurred_at,
            notes="Corrected", reason="Corrected action",
        )
        with self.app.test_request_context("/"):
            login_user(self.admin)
            audit(
                "Behavior Events",
                f"Edited Behavior event {event.id}; old={json.dumps(old_values, sort_keys=True)}; new={json.dumps(new_values, sort_keys=True)}",
            )
            logout_user()
        db.session.commit()
        self.assertEqual(event.points_applied, Decimal("4.000"))
        self.assertEqual(event.action_level_snapshot, 3)
        self.assertEqual(event.status, "active")
        self.assertGreaterEqual(len([row for row in event.action.events if row.id == event.id]), 1)
        void_event(event, self.admin.id, "Correction complete")
        db.session.commit()
        self.assertEqual(db.session.get(BehaviorEvent, event.id).status, "voided")
        self.assertEqual(calculate_session_score(self.config_one, self.session_a, self.enrollment_one)["event_count"], 0)
        self.assertTrue(any(row.action == "Behavior Events" for row in __import__("app.models", fromlist=["AuditLog"]).AuditLog.query.all()))

    def test_invalid_relationship_and_direction_are_rejected(self):
        with self.assertRaises(BehaviorValidationError):
            record_event(self.config_one, self.enrollment_one, self.session_a, self.negative, self.negative_action, direction="positive")
        with self.assertRaises(BehaviorValidationError):
            record_event(self.config_one, self.enrollment_one, self.session_a, self.positive, self.negative_action)
        with self.assertRaises(BehaviorValidationError):
            record_event(self.config_two, self.enrollment_one, self.session_other_year, self.positive_other_year, self.other_year_action)

    def test_server_side_permissions_protect_event_and_edit_routes(self):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.staff.id)
            session["_fresh"] = True
        self.assertEqual(client.get(f"/admin/behavior/students?config_id={self.config_one.id}").status_code, 403)
        self.assertEqual(client.get(f"/admin/behavior/events/bulk?config_id={self.config_one.id}").status_code, 403)
        self.staff.set_permissions(["behavior.record"])
        db.session.commit()
        self.assertEqual(client.get(f"/admin/behavior/students?config_id={self.config_one.id}").status_code, 200)
        self.assertEqual(client.get(f"/admin/behavior/events/bulk?config_id={self.config_one.id}").status_code, 200)

    def test_student_route_persists_form_datetime_and_scope(self):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True
        response = client.post(
            f"/admin/behavior/students?config_id={self.config_one.id}",
            data={
                "csrf_token": "",
                "config_id": str(self.config_one.id),
                "student_enrollment_id": str(self.enrollment_one.id),
                "behavior_session_id": str(self.session_a.id),
                "direction": "positive",
                "behavior_category_id": str(self.positive.id),
                "behavior_action_id": str(self.positive_action.id),
                "occurred_at": "2026-08-29T12:34",
                "notes": "Recorded from the scoped form",
                "idempotency_key": "route-form-time-1",
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        event = BehaviorEvent.query.filter_by(idempotency_key="route-form-time-1").one()
        self.assertEqual(event.occurred_at, datetime(2026, 8, 29, 12, 34))
        self.assertEqual(event.student_enrollment_id, self.enrollment_one.id)

    def test_bulk_route_records_checkbox_event_for_selected_students_across_classes_once(self):
        from app.models import BehaviorActionChoice

        class_two = AcademicYearClass(name="1B", academic_year_level=self.level_one)
        student_three = Student(student_code="BHV-C-003", full_name="Behavior Three", is_active=True)
        db.session.add_all([class_two, student_three])
        db.session.flush()
        enrollment_three = StudentEnrollment(
            student_id=student_three.id,
            academic_year_id=self.year_one.id,
            academic_year_level_id=self.level_one.id,
            academic_year_class_id=class_two.id,
            status="active",
            academic_outcome="pending",
            enrollment_source="manual",
        )
        action = BehaviorAction(
            category=self.positive,
            name="Class participation",
            level_number=3,
            points=3,
            frequency="ad_hoc",
            behavior_type="selection",
        )
        first_choice = BehaviorActionChoice(action=action, label="Wada-shaqayn", points=1)
        second_choice = BehaviorActionChoice(action=action, label="Diyaar-garow", points=2)
        db.session.add_all([enrollment_three, action, first_choice, second_choice])
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True

        page = client.get(
            f"/admin/behavior/events/bulk?config_id={self.config_one.id}"
            f"&session_id={self.session_a.id}"
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn("Behavior Three", page.get_data(as_text=True))
        self.assertIn("dib-u-eegis arday kasta", page.get_data(as_text=True))
        self.assertIn("bulkActionCatalog", page.get_data(as_text=True))
        self.assertIn("control.name = `student_${field}_${id}`;", page.get_data(as_text=True))
        self.assertIn("U dabaq dhacdo guud", page.get_data(as_text=True))
        self.assertIn("bulkApplyDefaults", page.get_data(as_text=True))
        self.assertIn("Ku dabaq kuwa la xushay", page.get_data(as_text=True))

        data = {
            "config_id": str(self.config_one.id),
            "year_id": str(self.year_one.id),
            "behavior_session_id": str(self.session_a.id),
            "student_enrollment_ids": [str(self.enrollment_one.id), str(enrollment_three.id)],
            "behavior_category_id": str(self.positive.id),
            "behavior_subcategory_id": "",
            "behavior_action_id": str(action.id),
            "direction": "positive",
            "behavior_action_choice_ids": [str(first_choice.id), str(second_choice.id)],
            "occurred_at": "2026-08-29T12:34",
            "idempotency_key": "bulk-route-test",
        }
        response = client.post("/admin/behavior/events/bulk", data=data)
        self.assertEqual(response.status_code, 302)
        success_page = client.get(response.headers["Location"])
        self.assertEqual(success_page.status_code, 200)
        self.assertIn('behavior-bulk-notice--success', success_page.get_data(as_text=True))
        self.assertIn("2 arday", success_page.get_data(as_text=True))
        events = BehaviorEvent.query.filter(
            BehaviorEvent.idempotency_key.in_([
                f"bulk:bulk-route-test:{self.enrollment_one.id}",
                f"bulk:bulk-route-test:{enrollment_three.id}",
            ])
        ).order_by(BehaviorEvent.student_enrollment_id).all()
        self.assertEqual(len(events), 2)
        self.assertEqual({event.response_type_snapshot for event in events}, {"checkboxes"})
        self.assertEqual({event.response_points for event in events}, {Decimal("3.000")})
        self.assertEqual({event.student_enrollment_id for event in events}, {self.enrollment_one.id, enrollment_three.id})

        replay = client.post("/admin/behavior/events/bulk", data=data)
        self.assertEqual(replay.status_code, 302)
        replay_page = client.get(replay.headers["Location"])
        self.assertIn('behavior-bulk-notice--info', replay_page.get_data(as_text=True))
        self.assertIn("hore u jiray", replay_page.get_data(as_text=True))
        self.assertEqual(
            BehaviorEvent.query.filter(BehaviorEvent.idempotency_key.in_([
                f"bulk:bulk-route-test:{self.enrollment_one.id}",
                f"bulk:bulk-route-test:{enrollment_three.id}",
            ])).count(),
            2,
        )

    def test_bulk_route_rejects_out_of_scope_student_without_partial_write(self):
        other_class = AcademicYearClass(name="1Y", academic_year_level=self.level_two)
        other_student = Student(student_code="BHV-C-OTHER", full_name="Other Year Student", is_active=True)
        db.session.add_all([other_class, other_student])
        db.session.flush()
        other_enrollment = StudentEnrollment(
            student_id=other_student.id,
            academic_year_id=self.year_two.id,
            academic_year_level_id=self.level_two.id,
            academic_year_class_id=other_class.id,
            status="active",
            academic_outcome="pending",
            enrollment_source="manual",
        )
        db.session.add(other_enrollment)
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True
        response = client.post(
            "/admin/behavior/events/bulk",
            data={
                "config_id": str(self.config_one.id),
                "year_id": str(self.year_one.id),
                "behavior_session_id": str(self.session_a.id),
                "student_enrollment_ids": [str(self.enrollment_one.id), str(other_enrollment.id)],
                "behavior_category_id": str(self.positive.id),
                "behavior_action_id": str(self.positive_action.id),
                "direction": "positive",
                "occurred_at": "2026-08-29T12:34",
                "idempotency_key": "bulk-invalid-scope",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("kuma jiraan sannadka", response.get_data(as_text=True))
        self.assertEqual(BehaviorEvent.query.filter(
            BehaviorEvent.idempotency_key.like("bulk:bulk-invalid-scope:%")
        ).count(), 0)

    def test_bulk_route_records_per_student_action_and_response(self):
        selection_action = BehaviorAction(
            category=self.positive,
            name="Team habits",
            level_number=1,
            points=4,
            frequency="ad_hoc",
            behavior_type="selection",
        )
        first_selection = BehaviorActionChoice(action=selection_action, label="Prepared", points=1)
        second_selection = BehaviorActionChoice(action=selection_action, label="Collaborated", points=2)
        choice_action = BehaviorAction(
            category=self.negative,
            name="Team contribution",
            level_number=1,
            points=3,
            frequency="ad_hoc",
            behavior_type="choice",
            response_required=True,
        )
        choice = BehaviorActionChoice(action=choice_action, label="Helped a classmate", points=2)
        db.session.add_all([selection_action, first_selection, second_selection, choice_action, choice])
        db.session.commit()

        client = self.app.test_client()
        self._login(self.admin)
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True
        response = client.post("/admin/behavior/events/bulk", data={
            "year_id": str(self.year_one.id),
            "config_id": str(self.config_one.id),
            "behavior_session_id": str(self.session_a.id),
            "per_student_review": "1",
            "student_enrollment_ids": [str(self.enrollment_one.id), str(self.enrollment_two.id)],
            f"student_category_{self.enrollment_one.id}": str(self.positive.id),
            f"student_subcategory_{self.enrollment_one.id}": "",
            f"student_action_{self.enrollment_one.id}": str(selection_action.id),
            f"student_choices_{self.enrollment_one.id}": [str(first_selection.id), str(second_selection.id)],
            f"student_category_{self.enrollment_two.id}": str(self.negative.id),
            f"student_subcategory_{self.enrollment_two.id}": "",
            f"student_action_{self.enrollment_two.id}": str(choice_action.id),
            f"student_choice_{self.enrollment_two.id}": str(choice.id),
            "occurred_at": "2026-08-30T12:34",
            "idempotency_key": "bulk-individual-action-test",
        })
        self.assertEqual(response.status_code, 302)
        events = BehaviorEvent.query.filter(
            BehaviorEvent.idempotency_key.in_([
                f"bulk:bulk-individual-action-test:{self.enrollment_one.id}",
                f"bulk:bulk-individual-action-test:{self.enrollment_two.id}",
            ])
        ).order_by(BehaviorEvent.student_enrollment_id).all()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].behavior_action_id, selection_action.id)
        self.assertEqual(events[0].behavior_category_id, self.positive.id)
        self.assertEqual(events[0].response_type_snapshot, "checkboxes")
        self.assertEqual(events[0].response_points, Decimal("3.000"))
        self.assertEqual([item["id"] for item in json.loads(events[0].response_snapshot)["selected_options"]], [first_selection.id, second_selection.id])
        self.assertEqual(events[1].behavior_action_id, choice_action.id)
        self.assertEqual(events[1].behavior_category_id, self.negative.id)
        self.assertEqual(events[1].response_type_snapshot, "multiple_choice")
        self.assertEqual(events[1].behavior_action_choice_id, choice.id)
        self.assertEqual(events[1].response_points, Decimal("2.000"))
        duplicate_check = client.post("/admin/behavior/events/bulk/check", json={
            "year_id": self.year_one.id,
            "config_id": self.config_one.id,
            "session_id": self.session_a.id,
            "occurred_at": "2026-08-30T15:00",
            "entries": [
                {"enrollment_id": self.enrollment_one.id, "category_id": self.positive.id, "action_id": selection_action.id},
                {"enrollment_id": self.enrollment_two.id, "category_id": self.negative.id, "action_id": choice_action.id},
            ],
        })
        self.assertEqual(duplicate_check.status_code, 200)
        self.assertEqual(duplicate_check.json["duplicate_enrollment_ids"], [self.enrollment_one.id, self.enrollment_two.id])

    def test_bulk_individual_invalid_response_rolls_back_every_student(self):
        choice_action = BehaviorAction(
            category=self.positive,
            name="Team contribution",
            level_number=1,
            points=3,
            frequency="ad_hoc",
            behavior_type="choice",
            response_required=True,
        )
        valid_choice = BehaviorActionChoice(action=choice_action, label="Helped", points=2)
        unrelated_choice = BehaviorActionChoice(action=self.positive_action, label="Unrelated", points=1)
        db.session.add_all([choice_action, valid_choice, unrelated_choice])
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True
        response = client.post("/admin/behavior/events/bulk", data={
            "year_id": str(self.year_one.id),
            "config_id": str(self.config_one.id),
            "behavior_session_id": str(self.session_a.id),
            "per_student_review": "1",
            "student_enrollment_ids": [str(self.enrollment_one.id), str(self.enrollment_two.id)],
            f"student_category_{self.enrollment_one.id}": str(self.positive.id),
            f"student_subcategory_{self.enrollment_one.id}": "",
            f"student_action_{self.enrollment_one.id}": str(self.positive_action.id),
            f"student_category_{self.enrollment_two.id}": str(self.positive.id),
            f"student_subcategory_{self.enrollment_two.id}": "",
            f"student_action_{self.enrollment_two.id}": str(choice_action.id),
            f"student_choice_{self.enrollment_two.id}": str(unrelated_choice.id),
            "occurred_at": "2026-08-30T12:34",
            "idempotency_key": "bulk-individual-invalid-option",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("outside the selected action", response.get_data(as_text=True))
        self.assertEqual(BehaviorEvent.query.filter(
            BehaviorEvent.idempotency_key.like("bulk:bulk-individual-invalid-option:%")
        ).count(), 0)

    def test_bulk_duplicate_marker_and_server_reject_same_event_on_same_date(self):
        from urllib.parse import urlencode

        occurred_at = datetime(2026, 8, 29, 12, 34)
        record_event(
            self.config_one,
            self.enrollment_one,
            self.session_a,
            self.positive,
            self.positive_action,
            occurred_at=occurred_at,
            idempotency_key="bulk-duplicate-original",
        )
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True
        check = client.get("/admin/behavior/events/bulk/check?" + urlencode({
            "year_id": self.year_one.id,
            "config_id": self.config_one.id,
            "session_id": self.session_a.id,
            "category_id": self.positive.id,
            "action_id": self.positive_action.id,
            "occurred_at": "2026-08-29T12:34",
        }))
        self.assertEqual(check.status_code, 200)
        self.assertEqual(check.json["duplicate_enrollment_ids"], [self.enrollment_one.id])

        blocked = client.post("/admin/behavior/events/bulk", data={
            "year_id": str(self.year_one.id),
            "config_id": str(self.config_one.id),
            "behavior_session_id": str(self.session_a.id),
            "student_enrollment_ids": [str(self.enrollment_one.id)],
            "behavior_category_id": str(self.positive.id),
            "behavior_action_id": str(self.positive_action.id),
            "direction": "positive",
            "occurred_at": "2026-08-29T12:34",
            "idempotency_key": "bulk-duplicate-blocked",
        })
        self.assertEqual(blocked.status_code, 200)
        self.assertIn("hore ayaa loogu diiwaangeliyey", blocked.get_data(as_text=True))
        self.assertIsNone(BehaviorEvent.query.filter_by(
            idempotency_key=f"bulk:bulk-duplicate-blocked:{self.enrollment_one.id}"
        ).first())

        next_day = client.post("/admin/behavior/events/bulk", data={
            "year_id": str(self.year_one.id),
            "config_id": str(self.config_one.id),
            "behavior_session_id": str(self.session_a.id),
            "student_enrollment_ids": [str(self.enrollment_one.id)],
            "behavior_category_id": str(self.positive.id),
            "behavior_action_id": str(self.positive_action.id),
            "direction": "positive",
            "occurred_at": "2026-08-30T12:34",
            "idempotency_key": "bulk-next-day-allowed",
        })
        self.assertEqual(next_day.status_code, 302)
        self.assertIsNotNone(BehaviorEvent.query.filter_by(
            idempotency_key=f"bulk:bulk-next-day-allowed:{self.enrollment_one.id}"
        ).first())

    def test_bulk_choice_action_allows_a_different_option_but_blocks_the_same_option(self):
        choice_action = BehaviorAction(
            category=self.positive,
            name="Wednesday participation",
            level_number=1,
            points=5,
            frequency="ad_hoc",
            behavior_type="choice",
        )
        choice_a = BehaviorActionChoice(action=choice_action, label="Prepared", points=2)
        choice_b = BehaviorActionChoice(action=choice_action, label="Presented", points=3)
        db.session.add_all([choice_action, choice_a, choice_b])
        db.session.commit()

        occurred_at = datetime(2026, 8, 29, 12, 34)
        record_event(
            self.config_one,
            self.enrollment_one,
            self.session_a,
            self.positive,
            choice_action,
            occurred_at=occurred_at,
            choices=[choice_a],
            idempotency_key="bulk-choice-first",
        )
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True

        base_payload = {
            "year_id": self.year_one.id,
            "config_id": self.config_one.id,
            "session_id": self.session_a.id,
            "occurred_at": "2026-08-29T12:34",
            "entries": [{
                "enrollment_id": self.enrollment_one.id,
                "category_id": self.positive.id,
                "action_id": choice_action.id,
            }],
        }
        same_choice = dict(base_payload)
        same_choice["entries"] = [{**base_payload["entries"][0], "choice_id": choice_a.id}]
        response = client.post("/admin/behavior/events/bulk/check", json=same_choice)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["duplicate_enrollment_ids"], [self.enrollment_one.id])

        different_choice = dict(base_payload)
        different_choice["entries"] = [{**base_payload["entries"][0], "choice_id": choice_b.id}]
        response = client.post("/admin/behavior/events/bulk/check", json=different_choice)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["duplicate_enrollment_ids"], [])

        response = client.post("/admin/behavior/events/bulk", data={
            "year_id": str(self.year_one.id),
            "config_id": str(self.config_one.id),
            "behavior_session_id": str(self.session_a.id),
            "per_student_review": "1",
            "student_enrollment_ids": [str(self.enrollment_one.id)],
            f"student_category_{self.enrollment_one.id}": str(self.positive.id),
            f"student_subcategory_{self.enrollment_one.id}": "",
            f"student_action_{self.enrollment_one.id}": str(choice_action.id),
            f"student_choice_{self.enrollment_one.id}": str(choice_b.id),
            "occurred_at": "2026-08-29T12:34",
            "idempotency_key": "bulk-choice-second",
        })
        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(BehaviorEvent.query.filter_by(
            idempotency_key=f"bulk:bulk-choice-second:{self.enrollment_one.id}"
        ).first())

    def test_single_student_route_rejects_same_action_duplicate_on_same_date(self):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True
        form = client.get(
            f"/admin/behavior/students?config_id={self.config_one.id}"
            f"&session_id={self.session_a.id}"
        )
        self.assertEqual(form.status_code, 200)
        self.assertIn('id="behaviorDialogDuplicateWarning"', form.get_data(as_text=True))

        record_event(
            self.config_one,
            self.enrollment_one,
            self.session_a,
            self.positive,
            self.positive_action,
            occurred_at=datetime(2026, 8, 29, 12, 34),
            idempotency_key="single-duplicate-original",
        )
        db.session.commit()

        from urllib.parse import urlencode
        check = client.get("/admin/behavior/events/bulk/check?" + urlencode({
            "year_id": self.year_one.id,
            "config_id": self.config_one.id,
            "session_id": self.session_a.id,
            "category_id": self.positive.id,
            "action_id": self.positive_action.id,
            "enrollment_id": self.enrollment_one.id,
            "occurred_at": "2026-08-29T12:34",
        }))
        self.assertEqual(check.status_code, 200)
        self.assertEqual(check.json["duplicate_enrollment_ids"], [self.enrollment_one.id])
        different_action = client.get("/admin/behavior/events/bulk/check?" + urlencode({
            "year_id": self.year_one.id,
            "config_id": self.config_one.id,
            "session_id": self.session_a.id,
            "category_id": self.positive.id,
            "action_id": self.subcategory_action.id,
            "enrollment_id": self.enrollment_one.id,
            "occurred_at": "2026-08-30T12:34",
        }))
        self.assertEqual(different_action.status_code, 200)
        self.assertEqual(different_action.json["duplicate_enrollment_ids"], [])
        self.assertEqual(different_action.json["recorded_enrollment_ids"], [self.enrollment_one.id])
        self.assertEqual(different_action.json["recorded_count"], 1)

        response = client.post(
            f"/admin/behavior/students?config_id={self.config_one.id}",
            data={
                "config_id": str(self.config_one.id),
                "student_enrollment_id": str(self.enrollment_one.id),
                "behavior_session_id": str(self.session_a.id),
                "behavior_category_id": str(self.positive.id),
                "behavior_subcategory_id": "",
                "behavior_action_id": str(self.positive_action.id),
                "direction": "positive",
                "occurred_at": "2026-08-29T12:34",
                "idempotency_key": "single-duplicate-blocked",
            },
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("hore ayaa loogu diiwaangeliyey", response.get_data(as_text=True))
        self.assertIsNone(BehaviorEvent.query.filter_by(
            idempotency_key="single-duplicate-blocked"
        ).first())
        self.assertEqual(BehaviorEvent.query.filter_by(
            idempotency_key="single-duplicate-original"
        ).count(), 1)

    def test_bulk_capacity_error_rolls_back_events_for_every_selected_student(self):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True
        from app.behavior_service import record_event as service_record_event
        from unittest.mock import patch

        calls = 0

        def fail_second_record(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise BehaviorValidationError("Simulated second-student validation failure")
            return service_record_event(*args, **kwargs)

        with patch("app.routes_behavior.record_event", side_effect=fail_second_record):
            response = client.post("/admin/behavior/events/bulk", data={
                "year_id": str(self.year_one.id),
                "config_id": str(self.config_one.id),
                "behavior_session_id": str(self.session_a.id),
                "student_enrollment_ids": [str(self.enrollment_one.id), str(self.enrollment_two.id)],
                "behavior_category_id": str(self.positive.id),
                "behavior_action_id": str(self.positive_action.id),
                "direction": "positive",
                "occurred_at": "2026-08-30T12:34",
                "idempotency_key": "bulk-capacity-atomic",
            })
        self.assertEqual(response.status_code, 200)
        self.assertIn('behavior-bulk-notice--error', response.get_data(as_text=True))
        self.assertIn("Diiwaangelintu way fashilantay", response.get_data(as_text=True))
        self.assertEqual(BehaviorEvent.query.filter(
            BehaviorEvent.idempotency_key.like("bulk:bulk-capacity-atomic:%")
        ).count(), 0)
        self.assertEqual(calls, 2)

    def test_subcategory_is_constrained_and_visible_across_event_surfaces(self):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True

        form = client.get(
            f"/admin/behavior/students?config_id={self.config_one.id}"
            f"&session_id={self.session_a.id}"
        )
        self.assertEqual(form.status_code, 200)
        form_body = form.get_data(as_text=True)
        self.assertIn('id="behaviorDialogSubcategory"', form_body)
        self.assertIn('data-subcategory="%s"' % self.positive_subcategory.id, form_body)
        self.assertIn("Respectful Conduct", form_body)

        invalid = client.post(
            f"/admin/behavior/students?config_id={self.config_one.id}",
            data={
                "config_id": str(self.config_one.id),
                "student_enrollment_id": str(self.enrollment_one.id),
                "behavior_session_id": str(self.session_a.id),
                "behavior_category_id": str(self.positive.id),
                "behavior_subcategory_id": "",
                "behavior_action_id": str(self.subcategory_action.id),
                "direction": "positive",
                "occurred_at": "2026-08-29T12:34",
                "idempotency_key": "subcategory-invalid-1",
            },
            follow_redirects=True,
        )
        self.assertIn("Sub-category does not match", invalid.get_data(as_text=True))
        self.assertIsNone(BehaviorEvent.query.filter_by(idempotency_key="subcategory-invalid-1").first())

        valid = client.post(
            f"/admin/behavior/students?config_id={self.config_one.id}",
            data={
                "config_id": str(self.config_one.id),
                "student_enrollment_id": str(self.enrollment_one.id),
                "behavior_session_id": str(self.session_a.id),
                "behavior_category_id": str(self.positive.id),
                "behavior_subcategory_id": str(self.positive_subcategory.id),
                "behavior_action_id": str(self.subcategory_action.id),
                "direction": "positive",
                "occurred_at": "2026-08-29T12:34",
                "notes": "Sub-category route coverage",
                "idempotency_key": "subcategory-valid-1",
            },
            follow_redirects=False,
        )
        self.assertEqual(valid.status_code, 302)
        event = BehaviorEvent.query.filter_by(idempotency_key="subcategory-valid-1").one()
        self.assertEqual(event.subcategory_name_snapshot, "Respectful Conduct")

        checks = [
            client.get(f"/admin/behavior/events?config_id={self.config_one.id}"),
            client.get(f"/admin/behavior/history?config_id={self.config_one.id}"),
            client.get(
                f"/admin/behavior/students/{self.enrollment_one.id}"
                f"?config_id={self.config_one.id}&session_id={self.session_a.id}"
            ),
            client.get(f"/admin/behavior/events/{event.id}"),
        ]
        for response in checks:
            self.assertEqual(response.status_code, 200)
            self.assertIn("Respectful Conduct", response.get_data(as_text=True))

        timeline_body = checks[2].get_data(as_text=True)
        self.assertIn('class="behavior-back-card"', timeline_body)
        self.assertIn("Dib-u-noqo", timeline_body)
        self.assertIn(
            f'href="/admin/behavior/students?config_id={self.config_one.id}'
            f'&amp;session_id={self.session_a.id}',
            timeline_body,
        )

        snapshot_body = checks[3].get_data(as_text=True)
        self.assertIn('class="behavior-back-card"', snapshot_body)
        self.assertIn("Dib-u-noqo", snapshot_body)
        self.assertIn(
            f'href="/admin/behavior/students/{self.enrollment_one.id}'
            f'?config_id={self.config_one.id}&amp;session_id={self.session_a.id}"',
            snapshot_body,
        )

    def test_bulk_recorded_marker_uses_revised_scoring_period(self):
        record_event(
            self.config_one,
            self.enrollment_one,
            self.session_a,
            self.positive,
            self.positive_action,
            occurred_at=datetime(2026, 8, 29, 12, 34),
            idempotency_key="bulk-history-outside-revised-period",
        )
        self.session_a.period_start_date = date(2026, 8, 30)
        self.session_a.period_end_date = date(2026, 8, 31)
        db.session.flush()
        record_event(
            self.config_one,
            self.enrollment_two,
            self.session_a,
            self.positive,
            self.positive_action,
            occurred_at=datetime(2026, 8, 30, 12, 34),
            idempotency_key="bulk-history-inside-revised-period",
        )
        db.session.commit()

        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(self.admin.id)
            session["_fresh"] = True
        page = client.get(
            f"/admin/behavior/events/bulk?year_id={self.year_one.id}"
            f"&config_id={self.config_one.id}&session_id={self.session_a.id}"
        )
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn(
            f'data-any-recorded="false" data-recorded="false" data-enrollment="{self.enrollment_one.id}"',
            html,
        )
        self.assertIn(
            f'data-any-recorded="true" data-recorded="true" data-enrollment="{self.enrollment_two.id}"',
            html,
        )

        check = client.post("/admin/behavior/events/bulk/check", json={
            "year_id": self.year_one.id,
            "config_id": self.config_one.id,
            "session_id": self.session_a.id,
            "occurred_at": "2026-08-31T12:34",
            "entries": [
                {"enrollment_id": self.enrollment_one.id, "category_id": self.positive.id, "action_id": self.positive_action.id},
                {"enrollment_id": self.enrollment_two.id, "category_id": self.positive.id, "action_id": self.positive_action.id},
            ],
        })
        self.assertEqual(check.status_code, 200)
        self.assertEqual(check.json["recorded_enrollment_ids"], [self.enrollment_two.id])


if __name__ == "__main__":
    unittest.main()
