"""Track previously used passwords for dedicated student-portal accounts."""

import os
import sys

from sqlalchemy import text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import StudentPortalPasswordHistory


VERSION = "phase_87_student_portal_password_history_v1"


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

            StudentPortalPasswordHistory.__table__.create(connection, checkfirst=True)
            connection.execute(text(
                """
                INSERT INTO student_portal_password_history
                    (account_id, created_at, updated_at, password_hash)
                SELECT account.id, account.created_at, account.updated_at, account.password_hash
                FROM student_portal_accounts AS account
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM student_portal_password_history AS history
                    WHERE history.account_id = account.id
                )
                """
            ))

            dialect = connection.dialect.name
            if dialect == "postgresql":
                statement = (
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (version) DO NOTHING"
                )
            elif dialect in {"mysql", "mariadb"}:
                statement = (
                    "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
                )
            else:
                statement = (
                    "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
                )
            connection.execute(text(statement), {"version": VERSION})
    return {"status": "applied", "version": VERSION}


if __name__ == "__main__":
    print(upgrade())
