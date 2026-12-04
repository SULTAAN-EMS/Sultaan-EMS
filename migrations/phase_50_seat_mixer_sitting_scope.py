"""Add optional scheduled-sitting scope to exam halls."""

import argparse
import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_50_seat_mixer_sitting_scope_v1"


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text(
                    "SELECT pg_advisory_xact_lock(hashtext(:lock_name)::bigint)"
                ), {"lock_name": VERSION})

            inspector = inspect(connection)
            if "exam_halls" not in inspector.get_table_names():
                raise RuntimeError("exam_halls table does not exist")

            columns = {column["name"] for column in inspector.get_columns("exam_halls")}
            if "exam_session_id" not in columns:
                connection.execute(text(
                    "ALTER TABLE exam_halls ADD COLUMN exam_session_id INTEGER"
                ))

            index_names = {
                index.get("name")
                for index in inspect(connection).get_indexes("exam_halls")
            }
            if "idx_exam_halls_exam_session" not in index_names:
                connection.execute(text(
                    "CREATE INDEX idx_exam_halls_exam_session ON exam_halls (exam_session_id)"
                ))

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

    return {"status": "applied", "version": VERSION}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} ({result['status']})")


if __name__ == "__main__":
    main()
