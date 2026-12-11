"""Balanced, school-scoped accounting primitives.

This module intentionally contains no invoice or payment UI yet. Operational
documents must call ``post_journal`` so every future finance workflow uses the
same validation and transaction boundary.
"""

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from uuid import uuid4

from sqlalchemy import func

from . import db
from .models import (
    AcademicYear,
    AcademicYearClass,
    AcademicYearLevel,
    FinanceAccount,
    FinanceAuditEvent,
    FinanceFeeItem,
    FinanceFeeSchedule,
    FinanceInvoiceAdjustment,
    FinanceInvoice,
    FinanceInvoiceLine,
    FinanceJournal,
    FinanceJournalLine,
    FinancePayment,
    FinancePaymentAllocation,
    FinancePaymentRefund,
    FinancePaymentRefundAllocation,
    FinancePeriod,
    FinancePostingProfile,
    School,
    Student,
    StudentEnrollment,
)


MONEY_QUANTUM = Decimal("0.01")


class FinanceValidationError(ValueError):
    """Raised when a financial journal cannot be posted safely."""


@dataclass(frozen=True)
class JournalLineInput:
    account_id: int
    debit: Decimal = Decimal("0")
    credit: Decimal = Decimal("0")
    description: str | None = None
    student_id: int | None = None


@dataclass(frozen=True)
class InvoiceLineInput:
    fee_item_id: int
    quantity: Decimal = Decimal("1")
    unit_amount: Decimal | None = None
    description: str | None = None


@dataclass(frozen=True)
class PaymentAllocationInput:
    invoice_id: int
    amount: Decimal


def money(value, *, field="amount"):
    """Normalize user/service input to a two-decimal Decimal."""
    try:
        result = Decimal(str(value)).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise FinanceValidationError(f"{field} must be a valid monetary amount") from exc
    if not result.is_finite() or result < 0:
        raise FinanceValidationError(f"{field} must not be negative or non-finite")
    return result


def _journal_number(entry_date):
    """Create a collision-resistant human-readable number without a race-prone count."""
    return f"JRN-{entry_date:%Y%m%d}-{uuid4().hex[:10].upper()}"


def _document_number(prefix, document_date):
    return f"{prefix}-{document_date:%Y%m%d}-{uuid4().hex[:10].upper()}"


def _coerce_line(value):
    if isinstance(value, JournalLineInput):
        return value
    if not isinstance(value, dict):
        raise FinanceValidationError("Each journal line must be a JournalLineInput or mapping")
    return JournalLineInput(
        account_id=value.get("account_id"),
        debit=value.get("debit", 0),
        credit=value.get("credit", 0),
        description=value.get("description"),
        student_id=value.get("student_id"),
    )


def _coerce_invoice_line(value):
    if isinstance(value, InvoiceLineInput):
        return value
    if not isinstance(value, dict):
        raise FinanceValidationError("Each invoice line must be an InvoiceLineInput or mapping")
    return InvoiceLineInput(
        fee_item_id=value.get("fee_item_id"),
        quantity=value.get("quantity", 1),
        unit_amount=value.get("unit_amount"),
        description=value.get("description"),
    )


def _coerce_allocation(value):
    if isinstance(value, PaymentAllocationInput):
        return value
    if not isinstance(value, dict):
        raise FinanceValidationError("Each payment allocation must be a PaymentAllocationInput or mapping")
    return PaymentAllocationInput(invoice_id=value.get("invoice_id"), amount=value.get("amount"))


def _require_date(value, field):
    if not isinstance(value, date):
        raise FinanceValidationError(f"{field} must be a date")
    return value


def _validate_currency(value):
    currency = str(value or "").strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise FinanceValidationError("currency must be a three-letter ISO-style code")
    return currency


def _school_currency(school_id, currency):
    school = db.session.get(School, school_id)
    if not school or not school.is_active:
        raise FinanceValidationError("Active school was not found")
    if currency != school.default_currency:
        raise FinanceValidationError(
            "Student finance currently uses the school's configured currency only"
        )
    return school


def _active_posting_account(school_id, account_id, *, field, account_type=None, normal_side=None):
    account = db.session.get(FinanceAccount, account_id)
    if not account or account.school_id != school_id:
        raise FinanceValidationError(f"{field} must belong to the active school")
    if not account.is_active or not account.is_posting:
        raise FinanceValidationError(f"{field} must be active and accept postings")
    if account_type and account.account_type != account_type:
        raise FinanceValidationError(f"{field} must be an {account_type} account")
    if normal_side and account.normal_side != normal_side:
        raise FinanceValidationError(f"{field} must have {normal_side} as its normal side")
    return account


def _student_receivable_account(school_id):
    profile = FinancePostingProfile.query.filter_by(school_id=school_id).first()
    if not profile:
        raise FinanceValidationError("Student receivable account has not been configured for this school")
    return _active_posting_account(
        school_id,
        profile.student_receivable_account_id,
        field="Student receivable account",
        account_type="asset",
        normal_side="debit",
    )


def _finance_audit(*, school_id, actor_id, entity_type, entity_id, event_type, details):
    db.session.add(FinanceAuditEvent(
        school_id=school_id,
        actor_id=actor_id,
        entity_type=entity_type,
        entity_id=entity_id,
        event_type=event_type,
        details_json=json.dumps(details or {}, sort_keys=True, default=str),
    ))


