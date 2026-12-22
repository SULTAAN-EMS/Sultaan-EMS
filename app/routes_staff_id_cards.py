"""Admin workflow for official school staff identity cards."""

import base64
import secrets
from datetime import date, datetime, timedelta
from io import BytesIO
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import inspect

from . import db
from .audit import audit
from .models import StaffIdCard, StaffIdCardReport, Teacher, User
from .permissions import enforce_endpoint_permission
from .services import get_settings


staff_id_cards_bp = Blueprint("admin_staff_id_cards", __name__)
SCHOOL_TIMEZONE = ZoneInfo("Africa/Mogadishu")
CARD_STATUSES = ("Active", "Lost", "Damaged", "Faulty", "Replaced")
REPORT_REASONS = ("Lumid", "Waxyeelloobay", "Cillad", "La beddelay", "Sabab kale")
STAFF_ROLES = (
    "Macallin", "Maamule", "Maamule ku xigeen", "Xoghaye", "Kormeere",
    "Agaasime", "Waardiiye", "Cunno kariye", "Farsamo-yaqaan", "Shaqaale",
)
TEMPLATES = (
    {"key": "navy", "name": "Navy Royal", "paper": "#f5f9ff", "p1": "#06245a", "p2": "#1478d4", "accent": "#1f9d4b", "pattern": 1},
    {"key": "gold", "name": "Gold Heritage", "paper": "#fbf6e8", "p1": "#111827", "p2": "#4a3b12", "accent": "#b8902f", "pattern": 2},
    {"key": "emerald", "name": "Emerald State", "paper": "#f0faf4", "p1": "#064e3b", "p2": "#10b981", "accent": "#047857", "pattern": 3},
    {"key": "burgundy", "name": "Burgundy Crest", "paper": "#fbf3f3", "p1": "#4a0d1d", "p2": "#9b1c3c", "accent": "#b8860b", "pattern": 4},
    {"key": "teal", "name": "Teal Aegean", "paper": "#eefafa", "p1": "#0c3b4a", "p2": "#0e9aa7", "accent": "#0e7490", "pattern": 5},
    {"key": "violet", "name": "Royal Violet", "paper": "#f6f3fd", "p1": "#2e1065", "p2": "#7c3aed", "accent": "#6d28d9", "pattern": 6},
    {"key": "steel", "name": "Platinum Steel", "paper": "#f2f4f7", "p1": "#1f2937", "p2": "#6b7280", "accent": "#374151", "pattern": 7},
    {"key": "crimson", "name": "Flag Crimson", "paper": "#f4f7fd", "p1": "#0b1f4a", "p2": "#1d4ed8", "accent": "#c8102e", "pattern": 8},
    {"key": "desert", "name": "Desert Sand", "paper": "#faf3e6", "p1": "#6b3d10", "p2": "#d49a3c", "accent": "#92400e", "pattern": 9},
    {"key": "sapphire", "name": "Sapphire Night", "paper": "#eef3fb", "p1": "#020b24", "p2": "#0a3a8a", "accent": "#16a34a", "pattern": 10},
)


def _ensure_schema():
    """Self-heal local/dev databases when the explicit migration was skipped."""
    with db.engine.begin() as connection:
        StaffIdCard.__table__.create(bind=connection, checkfirst=True)
        StaffIdCardReport.__table__.create(bind=connection, checkfirst=True)


def _today():
    return datetime.now(SCHOOL_TIMEZONE).date()


def _parse_date(value, fallback=None):
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        return fallback


def _template(key):
    return next((item for item in TEMPLATES if item["key"] == key), TEMPLATES[0])


def _staff_people():
    people = []
    teachers = Teacher.query.filter(
        Teacher.is_active.is_(True), Teacher.employment_status == "Active"
    ).order_by(Teacher.full_name, Teacher.id).all()
    for item in teachers:
        people.append({
            "key": f"teacher:{item.id}", "source_type": "teacher", "source_id": item.id,
            "code": item.teacher_code or item.teacher_id, "name": item.full_name,
            "role": "Macallin", "department": item.department or "Waaxda Macallimiinta",
            "phone": item.phone or "", "email": item.email or "", "address": item.address or "",
            "photo": item.photo_path or "",
        })
    users = User.query.filter(
        User.is_active.is_(True), User.role.in_(["admin", "super_admin", "staff"])
    ).order_by(User.full_name, User.username, User.id).all()
    teacher_user_ids = {item.user_id for item in teachers if item.user_id}
    for item in users:
        if item.id in teacher_user_ids:
            continue
        role = "Maamule" if item.role in {"admin", "super_admin"} else "Shaqaale"
        people.append({
            "key": f"user:{item.id}", "source_type": "user", "source_id": item.id,
            "code": item.username, "name": item.full_name, "role": role,
            "department": "Maamulka Dugsiga", "phone": "", "email": "", "address": "",
            "photo": item.photo_path or "",
        })
    return people


def _person_for_key(key, people):
    return next((item for item in people if item["key"] == key), None)


def _qr_data(url, color):
    try:
        import qrcode
        from PIL import Image

        qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=8, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        image = qr.make_image(fill_color=color, back_color="white").convert("RGB")
        image = image.resize((256, 256), Image.Resampling.NEAREST)
        buffer = BytesIO()
        image.save(buffer, format="PNG", optimize=True)
        return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    except Exception:
        return ""


