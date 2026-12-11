"""Create the multi-school foundation and seed the existing school safely."""

import argparse
import os
import re
import sys

from sqlalchemy import text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import School, SchoolMembership, Setting, User


VERSION = "phase_39_multi_school_foundation_v1"


def _slug(value):
    value = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return value or "school"


def _configured_school_name():
    setting = db.session.get(Setting, "school_name_so") or db.session.get(Setting, "school_name")
    return (setting.value if setting and setting.value else "Dugsiyada Caalamiga ah ee Taysiir").strip()


def _ensure_initial_school():
    school = School.query.order_by(School.id.asc()).first()
    if school is None:
        name = _configured_school_name()
        base_slug = _slug(name)
        slug = base_slug
        suffix = 2
        while School.query.filter_by(slug=slug).first():
            slug = f"{base_slug}-{suffix}"
            suffix += 1
        code = "TIS"
        while School.query.filter_by(code=code).first():
            code = f"TIS-{suffix}"
            suffix += 1
        school = School(
            name=name,
            slug=slug,
            code=code,
            timezone="Africa/Mogadishu",
            default_currency="USD",
            is_active=True,
        )
        db.session.add(school)
        db.session.flush()

    role_by_user_role = {"super_admin": "platform_owner", "admin": "school_admin", "staff": "school_admin"}
    users = User.query.filter(User.is_active.is_(True), User.role.in_(tuple(role_by_user_role))).all()
    for user in users:
        membership = SchoolMembership.query.filter_by(school_id=school.id, user_id=user.id).first()
        if membership is None:
            db.session.add(SchoolMembership(
                school_id=school.id,
                user_id=user.id,
                role=role_by_user_role[user.role],
                is_active=True,
            ))
    return school


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text(
                    "SELECT pg_advisory_xact_lock(hashtext(:lock_name)::bigint)"
                ), {"lock_name": VERSION})
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
            School.__table__.create(bind=connection, checkfirst=True)
            SchoolMembership.__table__.create(bind=connection, checkfirst=True)
            if connection.dialect.name == "sqlite":
                statement = (
                    "INSERT OR IGNORE INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP)"
                )
            else:
                statement = (
                    "INSERT INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
                )
            connection.execute(text(statement), {"version": VERSION})

        school = _ensure_initial_school()
        db.session.commit()
        return {"status": "applied", "version": VERSION, "school_id": school.id}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} (school_id={result['school_id']})")


if __name__ == "__main__":
    main()
