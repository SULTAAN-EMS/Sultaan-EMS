"""Allow visitor accounts to choose any student in the portal selector."""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import StudentPortalAccount


VERSION = "phase_85_student_portal_visitor_scope_v1"
TABLE = "student_portal_accounts"


def _rebuild_sqlite_account_table(connection):
    old_table = f"{TABLE}_phase85_old"
    new_table = f"{TABLE}_phase85_new"
    connection.execute(text(f"DROP TABLE IF EXISTS {old_table}"))
    connection.execute(text(f"DROP TABLE IF EXISTS {new_table}"))
    connection.execute(text(f"ALTER TABLE {TABLE} RENAME TO {old_table}"))
    connection.execute(text(f"""
        CREATE TABLE {new_table} (
            id INTEGER PRIMARY KEY,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            username VARCHAR(80) NOT NULL UNIQUE,
            password_hash VARCHAR(255) NOT NULL,
            full_name VARCHAR(180) NOT NULL,
            student_id INTEGER,
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            last_login_at DATETIME,
            last_logout_at DATETIME,
            failed_attempts INTEGER NOT NULL DEFAULT 0,
            created_by_id INTEGER,
            CONSTRAINT ck_student_portal_account_status
                CHECK (status IN ('active', 'inactive', 'locked')),
            FOREIGN KEY(student_id) REFERENCES students(id) ON DELETE CASCADE,
            FOREIGN KEY(created_by_id) REFERENCES users(id) ON DELETE SET NULL
        )
    """))
    connection.execute(text(f"""
        INSERT INTO {new_table} (
            id, created_at, updated_at, username, password_hash, full_name,
            student_id, status, last_login_at, last_logout_at,
            failed_attempts, created_by_id
        )
        SELECT
            id, created_at, updated_at, username, password_hash, full_name,
            student_id, status, last_login_at, last_logout_at,
            failed_attempts, created_by_id
        FROM {old_table}
    """))
    connection.execute(text(f"DROP TABLE {old_table}"))
    connection.execute(text(f"ALTER TABLE {new_table} RENAME TO {TABLE}"))
    connection.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_username ON {TABLE} (username)"
    ))
    connection.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_student_id ON {TABLE} (student_id)"
    ))
    connection.execute(text(
        f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_status ON {TABLE} (status)"
    ))


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
            if not inspect(connection).has_table(TABLE):
                StudentPortalAccount.__table__.create(connection, checkfirst=True)
            else:
                student_column = next(
                    column for column in inspect(connection).get_columns(TABLE)
                    if column["name"] == "student_id"
                )
                if not student_column.get("nullable", True):
                    if connection.dialect.name == "sqlite":
                        _rebuild_sqlite_account_table(connection)
                    elif connection.dialect.name == "postgresql":
                        connection.execute(text(
                            f"ALTER TABLE {TABLE} ALTER COLUMN student_id DROP NOT NULL"
                        ))
                    elif connection.dialect.name == "mysql":
                        connection.execute(text(
                            f"ALTER TABLE {TABLE} MODIFY COLUMN student_id INTEGER NULL"
                        ))
            if connection.execute(
                text("SELECT 1 FROM schema_migrations WHERE version = :version"),
                {"version": VERSION},
            ).first():
                return {"status": "already_applied", "version": VERSION}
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
