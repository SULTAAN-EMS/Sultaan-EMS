"""Year-aware enrollment services and the legacy compatibility boundary.

``StudentEnrollment`` is the authoritative academic placement history.  The
placement columns on ``Student`` are retained as a compatibility snapshot for
older records and integrations, but read paths must resolve a requested year
through :func:`resolve_student_academic_context` before using them.
"""

import json
from datetime import datetime
from pathlib import Path

from flask import g, has_request_context
from sqlalchemy import and_, exists, or_
from sqlalchemy.orm import joinedload

from . import db
from .models import (
    AcademicSection,
    AcademicYear,
    AcademicYearClass,
    AcademicYearLevel,
    AcademicClass,
    SchoolClass,
    Student,
    StudentEnrollment,
    StudentEnrollmentMovement,
)
from .teacher_scope import exclude_ssn_mapped_students


class EnrollmentValidationError(ValueError):
    """Raised when an enrollment scope does not match the year hierarchy."""


def _require(value, label):
    if value is None or value == "":
        raise EnrollmentValidationError(f"{label} is required")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise EnrollmentValidationError(f"{label} must be an integer") from exc


def validate_enrollment_scope(
    academic_year_id,
    academic_year_level_id,
    academic_year_class_id,
    academic_section_id=None,
):
    """Return validated hierarchy records or raise a precise validation error."""
    year_id = _require(academic_year_id, "Academic year")
    year_level_id = _require(academic_year_level_id, "Academic year level")
    year_class_id = _require(academic_year_class_id, "Academic year class")
    section_id = None if academic_section_id in (None, "") else _require(academic_section_id, "Academic section")

    year = db.session.get(AcademicYear, year_id)
    if not year:
        raise EnrollmentValidationError("Academic year does not exist")

    year_level = db.session.get(AcademicYearLevel, year_level_id)
    if not year_level or year_level.academic_year_id != year_id:
        raise EnrollmentValidationError("Academic year level does not belong to the selected academic year")

    year_class = db.session.get(AcademicYearClass, year_class_id)
    if not year_class or year_class.academic_year_level_id != year_level_id:
        raise EnrollmentValidationError("Academic year class does not belong to the selected academic year level")

    section = None
    if section_id is not None:
        section = db.session.get(AcademicSection, section_id)
        if not section:
            raise EnrollmentValidationError("Academic section does not exist")
        if year_class.legacy_class_id is None or section.academic_class_id != year_class.legacy_class_id:
            raise EnrollmentValidationError("Academic section does not belong to the selected academic year class")

    return {
        "academic_year": year,
        "academic_year_level": year_level,
        "academic_year_class": year_class,
        "academic_section": section,
    }


def get_enrollment_for_student_year(student_id, academic_year_id):
    """Return the single enrollment allowed for a student/year pair."""
    student_id = _require(student_id, "Student")
    academic_year_id = _require(academic_year_id, "Academic year")
    cache = None
    cache_key = None
    if has_request_context():
        cache = getattr(g, "_student_enrollment_cache", None)
        if cache is None:
            cache = {}
            g._student_enrollment_cache = cache
        cache_key = (student_id, academic_year_id)
        if cache_key in cache:
            return cache[cache_key]

    enrollment = (
        StudentEnrollment.query
        .options(
            joinedload(StudentEnrollment.academic_year),
            joinedload(StudentEnrollment.academic_year_level),
            joinedload(StudentEnrollment.academic_year_class),
            joinedload(StudentEnrollment.academic_section),
        )
        .filter_by(
            student_id=student_id,
            academic_year_id=academic_year_id,
        )
        .first()
    )
    if cache is not None:
        cache[cache_key] = enrollment
    return enrollment


def student_enrollment_scope_query(
    academic_year_id,
    academic_year_level_id=None,
    academic_year_class_id=None,
    academic_section_id=None,
    *,
    include_ssn_mapped=False,
):
    """Return an enrollment-first Student query for one year-aware scope.

    Legacy students are included only when they have no enrollment for the
    selected year. This keeps old records visible during the cutover without
    allowing a different year's placement to leak into the selected scope.
    """
    year_id = _require(academic_year_id, "Academic year")
    year = db.session.get(AcademicYear, year_id)
    if not year:
        raise EnrollmentValidationError("Academic year does not exist")

    year_level = None
    if academic_year_level_id not in (None, ""):
        year_level = db.session.get(AcademicYearLevel, _require(academic_year_level_id, "Academic year level"))
        if not year_level or year_level.academic_year_id != year_id:
            raise EnrollmentValidationError("Academic year level does not belong to the selected academic year")

    year_class = None
    if academic_year_class_id not in (None, ""):
        year_class = db.session.get(AcademicYearClass, _require(academic_year_class_id, "Academic year class"))
        if not year_class:
            raise EnrollmentValidationError("Academic year class does not exist")
        if year_level and year_class.academic_year_level_id != year_level.id:
            raise EnrollmentValidationError("Academic year class does not belong to the selected academic year level")
        year_level = year_level or year_class.academic_year_level
        if year_level.academic_year_id != year_id:
            raise EnrollmentValidationError("Academic year class does not belong to the selected academic year")

    section = None
    if academic_section_id not in (None, ""):
        section = db.session.get(AcademicSection, _require(academic_section_id, "Academic section"))
        if not section:
            raise EnrollmentValidationError("Academic section does not exist")
        if year_class and year_class.legacy_class_id != section.academic_class_id:
            raise EnrollmentValidationError("Academic section does not belong to the selected academic year class")

    enrollment_join = and_(
        StudentEnrollment.student_id == Student.id,
        StudentEnrollment.academic_year_id == year_id,
    )
    query = Student.query.outerjoin(StudentEnrollment, enrollment_join)

    enrollment_filters = [StudentEnrollment.id.isnot(None)]
    if year_level:
        enrollment_filters.append(StudentEnrollment.academic_year_level_id == year_level.id)
    if year_class:
        enrollment_filters.append(StudentEnrollment.academic_year_class_id == year_class.id)
    if section:
        enrollment_filters.append(StudentEnrollment.academic_section_id == section.id)
    enrolled_in_scope = and_(*enrollment_filters)

    legacy_filters = [Student.academic_year_id == year_id]
    if year_class:
        class_filters = []
        if year_class.legacy_class_id:
            class_filters.append(Student.academic_class_id == year_class.legacy_class_id)
            legacy_class = db.session.get(AcademicClass, year_class.legacy_class_id)
            school_class = (
                SchoolClass.query.filter_by(name=legacy_class.name).first()
                if legacy_class else None
            )
            if school_class:
                class_filters.append(and_(Student.academic_class_id.is_(None), Student.class_id == school_class.id))
        legacy_filters.append(or_(*class_filters) if class_filters else Student.id == -1)
    elif year_level:
        level_filters = []
        if year_level.legacy_level_id:
            level_filters.append(Student.academic_level_id == year_level.legacy_level_id)
        level_filters.append(and_(Student.academic_level_id.is_(None), Student.level == year_level.name))
        legacy_filters.append(or_(*level_filters))
    if section:
        legacy_filters.append(or_(
            Student.academic_section_id == section.id,
            and_(Student.academic_section_id.is_(None), Student.section == section.name),
        ))

    # The outer query already joins StudentEnrollment. Explicitly correlate
    # only Student so SQLAlchemy keeps StudentEnrollment in the EXISTS FROM
    # clause when the caller asks for count() or pagination.
    no_year_enrollment = ~exists().where(
        and_(
            StudentEnrollment.student_id == Student.id,
            StudentEnrollment.academic_year_id == year_id,
        )
    ).correlate(Student)
    if not include_ssn_mapped:
        query = exclude_ssn_mapped_students(query)
    return query.filter(or_(enrolled_in_scope, and_(no_year_enrollment, *legacy_filters)))


