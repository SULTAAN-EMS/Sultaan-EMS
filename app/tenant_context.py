"""School/tenant context for the multi-school platform foundation.

The first tenant release keeps the selected school in the signed Flask
session.  Every change goes through the membership check in this module so a
user cannot switch to a school they do not belong to.  Domain models will be
scoped incrementally in the following migrations; keeping the context in one
place makes that rollout explicit instead of scattering session keys across
routes and templates.
"""

from flask import abort, current_app, g, has_request_context, request, session
from flask_login import current_user
from sqlalchemy import event, func, or_
from sqlalchemy.orm import Session, with_loader_criteria

from . import models as _models


# The tenant boundary is shared by the legacy single-school release and the
# later multi-school/finance release.  Keep model imports optional so a
# production deploy can boot while those later schema models are rolled out.
_MODEL_NAMES = (
    "AcademicYearClass",
    "AcademicYearClassSubjectExclusion",
    "AcademicYearLevel",
    "AcademicYearLevelAttendanceDay",
    "AcademicYearLevelShiftAttendanceDay",
    "AcademicYearSubject",
    "AcademicYear",
    "AttendanceRecord",
    "BehaviorConfiguration",
    "BehaviorAttendanceRecord",
    "BehaviorEvent",
    "BehaviorSession",
    "Exam",
    "ExamSession",
    "ExamType",
    "IdCardIssue",
    "IncidentReport",
    "Result",
    "School",
    "SchoolMembership",
    "SchoolSetting",
    "StudentComplaint",
    "StudentFeedback",
    "FinanceAccount",
    "FinanceAuditEvent",
    "FinanceFeeItem",
    "FinanceFeeSchedule",
    "FinanceInvoice",
    "FinanceInvoiceAdjustment",
    "FinanceInvoiceLine",
    "FinanceJournal",
    "FinanceJournalLine",
    "FinancePayment",
    "FinancePaymentAllocation",
    "FinancePaymentRefund",
    "FinancePaymentRefundAllocation",
    "FinancePeriod",
    "FinancePostingProfile",
    "Student",
    "StudentEnrollment",
    "StudentEnrollmentMovement",
    "StudentPortalAccessCode",
    "StudentPortalAccessPolicy",
    "Subject",
    "Teacher",
    "TeacherResultAssignment",
    "TeacherResultSubmission",
    "ExamHall",
    "ExamHallEnrollment",
    "ExamHallSubject",
    "ExamHallVersion",
    "ExamSessionSubject",
    "SeatMixerAssignment",
)
globals().update({name: getattr(_models, name, None) for name in _MODEL_NAMES})


ACTIVE_SCHOOL_SESSION_KEY = "active_school_id"
PUBLIC_SCHOOL_SESSION_KEY = "public_school_id"
TENANT_SCOPED_MODELS = tuple(model for model in (
    AcademicYear,
    AcademicYearLevel,
    AcademicYearClass,
    AcademicYearLevelAttendanceDay,
    AcademicYearLevelShiftAttendanceDay,
    AcademicYearSubject,
    AcademicYearClassSubjectExclusion,
    BehaviorConfiguration,
    BehaviorSession,
    BehaviorEvent,
    BehaviorAttendanceRecord,
    Subject,
    Exam,
    Student,
    StudentEnrollment,
    StudentEnrollmentMovement,
    StudentPortalAccessCode,
    StudentPortalAccessPolicy,
    Result,
    AttendanceRecord,
    IdCardIssue,
    Teacher,
    TeacherResultAssignment,
    TeacherResultSubmission,
    ExamType,
    ExamSession,
    ExamSessionSubject,
    ExamHall,
    ExamHallSubject,
    ExamHallEnrollment,
    ExamHallVersion,
    SeatMixerAssignment,
    IncidentReport,
    SchoolSetting,
    StudentComplaint,
    StudentFeedback,
    FinanceAccount,
    FinanceAuditEvent,
    FinanceFeeItem,
    FinanceFeeSchedule,
    FinanceInvoice,
    FinanceInvoiceAdjustment,
    FinanceInvoiceLine,
    FinanceJournal,
    FinanceJournalLine,
    FinancePayment,
    FinancePaymentAllocation,
    FinancePaymentRefund,
    FinancePaymentRefundAllocation,
    FinancePeriod,
    FinancePostingProfile,
) if model is not None)
_TENANT_EVENTS_INSTALLED = False


