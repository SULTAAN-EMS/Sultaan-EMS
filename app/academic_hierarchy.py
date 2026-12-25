"""Phase 1D year-aware academic hierarchy helpers.

The legacy hierarchy is deliberately retained.  These helpers provide the
canonical year-scoped records and a narrow compatibility bridge for existing
students/results that still point at legacy IDs.
"""

from collections import defaultdict
from pathlib import Path
import json
from types import SimpleNamespace

from flask import g, has_request_context, request
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import selectinload

from . import db
from .models import (
    AcademicClass,
    AcademicLevel,
    AcademicYear,
    AcademicYearClass,
    AcademicYearClassSubjectExclusion,
    AcademicYearLevel,
    AcademicYearSubject,
    Exam,
    Result,
    SchoolClass,
    Student,
    Subject,
)


def _read_cache():
    """Return a request-local cache for repeat hierarchy reads on GET pages."""
    if not has_request_context() or request.method not in {"GET", "HEAD"}:
        return None
    cache = getattr(g, "_academic_hierarchy_read_cache", None)
    if cache is None:
        cache = {}
        g._academic_hierarchy_read_cache = cache
    return cache


def year_levels(year_id, active_only=True):
    cache = _read_cache()
    cache_key = ("levels", year_id, bool(active_only))
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    query = AcademicYearLevel.query.filter_by(academic_year_id=year_id)
    if active_only:
        query = query.filter_by(is_active=True)
    rows = (
        query.options(selectinload(AcademicYearLevel.legacy_level))
        .order_by(AcademicYearLevel.sort_order, AcademicYearLevel.name, AcademicYearLevel.id)
        .all()
    )
    if cache is not None:
        cache[cache_key] = rows
    return rows


def year_level_options(year_id, active_only=True):
    """Return year-scoped level options with canonical display names.

    Results Hub selectors still submit legacy level IDs for compatibility, but
    their visible label must come from the selected year's mapping. A legacy
    level can retain an old name (for example ``8aad``) while its current
    year-scoped mapping is named ``Dugsi Dhexe``; exposing the mapping name
    prevents stale legacy labels from leaking into Academic Records.
    """
    options = []
    for scope in year_levels(year_id, active_only=active_only):
        legacy_level = scope.legacy_level
        if not scope.legacy_level_id or not legacy_level or not legacy_level.is_active:
            continue
        options.append(
            SimpleNamespace(
                id=scope.legacy_level_id,
                name=scope.name or legacy_level.name,
                is_active=scope.is_active,
                sort_order=scope.sort_order,
                year_level_id=scope.id,
                year_level_scope=scope,
                legacy_level=legacy_level,
            )
        )
    return options


def year_classes(year_level_id, active_only=True):
    cache = _read_cache()
    cache_key = ("classes", year_level_id, bool(active_only))
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    query = AcademicYearClass.query.filter_by(academic_year_level_id=year_level_id)
    if active_only:
        query = query.filter_by(is_active=True)
    rows = (
        query.options(selectinload(AcademicYearClass.legacy_class))
        .order_by(AcademicYearClass.sort_order, AcademicYearClass.name, AcademicYearClass.id)
        .all()
    )
    if cache is not None:
        cache[cache_key] = rows
    return rows


def year_classes_for_year(year_id, year_level_id, active_only=True):
    """Return classes only when the selected year-level belongs to the year."""
    year_level = validate_year_level(year_id, year_level_id)
    if not year_level:
        return []
    return year_classes(year_level.id, active_only=active_only)


