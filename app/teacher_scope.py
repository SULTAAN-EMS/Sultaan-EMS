"""Scope guards shared by the legacy teacher portal.

SSN candidates can have a read-only bridge to a core ``Student`` so the SSN
modules can use the existing exam infrastructure.  That bridge must never
turn an SSN-only candidate into a student in the original teacher portal.
"""

from . import db
from .models import Student
from .ssn_exam_models import SsnCandidateCoreMap, SsnExamCandidate
from sqlalchemy import select


_HIDDEN_SSN_CANDIDATE_STATUSES = ("withdrawn", "deleted")


def ssn_mapped_student_ids_select():
    """Return a SELECT of core Student ids currently owned by an SSN roster."""
    return (
        select(SsnCandidateCoreMap.core_student_id)
        .join(
            SsnExamCandidate,
            SsnExamCandidate.id == SsnCandidateCoreMap.candidate_id,
        )
        .where(
            SsnExamCandidate.status.notin_(_HIDDEN_SSN_CANDIDATE_STATUSES),
        )
    )


def exclude_ssn_mapped_students(query):
    """Exclude active SSN-mapped students from a legacy Student query."""
    return query.filter(
        ~Student.id.in_(ssn_mapped_student_ids_select())
    )


def is_ssn_mapped_student(student_id):
    """Return whether a student id belongs to an active SSN candidate map."""
    if not student_id:
        return False
    return db.session.execute(
        ssn_mapped_student_ids_select().where(
            SsnCandidateCoreMap.core_student_id == int(student_id)
        )
    ).first() is not None
