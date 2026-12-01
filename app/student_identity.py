"""Canonical student-ID resolution shared by admin and public surfaces."""

from sqlalchemy import func
from flask import g, has_request_context

from .models import Student, StudentCodeAlias


def normalize_student_code(value):
    """Normalize an ID for case-insensitive, whitespace-tolerant matching."""
    return str(value or "").strip().casefold()


def find_student_by_code(value):
    """Find a student by the current ID or any retained historical ID alias."""
    normalized = normalize_student_code(value)
    if not normalized:
        return None

    # Public result requests resolve the same student in the visibility guard,
    # route, payload builder, and optional report links. Reuse that identity
    # for the lifetime of the request instead of repeating the same indexed
    # lookup. The cache is deliberately request-local so edits are visible to
    # the next request immediately.
    cache = None
    if has_request_context():
        cache = getattr(g, "_student_identity_cache", None)
        if cache is None:
            cache = {}
            g._student_identity_cache = cache
        if normalized in cache:
            return cache[normalized]

    # Most portal lookups use the exact canonical ID. Let the unique index
    # handle that hot path before falling back to tolerant legacy matching.
    raw_code = str(value or "").strip()
    student = Student.query.filter_by(student_code=raw_code).first()
    if student:
        if cache is not None:
            cache[normalized] = student
        return student

    student = Student.query.filter(
        func.lower(func.trim(Student.student_code)) == normalized
    ).first()
    if student:
        if cache is not None:
            cache[normalized] = student
        return student

    alias = StudentCodeAlias.query.filter_by(old_code=raw_code).first()
    if alias:
        if cache is not None:
            cache[normalized] = alias.student
        return alias.student

    alias = StudentCodeAlias.query.filter(
        func.lower(func.trim(StudentCodeAlias.old_code)) == normalized
    ).first()
    student = alias.student if alias else None
    if cache is not None:
        cache[normalized] = student
    return student


def student_code_taken(value, *, exclude_student_id=None):
    """Return whether a current ID or historical alias belongs to another student."""
    normalized = normalize_student_code(value)
    if not normalized:
        return False

    current_query = Student.query.filter(
        func.lower(func.trim(Student.student_code)) == normalized
    )
    if exclude_student_id is not None:
        current_query = current_query.filter(Student.id != exclude_student_id)
    if current_query.first():
        return True

    alias_query = StudentCodeAlias.query.filter(
        func.lower(func.trim(StudentCodeAlias.old_code)) == normalized
    )
    if exclude_student_id is not None:
        alias_query = alias_query.filter(StudentCodeAlias.student_id != exclude_student_id)
    return alias_query.first() is not None
