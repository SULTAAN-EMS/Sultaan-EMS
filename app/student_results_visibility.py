"""Central scope resolution for the public Student Results Portal."""

from flask import g, has_request_context
from sqlalchemy import Index, inspect, text
from sqlalchemy.orm import joinedload

from . import db
from .enrollment_service import enrollment_placement_for_student
from .models import StudentResultsVisibilityRule
from .student_results_portal import normalize_result_visibility_shift, result_portal_shift_enabled


def ensure_student_results_visibility_schema():
    """Create/upgrade the scoped-rule table for recovery deployments."""
    table_name = StudentResultsVisibilityRule.__tablename__
    if not inspect(db.engine).has_table(table_name):
        StudentResultsVisibilityRule.__table__.create(bind=db.engine, checkfirst=True)
    with db.engine.begin() as connection:
        columns = {
            column["name"]
            for column in inspect(connection).get_columns(table_name)
        }
        if "exam_id" not in columns:
            if connection.dialect.name == "postgresql":
                connection.execute(text(
                    "ALTER TABLE student_results_visibility_rules "
                    "ADD COLUMN exam_id INTEGER REFERENCES exams(id) ON DELETE CASCADE"
                ))
            else:
                connection.execute(text(
                    "ALTER TABLE student_results_visibility_rules ADD COLUMN exam_id INTEGER"
                ))
        index_name = "idx_student_results_visibility_exam_scope"
        existing_indexes = {
            index.get("name")
            for index in inspect(connection).get_indexes(table_name)
        }
        if index_name not in existing_indexes:
            Index(
                index_name,
                StudentResultsVisibilityRule.__table__.c.exam_id,
                StudentResultsVisibilityRule.__table__.c.academic_year_id,
                StudentResultsVisibilityRule.__table__.c.academic_year_level_id,
                StudentResultsVisibilityRule.__table__.c.academic_year_class_id,
                StudentResultsVisibilityRule.__table__.c.school_shift,
                StudentResultsVisibilityRule.__table__.c.is_active,
            ).create(bind=connection)


def _request_cache():
    if not has_request_context():
        return None
    cache = getattr(g, "_student_results_visibility_cache", None)
    if cache is None:
        cache = {}
        g._student_results_visibility_cache = cache
    return cache


def active_visibility_rules():
    """Load active rules once per request, ordered for deterministic matching."""
    cache = _request_cache()
    if cache is not None and "rules" in cache:
        return cache["rules"]
    rules = (
        StudentResultsVisibilityRule.query
        .options(
            joinedload(StudentResultsVisibilityRule.exam),
            joinedload(StudentResultsVisibilityRule.academic_year),
            joinedload(StudentResultsVisibilityRule.academic_year_level),
            joinedload(StudentResultsVisibilityRule.academic_year_class),
        )
        .filter(StudentResultsVisibilityRule.is_active.is_(True))
        .order_by(StudentResultsVisibilityRule.updated_at.desc(), StudentResultsVisibilityRule.id.desc())
        .all()
    )
    if cache is not None:
        cache["rules"] = rules
    return rules


def _rule_matches(rule, exam_id, year_id, level_id, class_id, shift):
    if rule.exam_id is not None and rule.exam_id != exam_id:
        return False
    if rule.academic_year_id is not None and rule.academic_year_id != year_id:
        return False
    if rule.academic_year_level_id is not None and rule.academic_year_level_id != level_id:
        return False
    if rule.academic_year_class_id is not None and rule.academic_year_class_id != class_id:
        return False
    if rule.school_shift and rule.school_shift != shift:
        return False
    return True


def _rule_matches_scope(rule, year_id, level_id, class_id, shift):
    """Match the year/class/shift part of a rule without its exam."""
    if rule.academic_year_id is not None and rule.academic_year_id != year_id:
        return False
    if rule.academic_year_level_id is not None and rule.academic_year_level_id != level_id:
        return False
    if rule.academic_year_class_id is not None and rule.academic_year_class_id != class_id:
        return False
    if rule.school_shift and rule.school_shift != shift:
        return False
    return True


def _rule_specificity(rule):
    """An exam-specific class rule wins over broader legacy rules."""
    return (
        16 if rule.exam_id is not None else 0,
        8 if rule.academic_year_class_id is not None else 0,
        4 if rule.academic_year_level_id is not None else 0,
        2 if rule.school_shift else 0,
        1 if rule.academic_year_id is not None else 0,
        rule.updated_at or rule.created_at,
        rule.id,
    )


