"""Small, auditable services for copying students into an SSN exam snapshot."""

import secrets
import re
import string
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation

from flask import g, has_request_context
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from . import db
from .enrollment_service import create_enrollment
from .models import AcademicYearClass, AcademicYearLevel, AcademicYearSubject, Exam, Student
from .ssn_exam_models import (
    SsnAdmissionCard,
    SsnCandidateCoreMap,
    SsnCandidateReferenceCode,
    SsnExamCandidate,
    SsnExamSubject,
    SsnExamSubjectCoreMap,
    SsnJointExam,
    SsnCoreIntegration,
    SsnOrganization,
    SsnSchool,
    SsnStudentIdHistory,
)


REFERENCE_CODE_ALPHABETS = {
    "letters": string.ascii_uppercase,
    "numbers": string.digits,
    "alphanumeric": string.ascii_uppercase + string.digits,
}


def default_ssn_exam_with_integration():
    """Return the most recently updated SSN exam that has a core bridge.

    SSN workspace links such as ID Cards and Seat Mixer may be opened from a
    general admin shortcut without an ``ssn_exam_id`` query parameter.  The
    workspace still needs one explicit, mapped exam scope; choosing the latest
    bridged exam keeps those shortcuts usable without widening the roster.
    """
    return (
        SsnJointExam.query
        .join(SsnCoreIntegration, SsnCoreIntegration.ssn_exam_id == SsnJointExam.id)
        .filter(SsnJointExam.status != "archived")
        .order_by(SsnJointExam.updated_at.desc(), SsnJointExam.id.desc())
        .first()
    )


def _ssn_request_cache(bucket):
    """Return a request-local cache for read-heavy SSN service lookups."""
    if not has_request_context():
        return None
    cache = getattr(g, "_ssn_exam_service_cache", None)
    if cache is None:
        cache = {}
        g._ssn_exam_service_cache = cache
    return cache.setdefault(bucket, {})


def ssn_subject_level_key(value):
    """Normalize a core level label into the two SSN result scopes."""
    normalized = " ".join(str(value or "").casefold().replace("-", " ").split())
    if any(token in normalized for token in ("dugsi sare", "secondary", "form 4", "form4")):
        return "secondary"
    if any(token in normalized for token in ("dugsi dhexe", "middle", "primary", "upper primary", "lower primary", "grade 8", "8aad", "8 aad", "8th")):
        return "middle"
    return None


def ssn_class_scope_key(value):
    """Normalize SSN class labels so equivalent labels share one scope."""
    normalized = " ".join(str(value or "").casefold().replace("-", " ").split())
    compact = re.sub(r"[^a-z0-9]+", "", normalized)
    if re.search(r"(?:form|f)\s*\.?\s*4\b", normalized) or "12aad" in compact or compact == "12":
        return "form4"
    if re.search(r"(?:grade|class|fasal)?\s*8\s*(?:aad|th|)?\b", normalized) or compact in {"8aad", "8th", "grade8", "class8", "8"}:
        return "grade8"
    return compact


def ssn_subject_core_mappings(exam_id):
    """Load an exam's subject-to-core bridges once per request."""
    cache = _ssn_request_cache("subject_core_mappings")
    if cache is not None and exam_id in cache:
        return cache[exam_id]
    mappings = (
        SsnExamSubjectCoreMap.query
        .join(SsnExamSubject, SsnExamSubject.id == SsnExamSubjectCoreMap.ssn_subject_id)
        .filter(SsnExamSubject.exam_id == exam_id)
        .options(
            joinedload(SsnExamSubjectCoreMap.core_year_subject)
            .joinedload(AcademicYearSubject.academic_year_level),
        )
        .all()
    )
    if cache is not None:
        cache[exam_id] = mappings
    return mappings