def student_enrollment_legacy_scope_query(
    academic_year_id,
    legacy_level_id=None,
    legacy_class_id=None,
    academic_section_id=None,
    *,
    include_ssn_mapped=False,
):
    """Resolve legacy selector IDs into the canonical year-aware scope."""
    year_id = _require(academic_year_id, "Academic year")
    year_level = None
    if legacy_level_id:
        year_level = AcademicYearLevel.query.filter_by(
            academic_year_id=year_id,
            legacy_level_id=_require(legacy_level_id, "Academic level"),
        ).first()
    year_class = None
    if legacy_class_id:
        class_query = (
            AcademicYearClass.query
            .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
            .filter(
                AcademicYearLevel.academic_year_id == year_id,
                AcademicYearClass.legacy_class_id == _require(legacy_class_id, "Academic class"),
            )
        )
        if year_level:
            class_query = class_query.filter(AcademicYearClass.academic_year_level_id == year_level.id)
        year_class = class_query.first()
        year_level = year_level or (year_class.academic_year_level if year_class else None)
    if legacy_level_id and not year_level:
        raise EnrollmentValidationError("Academic level is not configured for this academic year")
    if legacy_class_id and not year_class:
        raise EnrollmentValidationError("Academic class is not configured for this academic year")
    return student_enrollment_scope_query(
        year_id,
        academic_year_level_id=year_level.id if year_level else None,
        academic_year_class_id=year_class.id if year_class else None,
        academic_section_id=academic_section_id,
        include_ssn_mapped=include_ssn_mapped,
    )


def _unresolved_student_context(
    academic_year_id,
    *,
    origin,
    enrollment=None,
    legacy_level_id=None,
    legacy_class_id=None,
    legacy_section_id=None,
):
    """Build a safe context that cannot be mistaken for a valid placement."""
    context = {
        "source": "unresolved",
        "origin": origin,
        "context_status": "unresolved",
        "academic_year_id": academic_year_id,
        "enrollment": enrollment,
        "academic_year_level_id": None,
        "academic_year_class_id": None,
        "academic_level_id": None,
        "academic_class_id": None,
        "academic_section_id": None,
        "class_name": None,
        "level_name": None,
        "section_name": None,
    }
    if origin == "legacy":
        context.update(
            legacy_academic_level_id=legacy_level_id,
            legacy_academic_class_id=legacy_class_id,
            legacy_academic_section_id=legacy_section_id,
        )
    return context


def resolve_student_academic_context(student, academic_year_id):
    """Resolve a placement once per student/year during one request."""
    if not student or academic_year_id in (None, ""):
        return None

    year_id = _require(academic_year_id, "Academic year")
    cache = None
    cache_key = None
    if has_request_context():
        cache = getattr(g, "_student_academic_context_cache", None)
        if cache is None:
            cache = {}
            g._student_academic_context_cache = cache
        cache_key = (int(student.id), year_id)
        if cache_key in cache:
            cached = cache[cache_key]
            return dict(cached) if cached else cached

    context = _resolve_student_academic_context_uncached(student, year_id)
    if cache is not None:
        cache[cache_key] = context
    return dict(context) if context else context


