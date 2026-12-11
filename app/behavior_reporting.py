"""Read-only Behavior projections for the academic reporting surfaces.

Behavior remains separate from ordinary ``Result`` rows.  This module only
resolves the selected student's enrollment and active, year-aware Behavior
configuration, then delegates every session score to ``behavior_service``.
"""

import json
from collections import defaultdict
from decimal import Decimal

from flask import g
from sqlalchemy import and_, or_
from sqlalchemy.orm import contains_eager, joinedload, selectinload

from .behavior_service import (
    SCOREABLE_ATTENDANCE_STATUS_KEYS,
    BehaviorValidationError,
    attendance_points_projection,
    calculate_annual_behavior_score,
    calculate_session_score,
    decimal_value,
    validate_behavior_configuration,
)
from .behavior_grading import behavior_grade_for_score
from .enrollment_service import resolve_student_academic_context
from .promotion_service import PromotionValidationError
from .models import (
    AcademicYearSubject,
    BehaviorAttendanceRecord,
    BehaviorConfiguration,
    BehaviorConfigurationLevel,
    BehaviorEvent,
    BehaviorSession,
    StudentEnrollment,
)


def _number(value):
    """Return a report-friendly numeric value without changing precision."""
    if value is None:
        return None
    return Decimal(str(value)).quantize(Decimal("0.001"))


def _raw_score_state(score, maximum, grade=None, *, legacy=False):
    """Return the pass/fail presentation state from Behavior grading."""
    if score is None or maximum is None:
        return None, "unavailable"
    score = _number(score)
    maximum = _number(maximum)
    if grade and grade.get("grade") not in {"INVALID", "NOT CONFIGURED"}:
        passed = bool(grade.get("is_pass"))
    elif legacy:
        # Historical sessions predate the Behavior-owned grade scale. Keep
        # their established half-of-session threshold without applying it to
        # newly normalized sessions that require a configured grade scale.
        passed = score >= (maximum / Decimal("2"))
    else:
        return None, "unavailable"
    return passed, "pass" if passed else "fail"


def _session_exam_name(session):
    if session.exam:
        return session.exam.name
    if session.exam_type:
        return session.exam_type.name
    return session.session_label


def _session_matches_exam(session, exam):
    """Match canonical exams first and legacy sessions by same-year name.

    Reporting can read a published historical exam even when an administrator
    later deactivates that exam.  The session itself must still be active and
    its identity/year must match exactly; operational event validation remains
    owned by ``behavior_service``.
    """
    if not session or not exam:
        return False
    if session.exam_id is not None:
        return bool(session.exam_id == exam.id and session.exam)
    legacy_exam = session.exam_type
    return bool(
        legacy_exam
        and legacy_exam.academic_year_id == exam.academic_year_id
        and (legacy_exam.name or "").strip().casefold() == (exam.name or "").strip().casefold()
    )


def _compact_session_score(configuration, session, events, attendance_records):
    """Project one session without repeating per-student validation work.

    Analytics only needs the selected session score and maximum.  The normal
    report path still uses ``calculate_session_score`` below, while this
    read-only path applies the same scoring equations to already-loaded rows.
    Keeping the aggregation here avoids an O(students * sessions) validation
    and list-filtering cost on the analytics trend.
    """
    maximum = decimal_value(session.maximum_score, "Session maximum", minimum="0.001")
    behavior_value = getattr(session, "behavior_allocation", None)
    attendance_value = getattr(session, "attendance_allocation", None)
    legacy_scoring = behavior_value is None or attendance_value is None
    if legacy_scoring:
        behavior_allocation = maximum
        attendance_allocation = None
    else:
        behavior_allocation = decimal_value(
            behavior_value, "Behavior allocation", minimum="0"
        )
        attendance_allocation = decimal_value(
            attendance_value, "Attendance allocation", minimum="0"
        )
        if (behavior_allocation + attendance_allocation).quantize(Decimal("0.001")) != maximum:
            raise BehaviorValidationError(
                "Behavior and Attendance allocations must equal the session maximum"
            )

    start_date = getattr(session, "period_start_date", None)
    end_date = getattr(session, "period_end_date", None)
    scoped_events = [
        row
        for row in events or ()
        if (getattr(row, "status", "active") or "active").strip().lower() == "active"
        and (start_date is None or row.occurred_at.date() >= start_date)
        and (end_date is None or row.occurred_at.date() <= end_date)
    ]
    positive_raw = sum(
        (
            decimal_value(row.points_applied, "Event points")
            for row in scoped_events
            if row.polarity == "positive"
        ),
        Decimal("0.000"),
    )
    negative_raw = sum(
        (
            decimal_value(row.points_applied, "Event points")
            for row in scoped_events
            if row.polarity == "negative"
        ),
        Decimal("0.000"),
    ).quantize(Decimal("0.001"))
    positive_capacity = (behavior_allocation / Decimal("2")).quantize(Decimal("0.001"))
    positive_applied = min(positive_raw, positive_capacity).quantize(Decimal("0.001"))
    negative_applied = min(negative_raw, positive_capacity).quantize(Decimal("0.001"))
    behavior_score = max(
        Decimal("0.000"),
        min(
            behavior_allocation,
            (positive_capacity + positive_applied - negative_applied).quantize(Decimal("0.001")),
        ),
    )

    if legacy_scoring:
        legacy_attendance = attendance_points_projection(attendance_records or ())
        positive_raw += legacy_attendance["positive_points"]
        positive_applied = min(positive_raw, positive_capacity).quantize(Decimal("0.001"))
        negative_raw += legacy_attendance["negative_points"]
        negative_applied = negative_raw.quantize(Decimal("0.001"))
        final = max(
            Decimal("0.000"),
            min(maximum, positive_capacity + positive_applied - negative_applied),
        ).quantize(Decimal("0.001"))
        return final, maximum

    canonical_rows = [
        row
        for row in attendance_records or ()
        if (getattr(row, "status", "active") or "active").strip().lower()
        not in {"voided", "deleted"}
        and not getattr(row, "deleted_at", None)
        and (row.status_key_snapshot or "").strip().lower()
        in SCOREABLE_ATTENDANCE_STATUS_KEYS
        and (start_date is None or row.attendance_date >= start_date)
        and (end_date is None or row.attendance_date <= end_date)
    ]
    if attendance_allocation == 0:
        attendance_score = Decimal("0.000")
    elif not canonical_rows:
        return None, maximum
    else:
        attendance_projection = attendance_points_projection(canonical_rows)
        positive_evidence = attendance_projection["positive_points"]
        negative_evidence = attendance_projection["negative_points"]
        if positive_evidence == 0 and negative_evidence > 0:
            configured_total = (attendance_allocation - negative_evidence).quantize(Decimal("0.001"))
        else:
            configured_total = (positive_evidence - negative_evidence).quantize(Decimal("0.001"))
        attendance_score = max(
            Decimal("0.000"),
            min(attendance_allocation, configured_total),
        ).quantize(Decimal("0.001"))

    final = max(
        Decimal("0.000"),
        min(maximum, (behavior_score + attendance_score).quantize(Decimal("0.001"))),
    ).quantize(Decimal("0.001"))
    return final, maximum


