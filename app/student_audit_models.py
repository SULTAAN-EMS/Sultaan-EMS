"""Append-only models for the Student Portal full audit trail."""

from datetime import datetime
from threading import Lock

from flask import current_app
from sqlalchemy import inspect, text

from . import db


_SCHEMA_LOCK = Lock()
_SCHEMA_APP_STATE_KEY = "student_audit_schema_ready"


class StudentAuditEvent(db.Model):
    """One meaningful Student Portal activity event, never a keystroke log."""

    __tablename__ = "student_audit_events"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    event_type = db.Column(db.String(40), nullable=False, index=True)
    action = db.Column(db.String(160), nullable=False)
    route = db.Column(db.String(255))
    method = db.Column(db.String(12))
    status = db.Column(db.String(32))
    duration_ms = db.Column(db.Integer)
    student_code = db.Column(db.String(80), index=True)
    student_name = db.Column(db.String(180))
    academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id", ondelete="SET NULL"), nullable=True, index=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="SET NULL"), nullable=True, index=True)
    level_id = db.Column(db.Integer, db.ForeignKey("academic_levels.id", ondelete="SET NULL"), nullable=True, index=True)
    class_id = db.Column(db.Integer, db.ForeignKey("academic_classes.id", ondelete="SET NULL"), nullable=True, index=True)
    subject_id = db.Column(db.Integer, db.ForeignKey("subjects.id", ondelete="SET NULL"), nullable=True, index=True)
    academic_year_name = db.Column(db.String(120))
    exam_name = db.Column(db.String(180))
    level_name = db.Column(db.String(120))
    class_name = db.Column(db.String(120))
    subject_name = db.Column(db.String(180))
    school_shift = db.Column(db.String(20))
    ip_address = db.Column(db.String(80))
    location_label = db.Column(db.String(160))
    gps_status = db.Column(db.String(20))
    gps_latitude = db.Column(db.Float)
    gps_longitude = db.Column(db.Float)
    gps_accuracy_m = db.Column(db.Float)
    gps_captured_at = db.Column(db.DateTime)
    gps_source = db.Column(db.String(24))
    device_type = db.Column(db.String(24))
    browser = db.Column(db.String(80))
    os_name = db.Column(db.String(80))
    user_agent = db.Column(db.String(500))
    session_id = db.Column(db.String(120), index=True)
    details = db.Column(db.Text)

    student = db.relationship("Student")

    __table_args__ = (
        db.Index("idx_student_audit_event_school_time", "school_id", "created_at"),
        db.Index("idx_student_audit_event_student_time", "student_id", "created_at"),
        db.Index("idx_student_audit_event_type_time", "event_type", "created_at"),
        db.Index("idx_student_audit_event_shift_time", "school_shift", "created_at"),
        db.Index("idx_student_audit_event_student_session_time", "student_id", "session_id", "created_at"),
    )


class StudentAuditRun(db.Model):
    """Immutable snapshot of an administrator-triggered student audit run."""

    __tablename__ = "student_audit_runs"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, nullable=True, index=True)
    run_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    completed_at = db.Column(db.DateTime)
    status = db.Column(db.String(24), nullable=False, default="completed")
    filters_json = db.Column(db.Text)
    completion_score = db.Column(db.Numeric(5, 2), nullable=False, default=0)
    total_events = db.Column(db.Integer, nullable=False, default=0)
    total_students = db.Column(db.Integer, nullable=False, default=0)
    total_findings = db.Column(db.Integer, nullable=False, default=0)
    critical_count = db.Column(db.Integer, nullable=False, default=0)
    high_count = db.Column(db.Integer, nullable=False, default=0)
    medium_count = db.Column(db.Integer, nullable=False, default=0)
    low_count = db.Column(db.Integer, nullable=False, default=0)
    informational_count = db.Column(db.Integer, nullable=False, default=0)
    duration_ms = db.Column(db.Integer)

    run_by = db.relationship("User")
    findings = db.relationship(
        "StudentAuditFinding",
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="StudentAuditFinding.id",
    )


class StudentAuditFinding(db.Model):
    """A finding points to evidence; resolving it never changes portal data."""

    __tablename__ = "student_audit_findings"

    id = db.Column(db.Integer, primary_key=True)
    audit_run_id = db.Column(db.Integer, db.ForeignKey("student_audit_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    school_id = db.Column(db.Integer, nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    resolved_at = db.Column(db.DateTime)
    resolved_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    severity = db.Column(db.String(24), nullable=False, index=True)
    status = db.Column(db.String(24), nullable=False, default="open", index=True)
    category = db.Column(db.String(80), nullable=False)
    title = db.Column(db.String(220), nullable=False)
    description = db.Column(db.Text)
    expected_value = db.Column(db.String(180))
    actual_value = db.Column(db.String(180))
    evidence = db.Column(db.Text)
    resolution_note = db.Column(db.Text)
    student_name = db.Column(db.String(180))
    student_code = db.Column(db.String(80))

    run = db.relationship("StudentAuditRun", back_populates="findings")
    student = db.relationship("Student")
    resolved_by = db.relationship("User")

    __table_args__ = (
        db.Index("idx_student_audit_finding_run_status", "audit_run_id", "status"),
        db.Index("idx_student_audit_finding_school_severity", "school_id", "severity"),
    )


def ensure_student_audit_schema():
    """Create the audit tables when a host starts Gunicorn without migrations."""
    # Startup migrations normally create these tables. Keep the compatibility
    # guard for recovery deployments, but do not run DDL and schema inspection
    # on every admin page request. The state is app-local so tests and separate
    # Flask app instances still initialize independently.
    if current_app.extensions.get(_SCHEMA_APP_STATE_KEY):
        return

    with _SCHEMA_LOCK:
        if current_app.extensions.get(_SCHEMA_APP_STATE_KEY):
            return

        tables = [
            StudentAuditEvent.__table__,
            StudentAuditRun.__table__,
            StudentAuditFinding.__table__,
        ]
        db.metadata.create_all(bind=db.engine, tables=tables)
        with db.engine.begin() as connection:
            inspector = inspect(connection)
            columns = {column["name"] for column in inspector.get_columns("student_audit_events")}
            if "school_shift" not in columns:
                dialect = connection.dialect.name
                if dialect == "postgresql":
                    connection.execute(text(
                        "ALTER TABLE student_audit_events "
                        "ADD COLUMN IF NOT EXISTS school_shift VARCHAR(20)"
                    ))
                elif dialect in {"mysql", "mariadb"}:
                    connection.execute(text(
                        "ALTER TABLE student_audit_events ADD COLUMN school_shift VARCHAR(20)"
                    ))
                else:
                    connection.execute(text(
                        "ALTER TABLE student_audit_events ADD COLUMN school_shift VARCHAR(20)"
                    ))
            shift_index = next(
                (
                    index
                    for index in StudentAuditEvent.__table__.indexes
                    if index.name == "idx_student_audit_event_shift_time"
                ),
                None,
            )
            if shift_index is not None:
                shift_index.create(bind=connection, checkfirst=True)
        current_app.extensions[_SCHEMA_APP_STATE_KEY] = True
