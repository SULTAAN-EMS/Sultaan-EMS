import json
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Table,
    UniqueConstraint,
    inspect,
    text,
)

from . import db


def ensure_grade_scale_comment_color():
    """Ensure the independent grade-comment colour exists before GradeScale queries.

    Production normally applies this through the explicit phase-45 migration. A
    small idempotent check is also used during app startup so a provider that
    launches Gunicorn directly cannot serve a model whose column is missing.
    """
    inspector = inspect(db.engine)
    if not inspector.has_table("grade_scales"):
        return

    columns = {row["name"] for row in inspector.get_columns("grade_scales")}
    was_added = "comment_color" not in columns
    add_column_if_missing(
        "grade_scales",
        "comment_color",
        column_sql(db.engine.dialect.name, "comment_color", "VARCHAR(20) NOT NULL DEFAULT '#065f46'"),
    )
    try:
        if was_added:
            db.session.execute(text("UPDATE grade_scales SET comment_color = badge_color"))
        else:
            db.session.execute(text(
                "UPDATE grade_scales SET comment_color = badge_color "
                "WHERE comment_color IS NULL OR TRIM(comment_color) = ''"
            ))
        db.session.commit()
    except Exception:
        db.session.rollback()


def backfill_exam_hall_years():
    """Repair legacy halls whose year was inferable from their exam link."""
    from .models import ExamHall

    try:
        halls = ExamHall.query.filter(ExamHall.academic_year_id.is_(None)).all()
        changed = 0
        for hall in halls:
            context = hall.exam or hall.exam_type
            year_id = getattr(context, "academic_year_id", None) if context else None
            if year_id:
                hall.academic_year_id = year_id
                changed += 1
        if changed:
            db.session.commit()
    except Exception:
        db.session.rollback()