def _request_school_id():
    if not has_request_context():
        return None
    return getattr(g, "active_school_id", None)


def is_owner_console_host(host=None):
    """Return whether the request is for the platform owner's host."""
    if host is None:
        host = request.host if has_request_context() else ""
    host = str(host or "").split(":", 1)[0].lower().rstrip(".")
    configured = str(
        current_app.config.get("OWNER_CONSOLE_HOST", "mulkiilaha.sultaan-ems.com")
    ).lower().rstrip(".")
    return bool(configured and host == configured)


def install_tenant_events():
    """Install query and write guards once for the process.

    The guard only activates when an authenticated request has an active
    school. Migration scripts and public student pages therefore remain
    unscoped until they intentionally establish a tenant context.
    """
    global _TENANT_EVENTS_INSTALLED
    if _TENANT_EVENTS_INSTALLED:
        return

    @event.listens_for(Session, "do_orm_execute")
    def _add_school_criteria(execute_state):
        school_id = _request_school_id()
        if (
            school_id is None
            or not execute_state.is_select
            or execute_state.is_column_load
            or execute_state.is_relationship_load
            or execute_state.execution_options.get("include_all_schools")
        ):
            return
        statement = execute_state.statement
        for model in TENANT_SCOPED_MODELS:
            statement = statement.options(
                with_loader_criteria(
                    model,
                    lambda cls: cls.school_id == school_id,
                    include_aliases=True,
                )
            )
        execute_state.statement = statement

    @event.listens_for(Session, "before_flush")
    def _assign_and_validate_school(session, flush_context, instances):
        school_id = _request_school_id()
        if school_id is None:
            return
        for item in list(session.new) + list(session.dirty) + list(session.deleted):
            if not isinstance(item, TENANT_SCOPED_MODELS):
                continue
            item_school_id = getattr(item, "school_id", None)
            if item_school_id is None and item in session.new:
                item.school_id = school_id
            elif item_school_id is not None and int(item_school_id) != int(school_id):
                raise ValueError("Cross-school data mutation is not allowed.")

    _TENANT_EVENTS_INSTALLED = True


def _is_platform_owner(user=None):
    user = user or current_user
    return bool(user and user.is_authenticated and user.role == "super_admin")


def accessible_schools(user=None):
    """Return active schools visible to the signed-in account."""
    if School is None:
        return []
    user = user or current_user
    if not user or not user.is_authenticated:
        return []
    if _is_platform_owner(user):
        return School.query.filter_by(is_active=True).order_by(School.name.asc()).all()
    return (
        School.query
        .join(SchoolMembership, SchoolMembership.school_id == School.id)
        .filter(
            SchoolMembership.user_id == user.id,
            SchoolMembership.is_active.is_(True),
            School.is_active.is_(True),
        )
        .order_by(School.name.asc())
        .all()
    )


def school_for_user(school_id, user=None):
    """Resolve a school only when the account is allowed to access it."""
    if School is None:
        return None
    user = user or current_user
    if not school_id or not user or not user.is_authenticated:
        return None
    try:
        school_id = int(school_id)
    except (TypeError, ValueError):
        return None
    query = School.query.filter(School.id == school_id, School.is_active.is_(True))
    if not _is_platform_owner(user):
        query = query.join(SchoolMembership, SchoolMembership.school_id == School.id).filter(
            SchoolMembership.user_id == user.id,
            SchoolMembership.is_active.is_(True),
        )
    return query.first()


