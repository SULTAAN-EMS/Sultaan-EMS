"""Create the isolated SSN joint examination foundation."""

import os
import sys

from sqlalchemy import text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.ssn_exam_models import (
    SsnAuditEvent,
    SsnCandidateImportBatch,
    SsnCandidatePaper,
    SsnCandidateResult,
    SsnExamCandidate,
    SsnExamHall,
    SsnExamSchool,
    SsnExamSubject,
    SsnJointExam,
    SsnOrganization,
    SsnResultChangeRequest,
    SsnSchool,
    SsnSchoolAccount,
    SsnSeatAssignment,
)


VERSION = "phase_56_ssn_joint_exam_foundation_v1"
SSN_TABLES = [
    SsnOrganization.__table__, SsnSchool.__table__, SsnJointExam.__table__,
    SsnExamSchool.__table__, SsnSchoolAccount.__table__, SsnCandidateImportBatch.__table__, SsnExamCandidate.__table__,
    SsnExamSubject.__table__, SsnCandidatePaper.__table__, SsnExamHall.__table__,
    SsnSeatAssignment.__table__, SsnCandidateResult.__table__, SsnResultChangeRequest.__table__,
    SsnAuditEvent.__table__,
]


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
            # Only the explicitly listed ssn_* tables are created here.  No
            # legacy school table is migrated, copied, or altered.
            db.metadata.create_all(bind=connection, tables=SSN_TABLES, checkfirst=True)
            dialect = connection.dialect.name
            statement = (
                "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
                if dialect == "postgresql" else
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
                if dialect == "sqlite" else
                "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
            )
            connection.execute(text(statement), {"version": VERSION})
    return {"status": "applied", "version": VERSION}


if __name__ == "__main__":
    print(upgrade())