def _base_visibility(settings, shift):
    return result_portal_shift_enabled(settings, normalize_result_visibility_shift(shift))


def resolve_student_results_visibility(student=None, exam=None, settings=None):
    """Return the authoritative visibility decision and its matching scope.

    Rules are overrides of the existing global/shift settings. An exact class
    rule has the highest priority, followed by level, shift, and global rules.
    """
    settings = settings or {}
    if student is None:
        return {
            "enabled": _base_visibility(settings, None),
            "source": "global",
            "rule": None,
            "exam_id": None,
            "shift": None,
            "academic_year_id": None,
            "academic_year_level_id": None,
            "academic_year_class_id": None,
        }

    year_id = getattr(exam, "academic_year_id", None) if exam else None
    exam_id = getattr(exam, "id", None) if exam else None
    if year_id is None:
        year_id = getattr(student, "academic_year_id", None)

    placement = enrollment_placement_for_student(student, year_id) if year_id else None
    level_id = placement.get("academic_year_level_id") if placement else None
    class_id = placement.get("academic_year_class_id") if placement else None
    shift = None
    enrollment = placement.get("enrollment") if placement else None
    if enrollment and enrollment.academic_year_class:
        shift = normalize_result_visibility_shift(enrollment.academic_year_class.school_shift)

    rules = active_visibility_rules()
    exam_rules = [
        rule for rule in rules
        if rule.exam_id is not None
        and _rule_matches_scope(rule, year_id, level_id, class_id, shift)
    ]
    matching_exam_rules = [rule for rule in exam_rules if rule.exam_id == exam_id]
    if matching_exam_rules:
        rule = max(matching_exam_rules, key=_rule_specificity)
        return {
            "enabled": bool(rule.is_open),
            "source": "rule",
            "rule": rule,
            "exam_id": exam_id,
            "shift": shift,
            "academic_year_id": year_id,
            "academic_year_level_id": level_id,
            "academic_year_class_id": class_id,
        }

    # Once exam-scoped rules are being used for this academic year, an exam or
    # class with no matching rule remains open. This prevents one closed exam
    # (or one closed class within an exam) from inheriting a legacy
    # global/shift closure and hiding every other published result.
    #
    # Do not require the student's placement to be resolved for this check.
    # Older records can legitimately have no enrollment row, while the rule
    # itself may intentionally target the whole exam/year.
    exam_scope_mode = any(
        rule.exam_id is not None
        and rule.academic_year_id == year_id
        for rule in rules
    )
    if exam_id is not None and exam_scope_mode:
        return {
            "enabled": True,
            "source": "exam-default-open",
            "rule": None,
            "exam_id": exam_id,
            "shift": shift,
            "academic_year_id": year_id,
            "academic_year_level_id": level_id,
            "academic_year_class_id": class_id,
        }

    legacy_rules = [
        rule for rule in rules
        if rule.exam_id is None
        and _rule_matches(rule, exam_id, year_id, level_id, class_id, shift)
    ]
    if legacy_rules:
        rule = max(legacy_rules, key=_rule_specificity)
        return {
            "enabled": bool(rule.is_open),
            "source": "legacy-rule",
            "rule": rule,
            "exam_id": exam_id,
            "shift": shift,
            "academic_year_id": year_id,
            "academic_year_level_id": level_id,
            "academic_year_class_id": class_id,
        }

    return {
        "enabled": _base_visibility(settings, shift),
        "source": "shift" if shift else "global",
        "rule": None,
        "exam_id": exam_id,
        "shift": shift,
        "academic_year_id": year_id,
        "academic_year_level_id": level_id,
        "academic_year_class_id": class_id,
    }


def has_open_visibility_override(settings):
    """Whether a closed global fallback still has an explicitly open scope."""
    if _base_visibility(settings, None):
        return True
    rules = active_visibility_rules()
    # The landing page must remain reachable when the new exam-scoped system
    # has rules, because the visitor still needs to choose another exam that
    # has no explicit closure.
    if any(rule.exam_id is not None for rule in rules):
        return True
    return any(bool(rule.is_open) for rule in rules)