def configure_student_finance_posting(*, school_id, student_receivable_account_id, updated_by_id=None):
    """Set the explicit Accounts Receivable account used by student finance."""
    account = _active_posting_account(
        school_id,
        student_receivable_account_id,
        field="Student receivable account",
        account_type="asset",
        normal_side="debit",
    )
    profile = FinancePostingProfile.query.filter_by(school_id=school_id).first()
    if not profile:
        profile = FinancePostingProfile(
            school_id=school_id,
            student_receivable_account_id=account.id,
            updated_by_id=updated_by_id,
        )
        db.session.add(profile)
        db.session.flush()
    else:
        profile.student_receivable_account_id = account.id
        profile.updated_by_id = updated_by_id
    _finance_audit(
        school_id=school_id,
        actor_id=updated_by_id,
        entity_type="posting_profile",
        entity_id=profile.id,
        event_type="student_receivable_account_configured",
        details={"student_receivable_account_id": account.id},
    )
    return profile


def create_fee_schedule(
    *,
    school_id,
    fee_item_id,
    academic_year_id,
    amount,
    academic_year_level_id=None,
    academic_year_class_id=None,
    due_date=None,
    created_by_id=None,
):
    """Define a school/year fee expectation without issuing any student charge."""
    amount = money(amount, field="schedule amount")
    fee_item = db.session.get(FinanceFeeItem, fee_item_id)
    if not fee_item or fee_item.school_id != school_id:
        raise FinanceValidationError("Fee item must belong to the active school")
    if not fee_item.is_active:
        raise FinanceValidationError("Inactive fee item cannot be scheduled")
    academic_year = db.session.get(AcademicYear, academic_year_id)
    if not academic_year:
        raise FinanceValidationError("Academic year does not exist")
    level = None
    if academic_year_level_id:
        level = db.session.get(AcademicYearLevel, academic_year_level_id)
        if not level or level.academic_year_id != academic_year.id:
            raise FinanceValidationError("Selected level does not belong to the academic year")
    if academic_year_class_id:
        academic_class = db.session.get(AcademicYearClass, academic_year_class_id)
        if not academic_class:
            raise FinanceValidationError("Academic class does not exist")
        if academic_class.academic_year_level.academic_year_id != academic_year.id:
            raise FinanceValidationError("Selected class does not belong to the academic year")
        if level and academic_class.academic_year_level_id != level.id:
            raise FinanceValidationError("Selected class does not belong to the selected level")
        if not level:
            level = academic_class.academic_year_level
    if due_date is not None:
        due_date = _require_date(due_date, "due_date")

    schedule = FinanceFeeSchedule(
        school_id=school_id,
        fee_item_id=fee_item.id,
        academic_year_id=academic_year.id,
        academic_year_level_id=level.id if level else None,
        academic_year_class_id=academic_year_class_id or None,
        amount=amount,
        due_date=due_date,
        is_active=True,
    )
    db.session.add(schedule)
    db.session.flush()
    _finance_audit(
        school_id=school_id,
        actor_id=created_by_id,
        entity_type="fee_schedule",
        entity_id=schedule.id,
        event_type="created",
        details={
            "fee_item_id": fee_item.id,
            "academic_year_id": academic_year.id,
            "academic_year_level_id": level.id if level else None,
            "academic_year_class_id": academic_year_class_id or None,
            "amount": str(amount),
            "due_date": due_date,
        },
    )
    return schedule


def issue_fee_schedule_to_enrollments(
    *,
    school_id,
    schedule_id,
    period_id,
    issued_date,
    issued_by_id=None,
):
    """Issue one idempotent invoice per matching active enrollment.

    This function does not commit. A caller must commit once after every
    student succeeds, so a bad scope or blocked period cannot leave a
    partially-generated class invoice batch behind.
    """
    issued_date = _require_date(issued_date, "issued_date")
    schedule = db.session.get(FinanceFeeSchedule, schedule_id)
    if not schedule or schedule.school_id != school_id or not schedule.is_active:
        raise FinanceValidationError("Active fee schedule was not found for this school")
    enrollment_query = StudentEnrollment.query.filter(
        StudentEnrollment.academic_year_id == schedule.academic_year_id,
        StudentEnrollment.status == "active",
    )
    if schedule.academic_year_level_id:
        enrollment_query = enrollment_query.filter(
            StudentEnrollment.academic_year_level_id == schedule.academic_year_level_id
        )
    if schedule.academic_year_class_id:
        enrollment_query = enrollment_query.filter(
            StudentEnrollment.academic_year_class_id == schedule.academic_year_class_id
        )
    enrollments = enrollment_query.order_by(StudentEnrollment.student_id.asc()).all()
    if not enrollments:
        raise FinanceValidationError("Jadwalkan ma laha arday firfircoon oo scope-kan ku jira")

    issued = []
    for enrollment in enrollments:
        invoice = issue_student_invoice(
            school_id=school_id,
            period_id=period_id,
            student_id=enrollment.student_id,
            academic_year_id=schedule.academic_year_id,
            issued_date=issued_date,
            due_date=schedule.due_date,
            currency=schedule.school.default_currency,
            description=f"{schedule.fee_item.name} · {schedule.academic_year.name}",
            lines=[{
                "fee_item_id": schedule.fee_item_id,
                "quantity": 1,
                "unit_amount": schedule.amount,
                "description": schedule.fee_item.name,
            }],
            issued_by_id=issued_by_id,
            idempotency_key=(
                f"fee-schedule:{schedule.id}:issued:{issued_date.isoformat()}:"
                f"student:{enrollment.student_id}"
            ),
        )
        issued.append(invoice)
    return issued