def ensure_schema_compatibility():
    """Apply additive compatibility changes and data-preserving repairs."""
    inspector = inspect(db.engine)
    dialect = db.engine.dialect.name

    add_column_if_missing("users", "permissions", column_sql(dialect, "permissions", "TEXT"))
    add_column_if_missing("users", "photo_path", column_sql(dialect, "photo_path", "VARCHAR(255)"))
    add_column_if_missing("students", "phone", column_sql(dialect, "phone", "VARCHAR(40)"))
    add_column_if_missing("students", "gender", column_sql(dialect, "gender", "VARCHAR(10)"))
    add_column_if_missing("students", "level", column_sql(dialect, "level", "VARCHAR(80)"))
    add_column_if_missing("students", "section", column_sql(dialect, "section", "VARCHAR(80)"))
    add_column_if_missing("students", "lock_admin_message", column_sql(dialect, "lock_admin_message", "TEXT"))
    add_column_if_missing("students", "lock_admin_message_at", column_sql(dialect, "lock_admin_message_at", "DATETIME"))
    # Exam-scoped ID cards: old cards remain readable with a NULL exam until
    # an administrator regenerates them with an explicit exam selection.
    add_column_if_missing("id_card_issues", "exam_id", column_sql(dialect, "exam_id", "INTEGER"))
    # Exact EAT validity bounds are NULL on legacy cards, which retain their
    # inclusive date-only expiry behavior.
    add_column_if_missing("id_card_issues", "valid_from_at", column_sql(dialect, "valid_from_at", "DATETIME"))
    add_column_if_missing("id_card_issues", "expires_at", column_sql(dialect, "expires_at", "DATETIME"))
    add_index_if_missing("id_card_issues", "idx_id_card_issues_exam_id", ["exam_id"])
    add_index_if_missing(
        "id_card_issues",
        "uq_id_card_student_year_exam",
        ["student_id", "academic_year_id", "exam_id"],
        unique=True,
    )
    add_foreign_key_if_missing(
        "id_card_issues",
        "fk_id_card_issues_exam_id",
        ["exam_id"],
        "exams",
        ["id"],
        ondelete="SET NULL",
    )
    add_column_if_missing("results", "grade_override", column_sql(dialect, "grade_override", "VARCHAR(10)"))
    add_column_if_missing("results", "comment", column_sql(dialect, "comment", "VARCHAR(255)"))
    add_column_if_missing("incident_reports", "signature_data", column_sql(dialect, "signature_data", "TEXT"))
    add_column_if_missing("incident_reports", "other_description", column_sql(dialect, "other_description", "VARCHAR(500)"))
    add_column_if_missing("student_feedback", "delivered_at", column_sql(dialect, "delivered_at", "DATETIME"))
    add_column_if_missing("student_feedback", "read_at", column_sql(dialect, "read_at", "DATETIME"))
    add_column_if_missing("student_complaints", "delivered_at", column_sql(dialect, "delivered_at", "DATETIME"))
    add_column_if_missing("student_complaints", "read_at", column_sql(dialect, "read_at", "DATETIME"))
    # Phase 3C evaluation snapshots: keep the selected exam and an explicit
    # evaluation status on legacy Phase 3B databases.
    add_column_if_missing("promotion_evaluations", "exam_id", column_sql(dialect, "exam_id", "INTEGER"))
    add_column_if_missing(
        "promotion_evaluations",
        "evaluation_status",
        column_sql(dialect, "evaluation_status", "VARCHAR(20) NOT NULL DEFAULT 'EVALUATED'"),
    )
    add_index_if_missing("promotion_evaluations", "idx_promotion_evaluations_exam_id", ["exam_id"])
    add_index_if_missing("promotion_evaluations", "idx_promotion_evaluations_status", ["evaluation_status"])
    add_foreign_key_if_missing(
        "promotion_evaluations",
        "fk_promotion_evaluations_exam_id",
        ["exam_id"],
        "exams",
        ["id"],
        ondelete="SET NULL",
    )
    migrate_promotion_evaluation_schema()
    add_column_if_missing("exam_invigilators", "visible_password", column_sql(dialect, "visible_password", "VARCHAR(255)"))
    add_column_if_missing("exam_invigilators", "signature_data", column_sql(dialect, "signature_data", "TEXT"))
    widen_varchar_if_needed("results", "grade_override", 20)
    widen_varchar_if_needed("grade_scales", "grade", 20, nullable=False)
    add_column_if_missing("grade_scales", "grade_point", column_sql(dialect, "grade_point", "DECIMAL(6,3) NOT NULL DEFAULT 0"))
    widen_decimal_if_needed("results", "score", 8, 3)
    widen_decimal_if_needed("subjects", "max_score", 8, 3)
    widen_decimal_if_needed("grade_scales", "min_score", 8, 3)
    widen_decimal_if_needed("grade_scales", "max_score", 8, 3)
    widen_decimal_if_needed("grade_scales", "grade_point", 6, 3)
    add_column_if_missing("grade_scales", "is_pass", column_sql(dialect, "is_pass", "BOOLEAN NOT NULL DEFAULT TRUE"))
    add_column_if_missing("grade_scales", "badge_color", column_sql(dialect, "badge_color", "VARCHAR(20) NOT NULL DEFAULT '#10b981'"))
    add_column_if_missing("grade_scales", "text_color", column_sql(dialect, "text_color", "VARCHAR(20) NOT NULL DEFAULT '#ffffff'"))
    add_column_if_missing("grade_scales", "background_color", column_sql(dialect, "background_color", "VARCHAR(20) NOT NULL DEFAULT '#ecfdf5'"))
    add_column_if_missing("grade_scales", "border_color", column_sql(dialect, "border_color", "VARCHAR(20) NOT NULL DEFAULT '#10b981'"))
    ensure_grade_scale_comment_color()
    add_column_if_missing("grade_scales", "sort_order", column_sql(dialect, "sort_order", "INTEGER NOT NULL DEFAULT 0"))
    add_column_if_missing("grade_scales", "is_active", column_sql(dialect, "is_active", "BOOLEAN NOT NULL DEFAULT TRUE"))

    # Regression fix: rows inserted before is_active column was added may have
    # is_active=NULL. Set them to TRUE so grade lookups always find results.
    try:
        db.session.execute(text("UPDATE grade_scales SET is_active = 1 WHERE is_active IS NULL"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    # Per-exam grade scales (exam_id IS NULL is the global fallback)
    add_column_if_missing("grade_scales", "exam_id", column_sql(dialect, "exam_id", "INTEGER"))
    add_index_if_missing("grade_scales", "idx_grade_scales_exam_id", ["exam_id"])
    add_index_if_missing("grade_scales", "idx_grade_scales_min_score", ["min_score"])
    add_index_if_missing("grade_scales", "idx_grade_scales_max_score", ["max_score"])
    add_index_if_missing("grade_scales", "idx_grade_scales_exam_range", ["exam_id", "min_score", "max_score"])
    add_foreign_key_if_missing(
        "grade_scales",
        "fk_grade_scales_exam_id",
        ["exam_id"],
        "exams",
        ["id"],
        ondelete="SET NULL",
    )
    
    # New academic structure columns
    add_column_if_missing("students", "academic_level_id", column_sql(dialect, "academic_level_id", "INTEGER"))
    add_column_if_missing("students", "academic_class_id", column_sql(dialect, "academic_class_id", "INTEGER"))
    add_column_if_missing("students", "academic_section_id", column_sql(dialect, "academic_section_id", "INTEGER"))
    add_column_if_missing("academic_year_levels", "school_stage", column_sql(dialect, "school_stage", "VARCHAR(30)"))
    add_column_if_missing("academic_year_classes", "school_shift", column_sql(dialect, "school_shift", "VARCHAR(20)"))
    add_index_if_missing("academic_year_levels", "idx_academic_year_levels_school_stage", ["school_stage"])
    backfill_academic_year_level_stages()
    add_column_if_missing("subjects", "academic_level_id", column_sql(dialect, "academic_level_id", "INTEGER"))
    add_column_if_missing("exams", "academic_level_id", column_sql(dialect, "academic_level_id", "INTEGER"))
    add_column_if_missing("exams", "academic_class_id", column_sql(dialect, "academic_class_id", "INTEGER"))
    add_column_if_missing("exams", "academic_section_id", column_sql(dialect, "academic_section_id", "INTEGER"))
    add_column_if_missing("attendance_records", "academic_level_id", column_sql(dialect, "academic_level_id", "INTEGER"))
    add_column_if_missing("attendance_records", "academic_class_id", column_sql(dialect, "academic_class_id", "INTEGER"))
    add_column_if_missing("attendance_records", "academic_section_id", column_sql(dialect, "academic_section_id", "INTEGER"))

    # Hall-roster / attendance phase columns
    add_column_if_missing("exam_halls", "exam_id", column_sql(dialect, "exam_id", "INTEGER"))
    add_column_if_missing("exam_halls", "exam_type_id", column_sql(dialect, "exam_type_id", "INTEGER"))
    add_column_if_missing("exam_halls", "academic_class_id", column_sql(dialect, "academic_class_id", "INTEGER"))
    add_column_if_missing("exam_halls", "academic_year_id", column_sql(dialect, "academic_year_id", "INTEGER"))
    # Seat Mixer sitting scope. NULL preserves all legacy hall behavior while
    # allowing multiple independent plans under the same exam type.
    add_column_if_missing("exam_halls", "exam_session_id", column_sql(dialect, "exam_session_id", "INTEGER"))
    add_index_if_missing("exam_halls", "idx_exam_halls_exam_session", ["exam_session_id"])
    add_foreign_key_if_missing(
        "exam_halls",
        "fk_exam_halls_exam_session_id",
        ["exam_session_id"],
        "exam_sessions",
        ["id"],
        ondelete="SET NULL",
    )
    backfill_exam_hall_years()
    add_column_if_missing("attendance_records", "exam_hall_id", column_sql(dialect, "exam_hall_id", "INTEGER"))
    add_column_if_missing("attendance_records", "subject_id", column_sql(dialect, "subject_id", "INTEGER"))
    add_column_if_missing("attendance_records", "exam_session_id", column_sql(dialect, "exam_session_id", "INTEGER"))
    add_column_if_missing("attendance_records", "exam_type_id", column_sql(dialect, "exam_type_id", "INTEGER"))
    add_column_if_missing("attendance_records", "status", column_sql(dialect, "status", "VARCHAR(50)"))
    add_column_if_missing("attendance_records", "recorded_at", column_sql(dialect, "recorded_at", "DATETIME"))
    add_index_if_missing("attendance_records", "idx_attendance_records_exam_session", ["exam_session_id"])
    add_index_if_missing(
        "attendance_records",
        "idx_attendance_records_session_hall_subject",
        ["exam_session_id", "exam_hall_id", "subject_id"],
    )
    # The summary PDF reads all records for a selected set of sittings and
    # halls in one bounded query. Keep the two filter columns together so a
    # production database does not scan the entire attendance ledger.
    add_index_if_missing(
        "attendance_records",
        "idx_attendance_records_hall_session_student_subject",
        ["exam_hall_id", "exam_session_id", "student_id", "subject_id"],
    )
    add_index_if_missing(
        "exam_hall_enrollments",
        "idx_exam_hall_enrollments_hall_student",
        ["exam_hall_id", "student_id"],
    )
    add_index_if_missing(
        "exam_session_subjects",
        "idx_exam_session_subjects_session_level",
        ["exam_session_id", "academic_level_id"],
    )
    add_index_if_missing(
        "exam_sessions",
        "idx_exam_sessions_year_exam_date",
        ["academic_year_id", "exam_id", "date"],
    )
    add_index_if_missing(
        "exam_sessions",
        "idx_exam_sessions_year_type_date",
        ["academic_year_id", "exam_type_id", "date"],
    )
    add_foreign_key_if_missing(
        "attendance_records",
        "fk_attendance_records_exam_session_id",
        ["exam_session_id"],
        "exam_sessions",
        ["id"],
        ondelete="CASCADE",
    )
    migrate_attendance_session_unique_constraint()
    migrate_exam_schedule_subject_scope_constraint()
    migrate_exam_session_subject_level_scope()

    # Phase 4C: the final archived-year purge may remove a student identity
    # only when it has no surviving enrollment. PostgreSQL production schemas
    # created before Phase 4C still have this legacy snapshot marked NOT NULL.
    # Apply the additive, idempotent compatibility change during startup so
    # Render Free services do not require a shell or paid pre-deploy command.
    ensure_phase4c_student_year_nullable()

    # Phase 4A: promotion rules must be unique per academic year, level, and
    # exam.  Keep this guarded and transactional so a production database with
    # unexpected duplicates is left untouched rather than partially migrated.
    ensure_phase4a_promotion_rule_scope()

    # Central exam full-mark defaults.  This is additive and idempotent; the
    # model table is created without rewriting any existing result records.
    ensure_exam_marking_configuration_table()

    # Behavior sessions now use the canonical Results Hub Exam registry while
    # preserving legacy ExamType links for older records.
    ensure_behavior_exam_scope()
    add_column_if_missing(
        "behavior_sessions",
        "applicable_shift",
        column_sql(dialect, "applicable_shift", "VARCHAR(20) NOT NULL DEFAULT 'all'"),
    )
    # Attendance scoring allocations and policy snapshots are additive. Legacy
    # sessions keep NULL here and remain on the legacy compatibility path.
    ensure_behavior_attendance_scoring()
    ensure_behavior_session_revisions()
    # Protect the allocation invariant while preserving legacy rows whose two
    # allocation columns are both NULL.
    ensure_behavior_allocation_integrity()
    # Behavior grades are owned by one session and use that session's raw
    # maximum. This upgrades the original configuration-level percentage table
    # without touching ordinary GradeScale rows.
    ensure_behavior_session_grading()
    # Phase 1 Behavior taxonomy and daily attendance are additive.  Create the
    # new tables and nullable compatibility columns before ORM queries select
    # them on an existing local or deployed database.
    ensure_behavior_foundation_attendance()
    # Freeze the Attendance calendar/policy for normalized sessions so later
    # configuration edits cannot silently rewrite historical results.
    ensure_behavior_attendance_history_snapshots()
    # Academic Level membership is additive and backfilled from the existing
    # single-level column without changing sessions or historical records.
    ensure_behavior_configuration_levels()
    # Student IDs are editable identity fields. Keep old IDs resolvable after
    # an edit without rewriting historical records or generated documents.
    ensure_student_code_aliases_table()

    # Update teacher_classes foreign key to reference academic_classes instead of school_classes
    # This requires manual migration for existing data

    # Catch-all: reconcile every remaining model column against the live schema.
    # This covers any column not hand-listed above (e.g. exams.short_code) so a
    # legacy production DB self-heals instead of raising "Unknown column ...".
    # Read-heavy enrollment and SSN screens use these composite indexes. They
    # are additive and idempotent, so legacy data remains untouched while the
    # database avoids scanning full tables for common scoped lists.
    add_index_if_missing(
        "student_enrollments",
        "idx_student_enrollment_scope_status",
        ["academic_year_id", "academic_year_level_id", "academic_year_class_id", "status"],
    )
    add_index_if_missing(
        "results",
        "idx_results_exam_published_student",
        ["exam_id", "is_published", "student_id"],
    )
    add_index_if_missing(
        "ssn_exam_candidates",
        "idx_ssn_candidate_school_status_name",
        ["exam_school_id", "status", "full_name_snapshot"],
    )
    add_index_if_missing(
        "ssn_exam_candidates",
        "idx_ssn_candidate_exam_status",
        ["exam_id", "status"],
    )
    add_index_if_missing(
        "ssn_candidate_change_requests",
        "idx_ssn_change_request_exam_status_created",
        ["exam_id", "status", "created_at", "id"],
    )
    add_index_if_missing(
        "ssn_candidate_results",
        "idx_ssn_result_exam_status_updated",
        ["exam_id", "status", "updated_at", "id"],
    )
    add_index_if_missing(
        "ssn_candidate_results",
        "idx_ssn_result_candidate_status",
        ["candidate_id", "status"],
    )
    add_index_if_missing(
        "ssn_audit_events",
        "idx_ssn_audit_exam_created",
        ["exam_id", "created_at", "id"],
    )
    add_index_if_missing(
        "teacher_result_assignments",
        "idx_teacher_result_assignment_active_lookup",
        ["teacher_id", "is_active", "deleted_at"],
    )
    add_index_if_missing(
        "behavior_events",
        "idx_behavior_event_session_scope",
        ["behavior_configuration_id", "behavior_session_id", "status", "student_enrollment_id"],
    )
    add_index_if_missing(
        "behavior_attendance_records",
        "idx_behavior_attendance_monthly_scope",
        ["behavior_configuration_id", "behavior_session_id", "status", "deleted_at", "attendance_date"],
    )
    add_index_if_missing(
        "attendance_records",
        "idx_attendance_result_scope",
        ["academic_year_id", "exam_id", "student_id", "subject_id"],
    )
    add_index_if_missing(
        "school_exam_submissions",
        "idx_school_exam_submission_teacher_updated",
        ["teacher_id", "updated_at", "id"],
    )
    add_index_if_missing(
        "school_exam_submission_events",
        "idx_school_exam_submission_event_timeline",
        ["submission_id", "created_at", "id"],
    )
    sync_all_model_columns()
    seed_legacy_student_genders()
    remove_obsolete_subject_short_name_settings()


def ensure_student_code_aliases_table():
    """Create the additive student-ID alias table when it is missing."""
    table = db.metadata.tables.get("student_code_aliases")
    if table is None:
        return
    try:
        table.create(bind=db.engine, checkfirst=True)
        db.session.commit()
    except Exception:
        db.session.rollback()


def ensure_exam_marking_configuration_table():
    """Create the central scoped marking configuration on older databases."""
    try:
        from .models import ExamMarkingConfiguration

        ExamMarkingConfiguration.__table__.create(bind=db.engine, checkfirst=True)
    except Exception as exc:
        db.session.rollback()
        print(f"Warning: exam marking configuration schema sync failed: {exc}")


def ensure_behavior_foundation_attendance():
    """Install the Phase 1 Behavior taxonomy and daily attendance schema."""
    try:
        from .models import (
            BehaviorActionChoice,
            BehaviorAttendanceDay,
            BehaviorAttendanceRecord,
            BehaviorAttendanceStatus,
            BehaviorSubCategory,
        )

        dialect = db.engine.dialect.name
        add_column_if_missing(
            "behavior_actions",
            "behavior_subcategory_id",
            column_sql(dialect, "behavior_subcategory_id", "INTEGER"),
        )
        add_column_if_missing(
            "behavior_actions",
            "behavior_type",
            column_sql(dialect, "behavior_type", "VARCHAR(30) NOT NULL DEFAULT 'direct_action'"),
        )
        add_column_if_missing(
            "behavior_events",
            "behavior_action_choice_id",
            column_sql(dialect, "behavior_action_choice_id", "INTEGER"),
        )
        add_column_if_missing(
            "behavior_configurations",
            "behavior_attendance_scoring_enabled",
            column_sql(dialect, "behavior_attendance_scoring_enabled", "BOOLEAN NOT NULL DEFAULT TRUE"),
        )
        # Attendance VOID is additive: existing rows become ACTIVE and retain
        # their original snapshots; no historical record is rewritten.
        add_column_if_missing(
            "behavior_attendance_records",
            "status",
            column_sql(dialect, "status", "VARCHAR(10) NOT NULL DEFAULT 'active'"),
        )
        add_column_if_missing(
            "behavior_attendance_records",
            "voided_by",
            column_sql(dialect, "voided_by", "INTEGER"),
        )
        add_column_if_missing(
            "behavior_attendance_records",
            "voided_at",
            column_sql(dialect, "voided_at", "DATETIME"),
        )
        add_column_if_missing(
            "behavior_attendance_records",
            "void_reason",
            column_sql(dialect, "void_reason", "VARCHAR(255)"),
        )
        for model in (
            BehaviorSubCategory,
            BehaviorActionChoice,
            BehaviorAttendanceStatus,
            BehaviorAttendanceDay,
            BehaviorAttendanceRecord,
        ):
            model.__table__.create(bind=db.engine, checkfirst=True)
        add_index_if_missing("behavior_actions", "ix_behavior_actions_behavior_subcategory_id", ["behavior_subcategory_id"])
        add_index_if_missing("behavior_events", "ix_behavior_events_behavior_action_choice_id", ["behavior_action_choice_id"])
        add_index_if_missing("behavior_attendance_records", "ix_behavior_attendance_records_status", ["status"])
        add_index_if_missing("behavior_attendance_records", "ix_behavior_attendance_records_voided_by", ["voided_by"])
    except Exception as exc:
        db.session.rollback()
        print(f"Warning: Behavior Phase 1 schema sync failed: {exc}")


def ensure_behavior_configuration_levels():
    """Create the normalized config-to-year-level membership table."""
    try:
        inspector = inspect(db.engine)
        if not inspector.has_table("behavior_configurations"):
            return
        from .models import BehaviorConfiguration, BehaviorConfigurationLevel

        BehaviorConfigurationLevel.__table__.create(bind=db.engine, checkfirst=True)
        add_index_if_missing(
            "behavior_configuration_levels",
            "ix_behavior_configuration_levels_year_level",
            ["academic_year_level_id"],
        )
        for config in BehaviorConfiguration.query.order_by(BehaviorConfiguration.id).all():
            if not config.academic_year_level_id:
                continue
            if not BehaviorConfigurationLevel.query.filter_by(
                behavior_configuration_id=config.id,
            ).first():
                db.session.add(BehaviorConfigurationLevel(
                    behavior_configuration_id=config.id,
                    academic_year_level_id=config.academic_year_level_id,
                ))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        print(f"Warning: Behavior configuration level sync failed: {exc}")


def ensure_behavior_exam_scope():
    """Make Behavior sessions compatible with canonical year-scoped Exams.

    Existing sessions retain their legacy ``exam_type_id``. New sessions may
    use ``exam_id`` instead, so old SQLite databases need a data-preserving
    table rebuild to remove the legacy NOT NULL restriction.
    """
    inspector = inspect(db.engine)
    if not inspector.has_table("behavior_sessions"):
        return
    dialect = db.engine.dialect.name
    add_column_if_missing("behavior_sessions", "exam_id", column_sql(dialect, "exam_id", "INTEGER"))
    inspector = inspect(db.engine)
    columns = {item["name"]: item for item in inspector.get_columns("behavior_sessions")}
    exam_type_column = columns.get("exam_type_id")
    if dialect == "sqlite" and exam_type_column and not exam_type_column.get("nullable", True):
        _rebuild_behavior_sessions_for_exam_scope()
    elif dialect == "postgresql" and exam_type_column and not exam_type_column.get("nullable", True):
        try:
            db.session.execute(
                text(
                    "ALTER TABLE behavior_sessions "
                    "ALTER COLUMN exam_type_id DROP NOT NULL"
                )
            )
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            print(f"Warning: Behavior session nullability sync failed: {exc}")
    elif dialect == "mysql" and exam_type_column and not exam_type_column.get("nullable", True):
        try:
            db.session.execute(text(
                "ALTER TABLE behavior_sessions MODIFY COLUMN exam_type_id INTEGER NULL"
            ))
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            print(f"Warning: Behavior session nullability sync failed: {exc}")

    add_index_if_missing("behavior_sessions", "idx_behavior_sessions_exam_id", ["exam_id"])
    add_foreign_key_if_missing(
        "behavior_sessions",
        "fk_behavior_sessions_exam_id",
        ["exam_id"],
        "exams",
        ["id"],
        ondelete="RESTRICT",
    )
    add_index_if_missing(
        "behavior_sessions",
        "uq_behavior_session_configuration_canonical_exam",
        ["behavior_configuration_id", "exam_id"],
        unique=True,
    )


def ensure_behavior_attendance_scoring():
    """Add the session-owned attendance scoring contract idempotently."""
    dialect = db.engine.dialect.name
    columns = (
        ("behavior_allocation", "NUMERIC(8, 3)"),
        ("attendance_allocation", "NUMERIC(8, 3)"),
        ("attendance_present_weight", "NUMERIC(8, 3)"),
        ("attendance_late_weight", "NUMERIC(8, 3)"),
        ("attendance_absent_weight", "NUMERIC(8, 3)"),
        ("attendance_policy_snapshot", "TEXT"),
        ("attendance_frequency_snapshot", "VARCHAR(20)"),
        ("attendance_weekdays_snapshot", "VARCHAR(32)"),
        ("scoring_policy_version", "VARCHAR(40)"),
        ("period_start_date", "DATE"),
        ("period_end_date", "DATE"),
    )
    for name, type_sql in columns:
        add_column_if_missing(
            "behavior_sessions",
            name,
            column_sql(dialect, name, type_sql),
        )


def ensure_behavior_session_revisions():
    """Create the additive audit table once its referenced tables exist."""
    table = db.metadata.tables.get("behavior_session_revisions")
    if table is None:
        return
    existing = set(inspect(db.engine).get_table_names())
    if {"behavior_sessions", "users"}.issubset(existing):
        table.create(bind=db.engine, checkfirst=True)


def ensure_behavior_attendance_history_snapshots():
    """Backfill missing immutable policy/calendar snapshots conservatively."""
    inspector = inspect(db.engine)
    required = {
        "behavior_sessions",
        "behavior_configurations",
        "behavior_attendance_statuses",
        "behavior_attendance_days",
    }
    tables = set(inspector.get_table_names())
    if not required.issubset(tables):
        return
    has_level_schedule = "academic_year_level_attendance_days" in tables
    try:
        sessions = db.session.execute(text(
            "SELECT id, behavior_configuration_id, attendance_policy_snapshot, "
            "attendance_frequency_snapshot, attendance_weekdays_snapshot "
            "FROM behavior_sessions WHERE attendance_allocation IS NOT NULL"
        )).mappings().all()
        changed = False
        for session in sessions:
            config_id = session["behavior_configuration_id"]
            config = db.session.execute(text(
                "SELECT frequency FROM behavior_configurations WHERE id = :id"
            ), {"id": config_id}).first()
            if not config:
                continue
            frequency_snapshot = session["attendance_frequency_snapshot"]
            weekdays_snapshot = session["attendance_weekdays_snapshot"]
            policy_snapshot = session["attendance_policy_snapshot"]
            if not frequency_snapshot:
                frequency_snapshot = str(config[0] or "monthly").strip().lower()
            if weekdays_snapshot is None:
                if has_level_schedule:
                    level_id = db.session.execute(text(
                        "SELECT academic_year_level_id FROM behavior_configurations "
                        "WHERE id = :id"
                    ), {"id": config_id}).scalar()
                    weekdays = []
                    if level_id is not None:
                        weekdays = db.session.execute(text(
                            "SELECT weekday FROM academic_year_level_attendance_days "
                            "WHERE academic_year_level_id = :level_id AND is_active = 1 "
                            "ORDER BY weekday"
                        ), {"level_id": level_id}).scalars().all()
                    # ``db.create_all()`` can create the new table before the
                    # additive migration has backfilled it. Preserve historical
                    # snapshots during that short compatibility window.
                    if not weekdays:
                        weekdays = db.session.execute(text(
                            "SELECT weekday FROM behavior_attendance_days "
                            "WHERE behavior_configuration_id = :id AND is_active = 1 "
                            "ORDER BY weekday"
                        ), {"id": config_id}).scalars().all()
                else:
                    weekdays = db.session.execute(text(
                        "SELECT weekday FROM behavior_attendance_days "
                        "WHERE behavior_configuration_id = :id AND is_active = 1 "
                        "ORDER BY weekday"
                    ), {"id": config_id}).scalars().all()
                weekdays_snapshot = ",".join(str(value) for value in weekdays)
            if not policy_snapshot:
                status_rows = db.session.execute(text(
                    "SELECT key, polarity, points FROM behavior_attendance_statuses "
                    "WHERE behavior_configuration_id = :id AND is_active = 1"
                ), {"id": config_id}).mappings().all()
                if status_rows:
                    weights = {}
                    for row in status_rows:
                        points = Decimal(str(row["points"] or 0))
                        if row["polarity"] == "negative":
                            points = -points
                        elif row["polarity"] != "positive":
                            points = Decimal("0")
                        weights[row["key"]] = str(points.quantize(Decimal("0.001")))
                    policy_snapshot = json.dumps({
                        "version": "attendance-normalization-v1",
                        "weights": weights,
                    }, sort_keys=True)
            db.session.execute(text(
                "UPDATE behavior_sessions SET "
                "attendance_policy_snapshot = :policy, "
                "attendance_frequency_snapshot = :frequency, "
                "attendance_weekdays_snapshot = :weekdays "
                "WHERE id = :id"
            ), {
                "policy": policy_snapshot,
                "frequency": frequency_snapshot,
                "weekdays": weekdays_snapshot,
                "id": session["id"],
            })
            changed = True
        if changed:
            db.session.commit()
    except Exception as exc:
        db.session.rollback()
        print(f"Warning: Behavior Attendance history snapshot sync failed: {exc}")


def ensure_behavior_allocation_integrity():
    """Install the allocation-total constraint without rewriting history."""
    inspector = inspect(db.engine)
    if not inspector.has_table("behavior_sessions"):
        return
    columns = {item["name"] for item in inspector.get_columns("behavior_sessions")}
    if not {"maximum_score", "behavior_allocation", "attendance_allocation"}.issubset(columns):
        return

    condition = (
        "(behavior_allocation IS NULL AND attendance_allocation IS NULL) OR "
        "(behavior_allocation IS NOT NULL AND attendance_allocation IS NOT NULL "
        "AND behavior_allocation + attendance_allocation = maximum_score)"
    )
    invalid = db.session.execute(text(
        "SELECT id FROM behavior_sessions WHERE NOT (" + condition + ") LIMIT 1"
    )).first()
    if invalid:
        print(
            "Warning: Behavior allocation CHECK was not added because existing "
            "session rows contain incompatible allocation data."
        )
        return

    constraint_name = "ck_behavior_session_allocation_total"
    dialect = db.engine.dialect.name
    if dialect == "postgresql":
        exists = db.session.execute(text(
            "SELECT 1 FROM pg_constraint WHERE conname = :name"
        ), {"name": constraint_name}).first()
        if not exists:
            try:
                db.session.execute(text(
                    "ALTER TABLE behavior_sessions ADD CONSTRAINT "
                    + constraint_name + " CHECK (" + condition + ")"
                ))
                db.session.commit()
            except Exception as exc:
                db.session.rollback()
                print(f"Warning: Behavior allocation CHECK sync failed: {exc}")
        return
    if dialect == "mysql":
        try:
            constraints = inspector.get_check_constraints("behavior_sessions")
            if not any(item.get("name") == constraint_name for item in constraints):
                db.session.execute(text(
                    "ALTER TABLE behavior_sessions ADD CONSTRAINT "
                    + constraint_name + " CHECK (" + condition + ")"
                ))
                db.session.commit()
        except Exception as exc:
            db.session.rollback()
            print(f"Warning: Behavior allocation CHECK sync failed: {exc}")
        return
    if dialect != "sqlite":
        return

    table_sql = db.session.execute(text(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'behavior_sessions'"
    )).scalar() or ""
    if constraint_name in table_sql:
        return

    connection = db.engine.connect()
    transaction = None
    try:
        transaction = connection.begin()
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.execute(text(
            "CREATE TABLE behavior_sessions_phase3a ("
            "id INTEGER NOT NULL PRIMARY KEY, "
            "behavior_configuration_id INTEGER NOT NULL, "
            "exam_type_id INTEGER NULL, exam_id INTEGER NULL, "
            "session_label VARCHAR(120) NOT NULL, maximum_score NUMERIC(8, 3) NOT NULL, "
            "behavior_allocation NUMERIC(8, 3) NULL, attendance_allocation NUMERIC(8, 3) NULL, "
            "attendance_present_weight NUMERIC(8, 3) NULL, attendance_late_weight NUMERIC(8, 3) NULL, "
            "attendance_absent_weight NUMERIC(8, 3) NULL, scoring_policy_version VARCHAR(40) NULL, "
            "sort_order INTEGER NOT NULL DEFAULT 0, is_active BOOLEAN NOT NULL DEFAULT 1, "
            "created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, "
            "CONSTRAINT uq_behavior_session_configuration_exam UNIQUE (behavior_configuration_id, exam_type_id), "
            "CONSTRAINT uq_behavior_session_configuration_canonical_exam UNIQUE (behavior_configuration_id, exam_id), "
            "CONSTRAINT ck_behavior_session_maximum_positive CHECK (maximum_score > 0), "
            "CONSTRAINT ck_behavior_session_allocation_total CHECK (" + condition + "), "
            "FOREIGN KEY(behavior_configuration_id) REFERENCES behavior_configurations(id) ON DELETE CASCADE, "
            "FOREIGN KEY(exam_type_id) REFERENCES exam_types(id) ON DELETE RESTRICT, "
            "FOREIGN KEY(exam_id) REFERENCES exams(id) ON DELETE RESTRICT)"
        ))
        connection.execute(text(
            "INSERT INTO behavior_sessions_phase3a ("
            "id, behavior_configuration_id, exam_type_id, exam_id, session_label, maximum_score, "
            "behavior_allocation, attendance_allocation, attendance_present_weight, "
            "attendance_late_weight, attendance_absent_weight, scoring_policy_version, "
            "sort_order, is_active, created_at, updated_at) "
            "SELECT id, behavior_configuration_id, exam_type_id, exam_id, session_label, maximum_score, "
            "behavior_allocation, attendance_allocation, attendance_present_weight, "
            "attendance_late_weight, attendance_absent_weight, scoring_policy_version, "
            "sort_order, is_active, created_at, updated_at FROM behavior_sessions"
        ))
        connection.execute(text("DROP TABLE behavior_sessions"))
        connection.execute(text("ALTER TABLE behavior_sessions_phase3a RENAME TO behavior_sessions"))
        transaction.commit()
        transaction = None
    except Exception as exc:
        if transaction is not None:
            transaction.rollback()
        print(f"Warning: Behavior allocation SQLite schema sync failed: {exc}")
    finally:
        try:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        finally:
            connection.close()
    for index_name, index_columns in {
        "ix_behavior_sessions_behavior_configuration_id": ["behavior_configuration_id"],
        "ix_behavior_sessions_exam_type_id": ["exam_type_id"],
        "ix_behavior_sessions_exam_id": ["exam_id"],
        "ix_behavior_sessions_is_active": ["is_active"],
    }.items():
        add_index_if_missing("behavior_sessions", index_name, index_columns)


def _rebuild_behavior_sessions_for_exam_scope():
    """Rebuild the legacy SQLite table without changing existing rows."""
    connection = db.engine.connect()
    transaction = None
    try:
        transaction = connection.begin()
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        columns = {item["name"] for item in inspect(connection).get_columns("behavior_sessions")}
        exam_id_expression = "exam_id" if "exam_id" in columns else "NULL"
        connection.execute(text(
            "CREATE TABLE behavior_sessions_phase2d2 ("
            "id INTEGER NOT NULL PRIMARY KEY, "
            "behavior_configuration_id INTEGER NOT NULL, "
            "exam_type_id INTEGER NULL, "
            "exam_id INTEGER NULL, "
            "session_label VARCHAR(120) NOT NULL, "
            "maximum_score NUMERIC(8, 3) NOT NULL, "
            "sort_order INTEGER NOT NULL DEFAULT 0, "
            "is_active BOOLEAN NOT NULL DEFAULT 1, "
            "created_at DATETIME NOT NULL, "
            "updated_at DATETIME NOT NULL, "
            "CONSTRAINT uq_behavior_session_configuration_exam UNIQUE "
            "(behavior_configuration_id, exam_type_id), "
            "CONSTRAINT uq_behavior_session_configuration_canonical_exam UNIQUE "
            "(behavior_configuration_id, exam_id), "
            "CONSTRAINT ck_behavior_session_maximum_positive CHECK (maximum_score > 0), "
            "FOREIGN KEY(behavior_configuration_id) REFERENCES behavior_configurations(id) ON DELETE CASCADE, "
            "FOREIGN KEY(exam_type_id) REFERENCES exam_types(id) ON DELETE RESTRICT, "
            "FOREIGN KEY(exam_id) REFERENCES exams(id) ON DELETE RESTRICT"
            ")"
        ))
        connection.execute(text(
            "INSERT INTO behavior_sessions_phase2d2 "
            "(id, behavior_configuration_id, exam_type_id, exam_id, session_label, "
            "maximum_score, sort_order, is_active, created_at, updated_at) "
            f"SELECT id, behavior_configuration_id, exam_type_id, {exam_id_expression}, session_label, "
            "maximum_score, sort_order, is_active, created_at, updated_at "
            "FROM behavior_sessions"
        ))
        connection.execute(text("DROP TABLE behavior_sessions"))
        connection.execute(text(
            "ALTER TABLE behavior_sessions_phase2d2 RENAME TO behavior_sessions"
        ))
        transaction.commit()
        transaction = None
    except Exception as exc:
        if transaction is not None:
            transaction.rollback()
        print(f"Warning: Behavior session SQLite schema sync failed: {exc}")
    finally:
        try:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        finally:
            connection.close()


def ensure_behavior_session_grading():
    """Make Behavior grade bands session-owned and raw-score based.

    The first Behavior release keyed grades by configuration and stored
    percentage ranges. Existing rows are mapped to a session only when a
    configuration has exactly one session; those ranges are converted to that
    session's raw maximum. Ambiguous legacy rows remain readable in the table
    but are deliberately not used by new session-scoped lookups.
    """
    inspector = inspect(db.engine)
    if not inspector.has_table("behavior_grade_scales"):
        return
    if not inspector.has_table("behavior_sessions"):
        return
    dialect = db.engine.dialect.name
    columns = {item["name"] for item in inspector.get_columns("behavior_grade_scales")}
    had_session_column = "behavior_session_id" in columns
    if not had_session_column:
        add_column_if_missing(
            "behavior_grade_scales",
            "behavior_session_id",
            column_sql(dialect, "behavior_session_id", "INTEGER"),
        )
        inspector = inspect(db.engine)
    add_foreign_key_if_missing(
        "behavior_grade_scales",
        "fk_behavior_grade_scales_session",
        ["behavior_session_id"],
        "behavior_sessions",
        ["id"],
        ondelete="CASCADE",
    )

    unique_constraints = inspector.get_unique_constraints("behavior_grade_scales")
    indexes = inspector.get_indexes("behavior_grade_scales")
    old_scope_unique = any(
        tuple(item.get("column_names") or []) == ("behavior_configuration_id", "grade")
        for item in unique_constraints + indexes
        if item.get("unique") or item in unique_constraints
    )
    session_scope_unique = any(
        tuple(item.get("column_names") or []) == ("behavior_session_id", "grade")
        for item in unique_constraints + indexes
        if item.get("unique") or item in unique_constraints
    )

    if dialect == "sqlite" and (not had_session_column or old_scope_unique or not session_scope_unique):
        _rebuild_behavior_grade_scales_sqlite(had_session_column)
        return

    if dialect == "postgresql":
        _alter_behavior_grade_scales_postgresql(had_session_column, old_scope_unique)
        return

    if dialect == "mysql":
        _alter_behavior_grade_scales_mysql(had_session_column, old_scope_unique)


def _rebuild_behavior_grade_scales_sqlite(had_session_column):
    """Rebuild SQLite's constrained table without losing Behavior rows."""
    connection = db.engine.connect()
    transaction = None
    try:
        transaction = connection.begin()
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        session_expression = (
            "behavior_session_id"
            if had_session_column
            else "CASE WHEN (SELECT COUNT(*) FROM behavior_sessions s "
                 "WHERE s.behavior_configuration_id = behavior_grade_scales.behavior_configuration_id) = 1 "
                 "THEN (SELECT s.id FROM behavior_sessions s "
                 "WHERE s.behavior_configuration_id = behavior_grade_scales.behavior_configuration_id LIMIT 1) "
                 "ELSE NULL END"
        )
        if had_session_column:
            minimum_expression = "min_score"
            maximum_expression = "max_score"
        else:
            minimum_expression = (
                "CASE WHEN (SELECT COUNT(*) FROM behavior_sessions s "
                "WHERE s.behavior_configuration_id = behavior_grade_scales.behavior_configuration_id) = 1 "
                "THEN min_score * (SELECT s.maximum_score FROM behavior_sessions s "
                "WHERE s.behavior_configuration_id = behavior_grade_scales.behavior_configuration_id LIMIT 1) / 100 "
                "ELSE min_score END"
            )
            maximum_expression = (
                "CASE WHEN (SELECT COUNT(*) FROM behavior_sessions s "
                "WHERE s.behavior_configuration_id = behavior_grade_scales.behavior_configuration_id) = 1 "
                "THEN max_score * (SELECT s.maximum_score FROM behavior_sessions s "
                "WHERE s.behavior_configuration_id = behavior_grade_scales.behavior_configuration_id LIMIT 1) / 100 "
                "ELSE max_score END"
            )
        connection.execute(text(
            "CREATE TABLE behavior_grade_scales_phase2d2 ("
            "id INTEGER NOT NULL PRIMARY KEY, "
            "behavior_configuration_id INTEGER NOT NULL, "
            "behavior_session_id INTEGER NULL, "
            "grade VARCHAR(20) NOT NULL, "
            "min_score NUMERIC(8, 3) NOT NULL, "
            "max_score NUMERIC(8, 3) NOT NULL, "
            "grade_point NUMERIC(6, 3) NOT NULL DEFAULT 0, "
            "description VARCHAR(160) NULL, "
            "sort_order INTEGER NOT NULL DEFAULT 0, "
            "is_active BOOLEAN NOT NULL DEFAULT 1, "
            "is_pass BOOLEAN NOT NULL DEFAULT 1, "
            "created_at DATETIME NOT NULL, "
            "updated_at DATETIME NOT NULL, "
            "CONSTRAINT uq_behavior_grade_scale_session_grade UNIQUE (behavior_session_id, grade), "
            "CONSTRAINT ck_behavior_grade_scale_raw_score_range CHECK "
            "(min_score >= 0 AND max_score >= 0 AND min_score <= max_score), "
            "CONSTRAINT ck_behavior_grade_scale_point_nonnegative CHECK (grade_point >= 0), "
            "FOREIGN KEY(behavior_configuration_id) REFERENCES behavior_configurations(id) ON DELETE CASCADE, "
            "FOREIGN KEY(behavior_session_id) REFERENCES behavior_sessions(id) ON DELETE CASCADE"
            ")"
        ))
        connection.execute(text(
            "INSERT INTO behavior_grade_scales_phase2d2 "
            "(id, behavior_configuration_id, behavior_session_id, grade, min_score, max_score, "
            "grade_point, description, sort_order, is_active, is_pass, created_at, updated_at) "
            "SELECT id, behavior_configuration_id, " + session_expression + ", grade, "
            + minimum_expression + ", " + maximum_expression + ", grade_point, description, sort_order, "
            "is_active, is_pass, created_at, updated_at FROM behavior_grade_scales"
        ))
        connection.execute(text("DROP TABLE behavior_grade_scales"))
        connection.execute(text(
            "ALTER TABLE behavior_grade_scales_phase2d2 RENAME TO behavior_grade_scales"
        ))
        connection.execute(text(
            "CREATE INDEX ix_behavior_grade_scales_configuration "
            "ON behavior_grade_scales (behavior_configuration_id)"
        ))
        connection.execute(text(
            "CREATE INDEX ix_behavior_grade_scales_session "
            "ON behavior_grade_scales (behavior_session_id)"
        ))
        transaction.commit()
        transaction = None
    except Exception as exc:
        if transaction is not None:
            transaction.rollback()
        print(f"Warning: Behavior grade scale SQLite schema sync failed: {exc}")
    finally:
        try:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        finally:
            connection.close()


def _alter_behavior_grade_scales_postgresql(had_session_column, old_scope_unique):
    """Upgrade PostgreSQL constraints in place."""
    try:
        if not had_session_column:
            db.session.execute(text(
                "UPDATE behavior_grade_scales b SET behavior_session_id = s.id, "
                "min_score = b.min_score * s.maximum_score / 100, "
                "max_score = b.max_score * s.maximum_score / 100 "
                "FROM behavior_sessions s WHERE s.behavior_configuration_id = b.behavior_configuration_id "
                "AND (SELECT COUNT(*) FROM behavior_sessions s2 "
                "WHERE s2.behavior_configuration_id = b.behavior_configuration_id) = 1"
            ))
        inspector = inspect(db.engine)
        if old_scope_unique:
            for item in inspector.get_unique_constraints("behavior_grade_scales"):
                if tuple(item.get("column_names") or []) == (
                    "behavior_configuration_id",
                    "grade",
                ):
                    name = item.get("name")
                    if name:
                        db.session.execute(text(
                            f'ALTER TABLE behavior_grade_scales DROP CONSTRAINT IF EXISTS "{name}"'
                        ))
            for item in inspector.get_indexes("behavior_grade_scales"):
                if (
                    item.get("unique")
                    and tuple(item.get("column_names") or []) == (
                        "behavior_configuration_id",
                        "grade",
                    )
                ):
                    name = item.get("name")
                    if name:
                        db.session.execute(text(f'DROP INDEX IF EXISTS "{name}"'))
        check_names = {
            "ck_behavior_grade_scale_percentage_range",
            "ck_behavior_grade_scale_raw_score_range",
        }
        existing_checks = db.session.execute(text(
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = 'behavior_grade_scales'::regclass AND contype = 'c'"
        ))
        for row in existing_checks:
            if row[0] in check_names:
                db.session.execute(text(
                    f'ALTER TABLE behavior_grade_scales DROP CONSTRAINT IF EXISTS "{row[0]}"'
                ))
        existing_checks = {
            row[0]
            for row in db.session.execute(text(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'behavior_grade_scales'::regclass AND contype = 'c'"
            ))
        }
        if "ck_behavior_grade_scale_raw_score_range" not in existing_checks:
            db.session.execute(text(
                "ALTER TABLE behavior_grade_scales ADD CONSTRAINT "
                "ck_behavior_grade_scale_raw_score_range CHECK "
                "(min_score >= 0 AND max_score >= 0 AND min_score <= max_score)"
            ))
        inspector = inspect(db.engine)
        has_session_unique = any(
            tuple(item.get("column_names") or []) == ("behavior_session_id", "grade")
            for item in inspector.get_unique_constraints("behavior_grade_scales")
        ) or any(
            item.get("unique")
            and tuple(item.get("column_names") or []) == ("behavior_session_id", "grade")
            for item in inspector.get_indexes("behavior_grade_scales")
        )
        if not has_session_unique:
            db.session.execute(text(
                "CREATE UNIQUE INDEX uq_behavior_grade_scale_session_grade "
                "ON behavior_grade_scales (behavior_session_id, grade)"
            ))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        print(f"Warning: Behavior grade scale PostgreSQL schema sync failed: {exc}")


def _alter_behavior_grade_scales_mysql(had_session_column, old_scope_unique):
    """Upgrade MySQL/MariaDB constraints in place where supported."""
    try:
        if not had_session_column:
            db.session.execute(text(
                "UPDATE behavior_grade_scales b JOIN behavior_sessions s "
                "ON s.behavior_configuration_id = b.behavior_configuration_id "
                "SET b.behavior_session_id = s.id, "
                "b.min_score = b.min_score * s.maximum_score / 100, "
                "b.max_score = b.max_score * s.maximum_score / 100 "
                "WHERE (SELECT COUNT(*) FROM behavior_sessions s2 "
                "WHERE s2.behavior_configuration_id = b.behavior_configuration_id) = 1"
            ))
        inspector = inspect(db.engine)
        if old_scope_unique:
            for item in inspector.get_indexes("behavior_grade_scales"):
                if (
                    item.get("unique")
                    and tuple(item.get("column_names") or []) == (
                        "behavior_configuration_id",
                        "grade",
                    )
                ):
                    name = item.get("name")
                    if name:
                        db.session.execute(text(
                            f"ALTER TABLE behavior_grade_scales DROP INDEX `{name}`"
                        ))
        for constraint in inspector.get_unique_constraints("behavior_grade_scales"):
            if tuple(constraint.get("column_names") or []) == (
                "behavior_configuration_id",
                "grade",
            ) and constraint.get("name"):
                db.session.execute(text(
                    f"ALTER TABLE behavior_grade_scales DROP INDEX `{constraint['name']}`"
                ))
        inspector = inspect(db.engine)
        has_session_unique = any(
            item.get("unique")
            and tuple(item.get("column_names") or []) == ("behavior_session_id", "grade")
            for item in inspector.get_indexes("behavior_grade_scales")
        ) or any(
            tuple(item.get("column_names") or []) == ("behavior_session_id", "grade")
            for item in inspector.get_unique_constraints("behavior_grade_scales")
        )
        if not has_session_unique:
            db.session.execute(text(
                "ALTER TABLE behavior_grade_scales ADD UNIQUE INDEX "
                "uq_behavior_grade_scale_session_grade (behavior_session_id, grade)"
            ))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        print(f"Warning: Behavior grade scale MySQL schema sync failed: {exc}")


def ensure_phase4c_student_year_nullable():
    """Allow the legacy student year snapshot to be cleared by final purge."""
    if db.engine.dialect.name != "postgresql":
        return
    inspector = inspect(db.engine)
    if not inspector.has_table("students"):
        return
    column = next(
        (item for item in inspector.get_columns("students") if item["name"] == "academic_year_id"),
        None,
    )
    if not column or column.get("nullable", True):
        return
    try:
        db.session.execute(
            text(
                "ALTER TABLE students "
                "ALTER COLUMN academic_year_id DROP NOT NULL"
            )
        )
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        print(f"Warning: Phase 4C student schema sync failed: {exc}")


def ensure_phase4a_promotion_rule_scope():
    """Repair the legacy PostgreSQL PromotionRule uniqueness scope safely.

    Phase 4A was originally shipped as a standalone migration, which is not
    enough for existing Render deployments without shell access.  This startup
    sync applies only the schema change that the application model requires.
    It refuses to alter the table when the target key already contains
    duplicates, preserving the database for manual review.
    """
    if db.engine.dialect.name != "postgresql":
        return

    inspector = inspect(db.engine)
    if not inspector.has_table("promotion_rules"):
        return

    connection = db.engine.connect()
    transaction = connection.begin()
    try:
        columns = {item["name"] for item in inspector.get_columns("promotion_rules")}
        if "exam_id" not in columns:
            connection.execute(
                text("ALTER TABLE promotion_rules ADD COLUMN exam_id INTEGER")
            )

        duplicates = connection.execute(
            text(
                "SELECT academic_year_id, academic_year_level_id, exam_id, COUNT(*) "
                "FROM promotion_rules "
                "GROUP BY academic_year_id, academic_year_level_id, exam_id "
                "HAVING COUNT(*) > 1 LIMIT 1"
            )
        ).first()
        if duplicates:
            transaction.rollback()
            print(
                "Warning: Phase 4A promotion rule sync skipped; duplicate target "
                f"scope found: {tuple(duplicates)}"
            )
            return

        constraints = {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT conname FROM pg_constraint "
                    "WHERE conrelid = 'promotion_rules'::regclass"
                )
            )
        }
        if "uq_promotion_rule_year_level" in constraints:
            connection.execute(
                text(
                    "ALTER TABLE promotion_rules "
                    "DROP CONSTRAINT uq_promotion_rule_year_level"
                )
            )
        if "uq_promotion_rule_year_level_exam" not in constraints:
            connection.execute(
                text(
                    "ALTER TABLE promotion_rules ADD CONSTRAINT "
                    "uq_promotion_rule_year_level_exam UNIQUE "
                    "(academic_year_id, academic_year_level_id, exam_id)"
                )
            )
        if "fk_promotion_rules_exam_id" not in constraints:
            connection.execute(
                text(
                    "ALTER TABLE promotion_rules ADD CONSTRAINT "
                    "fk_promotion_rules_exam_id FOREIGN KEY (exam_id) "
                    "REFERENCES exams(id) ON DELETE SET NULL"
                )
            )
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_promotion_rules_exam_id "
                "ON promotion_rules (exam_id)"
            )
        )
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO schema_migrations (version, applied_at) "
                "VALUES ('phase_4a_exam_aware_promotion_rules_v1', CURRENT_TIMESTAMP) "
                "ON CONFLICT (version) DO NOTHING"
            )
        )
        transaction.commit()
    except Exception as exc:
        transaction.rollback()
        print(f"Warning: Phase 4A promotion rule sync failed: {exc}")
    finally:
        connection.close()