def _resolve_student_academic_context_uncached(student, academic_year_id):
    """Resolve one student's placement for exactly one academic year.

    An enrollment is authoritative whenever it exists.  The legacy Student
    placement is a compatibility source only when its own academic year is
    the requested year.  In particular, a newer value on ``Student`` can
    never be used to describe an older result, report, or attendance record.
    This function is read-only: it never creates or commits an enrollment.
    """
    if not student or academic_year_id in (None, ""):
        return None

    year_id = _require(academic_year_id, "Academic year")
    enrollment = get_enrollment_for_student_year(student.id, year_id)
    if enrollment:
        # Foreign keys alone do not guarantee that the three hierarchy rows
        # belong to the same academic year.  Refuse an inconsistent row rather
        # than exposing a plausible-looking but cross-year placement.
        try:
            scope = validate_enrollment_scope(
                enrollment.academic_year_id,
                enrollment.academic_year_level_id,
                enrollment.academic_year_class_id,
                enrollment.academic_section_id,
            )
        except EnrollmentValidationError:
            return _unresolved_student_context(
                year_id,
                origin="enrollment",
                enrollment=enrollment,
            )

        year_level = scope["academic_year_level"]
        year_class = scope["academic_year_class"]
        section = scope["academic_section"]
        return {
            "source": "enrollment",
            "context_status": "enrollment",
            "academic_year_id": year_id,
            "enrollment": enrollment,
            "academic_year_level_id": enrollment.academic_year_level_id,
            "academic_year_class_id": enrollment.academic_year_class_id,
            "academic_level_id": year_level.legacy_level_id if year_level else None,
            "academic_class_id": year_class.legacy_class_id if year_class else None,
            "academic_section_id": enrollment.academic_section_id,
            "class_name": year_class.name if year_class else None,
            "level_name": year_level.name if year_level else None,
            "section_name": section.name if section else None,
        }

    # Legacy compatibility is deliberately strict.  A legacy-only student is
    # visible for the year stored on Student, but not for an unrelated year.
    if student.academic_year_id != year_id:
        return None

    legacy_level_id = student.academic_level_id
    legacy_class_id = student.academic_class_id
    if not legacy_level_id and student.academic_class:
        legacy_level_id = student.academic_class.academic_level_id
    if not legacy_class_id and student.academic_class:
        legacy_class_id = student.academic_class.id

    year_level_candidates = []
    if legacy_level_id:
        year_level_candidates = AcademicYearLevel.query.filter_by(
            academic_year_id=year_id,
            legacy_level_id=legacy_level_id,
        ).all()
    if not year_level_candidates and student.level:
        year_level_candidates = AcademicYearLevel.query.filter_by(
            academic_year_id=year_id,
            name=student.level,
        ).all()

    if len(year_level_candidates) != 1:
        return _unresolved_student_context(
            year_id,
            origin="legacy",
            legacy_level_id=legacy_level_id,
            legacy_class_id=legacy_class_id,
            legacy_section_id=student.academic_section_id,
        )
    year_level = year_level_candidates[0]

    year_class = None
    year_class_candidates = []
    if legacy_class_id:
        # The class must belong to the already-resolved level.  Never repair a
        # mismatch by selecting the first class with the same legacy id from a
        # different year-level branch.
        year_class_candidates = AcademicYearClass.query.filter_by(
            academic_year_level_id=year_level.id,
            legacy_class_id=legacy_class_id,
        ).all()
        if len(year_class_candidates) != 1:
            return _unresolved_student_context(
                year_id,
                origin="legacy",
                legacy_level_id=legacy_level_id,
                legacy_class_id=legacy_class_id,
                legacy_section_id=student.academic_section_id,
            )
        year_class = year_class_candidates[0]

    section = None
    if student.academic_section_id:
        section = db.session.get(AcademicSection, student.academic_section_id)
        if not year_class or not section or year_class.legacy_class_id != section.academic_class_id:
            return _unresolved_student_context(
                year_id,
                origin="legacy",
                legacy_level_id=legacy_level_id,
                legacy_class_id=legacy_class_id,
                legacy_section_id=student.academic_section_id,
            )

    class_name = (
        year_class.name if year_class else
        (student.academic_class.name if student.academic_class else
         (student.school_class.name if student.school_class else None))
    )
    return {
        "source": "legacy",
        "context_status": "legacy_compatible",
        "academic_year_id": year_id,
        "enrollment": None,
        "academic_year_level_id": year_level.id,
        "academic_year_class_id": year_class.id if year_class else None,
        "academic_level_id": legacy_level_id,
        "academic_class_id": legacy_class_id,
        "academic_section_id": student.academic_section_id,
        "legacy_academic_level_id": legacy_level_id,
        "legacy_academic_class_id": legacy_class_id,
        "legacy_academic_section_id": student.academic_section_id,
        "class_name": class_name,
        "level_name": year_level.name,
        "section_name": section.name if section else student.section,
    }


def enrollment_placement_for_student(student, academic_year_id):
    """Return the selected-year placement through the centralized resolver."""
    return resolve_student_academic_context(student, academic_year_id)


def resolve_student_placements(student_year_pairs):
    """Resolve placements for many students with a bounded number of queries."""
    pairs = {}
    for student, raw_year_id in student_year_pairs:
        try:
            year_id = int(raw_year_id)
        except (TypeError, ValueError):
            continue
        if student and year_id > 0:
            pairs[(student.id, year_id)] = student
    if not pairs:
        return {}

    student_ids = {student_id for student_id, _ in pairs}
    year_ids = {year_id for _, year_id in pairs}
    students = {
        student.id: student
        for student in Student.query.options(
            joinedload(Student.academic_class),
            joinedload(Student.school_class),
            joinedload(Student.academic_section),
        ).filter(Student.id.in_(student_ids)).all()
    }
    enrollments = StudentEnrollment.query.options(
        joinedload(StudentEnrollment.academic_year_level),
        joinedload(StudentEnrollment.academic_year_class),
        joinedload(StudentEnrollment.academic_section),
    ).filter(
        StudentEnrollment.student_id.in_(student_ids),
        StudentEnrollment.academic_year_id.in_(year_ids),
    ).all()
    enrollments_by_scope = {
        (enrollment.student_id, enrollment.academic_year_id): enrollment
        for enrollment in enrollments
    }
    year_levels = AcademicYearLevel.query.filter(
        AcademicYearLevel.academic_year_id.in_(year_ids)
    ).all()
    levels_by_id = {level.id: level for level in year_levels}
    levels_by_legacy = {}
    levels_by_name = {}
    for level in year_levels:
        if level.legacy_level_id:
            levels_by_legacy.setdefault((level.academic_year_id, level.legacy_level_id), []).append(level)
        levels_by_name.setdefault((level.academic_year_id, level.name), []).append(level)

    year_classes = (
        AcademicYearClass.query
        .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
        .filter(AcademicYearLevel.academic_year_id.in_(year_ids))
        .all()
    )
    classes_by_id = {year_class.id: year_class for year_class in year_classes}
    classes_by_level_legacy = {}
    for year_class in year_classes:
        if year_class.legacy_class_id:
            classes_by_level_legacy.setdefault(
                (year_class.academic_year_level_id, year_class.legacy_class_id), []
            ).append(year_class)

    placements = {}
    for (student_id, year_id) in pairs:
        student = students.get(student_id)
        if not student:
            placements[(student_id, year_id)] = {}
            continue

        enrollment = enrollments_by_scope.get((student_id, year_id))
        if enrollment:
            level = levels_by_id.get(enrollment.academic_year_level_id)
            year_class = classes_by_id.get(enrollment.academic_year_class_id)
            section = enrollment.academic_section if enrollment.academic_section_id else None
            valid = bool(
                level
                and level.academic_year_id == year_id
                and year_class
                and year_class.academic_year_level_id == level.id
                and (
                    not enrollment.academic_section_id
                    or (
                        section
                        and year_class.legacy_class_id
                        and section.academic_class_id == year_class.legacy_class_id
                    )
                )
            )
            if not valid:
                placements[(student_id, year_id)] = _unresolved_student_context(
                    year_id, origin="enrollment", enrollment=enrollment
                )
            else:
                placements[(student_id, year_id)] = {
                    "source": "enrollment",
                    "context_status": "enrollment",
                    "academic_year_id": year_id,
                    "enrollment": enrollment,
                    "academic_year_level_id": enrollment.academic_year_level_id,
                    "academic_year_class_id": enrollment.academic_year_class_id,
                    "academic_level_id": level.legacy_level_id,
                    "academic_class_id": year_class.legacy_class_id,
                    "academic_section_id": enrollment.academic_section_id,
                    "class_name": year_class.name,
                    "level_name": level.name,
                    "section_name": section.name if section else None,
                }
            continue

        if student.academic_year_id != year_id:
            placements[(student_id, year_id)] = {}
            continue

        legacy_level_id = student.academic_level_id or (
            student.academic_class.academic_level_id if student.academic_class else None
        )
        legacy_class_id = student.academic_class_id or (
            student.academic_class.id if student.academic_class else None
        )
        level_candidates = levels_by_legacy.get((year_id, legacy_level_id), []) if legacy_level_id else []
        if not level_candidates and student.level:
            level_candidates = levels_by_name.get((year_id, student.level), [])
        if len(level_candidates) != 1:
            placements[(student_id, year_id)] = _unresolved_student_context(
                year_id,
                origin="legacy",
                legacy_level_id=legacy_level_id,
                legacy_class_id=legacy_class_id,
                legacy_section_id=student.academic_section_id,
            )
            continue

        level = level_candidates[0]
        class_candidates = (
            classes_by_level_legacy.get((level.id, legacy_class_id), [])
            if legacy_class_id else []
        )
        if legacy_class_id and len(class_candidates) != 1:
            placements[(student_id, year_id)] = _unresolved_student_context(
                year_id,
                origin="legacy",
                legacy_level_id=legacy_level_id,
                legacy_class_id=legacy_class_id,
                legacy_section_id=student.academic_section_id,
            )
            continue

        year_class = class_candidates[0] if class_candidates else None
        section = student.academic_section if student.academic_section_id else None
        if student.academic_section_id and (
            not year_class or not section or year_class.legacy_class_id != section.academic_class_id
        ):
            placements[(student_id, year_id)] = _unresolved_student_context(
                year_id,
                origin="legacy",
                legacy_level_id=legacy_level_id,
                legacy_class_id=legacy_class_id,
                legacy_section_id=student.academic_section_id,
            )
            continue

        placements[(student_id, year_id)] = {
            "source": "legacy",
            "context_status": "legacy_compatible",
            "academic_year_id": year_id,
            "enrollment": None,
            "academic_year_level_id": level.id,
            "academic_year_class_id": year_class.id if year_class else None,
            "academic_level_id": legacy_level_id,
            "academic_class_id": legacy_class_id,
            "academic_section_id": student.academic_section_id,
            "legacy_academic_level_id": legacy_level_id,
            "legacy_academic_class_id": legacy_class_id,
            "legacy_academic_section_id": student.academic_section_id,
            "class_name": (
                year_class.name if year_class else
                student.academic_class.name if student.academic_class else
                student.school_class.name if student.school_class else None
            ),
            "level_name": level.name,
            "section_name": section.name if section else student.section,
        }
    return placements