def post_journal(
    *,
    school_id,
    period_id,
    entry_date,
    currency,
    description,
    source_type,
    lines,
    source_id=None,
    posted_by_id=None,
):
    """Validate and stage one posted journal in the caller's transaction.

    The function flushes but does not commit. A caller that is creating an
    invoice/payment must add its source document and call this function inside
    the same transaction, then commit once. Any exception must be followed by
    a rollback by the caller.
    """
    if not isinstance(entry_date, date):
        raise FinanceValidationError("entry_date must be a date")
    currency = str(currency or "").strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise FinanceValidationError("currency must be a three-letter ISO-style code")
    description = str(description or "").strip()
    source_type = str(source_type or "").strip()
    if not description:
        raise FinanceValidationError("description is required")
    if not source_type:
        raise FinanceValidationError("source_type is required")

    period = db.session.get(FinancePeriod, period_id)
    if not period or period.school_id != school_id:
        raise FinanceValidationError("The financial period does not belong to this school")
    if period.status != "open":
        raise FinanceValidationError("The financial period is not open")
    if not period.start_date <= entry_date <= period.end_date:
        raise FinanceValidationError("The journal date is outside the financial period")

    normalized = []
    for raw_line in lines or []:
        line = _coerce_line(raw_line)
        if not line.account_id:
            raise FinanceValidationError("Every journal line needs an account")
        debit = money(line.debit, field="debit")
        credit = money(line.credit, field="credit")
        if (debit > 0) == (credit > 0):
            raise FinanceValidationError("Each line must contain debit or credit, not both or neither")
        normalized.append((line, debit, credit))
    if len(normalized) < 2:
        raise FinanceValidationError("A journal needs at least two lines")

    account_ids = {line.account_id for line, _debit, _credit in normalized}
    accounts = {
        account.id: account
        for account in FinanceAccount.query.filter(
            FinanceAccount.school_id == school_id,
            FinanceAccount.id.in_(account_ids),
        ).all()
    }
    if len(accounts) != len(account_ids):
        raise FinanceValidationError("Every account must belong to the active school")
    inactive = [account.code for account in accounts.values() if not account.is_active or not account.is_posting]
    if inactive:
        raise FinanceValidationError("Non-posting or inactive accounts cannot receive journal lines: " + ", ".join(sorted(inactive)))

    total_debit = sum((debit for _line, debit, _credit in normalized), Decimal("0"))
    total_credit = sum((credit for _line, _debit, credit in normalized), Decimal("0"))
    if total_debit != total_credit:
        raise FinanceValidationError(
            f"Journal is not balanced: debit {total_debit} != credit {total_credit}"
        )

    journal = FinanceJournal(
        school_id=school_id,
        period_id=period_id,
        journal_number=_journal_number(entry_date),
        entry_date=entry_date,
        currency=currency,
        description=description,
        source_type=source_type,
        source_id=source_id,
        status="posted",
        posted_at=datetime.utcnow(),
        posted_by_id=posted_by_id,
    )
    db.session.add(journal)
    db.session.flush()

    for line_number, (line, debit, credit) in enumerate(normalized, start=1):
        db.session.add(FinanceJournalLine(
            school_id=school_id,
            journal_id=journal.id,
            account_id=line.account_id,
            line_number=line_number,
            description=(line.description or description).strip(),
            debit=debit,
            credit=credit,
            student_id=line.student_id,
        ))
    db.session.flush()
    return journal


def journal_totals(journal):
    """Return normalized totals for a journal or journal-like line collection."""
    debit = sum((money(line.debit, field="debit") for line in journal.lines), Decimal("0"))
    credit = sum((money(line.credit, field="credit") for line in journal.lines), Decimal("0"))
    return {"debit": debit, "credit": credit, "balanced": debit == credit}


def assert_journal_balanced(journal):
    totals = journal_totals(journal)
    if not totals["balanced"] or totals["debit"] == 0:
        raise FinanceValidationError("The journal is not balanced")
    return totals


def _payment_refunded_total(payment_id, *, as_of=None):
    """Return posted refund value for a receipt, without mutating its history."""
    query = FinancePaymentRefund.query.filter_by(payment_id=payment_id, status="posted")
    if as_of is not None:
        query = query.filter(FinancePaymentRefund.refund_date <= as_of)
    total = db.session.query(func.coalesce(func.sum(FinancePaymentRefund.amount), 0)).filter(
        FinancePaymentRefund.id.in_(query.with_entities(FinancePaymentRefund.id))
    ).scalar()
    return money(total, field="refunded payment amount")


