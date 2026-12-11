"""Phase 2 admin routes for controlled student finance operations."""

import json
import secrets
from datetime import date
from decimal import Decimal, InvalidOperation

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from . import db
from .finance_accounting import (
    FinanceValidationError,
    configure_student_finance_posting,
    create_fee_schedule,
    invoice_balance,
    issue_student_invoice,
    issue_fee_schedule_to_enrollments,
    post_invoice_adjustment,
    record_student_payment,
    refund_student_payment,
    school_arrears,
    school_outstanding_balance,
    student_finance_statement,
)
from .models import (
    AcademicYear,
    AcademicYearClass,
    AcademicYearLevel,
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
    FinancePaymentRefund,
    FinancePeriod,
    FinancePostingProfile,
    School,
    Student,
)
from .permissions import permission_required


finance_bp = Blueprint("finance", __name__)


def _school():
    school = School.query.filter_by(is_active=True).order_by(School.id.asc()).first()
    if not school:
        raise FinanceValidationError("Ma jiro dugsi firfircoon oo qaybta maaliyadda loo diyaariyey.")
    return school


def _date(raw, field):
    try:
        return date.fromisoformat(str(raw or "").strip())
    except ValueError as error:
        raise FinanceValidationError(f"{field} waa inuu noqdaa taariikh sax ah") from error


def _optional_date(raw, field):
    return _date(raw, field) if str(raw or "").strip() else None


def _audit_finance_change(school_id, actor_id, entity_type, entity_id, event_type, details):
    db.session.add(FinanceAuditEvent(
        school_id=school_id,
        actor_id=actor_id,
        entity_type=entity_type,
        entity_id=entity_id,
        event_type=event_type,
        details_json=json.dumps(details or {}, sort_keys=True, default=str),
    ))


def _hard_delete_reason(code):
    if not current_user.has_permission("finance.approve"):
        raise FinanceValidationError("Tirtiridda joogtada ah waxa samayn kara oo keliya maamule leh oggolaanshaha ansixinta maaliyadda.")
    expected = f"TIRTIR {str(code or '').strip()}"
    supplied = str(request.form.get("confirm_text") or "").strip()
    if not secrets.compare_digest(supplied, expected):
        raise FinanceValidationError(f"Xaqiijintu sax ma aha. Ku qor: {expected}")
    reason = str(request.form.get("delete_reason") or "").strip()
    if len(reason) < 8:
        raise FinanceValidationError("Sababta tirtiridda waa inay ka koobnaataa ugu yaraan 8 xaraf.")
    return reason


def _decimal(raw, field):
    try:
        value = Decimal(str(raw or "").strip())
    except (InvalidOperation, ValueError) as error:
        raise FinanceValidationError(f"{field} waa inuu noqdaa tiro sax ah") from error
    if not value.is_finite():
        raise FinanceValidationError(f"{field} waa inuu noqdaa tiro sax ah")
    return value


def _finance_error_somali(error):
    message = str(error)
    known = {
        "Student receivable account has not been configured for this school":
            "Akoontiga lagu diiwaangeliyo deynta ardayda weli lama dejin.",
        "The financial period does not belong to this school":
            "Xilliga xisaabeedku dugsigan kama tirsana.",
        "The financial period is not open":
            "Xilliga xisaabeedku ma furna; dooro xilli furan.",
        "The journal date is outside the financial period":
            "Taariikhda diiwaanka xisaabtu kama dhexayso muddada xisaabeed ee la doortay.",
        "The journal is not balanced":
            "Diiwaanka xisaabtu isu dheellitirna; dib u eeg lacagta debit-ka iyo credit-ka.",
        "Active fee schedule was not found for this school":
            "Jadwal kharash oo firfircoon oo dugsigan ka tirsan lama helin.",
        "A saved invoice is required": "Marka hore samee biilka.",
        "A journal needs at least two lines":
            "Diiwaanka xisaabtu waa inuu ka koobnaadaa ugu yaraan laba saf.",
        "description is required": "Faahfaahinta waa waajib.",
        "source_type is required": "Nooca diiwaanka waa waajib.",
        "Student does not exist": "Ardayga la doortay lama helin.",
        "Academic year does not exist": "Sannad-dugsiyeedka la doortay lama helin.",
        "Selected level does not belong to the academic year":
            "Heerka la doortay kama tirsana sannad-dugsiyeedkaas.",
        "Selected class does not belong to the academic year":
            "Fasalka la doortay kama tirsana sannad-dugsiyeedkaas.",
        "Selected class does not belong to the selected level":
            "Fasalka la doortay kama tirsana heerka la doortay.",
        "adjustment kind is not supported": "Nooca dhimista ama sixitaanka lama aqoonsana.",
        "adjustment reason is required": "Sababta dhimista ama sixitaanka waa waajib.",
        "payment method is not supported": "Habka lacag-bixinta la doortay lama aqoonsana.",
        "refund reason is required": "Sababta lacag-celintu waa waajib.",
        "Only a posted payment can be refunded":
            "Lacag-celin waxaa lagu samayn karaa oo keliya lacag-bixin la diiwaangeliyey.",
        "Refund exceeds the remaining value of this receipt":
            "Qaddarka la celinayo wuu ka badan yahay lacagta rasiidka ka hadhay.",
        "A voided or credited invoice cannot be adjusted":
            "Biil la baabi’iyey ama deyntiisa la cafiyey dib looma sixi karo.",
        "A voided or credited invoice cannot receive a payment":
            "Biil la baabi’iyey ama deyntiisa la cafiyey lacag looma xidhi karo.",
        "Discount iyo credit note waxay u baahan yihiin income/contra-income account":
            "Dhimmis ama cafin deyn waxay u baahan tahay akoonti dakhli oo ku habboon.",
        "Scholarship wuxuu u baahan yahay expense account":
            "Deeq waxbarasho waxay u baahan tahay akoonti kharash oo ku habboon.",
    }
    if message in known:
        return known[message]
    if message.startswith("Fee item ") and message.endswith(" is inactive"):
        return "Nooca kharashka la doortay waa la joojiyey. Dib u hawl geli ama dooro nooc kharash oo firfircoon."
    if message.startswith("Fee item ") and " is not active on the issue date" in message:
        return "Taariikhda biilka waxay ka baxsan tahay muddada uu nooca kharashku shaqaynayo. Hubi taariikhda ama muddada kharashka."
    if message.startswith("Fee item ") and " is no longer active on the issue date" in message:
        return "Taariikhda biilka waxay ka dambaysaa muddada nooca kharashku shaqaynayo. Hubi taariikhda ama muddada kharashka."
    if "must be a valid monetary amount" in message or "must not be negative or non-finite" in message:
        return "Qaddarka lacagtu ma saxna; geli tiro sax ah oo aan tabanayn."
    if "must be a date" in message:
        return "Taariikhda la geliyey ma saxna."
    if "currency must be a three-letter ISO-style code" in message:
        return "Lacagta la doortay waa inay leedahay koodh ka kooban saddex xaraf."
    if "must belong to the active school" in message or "does not belong to the active school" in message:
        return "Xogta la doortay kama tirsana dugsigan. Dib u eeg xulashadaada."
    if "must be active and accept postings" in message:
        return "Akoontiga la doortay ma shaqaynayo ama ma aqbalo diiwaanno cusub."
    if "must be an " in message and " account" in message:
        return "Nooca akoontiga la doortay kuma habboona hawshan."
    if "normal side" in message:
        return "Dhinaca caadiga ah ee akoontigu kuma habboona hawshan."
    if "must be a " in message and " account" in message:
        return "Akoontiga la doortay kuma habboona hawshan."
    if "account" in message.lower() or "invoice" in message.lower() or "allocation" in message.lower():
        return "Akoontiga ama biilka la doortay kuma habboona. Dib u eeg xulashadaada iyo qaddarka lacagta."
    if any(word in message.lower() for word in (
        "must ", "cannot ", "does not ", "is not ", "exceeds ", "required", "inactive", "needs ",
        "not found", "fee item", "financial period", "journal", "payment", "refund", "currency",
        "student ", "quantity", "receipt", "posted", "source_type", "entry_date",
    )):
        return "Xogta la geliyey lama aqbalin. Hubi qaddarka, taariikhaha iyo xulashooyinka, dabadeed mar kale isku day."
    if any(word in message.lower() for word in (
        "waa", "lama", "xulo", "akoont", "biil", "arday", "taariikh", "qaddar", "kharash", "diiwaan",
        "xilli", "dugsi", "lacag", "sabab", "xogta", "firfircoon", "dejinta", "xaqiijin",
        "oggolaansho", "tirtir", "saf ",
    )):
        return message
    return "Xogta la geliyey lama aqbalin. Dib u eeg meelaha la buuxiyey oo mar kale isku day."


