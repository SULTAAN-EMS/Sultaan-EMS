"""Repair stale teacher-exam level bridges from their canonical class."""

import argparse
import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import SchoolExamTeacherAssignment


VERSION = "phase_83_repair_school_exam_assignment_levels_v1"


def _record_migration(connection):
    dialect = connection.dialect.name
    if dialect == "postgresql":
        statement = (
            "INSERT INTO schema_migrations (version, applied_at) "
            "VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
        )
    elif dialect == "sqlite":
        statement = (
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) "
            "VALUES (:version, CURRENT_TIMESTAMP)"
        )
    else:
        statement = (
            "INSERT IGNORE INTO schema_migrations (version, applied_at) "
            "VALUES (:version, CURRENT_TIMESTAMP)"
        )
    connection.execute(text(statement), {"version": VERSION})


def upgrade():
    app = create_app()
    with app.app_context():
        required = {"school_exam_teacher_assignments", "academic_classes", "academic_levels"}
        missing = required - set(inspect(db.engine).get_table_names())
        if missing:
            raise RuntimeError(
                "Required tables are missing before migration: "
                + ", ".join(sorted(missing))
            )

        with db.engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
            already_applied = connection.execute(
                text("SELECT 1 FROM schema_migrations WHERE version = :version"),
                {"version": VERSION},
            ).first()
        if already_applied:
            return {"status": "already_applied", "repaired": 0, "skipped": 0}

        repaired = []
        skipped = []
        for assignment in SchoolExamTeacherAssignment.query.all():
            school_class = assignment.school_class
            canonical_level_id = school_class.academic_level_id if school_class else None
            if not canonical_level_id:
                skipped.append(assignment.id)
                continue
            if assignment.academic_level_id == canonical_level_id:
                continue
            repaired.append({
                "assignment_id": assignment.id,
                "old_level_id": assignment.academic_level_id,
                "new_level_id": canonical_level_id,
                "class_id": school_class.id,
            })
            assignment.academic_level_id = canonical_level_id

        db.session.commit()
        with db.engine.begin() as connection:
            _record_migration(connection)
        return {
            "status": "applied",
            "repaired": len(repaired),
            "skipped": len(skipped),
            "details": repaired,
        }


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    print(upgrade())