def _payment_allocation_refunded_total(payment_allocation_id, *, as_of=None):
    """Return the part of one original allocation that has been returned."""
    query = (
        FinancePaymentRefundAllocation.query
        .join(FinancePaymentRefund, FinancePaymentRefund.id == FinancePaymentRefundAllocation.refund_id)
        .filter(
            FinancePaymentRefundAllocation.payment_allocation_id == payment_allocation_id,
            FinancePaymentRefund.status == "posted",
        )
    )
    if as_of is not None:
        query = query.filter(FinancePaymentRefund.refund_date <= as_of)
    total = db.session.query(func.coalesce(func.sum(FinancePaymentRefundAllocation.amount), 0)).filter(
        FinancePaymentRefundAllocation.id.in_(query.with_entities(FinancePaymentRefundAllocation.id))
    ).scalar()
    return money(total, field="refunded allocation amount")


def _invoice_allocated_total(invoice_id, *, as_of=None):
    """Return net receipt allocations after any posted refunds."""
    query = (
        FinancePaymentAllocation.query
        .join(FinancePayment, FinancePayment.id == FinancePaymentAllocation.payment_id)
        .filter(
            FinancePaymentAllocation.invoice_id == invoice_id,
            FinancePayment.status.in_(("posted", "refunded")),
        )
    )
    if as_of is not None:
        query = query.filter(FinancePayment.payment_date <= as_of)
    return sum(
        (
            money(allocation.amount, field="allocated amount")
            - _payment_allocation_refunded_total(allocation.id, as_of=as_of)
            for allocation in query.all()
        ),
        Decimal("0.00"),
    )


def _invoice_adjustment_total(invoice_id, *, as_of=None):
    query = FinanceInvoiceAdjustment.query.filter_by(invoice_id=invoice_id, status="posted")
    if as_of is not None:
        query = query.filter(FinanceInvoiceAdjustment.adjustment_date <= as_of)
    total = db.session.query(func.coalesce(func.sum(FinanceInvoiceAdjustment.amount), 0)).filter(
        FinanceInvoiceAdjustment.id.in_(query.with_entities(FinanceInvoiceAdjustment.id))
    ).scalar()
    return money(total, field="adjustment amount")


def invoice_balance(invoice, *, as_of=None):
    """Return the remaining amount for one invoice from posted allocations."""
    if not invoice or not invoice.id:
        raise FinanceValidationError("A saved invoice is required")
    if invoice.status == "voided":
        return Decimal("0.00")
    return (
        money(invoice.total_amount, field="invoice total")
        - _invoice_adjustment_total(invoice.id, as_of=as_of)
        - _invoice_allocated_total(invoice.id, as_of=as_of)
    )


def invoice_status(invoice, *, as_of=None):
    """Derive the visible status without changing historical invoice amounts."""
    if invoice.status in {"voided", "credited"}:
        return invoice.status
    adjustment_total = _invoice_adjustment_total(invoice.id, as_of=as_of)
    allocation_total = _invoice_allocated_total(invoice.id, as_of=as_of)
    balance = money(invoice.total_amount, field="invoice total") - adjustment_total - allocation_total
    if balance <= Decimal("0.00"):
        return "paid" if allocation_total > Decimal("0.00") else "credited"
    if allocation_total > Decimal("0.00"):
        return "partially_paid"
    today = as_of or date.today()
    if invoice.due_date and invoice.due_date < today:
        return "overdue"
    return "issued"


def _refresh_invoice_status(invoice):
    if invoice.status not in {"voided", "credited"}:
        invoice.status = invoice_status(invoice)
    return invoice.status


