"""Add school branding overrides and public portal tenant routing."""

import argparse
import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import School, SchoolSetting, Setting


VERSION = "phase_41_school_settings_public_routing_v1"
BRANDING_KEYS = (
    "school_name",
    "school_name_so",
    "school_name_ar",
    "school_address",
    "school_phone",
    "school_email",
    "school_website",
    "school_motto",
    "school_footer",
    "logo_path",
    "admin_logo_path",
    "dashboard_title",
    "dashboard_subtitle",
    "primary_color",
    "secondary_color",
    "sidebar_color",
)


def _add_public_domain_column(connection):
    inspector = inspect(connection)
    columns = {column["name"] for column in inspector.get_columns("schools")}
    if "public_domain" in columns:
        return
    if connection.dialect.name == "mysql":
        connection.exec_driver_sql("ALTER TABLE schools ADD COLUMN public_domain VARCHAR(255) NULL")
    else:
        connection.exec_driver_sql("ALTER TABLE schools ADD COLUMN public_domain VARCHAR(255)")


def _seed_branding_overrides():
    global_values = {
        row.key: row.value
        for row in Setting.query.filter(Setting.key.in_(BRANDING_KEYS)).all()
    }
    schools = School.query.order_by(School.id.asc()).all()
    legacy_school_id = schools[0].id if schools else None
    for school in schools:
        values = dict(global_values)
        # The first school is the legacy single-school tenant. Every later
        # school starts with its own identity instead of inheriting Taysiir's.
        if school.id != legacy_school_id:
            values["school_name"] = school.name
            values["school_name_so"] = school.name
        else:
            values.setdefault("school_name", school.name)
            values.setdefault("school_name_so", school.name)
        for key, value in values.items():
            existing = SchoolSetting.query.filter_by(school_id=school.id, key=key).first()
            if existing is None:
                db.session.add(SchoolSetting(school_id=school.id, key=key, value=value))
    db.session.commit()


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
            _add_public_domain_column(connection)
            SchoolSetting.__table__.create(bind=connection, checkfirst=True)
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
        _seed_branding_overrides()
        return {"status": "applied", "version": VERSION}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']}")


if __name__ == "__main__":
    main()