def year_subjects(
    year_id,
    year_level_id=None,
    active_only=True,
    subject_kind=None,
    academic_year_class_id=None,
):
    cache = _read_cache()
    cache_key = (
        "subjects",
        year_id,
        year_level_id,
        bool(active_only),
        subject_kind,
        academic_year_class_id,
    )
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    query = AcademicYearSubject.query.filter_by(academic_year_id=year_id)
    if year_level_id:
        query = query.filter_by(academic_year_level_id=year_level_id)
    if active_only:
        query = query.filter_by(is_active=True)
    if subject_kind is not None:
        query = query.filter_by(subject_kind=subject_kind)
    if academic_year_class_id:
        year_class = (
            AcademicYearClass.query
            .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
            .filter(
                AcademicYearClass.id == academic_year_class_id,
                AcademicYearLevel.academic_year_id == year_id,
                AcademicYearClass.is_active.is_(True),
            )
            .first()
        )
        if not year_class or (year_level_id and year_class.academic_year_level_id != year_level_id):
            if cache is not None:
                cache[cache_key] = []
            return []
        query = query.filter(AcademicYearSubject.academic_year_level_id == year_class.academic_year_level_id)
        excluded_ids = select(AcademicYearClassSubjectExclusion.academic_year_subject_id).filter_by(
            academic_year_class_id=year_class.id
        )
        query = query.filter(~AcademicYearSubject.id.in_(excluded_ids))
    rows = query.order_by(
        AcademicYearSubject.sort_order,
        AcademicYearSubject.name,
        AcademicYearSubject.id,
    ).all()
    if cache is not None:
        cache[cache_key] = rows
    return rows


def year_subjects_for_class_scope(
    year_id,
    year_level_id,
    year_class_id,
    active_only=True,
    subject_kind=None,
):
    """Resolve offerings for one student/class without widening an unknown class.

    A missing class mapping may use the old level-wide behavior only when the
    year-level has no active year-scoped classes at all. Once classes exist,
    an unresolved class cannot safely inherit every class's subjects.
    """
    year_level = validate_year_level(year_id, year_level_id)
    if not year_level:
        return []
    if year_class_id:
        return year_subjects(
            year_id,
            year_level_id,
            active_only=active_only,
            subject_kind=subject_kind,
            academic_year_class_id=year_class_id,
        )
    has_active_classes = AcademicYearClass.query.filter_by(
        academic_year_level_id=year_level.id,
        is_active=True,
    ).first() is not None
    if has_active_classes:
        return []
    return year_subjects(
        year_id,
        year_level_id,
        active_only=active_only,
        subject_kind=subject_kind,
    )


def is_year_subject_available_for_class(year_subject, academic_year_class_id):
    """Validate an active offering against its exact year-scoped class."""
    if not year_subject or not year_subject.is_active or not academic_year_class_id:
        return False
    year_class = (
        AcademicYearClass.query
        .join(AcademicYearLevel, AcademicYearLevel.id == AcademicYearClass.academic_year_level_id)
        .filter(
            AcademicYearClass.id == academic_year_class_id,
            AcademicYearLevel.academic_year_id == year_subject.academic_year_id,
            AcademicYearClass.academic_year_level_id == year_subject.academic_year_level_id,
            AcademicYearClass.is_active.is_(True),
        )
        .first()
    )
    if not year_class:
        return False
    return not AcademicYearClassSubjectExclusion.query.filter_by(
        academic_year_class_id=year_class.id,
        academic_year_subject_id=year_subject.id,
    ).first()


def validate_year_level(year_id, year_level_id):
    """Return a year-level only when it belongs to the selected year."""
    if not year_id or not year_level_id:
        return None
    cache = _read_cache()
    cache_key = ("validate_level", year_id, year_level_id)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    row = AcademicYearLevel.query.filter_by(
        id=year_level_id,
        academic_year_id=year_id,
    ).first()
    if cache is not None:
        cache[cache_key] = row
    return row


def validate_year_subject(year_id, year_level_id):
    """Validate both sides of the year/level relationship."""
    year_level = validate_year_level(year_id, year_level_id)
    if not year_level:
        return None
    return year_level


