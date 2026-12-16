"""Create the append-only Student Portal full-audit tables."""

import argparse
import os
import sys

from sqlalchemy import Index, inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.student_audit_models import StudentAuditEvent, StudentAuditFinding, StudentAuditRun


VERSION = "phase_54_student_portal_audit_v1"


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:lock_name)::bigint)"), {"lock_name": VERSION})
            db.metadata.create_all(
                bind=connection,
                tables=[StudentAuditEvent.__table__, StudentAuditRun.__table__, StudentAuditFinding.__table__],
            )
            columns = {column["name"] for column in inspect(connection).get_columns("student_audit_events")}
            if "school_shift" not in columns:
                connection.execute(text("ALTER TABLE student_audit_events ADD COLUMN school_shift VARCHAR(20)"))
            Index(
                "idx_student_audit_event_shift_time",
                StudentAuditEvent.__table__.c.school_shift,
                StudentAuditEvent.__table__.c.created_at,
            ).create(bind=connection, checkfirst=True)
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
            dialect = connection.dialect.name
            if dialect == "sqlite":
                statement = "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
            elif dialect in {"mysql", "mariadb"}:
                statement = "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
            else:
                statement = "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
            connection.execute(text(statement), {"version": VERSION})
    return {"status": "applied", "version": VERSION}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} ({result['status']})")


if __name__ == "__main__":
    main()
