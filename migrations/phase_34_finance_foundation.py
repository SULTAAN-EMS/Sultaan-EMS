"""Create the tenant-ready finance and accounting foundation."""

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import FinanceAccount, FinanceJournal, FinanceJournalLine, FinancePeriod, School, SchoolMembership, Setting, User


VERSION = "phase_34_finance_foundation_v1"
FINANCE_TABLES = (
    School.__table__,
    SchoolMembership.__table__,
    FinancePeriod.__table__,
    FinanceAccount.__table__,
    FinanceJournal.__table__,
    FinanceJournalLine.__table__,
)


def _slug(value):
    value = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return value or "school"


def _school_seed_name():
    configured = db.session.get(Setting, "school_name")
    return (configured.value or "Taysiir International Schools").strip()


def _seed_initial_school():
    school = School.query.order_by(School.id.asc()).first()
    if not school:
        name = _school_seed_name()
        base_slug = _slug(name)
        slug = base_slug
        suffix = 2
        while School.query.filter_by(slug=slug).first():
            slug = f"{base_slug}-{suffix}"
            suffix += 1
        school = School(
            name=name,
            slug=slug,
            code="TIS",
            timezone="Africa/Mogadishu",
            default_currency="USD",
            is_active=True,
        )
        db.session.add(school)
        db.session.flush()

    for user in User.query.filter_by(role="super_admin", is_active=True).all():
        membership = SchoolMembership.query.filter_by(school_id=school.id, user_id=user.id).first()
        if not membership:
            db.session.add(SchoolMembership(
                school_id=school.id,
                user_id=user.id,
                role="platform_owner",
                is_active=True,
            ))
    return school


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.exec_driver_sql(
                    "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                    (VERSION,),
                )
            db.metadata.create_all(connection, tables=list(FINANCE_TABLES), checkfirst=True)
            connection.exec_driver_sql(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            )
            if connection.dialect.name == "sqlite":
                statement = (
                    "INSERT OR IGNORE INTO schema_migrations (version, applied_at) "
                    "VALUES (?, CURRENT_TIMESTAMP)"
                )
                connection.exec_driver_sql(statement, (VERSION,))
            elif connection.dialect.name == "postgresql":
                connection.exec_driver_sql(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (%s, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (version) DO NOTHING",
                    (VERSION,),
                )
            else:
                connection.exec_driver_sql(
                    "INSERT IGNORE INTO schema_migrations (version, applied_at) "
                    "VALUES (%s, CURRENT_TIMESTAMP)",
                    (VERSION,),
                )

        school = _seed_initial_school()
        db.session.commit()
        return {"status": "applied", "version": VERSION, "school_id": school.id}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"{VERSION}: {result['status']} (school_id={result['school_id']})")


if __name__ == "__main__":
    main()
