"""Reserve every SSN candidate reference code permanently."""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.ssn_exam_models import SsnCandidateReferenceCode


VERSION = "phase_66_ssn_reference_code_history_v1"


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

            if inspect(connection).has_table("ssn_exam_candidates"):
                SsnCandidateReferenceCode.__table__.create(connection, checkfirst=True)
                if connection.dialect.name == "postgresql":
                    statement = (
                        "INSERT INTO ssn_candidate_reference_codes "
                        "(reference_code, candidate_id, exam_id, created_at) "
                        "SELECT candidate_code, id, exam_id, COALESCE(created_at, CURRENT_TIMESTAMP) "
                        "FROM ssn_exam_candidates WHERE candidate_code IS NOT NULL "
                        "ON CONFLICT (reference_code) DO NOTHING"
                    )
                elif connection.dialect.name == "sqlite":
                    statement = (
                        "INSERT OR IGNORE INTO ssn_candidate_reference_codes "
                        "(reference_code, candidate_id, exam_id, created_at) "
                        "SELECT candidate_code, id, exam_id, COALESCE(created_at, CURRENT_TIMESTAMP) "
                        "FROM ssn_exam_candidates WHERE candidate_code IS NOT NULL"
                    )
                else:
                    statement = (
                        "INSERT IGNORE INTO ssn_candidate_reference_codes "
                        "(reference_code, candidate_id, exam_id, created_at) "
                        "SELECT candidate_code, id, exam_id, COALESCE(created_at, CURRENT_TIMESTAMP) "
                        "FROM ssn_exam_candidates WHERE candidate_code IS NOT NULL"
                    )
                connection.execute(text(statement))

            statement = (
                "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) "
                "ON CONFLICT (version) DO NOTHING"
                if connection.dialect.name == "postgresql" else
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
                if connection.dialect.name == "sqlite" else
                "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
            )
            connection.execute(text(statement), {"version": VERSION})
    return {"status": "applied", "version": VERSION}


if __name__ == "__main__":
    print(upgrade())