def _finance_dashboard_context(school, student_id=None):
    current_year = AcademicYear.query.filter_by(is_current=True).first()
    accounts = FinanceAccount.query.filter_by(school_id=school.id).order_by(FinanceAccount.code).all()
    periods = FinancePeriod.query.filter_by(school_id=school.id).order_by(FinancePeriod.start_date.desc()).all()
    fee_items = FinanceFeeItem.query.filter_by(school_id=school.id).order_by(FinanceFeeItem.code).all()
    active_fee_schedules = FinanceFeeSchedule.query.filter_by(
        school_id=school.id,
        is_active=True,
    ).order_by(FinanceFeeSchedule.created_at.desc()).all()
    inactive_fee_schedules = FinanceFeeSchedule.query.filter_by(
        school_id=school.id,
        is_active=False,
    ).order_by(FinanceFeeSchedule.created_at.desc()).limit(24).all()
    fee_schedules = active_fee_schedules + inactive_fee_schedules
    fee_schedule_counts = dict(
        db.session.query(FinanceFeeSchedule.fee_item_id, func.count(FinanceFeeSchedule.id))
        .filter_by(school_id=school.id, is_active=True)
        .group_by(FinanceFeeSchedule.fee_item_id)
        .all()
    )
    fee_schedule_total_counts = dict(
        db.session.query(FinanceFeeSchedule.fee_item_id, func.count(FinanceFeeSchedule.id))
        .filter_by(school_id=school.id)
        .group_by(FinanceFeeSchedule.fee_item_id)
        .all()
    )
    fee_invoice_counts = dict(
        db.session.query(FinanceInvoiceLine.fee_item_id, func.count(FinanceInvoiceLine.id))
        .filter(FinanceInvoiceLine.school_id == school.id, FinanceInvoiceLine.fee_item_id.isnot(None))
        .group_by(FinanceInvoiceLine.fee_item_id)
        .all()
    )
    account_invoice_counts = dict(
        db.session.query(FinanceInvoiceLine.revenue_account_id, func.count(FinanceInvoiceLine.id))
        .filter_by(school_id=school.id)
        .group_by(FinanceInvoiceLine.revenue_account_id)
        .all()
    )
    account_journal_counts = dict(
        db.session.query(FinanceJournalLine.account_id, func.count(FinanceJournalLine.id))
        .filter_by(school_id=school.id)
        .group_by(FinanceJournalLine.account_id)
        .all()
    )
    account_payment_counts = dict(
        db.session.query(FinancePayment.deposit_account_id, func.count(FinancePayment.id))
        .filter_by(school_id=school.id)
        .group_by(FinancePayment.deposit_account_id)
        .all()
    )
    account_refund_counts = dict(
        db.session.query(FinancePaymentRefund.refund_account_id, func.count(FinancePaymentRefund.id))
        .filter_by(school_id=school.id)
        .group_by(FinancePaymentRefund.refund_account_id)
        .all()
    )
    account_adjustment_counts = dict(
        db.session.query(FinanceInvoiceAdjustment.adjustment_account_id, func.count(FinanceInvoiceAdjustment.id))
        .filter_by(school_id=school.id)
        .group_by(FinanceInvoiceAdjustment.adjustment_account_id)
        .all()
    )
    posting_profile = FinancePostingProfile.query.filter_by(school_id=school.id).first()
    open_periods = [period for period in periods if period.status == "open"]
    active_fee_items = [fee for fee in fee_items if fee.is_active]
    deposit_accounts = [
        account for account in accounts
        if account.is_active and account.is_posting
        and account.account_type == "asset" and account.normal_side == "debit"
    ]
    income_accounts = [
        account for account in accounts
        if account.is_active and account.is_posting
        and account.account_type == "income" and account.normal_side == "credit"
    ]
    receivable_account = posting_profile.student_receivable_account if posting_profile else None
    receivable_account_ready = bool(
        receivable_account and receivable_account.is_active and receivable_account.is_posting
        and receivable_account.account_type == "asset" and receivable_account.normal_side == "debit"
    )
    invoice_setup_blockers = []
    if not open_periods:
        invoice_setup_blockers.append("Samee xilli xisaabeed furan.")
    if not active_fee_items:
        invoice_setup_blockers.append("Abuur ama dib u hawl geli nooc kharash firfircoon.")
    if not receivable_account_ready:
        invoice_setup_blockers.append("Deji akoon firfircoon oo deynta ardayda lagu qoro.")
    payment_setup_blockers = []
    if not open_periods:
        payment_setup_blockers.append("Samee xilli xisaabeed furan.")
    if not deposit_accounts:
        payment_setup_blockers.append("Deji akoon firfircoon oo lacagta lagu shubo, sida caddaan ama bangi.")
    if not receivable_account_ready:
        payment_setup_blockers.append("Deji akoon firfircoon oo deynta ardayda lagu qoro.")
    account_usage = {}
    for account in accounts:
        linked_fee_items = [fee for fee in fee_items if fee.revenue_account_id == account.id]
        active_fee_names = [fee.name for fee in linked_fee_items if fee.is_active]
        linked_fee_invoice_count = sum(fee_invoice_counts.get(fee.id, 0) for fee in linked_fee_items)
        hard_delete_blockers = []
        invoice_count = account_invoice_counts.get(account.id, 0)
        journal_count = account_journal_counts.get(account.id, 0)
        payment_count = account_payment_counts.get(account.id, 0)
        refund_count = account_refund_counts.get(account.id, 0)
        adjustment_count = account_adjustment_counts.get(account.id, 0)
        active_children = [child for child in account.children if child.is_active]
        if invoice_count:
            hard_delete_blockers.append(f"{invoice_count} saf biil ayaa akoonkan ku xiran")
        if linked_fee_invoice_count:
            hard_delete_blockers.append(f"{linked_fee_invoice_count} saf biil ayaa ku xiran noocyada kharashka akoonkan")
        if journal_count:
            hard_delete_blockers.append(f"{journal_count} saf journal ah ayaa akoonkan ku xiran")
        if payment_count:
            hard_delete_blockers.append(f"{payment_count} lacag-bixin ayaa akoonkan ku xiran")
        if refund_count:
            hard_delete_blockers.append(f"{refund_count} lacag-celin ayaa akoonkan ku xiran")
        if adjustment_count:
            hard_delete_blockers.append(f"{adjustment_count} sixid biil ayaa akoonkan ku xiran")
        if account.children:
            hard_delete_blockers.append(f"{len(account.children)} akoon-hoosaad ayaa ku xiran")
        account_usage[account.id] = {
            "active_fee_names": active_fee_names,
            "linked_fee_names": [f"{fee.code} · {fee.name}" for fee in linked_fee_items],
            "linked_schedule_count": sum(fee_schedule_total_counts.get(fee.id, 0) for fee in linked_fee_items),
            "is_receivable_account": bool(
                posting_profile and posting_profile.student_receivable_account_id == account.id
            ),
            "active_children": len(active_children),
            "invoice_count": invoice_count,
            "journal_count": journal_count,
            "payment_count": payment_count,
            "refund_count": refund_count,
            "adjustment_count": adjustment_count,
            "linked_fee_invoice_count": linked_fee_invoice_count,
            "has_fee_history": bool(linked_fee_items),
            "hard_delete_blockers": hard_delete_blockers,
            "can_hard_delete": not hard_delete_blockers,
        }
    fee_item_usage = {
        fee.id: {
            "active_schedule_count": fee_schedule_counts.get(fee.id, 0),
            "total_schedule_count": fee_schedule_total_counts.get(fee.id, 0),
            "invoice_count": fee_invoice_counts.get(fee.id, 0),
            "can_hard_delete": fee_invoice_counts.get(fee.id, 0) == 0,
        }
        for fee in fee_items
    }
    selected_student = db.session.get(Student, student_id) if student_id else None
    statement = (
        student_finance_statement(school_id=school.id, student_id=selected_student.id)
        if selected_student else None
    )
    return {
        "school": school,
        "current_year": current_year,
        "accounts": accounts,
        "account_codes": [str(account.code or "").strip().upper() for account in accounts],
        "periods": periods,
        "open_periods": open_periods,
        "fee_items": fee_items,
        "active_fee_items": active_fee_items,
        "deposit_accounts": deposit_accounts,
        "income_accounts": income_accounts,
        "receivable_account_ready": receivable_account_ready,
        "fee_schedules": fee_schedules,
        "account_usage": account_usage,
        "fee_item_usage": fee_item_usage,
        "invoice_setup_blockers": invoice_setup_blockers,
        "payment_setup_blockers": payment_setup_blockers,
        "year_levels": AcademicYearLevel.query.order_by(AcademicYearLevel.academic_year_id, AcademicYearLevel.sort_order).all(),
        "year_classes": AcademicYearClass.query.order_by(AcademicYearClass.academic_year_level_id, AcademicYearClass.sort_order).all(),
        "academic_years": AcademicYear.query.order_by(AcademicYear.name.desc()).all(),
        "students": Student.query.filter_by(is_active=True).order_by(Student.full_name).limit(500).all(),
        "selected_student": selected_student,
        "statement": statement,
        "arrears": school_arrears(school_id=school.id, limit=12),
        "invoice_idempotency_key": secrets.token_urlsafe(24),
        "payment_idempotency_key": secrets.token_urlsafe(24),
        "today": date.today().isoformat(),
        "summary": {
            "invoices": FinanceInvoice.query.filter_by(school_id=school.id).count(),
            "payments": FinancePayment.query.filter(
                FinancePayment.school_id == school.id,
                FinancePayment.status.in_(("posted", "refunded")),
            ).count(),
            "outstanding": school_outstanding_balance(school_id=school.id),
        },
    }


