"""Add exact teacher assignments and reviewer scopes for the core exam registry.

The migration is additive. Existing portal accounts are explicitly backfilled
as ``all`` so their current access is not silently removed; new reviewer
accounts default to ``restricted`` and must be configured by an administrator.
"""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import (
    SchoolExamPortalAccount,
    SchoolExamReviewerScope,
    SchoolExamTeacherAssignment,
)


VERSION = "phase_78_school_exam_scope_restrictions_v1"


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))

            # A previous deployment could record an earlier phase as applied
            # while its account table was still missing. Repair that state
            # before checking this phase or inspecting the table columns.
            SchoolExamPortalAccount.__table__.create(connection, checkfirst=True)

            if connection.execute(
                text("SELECT 1 FROM schema_migrations WHERE version = :version"),
                {"version": VERSION},
            ).first():
                return {"status": "already_applied", "version": VERSION}

            account_columns = {
                column["name"]
                for column in inspect(connection).get_columns("school_exam_portal_accounts")
            }
            if "access_scope" not in account_columns:
                # Existing accounts keep their current ability until the admin
                # intentionally changes them to a restricted configuration.
                connection.execute(text(
                    "ALTER TABLE school_exam_portal_accounts "
                    "ADD COLUMN access_scope VARCHAR(20) NOT NULL DEFAULT 'all'"
                ))
            # ``create_all`` may have materialized the new ORM column before
            # this migration runs on an existing database. Treat every account
            # that predates this migration as legacy access, then let newly
            # created accounts use the model's restricted default.
            connection.execute(text(
                "UPDATE school_exam_portal_accounts SET access_scope = 'all' "
                "WHERE access_scope IS NULL OR access_scope = 'restricted'"
            ))

            SchoolExamTeacherAssignment.__table__.create(connection, checkfirst=True)
            SchoolExamReviewerScope.__table__.create(connection, checkfirst=True)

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