def ssn_subject_level_groups(exam_id, subjects=None):
    """Group isolated SSN subjects by the linked core academic level.

    The grouping is based on stable ``AcademicYearSubject`` mappings, never on
    a subject name. A subject offered at both levels appears in both groups.
    Unmapped/manual subjects are kept separate so they cannot silently appear
    in a student's result-entry list.
    """
    explicit_subjects = subjects is not None
    cache = _ssn_request_cache("subject_level_groups")
    if not explicit_subjects and cache is not None and exam_id in cache:
        return cache[exam_id]
    subjects = list(subjects) if explicit_subjects else (
        SsnExamSubject.query
        .filter_by(exam_id=exam_id, is_active=True)
        .order_by(SsnExamSubject.sort_order.asc(), SsnExamSubject.name.asc())
        .all()
    )
    cache_key = (exam_id, tuple(subject.id for subject in subjects)) if explicit_subjects else exam_id
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    subject_ids = {subject.id for subject in subjects}
    mappings = [
        mapping for mapping in ssn_subject_core_mappings(exam_id)
        if mapping.ssn_subject_id in subject_ids
    ]
    level_keys_by_subject = {}
    for mapping in mappings:
        level = getattr(mapping.core_year_subject, "academic_year_level", None)
        key = ssn_subject_level_key(
            " ".join(
                str(value or "")
                for value in (
                    getattr(level, "name", None),
                    getattr(level, "school_stage", None),
                )
            )
        )
        if key:
            level_keys_by_subject.setdefault(mapping.ssn_subject_id, set()).add(key)

    groups = {"secondary": [], "middle": [], "unmapped": []}
    for subject in subjects:
        keys = level_keys_by_subject.get(subject.id, set())
        added = False
        for key in ("secondary", "middle"):
            if key in keys:
                groups[key].append(subject)
                added = True
        if not added:
            groups["unmapped"].append(subject)
    if cache is not None:
        cache[cache_key] = groups
    return groups


def ssn_subjects_for_level(exam_id, level_label):
    """Return only active subjects mapped to the candidate's SSN level."""
    key = ssn_subject_level_key(level_label)
    if not key:
        return []
    return ssn_subject_level_groups(exam_id).get(key, [])


def ssn_core_exam_id(ssn_exam_id):
    """Return the central Results Hub exam connected to an SSN exam.

    SSN deliberately keeps its candidate/result rows isolated.  Grade rules
    are the exception: the central Grade Management page is the single source
    of truth, so this small bridge is used by every SSN result consumer.
    """
    if not ssn_exam_id:
        return None
    cache = _ssn_request_cache("core_exam_id")
    if cache is not None and ssn_exam_id in cache:
        return cache[ssn_exam_id]
    integration = SsnCoreIntegration.query.filter_by(ssn_exam_id=ssn_exam_id).first()
    value = integration.core_exam_id if integration else None
    if cache is not None:
        cache[ssn_exam_id] = value
    return value


def ssn_core_level_id(ssn_exam_id, level_label=None, subject_id=None):
    """Resolve the exact core academic level for an SSN candidate.

    The linked core exam can contain both SSN scopes.  Looking up a marking
    configuration by exam alone therefore gives the wrong full mark whenever
    Form 4 and 8aad have different configurations.  Subject mappings are the
    stable bridge because they already carry the year-level identity.
    """
    level_key = ssn_subject_level_key(level_label)
    cache = _ssn_request_cache("core_level_id")
    cache_key = (ssn_exam_id, level_key, subject_id)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    # A review/detail page can resolve the same exam mapping many times while
    # calculating subject maxima. Load the isolated SSN mapping table once per
    # request and answer all subsequent subject/level lookups in memory.
    mapping_cache = _ssn_request_cache("core_level_mapping_index")
    index = mapping_cache.get(ssn_exam_id) if mapping_cache is not None else None
    if index is None:
        by_subject_scope = {}
        by_subject = {}
        all_matches = []
        for mapping in ssn_subject_core_mappings(ssn_exam_id):
            level = getattr(mapping.core_year_subject, "academic_year_level", None)
            key = ssn_subject_level_key(
                " ".join(
                    str(value or "")
                    for value in (getattr(level, "name", None), getattr(level, "school_stage", None))
                )
            )
            if not key or not level:
                continue
            level_id = level.id
            by_subject_scope.setdefault((mapping.ssn_subject_id, key), []).append(level_id)
            by_subject.setdefault(mapping.ssn_subject_id, []).append(level_id)
            all_matches.append((key, level_id))
        index = {
            "by_subject_scope": by_subject_scope,
            "by_subject": by_subject,
            "all": all_matches,
        }
        if mapping_cache is not None:
            mapping_cache[ssn_exam_id] = index

    if subject_id:
        matches = (
            index["by_subject_scope"].get((subject_id, level_key), [])
            if level_key
            else index["by_subject"].get(subject_id, [])
        )
    else:
        matches = [level_id for key, level_id in index["all"] if not level_key or key == level_key]
    if level_key:
        value = matches[0] if matches else None
        if cache is not None:
            cache[cache_key] = value
        return value
    unique_level_ids = list(dict.fromkeys(matches))
    value = unique_level_ids[0] if len(unique_level_ids) == 1 else None
    if cache is not None:
        cache[cache_key] = value
    return value