def seed_legacy_student_genders():
    """Seed the existing demonstration students once without altering recorded values."""
    from .models import Setting, Student

    try:
        marker_key = "student_gender_backfill_v1"
        if db.session.get(Setting, marker_key):
            return

        missing_gender_students = (
            Student.query.filter(Student.gender.is_(None))
            .order_by(Student.id)
            .all()
        )
        for index, student in enumerate(missing_gender_students):
            # Existing records are sample data. A deterministic split makes the
            # local report preview meaningful without overwriting later choices.
            student.gender = "Male" if index % 2 == 0 else "Female"

        db.session.add(Setting(key=marker_key, value="completed"))
        db.session.commit()
    except Exception:
        db.session.rollback()


def sync_all_model_columns():
    """Add any mapped model column that is missing from an already-existing table.

    ``db.create_all()`` only creates missing *tables*; it never alters existing
    ones. This walks every mapped table/column and issues idempotent, best-effort
    ``ALTER TABLE ... ADD COLUMN`` statements so new model columns appear on old
    databases automatically. Each statement is isolated so one failure can never
    brick startup.
    """
    inspector = inspect(db.engine)
    dialect = db.engine.dialect
    for table in db.metadata.sorted_tables:
        try:
            if not inspector.has_table(table.name):
                continue  # brand-new table; db.create_all() already handled it
            existing = {row["name"] for row in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing:
                    continue
                add_model_column(table, column, dialect)
        except Exception as e:
            # Handle connection errors during inspection (e.g., Railway MySQL timeout)
            # Log and continue to next table rather than failing startup
            print(f"Warning: Could not inspect table {table.name}: {e}")
            db.session.rollback()
            # Refresh inspector to handle potential connection loss
            inspector = inspect(db.engine)
            continue


def add_model_column(table, column, dialect):
    prep = dialect.identifier_preparer
    tbl = prep.format_table(table)
    col = prep.quote(column.name)
    try:
        type_sql = column.type.compile(dialect=dialect)
    except Exception:
        return  # unsupported/unknown type: skip rather than crash startup
    default_sql = _model_column_default_sql(column)

    # Prefer honoring NOT NULL + default; degrade to a nullable column so the
    # ALTER can't fail on a table that already holds rows.
    candidates = []
    if not column.nullable and default_sql is not None:
        candidates.append(f"{col} {type_sql} NOT NULL DEFAULT {default_sql}")
    if default_sql is not None:
        candidates.append(f"{col} {type_sql} NULL DEFAULT {default_sql}")
    candidates.append(f"{col} {type_sql} NULL")

    for body in candidates:
        try:
            db.session.execute(text(f"ALTER TABLE {tbl} ADD COLUMN {body}"))
            db.session.commit()
            return
        except Exception:
            db.session.rollback()


def _model_column_default_sql(column):
    """Best-effort SQL literal for a column's default, or None if not expressible."""
    server_default = column.server_default
    if server_default is not None:
        arg = getattr(server_default, "arg", None)
        text_val = getattr(arg, "text", None)
        if text_val:
            return text_val
    default = column.default
    if default is not None and getattr(default, "is_scalar", False):
        value = default.arg
        if isinstance(value, bool):
            return "1" if value else "0"
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, str):
            return "'" + value.replace("'", "''") + "'"
    return None


