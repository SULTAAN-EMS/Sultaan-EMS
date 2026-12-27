"""Create the Taysiir core school-exam paper registry.

This migration deliberately creates only the two core workflow tables.  It has
no SSN imports or foreign keys, so the exam-paper registry can evolve without
changing the isolated SSN workspace.
"""

import os
import sys

from sqlalchemy import text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import (
    SchoolExamPortalAccount,
    SchoolExamSubmission,
    SchoolExamSubmissionEvent,
)


VERSION = "phase_75_school_exam_registry_v1"


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))

            # Repair databases where an earlier failed release recorded this
            # phase but rolled back only the portal-account table. This must
            # run before the applied check so later foreign-key migrations can
            # safely inspect/create their relationships.
            SchoolExamPortalAccount.__table__.create(connection, checkfirst=True)

            if connection.execute(
                text("SELECT 1 FROM schema_migrations WHERE version = :version"),
                {"version": VERSION},
            ).first():
                return {"status": "already_applied", "version": VERSION}

            # The submission/event models contain nullable foreign keys to the
            # isolated reviewer/printer account table. PostgreSQL requires the
            # referenced table to exist before creating those tables; SQLite
            # was masking this ordering issue during local development.
            SchoolExamSubmission.__table__.create(connection, checkfirst=True)
            SchoolExamSubmissionEvent.__table__.create(connection, checkfirst=True)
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