def create_enrollment(
    student_id,
    academic_year_id,
    academic_year_level_id,
    academic_year_class_id,
    academic_section_id=None,
    *,
    status="active",
    academic_outcome="pending",
    enrollment_source="manual",
    previous_enrollment_id=None,
    enrolled_at=None,
    exited_at=None,
    notes=None,
):
    """Create a validated enrollment without changing the Student record."""
    student_id = _require(student_id, "Student")
    student = db.session.get(Student, student_id)
    if not student:
        raise EnrollmentValidationError("Student does not exist")

    validate_enrollment_scope(
        academic_year_id,
        academic_year_level_id,
        academic_year_class_id,
        academic_section_id,
    )

    if status not in StudentEnrollment.STATUS_VALUES:
        raise EnrollmentValidationError("Invalid enrollment status")
    if academic_outcome not in StudentEnrollment.OUTCOME_VALUES:
        raise EnrollmentValidationError("Invalid academic outcome")
    if enrollment_source not in StudentEnrollment.SOURCE_VALUES:
        raise EnrollmentValidationError("Invalid enrollment source")

    if get_enrollment_for_student_year(student_id, academic_year_id):
        raise EnrollmentValidationError("Student already has an enrollment for this academic year")

    previous = None
    if previous_enrollment_id is not None:
        previous = db.session.get(StudentEnrollment, _require(previous_enrollment_id, "Previous enrollment"))
        if not previous:
            raise EnrollmentValidationError("Previous enrollment does not exist")
        if previous.student_id != student_id:
            raise EnrollmentValidationError("Previous enrollment belongs to another student")
        if previous.academic_year_id == int(academic_year_id):
            raise EnrollmentValidationError("Previous enrollment must belong to another academic year")

    enrollment = StudentEnrollment(
        student_id=student_id,
        academic_year_id=int(academic_year_id),
        academic_year_level_id=int(academic_year_level_id),
        academic_year_class_id=int(academic_year_class_id),
        academic_section_id=None if academic_section_id in (None, "") else int(academic_section_id),
        status=status,
        academic_outcome=academic_outcome,
        enrollment_source=enrollment_source,
        previous_enrollment_id=previous.id if previous else None,
        enrolled_at=enrolled_at or datetime.utcnow(),
        exited_at=exited_at,
        notes=notes,
    )
    db.session.add(enrollment)
    db.session.flush()
    return enrollment


TRANSITION_ACTIONS = {
    "local_transfer": {
        "destination_source": "transfer",
        "movement_type": "local_transfer",
        "requires_different_year": False,
    },
    "transfer": {
        "destination_source": "transfer",
        "movement_type": "cross_year_transfer",
        "requires_different_year": True,
        "source_status": "transferred",
        "source_outcome": "pending",
    },
    "promotion": {
        "source_status": "completed",
        "source_outcome": "promoted",
        "destination_source": "promotion",
        "movement_type": "promotion",
        "requires_different_year": True,
    },
    "repeat": {
        "source_status": "completed",
        "source_outcome": "repeated",
        "destination_source": "repeat",
        "movement_type": "repeat",
        "requires_different_year": True,
    },
}


def _transition_action(action):
    action = str(action or "").strip().lower()
    if action not in TRANSITION_ACTIONS:
        raise EnrollmentValidationError("Choose transfer, promotion, or repeat")
    return action, TRANSITION_ACTIONS[action]