def _infer_school_stage(level_name):
    normalized = " ".join(str(level_name or "").strip().lower().replace("-", " ").split())
    if "kindergarten" in normalized or normalized in {"kg", "xanaan", "xannaano", "xanaano"}:
        return "kindergarten"
    if "secondary" in normalized or "dugsi sare" in normalized or normalized == "sare":
        return "secondary"
    if "lower primary" in normalized or "dugsi hoose" in normalized or "hoose" in normalized:
        return "lower_primary"
    if (
        "upper primary" in normalized
        or "primary" in normalized
        or "middle" in normalized
        or "dugsi dhexe" in normalized
        or "dhexe" in normalized
    ):
        return "upper_primary"
    return None


def backfill_academic_year_level_stages():
    """Give existing year-level rows an explicit school-stage classification."""
    inspector = inspect(db.engine)
    if not inspector.has_table("academic_year_levels"):
        return
    columns = {row["name"] for row in inspector.get_columns("academic_year_levels")}
    if "school_stage" not in columns:
        return
    try:
        rows = db.session.execute(
            text("SELECT id, name, school_stage FROM academic_year_levels")
        ).mappings().all()
        changed = False
        for row in rows:
            if row["school_stage"]:
                continue
            stage = _infer_school_stage(row["name"])
            if stage:
                db.session.execute(
                    text("UPDATE academic_year_levels SET school_stage = :stage WHERE id = :id"),
                    {"stage": stage, "id": row["id"]},
                )
                changed = True
        if changed:
            db.session.commit()
    except Exception:
        db.session.rollback()