def ssn_marking_configuration(ssn_exam_id, level_label=None, subject_id=None):
    """Return the Grade Management configuration for one SSN level."""
    cache = _ssn_request_cache("marking_configuration")
    cache_key = (ssn_exam_id, ssn_subject_level_key(level_label), subject_id)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    core_exam_id = ssn_core_exam_id(ssn_exam_id)
    if not core_exam_id:
        return None
    core_exam = db.session.get(Exam, core_exam_id)
    core_level_id = ssn_core_level_id(ssn_exam_id, level_label, subject_id=subject_id)
    if not core_exam or not core_level_id:
        return None
    from .services import get_exam_marking_configuration

    value = get_exam_marking_configuration(core_exam, academic_year_level_id=core_level_id)
    if cache is not None:
        cache[cache_key] = value
    return value


def ssn_subject_max_score(ssn_exam_id, subject, level_label=None, *, subject_id=None):
    """Return the SSN entry maximum from Grade Management, with safe fallback.

    ``SsnExamSubject.max_score`` remains a snapshot for compatibility and for
    historical papers.  New SSN entry surfaces use the exact core
    exam/level configuration when one exists; this keeps the SSN page and the
    Grade Management page on one live source without rewriting old results.
    """
    fallback = getattr(subject, "max_score", None) if subject is not None else None
    try:
        fallback = Decimal(str(fallback or "100"))
    except (InvalidOperation, TypeError, ValueError):
        fallback = Decimal("100")
    configuration = ssn_marking_configuration(
        ssn_exam_id,
        level_label,
        subject_id=subject_id or getattr(subject, "id", None),
    )
    if configuration and configuration.default_full_marks is not None:
        try:
            configured = Decimal(str(configuration.default_full_marks))
            if configured.is_finite() and configured > 0:
                return configured
        except (InvalidOperation, TypeError, ValueError):
            pass
    return fallback


def ssn_score_for_core(points, source_max_score, core_max_score):
    """Convert an SSN raw mark to the linked core exam's raw maximum."""
    try:
        source_max = Decimal(str(source_max_score))
        core_max = Decimal(str(core_max_score))
        value = Decimal(str(points or 0))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("SSN natiijadan max score sax ah ma leh.")
    if not source_max.is_finite() or not core_max.is_finite() or source_max <= 0 or core_max <= 0:
        raise ValueError("SSN natiijadan max score sax ah ma leh.")
    if not value.is_finite():
        raise ValueError("SSN natiijada dhibcaheedu sax ma aha.")
    return (value / source_max * core_max).quantize(Decimal("0.01"))


def ssn_parse_score_input(raw_value, max_score):
    """Parse an SSN mark, including the two-decimal keypad shortcut.

    A marker may type ``4567`` for ``45.67`` or ``898`` for ``8.98``. The
    shortcut is used only when the direct integer is above the configured
    maximum; normal values such as ``45`` and ``100`` remain unchanged.
    """
    raw = str(raw_value or "").strip().replace(",", ".")
    if not raw or not re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return None, "invalid"
    try:
        maximum = Decimal(str(max_score))
        value = Decimal(raw)
    except (InvalidOperation, TypeError, ValueError):
        return None, "invalid"
    if not maximum.is_finite() or maximum <= 0 or not value.is_finite() or value < 0:
        return None, "invalid"

    max_integer_digits = len(str(int(maximum)))
    if (
        "." not in raw
        and value > maximum
        and len(raw) > max_integer_digits
        and not raw.endswith("00")
    ):
        shortcut = Decimal(f"{raw[:-2]}.{raw[-2:]}")
        if shortcut <= maximum:
            value = shortcut

    if value > maximum:
        return None, "over_max"
    try:
        normalized = value.quantize(Decimal("0.01"))
    except InvalidOperation:
        return None, "invalid"
    if value != normalized:
        return None, "precision"
    return normalized, None


def ssn_rescale_score(points, source_max_score, target_max_score):
    """Display an older SSN mark on the currently configured maximum.

    SSN results keep the maximum that was active when they were saved. When
    Grade Management changes that maximum, entry pages still need to show the
    same percentage on the new scale instead of exposing an old ``/100``
    value in a ``/10`` field.
    """
    try:
        value = Decimal(str(points))
        source_max = Decimal(str(source_max_score))
        target_max = Decimal(str(target_max_score))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not all(item.is_finite() for item in (value, source_max, target_max)):
        return None
    if source_max <= 0 or target_max <= 0 or value < 0:
        return None
    return (value / source_max * target_max).quantize(Decimal("0.01"))