def _request_cache(name):
    """Return a small request-local cache without requiring an app context."""
    try:
        cache = getattr(g, name, None)
    except RuntimeError:
        return None
    if cache is None:
        cache = {}
        setattr(g, name, cache)
    return cache


def _selected_session_for_exam(configuration, exam):
    """Select the unique canonical or legacy session for a report exam."""
    scoped_sessions = []
    for session in (item for item in configuration.sessions if item.is_active):
        linked_exam = session.exam if session.exam_id is not None else session.exam_type
        if not linked_exam or linked_exam.academic_year_id != configuration.academic_year_id:
            continue
        configured_level = configuration.academic_year_level
        linked_level_id = getattr(linked_exam, "academic_level_id", None)
        if (
            linked_level_id is not None
            and configured_level
            and configured_level.legacy_level_id is not None
            and linked_level_id != configured_level.legacy_level_id
        ):
            continue
        scoped_sessions.append(session)

    exact_sessions = [
        session for session in scoped_sessions
        if session.exam_id == exam.id and session.exam is not None
    ]
    legacy_sessions = [
        session for session in scoped_sessions
        if session.exam_id is None and _session_matches_exam(session, exam)
    ]
    if len(exact_sessions) > 1:
        return None, "Behavior assessment is invalid because multiple sessions are linked to the selected examination."
    if exact_sessions:
        return exact_sessions[0], None
    if len(legacy_sessions) > 1:
        return None, "Behavior assessment is invalid because multiple legacy sessions match the selected examination."
    if legacy_sessions:
        return legacy_sessions[0], None
    return None, None


