"""Make SSN result-entry assignments exam-wide instead of school-scoped."""

import os
import sys

from sqlalchemy import inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.ssn_exam_models import SsnTeacherAssignment


VERSION = "phase_65_ssn_exam_teacher_scope_v1"


def _ensure_indexes(connection):
    for index in SsnTeacherAssignment.__table__.indexes:
        index.create(connection, checkfirst=True)


def _rebuild_sqlite(connection):
    inspector = inspect(connection)
    if inspector.has_table("ssn_teacher_assignments_legacy"):
        # Recover cleanly if a development reloader stopped after the rename.
        connection.exec_driver_sql(
            """
            INSERT OR IGNORE INTO ssn_teacher_assignments
                (id, exam_id, teacher_id, is_active, created_by_id, created_at, updated_at)
            SELECT MIN(id), exam_id, teacher_id, MAX(is_active), MIN(created_by_id),
                   MIN(created_at), MAX(updated_at)
            FROM ssn_teacher_assignments_legacy
            GROUP BY exam_id, teacher_id
            """
        )
        connection.exec_driver_sql("DROP TABLE ssn_teacher_assignments_legacy")
        _ensure_indexes(connection)
        return
    old_indexes = [item["name"] for item in inspector.get_indexes("ssn_teacher_assignments")]
    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    connection.exec_driver_sql("ALTER TABLE ssn_teacher_assignments RENAME TO ssn_teacher_assignments_legacy")
    # SQLite keeps explicit index names when a table is renamed. Remove those
    # names before creating the replacement table, whose columns are nullable.
    for index_name in old_indexes:
        connection.exec_driver_sql(f'DROP INDEX IF EXISTS "{index_name}"')
    SsnTeacherAssignment.__table__.create(connection, checkfirst=False)
    connection.exec_driver_sql(
        """
        INSERT INTO ssn_teacher_assignments
            (id, exam_id, teacher_id, is_active, created_by_id, created_at, updated_at)
        SELECT MIN(id), exam_id, teacher_id, MAX(is_active), MIN(created_by_id),
               MIN(created_at), MAX(updated_at)
        FROM ssn_teacher_assignments_legacy
        GROUP BY exam_id, teacher_id
        """
    )
    connection.exec_driver_sql("DROP TABLE ssn_teacher_assignments_legacy")
    _ensure_indexes(connection)
    connection.exec_driver_sql("PRAGMA foreign_keys=ON")


def _alter_server_table(connection):
    # Existing SSN rows are retained, but their old school/level/class scope is
    # intentionally cleared because the next scan chooses the candidate and
    # subject at entry time.
    connection.execute(text(
        "DELETE FROM ssn_teacher_assignments "
        "WHERE id NOT IN (SELECT MIN(id) FROM ssn_teacher_assignments GROUP BY exam_id, teacher_id)"
    ))
    connection.execute(text(
        "UPDATE ssn_teacher_assignments SET exam_school_id = NULL, ssn_subject_id = NULL, "
        "academic_year_level_id = NULL, academic_year_class_id = NULL"
    ))
    connection.execute(text("ALTER TABLE ssn_teacher_assignments ALTER COLUMN exam_school_id DROP NOT NULL"))
    connection.execute(text("ALTER TABLE ssn_teacher_assignments ALTER COLUMN ssn_subject_id DROP NOT NULL"))
    connection.execute(text("ALTER TABLE ssn_teacher_assignments ALTER COLUMN academic_year_level_id DROP NOT NULL"))
    connection.execute(text("ALTER TABLE ssn_teacher_assignments DROP CONSTRAINT IF EXISTS uq_ssn_teacher_assignment_scope"))
    # A previous deployment can have created the target constraint before the
    # schema_migrations marker was recorded. Treat that state as already done.
    existing_constraints = {
        item.get("name")
        for item in inspect(connection).get_unique_constraints("ssn_teacher_assignments")
    }
    if "uq_ssn_teacher_assignment_exam" not in existing_constraints:
        connection.execute(text(
            "ALTER TABLE ssn_teacher_assignments ADD CONSTRAINT uq_ssn_teacher_assignment_exam "
            "UNIQUE (exam_id, teacher_id)"
        ))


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
            if inspector.has_table("ssn_teacher_assignments"):
                if connection.dialect.name == "sqlite":
                    _rebuild_sqlite(connection)
                else:
                    _alter_server_table(connection)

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