def ssn_grade_details(ssn_exam_id, points, max_score, level_label=None):
    """Resolve an SSN mark through the central Grade Management scale.

    SSN subjects can have a raw maximum other than 100.  Grade scales are
    configured in the main system and are evaluated in percentage space, so
    the raw SSN mark is normalized before the shared resolver is called.
    """
    try:
        raw_points = Decimal(str(points))
        raw_max = Decimal(str(max_score))
    except (InvalidOperation, TypeError, ValueError):
        return {"percentage": None, "grade": None}
    if not raw_points.is_finite() or not raw_max.is_finite() or raw_max <= 0:
        return {"percentage": None, "grade": None}

    percentage = (raw_points / raw_max * Decimal("100")).quantize(Decimal("0.01"))
    from .services import grade_for, grade_for_from_cache, load_grade_scale_cache

    core_exam_id = ssn_core_exam_id(ssn_exam_id)
    configuration = ssn_marking_configuration(ssn_exam_id, level_label)
    cache = load_grade_scale_cache(
        core_exam_id,
        full_marks=configuration.default_full_marks if configuration else None,
    ) if core_exam_id else None
    grade = (
        grade_for_from_cache(percentage, cache)
        if cache is not None
        else grade_for(percentage, exam_id=core_exam_id)
    )

    return {
        "percentage": float(percentage),
        "grade": grade,
    }


def ssn_grade_scale_rows(ssn_exam_id, level_label=None):
    """Return the active central scale in percentage space for SSN live UI."""
    from .services import load_grade_scale_cache

    configuration = ssn_marking_configuration(ssn_exam_id, level_label)
    cache = load_grade_scale_cache(
        ssn_core_exam_id(ssn_exam_id),
        full_marks=configuration.default_full_marks if configuration else None,
    )
    rows = cache.get("exam") or cache.get("global") or cache.get("fallback") or []
    return [
        {
            "min_score": float(row["min_score"]),
            "max_score": float(row["max_score"]),
            **row["payload"],
        }
        for row in rows
    ]


def _reference_code_config(organization=None):
    """Return the SSN-wide sticker code rules with safe legacy defaults."""
    constant = (getattr(organization, "reference_code_constant", None) or "SSN").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{1,20}", constant):
        constant = "SSN"
    separator = getattr(organization, "reference_code_separator", "-")
    if separator not in {"", "-", "/"}:
        separator = "-"
    mode = getattr(organization, "reference_code_mode", "alphanumeric") or "alphanumeric"
    if mode not in REFERENCE_CODE_ALPHABETS:
        mode = "alphanumeric"
    try:
        length = int(getattr(organization, "reference_code_length", 4) or 4)
    except (TypeError, ValueError):
        length = 4
    length = min(max(length, 4), 20)
    return {
        "constant": constant,
        "separator": separator,
        "mode": mode,
        "length": length,
        "alphabet": REFERENCE_CODE_ALPHABETS[mode],
    }


def _reference_code_matches_config(value, organization=None):
    """Validate a newly entered code against the SSN-wide generator rules."""
    config = _reference_code_config(organization)
    prefix = f"{config['constant']}{config['separator']}"
    if not value.startswith(prefix):
        return False
    body = value[len(prefix):]
    return len(body) == config["length"] and all(character in config["alphabet"] for character in body)


def _new_candidate_code(exam_id):
    exam = db.session.get(SsnJointExam, exam_id)
    config = _reference_code_config(exam.organization if exam else None)
    prefix = f"{config['constant']}{config['separator']}"
    # Include rows that are still pending in this transaction. Imports create
    # several candidates before the outer commit, so a database-only check is
    # not enough to guarantee one code per candidate.
    pending_candidate_codes = {
        (item.candidate_code or "").strip().upper()
        for item in db.session.new
        if isinstance(item, SsnExamCandidate) and item.candidate_code
    }
    pending_ledger_codes = {
        (item.reference_code or "").strip().upper()
        for item in db.session.new
        if isinstance(item, SsnCandidateReferenceCode) and item.reference_code
    }
    while True:
        body = "".join(secrets.choice(config["alphabet"]) for _ in range(config["length"]))
        code = f"{prefix}{body}"
        if (
            not SsnExamCandidate.query.filter_by(candidate_code=code).first()
            and not SsnCandidateReferenceCode.query.filter_by(reference_code=code).first()
            and code not in pending_candidate_codes
            and code not in pending_ledger_codes
        ):
            return code