def _close_source_enrollment(source, action):
    """Close a source placement without changing its academic history."""
    _, settings = _transition_action(action)
    source.status = settings["source_status"]
    # Administrative transfer is not an academic decision. Preserve any
    # already-recorded PASS/FAIL or other outcome on the historical source;
    # only Promotion/Repeat/Graduation are allowed to write a new outcome.
    if action != "transfer":
        source.academic_outcome = settings["source_outcome"]
    source.exited_at = datetime.utcnow()


def _record_movement(
    *,
    student_id,
    enrollment_id,
    movement_type,
    source,
    destination_scope,
    performed_by=None,
    reason=None,
    notes=None,
):
    """Write one complete from/to placement record before any mutation."""
    destination_year = destination_scope["academic_year"]
    destination_level = destination_scope["academic_year_level"]
    destination_class = destination_scope["academic_year_class"]
    destination_section = destination_scope.get("academic_section")
    movement = StudentEnrollmentMovement(
        student_id=student_id,
        enrollment_id=enrollment_id,
        movement_type=movement_type,
        from_academic_year_id=source.academic_year_id,
        from_academic_year_level_id=source.academic_year_level_id,
        from_academic_year_class_id=source.academic_year_class_id,
        from_academic_section_id=source.academic_section_id,
        to_academic_year_id=destination_year.id,
        to_academic_year_level_id=destination_level.id,
        to_academic_year_class_id=destination_class.id,
        to_academic_section_id=destination_section.id if destination_section else None,
        performed_by=performed_by,
        reason=reason,
        notes=notes,
    )
    db.session.add(movement)
    return movement


def transition_student_enrollment(
    student_id,
    source_enrollment_id,
    destination_academic_year_id,
    destination_academic_year_level_id,
    destination_academic_year_class_id,
    destination_academic_section_id=None,
    *,
    action="transfer",
    notes=None,
    performed_by=None,
    promotion_workflow=False,
):
    """Apply one validated local or cross-year enrollment movement.

    The caller owns the outer transaction/commit. A savepoint protects the
    multi-write operation so a failed flush cannot leave a half-transition.
    """
    action, settings = _transition_action(action)
    student_id = _require(student_id, "Student")
    source_id = _require(source_enrollment_id, "Source enrollment")
    student = db.session.get(Student, student_id)
    source = db.session.get(StudentEnrollment, source_id)
    if not student:
        raise EnrollmentValidationError("Student does not exist")
    if not source or source.student_id != student.id:
        raise EnrollmentValidationError("Source enrollment does not belong to this student")
    if source.status not in ("active", "completed"):
        raise EnrollmentValidationError("Source enrollment is not eligible for an academic transition")

    if action in {"promotion", "repeat"} and not promotion_workflow:
        # Manual Student Management actions cannot bypass an active, exact
        # Year + Level Promotion Rule. Transfer remains independent.
        from .promotion_service import promotion_rules_active_for_enrollment
        if promotion_rules_active_for_enrollment(source):
            raise EnrollmentValidationError(
                "Promotion Rules are active for this Academic Year and Level. "
                "Evaluate and apply the Promotion Rules workflow before Promote or Repeat."
            )

    if action == "repeat" and source.academic_outcome != "failed":
        raise EnrollmentValidationError("Repeat is available only for a failed academic-year outcome")

    destination_scope = validate_enrollment_scope(
        destination_academic_year_id,
        destination_academic_year_level_id,
        destination_academic_year_class_id,
        destination_academic_section_id,
    )
    destination_year_id = destination_scope["academic_year"].id
    same_year = source.academic_year_id == destination_year_id
    if settings["requires_different_year"] and same_year:
        raise EnrollmentValidationError("This action requires a different academic year")
    if not settings["requires_different_year"] and not same_year:
        raise EnrollmentValidationError("Local Transfer must stay within the source academic year")

    existing_destination = get_enrollment_for_student_year(student.id, destination_year_id)
    if same_year:
        if existing_destination is not source:
            raise EnrollmentValidationError("Student already has another enrollment for this academic year")
        if (
            source.academic_year_level_id == destination_scope["academic_year_level"].id
            and source.academic_year_class_id == destination_scope["academic_year_class"].id
            and source.academic_section_id == (destination_scope["academic_section"].id if destination_scope["academic_section"] else None)
        ):
            raise EnrollmentValidationError("Destination placement is the same as the current placement")
    elif existing_destination:
        raise EnrollmentValidationError("Student already has an enrollment for the destination academic year")

    with db.session.begin_nested():
        if same_year:
            _record_movement(
                student_id=student.id,
                enrollment_id=source.id,
                movement_type=settings["movement_type"],
                source=source,
                destination_scope=destination_scope,
                performed_by=performed_by,
                reason="Local academic-year transfer",
                notes=notes,
            )
            source.academic_year_level_id = destination_scope["academic_year_level"].id
            source.academic_year_class_id = destination_scope["academic_year_class"].id
            source.academic_section_id = destination_scope["academic_section"].id if destination_scope["academic_section"] else None
            destination = source
        else:
            destination = create_enrollment(
                student.id,
                destination_year_id,
                destination_scope["academic_year_level"].id,
                destination_scope["academic_year_class"].id,
                destination_scope["academic_section"].id if destination_scope["academic_section"] else None,
                status="active",
                academic_outcome="pending",
                enrollment_source=settings["destination_source"],
                previous_enrollment_id=source.id,
                notes=notes,
            )
            _record_movement(
                student_id=student.id,
                enrollment_id=destination.id,
                movement_type=settings["movement_type"],
                source=source,
                destination_scope=destination_scope,
                performed_by=performed_by,
                reason=f"{action.replace('_', ' ').title()} to a different academic year",
                notes=notes,
            )
            _close_source_enrollment(source, action)
        student.academic_year_id = destination_year_id
        apply_legacy_placement(student, destination_scope)
        db.session.flush()
    return source, destination


