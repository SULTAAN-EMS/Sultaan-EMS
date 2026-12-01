"""Add indexes for the heaviest read paths without changing business data."""

import argparse
import os
import sys

from sqlalchemy import Index, inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db


VERSION = "phase_46_performance_indexes_v1"
INDEXES = {
    "student_enrollments": {
        "idx_student_enrollment_scope_status": (
            "school_id",
            "academic_year_id",
            "academic_year_level_id",
            "academic_year_class_id",
            "status",
        ),
    },
    "results": {
        "idx_results_exam_published_student": (
            "school_id",
            "exam_id",
            "is_published",
            "student_id",
        ),
    },
    "teacher_result_assignments": {
        "idx_teacher_result_assignment_active_lookup": (
            "school_id",
            "teacher_id",
            "is_active",
            "deleted_at",
        ),
    },
    "behavior_attendance_records": {
        "idx_behavior_attendance_monthly_scope": (
            "school_id",
            "behavior_configuration_id",
            "behavior_session_id",
            "status",
            "deleted_at",
            "attendance_date",
            "student_enrollment_id",
        ),
    },
    "behavior_events": {
        "idx_behavior_event_session_scope": (
            "school_id",
            "behavior_configuration_id",
            "behavior_session_id",
            "status",
            "student_enrollment_id",
            "occurred_at",
        ),
    },
    "attendance_records": {
        "idx_attendance_result_scope": (
            "school_id",
            "academic_year_id",
            "exam_id",
            "student_id",
            "subject_id",
            "recorded_at",
        ),
    },
}


def _ensure_indexes(connection):
    inspector = inspect(connection)
    for table_name, index_definitions in INDEXES.items():
        if not inspector.has_table(table_name):
            continue
        existing = {
            item.get("name"): tuple(item.get("column_names") or ())
            for item in inspector.get_indexes(table_name)
        }
        table = db.metadata.tables[table_name]
        for index_name, column_names in index_definitions.items():
            if existing.get(index_name) == column_names:
                continue
            index = Index(index_name, *(table.c[column_name] for column_name in column_names))
            if index_name in existing:
                # Earlier local builds may have created the pre-tenant shape.
                # These are non-unique read indexes, so replacing them is safe.
                index.drop(bind=connection, checkfirst=True)
            index.create(
                bind=connection,
                checkfirst=True,
            )


def _record_migration(connection):
    connection.execute(text(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    if connection.dialect.name == "sqlite":
        statement = (
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) "
            "VALUES (:version, CURRENT_TIMESTAMP)"
        )
    elif connection.dialect.name in {"mysql", "mariadb"}:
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


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text(
                    "SELECT pg_advisory_xact_lock(hashtext(:lock_name)::bigint)"
                ), {"lock_name": VERSION})
            _ensure_indexes(connection)
            _record_migration(connection)
    return {"status": "applied", "version": VERSION}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} ({result['status']})")


if __name__ == "__main__":
    main()