def _reserve_candidate_reference_code(candidate):
    """Keep the current code in the permanent no-reuse ledger."""
    code = (candidate.candidate_code or "").strip().upper()
    if not code:
        raise ValueError("SSN candidate-ku ma laha Reference Code.")
    reserved = SsnCandidateReferenceCode.query.filter_by(reference_code=code).first()
    if not reserved:
        reserved = next(
            (
                item
                for item in db.session.new
                if isinstance(item, SsnCandidateReferenceCode)
                and (item.reference_code or "").strip().upper() == code
            ),
            None,
        )
    if reserved:
        if reserved.candidate_id not in (None, candidate.id):
            raise ValueError("Reference Code-kan hore ayuu ugu xiran yahay imtixaan-gale kale.")
        if reserved.candidate_id is None and candidate.id is not None:
            reserved.candidate_id = candidate.id
        if reserved.exam_id is None:
            reserved.exam_id = candidate.exam_id
        return reserved
    reserved = SsnCandidateReferenceCode(
        reference_code=code,
        candidate_id=candidate.id,
        exam_id=candidate.exam_id,
    )
    db.session.add(reserved)
    return reserved


def ensure_candidate_reference_code(candidate):
    """Ensure one immutable reference code exists for an SSN candidate.

    Candidate codes are created at registration time and never replaced by a
    sticker print, Seat Mixer version, hall, or format-settings change. This
    helper also backfills the permanent ledger for legacy candidates that have
    a current code but no historical reservation row yet.
    """
    code = (candidate.candidate_code or "").strip()
    if not code:
        code = _new_candidate_code(candidate.exam_id)
        candidate.candidate_code = code

    # A persisted candidate gets a real candidate_id in the ledger. New
    # candidates are flushed by the snapshot creators before this is called.
    _reserve_candidate_reference_code(candidate)
    return code


def _new_qr_token():
    return secrets.token_urlsafe(30)


def _find_reusable_school_student_id(exam_school, *, lock=False):
    """Find the oldest released ID for this school that is still available."""
    school = exam_school.school
    organization = school.organization
    query = (
        SsnStudentIdHistory.query
        .filter(
            SsnStudentIdHistory.organization_id == organization.id,
            SsnStudentIdHistory.school_id == school.id,
            SsnStudentIdHistory.status == "released",
            SsnStudentIdHistory.reused_at.is_(None),
        )
        .order_by(SsnStudentIdHistory.released_at.asc(), SsnStudentIdHistory.id.asc())
    )
    if lock:
        query = query.with_for_update()
    # Avoid two existence queries for every history row. This path is used by
    # the portal preview and registration flow, so the old loop became an
    # N+1 query pattern when a school had many released IDs.
    used_rows = db.session.query(
        SsnExamCandidate.school_student_id,
        SsnExamCandidate.global_student_serial,
    ).all()
    used_school_ids = {
        value.strip()
        for value, _serial in used_rows
        if isinstance(value, str) and value.strip()
    }
    used_global_serials = {
        int(serial)
        for _value, serial in used_rows
        if serial is not None
    }
    for history in query.all():
        if history.student_id in used_school_ids or history.serial in used_global_serials:
            continue
        return history
    return None


def _first_available_global_serial(organization, *, lock=False):
    """Return the first serial not held by an active SSN candidate.

    The history ledger is preferred for exact ``EX-`` recovery. This gap
    fallback also repairs databases where a deleted snapshot was permanently
    removed before the ledger existed, while still protecting serials held by
    active candidates across every SSN school.
    """
    query = (
        db.session.query(
            SsnExamCandidate.global_student_serial,
            SsnExamCandidate.school_student_serial,
        )
        .join(SsnExamCandidate.exam)
        .filter(
            SsnJointExam.organization_id == organization.id,
            SsnExamCandidate.status.notin_(("deleted", "withdrawn")),
        )
    )
    if lock:
        query = query.with_for_update()
    active_serials = set()
    for global_serial, school_serial in query.all():
        for value in (global_serial, school_serial):
            if value is not None:
                active_serials.add(int(value))

    next_serial = max(int(organization.next_candidate_serial or 1), 1)
    for serial in range(1, next_serial):
        if serial not in active_serials:
            return serial
    return next_serial


def _new_school_student_identity(exam_school):
    """Reuse a released school ID before allocating a new SSN serial."""
    school = (
        db.session.query(SsnSchool)
        .filter_by(id=exam_school.school_id)
        .with_for_update()
        .one()
    )
    organization = (
        db.session.query(SsnOrganization)
        .filter_by(id=school.organization_id)
        .with_for_update()
        .one()
    )
    repair_deleted_school_student_ids(
        organization_id=organization.id,
        school_id=school.id,
    )
    reusable = _find_reusable_school_student_id(exam_school, lock=True)
    if reusable:
        reusable.status = "reused"
        reusable.reused_at = datetime.utcnow()
        return reusable.serial, reusable.student_id

    serial = _first_available_global_serial(organization, lock=True)
    if serial >= max(int(organization.next_candidate_serial or 1), 1):
        organization.next_candidate_serial = serial + 1
    return serial, _format_global_student_id(organization, school, serial)