def get_behavior_scores_for_students(
    students,
    exam,
    academic_year_level_id,
    *,
    include_annual=True,
):
    """Project the selected-exam Behavior scores for a whole class in batches.

    This keeps the same session selection and scoring rules as the individual
    report while avoiding a full report (and its per-student ledger queries)
    for every student in a Top 10 request. Analytics can disable the annual
    projection because it only needs the selected session score/maximum.
    """
    students = list(students or [])
    summary_by_student = {
        student.id: {
            "has_reports": False,
            "session_score": Decimal("0"),
            "session_maximum": Decimal("0"),
            "report_session_score": Decimal("0"),
            "report_session_maximum": Decimal("0"),
            "by_configuration": {},
        }
        for student in students
    }
    if not students or not exam or not exam.academic_year_id or not academic_year_level_id:
        return summary_by_student

    analytics_scope_cache = None
    cached_analytics_scope = None
    if not include_annual:
        analytics_scope_cache = _request_cache("_behavior_analytics_scope_cache")
        cache_key = (
            int(exam.academic_year_id),
            int(academic_year_level_id),
            tuple(sorted(summary_by_student)),
        )
        cached_analytics_scope = (
            analytics_scope_cache.get(cache_key)
            if analytics_scope_cache is not None else None
        )

    # Resolve critical badges once for the whole roster instead of once per
    # student when the class list or its PDF is generated.
    from .services import critical_subject_badges

    if include_annual:
        try:
            critical_badges = critical_subject_badges(exam, academic_year_level_id)
        except PromotionValidationError:
            critical_badges = {}
    else:
        # Analytics only consumes session totals. Avoid loading promotion
        # metadata and badge relationships that belong to detailed reports.
        critical_badges = {}

    if cached_analytics_scope is not None:
        enrollments = cached_analytics_scope["enrollments"]
    else:
        enrollments = (
            StudentEnrollment.query
            .options(
                joinedload(StudentEnrollment.academic_year_level),
                joinedload(StudentEnrollment.academic_year_class),
            )
            .filter(
                StudentEnrollment.student_id.in_(summary_by_student),
                StudentEnrollment.academic_year_id == exam.academic_year_id,
                StudentEnrollment.academic_year_level_id == academic_year_level_id,
                StudentEnrollment.status.in_(("active", "completed")),
            )
            .all()
        )
    if not enrollments:
        return summary_by_student

    enrollment_ids = [enrollment.id for enrollment in enrollments]
    if cached_analytics_scope is not None:
        configurations = cached_analytics_scope["configurations"]
    else:
        configurations = (
            BehaviorConfiguration.query
            .options(
                joinedload(BehaviorConfiguration.academic_year_level),
                selectinload(BehaviorConfiguration.academic_year_levels),
                selectinload(BehaviorConfiguration.sessions).joinedload(BehaviorSession.exam),
                selectinload(BehaviorConfiguration.sessions).joinedload(BehaviorSession.exam_type),
            )
            .join(
                AcademicYearSubject,
                AcademicYearSubject.id == BehaviorConfiguration.academic_year_subject_id,
            )
            .filter(
                BehaviorConfiguration.academic_year_id == exam.academic_year_id,
                or_(
                    BehaviorConfiguration.academic_year_levels.any(
                        BehaviorConfigurationLevel.academic_year_level_id == academic_year_level_id
                    ),
                    and_(
                        ~BehaviorConfiguration.academic_year_levels.any(),
                        BehaviorConfiguration.academic_year_level_id == academic_year_level_id,
                    ),
                ),
                AcademicYearSubject.subject_kind == "behavior",
                AcademicYearSubject.is_active.is_(True),
            )
            .order_by(BehaviorConfiguration.id.asc())
            .all()
        )

    prepared_configurations = []
    for configuration in configurations:
        try:
            validate_behavior_configuration(configuration)
            selected_session, _selection_error = _selected_session_for_exam(configuration, exam)
        except BehaviorValidationError:
            continue

        if selected_session is None:
            # The individual report still emits an unavailable/invalid report
            # for every valid enrollment when no unique session is available.
            for enrollment in enrollments:
                summary_by_student[enrollment.student_id]["has_reports"] = True
            continue

        prepared_configurations.append((configuration, selected_session))

    # Fetch the complete roster ledger in two queries, regardless of how many
    # Behavior configurations the year contains.  The previous loop repeated
    # one event query and one attendance query for every configuration, which
    # made class ranks and result PDFs slow as Behavior subjects increased.
    if cached_analytics_scope is not None:
        events_by_configuration = cached_analytics_scope["events"]
        attendance_by_configuration = cached_analytics_scope["attendance"]
    else:
        # The selected exam changes the session projection, not the roster
        # ledger. Cache the complete year/level ledger so the trend can reuse
        # these reads for every exam in the same request.
        configuration_ids = [configuration.id for configuration in configurations]
        events_by_configuration = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
        attendance_by_configuration = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
        if configuration_ids:
            for event in (
                BehaviorEvent.query
                .filter(
                    BehaviorEvent.behavior_configuration_id.in_(configuration_ids),
                    BehaviorEvent.student_enrollment_id.in_(enrollment_ids),
                    BehaviorEvent.status == "active",
                )
                .order_by(BehaviorEvent.occurred_at.asc(), BehaviorEvent.id.asc())
                .all()
            ):
                events_by_configuration[event.behavior_configuration_id][event.student_enrollment_id][event.behavior_session_id].append(event)
            for record in (
                BehaviorAttendanceRecord.query
                .filter(
                    BehaviorAttendanceRecord.behavior_configuration_id.in_(configuration_ids),
                    BehaviorAttendanceRecord.student_enrollment_id.in_(enrollment_ids),
                    BehaviorAttendanceRecord.status == "active",
                )
                .order_by(
                    BehaviorAttendanceRecord.attendance_date.asc(),
                    BehaviorAttendanceRecord.id.asc(),
                )
                .all()
            ):
                attendance_by_configuration[record.behavior_configuration_id][record.student_enrollment_id][record.behavior_session_id].append(record)
        if analytics_scope_cache is not None:
            analytics_scope_cache[cache_key] = {
                "enrollments": enrollments,
                "configurations": configurations,
                "events": events_by_configuration,
                "attendance": attendance_by_configuration,
            }

    if not include_annual:
        # The analytics route needs only session score/max values. Calculate
        # them from the two already-batched ledgers instead of rebuilding the
        # full report projection for every student and every trend exam.
        for configuration, selected_session in prepared_configurations:
            try:
                # Validate the immutable allocation contract once per session.
                _compact_session_score(configuration, selected_session, (), ())
            except BehaviorValidationError:
                continue

            events_by_enrollment = events_by_configuration.get(configuration.id, {})
            attendance_by_enrollment = attendance_by_configuration.get(configuration.id, {})
            for enrollment in enrollments:
                try:
                    final_score, maximum_score = _compact_session_score(
                        configuration,
                        selected_session,
                        events_by_enrollment.get(enrollment.id, {}).get(selected_session.id, ()),
                        attendance_by_enrollment.get(enrollment.id, {}).get(selected_session.id, ()),
                    )
                except BehaviorValidationError:
                    continue

                student_summary = summary_by_student[enrollment.student_id]
                configuration_summary = student_summary["by_configuration"].setdefault(
                    configuration.id,
                    {
                        "configuration_id": configuration.id,
                        "subject_name": "Anshax iyo Xaadir",
                        "has_reports": False,
                        "scored": False,
                        "incomplete": False,
                        "score": Decimal("0"),
                        "maximum": Decimal("0"),
                        "session_score": None,
                        "session_maximum": None,
                        "annual_maximum": None,
                        "grade_point": 0.0,
                        "critical_badge": None,
                        "passed": False,
                    },
                )
                student_summary["has_reports"] = True
                configuration_summary["has_reports"] = True
                configuration_summary["session_score"] = (
                    float(final_score) if final_score is not None else None
                )
                configuration_summary["session_maximum"] = float(maximum_score)
                if final_score is None:
                    configuration_summary["incomplete"] = True
                else:
                    final_score = Decimal(str(final_score))
                    configuration_summary["scored"] = True
                    configuration_summary["score"] += final_score
                    configuration_summary["maximum"] += maximum_score
                    student_summary["session_score"] += final_score
                    student_summary["session_maximum"] += maximum_score
                    student_summary["report_session_score"] += final_score
                    student_summary["report_session_maximum"] += maximum_score
        return summary_by_student

    for configuration, selected_session in prepared_configurations:

        events_by_enrollment = events_by_configuration.get(configuration.id, {})
        attendance_by_enrollment = attendance_by_configuration.get(configuration.id, {})

        for enrollment in enrollments:
            student_summary = summary_by_student[enrollment.student_id]
            configuration_summary = student_summary["by_configuration"].setdefault(
                configuration.id,
                {
                    "configuration_id": configuration.id,
                    "subject_name": getattr(configuration.behavior_subject, "name", "Anshax iyo Xaadir")
                    or "Anshax iyo Xaadir",
                    "has_reports": False,
                    "scored": False,
                    "incomplete": False,
                    "score": Decimal("0"),
                    "maximum": Decimal("0"),
                    "session_score": None,
                    "session_maximum": None,
                    "annual_maximum": None,
                    "grade_point": 0.0,
                    "critical_badge": critical_badges.get(
                        f"behavior:{configuration.academic_year_subject_id}"
                    ),
                    "passed": False,
                },
            )
            student_events = {
                session.id: events_by_enrollment.get(enrollment.id, {}).get(session.id, [])
                for session in configuration.sessions
            }
            student_attendance = {
                session.id: attendance_by_enrollment.get(enrollment.id, {}).get(session.id, [])
                for session in configuration.sessions
            }
            try:
                score = calculate_session_score(
                    configuration,
                    selected_session,
                    enrollment,
                    behavior_events=student_events.get(selected_session.id, []),
                    attendance_records=student_attendance.get(selected_session.id, []),
                )
                # Preserve the individual report's validity behavior: it omits
                # this configuration if an unrelated active session makes its
                # annual projection invalid.
                annual = (
                    calculate_annual_behavior_score(
                        configuration,
                        enrollment,
                        behavior_events_by_session=student_events,
                        attendance_records_by_session=student_attendance,
                    )
                    if include_annual
                    else {}
                )
            except BehaviorValidationError:
                continue
            student_summary["has_reports"] = True
            configuration_summary["has_reports"] = True
            final_score = score.get("final_score")
            maximum_score = Decimal(str(score.get("maximum_score") or 0))
            # Keep the historical summary fields unchanged for existing roster
            # consumers. The report-specific fields exclude incomplete scores
            # so an unfinished behavior/attendance record is not treated as a
            # zero-score denominator in the analytics PDF.
            student_summary["session_score"] += Decimal(str(final_score or 0))
            student_summary["session_maximum"] += maximum_score
            configuration_summary["session_score"] = (
                float(final_score) if final_score is not None else None
            )
            configuration_summary["session_maximum"] = float(maximum_score)
            configuration_summary["annual_maximum"] = float(
                annual.get("total_maximum") or 0
            )
            if final_score is None:
                configuration_summary["incomplete"] = True
            else:
                final_score = Decimal(str(final_score))
                configuration_summary["scored"] = True
                configuration_summary["score"] += final_score
                configuration_summary["maximum"] += maximum_score
                grade = behavior_grade_for_score(selected_session, final_score)
                configuration_summary["grade_point"] = float(
                    grade.get("grade_point") or 0
                )
                configuration_summary["passed"] = bool(grade.get("is_pass"))
                student_summary["report_session_score"] += final_score
                student_summary["report_session_maximum"] += maximum_score

    return summary_by_student


