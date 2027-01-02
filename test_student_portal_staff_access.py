import unittest

from werkzeug.security import generate_password_hash

from app import create_app, db
from app.models import AcademicYear, Setting, Student, StudentPortalAccessCode, User


class TestStudentPortalStaffAccess(unittest.TestCase):
    class TestConfig:
        TESTING = True
        SECRET_KEY = "staff-portal-access-test"
        WTF_CSRF_ENABLED = False
        SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
        SQLALCHEMY_TRACK_MODIFICATIONS = False
        AUTO_INIT_DB = False

    def setUp(self):
        self.app = create_app(self.TestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

        admin = User(username="staff-admin", full_name="School Admin", role="super_admin")
        admin.set_password("AdminPass123")
        year = AcademicYear(name="2026-2027", is_current=True)
        student = Student(
            student_code="TIS-STAFF-01",
            full_name="Student Staff View",
            mother_name="Student Mother",
            academic_year_id=1,
            is_active=True,
        )
        db.session.add_all([admin, year])
        db.session.flush()
        student.academic_year_id = year.id
        db.session.add(student)
        db.session.flush()
        db.session.add(Setting(key="student_portal_access_codes_enabled", value="on"))
        db.session.add(StudentPortalAccessCode(
            student_id=student.id,
            code_value="ABCD",
            code_hash=generate_password_hash("ABCD"),
            status="approved",
            is_active=True,
        ))
        db.session.commit()
        self.student = student
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()

    def login(self):
        response = self.client.post(
            "/admin/login",
            data={"username": "staff-admin", "password": "AdminPass123"},
        )
        self.assertEqual(response.status_code, 302)

    def test_admin_can_open_one_time_read_only_student_portal_view(self):
        self.login()

        listing = self.client.get("/admin/student-portal-access?q=STAFF-01")
        self.assertEqual(listing.status_code, 200)
        self.assertIn("Student Staff View", listing.get_data(as_text=True))

        issued = self.client.post(
            f"/admin/student-portal-access/{self.student.id}/open",
        )
        self.assertEqual(issued.status_code, 302)
        bridge_url = issued.headers["Location"]
        self.assertIn("/student-portal/access/", bridge_url)

        bridge = self.client.get(bridge_url)
        self.assertEqual(bridge.status_code, 302)
        self.assertIn("/result?student_id=TIS-STAFF-01", bridge.headers["Location"])

        portal = self.client.get(bridge.headers["Location"])
        self.assertEqual(portal.status_code, 200)
        body = portal.get_data(as_text=True)
        self.assertIn("Aragtida maamulka", body)
        self.assertIn("Akhris-keliya", body)
        self.assertNotIn("Tallaabada-labaad ee Xaqiijinta", body)

        replay = self.client.get(bridge_url)
        self.assertEqual(replay.status_code, 403)

        ended = self.client.post("/student-portal/access/exit")
        self.assertEqual(ended.status_code, 302)
        locked_again = self.client.get("/result?student_id=TIS-STAFF-01")
        self.assertIn("Tallaabada-labaad ee Xaqiijinta", locked_again.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
