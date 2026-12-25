"""Add read-path indexes for the SSN result control center.

These are non-unique indexes only. They make the exam-scoped review query,
candidate status filtering, and history drawer lookups predictable as the
number of schools and results grows, without changing any SSN data.
"""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_73_ssn_result_read_indexes_v1"
INDEXES = {
    "ssn_candidate_results": {
        "idx_ssn_result_exam_updated": ("exam_id", "updated_at", "id"),
    },
    "ssn_exam_candidates": {
        "idx_ssn_candidate_exam_status": ("exam_id", "status", "id"),
    },
    "ssn_result_change_requests": {
        "idx_ssn_result_change_result_created": ("result_id", "created_at", "id"),
    },
}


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
            for table_name, definitions in INDEXES.items():
                if not inspector.has_table(table_name):
                    continue
                existing = {
                    item.get("name"): tuple(item.get("column_names") or ())
                    for item in inspector.get_indexes(table_name)
                }
                for index_name, column_names in definitions.items():
                    if existing.get(index_name) == column_names:
                        continue
                    if index_name in existing:
                        connection.exec_driver_sql(
                            f'DROP INDEX IF EXISTS "{index_name}"'
                        )
                    column_sql = ", ".join(f'"{column}"' for column in column_names)
                    connection.exec_driver_sql(
                        f'CREATE INDEX "{index_name}" ON "{table_name}" ({column_sql})'
                    )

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
