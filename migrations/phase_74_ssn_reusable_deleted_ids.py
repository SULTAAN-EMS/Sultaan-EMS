"""Release SSN student IDs held by candidates already marked deleted."""

import os
import re
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.ssn_exam_models import SsnStudentIdHistory


VERSION = "phase_74_ssn_reusable_deleted_ids_v1"


def _serial_from_student_id(value):
    match = re.search(r"(\d+)$", str(value or ""))
    return int(match.group(1)) if match else None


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

            if not inspect(connection).has_table("ssn_exam_candidates"):
                return {"status": "skipped", "version": VERSION, "reason": "SSN tables are not present"}

            SsnStudentIdHistory.__table__.create(connection, checkfirst=True)
            deleted_rows = connection.execute(text(
                "SELECT c.id, c.exam_id, c.school_id, c.school_student_id, "
                "c.school_student_serial, c.global_student_serial, "
                "e.organization_id "
                "FROM ssn_exam_candidates c "
                "JOIN ssn_joint_exams e ON e.id = c.exam_id "
                "WHERE c.status = 'deleted' AND c.school_student_id IS NOT NULL"
            )).mappings().all()

            migrated = 0
            for row in deleted_rows:
                old_id = str(row["school_student_id"] or "").strip()
                if not old_id or old_id.upper().startswith("EX-"):
                    continue
                released_id = f"EX-{old_id}"
                serial = row["global_student_serial"] or row["school_student_serial"] or _serial_from_student_id(old_id)
                if serial is not None:
                    connection.execute(
                        SsnStudentIdHistory.__table__.insert().values(
                            organization_id=row["organization_id"],
                            school_id=row["school_id"],
                            exam_id=row["exam_id"],
                            candidate_id=row["id"],
                            student_id=old_id,
                            released_id=released_id,
                            serial=int(serial),
                            status="released",
                        )
                    )
                connection.execute(text(
                    "UPDATE ssn_exam_candidates "
                    "SET school_student_id = :released_id, "
                    "school_student_serial = NULL, global_student_serial = NULL "
                    "WHERE id = :candidate_id"
                ), {"released_id": released_id, "candidate_id": row["id"]})
                connection.execute(text(
                    "UPDATE ssn_admission_cards SET card_number = "
                    "CASE WHEN card_number LIKE 'EX-%' THEN card_number ELSE 'EX-' || card_number END, "
                    "status = 'revoked', revoked_at = COALESCE(revoked_at, CURRENT_TIMESTAMP) "
                    "WHERE candidate_id = :candidate_id"
                ), {"candidate_id": row["id"]})
                migrated += 1

            statement = (
                "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) "
                "ON CONFLICT (version) DO NOTHING"
                if connection.dialect.name == "postgresql" else
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
                if connection.dialect.name == "sqlite" else
                "INSERT IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
            )
            connection.execute(text(statement), {"version": VERSION})
    return {"status": "applied", "version": VERSION, "released": migrated}


if __name__ == "__main__":
    print(upgrade())