def issue_student_invoice(
    *,
    school_id,
    period_id,
    student_id,
    issued_date,
    due_date,
    currency,
    description,
    lines,
    academic_year_id=None,
    issued_by_id=None,
    idempotency_key=None,
):
    """Create and post one student invoice in the caller's transaction.

    The invoice and its debit/credit journal either both persist or both roll
    back. The function deliberately does not commit.
    """
    issued_date = _require_date(issued_date, "issued_date")
    if due_date is not None:
        due_date = _require_date(due_date, "due_date")
        if due_date < issued_date:
            raise FinanceValidationError("due_date cannot be before issued_date")
    currency = _validate_currency(currency)
    _school_currency(school_id, currency)
    description = str(description or "").strip()
    if not description:
        raise FinanceValidationError("description is required")
    key = str(idempotency_key or "").strip() or None
    if key:
        existing = FinanceInvoice.query.filter_by(school_id=school_id, idempotency_key=key).first()
        if existing:
            return existing

    if not db.session.get(Student, student_id):
        raise FinanceValidationError("Student does not exist")
    receivable_account = _student_receivable_account(school_id)

    normalized = []
    for raw_line in lines or []:
        line = _coerce_invoice_line(raw_line)
        if not line.fee_item_id:
            raise FinanceValidationError("Every invoice line needs a fee item")
        fee_item = db.session.get(FinanceFeeItem, line.fee_item_id)
        if not fee_item or fee_item.school_id != school_id:
            raise FinanceValidationError("Every fee item must belong to the active school")
        if not fee_item.is_active:
            raise FinanceValidationError(f"Fee item {fee_item.code} is inactive")
        if fee_item.effective_from and issued_date < fee_item.effective_from:
            raise FinanceValidationError(f"Fee item {fee_item.code} is not active on the issue date")
        if fee_item.effective_to and issued_date > fee_item.effective_to:
            raise FinanceValidationError(f"Fee item {fee_item.code} is no longer active on the issue date")
        revenue_account = _active_posting_account(
            school_id,
            fee_item.revenue_account_id,
            field=f"Revenue account for fee item {fee_item.code}",
            account_type="income",
            normal_side="credit",
        )
        quantity = money(line.quantity, field="quantity")
        if quantity <= 0:
            raise FinanceValidationError("quantity must be greater than zero")
        unit_amount = money(
            fee_item.default_amount if line.unit_amount is None else line.unit_amount,
            field="unit_amount",
        )
        line_total = (quantity * unit_amount).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
        if line_total <= 0:
            raise FinanceValidationError("Each invoice line must have a positive total")
        normalized.append((line, fee_item, revenue_account, quantity, unit_amount, line_total))
    if not normalized:
        raise FinanceValidationError("An invoice needs at least one line")

    total_amount = sum((line_total for *_values, line_total in normalized), Decimal("0"))
    invoice = FinanceInvoice(
        school_id=school_id,
        student_id=student_id,
        academic_year_id=academic_year_id,
        period_id=period_id,
        invoice_number=_document_number("INV", issued_date),
        issued_date=issued_date,
        due_date=due_date,
        currency=currency,
        description=description,
        total_amount=total_amount,
        status="issued",
        issued_by_id=issued_by_id,
        idempotency_key=key,
    )
    db.session.add(invoice)
    db.session.flush()

    for line_number, (line, fee_item, revenue_account, quantity, unit_amount, line_total) in enumerate(normalized, start=1):
        db.session.add(FinanceInvoiceLine(
            school_id=school_id,
            invoice_id=invoice.id,
            fee_item_id=fee_item.id,
            revenue_account_id=revenue_account.id,
            line_number=line_number,
            description=(line.description or fee_item.name).strip(),
            quantity=quantity,
            unit_amount=unit_amount,
            line_total=line_total,
        ))
    db.session.flush()

    journal_lines = [
        JournalLineInput(
            account_id=receivable_account.id,
            debit=total_amount,
            description=f"Invoice {invoice.invoice_number}",
            student_id=student_id,
        )
    ]
    journal_lines.extend(
        JournalLineInput(
            account_id=revenue_account.id,
            credit=line_total,
            description=(line.description or fee_item.name).strip(),
            student_id=student_id,
        )
        for line, fee_item, revenue_account, _quantity, _unit_amount, line_total in normalized
    )
    journal = post_journal(
        school_id=school_id,
        period_id=period_id,
        entry_date=issued_date,
        currency=currency,
        description=f"Invoice {invoice.invoice_number}: {description}",
        source_type="student_invoice",
        source_id=invoice.id,
        lines=journal_lines,
        posted_by_id=issued_by_id,
    )
    invoice.issued_journal_id = journal.id
    _finance_audit(
        school_id=school_id,
        actor_id=issued_by_id,
        entity_type="invoice",
        entity_id=invoice.id,
        event_type="issued",
        details={
            "invoice_number": invoice.invoice_number,
            "student_id": student_id,
            "currency": currency,
            "total_amount": str(total_amount),
            "journal_id": journal.id,
        },
    )
    return invoice


def post_invoice_adjustment(
    *,
    school_id,
    invoice_id,
    adjustment_account_id,
    adjustment_date,
    kind,
    reason,
    amount,
    approved_by_id=None,
):
    """Post a controlled reduction against an issued invoice without rewriting it."""
    adjustment_date = _require_date(adjustment_date, "adjustment_date")
    kind = str(kind or "").strip()
    if kind not in FinanceInvoiceAdjustment.KIND_VALUES:
        raise FinanceValidationError("adjustment kind is not supported")
    reason = str(reason or "").strip()
    if not reason:
        raise FinanceValidationError("adjustment reason is required")
    amount = money(amount, field="adjustment amount")
    if amount <= 0:
        raise FinanceValidationError("adjustment amount must be greater than zero")
    invoice = db.session.get(FinanceInvoice, invoice_id)
    if not invoice or invoice.school_id != school_id:
        raise FinanceValidationError("Invoice does not belong to the active school")
    if invoice.status in {"voided", "credited"}:
        raise FinanceValidationError("A voided or credited invoice cannot be adjusted")
    if invoice.currency != invoice.period.school.default_currency:
        # Multi-currency adjustments need an exchange-rate snapshot, which is
        # deliberately not part of the first student-finance release.
        raise FinanceValidationError("Invoice currency is not supported by the school posting profile")
    if amount > invoice_balance(invoice):
        raise FinanceValidationError("Adjustment exceeds the invoice balance")
    account = _active_posting_account(
        school_id,
        adjustment_account_id,
        field="Adjustment account",
    )
    if kind in {"discount", "credit_note"} and account.account_type != "income":
        raise FinanceValidationError("Discount iyo credit note waxay u baahan yihiin income/contra-income account")
    if kind == "scholarship" and account.account_type != "expense":
        raise FinanceValidationError("Scholarship wuxuu u baahan yahay expense account")

    adjustment = FinanceInvoiceAdjustment(
        school_id=school_id,
        invoice_id=invoice.id,
        adjustment_account_id=account.id,
        adjustment_number=_document_number("ADJ", adjustment_date),
        adjustment_date=adjustment_date,
        kind=kind,
        reason=reason,
        amount=amount,
        status="posted",
        # The journal reference is populated immediately after post_journal.
        posted_journal_id=None,
        approved_by_id=approved_by_id,
    )
    db.session.add(adjustment)
    db.session.flush()
    receivable_account = _student_receivable_account(school_id)
    journal = post_journal(
        school_id=school_id,
        period_id=invoice.period_id,
        entry_date=adjustment_date,
        currency=invoice.currency,
        description=f"{kind.replace('_', ' ').title()} {adjustment.adjustment_number} for {invoice.invoice_number}",
        source_type="invoice_adjustment",
        source_id=adjustment.id,
        lines=[
            JournalLineInput(
                account_id=account.id,
                debit=amount,
                description=reason,
                student_id=invoice.student_id,
            ),
            JournalLineInput(
                account_id=receivable_account.id,
                credit=amount,
                description=reason,
                student_id=invoice.student_id,
            ),
        ],
        posted_by_id=approved_by_id,
    )
    adjustment.posted_journal_id = journal.id
    _refresh_invoice_status(invoice)
    _finance_audit(
        school_id=school_id,
        actor_id=approved_by_id,
        entity_type="invoice_adjustment",
        entity_id=adjustment.id,
        event_type="posted",
        details={
            "invoice_id": invoice.id,
            "adjustment_number": adjustment.adjustment_number,
            "kind": kind,
            "amount": str(amount),
            "journal_id": journal.id,
        },
    )
    return adjustment