def plan_bulk_transition(
    source_academic_year_id,
    source_academic_year_level_id,
    source_academic_year_class_id,
    destination_academic_year_id,
    destination_academic_year_level_id,
    destination_academic_year_class_id,
    *,
    source_academic_section_id=None,
    destination_academic_section_id=None,
    action=None,
    excluded_student_ids=None,
):
    """Build a read-only bulk transition plan before any writes."""
    action_was_explicit = action is not None
    action = action or "transfer"
    action, settings = _transition_action(action)
    validate_enrollment_scope(
        source_academic_year_id,
        source_academic_year_level_id,
        source_academic_year_class_id,
        source_academic_section_id,
    )
    destination_scope = validate_enrollment_scope(
        destination_academic_year_id,
        destination_academic_year_level_id,
        destination_academic_year_class_id,
        destination_academic_section_id,
    )
    source_year_id = _require(source_academic_year_id, "Source academic year")
    destination_year_id = destination_scope["academic_year"].id
    same_year = source_year_id == destination_year_id
    if settings["requires_different_year"] and same_year:
        raise EnrollmentValidationError("This action requires a different academic year")
    if not settings["requires_different_year"] and not same_year:
        raise EnrollmentValidationError("Local Transfer must stay within the source academic year")

    excluded_ids = set()
    for excluded_id in excluded_student_ids or ():
        excluded_ids.add(_require(excluded_id, "Excluded student"))

    query = StudentEnrollment.query.filter_by(
        academic_year_id=source_year_id,
        academic_year_level_id=_require(source_academic_year_level_id, "Source academic year level"),
        academic_year_class_id=_require(source_academic_year_class_id, "Source academic year class"),
    )
    if source_academic_section_id not in (None, ""):
        query = query.filter_by(academic_section_id=_require(source_academic_section_id, "Source academic section"))
    source_enrollments = query.order_by(StudentEnrollment.id).all()

    # Resolve the complete year-aware source roster without creating a
    # backfill enrollment. Legacy-only students remain visible as INVALID so
    # the administrator can fix the mapping explicitly rather than Preview
    # mutating data behind the scenes.
    source_students = student_enrollment_scope_query(
        source_year_id,
        academic_year_level_id=source_academic_year_level_id,
        academic_year_class_id=source_academic_year_class_id,
        academic_section_id=source_academic_section_id,
    ).order_by(Student.id).all()
    source_by_student = {source.student_id: source for source in source_enrollments}
    source_student_ids = {student.id for student in source_students}
    invalid_exclusions = excluded_ids - source_student_ids
    if invalid_exclusions:
        raise EnrollmentValidationError(
            "Excluded student is not part of the selected source class"
        )

    plan = []
    destination_details = {
        "academic_year": destination_scope["academic_year"],
        "academic_year_level": destination_scope["academic_year_level"],
        "academic_year_class": destination_scope["academic_year_class"],
        "academic_section": destination_scope.get("academic_section"),
    }
    for student in source_students:
        source = source_by_student.get(student.id)
        if not source:
            plan.append({
                "student": student,
                "source": None,
                "eligible": False,
                "classification": "INVALID",
                "reason": "No StudentEnrollment exists for the selected academic year",
                "existing_destination": None,
                "destination": destination_details,
                "excluded": False,
            })
            continue

        if student.id in excluded_ids:
            plan.append({
                "student": student,
                "source": source,
                "eligible": False,
                "classification": "EXCLUDED",
                "reason": "Excluded by administrator",
                "existing_destination": None,
                "destination": destination_details,
                "excluded": True,
            })
            continue

        existing = get_enrollment_for_student_year(source.student_id, destination_year_id)
        target_section_id = destination_scope["academic_section"].id if destination_scope["academic_section"] else None
        same_placement = (
            same_year
            and existing is source
            and source.academic_year_level_id == destination_scope["academic_year_level"].id
            and source.academic_year_class_id == destination_scope["academic_year_class"].id
            and source.academic_section_id == target_section_id
        )
        if action == "repeat" and source.academic_outcome != "failed":
            plan.append({
                "student": student,
                "source": source,
                "eligible": False,
                "classification": "INVALID",
                "reason": "repeat_requires_failed",
                "existing_destination": existing,
                "destination": destination_details,
                "excluded": False,
            })
        elif source.status not in ("active", "completed"):
            plan.append({
                "student": student,
                "source": source,
                "eligible": False,
                "classification": "INVALID",
                "reason": "source_enrollment_inactive",
                "existing_destination": existing,
                "destination": destination_details,
                "excluded": False,
            })
        elif same_placement:
            plan.append({
                "student": student,
                "source": source,
                "eligible": False,
                "classification": "SKIPPED",
                "reason": "same_placement",
                "existing_destination": existing,
                "destination": destination_details,
                "excluded": False,
            })
        elif existing and not same_year:
            plan.append({
                "student": student,
                "source": source,
                "eligible": False,
                "classification": "SKIPPED",
                "reason": "already_enrolled",
                "existing_destination": existing,
                "destination": destination_details,
                "excluded": False,
            })
        elif same_year and existing is not source:
            plan.append({
                "student": student,
                "source": source,
                "eligible": False,
                "classification": "SKIPPED",
                "reason": "already_enrolled",
                "existing_destination": existing,
                "destination": destination_details,
                "excluded": False,
            })
        else:
            plan.append({
                "student": student,
                "source": source,
                "eligible": True,
                "classification": "ELIGIBLE",
                "reason": None,
                "existing_destination": None,
                "destination": destination_details,
                "excluded": False,
            })
    return {
        "action": action,
        "action_explicit": action_was_explicit,
        "same_year": same_year,
        "source_enrollments": source_enrollments,
        "destination_scope": destination_scope,
        "items": plan,
        "excluded_student_ids": sorted(excluded_ids),
    }


def execute_bulk_transition(plan, *, action=None, notes=None, performed_by=None):
    """Execute a previously validated bulk plan atomically at the session level."""
    action, settings = _transition_action(action or plan.get("action"))
    if plan.get("action_explicit") and action != plan.get("action"):
        raise EnrollmentValidationError("The transition preview no longer matches the selected action")
    created = []
    expected_count = sum(item.get("classification") == "ELIGIBLE" for item in plan["items"])
    with db.session.begin_nested():
        for item in plan["items"]:
            if not item["eligible"] or item.get("classification") != "ELIGIBLE":
                continue
            source = item["source"]
            student = item["student"]
            scope = plan["destination_scope"]
            same_year = plan["same_year"]
            if same_year:
                _record_movement(
                    student_id=student.id,
                    enrollment_id=source.id,
                    movement_type=settings["movement_type"],
                    source=source,
                    destination_scope=scope,
                    performed_by=performed_by,
                    reason="Local academic-year transfer",
                    notes=notes,
                )
                source.academic_year_level_id = scope["academic_year_level"].id
                source.academic_year_class_id = scope["academic_year_class"].id
                source.academic_section_id = scope["academic_section"].id if scope["academic_section"] else None
                destination = source
            else:
                destination = create_enrollment(
                    student.id,
                    scope["academic_year"].id,
                    scope["academic_year_level"].id,
                    scope["academic_year_class"].id,
                    scope["academic_section"].id if scope["academic_section"] else None,
                    status="active",
                    academic_outcome="pending",
                    enrollment_source=settings["destination_source"],
                    previous_enrollment_id=source.id,
                    notes=notes,
                )
                _record_movement(
                    student_id=student.id,
                    enrollment_id=destination.id,
                    movement_type=settings["movement_type"],
                    source=source,
                    destination_scope=scope,
                    performed_by=performed_by,
                    reason=f"{action.replace('_', ' ').title()} to a different academic year",
                    notes=notes,
                )
                _close_source_enrollment(source, action)
            student.academic_year_id = scope["academic_year"].id
            apply_legacy_placement(student, scope)
            created.append(destination)
        db.session.flush()
        if len(created) != expected_count:
            raise EnrollmentValidationError("Bulk transition count validation failed; no changes were applied")
    return created


