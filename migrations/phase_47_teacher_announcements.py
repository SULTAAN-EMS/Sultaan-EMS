"""Create school-scoped teacher announcement tables."""

import argparse
import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.teacher_notifications import (
    TeacherAnnouncement,
    TeacherAnnouncementRead,
    TeacherAnnouncementTarget,
)


VERSION = "phase_47_teacher_announcements_v1"


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text(
                    "SELECT pg_advisory_xact_lock(hashtext(:lock_name)::bigint)"
                ), {"lock_name": VERSION})
            db.metadata.create_all(
                bind=connection,
                tables=[
                    TeacherAnnouncement.__table__,
                    TeacherAnnouncementTarget.__table__,
                    TeacherAnnouncementRead.__table__,
                ],
            )
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
            dialect = connection.dialect.name
            if dialect == "sqlite":
                statement = (
                    "INSERT OR IGNORE INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP)"
                )
            elif dialect in {"mysql", "mariadb"}:
                statement = (
                    "INSERT IGNORE INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP)"
                )
            else:
                statement = (
                    "INSERT INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
                )
            connection.execute(text(statement), {"version": VERSION})
            inspector = inspect(connection)
            return {
                "status": "applied",
                "version": VERSION,
                "tables": [
                    table for table in (
                        "teacher_announcements",
                        "teacher_announcement_targets",
                        "teacher_announcement_reads",
                    ) if inspector.has_table(table)
                ],
            }


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} ({result['status']})")


if __name__ == "__main__":
    main()
