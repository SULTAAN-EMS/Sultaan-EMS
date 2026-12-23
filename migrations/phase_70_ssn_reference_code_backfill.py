"""Backfill the permanent ledger for current legacy SSN candidate codes."""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_70_ssn_reference_code_backfill_v1"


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
            if inspector.has_table("ssn_exam_candidates") and inspector.has_table("ssn_candidate_reference_codes"):
                dialect = connection.dialect.name
                statement = (
                    "INSERT INTO ssn_candidate_reference_codes "
                    "(reference_code, candidate_id, exam_id, created_at) "
                    "SELECT c.candidate_code, c.id, c.exam_id, COALESCE(c.created_at, CURRENT_TIMESTAMP) "
                    "FROM ssn_exam_candidates c "
                    "WHERE c.candidate_code IS NOT NULL "
                    "AND NOT EXISTS (SELECT 1 FROM ssn_candidate_reference_codes r "
                    "WHERE r.reference_code = c.candidate_code) "
                    "ON CONFLICT (reference_code) DO NOTHING"
                    if dialect == "postgresql" else
                    "INSERT OR IGNORE INTO ssn_candidate_reference_codes "
                    "(reference_code, candidate_id, exam_id, created_at) "
                    "SELECT c.candidate_code, c.id, c.exam_id, COALESCE(c.created_at, CURRENT_TIMESTAMP) "
                    "FROM ssn_exam_candidates c "
                    "WHERE c.candidate_code IS NOT NULL "
                    "AND NOT EXISTS (SELECT 1 FROM ssn_candidate_reference_codes r "
                    "WHERE r.reference_code = c.candidate_code)"
                    if dialect == "sqlite" else
                    "INSERT IGNORE INTO ssn_candidate_reference_codes "
                    "(reference_code, candidate_id, exam_id, created_at) "
                    "SELECT c.candidate_code, c.id, c.exam_id, COALESCE(c.created_at, CURRENT_TIMESTAMP) "
                    "FROM ssn_exam_candidates c "
                    "WHERE c.candidate_code IS NOT NULL "
                    "AND NOT EXISTS (SELECT 1 FROM ssn_candidate_reference_codes r "
                    "WHERE r.reference_code = c.candidate_code)"
                )
                connection.execute(text(statement))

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