def add_column_if_missing(table, column, ddl):
    inspector = inspect(db.engine)
    if not inspector.has_table(table):
        return
    existing = {row["name"] for row in inspector.get_columns(table)}
    if column in existing:
        return
    try:
        db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))
        db.session.commit()
    except Exception:
        db.session.rollback()


def add_index_if_missing(table, index_name, columns, unique=False):
    inspector = inspect(db.engine)
    if not inspector.has_table(table):
        return
    indexes = inspector.get_indexes(table)
    unique_constraints = inspector.get_unique_constraints(table)
    names = {idx.get("name") for idx in indexes} | {item.get("name") for item in unique_constraints}
    covered = {tuple(idx.get("column_names") or []) for idx in indexes}
    covered |= {tuple(item.get("column_names") or []) for item in unique_constraints}
    # Skip if an index with this name exists or one already covers the same columns.
    if index_name in names or tuple(columns) in covered:
        return
    cols = ", ".join(columns)
    # An index is a performance optimization, not required for correctness.
    # Never let it brick startup (e.g. storage-engine quirks on legacy DBs).
    try:
        unique_sql = "UNIQUE " if unique else ""
        db.session.execute(text(f"CREATE {unique_sql}INDEX {index_name} ON {table} ({cols})"))
        db.session.commit()
    except Exception:
        db.session.rollback()


