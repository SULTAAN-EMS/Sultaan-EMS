"""Add school ownership to the first multi-school core records."""

import argparse
import os
import sys

from sqlalchemy import Index, inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app, db
from app.models import (
    AcademicYearClass,
    AcademicYearClassSubjectExclusion,
    AcademicYearLevel,
    AcademicYearLevelAttendanceDay,
    AcademicYearLevelShiftAttendanceDay,
    AcademicYearSubject,
    AcademicYear,
    AttendanceRecord,
    BehaviorConfiguration,
    BehaviorAttendanceRecord,
    BehaviorEvent,
    BehaviorSession,
    Exam,
    ExamSession,
    ExamType,
    IdCardIssue,
    IncidentReport,
    Result,
    School,
    Student,
    StudentEnrollment,
    StudentEnrollmentMovement,
    StudentPortalAccessCode,
    StudentPortalAccessPolicy,
    Subject,
    Teacher,
    TeacherResultAssignment,
    TeacherResultSubmission,
    ExamHall,
    ExamHallEnrollment,
    ExamHallSubject,
    ExamHallVersion,
    ExamSessionSubject,
    SeatMixerAssignment,
)


VERSION = "phase_40_school_scope_core_records_v1"
SCOPED_MODELS = (
    AcademicYear,
    AcademicYearLevel,
    AcademicYearClass,
    AcademicYearLevelAttendanceDay,
    AcademicYearLevelShiftAttendanceDay,
    AcademicYearSubject,
    AcademicYearClassSubjectExclusion,
    BehaviorConfiguration,
    BehaviorSession,
    BehaviorEvent,
    BehaviorAttendanceRecord,
    Subject,
    Exam,
    Student,
    StudentEnrollment,
    StudentEnrollmentMovement,
    StudentPortalAccessCode,
    StudentPortalAccessPolicy,
    Result,
    AttendanceRecord,
    IdCardIssue,
    Teacher,
    TeacherResultAssignment,
    TeacherResultSubmission,
    ExamType,
    ExamSession,
    ExamSessionSubject,
    ExamHall,
    ExamHallSubject,
    ExamHallEnrollment,
    ExamHallVersion,
    SeatMixerAssignment,
    IncidentReport,
)


def _ensure_school(connection):
    school_id = connection.execute(text("SELECT id FROM schools ORDER BY id LIMIT 1")).scalar()
    if school_id:
        return int(school_id)
    raise RuntimeError("No school exists. Run phase_39_multi_school_foundation before phase_40.")


def _add_columns_and_indexes(connection):
    inspector = inspect(connection)
    for model in SCOPED_MODELS:
        table_name = model.__table__.name
        existing_columns = {column["name"] for column in inspector.get_columns(table_name)}
        if "school_id" not in existing_columns:
            if connection.dialect.name == "mysql":
                connection.exec_driver_sql(f"ALTER TABLE `{table_name}` ADD COLUMN school_id INTEGER NULL")
            else:
                connection.exec_driver_sql(f'ALTER TABLE "{table_name}" ADD COLUMN school_id INTEGER')
        inspector = inspect(connection)
        index_name = f"idx_{table_name}_school_id"
        existing_indexes = {index.get("name") for index in inspector.get_indexes(table_name)}
        if index_name not in existing_indexes:
            Index(index_name, model.__table__.c.school_id).create(bind=connection, checkfirst=True)


def _backfill(connection, school_id):
    for model in SCOPED_MODELS:
        table_name = model.__table__.name
        connection.execute(text(
            f"UPDATE {table_name} SET school_id = :school_id WHERE school_id IS NULL"
        ), {"school_id": school_id})


def upgrade():
    app = create_app()
    with app.app_context():
        with db.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text(
                    "SELECT pg_advisory_xact_lock(hashtext(:lock_name)::bigint)"
                ), {"lock_name": VERSION})
            connection.execute(text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            ))
            school_id = _ensure_school(connection)
            _add_columns_and_indexes(connection)
            _backfill(connection, school_id)
            if connection.dialect.name == "sqlite":
                statement = (
                    "INSERT OR IGNORE INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP)"
                )
            else:
                statement = (
                    "INSERT INTO schema_migrations (version, applied_at) "
                    "VALUES (:version, CURRENT_TIMESTAMP) ON CONFLICT (version) DO NOTHING"
                )
            connection.execute(text(statement), {"version": VERSION})
        return {"status": "applied", "version": VERSION, "school_id": school_id}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    result = upgrade()
    print(f"Applied {result['version']} (school_id={result['school_id']})")


if __name__ == "__main__":
    main()
