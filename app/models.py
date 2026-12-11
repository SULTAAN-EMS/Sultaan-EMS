import json
from datetime import datetime

from flask_login import UserMixin
from sqlalchemy import CheckConstraint, UniqueConstraint, text
from werkzeug.security import check_password_hash, generate_password_hash

from . import db


SUBJECT_KINDS = ("exam", "behavior")
DEFAULT_SUBJECT_KIND = "exam"


class TimestampMixin:
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class User(UserMixin, TimestampMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False, index=True)
    full_name = db.Column(db.String(150), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(
        db.Enum("super_admin", "admin", "staff", name="user_role_enum"),
        default="admin",
        nullable=False,
    )
    permissions = db.Column(db.Text)
    photo_path = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def can_manage_users(self):
        return self.role == "super_admin"

    def permission_set(self):
        if self.role == "super_admin":
            return {"*"}
        if not self.permissions:
            return set()
        try:
            value = json.loads(self.permissions)
        except (TypeError, ValueError):
            return set()
        return set(value if isinstance(value, list) else [])

    def has_permission(self, permission):
        return self.role == "super_admin" or permission in self.permission_set()

    def set_permissions(self, permissions):
        self.permissions = json.dumps(sorted(set(permissions or [])))


class AcademicYear(TimestampMixin, db.Model):
    __tablename__ = "academic_years"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    name = db.Column(db.String(30), unique=True, nullable=False)
    is_current = db.Column(db.Boolean, default=False, nullable=False)

    school = db.relationship("School", backref=db.backref("academic_years", lazy="dynamic"))


class AcademicYearLevel(TimestampMixin, db.Model):
    """Year-scoped level definition; legacy levels remain the compatibility source."""

    __tablename__ = "academic_year_levels"

    SCHOOL_STAGE_VALUES = ("secondary", "upper_primary", "lower_primary", "kindergarten")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    legacy_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_levels.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    name = db.Column(db.String(100), nullable=False)
    school_stage = db.Column(db.String(30), nullable=True, index=True)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    academic_year = db.relationship("AcademicYear", backref=db.backref("year_levels", lazy="dynamic"))
    legacy_level = db.relationship("AcademicLevel", backref=db.backref("year_scopes", lazy="dynamic"))
    attendance_active_days = db.relationship(
        "AcademicYearLevelAttendanceDay",
        back_populates="academic_year_level",
        cascade="all, delete-orphan",
        order_by="AcademicYearLevelAttendanceDay.weekday",
    )

    __table_args__ = (
        UniqueConstraint("academic_year_id", "name", name="uq_academic_year_level_name"),
    )


class AcademicYearClass(TimestampMixin, db.Model):
    """Year-scoped class definition under an AcademicYearLevel."""

    __tablename__ = "academic_year_classes"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    legacy_class_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_classes.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    name = db.Column(db.String(100), nullable=False)
    # NULL preserves legacy/unclassified classes until an administrator assigns a shift.
    school_shift = db.Column(db.String(20), nullable=True)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    academic_year_level = db.relationship(
        "AcademicYearLevel",
        backref=db.backref("year_classes", lazy="dynamic"),
    )
    legacy_class = db.relationship("AcademicClass", backref=db.backref("year_scopes", lazy="dynamic"))

    __table_args__ = (
        UniqueConstraint("academic_year_level_id", "name", name="uq_academic_year_class_name"),
    )


class AcademicYearLevelAttendanceDay(TimestampMixin, db.Model):
    """Language-independent active-day policy for one year-scoped level.

    ``weekday`` is the business identity. ``label`` is only a stable display
    fallback for the current UI and is never used for matching or validation.
    """

    __tablename__ = "academic_year_level_attendance_days"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    weekday = db.Column(db.Integer, nullable=False)
    label = db.Column(db.String(40), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    academic_year_level = db.relationship(
        "AcademicYearLevel",
        back_populates="attendance_active_days",
    )

    __table_args__ = (
        UniqueConstraint(
            "academic_year_level_id",
            "weekday",
            name="uq_academic_year_level_attendance_day_weekday",
        ),
        db.CheckConstraint(
            "weekday BETWEEN 0 AND 6",
            name="ck_academic_year_level_attendance_day_weekday",
        ),
    )


class AcademicYearLevelShiftAttendanceDay(TimestampMixin, db.Model):
    """Active-day policy for one year-scoped level and school shift."""

    __tablename__ = "academic_year_level_shift_attendance_days"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    school_shift = db.Column(db.String(20), nullable=False)
    weekday = db.Column(db.Integer, nullable=False)
    label = db.Column(db.String(40), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    __table_args__ = (
        UniqueConstraint(
            "academic_year_level_id",
            "school_shift",
            "weekday",
            name="uq_year_level_shift_attendance_day_weekday",
        ),
        db.CheckConstraint(
            "school_shift IN ('morning', 'afternoon')",
            name="ck_year_level_shift_attendance_day_shift",
        ),
        db.CheckConstraint(
            "weekday BETWEEN 0 AND 6",
            name="ck_year_level_shift_attendance_day_weekday",
        ),
    )


class AcademicYearSubject(TimestampMixin, db.Model):
    """Year + level scoped subject offering.

    Examination subjects may bridge to the legacy ``Subject`` identity used by
    existing results. Behavior subjects intentionally do not use that bridge.
    """

    __tablename__ = "academic_year_subjects"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    legacy_subject_id = db.Column(
        db.Integer,
        db.ForeignKey("subjects.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    name = db.Column(db.String(120), nullable=False)
    # Optional compact label used only by the Whole Class Results PDF.
    # The full subject name remains the canonical label everywhere else.
    pdf_short_name = db.Column(db.String(40), nullable=True)
    subject_kind = db.Column(
        db.String(20),
        nullable=False,
        default=DEFAULT_SUBJECT_KIND,
        server_default=text("'exam'"),
    )
    max_score = db.Column(db.Numeric(8, 3), default=100, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    academic_year = db.relationship("AcademicYear", backref=db.backref("year_subjects", lazy="dynamic"))
    academic_year_level = db.relationship(
        "AcademicYearLevel",
        backref=db.backref("year_subjects", lazy="dynamic"),
    )
    legacy_subject = db.relationship("Subject", backref=db.backref("year_scopes", lazy="dynamic"))

    __table_args__ = (
        UniqueConstraint(
            "academic_year_id",
            "academic_year_level_id",
            "name",
            name="uq_academic_year_subject_name",
        ),
        CheckConstraint(
            "subject_kind IN ('exam', 'behavior')",
            name="ck_academic_year_subject_kind",
        ),
        db.Index(
            "ix_academic_year_subject_scope_kind",
            "academic_year_id",
            "academic_year_level_id",
            "subject_kind",
        ),
    )


class AcademicYearClassSubjectExclusion(TimestampMixin, db.Model):
    """Exclude one level subject from one year-scoped class only."""

    __tablename__ = "academic_year_class_subject_exclusions"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    academic_year_class_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_classes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    academic_year_subject_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_subjects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    academic_year_class = db.relationship("AcademicYearClass")
    academic_year_subject = db.relationship("AcademicYearSubject")

    __table_args__ = (
        UniqueConstraint(
            "academic_year_class_id",
            "academic_year_subject_id",
            name="uq_year_class_subject_exclusion",
        ),
    )


class BehaviorConfiguration(TimestampMixin, db.Model):
    """Year-aware configuration root for the dedicated Behavior domain."""

    __tablename__ = "behavior_configurations"

    FREQUENCY_VALUES = ("daily", "weekly", "monthly", "ad_hoc")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_subject_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_subjects.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    frequency = db.Column(db.String(20), nullable=False, default="monthly")
    status = db.Column(db.String(20), nullable=False, default="active", index=True)
    annual_allocation = db.Column(db.Numeric(8, 3), nullable=False, default=0)
    behavior_attendance_scoring_enabled = db.Column(
        db.Boolean,
        nullable=False,
        default=True,
        server_default=text("TRUE"),
    )
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    # Legacy column retained so existing databases remain readable.
    activated_at = db.Column(db.DateTime, nullable=True)

    academic_year = db.relationship("AcademicYear")
    school = db.relationship("School", backref=db.backref("behavior_configurations", lazy="dynamic"))
    academic_year_level = db.relationship("AcademicYearLevel")
    behavior_subject = db.relationship("AcademicYearSubject")
    creator = db.relationship("User", foreign_keys=[created_by])
    academic_year_levels = db.relationship(
        "BehaviorConfigurationLevel",
        back_populates="behavior_configuration",
        cascade="all, delete-orphan",
        order_by="BehaviorConfigurationLevel.academic_year_level_id",
    )
    sessions = db.relationship(
        "BehaviorSession",
        back_populates="configuration",
        cascade="all, delete-orphan",
        order_by="BehaviorSession.sort_order, BehaviorSession.id",
    )
    categories = db.relationship(
        "BehaviorCategory",
        back_populates="configuration",
        cascade="all, delete-orphan",
        order_by="BehaviorCategory.sort_order, BehaviorCategory.id",
    )
    grade_scales = db.relationship(
        "BehaviorGradeScale",
        back_populates="configuration",
        cascade="all, delete-orphan",
        order_by="BehaviorGradeScale.sort_order, BehaviorGradeScale.min_score, BehaviorGradeScale.id",
    )
    attendance_statuses = db.relationship(
        "BehaviorAttendanceStatus",
        back_populates="configuration",
        cascade="all, delete-orphan",
        order_by="BehaviorAttendanceStatus.sort_order, BehaviorAttendanceStatus.id",
    )
    attendance_days = db.relationship(
        "BehaviorAttendanceDay",
        back_populates="configuration",
        cascade="all, delete-orphan",
        order_by="BehaviorAttendanceDay.weekday",
    )
    attendance_records = db.relationship(
        "BehaviorAttendanceRecord",
        back_populates="configuration",
    )

    __table_args__ = (
        UniqueConstraint(
            "academic_year_id",
            "academic_year_level_id",
            "academic_year_subject_id",
            name="uq_behavior_configuration_scope",
        ),
        db.CheckConstraint(
            "frequency IN ('daily', 'weekly', 'monthly', 'ad_hoc')",
            name="ck_behavior_configuration_frequency",
        ),
        # Legacy compatibility constraint. The application does not read this
        # column as a lifecycle state anymore.
        db.CheckConstraint(
            "status IN ('draft', 'active', 'archived')",
            name="ck_behavior_configuration_status",
        ),
        db.CheckConstraint(
            "annual_allocation >= 0",
            name="ck_behavior_configuration_allocation_nonnegative",
        ),
    )


class BehaviorGradeScale(TimestampMixin, db.Model):
    """Behavior-owned grade bands for one Behavior session.

    ``behavior_configuration_id`` remains as the historical parent scope, but
    the session is the grading authority. These bands are natural scores
    bounded by the selected session maximum; legacy configuration-only rows
    retain percentage compatibility. The nullable session link keeps older Behavior-owned rows
    readable until they are migrated or replaced.
    """

    __tablename__ = "behavior_grade_scales"

    id = db.Column(db.Integer, primary_key=True)
    behavior_configuration_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_configurations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    behavior_session_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_sessions.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    grade = db.Column(db.String(20), nullable=False)
    min_score = db.Column(db.Numeric(8, 3), nullable=False)
    max_score = db.Column(db.Numeric(8, 3), nullable=False)
    grade_point = db.Column(db.Numeric(6, 3), nullable=False, default=0)
    description = db.Column(db.String(160), nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    is_pass = db.Column(db.Boolean, nullable=False, default=True)

    configuration = db.relationship("BehaviorConfiguration", back_populates="grade_scales")
    session = db.relationship("BehaviorSession", back_populates="grade_scales")

    __table_args__ = (
        UniqueConstraint(
            "behavior_session_id",
            "grade",
            name="uq_behavior_grade_scale_session_grade",
        ),
        db.CheckConstraint(
            "min_score >= 0 AND max_score >= 0 AND min_score <= max_score",
            name="ck_behavior_grade_scale_raw_score_range",
        ),
        db.CheckConstraint(
            "grade_point >= 0",
            name="ck_behavior_grade_scale_point_nonnegative",
        ),
    )


class BehaviorSession(TimestampMixin, db.Model):
    """One Behavior allocation mapped to the canonical Exam or legacy ExamType."""

    __tablename__ = "behavior_sessions"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    behavior_configuration_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_configurations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    exam_type_id = db.Column(
        db.Integer,
        db.ForeignKey("exam_types.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    # Results Hub's ``exams`` table is the authoritative exam-type registry.
    # ``exam_type_id`` remains nullable for sessions created by the original
    # Behavior release against the legacy registry.
    exam_id = db.Column(
        db.Integer,
        db.ForeignKey("exams.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    session_label = db.Column(db.String(120), nullable=False)
    # Legacy sessions remain applicable to every class unless explicitly scoped.
    applicable_shift = db.Column(db.String(20), nullable=False, default="all", server_default="all")
    maximum_score = db.Column(db.Numeric(8, 3), nullable=False)
    # New sessions persist their two scoring allocations and the attendance
    # policy snapshot used to calculate them. Nullable keeps legacy sessions
    # readable without silently reinterpreting their historical scores.
    behavior_allocation = db.Column(db.Numeric(8, 3), nullable=True)
    attendance_allocation = db.Column(db.Numeric(8, 3), nullable=True)
    attendance_present_weight = db.Column(db.Numeric(8, 3), nullable=True)
    attendance_late_weight = db.Column(db.Numeric(8, 3), nullable=True)
    attendance_absent_weight = db.Column(db.Numeric(8, 3), nullable=True)
    # Immutable Attendance policy/calendar snapshots for normalized sessions.
    # Legacy sessions remain NULL and continue through the compatibility path.
    attendance_policy_snapshot = db.Column(db.Text, nullable=True)
    attendance_frequency_snapshot = db.Column(db.String(20), nullable=True)
    attendance_weekdays_snapshot = db.Column(db.String(32), nullable=True)
    scoring_policy_version = db.Column(db.String(40), nullable=True)
    period_start_date = db.Column(db.Date, nullable=True)
    period_end_date = db.Column(db.Date, nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    configuration = db.relationship("BehaviorConfiguration", back_populates="sessions")
    exam_type = db.relationship("ExamType")
    exam = db.relationship("Exam")
    grade_scales = db.relationship(
        "BehaviorGradeScale",
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="BehaviorGradeScale.sort_order, BehaviorGradeScale.min_score, BehaviorGradeScale.id",
    )
    events = db.relationship("BehaviorEvent", back_populates="session")
    revisions = db.relationship(
        "BehaviorSessionRevision",
        back_populates="session",
        order_by="BehaviorSessionRevision.revision_number.desc()",
    )

    __table_args__ = (
        UniqueConstraint(
            "behavior_configuration_id",
            "exam_type_id",
            name="uq_behavior_session_configuration_exam",
        ),
        UniqueConstraint(
            "behavior_configuration_id",
            "exam_id",
            name="uq_behavior_session_configuration_canonical_exam",
        ),
        db.CheckConstraint(
            "maximum_score > 0",
            name="ck_behavior_session_maximum_positive",
        ),
        db.CheckConstraint(
            "(behavior_allocation IS NULL AND attendance_allocation IS NULL) OR "
            "(behavior_allocation IS NOT NULL AND attendance_allocation IS NOT NULL "
            "AND behavior_allocation + attendance_allocation = maximum_score)",
            name="ck_behavior_session_allocation_total",
        ),
        db.CheckConstraint(
            "period_start_date IS NULL OR period_end_date IS NULL OR period_start_date <= period_end_date",
            name="ck_behavior_session_period_order",
        ),
    )


class BehaviorSessionRevision(db.Model):
    """Auditable before/after snapshot for an approved session scoring change."""

    __tablename__ = "behavior_session_revisions"

    id = db.Column(db.Integer, primary_key=True)
    behavior_session_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_sessions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    revision_number = db.Column(db.Integer, nullable=False)
    changed_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    changed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    reason = db.Column(db.String(500), nullable=False)
    before_snapshot = db.Column(db.Text, nullable=False)
    after_snapshot = db.Column(db.Text, nullable=False)
    attendance_rows_updated = db.Column(db.Integer, nullable=False, default=0)
    grade_scales_updated = db.Column(db.Integer, nullable=False, default=0)

    session = db.relationship("BehaviorSession", back_populates="revisions")
    changed_by = db.relationship("User", foreign_keys=[changed_by_id])

    __table_args__ = (
        UniqueConstraint(
            "behavior_session_id",
            "revision_number",
            name="uq_behavior_session_revision_number",
        ),
        db.CheckConstraint("revision_number >= 1", name="ck_behavior_session_revision_positive"),
        db.CheckConstraint("attendance_rows_updated >= 0", name="ck_behavior_session_revision_rows_nonnegative"),
        db.CheckConstraint("grade_scales_updated >= 0", name="ck_behavior_session_revision_grades_nonnegative"),
    )


class BehaviorConfigurationLevel(TimestampMixin, db.Model):
    """Canonical Academic-Year-Level membership for one Behavior configuration."""

    __tablename__ = "behavior_configuration_levels"

    id = db.Column(db.Integer, primary_key=True)
    behavior_configuration_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_configurations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    behavior_configuration = db.relationship(
        "BehaviorConfiguration",
        back_populates="academic_year_levels",
    )
    academic_year_level = db.relationship("AcademicYearLevel")

    __table_args__ = (
        UniqueConstraint(
            "behavior_configuration_id",
            "academic_year_level_id",
            name="uq_behavior_configuration_level",
        ),
    )


class BehaviorCategory(TimestampMixin, db.Model):
    """Configurable positive or negative behavior category."""

    __tablename__ = "behavior_categories"

    id = db.Column(db.Integer, primary_key=True)
    behavior_configuration_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_configurations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = db.Column(db.String(120), nullable=False)
    polarity = db.Column(db.String(10), nullable=False)
    description = db.Column(db.String(255), nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    configuration = db.relationship("BehaviorConfiguration", back_populates="categories")
    actions = db.relationship(
        "BehaviorAction",
        back_populates="category",
        cascade="all, delete-orphan",
        order_by="BehaviorAction.level_number, BehaviorAction.sort_order, BehaviorAction.id",
    )
    subcategories = db.relationship(
        "BehaviorSubCategory",
        back_populates="category",
        cascade="all, delete-orphan",
        order_by="BehaviorSubCategory.sort_order, BehaviorSubCategory.id",
    )

    __table_args__ = (
        UniqueConstraint(
            "behavior_configuration_id",
            "name",
            "polarity",
            name="uq_behavior_category_configuration_name_polarity",
        ),
        db.CheckConstraint(
            "polarity IN ('positive', 'negative')",
            name="ck_behavior_category_polarity",
        ),
    )


class BehaviorSubCategory(TimestampMixin, db.Model):
    """A second taxonomy level below a Behavior category."""

    __tablename__ = "behavior_subcategories"

    id = db.Column(db.Integer, primary_key=True)
    behavior_category_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_categories.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = db.Column(db.String(120), nullable=False)
    description = db.Column(db.String(255), nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    category = db.relationship("BehaviorCategory", back_populates="subcategories")
    actions = db.relationship(
        "BehaviorAction",
        back_populates="subcategory",
        cascade="all, delete-orphan",
        order_by="BehaviorAction.level_number, BehaviorAction.sort_order, BehaviorAction.id",
    )

    __table_args__ = (
        UniqueConstraint(
            "behavior_category_id",
            "name",
            name="uq_behavior_subcategory_category_name",
        ),
    )


class BehaviorAction(TimestampMixin, db.Model):
    """A category action/level whose points are copied onto each event."""

    __tablename__ = "behavior_actions"

    FREQUENCY_VALUES = ("daily", "weekly", "monthly", "ad_hoc")

    id = db.Column(db.Integer, primary_key=True)
    behavior_category_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_categories.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    behavior_subcategory_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_subcategories.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    name = db.Column(db.String(120), nullable=False)
    level_number = db.Column(db.Integer, nullable=False, default=1)
    points = db.Column(db.Numeric(8, 3), nullable=False)
    frequency = db.Column(db.String(20), nullable=False, default="ad_hoc")
    behavior_type = db.Column(
        db.String(30),
        nullable=False,
        default="direct_action",
        server_default=text("'direct_action'"),
    )
    # Phase 2F keeps the legacy storage values readable while exposing one
    # canonical response contract to the application layer.
    response_type = db.Column(db.String(30), nullable=True, index=True)
    response_required = db.Column(db.Boolean, nullable=False, default=False, server_default=text("FALSE"))
    rating_scale = db.Column(db.Integer, nullable=True)
    description = db.Column(db.String(255), nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    category = db.relationship("BehaviorCategory", back_populates="actions")
    subcategory = db.relationship("BehaviorSubCategory", back_populates="actions")
    events = db.relationship("BehaviorEvent", back_populates="action")
    choices = db.relationship(
        "BehaviorActionChoice",
        back_populates="action",
        cascade="all, delete-orphan",
        order_by="BehaviorActionChoice.sort_order, BehaviorActionChoice.id",
    )

    __table_args__ = (
        UniqueConstraint(
            "behavior_category_id",
            "name",
            "level_number",
            name="uq_behavior_action_category_name_level",
        ),
        db.CheckConstraint(
            "level_number > 0",
            name="ck_behavior_action_level_positive",
        ),
        db.CheckConstraint(
            "points > 0",
            name="ck_behavior_action_points_positive",
        ),
        db.CheckConstraint(
            "frequency IN ('daily', 'weekly', 'monthly', 'ad_hoc')",
            name="ck_behavior_action_frequency",
        ),
        db.CheckConstraint(
            "behavior_type IN ('direct_action', 'choice', 'selection', 'dropdown', 'rating', 'linear_scale', 'text_note')",
            name="ck_behavior_action_type",
        ),
    )


class BehaviorActionChoice(TimestampMixin, db.Model):
    """Administrator-defined choices for choice/rating Behavior actions."""

    __tablename__ = "behavior_action_choices"

    id = db.Column(db.Integer, primary_key=True)
    behavior_action_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_actions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    label = db.Column(db.String(120), nullable=False)
    points = db.Column(db.Numeric(8, 3), nullable=False, default=0)
    description = db.Column(db.String(255), nullable=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    action = db.relationship("BehaviorAction", back_populates="choices")

    __table_args__ = (
        UniqueConstraint(
            "behavior_action_id",
            "label",
            name="uq_behavior_action_choice_label",
        ),
        db.CheckConstraint(
            "points >= 0",
            name="ck_behavior_action_choice_points_nonnegative",
        ),
    )


class BehaviorEvent(TimestampMixin, db.Model):
    """Immutable official event ledger; voiding replaces hard deletion."""

    __tablename__ = "behavior_events"

    STATUS_VALUES = ("active", "voided")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    student_enrollment_id = db.Column(
        db.Integer,
        db.ForeignKey("student_enrollments.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    behavior_configuration_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_configurations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    behavior_session_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_sessions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    behavior_category_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_categories.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    behavior_action_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_actions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    behavior_action_choice_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_action_choices.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    polarity = db.Column(db.String(10), nullable=False)
    points_applied = db.Column(db.Numeric(8, 3), nullable=False)
    status = db.Column(db.String(10), nullable=False, default="active", index=True)
    occurred_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    notes = db.Column(db.Text, nullable=True)
    response_type_snapshot = db.Column(db.String(30), nullable=True)
    response_text = db.Column(db.Text, nullable=True)
    response_snapshot = db.Column(db.Text, nullable=True)
    response_display_snapshot = db.Column(db.Text, nullable=True)
    response_points = db.Column(db.Numeric(8, 3), nullable=True)
    action_points_snapshot = db.Column(db.Numeric(8, 3), nullable=True)
    response_rating = db.Column(db.Integer, nullable=True)
    response_rating_scale = db.Column(db.Integer, nullable=True)
    category_name_snapshot = db.Column(db.String(120), nullable=False)
    subcategory_name_snapshot = db.Column(db.String(120), nullable=True)
    action_name_snapshot = db.Column(db.String(120), nullable=False)
    action_level_snapshot = db.Column(db.Integer, nullable=False, default=1)
    session_label_snapshot = db.Column(db.String(120), nullable=False)
    idempotency_key = db.Column(db.String(120), nullable=True, index=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    voided_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    voided_at = db.Column(db.DateTime, nullable=True)
    void_reason = db.Column(db.String(255), nullable=True)

    student = db.relationship("Student", backref=db.backref("behavior_events", lazy="dynamic"))
    student_enrollment = db.relationship("StudentEnrollment", backref=db.backref("behavior_events", lazy="dynamic"))
    configuration = db.relationship("BehaviorConfiguration")
    session = db.relationship("BehaviorSession", back_populates="events")
    category = db.relationship("BehaviorCategory")
    action = db.relationship("BehaviorAction", back_populates="events")
    action_choice = db.relationship("BehaviorActionChoice")
    creator = db.relationship("User", foreign_keys=[created_by])
    voider = db.relationship("User", foreign_keys=[voided_by])

    __table_args__ = (
        db.Index(
            "idx_behavior_event_session_scope",
            "school_id",
            "behavior_configuration_id",
            "behavior_session_id",
            "status",
            "student_enrollment_id",
            "occurred_at",
        ),
        db.CheckConstraint(
            "polarity IN ('positive', 'negative')",
            name="ck_behavior_event_polarity",
        ),
        db.CheckConstraint(
            "points_applied >= 0",
            name="ck_behavior_event_points_nonnegative",
        ),
        db.CheckConstraint(
            "status IN ('active', 'voided')",
            name="ck_behavior_event_status",
        ),
        db.Index(
            "uq_behavior_event_idempotency_key",
            "idempotency_key",
            unique=True,
        ),
        db.Index(
            "idx_behavior_event_scope_student_session",
            "behavior_configuration_id",
            "student_enrollment_id",
            "behavior_session_id",
        ),
    )


class BehaviorAttendanceStatus(TimestampMixin, db.Model):
    """Configurable daily Attendance status inside one Behavior scope."""

    __tablename__ = "behavior_attendance_statuses"

    id = db.Column(db.Integer, primary_key=True)
    behavior_configuration_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_configurations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    key = db.Column(db.String(40), nullable=False)
    label = db.Column(db.String(120), nullable=False)
    polarity = db.Column(db.String(10), nullable=False, default="neutral")
    points = db.Column(db.Numeric(8, 3), nullable=False, default=0)
    contributes_to_behavior = db.Column(db.Boolean, nullable=False, default=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    configuration = db.relationship("BehaviorConfiguration", back_populates="attendance_statuses")
    records = db.relationship("BehaviorAttendanceRecord", back_populates="attendance_status")
    level_points = db.relationship(
        "BehaviorAttendanceStatusLevel",
        back_populates="status",
        cascade="all, delete-orphan",
        order_by="BehaviorAttendanceStatusLevel.academic_year_level_id",
    )

    __table_args__ = (
        UniqueConstraint(
            "behavior_configuration_id",
            "key",
            name="uq_behavior_attendance_status_configuration_key",
        ),
        db.CheckConstraint(
            "polarity IN ('positive', 'negative', 'neutral')",
            name="ck_behavior_attendance_status_polarity",
        ),
        db.CheckConstraint(
            "points >= 0",
            name="ck_behavior_attendance_status_points_nonnegative",
        ),
    )


class BehaviorAttendanceStatusLevel(TimestampMixin, db.Model):
    """Per-level Attendance point override for one configured status.

    The parent status keeps the legacy configuration-wide default. New and
    edited marks use this level-scoped value, so a six-day level can use
    0.125 while a five-day level uses 0.15 without either setting leaking into
    the other level.
    """

    __tablename__ = "behavior_attendance_status_levels"

    id = db.Column(db.Integer, primary_key=True)
    behavior_attendance_status_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_attendance_statuses.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


    behavior_configuration_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_configurations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    points = db.Column(db.Numeric(8, 3), nullable=False, default=0)

    status = db.relationship("BehaviorAttendanceStatus", back_populates="level_points")
    configuration = db.relationship("BehaviorConfiguration")
    academic_year_level = db.relationship("AcademicYearLevel")

    __table_args__ = (
        UniqueConstraint(
            "behavior_attendance_status_id",
            "academic_year_level_id",
            name="uq_behavior_attendance_status_level",
        ),
        UniqueConstraint(
            "behavior_configuration_id",
            "academic_year_level_id",
            "behavior_attendance_status_id",
            name="uq_behavior_attendance_status_level_configuration",
        ),
        db.CheckConstraint(
            "points >= 0",
            name="ck_behavior_attendance_status_level_points_nonnegative",
        ),
    )


class BehaviorAttendanceStatusShiftLevel(TimestampMixin, db.Model):
    """Per-status point override for one level and school shift."""

    __tablename__ = "behavior_attendance_status_shift_levels"

    id = db.Column(db.Integer, primary_key=True)
    behavior_attendance_status_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_attendance_statuses.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    behavior_configuration_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_configurations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    school_shift = db.Column(db.String(20), nullable=False)
    points = db.Column(db.Numeric(8, 3), nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint(
            "behavior_configuration_id",
            "academic_year_level_id",
            "behavior_attendance_status_id",
            "school_shift",
            name="uq_behavior_attendance_status_shift_level",
        ),
        db.CheckConstraint(
            "school_shift IN ('morning', 'afternoon')",
            name="ck_behavior_attendance_status_shift_level_shift",
        ),
        db.CheckConstraint(
            "points >= 0",
            name="ck_behavior_attendance_status_shift_level_points_nonnegative",
        ),
    )


class BehaviorAttendanceDay(TimestampMixin, db.Model):
    """School-day configuration for one Behavior scope."""

    __tablename__ = "behavior_attendance_days"

    id = db.Column(db.Integer, primary_key=True)
    behavior_configuration_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_configurations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    weekday = db.Column(db.Integer, nullable=False)
    label = db.Column(db.String(40), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    configuration = db.relationship("BehaviorConfiguration", back_populates="attendance_days")

    __table_args__ = (
        UniqueConstraint(
            "behavior_configuration_id",
            "weekday",
            name="uq_behavior_attendance_day_configuration_weekday",
        ),
        db.CheckConstraint(
            "weekday BETWEEN 0 AND 6",
            name="ck_behavior_attendance_day_weekday",
        ),
    )


class BehaviorAttendanceClosure(TimestampMixin, db.Model):
    """An official no-attendance day for a Behavior session and school scope."""

    __tablename__ = "behavior_attendance_closures"

    id = db.Column(db.Integer, primary_key=True)
    academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id", ondelete="RESTRICT"), nullable=False, index=True)
    behavior_configuration_id = db.Column(db.Integer, db.ForeignKey("behavior_configurations.id", ondelete="RESTRICT"), nullable=False, index=True)
    behavior_session_id = db.Column(db.Integer, db.ForeignKey("behavior_sessions.id", ondelete="RESTRICT"), nullable=False, index=True)
    attendance_date = db.Column(db.Date, nullable=False, index=True)
    scope_type = db.Column(db.String(12), nullable=False)
    school_shift = db.Column(db.String(20), nullable=True)
    academic_year_level_id = db.Column(db.Integer, db.ForeignKey("academic_year_levels.id", ondelete="RESTRICT"), nullable=True, index=True)
    academic_year_class_id = db.Column(db.Integer, db.ForeignKey("academic_year_classes.id", ondelete="RESTRICT"), nullable=True, index=True)
    closure_kind = db.Column(db.String(24), nullable=False)
    reason = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(10), nullable=False, default="active", server_default="active", index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    voided_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    voided_at = db.Column(db.DateTime, nullable=True)
    void_reason = db.Column(db.String(255), nullable=True)

    academic_year = db.relationship("AcademicYear")
    configuration = db.relationship("BehaviorConfiguration")
    session = db.relationship("BehaviorSession")
    level = db.relationship("AcademicYearLevel")
    school_class = db.relationship("AcademicYearClass")
    creator = db.relationship("User", foreign_keys=[created_by_id])
    updater = db.relationship("User", foreign_keys=[updated_by_id])
    voider = db.relationship("User", foreign_keys=[voided_by_id])

    __table_args__ = (
        db.CheckConstraint("scope_type IN ('all', 'shift', 'level', 'class')", name="ck_behavior_attendance_closure_scope"),
        db.CheckConstraint("status IN ('active', 'voided')", name="ck_behavior_attendance_closure_status"),
        db.CheckConstraint("closure_kind IN ('holiday', 'emergency', 'special', 'other')", name="ck_behavior_attendance_closure_kind"),
    )


class BehaviorAttendanceRecord(TimestampMixin, db.Model):
    """One daily Attendance mark for one enrollment and Behavior session."""

    __tablename__ = "behavior_attendance_records"

    STATUS_VALUES = ("active", "voided")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    student_enrollment_id = db.Column(
        db.Integer,
        db.ForeignKey("student_enrollments.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    behavior_configuration_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_configurations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    behavior_session_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_sessions.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_class_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_classes.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    attendance_date = db.Column(db.Date, nullable=False, index=True)
    attendance_time = db.Column(db.Time, nullable=True)
    arrival_time = db.Column(db.Time, nullable=True)
    late_by_minutes = db.Column(db.Integer, nullable=True)
    status_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_attendance_statuses.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    behavior_attendance_closure_id = db.Column(
        db.Integer,
        db.ForeignKey("behavior_attendance_closures.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    status_key_snapshot = db.Column(db.String(40), nullable=False)
    status_label_snapshot = db.Column(db.String(120), nullable=False)
    polarity = db.Column(db.String(10), nullable=False, default="neutral")
    points_applied = db.Column(db.Numeric(8, 3), nullable=False, default=0)
    note = db.Column(db.String(255), nullable=True)
    note_is_auto_generated = db.Column(
        db.Boolean,
        nullable=False,
        default=False,
        server_default=text("FALSE"),
    )
    marked_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    status = db.Column(db.String(10), nullable=False, default="active", index=True)
    voided_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    voided_at = db.Column(db.DateTime, nullable=True)
    void_reason = db.Column(db.String(255), nullable=True)
    deleted_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    deletion_reason = db.Column(db.String(255), nullable=True)

    student = db.relationship("Student")
    student_enrollment = db.relationship("StudentEnrollment")
    configuration = db.relationship("BehaviorConfiguration", back_populates="attendance_records")
    session = db.relationship("BehaviorSession")
    academic_year = db.relationship("AcademicYear")
    academic_year_level = db.relationship("AcademicYearLevel")
    academic_year_class = db.relationship("AcademicYearClass")
    attendance_status = db.relationship("BehaviorAttendanceStatus", back_populates="records")
    closure = db.relationship("BehaviorAttendanceClosure")
    marked_by = db.relationship("User", foreign_keys=[marked_by_id])
    voider = db.relationship("User", foreign_keys=[voided_by])
    deleter = db.relationship("User", foreign_keys=[deleted_by])

    __table_args__ = (
        UniqueConstraint(
            "student_enrollment_id",
            "behavior_session_id",
            "attendance_date",
            name="uq_behavior_attendance_enrollment_session_date",
        ),
        db.Index(
            "idx_behavior_attendance_monthly_scope",
            "school_id",
            "behavior_configuration_id",
            "behavior_session_id",
            "status",
            "deleted_at",
            "attendance_date",
            "student_enrollment_id",
        ),
        db.CheckConstraint(
            "polarity IN ('positive', 'negative', 'neutral')",
            name="ck_behavior_attendance_record_polarity",
        ),
        db.CheckConstraint(
            "points_applied >= 0",
            name="ck_behavior_attendance_record_points_nonnegative",
        ),
        db.CheckConstraint(
            "status IN ('active', 'voided')",
            name="ck_behavior_attendance_record_status",
        ),
    )


class BehaviorAttendanceDeletion(db.Model):
    """Read-only tombstone for a permanently deleted Attendance record.

    The source Attendance row is hard-deleted and can no longer affect any
    score or operational view. This independent snapshot exists only so an
    authorised administrator can review what was removed.
    """

    __tablename__ = "behavior_attendance_deletions"

    id = db.Column(db.Integer, primary_key=True)
    original_record_id = db.Column(db.Integer, nullable=False, index=True)
    student_id = db.Column(db.Integer, nullable=True, index=True)
    student_enrollment_id = db.Column(db.Integer, nullable=True, index=True)
    behavior_configuration_id = db.Column(db.Integer, nullable=True, index=True)
    behavior_session_id = db.Column(db.Integer, nullable=True, index=True)
    academic_year_id = db.Column(db.Integer, nullable=True, index=True)
    academic_year_level_id = db.Column(db.Integer, nullable=True, index=True)
    academic_year_class_id = db.Column(db.Integer, nullable=True, index=True)
    student_name = db.Column(db.String(180), nullable=False)
    student_code = db.Column(db.String(80), nullable=False)
    mother_name = db.Column(db.String(180), nullable=True)
    class_name = db.Column(db.String(120), nullable=True)
    session_label = db.Column(db.String(120), nullable=True)
    attendance_date = db.Column(db.Date, nullable=False, index=True)
    attendance_time = db.Column(db.Time, nullable=True)
    arrival_time = db.Column(db.Time, nullable=True)
    late_by_minutes = db.Column(db.Integer, nullable=True)
    status_key = db.Column(db.String(40), nullable=False)
    status_label = db.Column(db.String(120), nullable=False)
    original_status = db.Column(db.String(10), nullable=False)
    polarity = db.Column(db.String(10), nullable=False)
    points_applied = db.Column(db.Numeric(8, 3), nullable=False, default=0)
    note = db.Column(db.String(255), nullable=True)
    void_reason = db.Column(db.String(255), nullable=True)
    deletion_reason = db.Column(db.String(255), nullable=False)
    deleted_by_username = db.Column(db.String(80), nullable=False)
    deleted_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


class ExamMarkingConfiguration(TimestampMixin, db.Model):
    """Default maximum mark for one exact year-aware exam context."""

    __tablename__ = "exam_marking_configurations"

    id = db.Column(db.Integer, primary_key=True)
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    exam_id = db.Column(
        db.Integer,
        db.ForeignKey("exams.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    default_full_marks = db.Column(db.Numeric(8, 3), nullable=False)

    academic_year = db.relationship("AcademicYear")
    academic_year_level = db.relationship("AcademicYearLevel")
    exam = db.relationship("Exam")

    __table_args__ = (
        UniqueConstraint(
            "academic_year_id",
            "academic_year_level_id",
            "exam_id",
            name="uq_exam_marking_configuration_scope",
        ),
        db.CheckConstraint(
            "default_full_marks > 0",
            name="ck_exam_marking_configuration_full_marks_positive",
        ),
    )


class PromotionRule(TimestampMixin, db.Model):
    """Exam-aware promotion policy for one year-aware academic level.

    This is intentionally separate from ``StudentEnrollment.academic_outcome``.
    Enrollment outcomes describe lifecycle transitions; this model describes
    the policy used when an academic evaluation is performed.
    """

    __tablename__ = "promotion_rules"

    id = db.Column(db.Integer, primary_key=True)
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Nullable only for legacy Phase 3B rules. New rules created through the
    # admin workflow must always be tied to one explicit Results Exam.
    exam_id = db.Column(
        db.Integer,
        db.ForeignKey("exams.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    overall_pass_threshold = db.Column(db.Numeric(6, 3), default=50, nullable=False)
    critical_subject_pass_threshold = db.Column(db.Numeric(6, 3), default=50, nullable=False)

    academic_year = db.relationship("AcademicYear", backref=db.backref("promotion_rules", lazy="dynamic"))
    academic_year_level = db.relationship("AcademicYearLevel", backref=db.backref("promotion_rules", lazy="dynamic"))
    exam = db.relationship("Exam")
    critical_subjects = db.relationship(
        "PromotionRuleCriticalSubject",
        back_populates="promotion_rule",
        cascade="all, delete-orphan",
        order_by="PromotionRuleCriticalSubject.id",
    )

    __table_args__ = (
        UniqueConstraint(
            "academic_year_id",
            "academic_year_level_id",
            "exam_id",
            name="uq_promotion_rule_year_level_exam",
        ),
        db.CheckConstraint(
            "overall_pass_threshold >= 0 AND overall_pass_threshold <= 100",
            name="ck_promotion_rule_overall_threshold",
        ),
        db.CheckConstraint(
            "critical_subject_pass_threshold >= 0 AND critical_subject_pass_threshold <= 100",
            name="ck_promotion_rule_critical_threshold",
        ),
    )


class PromotionRuleCriticalSubject(db.Model):
    """One year-aware subject selected as critical for a promotion rule."""

    __tablename__ = "promotion_rule_critical_subjects"

    id = db.Column(db.Integer, primary_key=True)
    promotion_rule_id = db.Column(
        db.Integer,
        db.ForeignKey("promotion_rules.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    academic_year_subject_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_subjects.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    promotion_rule = db.relationship("PromotionRule", back_populates="critical_subjects")
    academic_year_subject = db.relationship("AcademicYearSubject")

    __table_args__ = (
        UniqueConstraint(
            "promotion_rule_id",
            "academic_year_subject_id",
            name="uq_promotion_rule_critical_subject",
        ),
    )


class AcademicLevel(TimestampMixin, db.Model):
    __tablename__ = "academic_levels"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)


class AcademicClass(TimestampMixin, db.Model):
    __tablename__ = "academic_classes"

    id = db.Column(db.Integer, primary_key=True)
    academic_level_id = db.Column(db.Integer, db.ForeignKey("academic_levels.id"), nullable=False)
    name = db.Column(db.String(80), nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    academic_level = db.relationship("AcademicLevel", backref=db.backref("classes", lazy="dynamic"))

    __table_args__ = (
        UniqueConstraint("academic_level_id", "name", name="uq_level_class"),
    )


class AcademicSection(TimestampMixin, db.Model):
    __tablename__ = "academic_sections"

    id = db.Column(db.Integer, primary_key=True)
    academic_class_id = db.Column(db.Integer, db.ForeignKey("academic_classes.id"), nullable=False)
    name = db.Column(db.String(80), nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    academic_class = db.relationship("AcademicClass", backref=db.backref("sections", lazy="dynamic"))

    __table_args__ = (
        UniqueConstraint("academic_class_id", "name", name="uq_class_section"),
    )


class SchoolClass(TimestampMixin, db.Model):
    __tablename__ = "school_classes"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    description = db.Column(db.String(255))


class Subject(TimestampMixin, db.Model):
    __tablename__ = "subjects"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    name = db.Column(db.String(120), nullable=False)
    academic_level_id = db.Column(db.Integer, db.ForeignKey("academic_levels.id"), nullable=True)
    max_score = db.Column(db.Numeric(8, 3), default=100, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    academic_level = db.relationship("AcademicLevel", backref=db.backref("subjects", lazy="dynamic"))
    school = db.relationship("School", backref=db.backref("subjects", lazy="dynamic"))

    __table_args__ = (
        UniqueConstraint("name", "academic_level_id", name="uq_subject_level"),
    )


class Exam(TimestampMixin, db.Model):
    __tablename__ = "exams"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    name = db.Column(db.String(150), nullable=False)
    short_code = db.Column(db.String(20), nullable=True)  # e.g., "MT1", "MT2", "FIN"
    academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id"), nullable=False)
    
    # Exam type configuration
    weight_percentage = db.Column(db.Float, default=0.0)  # Weight in final grade calculation
    sort_order = db.Column(db.Integer, default=0)  # Order in which exams appear
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    # Explicit administrator-controlled final-evaluation flag. It is never
    # inferred from the exam name or sort order.
    is_final_evaluation = db.Column(db.Boolean, default=False, nullable=False)
    
    # New academic hierarchy fields
    academic_level_id = db.Column(db.Integer, db.ForeignKey("academic_levels.id"), nullable=True)
    academic_class_id = db.Column(db.Integer, db.ForeignKey("academic_classes.id"), nullable=True)
    academic_section_id = db.Column(db.Integer, db.ForeignKey("academic_sections.id"), nullable=True)
    
    is_published = db.Column(db.Boolean, default=False, nullable=False)

    academic_year = db.relationship("AcademicYear")
    school = db.relationship("School", backref=db.backref("exams", lazy="dynamic"))
    academic_level = db.relationship("AcademicLevel")
    academic_class = db.relationship("AcademicClass")
    academic_section = db.relationship("AcademicSection")

    __table_args__ = (
        UniqueConstraint("name", "academic_year_id", name="uq_exam_year"),
    )


book_item_branches = db.Table(
    "book_item_branches",
    db.Column("book_id", db.Integer, db.ForeignKey("book_library_items.id", ondelete="CASCADE"), primary_key=True),
    db.Column("branch_id", db.Integer, db.ForeignKey("book_branches.id", ondelete="CASCADE"), primary_key=True),
)

book_branch_print_centers = db.Table(
    "book_branch_print_centers",
    db.Column("branch_id", db.Integer, db.ForeignKey("book_branches.id", ondelete="CASCADE"), primary_key=True),
    db.Column("print_center_id", db.Integer, db.ForeignKey("book_print_centers.id", ondelete="CASCADE"), primary_key=True),
)

class BookLibraryItem(TimestampMixin, db.Model):
    """A school book with private file storage and explicit public visibility."""

    __tablename__ = "book_library_items"

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False, index=True)
    level = db.Column(db.String(20), nullable=False, index=True)
    class_name = db.Column(db.String(40), nullable=False, default="Dhammaan")
    subject = db.Column(db.String(120), nullable=False, default="Dhammaan", index=True)
    scope = db.Column(db.String(20), nullable=False)
    book_kind = db.Column(db.String(20), nullable=False, default="textbook", server_default="textbook")
    catalog_type = db.Column(db.String(20), nullable=False, default="unassigned", server_default="unassigned", index=True)
    description = db.Column(db.Text, nullable=False, default="")
    cover_storage_name = db.Column(db.String(255), nullable=True)
    pdf_storage_name = db.Column(db.String(255), nullable=False, unique=True)
    original_filename = db.Column(db.String(255), nullable=False)
    size_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    page_count = db.Column(db.Integer, nullable=False, default=0)
    is_visible = db.Column(db.Boolean, nullable=False, default=True, index=True)
    read_count = db.Column(db.Integer, nullable=False, default=0)
    download_count = db.Column(db.Integer, nullable=False, default=0)

    branches = db.relationship("BookBranch", secondary=book_item_branches, back_populates="books", order_by="BookBranch.name")

    __table_args__ = (
        db.CheckConstraint("scope IN ('level', 'class', 'subject')", name="ck_book_library_scope"),
        db.CheckConstraint("catalog_type IN ('national', 'local', 'unassigned')", name="ck_book_library_catalog_type"),
        db.CheckConstraint("page_count >= 0", name="ck_book_library_pages_nonnegative"),
        db.CheckConstraint("size_bytes >= 0", name="ck_book_library_size_nonnegative"),
    )


class BookSubjectCatalog(TimestampMixin, db.Model):
    """Book-only subject availability, optionally limited to selected classes."""

    __tablename__ = "book_subject_catalog"

    id = db.Column(db.Integer, primary_key=True)
    level = db.Column(db.String(20), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    class_names = db.Column(db.JSON, nullable=False, default=list)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    __table_args__ = (UniqueConstraint("level", "name", name="uq_book_subject_level_name"),)


class BookBranch(TimestampMixin, db.Model):
    """A school branch that owns a local book catalog."""

    __tablename__ = "book_branches"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(140), nullable=False, unique=True, index=True)
    slug = db.Column(db.String(160), nullable=False, unique=True)
    region = db.Column(db.String(120), nullable=True)
    address = db.Column(db.String(300), nullable=True)
    phone = db.Column(db.String(40), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    books = db.relationship("BookLibraryItem", secondary=book_item_branches, back_populates="branches")
    print_centers = db.relationship("BookPrintCenter", secondary=book_branch_print_centers, back_populates="branches", order_by="BookPrintCenter.name")


class BookPrintCenter(TimestampMixin, db.Model):
    """A print shop serving one or more school branches."""

    __tablename__ = "book_print_centers"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False, index=True)
    phone = db.Column(db.String(40), nullable=False)
    whatsapp = db.Column(db.String(40), nullable=True)
    address = db.Column(db.String(300), nullable=False)
    map_url = db.Column(db.String(500), nullable=True)
    logo_url = db.Column(db.String(700), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    branches = db.relationship("BookBranch", secondary=book_branch_print_centers, back_populates="print_centers")
class Student(TimestampMixin, db.Model):
    __tablename__ = "students"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)

    # ✅ THIS IS THE ID USERS TYPE (3007)
    student_code = db.Column(db.String(50), unique=True, nullable=False, index=True)

    full_name = db.Column(db.String(180), nullable=False)
    mother_name = db.Column(db.String(180))
    phone = db.Column(db.String(40))
    # Used exclusively by the per-level results analytics report.
    gender = db.Column(db.String(10), nullable=True)

    # Legacy fields for backward compatibility during migration
    class_id = db.Column(db.Integer, db.ForeignKey("school_classes.id"), nullable=True)
    # This is a legacy placement snapshot.  It may be cleared when an
    # archived Academic Year is permanently purged; StudentEnrollment remains
    # the authoritative historical placement record.
    academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id"), nullable=True)
    level = db.Column(db.String(80))
    section = db.Column(db.String(80))

    # New academic hierarchy fields
    academic_level_id = db.Column(db.Integer, db.ForeignKey("academic_levels.id"), nullable=True)
    academic_class_id = db.Column(db.Integer, db.ForeignKey("academic_classes.id"), nullable=True)
    academic_section_id = db.Column(db.Integer, db.ForeignKey("academic_sections.id"), nullable=True)

    photo_path = db.Column(db.String(255))
    note = db.Column(db.Text)
    # The student's reusable result-portal signature. Existing complaint
    # records keep their own historical signature_data unchanged.
    saved_signature_data = db.Column(db.Text, nullable=True)

    is_result_locked = db.Column(db.Boolean, default=False, nullable=False)
    lock_reason = db.Column(db.String(255))
    lock_admin_message = db.Column(db.Text, nullable=True)
    lock_admin_message_at = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    school_class = db.relationship("SchoolClass")
    school = db.relationship("School", backref=db.backref("students", lazy="dynamic"))
    academic_year = db.relationship("AcademicYear")
    academic_level = db.relationship("AcademicLevel")
    academic_class = db.relationship("AcademicClass")
    academic_section = db.relationship("AcademicSection")
    code_aliases = db.relationship(
        "StudentCodeAlias",
        back_populates="student",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    # ✅ FIX: allow system to use "student_id" in queries safely
    @property
    def student_id(self):
        return self.student_code


class StudentPortalAccessCode(TimestampMixin, db.Model):
    """Private four-character code used with the public student portal ID."""

    __tablename__ = "student_portal_access_codes"

    STATUS_VALUES = ("draft", "pending", "approved", "revoked")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    code_value = db.Column(db.String(4), nullable=False, unique=True, index=True)
    code_hash = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="draft", index=True)
    source = db.Column(db.String(20), nullable=False, default="generated")
    is_active = db.Column(db.Boolean, nullable=False, default=False, index=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    generated_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    last_used_at = db.Column(db.DateTime, nullable=True)
    failed_attempts = db.Column(db.Integer, nullable=False, default=0)
    notes = db.Column(db.String(300), nullable=True)

    student = db.relationship("Student", backref=db.backref("portal_access_code", uselist=False), passive_deletes=True)
    school = db.relationship("School", backref=db.backref("portal_access_codes", lazy="dynamic"))
    approved_by = db.relationship("User", foreign_keys=[approved_by_id])
    generated_by = db.relationship("User", foreign_keys=[generated_by_id])
    updated_by = db.relationship("User", foreign_keys=[updated_by_id])

    __table_args__ = (
        db.CheckConstraint(
            "status IN ('draft', 'pending', 'approved', 'revoked')",
            name="ck_student_portal_access_code_status",
        ),
        db.CheckConstraint("length(code_value) = 4", name="ck_student_portal_access_code_length"),
    )


class StudentPortalAccessPolicy(TimestampMixin, db.Model):
    """Optional scope override for the global student portal code policy."""

    __tablename__ = "student_portal_access_policies"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    academic_year_class_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_classes.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    school_shift = db.Column(db.String(20), nullable=True, index=True)
    is_enabled = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    academic_year = db.relationship("AcademicYear")
    school = db.relationship("School", backref=db.backref("portal_access_policies", lazy="dynamic"))
    academic_year_level = db.relationship("AcademicYearLevel")
    academic_year_class = db.relationship("AcademicYearClass")
    created_by = db.relationship("User", foreign_keys=[created_by_id])
    updated_by = db.relationship("User", foreign_keys=[updated_by_id])


class StudentCodeAlias(TimestampMixin, db.Model):
    """Historical student IDs that should continue resolving to one identity.

    ``Student.student_code`` remains the canonical current ID.  This table is
    deliberately separate so changing an ID never rewrites historical audit,
    result, attendance, or generated-record data.
    """

    __tablename__ = "student_code_aliases"

    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    old_code = db.Column(db.String(50), unique=True, nullable=False, index=True)
    new_code = db.Column(db.String(50), nullable=False)
    changed_by_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    student = db.relationship("Student", back_populates="code_aliases")
    changed_by = db.relationship("User")


class StudentEnrollment(TimestampMixin, db.Model):
    """Historical academic placement for a permanent Student identity.

    This is the authoritative placement history for a requested academic
    year.  The legacy placement fields on ``Student`` are intentionally kept
    as a compatibility snapshot for older imports, integrations, and display
    paths; they must not override a matching enrollment or describe a
    different historical year.
    """

    __tablename__ = "student_enrollments"

    STATUS_VALUES = ("active", "completed", "transferred", "withdrawn", "archived")
    OUTCOME_VALUES = ("pending", "passed", "failed", "promoted", "repeated", "graduated")
    SOURCE_VALUES = ("backfill", "manual", "import", "transfer", "promotion", "repeat")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_class_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_classes.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_section_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_sections.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )

    status = db.Column(db.String(20), nullable=False, default="active", index=True)
    academic_outcome = db.Column(db.String(20), nullable=False, default="pending", index=True)
    enrollment_source = db.Column(db.String(20), nullable=False, default="manual", index=True)
    previous_enrollment_id = db.Column(
        db.Integer,
        db.ForeignKey("student_enrollments.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    enrolled_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    exited_at = db.Column(db.DateTime, nullable=True)
    notes = db.Column(db.Text, nullable=True)

    student = db.relationship(
        "Student",
        backref=db.backref("enrollments", lazy="dynamic"),
        passive_deletes=True,
    )
    academic_year = db.relationship("AcademicYear", backref=db.backref("enrollments", lazy="dynamic"))
    academic_year_level = db.relationship("AcademicYearLevel")
    academic_year_class = db.relationship("AcademicYearClass")
    academic_section = db.relationship("AcademicSection")
    previous_enrollment = db.relationship(
        "StudentEnrollment",
        remote_side=[id],
        backref=db.backref("next_enrollments", lazy="dynamic"),
    )

    __table_args__ = (
        UniqueConstraint(
            "student_id",
            "academic_year_id",
            name="uq_student_enrollment_student_year",
        ),
        db.Index(
            "idx_student_enrollment_scope_status",
            "school_id",
            "academic_year_id",
            "academic_year_level_id",
            "academic_year_class_id",
            "status",
        ),
        db.CheckConstraint(
            "status IN ('active', 'completed', 'transferred', 'withdrawn', 'archived')",
            name="ck_student_enrollment_status",
        ),
        db.CheckConstraint(
            "academic_outcome IN ('pending', 'passed', 'failed', 'promoted', 'repeated', 'graduated')",
            name="ck_student_enrollment_outcome",
        ),
        db.CheckConstraint(
            "enrollment_source IN ('backfill', 'manual', 'import', 'transfer', 'promotion', 'repeat')",
            name="ck_student_enrollment_source",
        ),
        db.Index(
            "idx_student_enrollment_year_level_class",
            "academic_year_id",
            "academic_year_level_id",
            "academic_year_class_id",
        ),
    )


class StudentEnrollmentMovement(TimestampMixin, db.Model):
    """Immutable audit trail for enrollment placement movements.

    A local transfer updates one ``StudentEnrollment`` in place, while a
    cross-year move creates a new enrollment. This ledger preserves both
    placements in either case without changing result or attendance history.
    """

    __tablename__ = "student_enrollment_movements"

    MOVEMENT_VALUES = (
        "local_transfer",
        "cross_year_transfer",
        "promotion",
        "repeat",
    )

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    enrollment_id = db.Column(
        db.Integer,
        db.ForeignKey("student_enrollments.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    movement_type = db.Column(db.String(30), nullable=False, index=True)

    from_academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id", ondelete="RESTRICT"), nullable=False)
    from_academic_year_level_id = db.Column(db.Integer, db.ForeignKey("academic_year_levels.id", ondelete="RESTRICT"), nullable=False)
    from_academic_year_class_id = db.Column(db.Integer, db.ForeignKey("academic_year_classes.id", ondelete="RESTRICT"), nullable=False)
    from_academic_section_id = db.Column(db.Integer, db.ForeignKey("academic_sections.id", ondelete="SET NULL"), nullable=True)

    to_academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id", ondelete="RESTRICT"), nullable=False)
    to_academic_year_level_id = db.Column(db.Integer, db.ForeignKey("academic_year_levels.id", ondelete="RESTRICT"), nullable=False)
    to_academic_year_class_id = db.Column(db.Integer, db.ForeignKey("academic_year_classes.id", ondelete="RESTRICT"), nullable=False)
    to_academic_section_id = db.Column(db.Integer, db.ForeignKey("academic_sections.id", ondelete="SET NULL"), nullable=True)

    reason = db.Column(db.String(255), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    moved_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    performed_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)

    student = db.relationship("Student")
    enrollment = db.relationship("StudentEnrollment", backref=db.backref("movements", lazy="dynamic"))
    from_academic_year = db.relationship("AcademicYear", foreign_keys=[from_academic_year_id])
    from_academic_year_level = db.relationship("AcademicYearLevel", foreign_keys=[from_academic_year_level_id])
    from_academic_year_class = db.relationship("AcademicYearClass", foreign_keys=[from_academic_year_class_id])
    from_academic_section = db.relationship("AcademicSection", foreign_keys=[from_academic_section_id])
    to_academic_year = db.relationship("AcademicYear", foreign_keys=[to_academic_year_id])
    to_academic_year_level = db.relationship("AcademicYearLevel", foreign_keys=[to_academic_year_level_id])
    to_academic_year_class = db.relationship("AcademicYearClass", foreign_keys=[to_academic_year_class_id])
    to_academic_section = db.relationship("AcademicSection", foreign_keys=[to_academic_section_id])
    performer = db.relationship("User", foreign_keys=[performed_by])

    __table_args__ = (
        db.CheckConstraint(
            "movement_type IN ('local_transfer', 'cross_year_transfer', 'promotion', 'repeat')",
            name="ck_student_enrollment_movement_type",
        ),
        db.Index(
            "idx_student_enrollment_movement_student_time",
            "student_id",
            "moved_at",
        ),
    )


class PromotionEvaluation(TimestampMixin, db.Model):
    """Immutable evidence snapshot for one promotion evaluation attempt."""

    __tablename__ = "promotion_evaluations"

    OUTCOME_VALUES = ("PASS", "FAIL")
    STATUS_VALUES = ("EVALUATED", "INCOMPLETE", "INVALID", "NOT_EVALUATED")

    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    student_enrollment_id = db.Column(
        db.Integer,
        db.ForeignKey("student_enrollments.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # The selected exam is the explicit evaluation context.  It is nullable
    # only for legacy Phase 3B snapshots created before Phase 3C.
    exam_id = db.Column(
        db.Integer,
        db.ForeignKey("exams.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    promotion_rule_id = db.Column(
        db.Integer,
        db.ForeignKey("promotion_rules.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    promotion_rule_snapshot_json = db.Column(db.Text, nullable=False, default="{}")
    evaluation_context_json = db.Column(db.Text, nullable=False, default="{}")
    overall_percentage = db.Column(db.Numeric(8, 3), nullable=True)
    base_outcome = db.Column(db.String(4), nullable=True)
    final_outcome = db.Column(db.String(4), nullable=True)
    evaluation_status = db.Column(
        db.String(20),
        nullable=False,
        default="NOT_EVALUATED",
        index=True,
    )
    critical_subject_results_json = db.Column(db.Text, nullable=False, default="[]")
    override_reason = db.Column(db.String(80), nullable=True)
    evaluated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    student = db.relationship("Student", backref=db.backref("promotion_evaluations", lazy="dynamic"))
    student_enrollment = db.relationship(
        "StudentEnrollment",
        backref=db.backref("promotion_evaluations", lazy="dynamic"),
    )
    academic_year = db.relationship("AcademicYear")
    academic_year_level = db.relationship("AcademicYearLevel")
    exam = db.relationship("Exam")
    promotion_rule = db.relationship("PromotionRule")

    __table_args__ = (
        db.CheckConstraint(
            "base_outcome IS NULL OR base_outcome IN ('PASS', 'FAIL')",
            name="ck_promotion_evaluation_base_outcome",
        ),
        db.CheckConstraint(
            "final_outcome IS NULL OR final_outcome IN ('PASS', 'FAIL')",
            name="ck_promotion_evaluation_final_outcome",
        ),
        db.CheckConstraint(
            "evaluation_status IN ('EVALUATED', 'INCOMPLETE', 'INVALID', 'NOT_EVALUATED')",
            name="ck_promotion_evaluation_status",
        ),
        db.Index(
            "idx_promotion_evaluation_scope",
            "academic_year_id",
            "academic_year_level_id",
            "student_id",
            "evaluated_at",
        ),
    )


class PromotionOutcomeApplication(TimestampMixin, db.Model):
    """Explicit, auditable use of one immutable promotion evaluation.

    A snapshot is evidence only.  This ledger records the separate action an
    authorized administrator took after reviewing that evidence, so applying
    an outcome can never rewrite the snapshot or be silently repeated.
    """

    __tablename__ = "promotion_outcome_applications"

    OUTCOME_VALUES = ("passed", "failed")
    ACTION_VALUES = ("outcome", "promotion", "repeat", "graduation")
    STATUS_VALUES = ("APPLIED", "TRANSITIONED", "GRADUATED")

    id = db.Column(db.Integer, primary_key=True)
    promotion_evaluation_id = db.Column(
        db.Integer,
        db.ForeignKey("promotion_evaluations.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
        index=True,
    )
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    source_enrollment_id = db.Column(
        db.Integer,
        db.ForeignKey("student_enrollments.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    applied_outcome = db.Column(db.String(10), nullable=False)
    action = db.Column(db.String(20), nullable=False, default="outcome")
    application_status = db.Column(db.String(20), nullable=False, default="APPLIED", index=True)
    destination_enrollment_id = db.Column(
        db.Integer,
        db.ForeignKey("student_enrollments.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    movement_id = db.Column(
        db.Integer,
        db.ForeignKey("student_enrollment_movements.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    applied_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    applied_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    notes = db.Column(db.Text, nullable=True)

    promotion_evaluation = db.relationship(
        "PromotionEvaluation",
        backref=db.backref("outcome_application", uselist=False),
    )
    student = db.relationship("Student")
    source_enrollment = db.relationship("StudentEnrollment", foreign_keys=[source_enrollment_id])
    destination_enrollment = db.relationship("StudentEnrollment", foreign_keys=[destination_enrollment_id])
    movement = db.relationship("StudentEnrollmentMovement")
    performer = db.relationship("User", foreign_keys=[applied_by])

    __table_args__ = (
        db.CheckConstraint(
            "applied_outcome IN ('passed', 'failed')",
            name="ck_promotion_outcome_application_outcome",
        ),
        db.CheckConstraint(
            "action IN ('outcome', 'promotion', 'repeat', 'graduation')",
            name="ck_promotion_outcome_application_action",
        ),
        db.CheckConstraint(
            "application_status IN ('APPLIED', 'TRANSITIONED', 'GRADUATED')",
            name="ck_promotion_outcome_application_status",
        ),
    )


class Result(TimestampMixin, db.Model):
    __tablename__ = "results"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)

    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False)
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="CASCADE"), nullable=False)
    subject_id = db.Column(db.Integer, db.ForeignKey("subjects.id"), nullable=False)

    score = db.Column(db.Numeric(8, 3), nullable=False)
    grade_override = db.Column(db.String(20))
    comment = db.Column(db.String(255))
    is_published = db.Column(db.Boolean, default=True, nullable=False)

    student = db.relationship("Student", backref=db.backref("results", cascade="all, delete-orphan"))
    school = db.relationship("School", backref=db.backref("results", lazy="dynamic"))
    exam = db.relationship("Exam")
    subject = db.relationship("Subject")

    __table_args__ = (
        UniqueConstraint("student_id", "exam_id", "subject_id", name="uq_student_exam_subject"),
        db.Index(
            "idx_results_exam_published_student",
            "school_id",
            "exam_id",
            "is_published",
            "student_id",
        ),
    )


class Setting(TimestampMixin, db.Model):
    __tablename__ = "settings"

    key = db.Column(db.String(80), primary_key=True)
    value = db.Column(db.Text)


class StudentFeedback(TimestampMixin, db.Model):
    """A student's result-portal feedback submission."""

    __tablename__ = "student_feedback"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="SET NULL"), nullable=True, index=True)
    ref_number = db.Column(db.String(40), unique=True, nullable=False, index=True)
    rating = db.Column(db.Integer, nullable=False)
    reaction = db.Column(db.String(20), nullable=False)
    comment = db.Column(db.Text, nullable=False)
    read_by_student = db.Column(db.Boolean, default=True, nullable=False, index=True)
    delivered_at = db.Column(db.DateTime, nullable=True, index=True)
    read_at = db.Column(db.DateTime, nullable=True, index=True)

    student = db.relationship("Student", backref=db.backref("feedback_entries", cascade="all, delete-orphan"))
    school = db.relationship("School", backref=db.backref("feedback_entries", lazy="dynamic"))
    exam = db.relationship("Exam")


class StudentComplaint(TimestampMixin, db.Model):
    """A signed result-portal complaint awaiting Education Office review."""

    __tablename__ = "student_complaints"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="SET NULL"), nullable=True, index=True)
    ref_number = db.Column(db.String(40), unique=True, nullable=False, index=True)
    complaint_type = db.Column(db.String(20), nullable=False, index=True)
    subject_name = db.Column(db.String(120))
    details = db.Column(db.Text, nullable=False)
    signature_data = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default="pending", nullable=False, index=True)
    read_by_student = db.Column(db.Boolean, default=True, nullable=False, index=True)
    delivered_at = db.Column(db.DateTime, nullable=True, index=True)
    read_at = db.Column(db.DateTime, nullable=True, index=True)

    student = db.relationship("Student", backref=db.backref("complaint_entries", cascade="all, delete-orphan"))
    school = db.relationship("School", backref=db.backref("complaint_entries", lazy="dynamic"))
    exam = db.relationship("Exam")


class StudentFeedbackReply(TimestampMixin, db.Model):
    __tablename__ = "student_feedback_replies"

    id = db.Column(db.Integer, primary_key=True)
    feedback_id = db.Column(db.Integer, db.ForeignKey("student_feedback.id", ondelete="CASCADE"), nullable=False, index=True)
    admin_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    office_name = db.Column(db.String(150), nullable=False, default="Xafiiska Waxbarashada")
    message = db.Column(db.Text, nullable=False)

    feedback = db.relationship("StudentFeedback", backref=db.backref("replies", cascade="all, delete-orphan", order_by="StudentFeedbackReply.created_at.asc()"))
    admin = db.relationship("User")


class StudentComplaintReply(TimestampMixin, db.Model):
    __tablename__ = "student_complaint_replies"

    id = db.Column(db.Integer, primary_key=True)
    complaint_id = db.Column(db.Integer, db.ForeignKey("student_complaints.id", ondelete="CASCADE"), nullable=False, index=True)
    admin_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    office_name = db.Column(db.String(150), nullable=False, default="Xafiiska Waxbarashada")
    message = db.Column(db.Text, nullable=False)

    complaint = db.relationship("StudentComplaint", backref=db.backref("replies", cascade="all, delete-orphan", order_by="StudentComplaintReply.created_at.asc()"))
    admin = db.relationship("User")


class GradeScale(TimestampMixin, db.Model):
    __tablename__ = "grade_scales"

    id = db.Column(db.Integer, primary_key=True)
    grade = db.Column(db.String(20), nullable=False)
    min_score = db.Column(db.Numeric(8, 3), nullable=False)
    max_score = db.Column(db.Numeric(8, 3), nullable=False)
    comment = db.Column(db.String(120), nullable=False)
    grade_point = db.Column(db.Numeric(6, 3), default=0, nullable=False)
    is_pass = db.Column(db.Boolean, default=True, nullable=False)
    badge_color = db.Column(db.String(20), default="#10b981", nullable=False)
    text_color = db.Column(db.String(20), default="#ffffff", nullable=False)
    background_color = db.Column(db.String(20), default="#ecfdf5", nullable=False)
    border_color = db.Column(db.String(20), default="#10b981", nullable=False)
    # Independent colour for the descriptive comment (for example, "Outstanding").
    # Keep this separate from badge_color so a grade badge can be restyled without
    # making its explanatory text unreadable.
    comment_color = db.Column(db.String(20), default="#065f46", nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        db.Index('idx_grade_scale_exam_id', 'exam_id'),
        db.Index('idx_grade_scale_min_score', 'min_score'),
        db.Index('idx_grade_scale_max_score', 'max_score'),
        db.Index('idx_grade_scale_is_active', 'is_active'),
    )


class ReportVerification(TimestampMixin, db.Model):
    __tablename__ = "report_verifications"

    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(120), unique=True, nullable=False, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False)
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="CASCADE"), nullable=False)
    is_valid = db.Column(db.Boolean, default=True, nullable=False)

    student = db.relationship("Student")
    exam = db.relationship("Exam")

    __table_args__ = (
        UniqueConstraint("student_id", "exam_id", name="uq_report_student_exam"),
    )


class AttendanceRecord(TimestampMixin, db.Model):
    __tablename__ = "attendance_records"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id"), nullable=False, index=True)
    
    # Hall Exam Attendance fields
    exam_hall_id = db.Column(db.Integer, db.ForeignKey("exam_halls.id", ondelete="CASCADE"), nullable=True, index=True)
    subject_id = db.Column(db.Integer, db.ForeignKey("subjects.id", ondelete="CASCADE"), nullable=True, index=True)
    # New attendance is scoped to the scheduled exam sitting.  This remains
    # nullable so historical records created before timetable support stay valid.
    exam_session_id = db.Column(db.Integer, db.ForeignKey("exam_sessions.id", ondelete="CASCADE"), nullable=True, index=True)
    exam_type_id = db.Column(db.Integer, db.ForeignKey("exam_types.id", ondelete="SET NULL"), nullable=True, index=True)
    recorded_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    # Legacy fields for backward compatibility
    class_id = db.Column(db.Integer, db.ForeignKey("school_classes.id"), nullable=True, index=True)
    academic_level_id = db.Column(db.Integer, db.ForeignKey("academic_levels.id"), nullable=True)
    academic_class_id = db.Column(db.Integer, db.ForeignKey("academic_classes.id"), nullable=True)
    academic_section_id = db.Column(db.Integer, db.ForeignKey("academic_sections.id"), nullable=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="SET NULL"), index=True)
    attendance_date = db.Column(db.Date, default=datetime.utcnow, nullable=False, index=True)
    
    status = db.Column(
        db.String(50),
        default="present",
        nullable=False,
        index=True,
    )
    note = db.Column(db.String(255))
    marked_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    student = db.relationship("Student")
    school = db.relationship("School", backref=db.backref("attendance_records", lazy="dynamic"))
    academic_year = db.relationship("AcademicYear")
    school_class = db.relationship("SchoolClass")
    academic_level = db.relationship("AcademicLevel")
    academic_class = db.relationship("AcademicClass")
    academic_section = db.relationship("AcademicSection")
    exam = db.relationship("Exam")
    marked_by = db.relationship("User")
    
    exam_hall = db.relationship("ExamHall")
    subject = db.relationship("Subject")
    exam_session = db.relationship("ExamSession")
    exam_type = db.relationship("ExamType")

    __table_args__ = (
        db.Index(
            "idx_attendance_result_scope",
            "school_id",
            "academic_year_id",
            "exam_id",
            "student_id",
            "subject_id",
            "recorded_at",
        ),
        UniqueConstraint(
            "student_id",
            "exam_hall_id",
            "subject_id",
            "exam_session_id",
            name="uq_student_hall_subject_session_attendance",
        ),
    )


class IdCardIssue(TimestampMixin, db.Model):
    __tablename__ = "id_card_issues"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    token = db.Column(db.String(120), unique=True, nullable=False, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id"), nullable=False, index=True)
    # An exam-scoped card keeps the QR verification and seating plan on the
    # same canonical exam. Nullable preserves older general cards until they
    # are regenerated with an explicit exam selection.
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="SET NULL"), nullable=True, index=True)
    issue_date = db.Column(db.Date, nullable=False)
    expiry_date = db.Column(db.Date)
    valid_from_at = db.Column(db.DateTime)
    expires_at = db.Column(db.DateTime)
    status = db.Column(
        db.Enum("Active", "Inactive", "Expired", "Blocked", name="id_card_issue_status_enum"),
        default="Active",
        nullable=False,
        index=True,
    )
    template_name = db.Column(db.String(80), default="default", nullable=False)

    student = db.relationship("Student")
    school = db.relationship("School", backref=db.backref("id_card_issues", lazy="dynamic"))
    academic_year = db.relationship("AcademicYear")
    exam = db.relationship("Exam")

    __table_args__ = (
        UniqueConstraint("student_id", "academic_year_id", "exam_id", name="uq_id_card_student_year_exam"),
    )


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    username = db.Column(db.String(80), nullable=False)
    ip_address = db.Column(db.String(80))
    action = db.Column(db.String(120), nullable=False)
    details = db.Column(db.Text)


teacher_subjects = db.Table(
    "teacher_subjects",
    db.Column("teacher_id", db.Integer, db.ForeignKey("teachers.id", ondelete="CASCADE"), primary_key=True),
    db.Column("subject_id", db.Integer, db.ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True),
)

teacher_classes = db.Table(
    "teacher_classes",
    db.Column("teacher_id", db.Integer, db.ForeignKey("teachers.id", ondelete="CASCADE"), primary_key=True),
    db.Column("class_id", db.Integer, db.ForeignKey("academic_classes.id", ondelete="CASCADE"), primary_key=True),
)

teacher_sections = db.Table(
    "teacher_sections",
    db.Column("teacher_id", db.Integer, db.ForeignKey("teachers.id", ondelete="CASCADE"), primary_key=True),
    db.Column("section_id", db.Integer, db.ForeignKey("academic_sections.id", ondelete="CASCADE"), primary_key=True),
)

teacher_academic_levels = db.Table(
    "teacher_academic_levels",
    db.Column("teacher_id", db.Integer, db.ForeignKey("teachers.id", ondelete="CASCADE"), primary_key=True),
    db.Column("academic_level_id", db.Integer, db.ForeignKey("academic_levels.id", ondelete="CASCADE"), primary_key=True),
)


class Teacher(TimestampMixin, db.Model):
    __tablename__ = "teachers"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    teacher_id = db.Column(db.String(50), unique=True, nullable=False, index=True)
    teacher_code = db.Column(db.String(50), unique=True, nullable=False, index=True)
    full_name = db.Column(db.String(180), nullable=False)
    gender = db.Column(db.Enum("Male", "Female", "Other", name="teacher_gender_enum"), nullable=True)
    phone = db.Column(db.String(40))
    email = db.Column(db.String(120))
    address = db.Column(db.Text)
    emergency_contact = db.Column(db.String(180))
    employment_date = db.Column(db.Date)
    employment_type = db.Column(
        db.Enum("Full Time", "Part Time", "Contract", name="teacher_employment_type_enum"),
        default="Full Time",
        nullable=False,
    )
    qualification = db.Column(db.String(255))
    years_experience = db.Column(db.Integer, default=0, nullable=False)
    department = db.Column(db.String(120))
    employment_status = db.Column(
        db.Enum("Active", "Inactive", name="teacher_employment_status_enum"),
        default="Active",
        nullable=False,
    )
    school_level = db.Column(
        db.Enum("Primary", "Middle", "Secondary", "High School", name="teacher_school_level_enum"),
        nullable=True,
    )
    photo_path = db.Column(db.String(255))
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), unique=True)
    force_password_change = db.Column(db.Boolean, default=False, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    last_login_at = db.Column(db.DateTime)
    last_logout_at = db.Column(db.DateTime)

    user = db.relationship("User", backref=db.backref("teacher_profile", uselist=False))
    school = db.relationship("School", backref=db.backref("teachers", lazy="dynamic"))
    subjects = db.relationship("Subject", secondary=teacher_subjects, backref=db.backref("assigned_teachers", lazy="dynamic"))
    classes = db.relationship("AcademicClass", secondary=teacher_classes, backref=db.backref("assigned_teachers", lazy="dynamic"))
    sections = db.relationship("AcademicSection", secondary=teacher_sections, backref=db.backref("assigned_teachers", lazy="dynamic"))
    academic_levels = db.relationship("AcademicLevel", secondary=teacher_academic_levels, backref=db.backref("assigned_teachers", lazy="dynamic"))


class TeacherResultAssignment(TimestampMixin, db.Model):
    """Administrator-defined scope and submission policy for teacher marks."""

    __tablename__ = "teacher_result_assignments"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id", ondelete="CASCADE"), nullable=False, index=True)
    academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id", ondelete="CASCADE"), nullable=False, index=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="CASCADE"), nullable=False, index=True)
    class_id = db.Column(db.Integer, db.ForeignKey("academic_classes.id", ondelete="CASCADE"), nullable=False, index=True)
    subject_id = db.Column(db.Integer, db.ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False, index=True)
    deadline_at = db.Column(db.DateTime, nullable=True, index=True)
    max_submissions = db.Column(db.Integer, nullable=False, default=1)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    deleted_previous_is_active = db.Column(db.Boolean, nullable=True)

    teacher = db.relationship("Teacher")
    school = db.relationship("School", backref=db.backref("teacher_result_assignments", lazy="dynamic"))
    academic_year = db.relationship("AcademicYear")
    exam = db.relationship("Exam")
    school_class = db.relationship("AcademicClass")
    subject = db.relationship("Subject")
    submissions = db.relationship("TeacherResultSubmission", back_populates="assignment", cascade="all, delete-orphan")

    __table_args__ = (
        UniqueConstraint("teacher_id", "academic_year_id", "exam_id", "class_id", "subject_id", name="uq_teacher_result_assignment_scope"),
        db.Index(
            "idx_teacher_result_assignment_active_lookup",
            "school_id",
            "teacher_id",
            "is_active",
            "deleted_at",
        ),
        db.CheckConstraint("max_submissions >= 1", name="ck_teacher_result_assignment_max_submissions"),
    )


class TeacherResultSubmission(TimestampMixin, db.Model):
    """One teacher's reviewable mark sheet for an assignment."""

    __tablename__ = "teacher_result_submissions"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    assignment_id = db.Column(db.Integer, db.ForeignKey("teacher_result_assignments.id", ondelete="CASCADE"), nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="draft", index=True)
    submission_count = db.Column(db.Integer, nullable=False, default=0)
    submitted_at = db.Column(db.DateTime, nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewer_note = db.Column(db.String(500), nullable=True)

    assignment = db.relationship("TeacherResultAssignment", back_populates="submissions")
    reviewed_by = db.relationship("User")
    marks = db.relationship("TeacherResultMark", back_populates="submission", cascade="all, delete-orphan", order_by="TeacherResultMark.student_id")

    __table_args__ = (
        UniqueConstraint("assignment_id", name="uq_teacher_result_submission_assignment"),
        db.CheckConstraint("status IN ('draft', 'submitted', 'approved', 'reopened')", name="ck_teacher_result_submission_status"),
        db.CheckConstraint("submission_count >= 0", name="ck_teacher_result_submission_count"),
    )


class TeacherResultMark(TimestampMixin, db.Model):
    """Per-student mark state; only approved scores enter official result reports."""

    __tablename__ = "teacher_result_marks"

    id = db.Column(db.Integer, primary_key=True)
    submission_id = db.Column(db.Integer, db.ForeignKey("teacher_result_submissions.id", ondelete="CASCADE"), nullable=False, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    score = db.Column(db.Numeric(8, 3), nullable=True)
    comment = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(16), nullable=False, default="draft")
    last_action = db.Column(db.String(16), nullable=True)
    last_action_at = db.Column(db.DateTime, nullable=True)
    last_action_by_id = db.Column(db.Integer, nullable=True)

    submission = db.relationship("TeacherResultSubmission", back_populates="marks")
    student = db.relationship("Student")

    __table_args__ = (
        UniqueConstraint("submission_id", "student_id", name="uq_teacher_result_mark_student"),
        db.CheckConstraint("score IS NULL OR score >= 0", name="ck_teacher_result_mark_nonnegative"),
        db.CheckConstraint("status IN ('draft', 'submitted', 'approved')", name="ck_teacher_result_mark_status"),
    )


class TeacherResultMarkRevision(db.Model):
    """Immutable snapshot of a score change made in teacher result entry."""

    __tablename__ = "teacher_result_mark_revisions"

    id = db.Column(db.Integer, primary_key=True)
    mark_id = db.Column(db.Integer, db.ForeignKey("teacher_result_marks.id", ondelete="SET NULL"), nullable=True, index=True)
    submission_id = db.Column(db.Integer, db.ForeignKey("teacher_result_submissions.id", ondelete="SET NULL"), nullable=True, index=True)
    assignment_id = db.Column(db.Integer, db.ForeignKey("teacher_result_assignments.id", ondelete="SET NULL"), nullable=True, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="SET NULL"), nullable=True, index=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    student_name = db.Column(db.String(180), nullable=False)
    student_code = db.Column(db.String(50), nullable=False)
    actor_name = db.Column(db.String(150), nullable=False)
    previous_score = db.Column(db.Numeric(8, 3), nullable=True)
    next_score = db.Column(db.Numeric(8, 3), nullable=True)
    action = db.Column(db.String(16), nullable=False)
    is_change = db.Column(db.Boolean, nullable=False, default=False)
    entry_status = db.Column(db.String(16), nullable=False)
    submission_attempt = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    mark = db.relationship("TeacherResultMark")
    submission = db.relationship("TeacherResultSubmission")
    assignment = db.relationship("TeacherResultAssignment")
    student = db.relationship("Student")
    actor = db.relationship("User")

    __table_args__ = (
        db.CheckConstraint("action IN ('entered', 'edited', 'cleared')", name="ck_teacher_result_mark_revision_action"),
        db.CheckConstraint("entry_status IN ('draft', 'submitted')", name="ck_teacher_result_mark_revision_status"),
        db.CheckConstraint("submission_attempt IS NULL OR submission_attempt >= 1", name="ck_teacher_result_mark_revision_attempt"),
    )


class TeacherResultMissingMarkReport(TimestampMixin, db.Model):
    """Teacher's documented reason for a student who has no score yet."""

    __tablename__ = "teacher_result_missing_mark_reports"

    id = db.Column(db.Integer, primary_key=True)
    assignment_id = db.Column(db.Integer, db.ForeignKey("teacher_result_assignments.id", ondelete="CASCADE"), nullable=False, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id", ondelete="CASCADE"), nullable=False, index=True)
    reported_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reason = db.Column(db.String(32), nullable=False)
    note = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(16), nullable=False, default="open", index=True)
    resolved_at = db.Column(db.DateTime, nullable=True)
    resolved_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    resolved_by_mark_id = db.Column(db.Integer, db.ForeignKey("teacher_result_marks.id", ondelete="SET NULL"), nullable=True)

    assignment = db.relationship("TeacherResultAssignment")
    student = db.relationship("Student")
    teacher = db.relationship("Teacher")
    reported_by = db.relationship("User", foreign_keys=[reported_by_id])
    resolved_by = db.relationship("User", foreign_keys=[resolved_by_id])
    resolved_by_mark = db.relationship("TeacherResultMark")

    __table_args__ = (
        UniqueConstraint("assignment_id", "student_id", name="uq_teacher_result_missing_report_student"),
        db.CheckConstraint(
            "reason IN ('absent', 'paper_lost', 'paper_damaged', 'paper_unreadable', 'other')",
            name="ck_teacher_result_missing_report_reason",
        ),
        db.CheckConstraint("status IN ('open', 'resolved')", name="ck_teacher_result_missing_report_status"),
    )


class TeacherResultEvent(db.Model):
    """Append-only audit event for teacher result-entry and review workflows."""

    __tablename__ = "teacher_result_events"

    id = db.Column(db.Integer, primary_key=True)
    assignment_id = db.Column(db.Integer, db.ForeignKey("teacher_result_assignments.id", ondelete="SET NULL"), nullable=True, index=True)
    submission_id = db.Column(db.Integer, db.ForeignKey("teacher_result_submissions.id", ondelete="SET NULL"), nullable=True, index=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id", ondelete="SET NULL"), nullable=True, index=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    event_type = db.Column(db.String(40), nullable=False, index=True)
    status_from = db.Column(db.String(20))
    status_to = db.Column(db.String(20))
    marks_count = db.Column(db.Integer, nullable=False, default=0)
    note = db.Column(db.String(500))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    teacher_name = db.Column(db.String(150), nullable=False)
    teacher_code = db.Column(db.String(40))
    actor_name = db.Column(db.String(150))
    academic_year_name = db.Column(db.String(40), nullable=False)
    exam_name = db.Column(db.String(150), nullable=False)
    level_name = db.Column(db.String(100))
    class_name = db.Column(db.String(100), nullable=False)
    subject_name = db.Column(db.String(150), nullable=False)

    assignment = db.relationship("TeacherResultAssignment")
    submission = db.relationship("TeacherResultSubmission")
    teacher = db.relationship("Teacher")
    actor = db.relationship("User")


class StudentClub(TimestampMixin, db.Model):
    """An administrator-managed extracurricular club."""

    __tablename__ = "student_clubs"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False, unique=True)
    description = db.Column(db.String(500))
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)


class ClubTeam(TimestampMixin, db.Model):
    """A school-year cohort whose members may come from different classes."""

    __tablename__ = "club_teams"

    id = db.Column(db.Integer, primary_key=True)
    academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id", ondelete="RESTRICT"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    academic_year = db.relationship("AcademicYear")
    memberships = db.relationship("ClubTeamMembership", back_populates="team", order_by="ClubTeamMembership.start_date, ClubTeamMembership.id")
    assignments = db.relationship("ClubTeamLeaderAssignment", back_populates="team", order_by="ClubTeamLeaderAssignment.start_date, ClubTeamLeaderAssignment.id")

    __table_args__ = (UniqueConstraint("academic_year_id", "name", name="uq_club_team_year_name"),)


class ClubTeamMembership(TimestampMixin, db.Model):
    """Effective-dated membership; moving a learner closes, never rewrites, history."""

    __tablename__ = "club_team_memberships"

    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("club_teams.id", ondelete="RESTRICT"), nullable=False, index=True)
    enrollment_id = db.Column(db.Integer, db.ForeignKey("student_enrollments.id", ondelete="RESTRICT"), nullable=False, index=True)
    start_date = db.Column(db.Date, nullable=False, default=lambda: datetime.utcnow().date())
    end_date = db.Column(db.Date, nullable=True, index=True)
    assigned_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    team = db.relationship("ClubTeam", back_populates="memberships")
    enrollment = db.relationship("StudentEnrollment")
    assigned_by = db.relationship("User")

    __table_args__ = (db.CheckConstraint("end_date IS NULL OR end_date >= start_date", name="ck_club_membership_dates"),)


class ClubTeamLeaderAssignment(TimestampMixin, db.Model):
    """Dated club/leader rotation history for a team."""

    __tablename__ = "club_team_leader_assignments"

    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("club_teams.id", ondelete="RESTRICT"), nullable=False, index=True)
    club_id = db.Column(db.Integer, db.ForeignKey("student_clubs.id", ondelete="RESTRICT"), nullable=False, index=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id", ondelete="RESTRICT"), nullable=False, index=True)
    start_date = db.Column(db.Date, nullable=False, default=lambda: datetime.utcnow().date())
    end_date = db.Column(db.Date, nullable=True, index=True)
    assigned_by_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    transfer_note = db.Column(db.String(255))

    team = db.relationship("ClubTeam", back_populates="assignments")
    club = db.relationship("StudentClub")
    teacher = db.relationship("Teacher")
    assigned_by = db.relationship("User")

    __table_args__ = (
        db.CheckConstraint("end_date IS NULL OR end_date >= start_date", name="ck_club_assignment_dates"),
        db.Index("idx_club_assignment_leader_dates", "teacher_id", "start_date", "end_date"),
    )


class TeacherPermission(db.Model):
    __tablename__ = "teacher_permissions"

    id = db.Column(db.Integer, primary_key=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id", ondelete="CASCADE"), nullable=False, index=True)
    permission = db.Column(db.String(80), nullable=False)

    teacher = db.relationship("Teacher", backref=db.backref("permission_rows", cascade="all, delete-orphan"))

    __table_args__ = (
        UniqueConstraint("teacher_id", "permission", name="uq_teacher_permission"),
    )


class TeacherActivity(db.Model):
    __tablename__ = "teacher_activities"

    id = db.Column(db.Integer, primary_key=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    action = db.Column(db.String(120), nullable=False)
    details = db.Column(db.Text)
    ip_address = db.Column(db.String(80))

    teacher = db.relationship("Teacher", backref=db.backref("activities", cascade="all, delete-orphan", order_by="TeacherActivity.created_at.desc()"))


class TeacherCodeSequence(db.Model):
    __tablename__ = "teacher_code_sequences"

    id = db.Column(db.Integer, primary_key=True)
    prefix = db.Column(db.String(40), unique=True, nullable=False)
    last_number = db.Column(db.Integer, default=0, nullable=False)


class IncidentCategory(TimestampMixin, db.Model):
    __tablename__ = "incident_categories"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    description = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)


class SeverityLevel(TimestampMixin, db.Model):
    __tablename__ = "severity_levels"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    color = db.Column(db.String(20), default="#64748b", nullable=False)
    description = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)


class IncidentAction(TimestampMixin, db.Model):
    __tablename__ = "incident_actions"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    description = db.Column(db.String(255))
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)


class IncidentReport(TimestampMixin, db.Model):
    __tablename__ = "incident_reports"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    report_number = db.Column(db.String(50), unique=True, nullable=False, index=True)
    
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey("teachers.id", ondelete="SET NULL"), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    invigilator_id = db.Column(db.Integer, db.ForeignKey("exam_invigilators.id", ondelete="SET NULL"), nullable=True, index=True)
    
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="SET NULL"), nullable=True)
    subject_id = db.Column(db.Integer, db.ForeignKey("subjects.id", ondelete="SET NULL"), nullable=True)
    
    category_id = db.Column(db.Integer, db.ForeignKey("incident_categories.id", ondelete="RESTRICT"), nullable=False)
    severity_id = db.Column(db.Integer, db.ForeignKey("severity_levels.id", ondelete="RESTRICT"), nullable=False)
    
    exam_room = db.Column(db.String(120))
    incident_date = db.Column(db.Date, nullable=False, index=True)
    incident_time = db.Column(db.Time, nullable=False)
    
    description = db.Column(db.Text, nullable=False)
    actions_taken = db.Column(db.Text)
    # Independent category and action description fields
    category_description = db.Column(db.String(500), nullable=True)
    action_description = db.Column(db.String(500), nullable=True)
    # Retains free-form context for legacy records backward compatibility.
    other_description = db.Column(db.String(500), nullable=True)
    signature_data = db.Column(db.Text)
    
    status = db.Column(
        db.Enum(
            "Pending Review",
            "Under Investigation",
            "Resolved",
            "Rejected",
            name="incident_report_status_enum",
        ),
        default="Pending Review",
        nullable=False,
        index=True
    )
    
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    reviewed_at = db.Column(db.DateTime)
    review_notes = db.Column(db.Text)
    
    student = db.relationship("Student", backref=db.backref("incident_reports", lazy="dynamic"))
    school = db.relationship("School", backref=db.backref("incident_reports", lazy="dynamic"))
    teacher = db.relationship("Teacher", backref=db.backref("incident_reports", lazy="dynamic"))
    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("submitted_reports", lazy="dynamic"))
    invigilator = db.relationship("ExamInvigilator", backref=db.backref("submitted_reports", lazy="dynamic"))
    reviewed_by = db.relationship("User", foreign_keys=[reviewed_by_id], backref=db.backref("reviewed_reports", lazy="dynamic"))
    exam = db.relationship("Exam")
    subject = db.relationship("Subject")
    category = db.relationship("IncidentCategory")
    severity = db.relationship("SeverityLevel")
    category_links = db.relationship(
        "IncidentReportCategory",
        back_populates="report",
        cascade="all, delete-orphan",
        order_by="IncidentReportCategory.id",
    )

    @property
    def selected_categories(self):
        """Return every category for new multi-category reports and legacy reports."""
        linked_categories = [link.category for link in self.category_links if link.category]
        return linked_categories or ([self.category] if self.category else [])


class IncidentReportCategory(TimestampMixin, db.Model):
    """Additional categories selected for one incident report.

    ``IncidentReport.category_id`` remains the primary/legacy category so old
    records and integrations remain valid. This relation stores the complete
    selection for reports submitted with the multi-category selector.
    """
    __tablename__ = "incident_report_categories"
    __table_args__ = (
        db.UniqueConstraint("report_id", "category_id", name="uq_incident_report_category"),
    )

    id = db.Column(db.Integer, primary_key=True)
    report_id = db.Column(db.Integer, db.ForeignKey("incident_reports.id", ondelete="CASCADE"), nullable=False, index=True)
    category_id = db.Column(db.Integer, db.ForeignKey("incident_categories.id", ondelete="RESTRICT"), nullable=False, index=True)

    report = db.relationship("IncidentReport", back_populates="category_links")
    category = db.relationship("IncidentCategory")


class IncidentAttachment(TimestampMixin, db.Model):
    __tablename__ = "incident_attachments"

    id = db.Column(db.Integer, primary_key=True)
    report_id = db.Column(db.Integer, db.ForeignKey("incident_reports.id", ondelete="CASCADE"), nullable=False, index=True)
    file_path = db.Column(db.String(255), nullable=False)
    file_name = db.Column(db.String(255), nullable=False)
    file_type = db.Column(db.String(50), nullable=False)
    file_size = db.Column(db.Integer, nullable=False)
    uploaded_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))

    report = db.relationship("IncidentReport", backref=db.backref("attachments", lazy="dynamic", cascade="all, delete-orphan"))


class ExamInvigilator(TimestampMixin, db.Model):
    __tablename__ = "exam_invigilators"

    id = db.Column(db.Integer, primary_key=True)
    invigilator_id = db.Column(db.String(50), unique=True, nullable=False, index=True)
    username = db.Column(db.String(80), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    visible_password = db.Column(db.String(255))
    full_name = db.Column(db.String(180), nullable=False)
    photo_path = db.Column(db.String(255))
    mobile_number = db.Column(db.String(40))
    signature_data = db.Column(db.Text)
    role = db.Column(
        db.Enum(
            "Invigilator",
            "Supervisor",
            "Chief Invigilator",
            "Administrator",
            name="exam_invigilator_role_enum",
        ),
        default="Invigilator",
        nullable=False
    )
    school = db.Column(db.String(180))
    notes = db.Column(db.Text)
    status = db.Column(
        db.Enum("Active", "Inactive", "Locked", name="exam_invigilator_status_enum"),
        default="Active",
        nullable=False,
        index=True
    )
    active_from = db.Column(db.Date)
    active_until = db.Column(db.Date)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    last_login_at = db.Column(db.DateTime)
    last_logout_at = db.Column(db.DateTime)
    force_password_change = db.Column(db.Boolean, default=False, nullable=False)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password, method="pbkdf2:sha256", salt_length=16)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def is_valid(self):
        """Check if invigilator account is currently valid based on status and date range"""
        from datetime import date
        if self.status != "Active" or not self.is_active:
            return False
        today = date.today()
        if self.active_from and today < self.active_from:
            return False
        if self.active_until and today > self.active_until:
            return False
        return True


class InvigilatorLoginHistory(TimestampMixin, db.Model):
    __tablename__ = "invigilator_login_history"

    id = db.Column(db.Integer, primary_key=True)
    invigilator_id = db.Column(db.Integer, db.ForeignKey("exam_invigilators.id", ondelete="CASCADE"), nullable=False, index=True)
    login_time = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    logout_time = db.Column(db.DateTime)
    ip_address = db.Column(db.String(45))
    user_agent = db.Column(db.String(255))
    login_status = db.Column(
        db.Enum("Success", "Failed", "Locked", "Expired", name="invigilator_login_status_enum"),
       default="Success",
        nullable=False
    )
    failure_reason = db.Column(db.String(255))

    invigilator = db.relationship("ExamInvigilator", backref=db.backref("login_history", cascade="all, delete-orphan"))


class IncidentReportSettings(TimestampMixin, db.Model):
    __tablename__ = "incident_report_settings"

    id = db.Column(db.Integer, primary_key=True)
    setting_key = db.Column(db.String(100), unique=True, nullable=False, index=True)
    setting_value = db.Column(db.Text)
    setting_type = db.Column(
        db.Enum("boolean", "string", "integer", "json", name="incident_setting_type_enum"),
        default="string",
        nullable=False
    )
    category = db.Column(db.String(50), default="general")
    description = db.Column(db.String(255))


class LabelTranslation(TimestampMixin, db.Model):
    """Model for storing UI label translations across languages"""
    __tablename__ = "label_translations"

    id = db.Column(db.Integer, primary_key=True)
    label_key = db.Column(db.String(100), nullable=False, index=True)
    language_code = db.Column(db.String(10), nullable=False, index=True)
    text_value = db.Column(db.Text, nullable=False)
    context = db.Column(db.String(100))  # Screen/area where label appears (e.g., "Dashboard", "Roster", "PDF")
    
    __table_args__ = (
        db.UniqueConstraint('label_key', 'language_code', name='uq_label_language'),
    )


class ExamType(TimestampMixin, db.Model):
    """Exam types (e.g. 1st Exam, 2nd Exam, Final Exam) per academic year"""
    __tablename__ = "exam_types"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    academic_year_id = db.Column(db.Integer, db.ForeignKey("academic_years.id", ondelete="CASCADE"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    academic_year = db.relationship("AcademicYear", backref=db.backref("exam_types", cascade="all, delete-orphan"))
    school = db.relationship("School", backref=db.backref("exam_types", lazy="dynamic"))

    __table_args__ = (
        UniqueConstraint("academic_year_id", "name", name="uq_exam_type_year_name"),
    )


class ExamSession(TimestampMixin, db.Model):
    """One scheduled sitting within an academic-year examination."""
    __tablename__ = "exam_sessions"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Results Hub's Exam is authoritative for new configurations.  The
    # legacy ExamType link keeps older halls and records compatible.
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="CASCADE"), nullable=True, index=True)
    exam_type_id = db.Column(db.Integer, db.ForeignKey("exam_types.id", ondelete="CASCADE"), nullable=True, index=True)
    session_date = db.Column("date", db.Date, nullable=False, index=True)
    sitting_label = db.Column(db.String(120), nullable=False)
    session_time = db.Column("time", db.Time, nullable=True)

    academic_year = db.relationship("AcademicYear")
    school = db.relationship("School", backref=db.backref("exam_sessions", lazy="dynamic"))
    exam = db.relationship("Exam")
    exam_type = db.relationship("ExamType")
    subject_assignments = db.relationship(
        "ExamSessionSubject",
        back_populates="exam_session",
        cascade="all, delete-orphan",
        order_by="ExamSessionSubject.id",
    )

    __table_args__ = (
        UniqueConstraint(
            "academic_year_id",
            "exam_id",
            "exam_type_id",
            "date",
            "sitting_label",
            "time",
            name="uq_exam_session_scope_sitting",
        ),
    )


class ExamSessionSubject(TimestampMixin, db.Model):
    """A level-specific subject scheduled inside one exam sitting."""
    __tablename__ = "exam_session_subjects"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    exam_session_id = db.Column(
        db.Integer,
        db.ForeignKey("exam_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    academic_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_levels.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    subject_id = db.Column(
        db.Integer,
        db.ForeignKey("subjects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Stored scope rejects duplicate subject scheduling during concurrent saves.
    exam_scope_key = db.Column(db.String(100), nullable=False, index=True)

    exam_session = db.relationship("ExamSession", back_populates="subject_assignments")
    academic_level = db.relationship("AcademicLevel")
    subject = db.relationship("Subject")

    __table_args__ = (
        UniqueConstraint("exam_scope_key", "academic_level_id", "subject_id", name="uq_exam_scope_level_subject"),
    )


class ExamHall(TimestampMixin, db.Model):
    """Model for exam halls/rooms where seating arrangements and hall exams are held"""
    __tablename__ = "exam_halls"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    name = db.Column(db.String(150), nullable=False)
    code = db.Column(db.String(50), unique=True, nullable=False, index=True)
    description = db.Column(db.String(255))
    capacity = db.Column(db.Integer, default=0)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)

    # Seat Mixer halls are independent records, so keep their academic-year
    # scope on the hall itself instead of inferring it from legacy links.
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Scoping for Hall Exams
    # Canonical Results Hub Setup exam relationship. ``exam_type_id`` remains
    # for backward compatibility with older hall records.
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="SET NULL"), nullable=True, index=True)
    exam_type_id = db.Column(db.Integer, db.ForeignKey("exam_types.id", ondelete="SET NULL"), nullable=True, index=True)
    academic_class_id = db.Column(db.Integer, db.ForeignKey("academic_classes.id", ondelete="SET NULL"), nullable=True, index=True)

    # Optional scheduled-sitting scope. Legacy halls remain NULL and keep the
    # existing exam-wide behavior; new halls can be isolated per sitting.
    exam_session_id = db.Column(
        db.Integer,
        db.ForeignKey("exam_sessions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Seat Mixer v2: time window for active/expired status
    start_time = db.Column(db.DateTime, nullable=True)
    end_time = db.Column(db.DateTime, nullable=True)

    # The seating plan explicitly adopted for attendance. These are snapshots,
    # not live foreign keys: changing a later mixer revision must not silently
    # rewrite the roster used by an already prepared attendance session.
    attendance_seat_plan_version_id = db.Column(db.Integer, nullable=True)
    attendance_seat_plan_snapshot_id = db.Column(db.Integer, nullable=True)

    exam = db.relationship("Exam", backref=db.backref("hall_exams", lazy="dynamic"))
    exam_type = db.relationship("ExamType", backref=db.backref("legacy_halls", lazy="dynamic"))
    academic_class = db.relationship("AcademicClass", backref=db.backref("halls", lazy="dynamic"))
    academic_year = db.relationship("AcademicYear", backref=db.backref("seat_mixer_halls", lazy="dynamic"))
    exam_session = db.relationship("ExamSession", backref=db.backref("exam_halls", lazy="dynamic"))

    versions = db.relationship(
        "ExamHallVersion",
        backref="hall",
        cascade="all, delete-orphan",
        order_by="ExamHallVersion.version_number",
    )


class ExamHallSubject(TimestampMixin, db.Model):
    """Subjects belonging to a given exam hall's exam"""
    __tablename__ = "exam_hall_subjects"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    exam_hall_id = db.Column(db.Integer, db.ForeignKey("exam_halls.id", ondelete="CASCADE"), nullable=False, index=True)
    subject_id = db.Column(db.Integer, db.ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False, index=True)

    exam_hall = db.relationship("ExamHall", backref=db.backref("hall_subjects", cascade="all, delete-orphan"))
    subject = db.relationship("Subject")

    __table_args__ = (
        UniqueConstraint("exam_hall_id", "subject_id", name="uq_hall_subject"),
    )


class ExamHallEnrollment(TimestampMixin, db.Model):
    """Students assigned to a specific hall exam"""
    __tablename__ = "exam_hall_enrollments"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    exam_hall_id = db.Column(db.Integer, db.ForeignKey("exam_halls.id", ondelete="CASCADE"), nullable=False, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)

    # Point-in-time seat coordinates adopted from a saved Seat Mixer revision.
    # Kept nullable for existing/manual hall rosters and unseated students.
    seat_plan_version_id = db.Column(db.Integer, nullable=True)
    seat_plan_snapshot_id = db.Column(db.Integer, nullable=True)
    seat_row_number = db.Column(db.Integer, nullable=True)
    seat_table_number = db.Column(db.Integer, nullable=True)
    seat_number = db.Column(db.Integer, nullable=True)

    exam_hall = db.relationship("ExamHall", backref=db.backref("enrollments", cascade="all, delete-orphan"))
    student = db.relationship("Student", backref=db.backref("hall_enrollments", cascade="all, delete-orphan"))

    __table_args__ = (
        UniqueConstraint("exam_hall_id", "student_id", name="uq_hall_student_enrollment"),
    )


class ExamHallVersion(TimestampMixin, db.Model):
    """Independent version of an Exam Hall — each has its own config, classes, and seat assignments."""
    __tablename__ = "exam_hall_versions"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    exam_hall_id = db.Column(db.Integer, db.ForeignKey("exam_halls.id", ondelete="CASCADE"), nullable=False, index=True)
    version_number = db.Column(db.Integer, nullable=False)
    label = db.Column(db.String(100), nullable=False)


class SeatMixerAssignment(TimestampMixin, db.Model):
    """Seat assignments scoped to an Exam Hall Version (Seat Mixer v2)."""
    __tablename__ = "seat_mixer_assignments"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(db.Integer, db.ForeignKey("schools.id", ondelete="RESTRICT"), nullable=True, index=True)
    version_id = db.Column(db.Integer, db.ForeignKey("exam_hall_versions.id", ondelete="CASCADE"), nullable=False, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)

    row_number = db.Column(db.Integer, nullable=False)
    table_number = db.Column(db.Integer, nullable=False)
    seat_number = db.Column(db.Integer, nullable=False)

    rows_config = db.Column(db.Integer, default=3)
    tables_per_row_config = db.Column(db.Integer, default=5)
    seats_per_table_config = db.Column(db.Integer, default=2)

    version = db.relationship("ExamHallVersion", backref=db.backref("assignments", cascade="all, delete-orphan"))
    student = db.relationship("Student")

    __table_args__ = (
        db.UniqueConstraint('version_id', 'student_id', name='uq_smixer_version_student'),
        db.UniqueConstraint('version_id', 'row_number', 'table_number', 'seat_number', name='uq_smixer_version_seat_position'),
    )


class SeatMixerSaveSnapshot(TimestampMixin, db.Model):
    """Immutable Seat Mixer save revision retained for one layout version."""
    __tablename__ = "seat_mixer_save_snapshots"

    id = db.Column(db.Integer, primary_key=True)
    version_id = db.Column(
        db.Integer,
        db.ForeignKey("exam_hall_versions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    snapshot_json = db.Column(db.Text, nullable=False)
    integrity_score = db.Column(db.Integer, nullable=False, default=0)
    near_adjacency_count = db.Column(db.Integer, nullable=False, default=0)
    placed_count = db.Column(db.Integer, nullable=False, default=0)

    version = db.relationship(
        "ExamHallVersion",
        backref=db.backref(
            "save_snapshots",
            cascade="all, delete-orphan",
            order_by="SeatMixerSaveSnapshot.created_at.desc()",
        ),
    )

    __table_args__ = (
        db.Index("idx_smixer_snapshot_version_created", "version_id", "created_at"),
    )


class SeatAssignment(TimestampMixin, db.Model):
    """Model for seat assignments scoped to Exam + Hall combination"""
    __tablename__ = "seat_assignments"

    id = db.Column(db.Integer, primary_key=True)
    exam_id = db.Column(db.Integer, db.ForeignKey("exams.id", ondelete="CASCADE"), nullable=False, index=True)
    exam_hall_id = db.Column(db.Integer, db.ForeignKey("exam_halls.id", ondelete="CASCADE"), nullable=False, index=True)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    
    # Seat position details
    row_number = db.Column(db.Integer, nullable=False)
    table_number = db.Column(db.Integer, nullable=False)
    seat_number = db.Column(db.Integer, nullable=False)  # Seat within table (1, 2, etc.)
    
    # Configuration snapshot (to preserve arrangement even if hall config changes)
    rows_config = db.Column(db.Integer, default=3)
    tables_per_row_config = db.Column(db.Integer, default=5)
    seats_per_table_config = db.Column(db.Integer, default=2)
    
    exam = db.relationship("Exam", backref=db.backref("seat_assignments", cascade="all, delete-orphan"))
    exam_hall = db.relationship("ExamHall", backref=db.backref("seat_assignments", cascade="all, delete-orphan"))
    student = db.relationship("Student", backref=db.backref("seat_assignments", cascade="all, delete-orphan"))

    __table_args__ = (
        db.UniqueConstraint('exam_id', 'exam_hall_id', 'student_id', name='uq_exam_hall_student'),
        db.UniqueConstraint('exam_id', 'exam_hall_id', 'row_number', 'table_number', 'seat_number', name='uq_exam_hall_seat_position'),
        db.Index('idx_exam_hall_combo', 'exam_id', 'exam_hall_id'),
    )


class School(TimestampMixin, db.Model):
    """A tenant school used by the multi-school platform and finance domain."""

    __tablename__ = "schools"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(180), nullable=False)
    slug = db.Column(db.String(100), nullable=False, unique=True, index=True)
    code = db.Column(db.String(40), nullable=False, unique=True, index=True)
    timezone = db.Column(db.String(64), nullable=False, default="Africa/Mogadishu")
    default_currency = db.Column(db.String(3), nullable=False, default="USD")
    public_domain = db.Column(db.String(255), nullable=True, unique=True, index=True)
    logo_path = db.Column(db.String(500), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)


class SchoolMembership(TimestampMixin, db.Model):
    """Explicit user-to-school boundary; platform owners may have many memberships."""

    __tablename__ = "school_memberships"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role = db.Column(db.String(40), nullable=False, default="school_admin")
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    school = db.relationship("School", backref=db.backref("memberships", cascade="all, delete-orphan"))
    user = db.relationship("User", backref=db.backref("school_memberships", cascade="all, delete-orphan"))

    __table_args__ = (
        db.UniqueConstraint("school_id", "user_id", name="uq_school_membership"),
        db.CheckConstraint(
            "role IN ('platform_owner', 'school_owner', 'school_admin', 'finance_manager', 'cashier', 'accountant', 'auditor')",
            name="ck_school_membership_role",
        ),
    )


class SchoolSetting(TimestampMixin, db.Model):
    """A school-owned setting override layered over platform defaults."""

    __tablename__ = "school_settings"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    key = db.Column(db.String(120), nullable=False)
    value = db.Column(db.Text, nullable=True)

    school = db.relationship("School", backref=db.backref("settings", cascade="all, delete-orphan"))

    __table_args__ = (
        db.UniqueConstraint("school_id", "key", name="uq_school_setting_key"),
    )


class FinancePeriod(TimestampMixin, db.Model):
    """A school financial period; academic years are not financial periods."""

    __tablename__ = "finance_periods"

    STATUS_VALUES = ("open", "locked", "closed")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = db.Column(db.String(100), nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="open", index=True)
    locked_at = db.Column(db.DateTime, nullable=True)
    locked_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    school = db.relationship("School", backref=db.backref("finance_periods", cascade="all, delete-orphan"))
    locked_by = db.relationship("User", foreign_keys=[locked_by_id])

    __table_args__ = (
        db.UniqueConstraint("school_id", "name", name="uq_finance_period_school_name"),
        db.CheckConstraint("end_date >= start_date", name="ck_finance_period_dates"),
        db.CheckConstraint(
            "status IN ('open', 'locked', 'closed')",
            name="ck_finance_period_status",
        ),
        db.Index("idx_finance_period_scope_dates", "school_id", "start_date", "end_date"),
    )


class FinanceAccount(TimestampMixin, db.Model):
    """School-scoped chart-of-accounts entry."""

    __tablename__ = "finance_accounts"

    ACCOUNT_TYPES = ("asset", "liability", "equity", "income", "expense")
    NORMAL_SIDES = ("debit", "credit")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    parent_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_accounts.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    code = db.Column(db.String(30), nullable=False)
    name = db.Column(db.String(160), nullable=False)
    account_type = db.Column(db.String(20), nullable=False)
    normal_side = db.Column(db.String(10), nullable=False)
    is_posting = db.Column(db.Boolean, nullable=False, default=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    school = db.relationship("School", backref=db.backref("finance_accounts", cascade="all, delete-orphan"))
    parent = db.relationship("FinanceAccount", remote_side=[id], backref="children")

    __table_args__ = (
        db.UniqueConstraint("school_id", "code", name="uq_finance_account_school_code"),
        db.CheckConstraint(
            "account_type IN ('asset', 'liability', 'equity', 'income', 'expense')",
            name="ck_finance_account_type",
        ),
        db.CheckConstraint(
            "normal_side IN ('debit', 'credit')",
            name="ck_finance_account_normal_side",
        ),
        db.Index("idx_finance_account_scope_type", "school_id", "account_type", "is_active"),
    )


class FinanceJournal(TimestampMixin, db.Model):
    """Immutable financial journal header; corrections use reversal journals."""

    __tablename__ = "finance_journals"

    STATUS_VALUES = ("draft", "posted", "reversed")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    period_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_periods.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    journal_number = db.Column(db.String(60), nullable=False)
    entry_date = db.Column(db.Date, nullable=False, index=True)
    currency = db.Column(db.String(3), nullable=False)
    description = db.Column(db.String(500), nullable=False)
    source_type = db.Column(db.String(50), nullable=False)
    source_id = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="draft", index=True)
    posted_at = db.Column(db.DateTime, nullable=True)
    posted_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reversal_of_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_journals.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )

    school = db.relationship("School", backref=db.backref("finance_journals", cascade="all, delete-orphan"))
    period = db.relationship("FinancePeriod", backref=db.backref("journals", passive_deletes=True))
    posted_by = db.relationship("User", foreign_keys=[posted_by_id])
    reversal_of = db.relationship("FinanceJournal", remote_side=[id], backref="reversals")
    lines = db.relationship(
        "FinanceJournalLine",
        back_populates="journal",
        cascade="all, delete-orphan",
        order_by="FinanceJournalLine.line_number",
    )

    __table_args__ = (
        db.UniqueConstraint("school_id", "journal_number", name="uq_finance_journal_school_number"),
        db.CheckConstraint(
            "status IN ('draft', 'posted', 'reversed')",
            name="ck_finance_journal_status",
        ),
        db.Index("idx_finance_journal_scope_source", "school_id", "source_type", "source_id"),
    )


class FinanceJournalLine(TimestampMixin, db.Model):
    """One debit or credit line; exactly one side must be positive."""

    __tablename__ = "finance_journal_lines"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    journal_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_journals.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    account_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_accounts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    line_number = db.Column(db.Integer, nullable=False)
    description = db.Column(db.String(500), nullable=True)
    debit = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    credit = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    student_id = db.Column(db.Integer, db.ForeignKey("students.id", ondelete="RESTRICT"), nullable=True, index=True)

    school = db.relationship("School", backref=db.backref("finance_journal_lines", passive_deletes=True))
    journal = db.relationship("FinanceJournal", back_populates="lines")
    account = db.relationship("FinanceAccount", backref=db.backref("journal_lines", passive_deletes=True))
    student = db.relationship("Student", backref=db.backref("finance_journal_lines", passive_deletes=True))

    __table_args__ = (
        db.UniqueConstraint("journal_id", "line_number", name="uq_finance_journal_line_number"),
        db.CheckConstraint("debit >= 0 AND credit >= 0", name="ck_finance_journal_line_nonnegative"),
        db.CheckConstraint(
            "(debit > 0 AND credit = 0) OR (credit > 0 AND debit = 0)",
            name="ck_finance_journal_line_one_side",
        ),
        db.Index("idx_finance_line_scope_account", "school_id", "account_id"),
    )


class FinancePostingProfile(TimestampMixin, db.Model):
    """Explicit account mapping for student-finance postings in one school."""

    __tablename__ = "finance_posting_profiles"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    student_receivable_account_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    updated_by_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    school = db.relationship("School", backref=db.backref("finance_posting_profile", uselist=False))
    student_receivable_account = db.relationship("FinanceAccount", foreign_keys=[student_receivable_account_id])
    updated_by = db.relationship("User", foreign_keys=[updated_by_id])


class FinanceFeeItem(TimestampMixin, db.Model):
    """Reusable fee catalogue entry; historical invoice lines keep their own snapshot."""

    __tablename__ = "finance_fee_items"

    FREQUENCY_VALUES = ("one_time", "monthly", "termly", "annual", "ad_hoc")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    code = db.Column(db.String(40), nullable=False)
    name = db.Column(db.String(180), nullable=False)
    revenue_account_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_accounts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    default_amount = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    frequency = db.Column(db.String(20), nullable=False, default="one_time")
    is_required = db.Column(db.Boolean, nullable=False, default=True)
    effective_from = db.Column(db.Date, nullable=True)
    effective_to = db.Column(db.Date, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    school = db.relationship("School", backref=db.backref("finance_fee_items", cascade="all, delete-orphan"))
    revenue_account = db.relationship("FinanceAccount", foreign_keys=[revenue_account_id])

    __table_args__ = (
        db.UniqueConstraint("school_id", "code", name="uq_finance_fee_item_school_code"),
        db.CheckConstraint("default_amount >= 0", name="ck_finance_fee_item_amount_nonnegative"),
        db.CheckConstraint(
            "frequency IN ('one_time', 'monthly', 'termly', 'annual', 'ad_hoc')",
            name="ck_finance_fee_item_frequency",
        ),
        db.CheckConstraint(
            "effective_to IS NULL OR effective_from IS NULL OR effective_to >= effective_from",
            name="ck_finance_fee_item_dates",
        ),
        db.Index("idx_finance_fee_item_scope_active", "school_id", "is_active"),
    )


class FinanceFeeSchedule(TimestampMixin, db.Model):
    """A priced fee expectation for one academic scope; it never rewrites invoices."""

    __tablename__ = "finance_fee_schedules"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    fee_item_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_fee_items.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_level_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_levels.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    academic_year_class_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_year_classes.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    amount = db.Column(db.Numeric(18, 2), nullable=False)
    due_date = db.Column(db.Date, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)

    school = db.relationship("School", backref=db.backref("finance_fee_schedules", cascade="all, delete-orphan"))
    fee_item = db.relationship("FinanceFeeItem", backref=db.backref("schedules", passive_deletes=True))
    academic_year = db.relationship("AcademicYear")
    academic_year_level = db.relationship("AcademicYearLevel")
    academic_year_class = db.relationship("AcademicYearClass")

    __table_args__ = (
        db.CheckConstraint("amount >= 0", name="ck_finance_fee_schedule_amount_nonnegative"),
        db.Index(
            "idx_finance_fee_schedule_scope",
            "school_id",
            "academic_year_id",
            "academic_year_level_id",
            "academic_year_class_id",
            "is_active",
        ),
    )


class FinanceInvoice(TimestampMixin, db.Model):
    """Official student charge. Issued invoices are represented by journal postings."""

    __tablename__ = "finance_invoices"

    STATUS_VALUES = ("draft", "issued", "partially_paid", "paid", "overdue", "voided", "credited")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    academic_year_id = db.Column(
        db.Integer,
        db.ForeignKey("academic_years.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    period_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_periods.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    invoice_number = db.Column(db.String(60), nullable=False)
    issued_date = db.Column(db.Date, nullable=False, index=True)
    due_date = db.Column(db.Date, nullable=True, index=True)
    currency = db.Column(db.String(3), nullable=False)
    description = db.Column(db.String(500), nullable=False)
    total_amount = db.Column(db.Numeric(18, 2), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="draft", index=True)
    issued_journal_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_journals.id", ondelete="RESTRICT"),
        nullable=True,
        unique=True,
    )
    issued_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    idempotency_key = db.Column(db.String(120), nullable=True)

    school = db.relationship("School", backref=db.backref("finance_invoices", cascade="all, delete-orphan"))
    student = db.relationship("Student", backref=db.backref("finance_invoices", passive_deletes=True))
    academic_year = db.relationship("AcademicYear")
    period = db.relationship("FinancePeriod")
    issued_journal = db.relationship("FinanceJournal", foreign_keys=[issued_journal_id])
    issued_by = db.relationship("User", foreign_keys=[issued_by_id])
    lines = db.relationship(
        "FinanceInvoiceLine",
        back_populates="invoice",
        cascade="all, delete-orphan",
        order_by="FinanceInvoiceLine.line_number",
    )

    __table_args__ = (
        db.UniqueConstraint("school_id", "invoice_number", name="uq_finance_invoice_school_number"),
        db.UniqueConstraint("school_id", "idempotency_key", name="uq_finance_invoice_school_idempotency"),
        db.CheckConstraint("total_amount >= 0", name="ck_finance_invoice_total_nonnegative"),
        db.CheckConstraint(
            "status IN ('draft', 'issued', 'partially_paid', 'paid', 'overdue', 'voided', 'credited')",
            name="ck_finance_invoice_status",
        ),
        db.Index("idx_finance_invoice_scope_student_status", "school_id", "student_id", "status"),
    )


class FinanceInvoiceLine(TimestampMixin, db.Model):
    """Historical charge snapshot for an invoice; fee catalogue changes never alter this row."""

    __tablename__ = "finance_invoice_lines"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    invoice_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_invoices.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    fee_item_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_fee_items.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    revenue_account_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_accounts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    line_number = db.Column(db.Integer, nullable=False)
    description = db.Column(db.String(500), nullable=False)
    quantity = db.Column(db.Numeric(12, 3), nullable=False, default=1)
    unit_amount = db.Column(db.Numeric(18, 2), nullable=False)
    line_total = db.Column(db.Numeric(18, 2), nullable=False)

    school = db.relationship("School", backref=db.backref("finance_invoice_lines", passive_deletes=True))
    invoice = db.relationship("FinanceInvoice", back_populates="lines")
    fee_item = db.relationship("FinanceFeeItem")
    revenue_account = db.relationship("FinanceAccount", foreign_keys=[revenue_account_id])

    __table_args__ = (
        db.UniqueConstraint("invoice_id", "line_number", name="uq_finance_invoice_line_number"),
        db.CheckConstraint("quantity > 0", name="ck_finance_invoice_line_quantity_positive"),
        db.CheckConstraint("unit_amount >= 0", name="ck_finance_invoice_line_unit_nonnegative"),
        db.CheckConstraint("line_total >= 0", name="ck_finance_invoice_line_total_nonnegative"),
        db.Index("idx_finance_invoice_line_scope_account", "school_id", "revenue_account_id"),
    )


class FinancePayment(TimestampMixin, db.Model):
    """Money received from a student. A payment may be allocated to many invoices."""

    __tablename__ = "finance_payments"

    METHOD_VALUES = ("cash", "bank", "mobile_money", "online", "other")
    STATUS_VALUES = ("posted", "voided", "refunded")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("students.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    period_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_periods.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    deposit_account_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_accounts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    payment_number = db.Column(db.String(60), nullable=False)
    receipt_number = db.Column(db.String(60), nullable=False)
    payment_date = db.Column(db.Date, nullable=False, index=True)
    currency = db.Column(db.String(3), nullable=False)
    amount = db.Column(db.Numeric(18, 2), nullable=False)
    method = db.Column(db.String(20), nullable=False)
    reference_number = db.Column(db.String(120), nullable=True)
    note = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="posted", index=True)
    posted_journal_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_journals.id", ondelete="RESTRICT"),
        nullable=True,
        unique=True,
    )
    received_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    idempotency_key = db.Column(db.String(120), nullable=True)

    school = db.relationship("School", backref=db.backref("finance_payments", cascade="all, delete-orphan"))
    student = db.relationship("Student", backref=db.backref("finance_payments", passive_deletes=True))
    period = db.relationship("FinancePeriod")
    deposit_account = db.relationship("FinanceAccount", foreign_keys=[deposit_account_id])
    posted_journal = db.relationship("FinanceJournal", foreign_keys=[posted_journal_id])
    received_by = db.relationship("User", foreign_keys=[received_by_id])
    allocations = db.relationship(
        "FinancePaymentAllocation",
        back_populates="payment",
        cascade="all, delete-orphan",
        order_by="FinancePaymentAllocation.id",
    )

    __table_args__ = (
        db.UniqueConstraint("school_id", "payment_number", name="uq_finance_payment_school_number"),
        db.UniqueConstraint("school_id", "receipt_number", name="uq_finance_receipt_school_number"),
        db.UniqueConstraint("school_id", "idempotency_key", name="uq_finance_payment_school_idempotency"),
        db.CheckConstraint("amount > 0", name="ck_finance_payment_amount_positive"),
        db.CheckConstraint(
            "method IN ('cash', 'bank', 'mobile_money', 'online', 'other')",
            name="ck_finance_payment_method",
        ),
        db.CheckConstraint(
            "status IN ('posted', 'voided', 'refunded')",
            name="ck_finance_payment_status",
        ),
        db.Index("idx_finance_payment_scope_student_status", "school_id", "student_id", "status"),
    )


class FinancePaymentAllocation(TimestampMixin, db.Model):
    """Link from a posted payment to one invoice without a second journal posting."""

    __tablename__ = "finance_payment_allocations"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    payment_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_payments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    invoice_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_invoices.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    amount = db.Column(db.Numeric(18, 2), nullable=False)

    school = db.relationship("School", backref=db.backref("finance_payment_allocations", passive_deletes=True))
    payment = db.relationship("FinancePayment", back_populates="allocations")
    invoice = db.relationship("FinanceInvoice", backref=db.backref("payment_allocations", passive_deletes=True))

    __table_args__ = (
        db.UniqueConstraint("payment_id", "invoice_id", name="uq_finance_payment_invoice_allocation"),
        db.CheckConstraint("amount > 0", name="ck_finance_payment_allocation_amount_positive"),
        db.Index("idx_finance_allocation_scope_invoice", "school_id", "invoice_id"),
    )


class FinanceInvoiceAdjustment(TimestampMixin, db.Model):
    """Posted discount, scholarship or credit note; never rewrites the invoice."""

    __tablename__ = "finance_invoice_adjustments"

    KIND_VALUES = ("discount", "scholarship", "credit_note")
    STATUS_VALUES = ("posted", "voided")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    invoice_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_invoices.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    adjustment_account_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_accounts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    adjustment_number = db.Column(db.String(60), nullable=False)
    adjustment_date = db.Column(db.Date, nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False)
    reason = db.Column(db.String(500), nullable=False)
    amount = db.Column(db.Numeric(18, 2), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="posted", index=True)
    posted_journal_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_journals.id", ondelete="RESTRICT"),
        nullable=True,
        unique=True,
    )
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    school = db.relationship("School", backref=db.backref("finance_invoice_adjustments", passive_deletes=True))
    invoice = db.relationship("FinanceInvoice", backref=db.backref("adjustments", passive_deletes=True))
    adjustment_account = db.relationship("FinanceAccount", foreign_keys=[adjustment_account_id])
    posted_journal = db.relationship("FinanceJournal", foreign_keys=[posted_journal_id])
    approved_by = db.relationship("User", foreign_keys=[approved_by_id])

    __table_args__ = (
        db.UniqueConstraint("school_id", "adjustment_number", name="uq_finance_adjustment_school_number"),
        db.CheckConstraint("amount > 0", name="ck_finance_adjustment_amount_positive"),
        db.CheckConstraint(
            "kind IN ('discount', 'scholarship', 'credit_note')",
            name="ck_finance_adjustment_kind",
        ),
        db.CheckConstraint(
            "status IN ('posted', 'voided')",
            name="ck_finance_adjustment_status",
        ),
        db.Index("idx_finance_adjustment_scope_invoice", "school_id", "invoice_id", "status"),
    )


class FinancePaymentRefund(TimestampMixin, db.Model):
    """A posted return of money; it reverses value through its own journal."""

    __tablename__ = "finance_payment_refunds"

    STATUS_VALUES = ("posted", "voided")

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    payment_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_payments.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    refund_account_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_accounts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    refund_number = db.Column(db.String(60), nullable=False)
    refund_date = db.Column(db.Date, nullable=False, index=True)
    amount = db.Column(db.Numeric(18, 2), nullable=False)
    reason = db.Column(db.String(500), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="posted", index=True)
    posted_journal_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_journals.id", ondelete="RESTRICT"),
        nullable=True,
        unique=True,
    )
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    school = db.relationship("School", backref=db.backref("finance_payment_refunds", passive_deletes=True))
    payment = db.relationship("FinancePayment", backref=db.backref("refunds", passive_deletes=True))
    refund_account = db.relationship("FinanceAccount", foreign_keys=[refund_account_id])
    posted_journal = db.relationship("FinanceJournal", foreign_keys=[posted_journal_id])
    approved_by = db.relationship("User", foreign_keys=[approved_by_id])
    allocations = db.relationship(
        "FinancePaymentRefundAllocation",
        back_populates="refund",
        cascade="all, delete-orphan",
        order_by="FinancePaymentRefundAllocation.id",
    )

    __table_args__ = (
        db.UniqueConstraint("school_id", "refund_number", name="uq_finance_refund_school_number"),
        db.CheckConstraint("amount > 0", name="ck_finance_refund_amount_positive"),
        db.CheckConstraint("status IN ('posted', 'voided')", name="ck_finance_refund_status"),
        db.Index("idx_finance_refund_scope_payment", "school_id", "payment_id", "status"),
    )


class FinancePaymentRefundAllocation(TimestampMixin, db.Model):
    """The exact original payment allocation reversed by a refund."""

    __tablename__ = "finance_payment_refund_allocations"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    refund_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_payment_refunds.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    payment_allocation_id = db.Column(
        db.Integer,
        db.ForeignKey("finance_payment_allocations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    amount = db.Column(db.Numeric(18, 2), nullable=False)

    school = db.relationship("School", backref=db.backref("finance_payment_refund_allocations", passive_deletes=True))
    refund = db.relationship("FinancePaymentRefund", back_populates="allocations")
    payment_allocation = db.relationship("FinancePaymentAllocation", backref=db.backref("refund_allocations", passive_deletes=True))

    __table_args__ = (
        db.CheckConstraint("amount > 0", name="ck_finance_refund_allocation_amount_positive"),
        db.Index("idx_finance_refund_allocation_scope_original", "school_id", "payment_allocation_id"),
    )


class FinanceAuditEvent(TimestampMixin, db.Model):
    """School-scoped immutable audit trail for finance actions and approvals."""

    __tablename__ = "finance_audit_events"

    id = db.Column(db.Integer, primary_key=True)
    school_id = db.Column(
        db.Integer,
        db.ForeignKey("schools.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    actor_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    entity_type = db.Column(db.String(50), nullable=False, index=True)
    entity_id = db.Column(db.Integer, nullable=False, index=True)
    event_type = db.Column(db.String(80), nullable=False, index=True)
    details_json = db.Column(db.Text, nullable=False, default="{}")

    school = db.relationship("School", backref=db.backref("finance_audit_events", passive_deletes=True))
    actor = db.relationship("User", foreign_keys=[actor_id])

    __table_args__ = (
        db.Index("idx_finance_audit_scope_entity", "school_id", "entity_type", "entity_id"),
    )