def _event_response_payload(event):
    """Expose the immutable response snapshot without trusting live config."""
    payload = {}
    try:
        payload = json.loads(event.response_snapshot or "{}")
    except (TypeError, ValueError):
        payload = {}
    return {
        "response_type": event.response_type_snapshot or payload.get("response_type") or "short_answer",
        "response": event.response_display_snapshot or payload.get("text") or "",
        "selected_options": payload.get("selected_options") or [],
        "rating": event.response_rating if event.response_rating is not None else payload.get("rating"),
        "rating_scale": event.response_rating_scale if event.response_rating_scale is not None else payload.get("rating_scale"),
        "action_response": event.response_text or payload.get("text") or "",
        "official_note": event.notes or "",
        "response_points": _number(event.response_points if event.response_points is not None else event.points_applied),
        "subcategory_name": event.subcategory_name_snapshot or "",
    }


_ATTENDANCE_STATUS_LABELS = {
    "present": "Joogid",
    "late": "Daahid",
    "absent": "Maqnaansho",
    "excused": "Cudurdaar",
    "official_leave": "Fasaxid Rasmi ah",
    "school_closure": "Maalin Dugsi Xiran",
}


def _attendance_record_payload(record):
    """Expose the saved attendance evidence without recalculating a score."""
    status_key = (record.status_key_snapshot or "").strip().lower().replace("-", "_").replace(" ", "_")
    return {
        "id": record.id,
        "attendance_date": record.attendance_date.isoformat() if record.attendance_date else None,
        "status_key": status_key,
        "school_closure_id": getattr(record, "behavior_attendance_closure_id", None),
        "status_label": record.status_label_snapshot or _ATTENDANCE_STATUS_LABELS.get(status_key, status_key),
        "arrival_time": record.arrival_time.isoformat() if record.arrival_time else None,
        "attendance_time": record.attendance_time.isoformat() if record.attendance_time else None,
        "late_by_minutes": record.late_by_minutes,
        "polarity": record.polarity,
        "points": _number(record.points_applied),
        "note": record.note or "",
    }


