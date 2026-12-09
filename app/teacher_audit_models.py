"""Database models for the structured teacher audit trail."""

from datetime import datetime

from . import db


class TeacherAuditEvent(db.Model):
    """Structured, append-only activity record for the teacher portal."""

    __tablename__ = "teacher_audit_events"

    id = db.Column(db.Integer, primary_key=True)
    # Keep this nullable integer compatible with the legacy single-school
    # production schema; the multi-school layer can scope it when available.
    school_id = db.Column(db.Integer, nullable=True, index=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id", ondelete="SET NULL"), nullable=True, index=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    event_type = db.Column(db.String(40), nullable=False, index=True)
    action = db.Column(db.String(140), nullable=False)
    route = db.Column(db.String(255))
    method = db.Column(db.String(12))
    status = db.Column(db.String(32))
    duration_ms = db.Column(db.Integer)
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

    teacher = db.relationship("Teacher")
    actor = db.relationship("User")

    __table_args__ = (
        db.Index("idx_teacher_audit_event_school_time", "school_id", "created_at"),
        db.Index("idx_teacher_audit_event_teacher_time", "teacher_id", "created_at"),
        db.Index("idx_teacher_audit_event_type_time", "event_type", "created_at"),
        db.Index("idx_teacher_audit_event_teacher_session_time", "teacher_id", "session_id", "created_at"),
    )


class TeacherAuditRun(db.Model):
    """Immutable snapshot of one administrator-triggered full audit run."""

    __tablename__ = "teacher_audit_runs"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, nullable=True, index=True)
    run_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    completed_at = db.Column(db.DateTime)
    status = db.Column(db.String(24), nullable=False, default="completed")
    filters_json = db.Column(db.Text)
    completion_score = db.Column(db.Numeric(5, 2), nullable=False, default=0)
    total_assignments = db.Column(db.Integer, nullable=False, default=0)
    submitted_count = db.Column(db.Integer, nullable=False, default=0)
    draft_count = db.Column(db.Integer, nullable=False, default=0)
    missing_count = db.Column(db.Integer, nullable=False, default=0)
    total_findings = db.Column(db.Integer, nullable=False, default=0)
    critical_count = db.Column(db.Integer, nullable=False, default=0)
    high_count = db.Column(db.Integer, nullable=False, default=0)
    medium_count = db.Column(db.Integer, nullable=False, default=0)
    low_count = db.Column(db.Integer, nullable=False, default=0)
    informational_count = db.Column(db.Integer, nullable=False, default=0)
    duration_ms = db.Column(db.Integer)

    run_by = db.relationship("User")
    findings = db.relationship("TeacherAuditFinding", back_populates="run", cascade="all, delete-orphan", order_by="TeacherAuditFinding.id")


class TeacherAuditFinding(db.Model):
    """Finding captured by a run; resolving it never mutates source results."""

    __tablename__ = "teacher_audit_findings"

    id = db.Column(db.Integer, primary_key=True)
    audit_run_id = db.Column(db.Integer, db.ForeignKey("teacher_audit_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    school_id = db.Column(db.Integer, nullable=True, index=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id", ondelete="SET NULL"), nullable=True, index=True)
    assignment_id = db.Column(db.Integer, db.ForeignKey("teacher_result_assignments.id", ondelete="SET NULL"), nullable=True, index=True)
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
    teacher_name = db.Column(db.String(180))
    teacher_code = db.Column(db.String(80))
    academic_year_name = db.Column(db.String(120))
    exam_name = db.Column(db.String(180))
    level_name = db.Column(db.String(120))
    class_name = db.Column(db.String(120))
    subject_name = db.Column(db.String(180))

    run = db.relationship("TeacherAuditRun", back_populates="findings")
    teacher = db.relationship("Teacher")
    resolved_by = db.relationship("User")

    __table_args__ = (
        db.Index("idx_teacher_audit_finding_run_status", "audit_run_id", "status"),
        db.Index("idx_teacher_audit_finding_school_severity", "school_id", "severity"),
    )