def apply_legacy_placement(student, scope):
    """Mirror a new enrollment into legacy fields for compatibility reads."""
    year_level = scope["academic_year_level"]
    year_class = scope["academic_year_class"]
    section = scope.get("academic_section")
    student.academic_level_id = year_level.legacy_level_id
    student.academic_class_id = year_class.legacy_class_id
    student.academic_section_id = section.id if section else None
    student.level = year_level.name
    student.section = section.name if section else None
    if year_class.legacy_class_id:
        legacy_class = db.session.get(AcademicClass, year_class.legacy_class_id)
        if legacy_class:
            school_class = SchoolClass.query.filter_by(name=legacy_class.name).first()
            if not school_class:
                school_class = SchoolClass(name=legacy_class.name)
                db.session.add(school_class)
                db.session.flush()
            student.class_id = school_class.id


def _candidate_year_level(student):
    if not student.academic_year_id:
        return [], "MISSING_YEAR"
    if not student.academic_level_id:
        return [], "MISSING_LEVEL_MAPPING"
    candidates = AcademicYearLevel.query.filter_by(
        academic_year_id=student.academic_year_id,
        legacy_level_id=student.academic_level_id,
    ).all()
    if len(candidates) == 0:
        return [], "MISSING_LEVEL_MAPPING"
    if len(candidates) > 1:
        return candidates, "AMBIGUOUS"
    return candidates, None


def _candidate_year_class(student, year_level):
    if not student.academic_class_id:
        return [], "MISSING_CLASS_MAPPING"
    candidates = AcademicYearClass.query.filter_by(
        academic_year_level_id=year_level.id,
        legacy_class_id=student.academic_class_id,
    ).all()
    if len(candidates) == 0:
        return [], "MISSING_CLASS_MAPPING"
    if len(candidates) > 1:
        return candidates, "AMBIGUOUS"
    return candidates, None


def _student_mapping(student):
    """Classify one legacy Student without writing anything."""
    base = {
        "student_id": student.id,
        "student_code": student.student_code,
        "student_name": student.full_name,
        "academic_year_id": student.academic_year_id,
        "legacy_level_id": student.academic_level_id,
        "legacy_class_id": student.academic_class_id,
        "legacy_section_id": student.academic_section_id,
        "candidate_year_level_id": None,
        "candidate_year_class_id": None,
        "classification": None,
        "reason": None,
        "recommended_action": None,
    }
    if not student.academic_year_id:
        base.update(classification="MISSING_YEAR", reason="Student has no academic year", recommended_action="Assign an academic year before backfill")
        return base

    level_candidates, level_error = _candidate_year_level(student)
    if level_error:
        base.update(
            classification=level_error,
            reason="No unique year-aware level mapping exists" if level_error == "AMBIGUOUS" else "Legacy level cannot be mapped to this academic year",
            recommended_action="Review the year-aware level mapping manually",
        )
        if level_candidates:
            base["candidate_year_level_id"] = [item.id for item in level_candidates]
        return base
    year_level = level_candidates[0]
    base["candidate_year_level_id"] = year_level.id

    class_candidates, class_error = _candidate_year_class(student, year_level)
    if class_error:
        base.update(
            classification=class_error,
            reason="No unique year-aware class mapping exists" if class_error == "AMBIGUOUS" else "Legacy class cannot be mapped to this year-aware level",
            recommended_action="Review the year-aware class mapping manually",
        )
        if class_candidates:
            base["candidate_year_class_id"] = [item.id for item in class_candidates]
        return base
    year_class = class_candidates[0]
    base["candidate_year_class_id"] = year_class.id

    if student.academic_section_id:
        section = db.session.get(AcademicSection, student.academic_section_id)
        if not section or year_class.legacy_class_id != section.academic_class_id:
            base.update(
                classification="SECTION_MAPPING_PROBLEM",
                reason="Legacy section does not belong to the mapped legacy class",
                recommended_action="Review the section mapping manually",
            )
            return base

    base.update(
        classification="READY_TO_BACKFILL",
        reason="Unique year, level, class, and optional section mapping found",
        recommended_action="Safe for controlled backfill",
    )
    return base