def build_behavior_report_categories(events):
    """Build ordered Category -> Sub-category -> event row groups.

    The report must preserve the first-seen order supplied by the canonical
    projection while consolidating every unique sub-category into one visual
    group. Event rows remain in their original order inside each group.
    """
    categories = []
    category_map = {}
    for event in events or []:
        category_id = event.get("category_id")
        category_name = (event.get("category_name") or "Behavior").strip() or "Behavior"
        category_key = ("id", category_id) if category_id is not None else ("name", category_name)
        category = category_map.get(category_key)
        if category is None:
            category = {
                "id": category_id,
                "name": category_name,
                "polarity": event.get("polarity") or "positive",
                "events": [],
                "subgroups": [],
                # Kept for compatibility with existing report consumers.
                "subcategories": [],
                "_subgroup_map": {},
                "total": Decimal("0"),
            }
            category_map[category_key] = category
            categories.append(category)

        category["events"].append(event)
        subcategory_name = (event.get("subcategory_name") or "").strip() or None
        if subcategory_name and subcategory_name not in category["subcategories"]:
            category["subcategories"].append(subcategory_name)

        subcategory_id = event.get("subcategory_id")
        subgroup_key = (
            ("id", subcategory_id)
            if subcategory_id is not None
            else ("name", subcategory_name) if subcategory_name else ("none",)
        )
        current_group = category["_subgroup_map"].get(subgroup_key)
        if current_group is None:
            current_group = {
                "id": subcategory_id,
                "name": subcategory_name,
                "events": [],
            }
            category["_subgroup_map"][subgroup_key] = current_group
            category["subgroups"].append(current_group)
        current_group["events"].append(event)

        amount = Decimal(str(event.get("points") or 0))
        category["total"] += amount if event.get("polarity") == "positive" else -amount

    for category in categories:
        category["polarity"] = "positive" if category["total"] >= 0 else "negative"
        category.pop("_subgroup_map", None)
    return categories