def remove_obsolete_subject_short_name_settings():
    """Remove retired, non-relational display preferences once.

    Subject names now have one authoritative value: ``subjects.name``.  These
    old Settings entries only controlled display aliases, so removing them does
    not alter subjects, results, schedules, or any historical record.
    """
    from .models import Setting

    try:
        keys = ["display_subject_names"]
        Setting.query.filter(
            (Setting.key.in_(keys)) | (Setting.key.like("subject_short_name_%"))
        ).delete(synchronize_session=False)
        db.session.commit()
    except Exception:
        db.session.rollback()


def migrate_promotion_evaluation_schema():
    """Make Phase 3C nullable outcomes safe on existing databases.

    Phase 3B required PASS/FAIL values.  Phase 3C must also retain an
    explicit INCOMPLETE/INVALID status without inventing a final outcome.
    PostgreSQL can alter this in place; SQLite receives a data-preserving
    table rebuild because it cannot drop old NOT NULL/check constraints.
    """
    inspector = inspect(db.engine)
    if not inspector.has_table("promotion_evaluations"):
        return
    columns = {item["name"]: item for item in inspector.get_columns("promotion_evaluations")}
    needs_nullable_outcomes = any(
        not columns.get(name, {}).get("nullable", True)
        for name in ("overall_percentage", "base_outcome", "final_outcome")
    )
    if not needs_nullable_outcomes:
        return
    dialect = db.engine.dialect.name
    if dialect == "postgresql":
        try:
            db.session.execute(text(
                "ALTER TABLE promotion_evaluations "
                "ALTER COLUMN overall_percentage DROP NOT NULL, "
                "ALTER COLUMN base_outcome DROP NOT NULL, "
                "ALTER COLUMN final_outcome DROP NOT NULL"
            ))
            constraints = db.session.execute(text(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'promotion_evaluations'::regclass"
            ))
            names = {row[0] for row in constraints}
            for name in ("ck_promotion_evaluation_base_outcome", "ck_promotion_evaluation_final_outcome"):
                if name in names:
                    db.session.execute(text(f"ALTER TABLE promotion_evaluations DROP CONSTRAINT {name}"))
            db.session.execute(text(
                "ALTER TABLE promotion_evaluations ADD CONSTRAINT "
                "ck_promotion_evaluation_base_outcome CHECK "
                "(base_outcome IS NULL OR base_outcome IN ('PASS', 'FAIL'))"
            ))
            db.session.execute(text(
                "ALTER TABLE promotion_evaluations ADD CONSTRAINT "
                "ck_promotion_evaluation_final_outcome CHECK "
                "(final_outcome IS NULL OR final_outcome IN ('PASS', 'FAIL'))"
            ))
            db.session.commit()
        except Exception:
            db.session.rollback()
        return
    if dialect != "sqlite":
        return
    existing = set(columns)
    try:
        with db.engine.begin() as connection:
            connection.execute(text("PRAGMA foreign_keys=OFF"))
            connection.execute(text(
                "CREATE TABLE promotion_evaluations_phase3c ("
                "id INTEGER PRIMARY KEY, "
                "student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE RESTRICT, "
                "student_enrollment_id INTEGER NOT NULL REFERENCES student_enrollments(id) ON DELETE RESTRICT, "
                "academic_year_id INTEGER NOT NULL REFERENCES academic_years(id) ON DELETE RESTRICT, "
                "academic_year_level_id INTEGER NOT NULL REFERENCES academic_year_levels(id) ON DELETE RESTRICT, "
                "exam_id INTEGER REFERENCES exams(id) ON DELETE SET NULL, "
                "promotion_rule_id INTEGER REFERENCES promotion_rules(id) ON DELETE SET NULL, "
                "promotion_rule_snapshot_json TEXT NOT NULL DEFAULT '{}', "
                "evaluation_context_json TEXT NOT NULL DEFAULT '{}', "
                "overall_percentage NUMERIC(8, 3), "
                "base_outcome VARCHAR(4), "
                "final_outcome VARCHAR(4), "
                "evaluation_status VARCHAR(20) NOT NULL DEFAULT 'EVALUATED', "
                "critical_subject_results_json TEXT NOT NULL DEFAULT '[]', "
                "override_reason VARCHAR(80), "
                "evaluated_at DATETIME NOT NULL, "
                "created_at DATETIME NOT NULL, "
                "updated_at DATETIME NOT NULL, "
                "CONSTRAINT ck_promotion_evaluation_base_outcome CHECK "
                "(base_outcome IS NULL OR base_outcome IN ('PASS', 'FAIL')), "
                "CONSTRAINT ck_promotion_evaluation_final_outcome CHECK "
                "(final_outcome IS NULL OR final_outcome IN ('PASS', 'FAIL')), "
                "CONSTRAINT ck_promotion_evaluation_status CHECK "
                "(evaluation_status IN ('EVALUATED', 'INCOMPLETE', 'INVALID', 'NOT_EVALUATED'))"
                ")"
            ))
            status_expr = "evaluation_status" if "evaluation_status" in existing else "'EVALUATED'"
            exam_expr = "exam_id" if "exam_id" in existing else "NULL"
            connection.execute(text(
                "INSERT INTO promotion_evaluations_phase3c "
                "(id, student_id, student_enrollment_id, academic_year_id, "
                "academic_year_level_id, exam_id, promotion_rule_id, "
                "promotion_rule_snapshot_json, evaluation_context_json, "
                "overall_percentage, base_outcome, final_outcome, evaluation_status, "
                "critical_subject_results_json, override_reason, evaluated_at, created_at, updated_at) "
                "SELECT id, student_id, student_enrollment_id, academic_year_id, "
                f"academic_year_level_id, {exam_expr}, promotion_rule_id, "
                "promotion_rule_snapshot_json, evaluation_context_json, overall_percentage, "
                "base_outcome, final_outcome, " + status_expr + ", critical_subject_results_json, "
                "override_reason, evaluated_at, created_at, updated_at "
                "FROM promotion_evaluations"
            ))
            connection.execute(text("DROP TABLE promotion_evaluations"))
            connection.execute(text("ALTER TABLE promotion_evaluations_phase3c RENAME TO promotion_evaluations"))
            for name, columns_sql in {
                "ix_promotion_evaluations_student_id": "student_id",
                "ix_promotion_evaluations_student_enrollment_id": "student_enrollment_id",
                "ix_promotion_evaluations_academic_year_id": "academic_year_id",
                "ix_promotion_evaluations_academic_year_level_id": "academic_year_level_id",
                "ix_promotion_evaluations_exam_id": "exam_id",
                "ix_promotion_evaluations_evaluation_status": "evaluation_status",
                "ix_promotion_evaluations_evaluated_at": "evaluated_at",
            }.items():
                connection.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON promotion_evaluations ({columns_sql})"))
            connection.execute(text("PRAGMA foreign_keys=ON"))
    except Exception:
        db.session.rollback()