def audit_student_enrollment_consistency():
    """Return a read-only consistency report for the compatibility boundary.

    The audit deliberately performs no backfill, repair, commit, or delete.
    It compares the current ``Student`` compatibility snapshot with the
    enrollment for that student's snapshot year, while also checking that an
    enrollment's year-level, class, and optional section belong to one valid
    hierarchy.  The returned IDs make the report actionable without exposing
    student names or any credentials.
    """
    students = Student.query.order_by(Student.id).all()
    enrollments = StudentEnrollment.query.order_by(StudentEnrollment.id).all()
    enrollments_by_student = {}
    for enrollment in enrollments:
        enrollments_by_student.setdefault(enrollment.student_id, []).append(enrollment)

    students_with_enrollment = {
        student_id for student_id, rows in enrollments_by_student.items() if rows
    }
    legacy_only_review_ids = []
    disagreement_ids = []
    for student in students:
        rows = enrollments_by_student.get(student.id, [])
        if not rows:
            mapping = _student_mapping(student)
            if mapping.get("classification") != "READY_TO_BACKFILL":
                legacy_only_review_ids.append(student.id)
            continue

        relevant = next(
            (row for row in rows if row.academic_year_id == student.academic_year_id),
            None,
        )
        if not relevant:
            continue
        year_level = relevant.academic_year_level
        year_class = relevant.academic_year_class
        section = relevant.academic_section
        expected = {
            "academic_level_id": year_level.legacy_level_id if year_level else None,
            "academic_class_id": year_class.legacy_class_id if year_class else None,
            "academic_section_id": section.id if section else None,
            "level": year_level.name if year_level else None,
            "section": section.name if section else None,
        }
        actual = {
            "academic_level_id": student.academic_level_id,
            "academic_class_id": student.academic_class_id,
            "academic_section_id": student.academic_section_id,
            "level": student.level,
            "section": student.section,
        }
        if any(
            actual[field] != expected[field]
            for field in expected
        ):
            disagreement_ids.append(student.id)

    missing_hierarchy_ids = []
    invalid_relationship_ids = []
    for enrollment in enrollments:
        year = enrollment.academic_year
        year_level = enrollment.academic_year_level
        year_class = enrollment.academic_year_class
        section = enrollment.academic_section
        if not year or not year_level or not year_class:
            missing_hierarchy_ids.append(enrollment.id)
            continue
        if (
            year_level.academic_year_id != enrollment.academic_year_id
            or year_class.academic_year_level_id != enrollment.academic_year_level_id
            or (section is not None and year_class.legacy_class_id != section.academic_class_id)
        ):
            invalid_relationship_ids.append(enrollment.id)

    duplicate_counts = {}
    for enrollment in enrollments:
        key = (enrollment.student_id, enrollment.academic_year_id)
        duplicate_counts[key] = duplicate_counts.get(key, 0) + 1
    duplicate_rows = sum(max(0, count - 1) for count in duplicate_counts.values())

    return {
        "student_count": len(students),
        "students_with_enrollment": len(students_with_enrollment),
        "students_without_enrollment": len(students) - len(students_with_enrollment),
        "legacy_placement_disagreements": len(set(disagreement_ids)),
        "legacy_placement_disagreement_student_ids": sorted(set(disagreement_ids)),
        "enrollments_missing_hierarchy_references": len(missing_hierarchy_ids),
        "enrollments_missing_hierarchy_ids": sorted(missing_hierarchy_ids),
        "enrollments_with_invalid_cross_year_relationships": len(set(invalid_relationship_ids)),
        "invalid_enrollment_ids": sorted(set(invalid_relationship_ids)),
        "legacy_only_records_requiring_review": len(legacy_only_review_ids),
        "legacy_only_review_student_ids": sorted(legacy_only_review_ids),
        "duplicate_enrollment_rows": duplicate_rows,
        "duplicate_enrollment_constraint": "uq_student_enrollment_student_year",
        "repairs_performed": 0,
    }


def ensure_legacy_enrollment_for_student(student):
    """Create one safe source enrollment for a legacy-only student.

    Phase 2D transitions require a real StudentEnrollment source row. Older
    students may still have only the legacy placement columns, so the
    transition flow can promote an unambiguous legacy placement into one
    enrollment without changing the student's identity or inventing a
    cross-year placement. Ambiguous or incomplete mappings remain blocked with
    a precise validation error for the administrator to fix in Setup.
    """
    if not student or not student.id:
        raise EnrollmentValidationError("Student does not exist")
    if not student.academic_year_id:
        raise EnrollmentValidationError("The student has no source academic year")
    existing = get_enrollment_for_student_year(student.id, student.academic_year_id)
    if existing:
        return existing

    mapping = _student_mapping(student)
    if mapping["classification"] != "READY_TO_BACKFILL":
        raise EnrollmentValidationError(
            "The student's legacy placement is not mapped uniquely to a year-aware source class"
        )
    enrollment = create_enrollment(
        student.id,
        mapping["academic_year_id"],
        mapping["candidate_year_level_id"],
        mapping["candidate_year_class_id"],
        mapping["legacy_section_id"],
        enrollment_source="backfill",
    )
    return enrollment


def ensure_legacy_enrollment_for_scope(
    academic_year_id,
    academic_year_level_id,
    academic_year_class_id,
    academic_section_id=None,
):
    """Backfill only unambiguous legacy students in one selected source class."""
    validate_enrollment_scope(
        academic_year_id,
        academic_year_level_id,
        academic_year_class_id,
        academic_section_id,
    )
    students = student_enrollment_scope_query(
        academic_year_id,
        academic_year_level_id=academic_year_level_id,
        academic_year_class_id=academic_year_class_id,
        academic_section_id=academic_section_id,
    ).all()
    created = []
    for student in students:
        if get_enrollment_for_student_year(student.id, academic_year_id):
            continue
        try:
            created.append(ensure_legacy_enrollment_for_student(student))
        except EnrollmentValidationError:
            # Do not guess for incomplete/ambiguous legacy data. The caller's
            # preview still shows the valid enrollment rows, while unresolved
            # students remain visible to the existing backfill audit.
            continue
    if created:
        db.session.flush()
    return created


def dry_run_legacy_backfill(report_path=None):
    """Return and optionally write a machine-readable legacy mapping report."""
    entries = [_student_mapping(student) for student in Student.query.order_by(Student.id).all()]
    summary = {"total_students": len(entries)}
    for classification in (
        "READY_TO_BACKFILL",
        "AMBIGUOUS",
        "INVALID",
        "MISSING_YEAR",
        "MISSING_LEVEL_MAPPING",
        "MISSING_CLASS_MAPPING",
        "SECTION_MAPPING_PROBLEM",
    ):
        summary[classification.lower()] = sum(item["classification"] == classification for item in entries)
    report = {"generated_at": datetime.utcnow().isoformat() + "Z", "summary": summary, "students": entries}
    if report_path:
        path = Path(report_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return report


def backfill_ready_students(report=None):
    """Insert only unambiguous mappings; unresolved students are untouched."""
    report = report or dry_run_legacy_backfill()
    backfilled = []
    excluded = []
    for item in report["students"]:
        if item["classification"] != "READY_TO_BACKFILL":
            excluded.append(item["student_id"])
            continue
        if get_enrollment_for_student_year(item["student_id"], item["academic_year_id"]):
            continue
        create_enrollment(
            item["student_id"],
            item["academic_year_id"],
            item["candidate_year_level_id"],
            item["candidate_year_class_id"],
            item["legacy_section_id"],
            enrollment_source="backfill",
        )
        backfilled.append(item["student_id"])
    db.session.commit()
    return {"backfilled_student_ids": backfilled, "excluded_student_ids": excluded}