def serialize_behavior_reports(reports):
    """Convert the normalized projection to JSON-safe numeric values."""
    def serialize_value(value):
        if isinstance(value, dict):
            return {key: serialize_value(item) for key, item in value.items()}
        if isinstance(value, list):
            return [serialize_value(item) for item in value]
        if isinstance(value, Decimal):
            return float(value)
        return value

    def serialize_attendance(value):
        return serialize_value(dict(value or {}))

    serialized = []
    for report in reports or []:
        item = dict(report)
        for key in (
            "annual_score",
            "annual_maximum",
            "annual_total_score",
            "annual_total_maximum",
            "annual_percentage",
            "percentage",
            "session_score",
            "session_maximum",
            "base_score",
            "positive_points",
            "negative_points",
            "behavior_score",
            "behavior_positive_points",
            "behavior_negative_points",
            "behavior_positive_capacity",
            "behavior_negative_capacity",
            "attendance_score",
            "attendance_positive_points",
            "attendance_negative_points",
            "behavior_allocation",
            "attendance_allocation",
        ):
            item[key] = (
                float(report[key])
                if report.get(key) is not None
                else None
            )
        item["annual_session_count"] = int(report.get("annual_session_count") or 0)
        item["events"] = []
        for event in report.get("events", []):
            event_item = dict(event, points=float(event["points"]))
            if event_item.get("response_points") is not None:
                event_item["response_points"] = float(event_item["response_points"])
            item["events"].append(event_item)
        item["session_results"] = []
        for session in report.get("session_results", []):
            session_item = dict(session)
            session_item["attendance"] = serialize_attendance(session.get("attendance"))
            session_item["attendance_records"] = serialize_value(session.get("attendance_records"))
            session_item["ledger"] = serialize_value(session.get("ledger"))
            for key in (
                "maximum_score",
                "final_score",
                "percentage",
                "base_score",
                "positive_points",
                "negative_points",
                "behavior_score",
                "behavior_positive_points",
                "behavior_negative_points",
                "behavior_positive_capacity",
                "behavior_negative_capacity",
                "attendance_score",
                "attendance_positive_points",
                "attendance_negative_points",
                "behavior_allocation",
                "attendance_allocation",
            ):
                session_item[key] = (
                    float(session[key])
                    if session.get(key) is not None
                    else None
                )
            session_item["events"] = []
            for event in session.get("events", []):
                event_item = dict(event, points=float(event["points"]))
                if event_item.get("response_points") is not None:
                    event_item["response_points"] = float(event_item["response_points"])
                session_item["events"].append(event_item)
            item["session_results"].append(session_item)
        item["ledger"] = serialize_value(report.get("ledger"))
        item["current_sessions"] = [
            next(
                session_item
                for session_item in item["session_results"]
                if session_item["id"] == session["id"]
            )
            for session in report.get("current_sessions", [])
        ]
        serialized.append(item)
    return serialized