def migrate_attendance_session_unique_constraint():
    """Scope new attendance rows by scheduled sitting on MySQL deployments.

    Older installs used a unique key without ``exam_session_id``.  That key
    prevents the same student from sitting the same subject in two different
    scheduled sittings, which is no longer correct.  SQLite development DBs
    receive the current model definition on creation; existing SQLite files
    are intentionally left untouched because SQLite cannot safely alter a
    table-level unique constraint in place.
    """
    if db.engine.dialect.name != "mysql":
        return

    inspector = inspect(db.engine)
    if not inspector.has_table("attendance_records"):
        return

    try:
        unique_names = {
            item.get("name")
            for item in inspector.get_unique_constraints("attendance_records")
            if item.get("name")
        }
        index_names = {
            item.get("name")
            for item in inspector.get_indexes("attendance_records")
            if item.get("name") and item.get("unique")
        }
        legacy_name = "uq_student_hall_subject_attendance"
        if legacy_name in unique_names or legacy_name in index_names:
            db.session.execute(text(f"DROP INDEX {legacy_name} ON attendance_records"))
            db.session.commit()

        inspector = inspect(db.engine)
        names = {
            item.get("name")
            for item in inspector.get_unique_constraints("attendance_records")
            if item.get("name")
        }
        names.update(
            item.get("name")
            for item in inspector.get_indexes("attendance_records")
            if item.get("name") and item.get("unique")
        )
        if "uq_student_hall_subject_session_attendance" not in names:
            db.session.execute(text(
                "CREATE UNIQUE INDEX uq_student_hall_subject_session_attendance "
                "ON attendance_records (student_id, exam_hall_id, subject_id, exam_session_id)"
            ))
            db.session.commit()
    except Exception:
        db.session.rollback()