@finance_bp.route("/", methods=["GET"])
@login_required
@permission_required("finance.view")
def dashboard():
    school = _school()
    student_id = request.args.get("student_id", type=int)
    return render_template("admin/finance_dashboard.html", **_finance_dashboard_context(school, student_id))




@finance_bp.route("/receipts/<int:payment_id>", methods=["GET"])
@login_required
@permission_required("finance.view")
def receipt(payment_id):
    school = _school()
    payment = db.session.get(FinancePayment, payment_id)
    if not payment or payment.school_id != school.id:
        flash("Rasiidka la codsaday lama helin.", "warning")
        return redirect(url_for("finance.dashboard"))
    refunds = FinancePaymentRefund.query.filter_by(
        school_id=school.id,
        payment_id=payment.id,
        status="posted",
    ).order_by(FinancePaymentRefund.refund_date, FinancePaymentRefund.id).all()
    refunded_total = sum((refund.amount for refund in refunds), Decimal("0.00"))
    return render_template(
        "admin/finance_receipt.html",
        school=school,
        payment=payment,
        refunds=refunds,
        refunded_total=refunded_total,
        net_received=payment.amount - refunded_total,
    )


@finance_bp.route("/configuration", methods=["POST"])
@login_required
@permission_required("finance.manage")
def configure():
    school = _school()
    try:
        action = request.form.get("action")
        success_message = "Dejinta maaliyadda waa la kaydiyey."
        if action == "account":
            account = FinanceAccount(
                school_id=school.id,
                code=str(request.form.get("code") or "").strip().upper(),
                name=str(request.form.get("name") or "").strip(),
                account_type=str(request.form.get("account_type") or "").strip(),
                normal_side=str(request.form.get("normal_side") or "").strip(),
                is_posting=request.form.get("is_posting") == "on",
                is_active=True,
            )
            if not account.code or not account.name:
                raise FinanceValidationError("Koodhka iyo magaca akoontigu waa waajib.")
            if account.account_type not in FinanceAccount.ACCOUNT_TYPES or account.normal_side not in FinanceAccount.NORMAL_SIDES:
                raise FinanceValidationError("Nooca akoontiga ama doorashada dhinaca bidix/midig sax ma aha.")
            if FinanceAccount.query.filter_by(school_id=school.id, code=account.code).first():
                raise FinanceValidationError("Koodhkan akoontigu hore ayuu uga diiwaangashan yahay dugsigan.")
            db.session.add(account)
            db.session.flush()
            _audit_finance_change(school.id, current_user.id, "account", account.id, "created", {
                "code": account.code,
                "name": account.name,
                "account_type": account.account_type,
                "normal_side": account.normal_side,
            })
            success_message = "Akoontiga cusub waa la sameeyey."
        elif action == "period":
            period = FinancePeriod(
                school_id=school.id,
                name=str(request.form.get("name") or "").strip(),
                start_date=_date(request.form.get("start_date"), "Taariikhda bilowga"),
                end_date=_date(request.form.get("end_date"), "Taariikhda dhammaadka"),
                status="open",
            )
            if not period.name:
                raise FinanceValidationError("Magaca xilliga xisaabeed waa waajib.")
            db.session.add(period)
            db.session.flush()
            _audit_finance_change(school.id, current_user.id, "finance_period", period.id, "created", {
                "name": period.name,
                "start_date": period.start_date,
                "end_date": period.end_date,
            })
            success_message = "Xilliga xisaabeed cusub waa la sameeyey."
        elif action == "posting_profile":
            configure_student_finance_posting(
                school_id=school.id,
                student_receivable_account_id=int(request.form.get("student_receivable_account_id") or 0),
                updated_by_id=current_user.id,
            )
            success_message = "Akoontiga deynta ardayda waa la kaydiyey."
        elif action in {"remove_account", "activate_account", "hard_delete_account"}:
            account = db.session.get(FinanceAccount, request.form.get("account_id", type=int))
            if not account or account.school_id != school.id:
                raise FinanceValidationError("Akoontiga la doortay lama helin.")
            if action == "activate_account":
                account.is_active = True
                success_message = "Akoontiga dib ayaa loo hawlgeliyey."
                _audit_finance_change(school.id, current_user.id, "account", account.id, "reactivated", {"code": account.code})
            elif action == "hard_delete_account":
                reason = _hard_delete_reason(account.code)
                linked_fees = FinanceFeeItem.query.filter_by(
                    school_id=school.id,
                    revenue_account_id=account.id,
                ).order_by(FinanceFeeItem.code).with_for_update().all()
                fee_ids = [fee.id for fee in linked_fees]
                invoice_count = FinanceInvoiceLine.query.filter_by(
                    school_id=school.id,
                    revenue_account_id=account.id,
                ).count()
                linked_fee_invoice_count = (
                    FinanceInvoiceLine.query.filter(
                        FinanceInvoiceLine.school_id == school.id,
                        FinanceInvoiceLine.fee_item_id.in_(fee_ids),
                    ).count() if fee_ids else 0
                )
                journal_count = FinanceJournalLine.query.filter_by(
                    school_id=school.id,
                    account_id=account.id,
                ).count()
                payment_count = FinancePayment.query.filter_by(
                    school_id=school.id,
                    deposit_account_id=account.id,
                ).count()
                refund_count = FinancePaymentRefund.query.filter_by(
                    school_id=school.id,
                    refund_account_id=account.id,
                ).count()
                adjustment_count = FinanceInvoiceAdjustment.query.filter_by(
                    school_id=school.id,
                    adjustment_account_id=account.id,
                ).count()
                child_count = FinanceAccount.query.filter_by(
                    school_id=school.id,
                    parent_id=account.id,
                ).count()
                blockers = []
                if invoice_count:
                    blockers.append(f"{invoice_count} saf biil ayaa si toos ah ugu xiran akoontiga")
                if linked_fee_invoice_count:
                    blockers.append(f"{linked_fee_invoice_count} saf biil ayaa ku xiran noocyada kharashka akoontiga")
                if journal_count:
                    blockers.append(f"{journal_count} saf journal ah ayaa akoontiga isticmaalaya")
                if payment_count:
                    blockers.append(f"{payment_count} lacag-bixin ayaa akoontiga ku xiran")
                if refund_count:
                    blockers.append(f"{refund_count} lacag-celin ayaa akoontiga ku xiran")
                if adjustment_count:
                    blockers.append(f"{adjustment_count} sixid biil ayaa akoontiga ku xiran")
                if child_count:
                    blockers.append(f"{child_count} akoon-hoosaad ayaa ku xiran")
                if blockers:
                    raise FinanceValidationError(
                        "Akoontigan si joogto ah looma tirtiri karo, sababtoo ah diiwaanno xisaabeed ayaa ku xiran: "
                        + "; ".join(blockers)
                        + ". Isticmaal ‘Jooji isticmaalka’ si taariikhda loo ilaaliyo, ama marka hore samee sixitaan xisaabeed rasmi ah."
                    )
                schedules = FinanceFeeSchedule.query.filter(
                    FinanceFeeSchedule.school_id == school.id,
                    FinanceFeeSchedule.fee_item_id.in_(fee_ids),
                ).with_for_update().all() if fee_ids else []
                profile = FinancePostingProfile.query.filter_by(
                    school_id=school.id,
                    student_receivable_account_id=account.id,
                ).with_for_update().first()
                deleted_fee_names = [f"{fee.code} · {fee.name}" for fee in linked_fees]
                deleted_schedule_count = len(schedules)
                account_id, account_code, account_name = account.id, account.code, account.name
                profile_removed = profile is not None
                for schedule in schedules:
                    db.session.delete(schedule)
                for fee in linked_fees:
                    db.session.delete(fee)
                if profile:
                    db.session.delete(profile)
                _audit_finance_change(school.id, current_user.id, "account", account_id, "hard_deleted_setup", {
                    "code": account_code,
                    "name": account_name,
                    "reason": reason,
                    "deleted_fee_items": deleted_fee_names,
                    "deleted_schedule_count": deleted_schedule_count,
                    "removed_student_receivable_profile": profile_removed,
                })
                db.session.delete(account)
                success_message = (
                    f"Akoontiga {account_code} iyo dejimihii aan diiwaan xisaabeed ku xirnayn waa la tirtiray. "
                    f"Waxaa laga saaray {len(deleted_fee_names)} nooc kharash, {deleted_schedule_count} jadwal, "
                    f"iyo dejinta deynta ardayda: {'haa' if profile_removed else 'maya'}."
                )
            else:
                profile = FinancePostingProfile.query.filter_by(
                    school_id=school.id,
                    student_receivable_account_id=account.id,
                ).first()
                active_fees = FinanceFeeItem.query.filter_by(
                    school_id=school.id,
                    revenue_account_id=account.id,
                    is_active=True,
                ).order_by(FinanceFeeItem.name).all()
                active_children = [child for child in account.children if child.is_active]
                blockers = []
                if profile:
                    blockers.append("Akoontigan ayaa ah akoontiga deynta ardayda; marka hore u dooro mid kale qaybta dejinta xisaabta.")
                if active_fees:
                    fee_names = ", ".join(fee.name for fee in active_fees)
                    blockers.append(f"Noocyadan kharashka firfircoon ayaa adeegsanaya: {fee_names}. Marka hore jooji ama u beddel akoontigooda.")
                if active_children:
                    child_names = ", ".join(child.name for child in active_children)
                    blockers.append(f"Akoon-hoosaadyadan firfircoon ayaa ku xiran: {child_names}. Marka hore jooji ama dib ugu xidh.")
                if blockers:
                    raise FinanceValidationError(
                        " Akoontiga lama tirtiri karo weli. " + " ".join(blockers)
                    )
                has_history = (
                    FinanceJournalLine.query.filter_by(school_id=school.id, account_id=account.id).first()
                    or FinanceInvoiceLine.query.filter_by(school_id=school.id, revenue_account_id=account.id).first()
                )
                has_references = FinanceFeeItem.query.filter_by(
                    school_id=school.id,
                    revenue_account_id=account.id,
                ).first()
                if has_history or has_references or account.children:
                    account.is_active = False
                    success_message = "Akoontiga waa laga joojiyey isticmaalka cusub; diiwaannadii hore waa la ilaaliyey."
                    _audit_finance_change(school.id, current_user.id, "account", account.id, "deactivated", {"code": account.code})
                else:
                    account_id, account_code = account.id, account.code
                    db.session.delete(account)
                    success_message = "Akoontiga aan weli la adeegsan waa la tirtiray."
                    _audit_finance_change(school.id, current_user.id, "account", account_id, "deleted_unused", {"code": account_code})
        elif action in {"remove_fee_item", "activate_fee_item", "hard_delete_fee_item"}:
            fee_item = db.session.get(FinanceFeeItem, request.form.get("fee_item_id", type=int))
            if not fee_item or fee_item.school_id != school.id:
                raise FinanceValidationError("Nooca kharashka la doortay lama helin.")
            if action == "activate_fee_item":
                revenue_account = db.session.get(FinanceAccount, fee_item.revenue_account_id)
                if not revenue_account or not revenue_account.is_active:
                    raise FinanceValidationError("Dib-u-hawlgelinta ka hor, dib u hawl geli akoontiga dakhliga ee noocan kharashka.")
                fee_item.is_active = True
                success_message = "Nooca kharashka dib ayaa loo hawlgeliyey."
                _audit_finance_change(school.id, current_user.id, "fee_item", fee_item.id, "reactivated", {"code": fee_item.code})
            elif action == "hard_delete_fee_item":
                reason = _hard_delete_reason(fee_item.code)
                invoice_count = FinanceInvoiceLine.query.filter_by(
                    school_id=school.id,
                    fee_item_id=fee_item.id,
                ).count()
                if invoice_count:
                    raise FinanceValidationError(
                        f"Nooca kharashkan si joogto ah looma tirtiri karo: {invoice_count} saf biil ayaa ku xiran. "
                        "Isticmaal ‘Jooji isticmaalka’ si biilladii hore iyo taariikhdoodu u sii jiraan."
                    )
                schedules = FinanceFeeSchedule.query.filter_by(
                    school_id=school.id,
                    fee_item_id=fee_item.id,
                ).with_for_update().all()
                fee_item_id, fee_code, fee_name = fee_item.id, fee_item.code, fee_item.name
                schedule_count = len(schedules)
                for schedule in schedules:
                    db.session.delete(schedule)
                _audit_finance_change(school.id, current_user.id, "fee_item", fee_item_id, "hard_deleted_setup", {
                    "code": fee_code,
                    "name": fee_name,
                    "reason": reason,
                    "deleted_schedule_count": schedule_count,
                })
                db.session.delete(fee_item)
                success_message = (
                    f"Nooca kharashka {fee_code} iyo {schedule_count} jadwal oo dejin ahaa waa la tirtiray. "
                    "Biillo ama diiwaanno xisaabeed lama tirtirin."
                )
            else:
                active_schedules = FinanceFeeSchedule.query.filter_by(
                    school_id=school.id,
                    fee_item_id=fee_item.id,
                    is_active=True,
                ).order_by(FinanceFeeSchedule.created_at.desc()).all()
                if active_schedules:
                    raise FinanceValidationError(
                        f"Nooca kharashka “{fee_item.name}” weli waxaa adeegsanaya "
                        f"{len(active_schedules)} jadwal firfircoon. Marka hore ka jooji jadwalkiisa qaybta “Jadwalka kharashka fasallada”, dabadeed halkan ku dooro “Jooji isticmaalka”."
                    )
                has_history = FinanceInvoiceLine.query.filter_by(
                    school_id=school.id,
                    fee_item_id=fee_item.id,
                ).first()
                has_schedule = FinanceFeeSchedule.query.filter_by(
                    school_id=school.id,
                    fee_item_id=fee_item.id,
                ).first()
                if has_history or has_schedule:
                    fee_item.is_active = False
                    success_message = "Nooca kharashka waa laga joojiyey isticmaalka cusub; biilladii hore waa la ilaaliyey."
                    _audit_finance_change(school.id, current_user.id, "fee_item", fee_item.id, "deactivated", {"code": fee_item.code})
                else:
                    fee_item_id, fee_item_code = fee_item.id, fee_item.code
                    db.session.delete(fee_item)
                    success_message = "Nooca kharashka aan weli la adeegsan waa la tirtiray."
                    _audit_finance_change(school.id, current_user.id, "fee_item", fee_item_id, "deleted_unused", {"code": fee_item_code})
        elif action in {"remove_schedule", "activate_schedule"}:
            schedule = db.session.get(FinanceFeeSchedule, request.form.get("schedule_id", type=int))
            if not schedule or schedule.school_id != school.id:
                raise FinanceValidationError("Jadwalka kharashka la doortay lama helin.")
            if action == "activate_schedule":
                if not schedule.fee_item.is_active:
                    raise FinanceValidationError("Marka hore dib u hawl geli nooca kharashka jadwalkan.")
                schedule.is_active = True
                success_message = "Jadwalka kharashka dib ayaa loo hawlgeliyey."
                _audit_finance_change(school.id, current_user.id, "fee_schedule", schedule.id, "reactivated", {})
            else:
                schedule.is_active = False
                success_message = "Jadwalka waa la joojiyey; biilladii hore waxba iskama beddelin."
                _audit_finance_change(school.id, current_user.id, "fee_schedule", schedule.id, "deactivated", {})
        elif action == "close_period":
            period = db.session.get(FinancePeriod, request.form.get("period_id", type=int))
            if not period or period.school_id != school.id:
                raise FinanceValidationError("Xilliga xisaabeed la doortay lama helin.")
            period.status = "closed"
            success_message = "Xilliga xisaabeed waa la xiray; diiwaannadii hore waa la ilaaliyey."
            _audit_finance_change(school.id, current_user.id, "finance_period", period.id, "closed", {"name": period.name})
        elif action == "delete_period":
            period = db.session.get(FinancePeriod, request.form.get("period_id", type=int))
            if not period or period.school_id != school.id:
                raise FinanceValidationError("Xilliga xisaabeed la doortay lama helin.")
            has_entries = (
                FinanceJournal.query.filter_by(school_id=school.id, period_id=period.id).first()
                or FinanceInvoice.query.filter_by(school_id=school.id, period_id=period.id).first()
                or FinancePayment.query.filter_by(school_id=school.id, period_id=period.id).first()
            )
            if has_entries:
                raise FinanceValidationError("Xilligan xisaabeed diiwaanno ayuu leeyahay, sidaas darteed lama tirtiri karo. Xir si aan wax cusub loogu qorin.")
            period_id, period_name = period.id, period.name
            db.session.delete(period)
            success_message = "Xilliga xisaabeed aan weli la adeegsan waa la tirtiray."
            _audit_finance_change(school.id, current_user.id, "finance_period", period_id, "deleted_unused", {"name": period_name})
        else:
            raise FinanceValidationError("Codsiga dejinta lama aqoonsan")
        db.session.commit()
        flash(success_message, "success")
    except (FinanceValidationError, ValueError) as error:
        db.session.rollback()
        flash(_finance_error_somali(error), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("Dejintan hore ayay u jirtay ama xog la mid ah ayaa isla waqtigaas la kaydiyey. Hubi koodhka oo isku day mar kale.", "warning")
    except Exception:
        db.session.rollback()
        raise
    return redirect(url_for("finance.dashboard"))


@finance_bp.route("/fee-items", methods=["POST"])
@login_required
@permission_required("finance.manage")
def create_fee_item():
    school = _school()
    try:
        fee_item = FinanceFeeItem(
            school_id=school.id,
            code=str(request.form.get("code") or "").strip().upper(),
            name=str(request.form.get("name") or "").strip(),
            revenue_account_id=int(request.form.get("revenue_account_id") or 0),
            default_amount=_decimal(request.form.get("default_amount"), "Lacagta caadiga ah"),
            frequency=str(request.form.get("frequency") or "").strip(),
            is_required=request.form.get("is_required") == "on",
            effective_from=_optional_date(request.form.get("effective_from"), "Taariikhda bilowga"),
            effective_to=_optional_date(request.form.get("effective_to"), "Taariikhda dhammaadka"),
            is_active=True,
        )
        if not fee_item.code or not fee_item.name:
            raise FinanceValidationError("Koodhka iyo magaca nooca kharashku waa waajib.")
        if FinanceFeeItem.query.filter_by(school_id=school.id, code=fee_item.code).first():
            raise FinanceValidationError("Koodhkan nooca kharashku hore ayuu uga diiwaangashan yahay dugsigan.")
        if fee_item.frequency not in FinanceFeeItem.FREQUENCY_VALUES:
            raise FinanceValidationError("Inta jeer ee kharashka la qaadayo si sax ah uma qorna.")
        revenue_account = db.session.get(FinanceAccount, fee_item.revenue_account_id)
        if (
            not revenue_account
            or revenue_account.school_id != school.id
            or not revenue_account.is_active
            or not revenue_account.is_posting
            or revenue_account.account_type != "income"
            or revenue_account.normal_side != "credit"
        ):
            raise FinanceValidationError("Waxaa loo baahan yahay akoonti dakhli oo firfircoon oo dugsigan ka tirsan.")
        db.session.add(fee_item)
        db.session.flush()
        _audit_finance_change(school.id, current_user.id, "fee_item", fee_item.id, "created", {
            "code": fee_item.code,
            "name": fee_item.name,
            "revenue_account_id": fee_item.revenue_account_id,
            "default_amount": fee_item.default_amount,
            "frequency": fee_item.frequency,
        })
        db.session.commit()
        flash("Nooca kharashka waa la sameeyey.", "success")
    except (FinanceValidationError, ValueError) as error:
        db.session.rollback()
        flash(_finance_error_somali(error), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("Nooc kharash oo koodhkan wata hore ayuu u jiraa. Hubi koodhka oo mar kale isku day.", "warning")
    except Exception:
        db.session.rollback()
        raise
    return redirect(url_for("finance.dashboard"))


@finance_bp.route("/fee-schedules", methods=["POST"])
@login_required
@permission_required("finance.manage")
def create_fee_schedule_route():
    school = _school()
    try:
        create_fee_schedule(
            school_id=school.id,
            fee_item_id=int(request.form.get("fee_item_id") or 0),
            academic_year_id=int(request.form.get("academic_year_id") or 0),
            academic_year_level_id=request.form.get("academic_year_level_id", type=int),
            academic_year_class_id=request.form.get("academic_year_class_id", type=int),
            amount=_decimal(request.form.get("amount"), "Lacagta jadwalka"),
            due_date=_optional_date(request.form.get("due_date"), "Taariikhda kama dambaysta"),
            created_by_id=current_user.id,
        )
        db.session.commit()
        flash("Jadwalka kharashka waa la kaydiyey. Biilasha weli lama samayn.", "success")
    except (FinanceValidationError, ValueError) as error:
        db.session.rollback()
        flash(_finance_error_somali(error), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("Jadwal la mid ah ayaa isla waqtigaas la kaydiyey. Dib u cusboonaysii bogga oo hubi liiska.", "warning")
    except Exception:
        db.session.rollback()
        raise
    return redirect(url_for("finance.dashboard"))


@finance_bp.route("/fee-schedules/issue", methods=["POST"])
@login_required
@permission_required("finance.post")
def issue_fee_schedule_route():
    school = _school()
    try:
        invoices = issue_fee_schedule_to_enrollments(
            school_id=school.id,
            schedule_id=int(request.form.get("schedule_id") or 0),
            period_id=int(request.form.get("period_id") or 0),
            issued_date=_date(request.form.get("issued_date"), "Taariikhda biilka"),
            issued_by_id=current_user.id,
        )
        db.session.commit()
        flash(f"{len(invoices)} biil ayaa loo sameeyey ardayda jadwalka ku jira.", "success")
    except (FinanceValidationError, ValueError) as error:
        db.session.rollback()
        flash(_finance_error_somali(error), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("Hawshan horay ayaa loo fuliyey ama xogtu way is-waafaqi weyday. Hubi biilasha ka hor intaadan mar kale dirin.", "warning")
    except Exception:
        db.session.rollback()
        raise
    return redirect(url_for("finance.dashboard"))


@finance_bp.route("/invoices", methods=["POST"])
@login_required
@permission_required("finance.post")
def issue_invoice():
    school = _school()
    student_id = request.form.get("student_id", type=int)
    try:
        invoice = issue_student_invoice(
            school_id=school.id,
            period_id=int(request.form.get("period_id") or 0),
            student_id=student_id,
            academic_year_id=request.form.get("academic_year_id", type=int),
            issued_date=_date(request.form.get("issued_date"), "Taariikhda biilka"),
            due_date=_optional_date(request.form.get("due_date"), "Taariikhda kama dambaysta"),
            currency=school.default_currency,
            description=str(request.form.get("description") or "").strip(),
            lines=[{
                "fee_item_id": request.form.get("fee_item_id", type=int),
                "quantity": request.form.get("quantity") or "1",
                "unit_amount": request.form.get("unit_amount") or None,
                "description": request.form.get("line_description") or None,
            }],
            issued_by_id=current_user.id,
            idempotency_key=request.form.get("idempotency_key") or None,
        )
        db.session.commit()
        flash(f"Biilka {invoice.invoice_number} waa la sameeyey.", "success")
    except (FinanceValidationError, ValueError) as error:
        db.session.rollback()
        flash(_finance_error_somali(error), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("Biilkan ama codsigan hore ayaa loo kaydiyey. Dib u eeg xisaab-koobka ardayga.", "warning")
    except Exception:
        db.session.rollback()
        raise
    return redirect(url_for("finance.dashboard", student_id=student_id))


@finance_bp.route("/payments", methods=["POST"])
@login_required
@permission_required("finance.post")
def record_payment():
    school = _school()
    student_id = request.form.get("student_id", type=int)
    try:
        amount = _decimal(request.form.get("amount"), "Lacagta")
        allocation_invoice_ids = request.form.getlist("allocation_invoice_id")
        allocation_amounts = request.form.getlist("allocation_amount")
        if len(allocation_invoice_ids) != len(allocation_amounts):
            raise FinanceValidationError("Safafka lacagta biillada loogu xidhayo isma waafaqaan.")
        allocations = []
        for invoice_id, allocated_amount in zip(allocation_invoice_ids, allocation_amounts):
            invoice_id = str(invoice_id or "").strip()
            allocated_amount = str(allocated_amount or "").strip()
            if not invoice_id and not allocated_amount:
                continue
            if not invoice_id or not allocated_amount:
                raise FinanceValidationError("Xidhiidh kasta oo lacag-bixineed wuxuu u baahan yahay biil iyo qaddar lacag ah.")
            allocations.append({"invoice_id": int(invoice_id), "amount": _decimal(allocated_amount, "Qaddarka biilka laga bixinayo")})
        payment = record_student_payment(
            school_id=school.id,
            period_id=int(request.form.get("period_id") or 0),
            student_id=student_id,
            deposit_account_id=int(request.form.get("deposit_account_id") or 0),
            payment_date=_date(request.form.get("payment_date"), "Taariikhda lacag-bixinta"),
            currency=school.default_currency,
            amount=amount,
            method=str(request.form.get("method") or "").strip(),
            allocations=allocations,
            received_by_id=current_user.id,
            reference_number=request.form.get("reference_number") or None,
            note=request.form.get("note") or None,
            idempotency_key=request.form.get("idempotency_key") or None,
        )
        db.session.commit()
        flash(f"Lacagta waa la diiwaangeliyey. Lambarka rasiidka: {payment.receipt_number}.", "success")
    except (FinanceValidationError, ValueError) as error:
        db.session.rollback()
        flash(_finance_error_somali(error), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("Lacag-bixintan ama rasiidkeeda hore ayaa loo kaydiyey. Hubi xisaab-koobka ka hor codsi kale.", "warning")
    except Exception:
        db.session.rollback()
        raise
    return redirect(url_for("finance.dashboard", student_id=student_id))


@finance_bp.route("/invoice-adjustments", methods=["POST"])
@login_required
@permission_required("finance.approve")
def create_invoice_adjustment():
    school = _school()
    student_id = request.form.get("student_id", type=int)
    try:
        adjustment = post_invoice_adjustment(
            school_id=school.id,
            invoice_id=int(request.form.get("invoice_id") or 0),
            adjustment_account_id=int(request.form.get("adjustment_account_id") or 0),
            adjustment_date=_date(request.form.get("adjustment_date"), "Taariikhda dhimista ama sixitaanka"),
            kind=str(request.form.get("kind") or "").strip(),
            reason=str(request.form.get("reason") or "").strip(),
            amount=_decimal(request.form.get("amount"), "Qaddarka dhimista ama sixitaanka"),
            approved_by_id=current_user.id,
        )
        db.session.commit()
        adjustment_name = {"discount": "Dhimmista", "scholarship": "Deeqda waxbarasho", "credit_note": "Cafinta deynta"}.get(adjustment.kind, "Sixitaanka")
        flash(f"{adjustment_name} waa la diiwaangeliyey.", "success")
    except (FinanceValidationError, ValueError) as error:
        db.session.rollback()
        flash(_finance_error_somali(error), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("Dhimmistan ama sixitaankan lama kaydin sababo la xiriira isku-dhac xogeed. Hubi xisaab-koobka ardayga.", "warning")
    except Exception:
        db.session.rollback()
        raise
    return redirect(url_for("finance.dashboard", student_id=student_id))


@finance_bp.route("/refunds", methods=["POST"])
@login_required
@permission_required("finance.approve")
def refund_payment():
    """Post an approved refund without removing the original receipt."""
    school = _school()
    student_id = request.form.get("student_id", type=int)
    try:
        refund = refund_student_payment(
            school_id=school.id,
            payment_id=int(request.form.get("payment_id") or 0),
            refund_account_id=int(request.form.get("refund_account_id") or 0),
            refund_date=_date(request.form.get("refund_date"), "Taariikhda lacag-celinta"),
            amount=_decimal(request.form.get("amount"), "Cadadka lacag-celinta"),
            reason=str(request.form.get("reason") or "").strip(),
            approved_by_id=current_user.id,
        )
        db.session.commit()
        flash(f"Lacag-celinta {refund.refund_number} si rasmi ah ayaa loo diiwaangeliyey.", "success")
    except (FinanceValidationError, ValueError) as error:
        db.session.rollback()
        flash(_finance_error_somali(error), "danger")
    except IntegrityError:
        db.session.rollback()
        flash("Lacag-celintan lama kaydin sababo la xiriira isku-dhac xogeed. Hubi rasiidka ka hor isku-day kale.", "warning")
    except Exception:
        db.session.rollback()
        raise
    return redirect(url_for("finance.dashboard", student_id=student_id))
