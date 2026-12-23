"""Add a durable fingerprint for SSN school-import duplicate protection."""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_69_ssn_import_dedupe_v1"
INDEX_NAME = "uq_ssn_import_batch_exam_school_hash"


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
            if inspector.has_table("ssn_candidate_import_batches"):
                columns = {column["name"] for column in inspector.get_columns("ssn_candidate_import_batches")}
                if "content_hash" not in columns:
                    connection.execute(text(
                        "ALTER TABLE ssn_candidate_import_batches "
                        "ADD COLUMN content_hash VARCHAR(64) NULL"
                    ))
                existing_indexes = {
                    index.get("name")
                    for index in inspect(connection).get_indexes("ssn_candidate_import_batches")
                }
                if INDEX_NAME not in existing_indexes:
                    connection.execute(text(
                        f"CREATE UNIQUE INDEX {INDEX_NAME} "
                        "ON ssn_candidate_import_batches (exam_id, school_id, content_hash)"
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
