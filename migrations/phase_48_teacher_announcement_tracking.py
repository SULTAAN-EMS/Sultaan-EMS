"""Add repeat controls and per-teacher announcement delivery tracking."""

import argparse
import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.teacher_notifications import TeacherAnnouncementDelivery


VERSION = "phase_48_teacher_announcement_tracking_v1"


def _add_column(connection, table_name, column_name, definition):
    inspector = inspect(connection)
    columns = {column["name"] for column in inspector.get_columns(table_name)}
    if column_name not in columns:
        connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}"))


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text(
                    "SELECT pg_advisory_xact_lock(hashtext(:lock_name)::bigint)"
                ), {"lock_name": VERSION})

            dialect = connection.dialect.name
            boolean_true = "TRUE" if dialect == "postgresql" else "1"
            _add_column(connection, "teacher_announcements", "repeat_policy", "VARCHAR(16) NOT NULL DEFAULT 'visit'")
            _add_column(connection, "teacher_announcements", "reopen_on_edit", f"BOOLEAN NOT NULL DEFAULT {boolean_true}")
            _add_column(connection, "teacher_announcements", "revision", "INTEGER NOT NULL DEFAULT 1")
            _add_column(connection, "teacher_announcement_reads", "interaction_revision", "INTEGER NOT NULL DEFAULT 1")
            db.metadata.create_all(bind=connection, tables=[TeacherAnnouncementDelivery.__table__])

            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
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
                "table": "teacher_announcement_deliveries" if inspector.has_table("teacher_announcement_deliveries") else None,
            }


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} ({result['status']})")


if __name__ == "__main__":
    main()