def _format_global_student_id(organization, school, serial):
    constant = re.sub(
        r"[^A-Z0-9]", "", (organization.candidate_id_constant or organization.code or "SSN").upper()
    ) or "SSN"
    school_prefix = re.sub(
        r"[^A-Z0-9]", "", (school.student_id_prefix or school.code or "SCH").upper()
    ) or "SCH"
    separator = organization.candidate_id_separator if organization.candidate_id_separator in {"", "-", "/"} else "-"
    try:
        padding = min(max(int(organization.candidate_id_padding or 4), 1), 8)
    except (TypeError, ValueError):
        padding = 4
    return f"{constant}{separator}{school_prefix}{separator}{int(serial):0{padding}d}"


def preview_next_school_student_id(exam_school):
    """Preview the next ID for the school portal without reserving it."""
    reusable = _find_reusable_school_student_id(exam_school)
    if reusable:
        return reusable.student_id
    school = exam_school.school
    organization = school.organization
    serial = _first_available_global_serial(organization)
    return _format_global_student_id(organization, school, serial)


def release_school_student_identity(candidate):
    """Mark a deleted candidate's ID as EX-prefixed and release its serial."""
    current_id = (candidate.school_student_id or "").strip()
    if not current_id:
        return None, None
    if current_id.upper().startswith("EX-"):
        return current_id, current_id

    released_id = f"EX-{current_id}"
    serial = candidate.global_student_serial or candidate.school_student_serial
    if serial is None:
        match = re.search(r"(\d+)$", current_id)
        serial = int(match.group(1)) if match else None

    candidate.school_student_id = released_id
    candidate.school_student_serial = None
    candidate.global_student_serial = None

    if candidate.admission_card:
        card = candidate.admission_card
        if not (card.card_number or "").upper().startswith("EX-"):
            card.card_number = f"EX-{card.card_number}"
        card.status = "revoked"
        card.revoked_at = datetime.utcnow()

    if serial is not None:
        existing_history = SsnStudentIdHistory.query.filter_by(
            candidate_id=candidate.id,
            student_id=current_id,
        ).first()
        if not existing_history:
            db.session.add(SsnStudentIdHistory(
                organization_id=candidate.exam.organization_id,
                school_id=candidate.school_id,
                exam_id=candidate.exam_id,
                candidate_id=candidate.id,
                student_id=current_id,
                released_id=released_id,
                serial=int(serial),
            ))
    return current_id, released_id


def repair_deleted_school_student_ids(*, organization_id=None, school_id=None):
    """Release old deleted IDs that predate the reusable-ID ledger.

    This is intentionally idempotent so the school portal can self-heal a
    database where the startup migration was skipped or an older delete path
    ran before the reusable-ID ledger existed.
    """
    query = SsnExamCandidate.query.join(
        SsnJointExam,
        SsnJointExam.id == SsnExamCandidate.exam_id,
    ).filter(
        SsnExamCandidate.status == "deleted",
        SsnExamCandidate.school_student_id.isnot(None),
        ~func.upper(func.trim(SsnExamCandidate.school_student_id)).like("EX-%"),
    )
    if organization_id is not None:
        query = query.filter(SsnJointExam.organization_id == organization_id)
    if school_id is not None:
        query = query.filter(SsnExamCandidate.school_id == school_id)

    repaired = 0
    for candidate in query.all():
        current_id = (candidate.school_student_id or "").strip()
        if not current_id or current_id.upper().startswith("EX-"):
            continue
        release_school_student_identity(candidate)
        repaired += 1
    return repaired