def _card_view(card, settings):
    template = _template(card.template_name)
    verify_url = url_for("public.verify_staff_card", token=card.token, _external=True)
    return {
        "card": card, "template": template, "verify_url": verify_url,
        "qr_data": _qr_data(verify_url, template["p1"]),
        "status_label": {"Active": "Firfircoon", "Lost": "La waayey", "Damaged": "Waxyeelloobay", "Faulty": "Cilladaysan", "Replaced": "La beddelay"}.get(card.status, card.status),
        "issue_label": card.issue_date.strftime("%B %d, %Y") if card.issue_date else "-",
        "expiry_label": card.expiry_date.strftime("%B %d, %Y") if card.expiry_date else "-",
        "school_name": settings.get("school_name_so") or settings.get("school_name") or "DUGSIYADA CAALAMIGA AH EE TAYSIIR",
        "school_name_ar": settings.get("school_name_ar") or "مدارس تيسير العالمية",
        "logo": settings.get("logo_path") or settings.get("admin_logo_path") or "",
        "phone": settings.get("school_phone") or settings.get("call_url") or "",
        "email": settings.get("school_email") or "",
        "address": settings.get("school_address") or "Muqdisho - Soomaaliya",
        "stamp": settings.get("school_stamp_path") or "",
    }


@staff_id_cards_bp.before_request
@login_required
def require_login():
    enforce_endpoint_permission()
    _ensure_schema()


@staff_id_cards_bp.route("/", methods=["GET", "POST"])
def dashboard():
    people = _staff_people()
    settings = get_settings()
    if request.method == "POST":
        action = request.form.get("action", "save_card")
        if action == "report_card":
            card = db.session.get(StaffIdCard, request.form.get("card_id", type=int)) or abort(404)
            status = request.form.get("status", "Lost").strip()
            reason = request.form.get("reason", "Sabab kale").strip() or "Sabab kale"
            if status not in CARD_STATUSES:
                flash("Xaaladda kaadhka lama aqoonsan.", "danger")
                return redirect(url_for("admin_staff_id_cards.dashboard", card_id=card.id))
            card.status, card.report_reason, card.report_notes = status, reason, request.form.get("notes", "").strip()
            db.session.add(StaffIdCardReport(card_id=card.id, status=status, reason=reason, notes=card.report_notes, created_by_id=current_user.id))
            audit("Staff ID Card Report", f"Staff card {card.staff_code} reported as {status}")
            db.session.commit()
            flash("Warbixinta kaadhka waa la kaydiyey.", "success")
            return redirect(url_for("admin_staff_id_cards.dashboard", card_id=card.id))

        person = _person_for_key(request.form.get("person_key", ""), people)
        if not person:
            flash("Dooro hawl-wadeenka rasmiga ah.", "danger")
            return redirect(url_for("admin_staff_id_cards.dashboard"))
        template_name = request.form.get("template_name", "navy").strip().lower()
        if template_name not in {item["key"] for item in TEMPLATES}:
            template_name = "navy"
        issue_date = _parse_date(request.form.get("issue_date"), _today())
        expiry_date = _parse_date(request.form.get("expiry_date"), issue_date + timedelta(days=365))
        card = StaffIdCard(
            token=secrets.token_urlsafe(24), source_type=person["source_type"], source_id=person["source_id"],
            staff_code=person["code"], full_name=request.form.get("full_name", "").strip() or person["name"],
            arabic_name=request.form.get("arabic_name", "").strip(), role=request.form.get("role", person["role"]).strip() or person["role"],
            department=request.form.get("department", person["department"]).strip(), phone=request.form.get("phone", person["phone"]).strip(),
            email=request.form.get("email", person["email"]).strip(), address=request.form.get("address", person["address"]).strip(),
            photo_path=person["photo"], template_name=template_name, issue_date=issue_date, expiry_date=expiry_date,
            created_by_id=current_user.id,
        )
        db.session.add(card)
        audit("Staff ID Card", f"Created staff card for {card.full_name} ({card.staff_code})")
        db.session.commit()
        flash("Kaadhka hawl-wadeenka waa la sameeyey.", "success")
        return redirect(url_for("admin_staff_id_cards.dashboard", card_id=card.id))

    cards = StaffIdCard.query.order_by(StaffIdCard.updated_at.desc(), StaffIdCard.id.desc()).limit(200).all()
    selected_id = request.args.get("card_id", type=int)
    selected = db.session.get(StaffIdCard, selected_id) if selected_id else (cards[0] if cards else None)
    selected_view = _card_view(selected, settings) if selected else None
    card_views = [_card_view(card, settings) for card in cards]
    return render_template(
        "admin/staff_id_cards.html", people=people, cards=cards, card_views=card_views,
        selected_view=selected_view, templates=TEMPLATES, roles=STAFF_ROLES,
        statuses=CARD_STATUSES, reasons=REPORT_REASONS, settings=settings,
    )


@staff_id_cards_bp.route("/print/<int:card_id>")
def print_card(card_id):
    card = db.session.get(StaffIdCard, card_id) or abort(404)
    return render_template(
        "admin/staff_id_cards.html", people=[], cards=[card], card_views=[_card_view(card, get_settings())],
        selected_view=_card_view(card, get_settings()), templates=TEMPLATES, roles=STAFF_ROLES,
        statuses=CARD_STATUSES, reasons=REPORT_REASONS, settings=get_settings(), print_mode=True,
    )
