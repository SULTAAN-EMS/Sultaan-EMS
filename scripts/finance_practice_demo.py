"""Run an isolated finance-training copy of the local Flask application."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import Config


DEMO_DB = Path(__import__("tempfile").gettempdir()) / "sultaan_finance_practice_20261112.sqlite3"


class PracticeConfig(Config):
    SECRET_KEY = "local-training-only-2026-11-12"
    SQLALCHEMY_DATABASE_URI = f"sqlite:///{DEMO_DB.as_posix()}"
    AUTO_INIT_DB = True
    TESTING = False


from app import create_app, db
from app.models import School, Student, User


app = create_app(PracticeConfig)

with app.app_context():
    admin = User.query.filter_by(username="practice-owner").first()
    if not admin:
        admin = User(
            username="practice-owner",
            full_name="Maamule Tababar",
            role="super_admin",
            is_active=True,
        )
        admin.set_password("Practice2026!")
        db.session.add(admin)

    school = School.query.filter_by(slug="tis-finance-practice").first()
    if not school:
        school = School(
            name="TIS · Deegaanka Tababarka",
            slug="tis-finance-practice",
            code="TIS-PRACTICE",
            timezone="Africa/Mogadishu",
            default_currency="USD",
            is_active=True,
        )
        db.session.add(school)

    student = Student.query.filter_by(student_code="PRACTICE-001").first()
    if not student:
        student = Student(
            student_code="PRACTICE-001",
            full_name="Arday Tijaabo Maaliyadeed",
            mother_name="Tijaabo keliya",
            is_active=True,
        )
        db.session.add(student)

    db.session.commit()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5002, debug=False, threaded=True)
