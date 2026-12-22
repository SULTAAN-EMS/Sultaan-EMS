"""Add SSN teacher resubmission counters for the latest-result workflow."""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_68_ssn_result_resubmission_v1"


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
            if connection.execute(
                text("SELECT 1 FROM schema_migrations WHERE version = :version"),
                {"version": VERSION},
            ).first():
                return {"status": "already_applied", "version": VERSION}

            inspector = inspect(connection)
            if inspector.has_table("ssn_candidate_results"):
                columns = {column["name"] for column in inspector.get_columns("ssn_candidate_results")}
                if "submission_count" not in columns:
                    connection.execute(text(
                        "ALTER TABLE ssn_candidate_results "
                        "ADD COLUMN submission_count INTEGER NOT NULL DEFAULT 0"
                    ))
                # Existing submitted/approved/locked rows already represent
                # one teacher submission. Draft rows remain at zero.
                connection.execute(text(
                    "UPDATE ssn_candidate_results SET submission_count = 1 "
                    "WHERE COALESCE(submission_count, 0) = 0 AND "
                    "(status IN ('submitted', 'approved', 'locked') "
                    "OR status LIKE '%_submitted' "
                    "OR status LIKE '%_approved' "
                    "OR status LIKE '%_locked')"
                ))

            dialect = connection.dialect.name
            statement = (
                "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) "
                "ON CONFLICT (version) DO NOTHING"
                if dialect == "postgresql" else
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
                if dialect == "sqlite" else
                "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
            )
            connection.execute(text(statement), {"version": VERSION})
    return {"status": "applied", "version": VERSION}


if __name__ == "__main__":
    print(upgrade())