def active_school(user=None):
    """Return and persist the account's currently selected school."""
    user = user or current_user
    if has_request_context() and getattr(g, "_active_school_resolved", False):
        return getattr(g, "active_school", None)

    schools = accessible_schools(user)
    if not schools:
        g.active_school = None
        g.active_school_id = None
        g.available_schools = []
        g.active_membership = None
        g._active_school_resolved = True
        return None

    selected_id = session.get(ACTIVE_SCHOOL_SESSION_KEY)
    selected = next((school for school in schools if school.id == selected_id), None)
    if selected is None:
        selected = schools[0]
        session[ACTIVE_SCHOOL_SESSION_KEY] = selected.id

    g.active_school = selected
    g.active_school_id = selected.id
    g.available_schools = schools
    g.active_membership = (
        None if _is_platform_owner(user) else school_membership_for_user(selected.id, user)
    )
    g._active_school_resolved = True
    return selected


def school_membership_for_user(school_id=None, user=None):
    """Return the active membership for a user in the selected school."""
    if SchoolMembership is None:
        return None
    user = user or current_user
    if not user or not user.is_authenticated:
        return None
    school_id = school_id or getattr(g, "active_school_id", None)
    if not school_id:
        return None
    return SchoolMembership.query.filter_by(
        school_id=school_id,
        user_id=user.id,
        is_active=True,
    ).first()


def resolve_public_school():
    """Resolve an anonymous portal request to one active school.

    Existing links keep working on the main domain and resolve to the first
    active school. New school links can use ``?school=<slug-or-code>`` or a
    configured public domain/subdomain. The selected public tenant is kept in
    a separate session key so it never collides with admin school switching.
    """
    if not has_request_context():
        return None
    if School is None:
        g.active_school = None
        g.active_school_id = None
        g.available_schools = []
        g.public_school = None
        g.public_school_source = "legacy"
        g.owner_console = is_owner_console_host()
        return None
    if is_owner_console_host():
        g.active_school = None
        g.active_school_id = None
        g.available_schools = []
        g.public_school = None
        g.public_school_source = "owner_console"
        g.owner_console = True
        return None
    explicit = (request.args.get("school") or request.args.get("school_slug") or "").strip().lower()
    host = (request.host or "").split(":", 1)[0].lower().rstrip(".")
    selected = None
    if explicit:
        selected = School.query.filter(
            or_(func.lower(School.slug) == explicit, func.lower(School.code) == explicit),
            School.is_active.is_(True),
        ).first()
        if selected is None:
            abort(404, description="School-ka portalka lama helin.")
        session[PUBLIC_SCHOOL_SESSION_KEY] = selected.id
    else:
        selected = School.query.filter(
            School.public_domain == host,
            School.is_active.is_(True),
        ).first()
        if selected is None and host and host not in {"localhost", "127.0.0.1", "sultaan-ems.com", "www.sultaan-ems.com"}:
            subdomain = host.split(".", 1)[0]
            selected = School.query.filter(
                or_(func.lower(School.slug) == subdomain, func.lower(School.code) == subdomain),
                School.is_active.is_(True),
            ).first()
        if selected is None:
            saved_id = session.get(PUBLIC_SCHOOL_SESSION_KEY)
            selected = School.query.filter_by(id=saved_id, is_active=True).first() if saved_id else None
        if selected is None:
            selected = School.query.filter_by(is_active=True).order_by(School.id.asc()).first()

    g.active_school = selected
    g.active_school_id = selected.id if selected else None
    g.available_schools = []
    g.public_school = selected
    g.public_school_source = "explicit" if explicit else ("host" if selected and selected.public_domain == host else "default")
    g.owner_console = False
    return selected


def set_active_school(school_id, user=None):
    """Switch the session to an accessible school or reject the request."""
    school = school_for_user(school_id, user)
    if school is None:
        abort(403)
    session[ACTIVE_SCHOOL_SESSION_KEY] = school.id
    g.active_school = school
    g.active_school_id = school.id
    g.available_schools = accessible_schools(user)
    g.active_membership = school_membership_for_user(school.id, user)
    g._active_school_resolved = True
    return school


def current_school_id(user=None):
    school = active_school(user)
    return school.id if school else None


def require_active_school(user=None):
    school = active_school(user)
    if school is None:
        abort(403, description="Akoonkan dugsi firfircoon kuma xirna.")
    return school