def migrate_legacy_school_student_ids(*, organization):
    """Convert old school-scoped IDs once, without touching Taysiir data.

    Existing global IDs are left unchanged. Legacy candidates receive the next
    unused organization serial in registration order, and issued admission
    card numbers are kept in sync with the new candidate ID.
    """
    locked_organization = (
        db.session.query(SsnOrganization)
        .filter_by(id=organization.id)
        .with_for_update()
        .one()
    )
    candidates = (
        db.session.query(SsnExamCandidate)
        .join(SsnExamCandidate.exam)
        .filter(
            SsnJointExam.organization_id == locked_organization.id,
            SsnExamCandidate.global_student_serial.is_(None),
        )
        .order_by(SsnExamCandidate.created_at.asc(), SsnExamCandidate.id.asc())
        .all()
    )
    used_serials = {
        int(serial)
        for (serial,) in db.session.query(SsnExamCandidate.global_student_serial)
        .join(SsnExamCandidate.exam)
        .filter(
            SsnJointExam.organization_id == locked_organization.id,
            SsnExamCandidate.global_student_serial.isnot(None),
        )
        .with_for_update()
        .all()
    }
    serial = max(int(locked_organization.next_candidate_serial or 1), 1)
    changed = 0
    for candidate in candidates:
        while serial in used_serials:
            serial += 1
        candidate.global_student_serial = serial
        candidate.school_student_serial = serial
        candidate.school_student_id = _format_global_student_id(
            locked_organization,
            candidate.exam_school.school,
            serial,
        )
        if candidate.admission_card:
            candidate.admission_card.card_number = f"{candidate.exam.exam_code}-{candidate.school_student_id}"
        used_serials.add(serial)
        serial += 1
        changed += 1
    locked_organization.next_candidate_serial = serial
    return changed


def copy_student_snapshot(*, exam, exam_school, student, level_label, class_label, section_label=None, user_id=None):
    """Copy an existing school's student without mutating the source record."""
    existing = SsnExamCandidate.query.filter_by(
        exam_id=exam.id,
        source_student_id=student.id,
    ).first()
    if existing:
        raise ValueError("Ardaygan hore ayaa loogu daray imtixaanka SSN.")

    school_student_serial, school_student_id = _new_school_student_identity(exam_school)
    candidate = SsnExamCandidate(
        exam_id=exam.id,
        exam_school_id=exam_school.id,
        school_id=exam_school.school_id,
        source_student_id=student.id,
        source_type="copied",
        source_student_code=student.student_code,
        external_reference=student.student_code,
        candidate_code=_new_candidate_code(exam.id),
        school_student_id=school_student_id,
        school_student_serial=school_student_serial,
        global_student_serial=school_student_serial,
        qr_token=_new_qr_token(),
        full_name_snapshot=student.full_name,
        mother_name_snapshot=student.mother_name,
        phone_snapshot=student.phone,
        gender_snapshot=student.gender,
        level_label=level_label,
        class_label=class_label,
        section_label=section_label,
        photo_path_snapshot=student.photo_path,
    )
    db.session.add(candidate)
    db.session.flush()
    ensure_candidate_reference_code(candidate)
    return candidate


def create_external_snapshot(*, exam, exam_school, full_name, external_reference, level_label, class_label, section_label=None, gender=None, mother_name=None, phone=None, photo_path=None):
    """Create a candidate for a partner school that has no Taysiir Student row."""
    reference = (external_reference or "").strip() or None
    if reference and SsnExamCandidate.query.filter_by(exam_id=exam.id, external_reference=reference).first():
        raise ValueError("External reference-kan hore ayuu imtixaankan ugu jiraa.")
    school_student_serial, school_student_id = _new_school_student_identity(exam_school)
    candidate = SsnExamCandidate(
        exam_id=exam.id,
        exam_school_id=exam_school.id,
        school_id=exam_school.school_id,
        source_type="external",
        source_student_code=reference,
        external_reference=reference,
        candidate_code=_new_candidate_code(exam.id),
        school_student_id=school_student_id,
        school_student_serial=school_student_serial,
        global_student_serial=school_student_serial,
        qr_token=_new_qr_token(),
        full_name_snapshot=full_name.strip(),
        mother_name_snapshot=(mother_name or "").strip() or None,
        phone_snapshot=(phone or "").strip() or None,
        gender_snapshot=(gender or "").strip() or None,
        photo_path_snapshot=(photo_path or "").strip() or None,
        level_label=level_label.strip(),
        class_label=class_label.strip(),
        section_label=(section_label or "").strip() or None,
    )
    db.session.add(candidate)
    db.session.flush()
    ensure_candidate_reference_code(candidate)
    return candidate


def issue_admission_card(*, exam, candidate):
    """Issue one stable admission card without changing the candidate snapshot."""
    existing = SsnAdmissionCard.query.filter_by(candidate_id=candidate.id).first()
    desired_card_number = f"{exam.exam_code}-{candidate.school_student_id or candidate.candidate_code.removeprefix('SSN-')}"
    if existing:
        if existing.card_number != desired_card_number:
            existing.card_number = desired_card_number
        if existing.status == "revoked":
            existing.status = "issued"
            existing.revoked_at = None
        return existing
    card = SsnAdmissionCard(
        exam_id=exam.id,
        candidate_id=candidate.id,
        school_id=candidate.school_id,
        card_number=desired_card_number,
        status="issued",
    )
    db.session.add(card)
    return card


