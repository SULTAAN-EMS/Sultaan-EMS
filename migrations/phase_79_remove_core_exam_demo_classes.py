"""Remove only the known core exam registry demo classes.

The local setup contained three explicit ``Analytics Demo`` classes created
for UI testing. They are not real classes and must not be offered in the
teacher assignment form. This migration removes their paper/event rows and
bridge links before removing the classes themselves. No teacher, student, or
non-demo setup row is deleted.
"""

import os
import sys
from pathlib import Path

from sqlalchemy import bindparam, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import AcademicClass, SchoolExamSubmission


VERSION = "phase_79_remove_core_exam_demo_classes_v1"
DEMO_NAMES = ("Analytics Demo A", "Analytics Demo B", "Analytics Demo C")


def upgrade():
    app = create_app()
    removed = {"classes": [], "submissions": []}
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
                return {"status": "already_applied", "version": VERSION, "removed": removed}

            rows = connection.execute(
                text("SELECT id, name FROM academic_classes WHERE name IN :names").bindparams(
                    bindparam("names", expanding=True)
                ),
                {"names": DEMO_NAMES},
            ).fetchall()
            class_ids = [row[0] for row in rows]
            removed["classes"] = [row[1] for row in rows]
            if class_ids:
                submissions = connection.execute(
                    text("SELECT id, storage_path FROM school_exam_submissions WHERE academic_class_id IN :class_ids").bindparams(
                        bindparam("class_ids", expanding=True)
                    ),
                    {"class_ids": class_ids},
                ).fetchall()
                removed["submissions"] = [row[0] for row in submissions]

                # Keep this explicit rather than relying on every database's
                # FK cascade behavior for the legacy association tables.
                class_ids_statement = lambda sql: text(sql).bindparams(bindparam("class_ids", expanding=True))
                connection.execute(class_ids_statement("DELETE FROM teacher_classes WHERE class_id IN :class_ids"), {"class_ids": class_ids})
                connection.execute(class_ids_statement("DELETE FROM academic_sections WHERE academic_class_id IN :class_ids"), {"class_ids": class_ids})
                connection.execute(class_ids_statement("DELETE FROM school_exam_teacher_assignments WHERE academic_class_id IN :class_ids"), {"class_ids": class_ids})
                connection.execute(class_ids_statement("UPDATE school_exam_reviewer_scopes SET academic_class_id = NULL WHERE academic_class_id IN :class_ids"), {"class_ids": class_ids})
                connection.execute(class_ids_statement("DELETE FROM school_exam_submission_events WHERE submission_id IN (SELECT id FROM school_exam_submissions WHERE academic_class_id IN :class_ids)"), {"class_ids": class_ids})
                connection.execute(class_ids_statement("DELETE FROM school_exam_submissions WHERE academic_class_id IN :class_ids"), {"class_ids": class_ids})
                connection.execute(class_ids_statement("DELETE FROM academic_classes WHERE id IN :class_ids"), {"class_ids": class_ids})

                # Remove only unreferenced demo paper files from local storage.
                root = (Path(app.instance_path) / "exam_registry_papers").resolve()
                for row in submissions:
                    storage_path = row[1]
                    if not storage_path:
                        continue
                    path = (Path(app.instance_path) / storage_path).resolve()
                    if root in path.parents and path.is_file():
                        try:
                            path.unlink()
                        except OSError:
                            app.logger.warning("Unable to remove demo paper file %s", path, exc_info=True)

            statement = (
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP)"
                if connection.dialect.name == "sqlite"
                else "INSERT INTO schema_migrations (version, applied_at) VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
            )
            connection.execute(text(statement), {"version": VERSION})
    return {"status": "applied", "version": VERSION, "removed": removed}


if __name__ == "__main__":
    print(upgrade())