def record_student_payment(
    *,
    school_id,
    period_id,
    student_id,
    deposit_account_id,
    payment_date,
    currency,
    amount,
    method,
    allocations=None,
    received_by_id=None,
    reference_number=None,
    note=None,
    idempotency_key=None,
):
    """Receive student money and optionally allocate it across issued invoices."""
    payment_date = _require_date(payment_date, "payment_date")
    currency = _validate_currency(currency)
    _school_currency(school_id, currency)
    amount = money(amount, field="payment amount")
    if amount <= 0:
        raise FinanceValidationError("payment amount must be greater than zero")
    method = str(method or "").strip()
    if method not in FinancePayment.METHOD_VALUES:
        raise FinanceValidationError("payment method is not supported")
    key = str(idempotency_key or "").strip() or None
    if key:
        existing = FinancePayment.query.filter_by(school_id=school_id, idempotency_key=key).first()
        if existing:
            return existing
    if not db.session.get(Student, student_id):
        raise FinanceValidationError("Student does not exist")

    receivable_account = _student_receivable_account(school_id)
    deposit_account = _active_posting_account(
        school_id,
        deposit_account_id,
        field="Deposit account",
        account_type="asset",
        normal_side="debit",
    )
    normalized_allocations = []
    seen_invoice_ids = set()
    for raw_allocation in allocations or []:
        allocation = _coerce_allocation(raw_allocation)
        if not allocation.invoice_id or allocation.invoice_id in seen_invoice_ids:
            raise FinanceValidationError("Each payment invoice allocation must appear once")
        seen_invoice_ids.add(allocation.invoice_id)
        allocated = money(allocation.amount, field="allocation amount")
        if allocated <= 0:
            raise FinanceValidationError("allocation amount must be greater than zero")
        invoice = db.session.get(FinanceInvoice, allocation.invoice_id)
        if not invoice or invoice.school_id != school_id or invoice.student_id != student_id:
            raise FinanceValidationError("Allocated invoice must belong to this student and school")
        if invoice.currency != currency:
            raise FinanceValidationError("Payment and allocated invoices must use the same currency")
        if invoice.status in {"voided", "credited"}:
            raise FinanceValidationError("A voided or credited invoice cannot receive a payment")
        if allocated > invoice_balance(invoice):
            raise FinanceValidationError(f"Allocation exceeds the balance of invoice {invoice.invoice_number}")
        normalized_allocations.append((invoice, allocated))
    allocation_total = sum((allocated for _invoice, allocated in normalized_allocations), Decimal("0"))
    if allocation_total > amount:
        raise FinanceValidationError("Allocated amount cannot exceed payment amount")

    payment = FinancePayment(
        school_id=school_id,
        student_id=student_id,
        period_id=period_id,
        deposit_account_id=deposit_account.id,
        payment_number=_document_number("PAY", payment_date),
        receipt_number=_document_number("RCT", payment_date),
        payment_date=payment_date,
        currency=currency,
        amount=amount,
        method=method,
        reference_number=(str(reference_number).strip() if reference_number else None),
        note=(str(note).strip() if note else None),
        status="posted",
        received_by_id=received_by_id,
        idempotency_key=key,
    )
    db.session.add(payment)
    db.session.flush()
    journal = post_journal(
        school_id=school_id,
        period_id=period_id,
        entry_date=payment_date,
        currency=currency,
        description=f"Payment {payment.receipt_number}",
        source_type="student_payment",
        source_id=payment.id,
        lines=[
            JournalLineInput(
                account_id=deposit_account.id,
                debit=amount,
                description=f"Receipt {payment.receipt_number}",
                student_id=student_id,
            ),
            JournalLineInput(
                account_id=receivable_account.id,
                credit=amount,
                description=f"Receipt {payment.receipt_number}",
                student_id=student_id,
            ),
        ],
        posted_by_id=received_by_id,
    )
    payment.posted_journal_id = journal.id
    for invoice, allocated in normalized_allocations:
        db.session.add(FinancePaymentAllocation(
            school_id=school_id,
            payment_id=payment.id,
            invoice_id=invoice.id,
            amount=allocated,
        ))
    db.session.flush()
    for invoice, _allocated in normalized_allocations:
        _refresh_invoice_status(invoice)
    _finance_audit(
        school_id=school_id,
        actor_id=received_by_id,
        entity_type="payment",
        entity_id=payment.id,
        event_type="received",
        details={
            "payment_number": payment.payment_number,
            "receipt_number": payment.receipt_number,
            "student_id": student_id,
            "currency": currency,
            "amount": str(amount),
            "allocated_amount": str(allocation_total),
            "journal_id": journal.id,
        },
    )
    return payment