def get_behavior_report_data(student, exam, *, placement=None):
    """Return normalized Behavior reports for one student and selected exam.

    The function returns one item per active Behavior configuration in the
    student's exact academic-year/level scope.  Each item contains only the
    session mapped to the selected exam.  Annual allocation completeness is an
    administrative validation concern and never prevents a valid individual
    session from appearing in a result report.
    """
    if not student or not exam or not exam.academic_year_id:
        return []

    report_cache = _request_cache("_behavior_report_cache")
    cache_key = (student.id, exam.id) if report_cache is not None else None
    if report_cache is not None and cache_key in report_cache:
        return report_cache[cache_key]

    placement = placement or resolve_student_academic_context(student, exam.academic_year_id)
    if not placement:
        return []
    year_level_id = placement.get("academic_year_level_id")
    enrollment = placement.get("enrollment")
    if not year_level_id or not enrollment:
        return []
    if enrollment.status not in {"active", "completed"}:
        return []

    configuration_cache = _request_cache("_behavior_configuration_cache")
    configuration_key = (exam.academic_year_id, year_level_id) if configuration_cache is not None else None

    if configuration_cache is not None and configuration_key in configuration_cache:
        configurations = configuration_cache[configuration_key]
    else:
        configurations = (
            BehaviorConfiguration.query
            .options(
                joinedload(BehaviorConfiguration.academic_year_level),
                contains_eager(BehaviorConfiguration.behavior_subject),
                selectinload(BehaviorConfiguration.sessions).joinedload(BehaviorSession.exam),
                selectinload(BehaviorConfiguration.sessions).joinedload(BehaviorSession.exam_type),
            )
            .join(
                AcademicYearSubject,
                AcademicYearSubject.id == BehaviorConfiguration.academic_year_subject_id,
            )
            .filter(
                BehaviorConfiguration.academic_year_id == exam.academic_year_id,
                or_(
                    BehaviorConfiguration.academic_year_levels.any(
                        BehaviorConfigurationLevel.academic_year_level_id == year_level_id
                    ),
                    and_(
                        ~BehaviorConfiguration.academic_year_levels.any(),
                        BehaviorConfiguration.academic_year_level_id == year_level_id,
                    ),
                ),
                AcademicYearSubject.subject_kind == "behavior",
                AcademicYearSubject.is_active.is_(True),
            )
            .order_by(BehaviorConfiguration.id.asc())
            .all()
        )
        if configuration_cache is not None:
            configuration_cache[configuration_key] = configurations

    # Critical status is resolved through the same exact Year + Level + Exam
    # rule used by ordinary result rows. Behavior uses a namespaced key because
    # its AcademicYearSubject ID is not a legacy Subject ID.
    from .services import critical_subject_badges

    critical_cache = _request_cache("_behavior_critical_badges_cache")
    critical_key = (exam.id, year_level_id) if critical_cache is not None else None

    if critical_cache is not None and critical_key in critical_cache:
        critical_badges = critical_cache[critical_key]
    else:
        try:
            critical_badges = critical_subject_badges(exam, year_level_id)
        except PromotionValidationError:
            # Legacy ExamType-backed Behavior sessions do not have a Results Exam
            # scope. Their report remains valid; only the optional critical badge
            # lookup is unavailable for that compatibility path.
            critical_badges = {}
        if critical_cache is not None:
            critical_cache[critical_key] = critical_badges

    # Load the student's complete behavior ledger once for the selected year
    # and level.  The old loop queried events and attendance separately for
    # every behavior configuration, making portal result pages grow by two
    # queries per configured behavior subject.
    configuration_ids = [configuration.id for configuration in configurations]
    events_by_configuration = defaultdict(lambda: defaultdict(list))
    attendance_by_configuration = defaultdict(lambda: defaultdict(list))
    if configuration_ids:
        for event in (
            BehaviorEvent.query
            .options(joinedload(BehaviorEvent.action))
            .filter(
                BehaviorEvent.behavior_configuration_id.in_(configuration_ids),
                BehaviorEvent.student_enrollment_id == enrollment.id,
                BehaviorEvent.status == "active",
            )
            .order_by(BehaviorEvent.occurred_at.asc(), BehaviorEvent.id.asc())
            .all()
        ):
            events_by_configuration[event.behavior_configuration_id][event.behavior_session_id].append(event)
        for record in (
            BehaviorAttendanceRecord.query
            .filter(
                BehaviorAttendanceRecord.behavior_configuration_id.in_(configuration_ids),
                BehaviorAttendanceRecord.student_enrollment_id == enrollment.id,
                BehaviorAttendanceRecord.status == "active",
            )
            .order_by(
                BehaviorAttendanceRecord.attendance_date.asc(),
                BehaviorAttendanceRecord.id.asc(),
            )
            .all()
        ):
            attendance_by_configuration[record.behavior_configuration_id][record.behavior_session_id].append(record)

    reports = []
    for configuration in configurations:
        try:
            validate_behavior_configuration(configuration)
            selected_session, selection_error = _selected_session_for_exam(configuration, exam)
        except BehaviorValidationError:
            # A stale or inconsistent configuration must not leak into a
            # report.  The admin configuration page remains responsible for
            # showing and correcting that invalid state.
            continue

        base_report = {
            "configuration_id": configuration.id,
            "subject_id": configuration.academic_year_subject_id,
            "subject_name": configuration.behavior_subject.name,
            "academic_year_id": exam.academic_year_id,
            "academic_year_level_id": year_level_id,
            "available": bool(selected_session),
            "message": selection_error,
            "availability_status": "INVALID" if selection_error else "AVAILABLE" if selected_session else "UNAVAILABLE",
            "session_id": selected_session.id if selected_session else None,
            "session_label": selected_session.session_label if selected_session else None,
            "exam_name": _session_exam_name(selected_session) if selected_session else exam.name,
            "session_results": [],
            "current_sessions": [],
            "events": [],
            "annual_score": None,
            "annual_maximum": None,
            "annual_total_score": None,
            "annual_total_maximum": None,
            "annual_percentage": None,
            "annual_status": None,
            "annual_reason": None,
            "annual_session_count": 0,
            "percentage": None,
            "session_score": None,
            "session_maximum": None,
            "base_score": None,
            "positive_points": None,
            "negative_points": None,
            "behavior_score": None,
            "behavior_positive_points": None,
            "behavior_negative_points": None,
            "attendance_score": None,
            "attendance_positive_points": None,
            "attendance_negative_points": None,
            "grade": None,
            "grade_point": 0.0,
            "is_pass": None,
            "score_tone": "unavailable",
            "scoring_status": None,
            "scoring_reason": None,
            "critical_badge": critical_badges.get(
                f"behavior:{configuration.academic_year_subject_id}"
            ),
        }
        if not selected_session:
            if not selection_error:
                base_report["message"] = (
                    "Behavior assessment is not yet available for this examination."
                )
            reports.append(base_report)
            continue

        events_by_session = events_by_configuration.get(configuration.id, {})
        attendance_by_session = attendance_by_configuration.get(configuration.id, {})

        try:
            score = calculate_session_score(
                configuration,
                selected_session,
                enrollment,
                behavior_events=events_by_session.get(selected_session.id, []),
                attendance_records=attendance_by_session.get(selected_session.id, []),
            )
            annual = calculate_annual_behavior_score(
                configuration,
                enrollment,
                behavior_events_by_session=events_by_session,
                attendance_records_by_session=attendance_by_session,
            )
        except BehaviorValidationError:
            continue
        events = events_by_session.get(selected_session.id, [])
        attendance_rows = attendance_by_session.get(selected_session.id, [])
        attendance_points = attendance_points_projection(attendance_rows)
        attendance = {
            "total": len(attendance_rows),
            "present": sum(row.status_key_snapshot == "present" for row in attendance_rows),
            "late": sum(row.status_key_snapshot == "late" for row in attendance_rows),
            "absent": sum(row.status_key_snapshot == "absent" for row in attendance_rows),
            "excused": sum(row.status_key_snapshot == "excused" for row in attendance_rows),
            "official_leave": sum(row.status_key_snapshot == "official_leave" for row in attendance_rows),
            "school_closure": sum(row.status_key_snapshot == "school_closure" for row in attendance_rows),
            "points": _number(attendance_points["signed_total"]),
            "positive_points": _number(attendance_points["positive_points"]),
            "negative_points": _number(attendance_points["negative_points"]),
            # Attendance points are read from the same immutable row snapshots
            # used by the canonical session scorer.
            "earned_score": _number((score.get("attendance") or {}).get("attendance_score")),
            "allocation": _number((score.get("attendance") or {}).get("allocation")),
            "positive_applied": _number((score.get("attendance") or {}).get("positive_applied")),
            "negative_applied": _number((score.get("attendance") or {}).get("negative_applied")),
            "scoring_status": score.get("scoring_status", score.get("attendance_status")),
            "scoring_reason": score.get("attendance_reason") or score.get("behavior_reason"),
        }
        attendance_records = [_attendance_record_payload(row) for row in attendance_rows]
        event_rows = [
            {
                "id": event.id,
                "category_id": event.behavior_category_id,
                "category_name": event.category_name_snapshot,
                "subcategory_id": (
                    event.action.behavior_subcategory_id
                    if event.action is not None
                    else None
                ),
                "action_name": event.action_name_snapshot,
                "polarity": event.polarity,
                "points": _number(event.points_applied),
                "notes": event.notes or "",
                "occurred_at": event.occurred_at.isoformat() if event.occurred_at else None,
                **_event_response_payload(event),
            }
            for event in events
        ]
        session_result = {
            "id": selected_session.id,
            "session_label": selected_session.session_label,
            "exam_name": _session_exam_name(selected_session),
            "maximum_score": _number(score["maximum_score"]),
            "behavior_allocation": _number(score.get("behavior_allocation")),
            "attendance_allocation": _number(score.get("attendance_allocation")),
            "final_score": _number(score["final_score"]),
            "percentage": _number(score["percentage"]),
            "base_score": _number(score["base_score"]),
            "positive_points": _number(score["positive_applied_points"]),
            "negative_points": _number(score["negative_points"]),
            "behavior_score": _number(score.get("behavior_score")),
            "behavior_positive_points": _number(score.get("behavior_positive_points")),
            "behavior_negative_points": _number(score.get("behavior_negative_points")),
            "attendance_score": _number(score.get("attendance_score")),
            "attendance_positive_points": _number(score.get("attendance_positive_points")),
            "attendance_negative_points": _number(score.get("attendance_negative_points")),
            "event_count": score["event_count"],
            "behavior_status": score.get("behavior_status"),
            "behavior_reason": score.get("behavior_reason"),
            "attendance_status": score.get("attendance_status"),
            "attendance_reason": score.get("attendance_reason"),
            "scoring_status": score.get("scoring_status"),
            "scoring_reason": score.get("attendance_reason") or score.get("behavior_reason"),
            "is_current": True,
            "events": event_rows,
            "attendance": attendance,
            "attendance_records": attendance_records,
            "ledger": score.get("ledger"),
        }
        grade = (
            behavior_grade_for_score(selected_session, session_result["final_score"])
            if session_result["final_score"] is not None else None
        )
        session_result["grade"] = grade
        session_result["grade_point"] = grade.get("grade_point", 0.0) if grade else 0.0
        is_pass, score_tone = _raw_score_state(
            session_result["final_score"],
            session_result["maximum_score"],
            grade,
            legacy=session_result["attendance_allocation"] is None,
        )
        session_result["is_pass"] = is_pass
        session_result["score_tone"] = score_tone
        base_report.update(
            {
                # Compatibility aliases continue to describe the selected
                # exam session used by existing portal/report consumers.
                "annual_score": session_result["final_score"],
                "annual_maximum": session_result["maximum_score"],
                "annual_total_score": _number(annual.get("total_score")),
                "annual_total_maximum": _number(annual.get("total_maximum")),
                "annual_percentage": _number(annual.get("percentage")),
                "annual_status": annual.get("status"),
                "annual_reason": annual.get("reason"),
                "annual_session_count": len(annual.get("session_results", [])),
                "percentage": session_result["percentage"],
                "session_score": session_result["final_score"],
                "session_maximum": session_result["maximum_score"],
                "base_score": session_result["base_score"],
                "positive_points": session_result["positive_points"],
                "negative_points": session_result["negative_points"],
                "behavior_allocation": session_result["behavior_allocation"],
                "attendance_allocation": session_result["attendance_allocation"],
                "behavior_score": session_result["behavior_score"],
                "behavior_positive_points": session_result["behavior_positive_points"],
                "behavior_negative_points": session_result["behavior_negative_points"],
                "attendance_score": session_result["attendance_score"],
                "attendance_positive_points": session_result["attendance_positive_points"],
                "attendance_negative_points": session_result["attendance_negative_points"],
                "session_results": [session_result],
                "current_sessions": [session_result],
                "events": event_rows,
                "grade": grade,
                "grade_point": grade.get("grade_point", 0.0) if grade else 0.0,
                "is_pass": is_pass,
                "score_tone": score_tone,
                "behavior_status": score.get("behavior_status"),
                "behavior_reason": score.get("behavior_reason"),
                "scoring_status": score.get("scoring_status", score.get("attendance_status")),
                "scoring_reason": score.get("attendance_reason") or score.get("behavior_reason"),
                "ledger": score.get("ledger"),
            }
        )
        reports.append(base_report)
    if report_cache is not None and cache_key is not None:
        report_cache[cache_key] = reports
    return reports