def students_for_year_scope_query(
    year_id,
    year_level_id=None,
    year_class_id=None,
    section_id=None,
    *,
    include_ssn_mapped=False,
):
    """Return enrollment-first students in a validated year-aware scope."""
    # Keep the public helper name used by Analytics and older Results Hub
    # routes, but centralize the compatibility fallback in Phase 2C's service.
    # The local import avoids a module cycle during application startup.
    from .enrollment_service import student_enrollment_scope_query

    return student_enrollment_scope_query(
        year_id,
        academic_year_level_id=year_level_id,
        academic_year_class_id=year_class_id,
        academic_section_id=section_id,
        include_ssn_mapped=include_ssn_mapped,
    )


def _get_or_create_year_level(year, legacy_level, report):
    existing = AcademicYearLevel.query.filter_by(
        academic_year_id=year.id,
        name=legacy_level.name,
    ).first()
    if existing:
        if existing.legacy_level_id is None:
            existing.legacy_level_id = legacy_level.id
        return existing
    level = AcademicYearLevel(
        academic_year_id=year.id,
        legacy_level_id=legacy_level.id,
        name=legacy_level.name,
        sort_order=legacy_level.sort_order,
        is_active=legacy_level.is_active,
    )
    db.session.add(level)
    db.session.flush()
    report["mapped_levels"].append({"year_id": year.id, "year_level_id": level.id, "legacy_level_id": legacy_level.id})
    return level


def _get_or_create_year_class(year_level, legacy_class, report):
    existing = AcademicYearClass.query.filter_by(
        academic_year_level_id=year_level.id,
        name=legacy_class.name,
    ).first()
    if existing:
        if existing.legacy_class_id is None:
            existing.legacy_class_id = legacy_class.id
        return existing
    item = AcademicYearClass(
        academic_year_level_id=year_level.id,
        legacy_class_id=legacy_class.id,
        name=legacy_class.name,
        sort_order=legacy_class.sort_order,
        is_active=legacy_class.is_active,
    )
    db.session.add(item)
    db.session.flush()
    report["mapped_classes"].append({"year_class_id": item.id, "legacy_class_id": legacy_class.id})
    return item


def _get_or_create_year_subject(year, year_level, legacy_subject, report):
    existing = AcademicYearSubject.query.filter_by(
        academic_year_id=year.id,
        academic_year_level_id=year_level.id,
        name=legacy_subject.name,
    ).first()
    if existing:
        if existing.legacy_subject_id is None:
            existing.legacy_subject_id = legacy_subject.id
        return existing
    item = AcademicYearSubject(
        academic_year_id=year.id,
        academic_year_level_id=year_level.id,
        legacy_subject_id=legacy_subject.id,
        name=legacy_subject.name,
        max_score=legacy_subject.max_score,
        sort_order=legacy_subject.sort_order,
        is_active=legacy_subject.is_active,
    )
    db.session.add(item)
    db.session.flush()
    report["mapped_subjects"].append({"year_subject_id": item.id, "legacy_subject_id": legacy_subject.id})
    return item