def refund_student_payment(
    *,
    school_id,
    payment_id,
    refund_account_id,
    refund_date,
    amount,
    reason,
    approved_by_id=None,
):
    """Return received money through a new journal, never by deleting a receipt.

    Allocated money is reversed from its original invoice allocations in their
    saved order. Any balance beyond allocated value reverses an advance credit.
    This keeps both the accounts-receivable journal and student statement
    reconcilable after a partial or full refund.
    """
    refund_date = _require_date(refund_date, "refund_date")
    amount = money(amount, field="refund amount")
    if amount <= 0:
        raise FinanceValidationError("refund amount must be greater than zero")
    reason = str(reason or "").strip()
    if not reason:
        raise FinanceValidationError("refund reason is required")

    payment = FinancePayment.query.filter_by(id=payment_id).with_for_update().first()
    if not payment or payment.school_id != school_id:
        raise FinanceValidationError("Payment does not belong to the active school")
    if payment.status not in {"posted", "refunded"}:
        raise FinanceValidationError("Only a posted payment can be refunded")
    if refund_date < payment.payment_date:
        raise FinanceValidationError("refund_date cannot be before the payment date")
    available = money(payment.amount, field="payment amount") - _payment_refunded_total(payment.id)
    if amount > available:
        raise FinanceValidationError("Refund exceeds the remaining value of this receipt")
    refund_account = _active_posting_account(
        school_id,
        refund_account_id,
        field="Refund account",
        account_type="asset",
        normal_side="debit",
    )
    receivable_account = _student_receivable_account(school_id)

    remaining = amount
    reversals = []
    for allocation in payment.allocations:
        available_allocation = money(allocation.amount, field="allocated amount") - _payment_allocation_refunded_total(allocation.id)
        if available_allocation <= 0:
            continue
        reversal = min(remaining, available_allocation)
        reversals.append((allocation, reversal))
        remaining -= reversal
        if remaining <= 0:
            break

    refund = FinancePaymentRefund(
        school_id=school_id,
        payment_id=payment.id,
        refund_account_id=refund_account.id,
        refund_number=_document_number("RFD", refund_date),
        refund_date=refund_date,
        amount=amount,
        reason=reason,
        status="posted",
        posted_journal_id=None,
        approved_by_id=approved_by_id,
    )
    db.session.add(refund)
    db.session.flush()
    journal = post_journal(
        school_id=school_id,
        period_id=payment.period_id,
        entry_date=refund_date,
        currency=payment.currency,
        description=f"Refund {refund.refund_number} for {payment.receipt_number}",
        source_type="student_payment_refund",
        source_id=refund.id,
        lines=[
            JournalLineInput(
                account_id=receivable_account.id,
                debit=amount,
                description=reason,
                student_id=payment.student_id,
            ),
            JournalLineInput(
                account_id=refund_account.id,
                credit=amount,
                description=reason,
                student_id=payment.student_id,
            ),
        ],
        posted_by_id=approved_by_id,
    )
    refund.posted_journal_id = journal.id
    for allocation, reversal in reversals:
        db.session.add(FinancePaymentRefundAllocation(
            school_id=school_id,
            refund_id=refund.id,
            payment_allocation_id=allocation.id,
            amount=reversal,
        ))
    db.session.flush()
    for allocation, _reversal in reversals:
        _refresh_invoice_status(allocation.invoice)

    if _payment_refunded_total(payment.id) >= money(payment.amount, field="payment amount"):
        payment.status = "refunded"
    _finance_audit(
        school_id=school_id,
        actor_id=approved_by_id,
        entity_type="payment_refund",
        entity_id=refund.id,
        event_type="posted",
        details={
            "refund_number": refund.refund_number,
            "payment_id": payment.id,
            "receipt_number": payment.receipt_number,
            "student_id": payment.student_id,
            "currency": payment.currency,
            "amount": str(amount),
            "reversed_allocation_amount": str(sum((value for _allocation, value in reversals), Decimal("0.00"))),
            "journal_id": journal.id,
        },
    )
    return refund