def migrate_exam_schedule_subject_scope_constraint():
    """Backfill and enforce one subject per exam scope and level.

    Existing duplicate schedules are retained for audit/history. The earliest
    assignment keeps the canonical key; later historical duplicates receive a
    suffix, allowing the new unique index to protect every future write.
    """
    inspector = inspect(db.engine)
    if not inspector.has_table("exam_session_subjects"):
        return
    add_column_if_missing(
        "exam_session_subjects",
        "exam_scope_key",
        column_sql(db.engine.dialect.name, "exam_scope_key", "VARCHAR(100)"),
    )
    from .attendance_rules import scheduled_subject_scope_key
    from .models import ExamSession, ExamSessionSubject

    try:
        assignments = (
            ExamSessionSubject.query
            .join(ExamSession, ExamSessionSubject.exam_session_id == ExamSession.id)
            .order_by(ExamSessionSubject.id)
            .all()
        )
        seen = set()
        changed = False
        for assignment in assignments:
            session = assignment.exam_session
            base_key = scheduled_subject_scope_key(
                session.academic_year_id,
                session.exam_id,
                session.exam_type_id,
            )
            pair = (base_key, assignment.academic_level_id, assignment.subject_id)
            desired_key = base_key if pair not in seen else f"{base_key}:historic-{assignment.id}"
            seen.add(pair)
            if assignment.exam_scope_key != desired_key:
                assignment.exam_scope_key = desired_key
                changed = True
        if changed:
            db.session.commit()
        else:
            # The read above still opens a transaction. Release its table
            # lock before the following compatibility migration runs DDL.
            db.session.rollback()
        add_index_if_missing(
            "exam_session_subjects",
            "uq_exam_scope_level_subject",
            ["exam_scope_key", "academic_level_id", "subject_id"],
            unique=True,
        )
    except Exception:
        db.session.rollback()


def migrate_exam_session_subject_level_scope():
    """Allow one shared legacy subject to be scheduled for multiple levels in one sitting."""
    inspector = inspect(db.engine)
    table_name = "exam_session_subjects"
    if not inspector.has_table(table_name):
        return

    old_columns = {"exam_session_id", "subject_id"}
    unique_constraints = [
        item for item in inspector.get_unique_constraints(table_name)
        if item.get("name") == "uq_exam_session_subject"
        or set(item.get("column_names") or []) == old_columns
    ]
    unique_indexes = [
        item for item in inspector.get_indexes(table_name)
        if item.get("unique")
        and (
            item.get("name") == "uq_exam_session_subject"
            or set(item.get("column_names") or []) == old_columns
        )
    ]
    if not unique_constraints and not unique_indexes:
        return

    dialect = db.engine.dialect.name
    try:
        if dialect == "sqlite":
            _rebuild_exam_session_subjects_without_subject_only_unique()
            return

        preparer = db.engine.dialect.identifier_preparer
        with db.engine.begin() as connection:
            if dialect == "mysql":
                names = {
                    item.get("name")
                    for item in unique_constraints + unique_indexes
                    if item.get("name")
                }
                for name in names:
                    quoted = preparer.quote(name)
                    connection.execute(text(
                        f"ALTER TABLE {table_name} DROP INDEX {quoted}"
                    ))
            elif dialect == "postgresql":
                constraint_names = {
                    item.get("name") for item in unique_constraints if item.get("name")
                }
                for name in constraint_names:
                    connection.execute(text(
                        f"ALTER TABLE {table_name} DROP CONSTRAINT IF EXISTS {preparer.quote(name)}"
                    ))
                for item in unique_indexes:
                    name = item.get("name")
                    if name and name not in constraint_names:
                        connection.execute(text(
                            f"DROP INDEX IF EXISTS {preparer.quote(name)}"
                        ))
    except Exception:
        db.session.rollback()
        raise


def ensure_exam_session_subject_scope_constraints():
    """Ensure timetable subjects are unique per exam scope and academic level."""
    table_name = "exam_session_subjects"
    inspector = inspect(db.engine)
    if not inspector.has_table(table_name):
        raise RuntimeError("The timetable subject table is not available.")

    migrate_exam_schedule_subject_scope_constraint()

    def unique_column_sets():
        current = inspect(db.engine)
        constraints = current.get_unique_constraints(table_name)
        indexes = [item for item in current.get_indexes(table_name) if item.get("unique")]
        return [
            set(item.get("column_names") or [])
            for item in constraints + indexes
        ]

    scoped_columns = {"exam_scope_key", "academic_level_id", "subject_id"}
    legacy_columns = {"exam_session_id", "subject_id"}
    if scoped_columns not in unique_column_sets():
        raise RuntimeError("The level-scoped timetable constraint could not be installed.")

    migrate_exam_session_subject_level_scope()
    if legacy_columns in unique_column_sets():
        raise RuntimeError("The obsolete timetable subject constraint is still present.")


def _rebuild_exam_session_subjects_without_subject_only_unique():
    """SQLite cannot drop a table-level UNIQUE constraint without rebuilding."""
    from .models import ExamSessionSubject

    source = ExamSessionSubject.__table__
    temporary_name = "exam_session_subjects_level_scope_new"
    metadata = source.metadata
    columns = [
        Column(
            column.name,
            column.type,
            primary_key=column.primary_key,
            nullable=column.nullable,
            autoincrement=column.autoincrement,
            server_default=column.server_default,
        )
        for column in source.columns
    ]
    constraints = []
    for constraint in source.constraints:
        if isinstance(constraint, UniqueConstraint):
            constraints.append(UniqueConstraint(
                *[column.name for column in constraint.columns],
                name=constraint.name,
            ))
        elif isinstance(constraint, ForeignKeyConstraint):
            constraints.append(ForeignKeyConstraint(
                [element.parent.name for element in constraint.elements],
                [element.target_fullname for element in constraint.elements],
                name=constraint.name,
                ondelete=constraint.ondelete,
                onupdate=constraint.onupdate,
            ))
        elif isinstance(constraint, CheckConstraint):
            constraints.append(CheckConstraint(str(constraint.sqltext), name=constraint.name))

    replacement = Table(temporary_name, metadata, *columns, *constraints)
    quoted_table = db.engine.dialect.identifier_preparer.quote(source.name)
    quoted_temp = db.engine.dialect.identifier_preparer.quote(temporary_name)
    column_names = [column.name for column in source.columns]
    quoted_columns = ", ".join(
        db.engine.dialect.identifier_preparer.quote(name)
        for name in column_names
    )

    connection = db.engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        replacement.create(connection)
        connection.exec_driver_sql(
            f"INSERT INTO {quoted_temp} ({quoted_columns}) "
            f"SELECT {quoted_columns} FROM {quoted_table}"
        )
        connection.exec_driver_sql(f"DROP TABLE {quoted_table}")
        connection.exec_driver_sql(
            f"ALTER TABLE {quoted_temp} RENAME TO {quoted_table}"
        )
        for index in source.indexes:
            index.create(connection, checkfirst=True)
        connection.exec_driver_sql("COMMIT")
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    except Exception:
        try:
            connection.exec_driver_sql("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        try:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        except Exception:
            pass
        connection.close()
        if metadata.tables.get(temporary_name) is replacement:
            metadata.remove(replacement)


def add_foreign_key_if_missing(table, constraint_name, columns, ref_table, ref_columns, ondelete=None):
    # SQLite cannot add foreign keys via ALTER TABLE; only enforce on engines that support it.
    if db.engine.dialect.name == "sqlite":
        return
    inspector = inspect(db.engine)
    fks = inspector.get_foreign_keys(table)
    names = {fk.get("name") for fk in fks}
    covered = {tuple(fk.get("constrained_columns") or []) for fk in fks}
    # Skip if this constraint exists or another FK already covers the same columns.
    if constraint_name in names or tuple(columns) in covered:
        return
    cols = ", ".join(columns)
    ref_cols = ", ".join(ref_columns)
    ddl = (
        f"ALTER TABLE {table} ADD CONSTRAINT {constraint_name} "
        f"FOREIGN KEY ({cols}) REFERENCES {ref_table} ({ref_cols})"
    )
    if ondelete:
        ddl += f" ON DELETE {ondelete}"
    # The referential constraint is a safety net, not required for the column
    # to be queryable. Never let it brick startup (e.g. MyISAM/engine or
    # orphaned-data quirks on legacy production DBs).
    try:
        db.session.execute(text(ddl))
        db.session.commit()
    except Exception:
        db.session.rollback()


def column_sql(dialect, name, type_sql):
    if dialect == "sqlite":
        return f"{name} {type_sql}"
    return f"{name} {type_sql}"


def widen_varchar_if_needed(table, column, length, nullable=True):
    inspector = inspect(db.engine)
    if not inspector.has_table(table):
        return
    existing = {row["name"]: row for row in inspector.get_columns(table)}
    row = existing.get(column)
    if not row:
        return
    current_length = getattr(row["type"], "length", None)
    if current_length and current_length >= length:
        return
    dialect = db.engine.dialect.name
    if dialect == "mysql":
        null_sql = "NULL" if nullable else "NOT NULL"
        db.session.execute(text(f"ALTER TABLE {table} MODIFY COLUMN {column} VARCHAR({length}) {null_sql}"))
        db.session.commit()


def widen_decimal_if_needed(table, column, precision, scale):
    """Widen numeric columns in-place without changing existing values.

    MySQL supports this metadata-only change for these decimal columns. SQLite
    keeps its existing affinity; new databases receive the model definition.
    """
    if db.engine.dialect.name != "mysql":
        return
    inspector = inspect(db.engine)
    if not inspector.has_table(table):
        return
    row = {item["name"]: item for item in inspector.get_columns(table)}.get(column)
    if not row:
        return
    current = row.get("type")
    current_precision = getattr(current, "precision", None)
    current_scale = getattr(current, "scale", None)
    if current_precision and current_scale is not None and current_precision >= precision and current_scale >= scale:
        return
    nullable_sql = "NULL" if row.get("nullable", True) else "NOT NULL"
    try:
        db.session.execute(text(f"ALTER TABLE {table} MODIFY COLUMN {column} DECIMAL({precision},{scale}) {nullable_sql}"))
        db.session.commit()
    except Exception:
        db.session.rollback()
