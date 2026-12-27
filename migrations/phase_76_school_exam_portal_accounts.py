"""Create isolated reviewer and printer portal credentials for core exams."""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import SchoolExamPortalAccount


VERSION = "phase_76_school_exam_portal_accounts_v1"


def _add_column_if_missing(connection, table_name, column_name, definition):
    columns = {column["name"] for column in inspect(connection).get_columns(table_name)}
    if column_name not in columns:
        connection.execute(text(
            f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}"
        ))


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))

            # Keep this migration self-healing when a previous deploy recorded
            # its version before the account table was successfully persisted.
            SchoolExamPortalAccount.__table__.create(connection, checkfirst=True)

            if connection.execute(
                text("SELECT 1 FROM schema_migrations WHERE version = :version"),
                {"version": VERSION},
            ).first():
                return {"status": "already_applied", "version": VERSION}

            # These columns are nullable so existing submissions and audit
            # history remain valid. The ORM keeps the relationships explicit.
            _add_column_if_missing(connection, "school_exam_submissions", "reviewer_portal_account_id", "INTEGER")
            _add_column_if_missing(connection, "school_exam_submissions", "printed_by_portal_account_id", "INTEGER")
            _add_column_if_missing(connection, "school_exam_submission_events", "actor_exam_portal_account_id", "INTEGER")

            for statement in (
                "CREATE INDEX IF NOT EXISTS idx_school_exam_submission_reviewer_portal "
                "ON school_exam_submissions (reviewer_portal_account_id)",
                "CREATE INDEX IF NOT EXISTS idx_school_exam_submission_printer_portal "
                "ON school_exam_submissions (printed_by_portal_account_id)",
                "CREATE INDEX IF NOT EXISTS idx_school_exam_event_portal_actor "
                "ON school_exam_submission_events (actor_exam_portal_account_id)",
            ):
                connection.execute(text(statement))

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


if __name__ == "__main__":
    print(upgrade())
