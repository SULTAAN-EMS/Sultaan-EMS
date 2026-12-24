"""Allow multiple SSN teachers to share subjects safely.

The original SSN bridge allowed only one row per ``exam_id + teacher_id``.
That was correct for the first exam-wide assignment, but it prevented the
admin from assigning different subjects to one teacher and from assigning the
same subject to several teachers.  This migration is SSN-only and preserves
all existing rows.
"""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.ssn_exam_models import SsnTeacherAssignment


VERSION = "phase_72_ssn_multi_teacher_subject_assignments_v1"
TABLE = "ssn_teacher_assignments"


def _assignment_key(row):
    return SsnTeacherAssignment.make_assignment_key(
        row["exam_id"],
        row["teacher_id"],
        row.get("ssn_subject_id"),
        row.get("exam_school_id"),
        row.get("academic_year_level_id"),
        row.get("academic_year_class_id"),
    )


def _backfill_keys(connection):
    rows = connection.execute(text(
        f"SELECT id, exam_id, teacher_id, ssn_subject_id, exam_school_id, "
        "academic_year_level_id, academic_year_class_id "
        f"FROM {TABLE} ORDER BY id"
    )).mappings().all()
    seen = set()
    for row in rows:
        key = _assignment_key(row)
        if key in seen:
            # Keep an unexpected historical duplicate readable instead of
            # deleting an assignment during a schema migration.
            key = f"{key}|legacy:{row['id']}"
        seen.add(key)
        connection.execute(
            text(f"UPDATE {TABLE} SET assignment_key = :key WHERE id = :id"),
            {"key": key, "id": row["id"]},
        )


def _rebuild_sqlite(connection, columns):
    """Rebuild SQLite only when its old unique constraint must be removed."""
    inspector = inspect(connection)
    if inspector.has_table(f"{TABLE}_legacy"):
        connection.exec_driver_sql(f"DROP TABLE {TABLE}_legacy")

    old_indexes = [item["name"] for item in inspector.get_indexes(TABLE)]
    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    connection.exec_driver_sql(f"ALTER TABLE {TABLE} RENAME TO {TABLE}_legacy")
    for index_name in old_indexes:
        if index_name and not str(index_name).startswith("sqlite_autoindex"):
            connection.exec_driver_sql(f'DROP INDEX IF EXISTS "{index_name}"')

    SsnTeacherAssignment.__table__.create(connection, checkfirst=False)
    source_key = "assignment_key" if "assignment_key" in columns else "NULL"
    connection.exec_driver_sql(
        f"""
        INSERT INTO {TABLE}
            (id, exam_id, exam_school_id, teacher_id, ssn_subject_id,
             academic_year_level_id, academic_year_class_id, is_active,
             created_by_id, created_at, updated_at, assignment_key)
        SELECT id, exam_id, exam_school_id, teacher_id, ssn_subject_id,
               academic_year_level_id, academic_year_class_id, is_active,
               created_by_id, created_at, updated_at, {source_key}
        FROM {TABLE}_legacy
        """
    )
    connection.exec_driver_sql(f"DROP TABLE {TABLE}_legacy")
    connection.exec_driver_sql("PRAGMA foreign_keys=ON")


def _record_version(connection):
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
            if not inspector.has_table(TABLE):
                _record_version(connection)
                return {"status": "skipped", "reason": f"{TABLE} is missing"}

            columns = {item["name"] for item in inspector.get_columns(TABLE)}
            if "assignment_key" not in columns:
                connection.execute(text(
                    f"ALTER TABLE {TABLE} ADD COLUMN assignment_key VARCHAR(255)"
                ))
                columns.add("assignment_key")

            old_constraints = {
                item.get("name")
                for item in inspector.get_unique_constraints(TABLE)
            }
            has_old_scope = "uq_ssn_teacher_assignment_exam" in old_constraints
            if connection.dialect.name == "sqlite" and has_old_scope:
                # Re-inspect after adding the column so the rebuilt table gets
                # the complete current shape.
                _rebuild_sqlite(connection, columns)
            elif connection.dialect.name != "sqlite":
                connection.execute(text(
                    f"ALTER TABLE {TABLE} DROP CONSTRAINT IF EXISTS "
                    "uq_ssn_teacher_assignment_exam"
                ))

            _backfill_keys(connection)
            connection.execute(text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS "
                "uq_ssn_teacher_assignment_assignment_key "
                f"ON {TABLE} (assignment_key)"
            ))
            _record_version(connection)

    return {"status": "applied", "version": VERSION}


if __name__ == "__main__":
    print(upgrade())