def sync_copied_candidate_maps(*, exam):
    """Map only candidates copied from existing EMS students; never create core students."""
    mapped = 0
    for candidate in SsnExamCandidate.query.filter_by(exam_id=exam.id, source_type="copied").all():
        if not candidate.source_student_id:
            continue
        existing = SsnCandidateCoreMap.query.filter_by(candidate_id=candidate.id).first()
        if existing:
            continue
        db.session.add(SsnCandidateCoreMap(
            ssn_exam_id=exam.id,
            candidate_id=candidate.id,
            core_student_id=candidate.source_student_id,
            mapping_source="copied_source",
        ))
        mapped += 1
    return mapped


def _scope_key(value):
    value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _find_year_level(year_id, label):
    levels = AcademicYearLevel.query.filter_by(academic_year_id=year_id, is_active=True).order_by(AcademicYearLevel.sort_order.asc(), AcademicYearLevel.id.asc()).all()
    wanted = _scope_key(label)
    exact = [item for item in levels if _scope_key(item.name) == wanted]
    if len(exact) == 1:
        return exact[0]
    partial = [item for item in levels if wanted and (wanted in _scope_key(item.name) or _scope_key(item.name) in wanted)]
    if len(partial) == 1:
        return partial[0]
    aliases = []
    if any(token in wanted for token in ("form4", "grade8", "8aad")):
        aliases = [item for item in levels if ("sare" in _scope_key(item.name) if "form4" in wanted else "dhexe" in _scope_key(item.name))]
    if len(aliases) == 1:
        return aliases[0]
    raise ValueError(f"Heerka '{label}' si cad looguma waafajin karo Sannadka core exam-ka.")


def _find_year_class(level, label):
    classes = AcademicYearClass.query.filter_by(academic_year_level_id=level.id, is_active=True).order_by(AcademicYearClass.sort_order.asc(), AcademicYearClass.id.asc()).all()
    wanted = _scope_key(label)
    exact = [item for item in classes if _scope_key(item.name) == wanted]
    if len(exact) == 1:
        return exact[0]
    partial = [item for item in classes if wanted and (wanted in _scope_key(item.name) or _scope_key(item.name) in wanted)]
    if len(partial) == 1:
        return partial[0]
    raise ValueError(f"Fasalka '{label}' si cad looguma waafajin karo heerka '{level.name}'.")


def prepare_core_roster(*, exam, integration):
    """Project SSN snapshots into the existing EMS student/enrollment contract.

    This is deliberately explicit and reversible through the SSN mapping table.
    Source students are reused; external candidates receive an SSN-prefixed core
    identity only after their level/class can be matched unambiguously.
    """
    core_exam = integration.core_exam
    if not core_exam or not core_exam.academic_year_id:
        raise ValueError("Core exam-ku waa inuu leeyahay sannad-dugsiyeed rasmi ah.")

    sync_copied_candidate_maps(exam=exam)
    created = 0
    for candidate in SsnExamCandidate.query.filter_by(exam_id=exam.id).order_by(SsnExamCandidate.id.asc()).all():
        if SsnCandidateCoreMap.query.filter_by(candidate_id=candidate.id).first():
            continue
        level = _find_year_level(core_exam.academic_year_id, candidate.level_label)
        year_class = _find_year_class(level, candidate.class_label)
        existing_student = Student.query.filter_by(student_code=candidate.candidate_code).first()
        if existing_student:
            student = existing_student
        else:
            student = Student(
                student_code=candidate.candidate_code,
                full_name=candidate.full_name_snapshot,
                mother_name=candidate.mother_name_snapshot,
                phone=candidate.phone_snapshot,
                gender=candidate.gender_snapshot,
                level=level.name,
                section=candidate.section_label,
                photo_path=candidate.photo_path_snapshot,
                academic_year_id=core_exam.academic_year_id,
                academic_level_id=level.legacy_level_id,
                academic_class_id=year_class.legacy_class_id,
                is_active=True,
                note=f"SSN projection · {exam.exam_code} · source candidate {candidate.candidate_code}",
            )
            db.session.add(student)
            db.session.flush()
            created += 1
        enrollment = create_enrollment(
            student.id,
            core_exam.academic_year_id,
            level.id,
            year_class.id,
            enrollment_source="import",
            notes=f"SSN projection · {exam.exam_code}; source candidate snapshot retained separately",
        )
        db.session.add(SsnCandidateCoreMap(
            ssn_exam_id=exam.id,
            candidate_id=candidate.id,
            core_student_id=student.id,
            mapping_source="ssn_projection",
        ))
    return created