def student_finance_statement(*, school_id, student_id, as_of=None):
    """Return a reconciled, UI-neutral statement for one student's finance view."""
    if not db.session.get(Student, student_id):
        raise FinanceValidationError("Student does not exist")
    cutoff = as_of or date.today()
    invoices = (
        FinanceInvoice.query.filter(
            FinanceInvoice.school_id == school_id,
            FinanceInvoice.student_id == student_id,
            FinanceInvoice.issued_date <= cutoff,
        )
        .order_by(FinanceInvoice.issued_date.asc(), FinanceInvoice.id.asc())
        .all()
    )
    payments = (
        FinancePayment.query.filter(
            FinancePayment.school_id == school_id,
            FinancePayment.student_id == student_id,
            FinancePayment.payment_date <= cutoff,
            FinancePayment.status.in_(("posted", "refunded")),
        )
        .order_by(FinancePayment.payment_date.asc(), FinancePayment.id.asc())
        .all()
    )
    refunds = (
        FinancePaymentRefund.query
        .join(FinancePayment, FinancePayment.id == FinancePaymentRefund.payment_id)
        .filter(
            FinancePaymentRefund.school_id == school_id,
            FinancePayment.student_id == student_id,
            FinancePaymentRefund.refund_date <= cutoff,
            FinancePaymentRefund.status == "posted",
        )
        .order_by(FinancePaymentRefund.refund_date.asc(), FinancePaymentRefund.id.asc())
        .all()
    )
    invoice_rows = []
    billed = Decimal("0.00")
    allocated = Decimal("0.00")
    adjusted = Decimal("0.00")
    for invoice in invoices:
        if invoice.status == "voided":
            continue
        invoice_total = money(invoice.total_amount, field="invoice total")
        invoice_allocated = _invoice_allocated_total(invoice.id, as_of=cutoff)
        invoice_adjusted = _invoice_adjustment_total(invoice.id, as_of=cutoff)
        billed += invoice_total
        allocated += invoice_allocated
        adjusted += invoice_adjusted
        invoice_rows.append({
            "invoice": invoice,
            "total": invoice_total,
            "allocated": invoice_allocated,
            "adjusted": invoice_adjusted,
            "balance": invoice_total - invoice_adjusted - invoice_allocated,
            "status": invoice_status(invoice, as_of=cutoff),
        })
    refunded = sum(
        (_payment_refunded_total(payment.id, as_of=cutoff) for payment in payments),
        Decimal("0.00"),
    )
    payment_rows = []
    for payment in payments:
        payment_refunded = _payment_refunded_total(payment.id, as_of=cutoff)
        payment_rows.append({
            "payment": payment,
            "refunded": payment_refunded,
            "net": money(payment.amount, field="payment amount") - payment_refunded,
        })
    received = sum((money(payment.amount, field="payment amount") for payment in payments), Decimal("0.00")) - refunded
    return {
        "school_id": school_id,
        "student_id": student_id,
        "as_of": cutoff,
        "invoices": invoice_rows,
        "payments": payments,
        "payment_rows": payment_rows,
        "refunds": refunds,
        "total_billed": billed,
        "total_allocated": allocated,
        "total_adjusted": adjusted,
        "total_received": received,
        "total_refunded": refunded,
        "balance": billed - adjusted - received,
        "unallocated_credit": received - allocated,
    }


def school_outstanding_balance(*, school_id, as_of=None):
    """Sum live invoice balances rather than original face values."""
    cutoff = as_of or date.today()
    invoices = FinanceInvoice.query.filter(
        FinanceInvoice.school_id == school_id,
        FinanceInvoice.issued_date <= cutoff,
        FinanceInvoice.status.notin_(("voided", "credited")),
    ).all()
    return sum((invoice_balance(invoice, as_of=cutoff) for invoice in invoices), Decimal("0.00"))


def school_arrears(*, school_id, as_of=None, limit=20):
    """Return students with overdue, non-zero balances for the finance dashboard."""
    cutoff = as_of or date.today()
    invoices = (
        FinanceInvoice.query.filter(
            FinanceInvoice.school_id == school_id,
            FinanceInvoice.status.notin_(["voided", "credited"]),
            FinanceInvoice.due_date.isnot(None),
            FinanceInvoice.due_date < cutoff,
        )
        .order_by(FinanceInvoice.due_date.asc(), FinanceInvoice.id.asc())
        .all()
    )
    students = {}
    for invoice in invoices:
        balance = invoice_balance(invoice, as_of=cutoff)
        if balance <= Decimal("0.00"):
            continue
        entry = students.setdefault(invoice.student_id, {
            "student": invoice.student,
            "currency": invoice.currency,
            "balance": Decimal("0.00"),
            "oldest_due_date": invoice.due_date,
            "invoice_count": 0,
        })
        entry["balance"] += balance
        entry["invoice_count"] += 1
        entry["oldest_due_date"] = min(entry["oldest_due_date"], invoice.due_date)
    return sorted(
        students.values(),
        key=lambda item: (-item["balance"], item["oldest_due_date"], item["student"].full_name.casefold()),
    )[:max(1, int(limit))]