def backfill_year_hierarchy(report_path=None):
    """Map only unambiguous legacy usage into the new year-aware tables.

    Results whose student's level disagrees with the subject's level are
    reported, never rewritten.  This keeps the known AF-SOOMAALI exceptions
    available for manual review.
    """
    report = {
        "mapped_levels": [],
        "mapped_classes": [],
        "mapped_subjects": [],
        "ambiguous": [],
        "cross_level_results": [],
    }
    for year in AcademicYear.query.order_by(AcademicYear.id).all():
        level_ids = set(
            value
            for value, in db.session.query(Student.academic_level_id)
            .filter(Student.academic_year_id == year.id, Student.academic_level_id.isnot(None))
            .distinct()
            .all()
        )
        level_ids.update(
            value
            for value, in db.session.query(Exam.academic_level_id)
            .filter(Exam.academic_year_id == year.id, Exam.academic_level_id.isnot(None))
            .distinct()
            .all()
        )

        year_level_by_legacy = {}
        for legacy_level_id in sorted(level_ids):
            legacy_level = db.session.get(AcademicLevel, legacy_level_id)
            if legacy_level:
                year_level_by_legacy[legacy_level.id] = _get_or_create_year_level(year, legacy_level, report)

        class_ids = set(
            value
            for value, in db.session.query(Student.academic_class_id)
            .filter(Student.academic_year_id == year.id, Student.academic_class_id.isnot(None))
            .distinct()
            .all()
        )
        for legacy_class_id in sorted(class_ids):
            legacy_class = db.session.get(AcademicClass, legacy_class_id)
            if not legacy_class:
                continue
            year_level = year_level_by_legacy.get(legacy_class.academic_level_id)
            if year_level:
                _get_or_create_year_class(year_level, legacy_class, report)

        subject_ids = set(
            value
            for value, in db.session.query(Result.subject_id)
            .join(Exam, Result.exam_id == Exam.id)
            .filter(Exam.academic_year_id == year.id)
            .distinct()
            .all()
        )
        for legacy_subject_id in sorted(subject_ids):
            legacy_subject = db.session.get(Subject, legacy_subject_id)
            if not legacy_subject or not legacy_subject.academic_level_id:
                report["ambiguous"].append({"kind": "subject", "id": legacy_subject_id, "year_id": year.id})
                continue
            year_level = year_level_by_legacy.get(legacy_subject.academic_level_id)
            if year_level:
                _get_or_create_year_subject(year, year_level, legacy_subject, report)

        for result, student, subject in (
            db.session.query(Result, Student, Subject)
            .join(Student, Result.student_id == Student.id)
            .join(Subject, Result.subject_id == Subject.id)
            .join(Exam, Result.exam_id == Exam.id)
            .filter(Exam.academic_year_id == year.id)
            .all()
        ):
            if (
                student.academic_level_id
                and subject.academic_level_id
                and student.academic_level_id != subject.academic_level_id
            ):
                report["cross_level_results"].append({
                    "result_id": result.id,
                    "student_id": student.id,
                    "subject_id": subject.id,
                    "year_id": year.id,
                })

    db.session.commit()
    if report_path:
        path = Path(report_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return report


def repair_unlinked_year_scope_bridges():
    """Repair only null class/subject bridges with one exact level-and-name match."""
    def name_key(value):
        return " ".join(str(value or "").strip().casefold().split())

    report = {
        "mapped_classes": [],
        "ambiguous_classes": [],
        "unmatched_classes": [],
        "mapped_subjects": [],
        "ambiguous_subjects": [],
        "unmatched_subjects": [],
    }

    for year_class in AcademicYearClass.query.filter(
        AcademicYearClass.legacy_class_id.is_(None)
    ).all():
        year_level = year_class.academic_year_level
        if not year_level or not year_level.legacy_level_id:
            continue
        candidates = [
            item for item in AcademicClass.query.filter_by(
                academic_level_id=year_level.legacy_level_id
            ).all()
            if name_key(item.name) == name_key(year_class.name)
        ]
        if len(candidates) == 1:
            year_class.legacy_class_id = candidates[0].id
            report["mapped_classes"].append({
                "year_class_id": year_class.id,
                "legacy_class_id": candidates[0].id,
            })
        elif candidates:
            report["ambiguous_classes"].append({"year_class_id": year_class.id})
        else:
            report["unmatched_classes"].append({"year_class_id": year_class.id})

    for year_subject in AcademicYearSubject.query.filter(
        AcademicYearSubject.legacy_subject_id.is_(None),
        AcademicYearSubject.subject_kind == "exam",
    ).all():
        year_level = year_subject.academic_year_level
        if not year_level or not year_level.legacy_level_id:
            continue
        exact_level = [
            item for item in Subject.query.filter_by(
                academic_level_id=year_level.legacy_level_id
            ).all()
            if name_key(item.name) == name_key(year_subject.name)
        ]
        candidates = exact_level
        if not candidates:
            candidates = [
                item for item in Subject.query.filter_by(academic_level_id=None).all()
                if name_key(item.name) == name_key(year_subject.name)
            ]
        if len(candidates) == 1:
            year_subject.legacy_subject_id = candidates[0].id
            report["mapped_subjects"].append({
                "year_subject_id": year_subject.id,
                "legacy_subject_id": candidates[0].id,
            })
        elif candidates:
            report["ambiguous_subjects"].append({"year_subject_id": year_subject.id})
        else:
            report["unmatched_subjects"].append({"year_subject_id": year_subject.id})

    db.session.commit()
    return report


def repair_wrong_level_year_scope_bridges():
    """Repair unambiguous legacy links whose level no longer matches the year scope.

    Class IDs are kept in place so student, result-entry, hall, and attendance
    references remain intact. Subject IDs are also preserved; a conflicting
    subject becomes a shared legacy identity while the year-scoped offering
    remains the authority for which level can use it.
    """
    def name_key(value):
        return " ".join(str(value or "").strip().casefold().split())

    report = {
        "repaired_classes": [],
        "ambiguous_classes": [],
        "repaired_subjects": [],
        "unmatched_subjects": [],
    }

    class_ids = {
        row[0]
        for row in db.session.query(AcademicYearClass.legacy_class_id)
        .filter(AcademicYearClass.legacy_class_id.isnot(None))
        .distinct()
    }
    for legacy_class_id in sorted(class_ids):
        legacy_class = db.session.get(AcademicClass, legacy_class_id)
        if not legacy_class:
            continue
        scopes = AcademicYearClass.query.filter_by(legacy_class_id=legacy_class_id).all()
        target_level_ids = {
            scope.academic_year_level.legacy_level_id
            for scope in scopes
            if scope.academic_year_level and scope.academic_year_level.legacy_level_id
        }
        if len(target_level_ids) != 1 or any(
            not scope.academic_year_level
            or not scope.academic_year_level.legacy_level_id
            or name_key(scope.name) != name_key(legacy_class.name)
            for scope in scopes
        ):
            if any(
                scope.academic_year_level
                and scope.academic_year_level.legacy_level_id
                and scope.academic_year_level.legacy_level_id != legacy_class.academic_level_id
                for scope in scopes
            ):
                report["ambiguous_classes"].append({"legacy_class_id": legacy_class_id})
            continue

        target_level_id = next(iter(target_level_ids))
        if legacy_class.academic_level_id == target_level_id:
            continue
        duplicate = AcademicClass.query.filter_by(
            academic_level_id=target_level_id,
            name=legacy_class.name,
        ).filter(AcademicClass.id != legacy_class_id).first()
        if duplicate:
            report["ambiguous_classes"].append({"legacy_class_id": legacy_class_id})
            continue
        legacy_class.academic_level_id = target_level_id
        report["repaired_classes"].append({"legacy_class_id": legacy_class_id})

    subject_ids = {
        row[0]
        for row in db.session.query(AcademicYearSubject.legacy_subject_id)
        .filter(
            AcademicYearSubject.subject_kind == "exam",
            AcademicYearSubject.legacy_subject_id.isnot(None),
        )
        .distinct()
    }
    for legacy_subject_id in sorted(subject_ids):
        legacy_subject = db.session.get(Subject, legacy_subject_id)
        if not legacy_subject or legacy_subject.academic_level_id is None:
            continue
        offerings = AcademicYearSubject.query.filter_by(
            legacy_subject_id=legacy_subject_id,
            subject_kind="exam",
        ).all()
        mismatched = [
            offering for offering in offerings
            if offering.academic_year_level
            and offering.academic_year_level.legacy_level_id
            and offering.academic_year_level.legacy_level_id != legacy_subject.academic_level_id
        ]
        if not mismatched:
            continue
        if any(
            not offering.academic_year_level
            or not offering.academic_year_level.legacy_level_id
            or name_key(offering.name) != name_key(legacy_subject.name)
            for offering in offerings
        ):
            report["unmatched_subjects"].append({"legacy_subject_id": legacy_subject_id})
            continue
        legacy_subject.academic_level_id = None
        report["repaired_subjects"].append({"legacy_subject_id": legacy_subject_id})

    db.session.commit()
    return report
