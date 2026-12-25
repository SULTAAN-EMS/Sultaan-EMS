"""Scope guards shared by legacy Taysiir views.

SSN candidates can have a read-only bridge to a core ``Student`` so the SSN
modules can use the existing exam infrastructure.  That bridge must never
turn an SSN-only projection into a student in the original Taysiir views.

Copied candidates are intentionally not hidden: they already belong to the
school's original student registry.  Only students created as an SSN
projection, including older orphaned projections, are excluded.
"""

from . import db
from .models import Student
from .ssn_exam_models import SsnCandidateCoreMap, SsnExamCandidate
from sqlalchemy import or_, select


_HIDDEN_SSN_CANDIDATE_STATUSES = ("withdrawn", "deleted")


def ssn_mapped_student_ids_select():
    """Return a SELECT of core Student ids owned by an SSN projection.

    The note/code fallback protects old projection rows whose mapping was
    removed during SSN cleanup.  It is deliberately narrow and matches the
    marker written by ``prepare_core_roster`` rather than all Student rows.
    """
    mapped_projection_ids = (
        select(SsnCandidateCoreMap.core_student_id)
        .join(
            SsnExamCandidate,
            SsnExamCandidate.id == SsnCandidateCoreMap.candidate_id,
        )
        .where(
            SsnCandidateCoreMap.mapping_source == "ssn_projection",
            SsnExamCandidate.status.notin_(_HIDDEN_SSN_CANDIDATE_STATUSES),
        )
    )
    return select(Student.id).where(
        or_(
            Student.id.in_(mapped_projection_ids),
            Student.note.ilike("SSN projection%"),
            Student.student_code.ilike("SSN-%"),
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
