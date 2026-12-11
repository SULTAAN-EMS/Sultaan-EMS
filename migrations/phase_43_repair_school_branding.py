"""Repair branding rows copied from the legacy single-school settings."""

import argparse
import os
import sys

from sqlalchemy import text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import School, SchoolSetting, Setting


VERSION = "phase_43_repair_school_branding_v1"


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
            applied = connection.execute(
                text("SELECT 1 FROM schema_migrations WHERE version = :version"),
                {"version": VERSION},
            ).first()
            if applied:
                return {"status": "already_applied", "version": VERSION}

        schools = School.query.order_by(School.id.asc()).all()
        if not schools:
            return {"status": "skipped", "version": VERSION}

        legacy_school_id = schools[0].id
        global_values = {
            row.key: row.value
            for row in Setting.query.filter(
                Setting.key.in_(("school_name", "school_name_so"))
            ).all()
        }
        for school in schools[1:]:
            for key in ("school_name", "school_name_so"):
                setting = SchoolSetting.query.filter_by(
                    school_id=school.id, key=key
                ).first()
                legacy_value = global_values.get(key)
                if setting is None:
                    db.session.add(SchoolSetting(
                        school_id=school.id,
                        key=key,
                        value=school.name,
                    ))
                elif not setting.value or setting.value == legacy_value:
                    setting.value = school.name

        db.session.commit()
        with db.engine.begin() as connection:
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
        return {"status": "applied", "version": VERSION}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} ({result['status']})")


if __name__ == "__main__":
    main()
