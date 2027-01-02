import unittest

from app import create_app, db
from app.models import AcademicYear, Setting, Student, StudentPortalAccount, User


class TestStudentPortalAccount(unittest.TestCase):
    class TestConfig:
        TESTING = True
        SECRET_KEY = "student-portal-account-test"
        WTF_CSRF_ENABLED = False
        SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
        SQLALCHEMY_TRACK_MODIFICATIONS = False
        AUTO_INIT_DB = False

    def setUp(self):
        self.app = create_app(self.TestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()

        admin = User(username="account-admin", full_name="Account Admin", role="super_admin")
        admin.set_password("AdminPass123")
        year = AcademicYear(name="2026-2027", is_current=True)
        student = Student(
            student_code="TIS-ACCOUNT-01",
            full_name="Account Student",
            mother_name="Account Mother",
            is_active=True,
        )
        other_student = Student(
            student_code="TIS-ACCOUNT-02",
            full_name="Other Student",
            mother_name="Other Mother",
            is_active=True,
        )
        db.session.add_all([admin, year, student, other_student])
        db.session.flush()
        student.academic_year_id = year.id
        other_student.academic_year_id = year.id
        db.session.add(Setting(key="student_portal_access_codes_enabled", value="on"))
        db.session.commit()
        self.student = student
        self.other_student = other_student
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()

    def login_admin(self):
        response = self.client.post(
            "/admin/login",
            data={"username": "account-admin", "password": "AdminPass123"},
        )
        self.assertEqual(response.status_code, 302)

    def test_account_is_bound_to_one_student_and_opens_existing_portal(self):
        self.login_admin()

        created = self.client.post(
            "/admin/student-portal-accounts",
            data={
                "account_name": "Waalidka Account",
                "username": "tisaccount01",
                "password": "Pass1234",
                "password_confirm": "Pass1234",
            },
        )
        self.assertEqual(created.status_code, 200)
        self.assertIn("tisaccount01", created.get_data(as_text=True))
        self.assertEqual(StudentPortalAccount.query.count(), 1)

        searched = self.client.get("/admin/student-portal-accounts?q=tisaccount01")
        self.assertEqual(searched.status_code, 200)
        self.assertIn("tisaccount01", searched.get_data(as_text=True))

        login = self.client.post(
            "/student-account/login",
            data={"username": "tisaccount01", "password": "Pass1234"},
        )
        self.assertEqual(login.status_code, 302)
        self.assertIn("/student-account/select", login.headers["Location"])

        selector = self.client.get(login.headers["Location"])
        self.assertEqual(selector.status_code, 200)
        self.assertIn("Account Student", selector.get_data(as_text=True))

        selected = self.client.post(
            "/student-account/select",
            data={"student_id": self.student.id},
        )
        self.assertEqual(selected.status_code, 302)
        self.assertIn("/result?student_id=TIS-ACCOUNT-01", selected.headers["Location"])

        portal = self.client.get(selected.headers["Location"])
        self.assertEqual(portal.status_code, 200)
        body = portal.get_data(as_text=True)
        self.assertIn("Portalka ardayga", body)
        self.assertIn("Account Student", body)

        other = self.client.get("/result?student_id=TIS-ACCOUNT-02")
        self.assertEqual(other.status_code, 302)
        self.assertIn("/student-account/select", other.headers["Location"])

        logout = self.client.post("/student-account/logout")
        self.assertEqual(logout.status_code, 302)
        self.assertIn("/student-account/login", logout.headers["Location"])


if __name__ == "__main__":
    unittest.main()
