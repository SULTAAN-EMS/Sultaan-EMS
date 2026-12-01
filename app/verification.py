import base64
import secrets
from io import BytesIO

import qrcode
from flask import current_app, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from . import db
from .models import ReportVerification


TEMPORARY_CARD_QR_SALT = "sultaan-temporary-card-qr-v1"
TEMPORARY_CARD_QR_MAX_AGE = 60 * 60 * 24 * 45


def get_or_create_verification(student, exam):
    record = ReportVerification.query.filter_by(student_id=student.id, exam_id=exam.id).first()
    if record:
        return record
    record = ReportVerification(student=student, exam=exam, token=secrets.token_urlsafe(32), is_valid=True)
    db.session.add(record)
    db.session.flush()
    return record


def qr_data_uri(url):
    image = qrcode.make(url)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def verification_payload(student, exam):
    record = get_or_create_verification(student, exam)
    verify_url = url_for("public.verify_report", token=record.token, _external=True)
    return {"record": record, "url": verify_url, "qr_code": qr_data_uri(verify_url)}


def id_card_qr_payload(issue, exam_id=None):
    # The persisted issue is authoritative. The explicit argument is retained
    # for seating-print compatibility, but cannot override a bound card exam.
    effective_exam_id = getattr(issue, "exam_id", None) or exam_id
    query = {"exam_id": int(effective_exam_id)} if effective_exam_id else {}
    landing_url = url_for("public.qr_landing", token=issue.token, _external=True, **query)
    return {"url": landing_url, "qr_code": qr_data_uri(landing_url)}


def temporary_card_qr_payload(
    student,
    academic_year_id,
    temporary_number,
    issue_date,
    valid_until,
    exam_id=None,
):
    """Build a signed, scan-ready QR payload for a printed temporary card."""
    secret_key = current_app.secret_key
    if not secret_key:
        raise RuntimeError("A secret key is required for temporary-card QR codes")
    token = URLSafeTimedSerializer(secret_key, salt=TEMPORARY_CARD_QR_SALT).dumps(
        {
            "student_id": int(student.id),
            "academic_year_id": int(academic_year_id),
            "exam_id": int(exam_id) if exam_id else None,
            "temporary_number": str(temporary_number),
            "issue_date": str(issue_date),
            "valid_until": str(valid_until),
        }
    )
    verification_url = url_for("public.verify_temporary_card", token=token, _external=True)
    return {"url": verification_url, "qr_code": qr_data_uri(verification_url)}


def decode_temporary_card_qr(token):
    """Decode a temporary-card QR token while enforcing its age limit."""
    secret_key = current_app.secret_key
    if not secret_key:
        raise RuntimeError("A secret key is required for temporary-card QR codes")
    try:
        return URLSafeTimedSerializer(secret_key, salt=TEMPORARY_CARD_QR_SALT).loads(
            token,
            max_age=TEMPORARY_CARD_QR_MAX_AGE,
        )
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None
