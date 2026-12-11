"""Regression tests for student invoices, payments, allocations and journals."""

import unittest
from datetime import date
from decimal import Decimal

from app import create_app, db
from app.finance_accounting import (
    FinanceValidationError,
    configure_student_finance_posting,
    create_fee_schedule,
    invoice_balance,
    issue_fee_schedule_to_enrollments,
    issue_student_invoice,
    post_invoice_adjustment,
    record_student_payment,
    refund_student_payment,
    school_arrears,
    school_outstanding_balance,
    student_finance_statement,
)
from app.models import (
    AcademicYear,
    AcademicYearClass,
    AcademicYearLevel,
    FinanceAccount,
    FinanceAuditEvent,
    FinanceFeeItem,
    FinanceInvoice,
    FinanceJournal,
    FinancePayment,
    FinancePeriod,
    School,
    Student,
    StudentEnrollment,
    User,
)


class FinancePhaseTwoTestConfig:
    TESTING = True
    SECRET_KEY = "student-finance-phase-two"
    WTF_CSRF_ENABLED = False
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_TRACK_MODIFICATIONS = False


class StudentFinancePhaseTwoTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(FinancePhaseTwoTestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.session.remove()
        db.drop_all()
        db.create_all()

        self.user = User(username="finance-phase-two", full_name="Finance Phase Two", role="super_admin", is_active=True)
        self.user.set_password("finance-phase-two-password")
        self.school = School(name="Finance School", slug="finance-school", code="FS", default_currency="USD")
        self.other_school = School(name="Other Finance School", slug="other-finance-school", code="OFS", default_currency="USD")
        self.student = Student(student_code="FIN-001", full_name="Finance Student", is_active=True)
        db.session.add_all([self.user, self.school, self.other_school, self.student])
        db.session.flush()

        self.period = FinancePeriod(
            school_id=self.school.id,
            name="FY 2026",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            status="open",
        )
        self.receivable = FinanceAccount(
            school_id=self.school.id,
            code="1200",
            name="Student receivables",
            account_type="asset",
            normal_side="debit",
        )
        self.cash = FinanceAccount(
            school_id=self.school.id,
            code="1100",
            name="Cash on hand",
            account_type="asset",
            normal_side="debit",
        )
        self.tuition = FinanceAccount(
            school_id=self.school.id,
            code="4100",
            name="Tuition income",
            account_type="income",
            normal_side="credit",
        )
        self.scholarship_expense = FinanceAccount(
            school_id=self.school.id,
            code="5100",
            name="Scholarship expense",
            account_type="expense",
            normal_side="debit",
        )
        db.session.add_all([self.period, self.receivable, self.cash, self.tuition, self.scholarship_expense])
        db.session.flush()
        configure_student_finance_posting(
            school_id=self.school.id,
            student_receivable_account_id=self.receivable.id,
            updated_by_id=self.user.id,
        )
        self.fee = FinanceFeeItem(
            school_id=self.school.id,
            code="TUITION",
            name="Tuition",
            revenue_account_id=self.tuition.id,
            default_amount=Decimal("100.00"),
            frequency="termly",
        )
        db.session.add(self.fee)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def issue_invoice(self, *, amount="100.00", key=None):
        return issue_student_invoice(
            school_id=self.school.id,
            period_id=self.period.id,
            student_id=self.student.id,
            issued_date=date(2026, 9, 1),
            due_date=date(2026, 9, 10),
            currency="usd",
            description="Term one tuition",
            lines=[{"fee_item_id": self.fee.id, "unit_amount": amount}],
            issued_by_id=self.user.id,
            idempotency_key=key,
        )

    def test_invoice_creates_balanced_receivable_and_income_journal(self):
        invoice = self.issue_invoice()
        db.session.commit()

        self.assertEqual(invoice.status, "issued")
        self.assertEqual(invoice.total_amount, Decimal("100.00"))
        self.assertEqual(FinanceJournal.query.count(), 1)
        self.assertEqual(invoice.issued_journal.lines[0].debit, Decimal("100.00"))
        self.assertEqual(sum(line.credit for line in invoice.issued_journal.lines), Decimal("100.00"))
        self.assertEqual(invoice_balance(invoice), Decimal("100.00"))
        self.assertEqual(FinanceAuditEvent.query.filter_by(entity_type="invoice", event_type="issued").count(), 1)

    def test_partial_and_full_payment_refresh_invoice_status_and_statement(self):
        invoice = self.issue_invoice()
        db.session.commit()

        first_payment = record_student_payment(
            school_id=self.school.id,
            period_id=self.period.id,
            student_id=self.student.id,
            deposit_account_id=self.cash.id,
            payment_date=date(2026, 9, 2),
            currency="USD",
            amount="40.00",
            method="cash",
            allocations=[{"invoice_id": invoice.id, "amount": "40.00"}],
            received_by_id=self.user.id,
        )
        db.session.commit()
        self.assertEqual(first_payment.status, "posted")
        self.assertEqual(db.session.get(FinanceInvoice, invoice.id).status, "partially_paid")
        self.assertEqual(invoice_balance(db.session.get(FinanceInvoice, invoice.id)), Decimal("60.00"))

        second_payment = record_student_payment(
            school_id=self.school.id,
            period_id=self.period.id,
            student_id=self.student.id,
            deposit_account_id=self.cash.id,
            payment_date=date(2026, 9, 3),
            currency="USD",
            amount="60.00",
            method="mobile_money",
            allocations=[{"invoice_id": invoice.id, "amount": "60.00"}],
            received_by_id=self.user.id,
        )
        db.session.commit()
        self.assertNotEqual(first_payment.receipt_number, second_payment.receipt_number)
        self.assertEqual(db.session.get(FinanceInvoice, invoice.id).status, "paid")
        statement = student_finance_statement(school_id=self.school.id, student_id=self.student.id)
        self.assertEqual(statement["total_billed"], Decimal("100.00"))
        self.assertEqual(statement["total_received"], Decimal("100.00"))
        self.assertEqual(statement["balance"], Decimal("0.00"))
        self.assertEqual(FinancePayment.query.count(), 2)
        self.assertEqual(FinanceJournal.query.count(), 3)

    def test_unallocated_advance_is_visible_without_changing_invoice_balance(self):
        invoice = self.issue_invoice()
        db.session.commit()
        record_student_payment(
            school_id=self.school.id,
            period_id=self.period.id,
            student_id=self.student.id,
            deposit_account_id=self.cash.id,
            payment_date=date(2026, 9, 2),
            currency="USD",
            amount="25.00",
            method="cash",
            received_by_id=self.user.id,
        )
        db.session.commit()

        statement = student_finance_statement(school_id=self.school.id, student_id=self.student.id)
        self.assertEqual(invoice_balance(db.session.get(FinanceInvoice, invoice.id)), Decimal("100.00"))
        self.assertEqual(statement["balance"], Decimal("75.00"))
        self.assertEqual(statement["unallocated_credit"], Decimal("25.00"))

    def test_discount_and_scholarship_reduce_balance_via_their_own_journals(self):
        invoice = self.issue_invoice()
        db.session.commit()
        discount = post_invoice_adjustment(
            school_id=self.school.id,
            invoice_id=invoice.id,
            adjustment_account_id=self.tuition.id,
            adjustment_date=date(2026, 9, 2),
            kind="discount",
            reason="Approved early-payment discount",
            amount="20.00",
            approved_by_id=self.user.id,
        )
        db.session.commit()
        self.assertEqual(discount.amount, Decimal("20.00"))
        self.assertEqual(invoice_balance(db.session.get(FinanceInvoice, invoice.id)), Decimal("80.00"))
        self.assertNotEqual(db.session.get(FinanceInvoice, invoice.id).status, "partially_paid")
        self.assertEqual(FinanceJournal.query.count(), 2)

        record_student_payment(
            school_id=self.school.id,
            period_id=self.period.id,
            student_id=self.student.id,
            deposit_account_id=self.cash.id,
            payment_date=date(2026, 9, 3),
            currency="USD",
            amount="80.00",
            method="cash",
            allocations=[{"invoice_id": invoice.id, "amount": "80.00"}],
            received_by_id=self.user.id,
        )
        db.session.commit()
        statement = student_finance_statement(school_id=self.school.id, student_id=self.student.id)
        self.assertEqual(statement["total_adjusted"], Decimal("20.00"))
        self.assertEqual(statement["balance"], Decimal("0.00"))
        self.assertEqual(db.session.get(FinanceInvoice, invoice.id).status, "paid")

    def test_over_allocation_and_wrong_school_fee_are_rejected(self):
        invoice = self.issue_invoice()
        db.session.commit()
        with self.assertRaisesRegex(FinanceValidationError, "exceeds the balance"):
            record_student_payment(
                school_id=self.school.id,
                period_id=self.period.id,
                student_id=self.student.id,
                deposit_account_id=self.cash.id,
                payment_date=date(2026, 9, 2),
                currency="USD",
                amount="101.00",
                method="cash",
                allocations=[{"invoice_id": invoice.id, "amount": "101.00"}],
                received_by_id=self.user.id,
            )
        self.assertEqual(FinancePayment.query.count(), 0)

        other_fee = FinanceFeeItem(
            school_id=self.other_school.id,
            code="OTHER-TUITION",
            name="Other tuition",
            revenue_account_id=self.tuition.id,
            default_amount=Decimal("10.00"),
        )
        db.session.add(other_fee)
        db.session.commit()
        with self.assertRaisesRegex(FinanceValidationError, "fee item must belong"):
            issue_student_invoice(
                school_id=self.school.id,
                period_id=self.period.id,
                student_id=self.student.id,
                issued_date=date(2026, 9, 3),
                due_date=None,
                currency="USD",
                description="Wrong school fee",
                lines=[{"fee_item_id": other_fee.id, "unit_amount": "10.00"}],
                issued_by_id=self.user.id,
            )

    def test_idempotency_returns_the_original_document(self):
        first = self.issue_invoice(key="invoice-idempotency-key")
        db.session.commit()
        second = self.issue_invoice(key="invoice-idempotency-key")
        self.assertEqual(first.id, second.id)
        self.assertEqual(FinanceInvoice.query.count(), 1)

    def test_fee_schedule_issues_a_single_idempotent_batch_for_its_enrollments(self):
        academic_year = AcademicYear(name="2026-2027", is_current=True)
        db.session.add(academic_year)
        db.session.flush()
        level = AcademicYearLevel(academic_year_id=academic_year.id, name="Dugsi Sare", sort_order=1)
        db.session.add(level)
        db.session.flush()
        academic_class = AcademicYearClass(academic_year_level_id=level.id, name="Form 1", sort_order=1)
        db.session.add(academic_class)
        db.session.flush()
        enrollment = StudentEnrollment(
            student_id=self.student.id,
            academic_year_id=academic_year.id,
            academic_year_level_id=level.id,
            academic_year_class_id=academic_class.id,
            status="active",
            enrollment_source="manual",
        )
        db.session.add(enrollment)
        db.session.commit()
        schedule = create_fee_schedule(
            school_id=self.school.id,
            fee_item_id=self.fee.id,
            academic_year_id=academic_year.id,
            academic_year_level_id=level.id,
            academic_year_class_id=academic_class.id,
            amount="90.00",
            due_date=date(2026, 9, 20),
        )
        db.session.commit()

        first = issue_fee_schedule_to_enrollments(
            school_id=self.school.id,
            schedule_id=schedule.id,
            period_id=self.period.id,
            issued_date=date(2026, 9, 1),
            issued_by_id=self.user.id,
        )
        db.session.commit()
        second = issue_fee_schedule_to_enrollments(
            school_id=self.school.id,
            schedule_id=schedule.id,
            period_id=self.period.id,
            issued_date=date(2026, 9, 1),
            issued_by_id=self.user.id,
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].id, second[0].id)
        self.assertEqual(FinanceInvoice.query.count(), 1)
        self.assertEqual(first[0].total_amount, Decimal("90.00"))

    def test_fee_schedule_rejects_a_class_from_another_academic_year(self):
        first_year = AcademicYear(name="2026-2027", is_current=True)
        second_year = AcademicYear(name="2027-2028", is_current=False)
        db.session.add_all([first_year, second_year])
        db.session.flush()
        second_level = AcademicYearLevel(academic_year_id=second_year.id, name="Dugsi Sare", sort_order=1)
        db.session.add(second_level)
        db.session.flush()
        second_class = AcademicYearClass(academic_year_level_id=second_level.id, name="Form 1", sort_order=1)
        db.session.add(second_class)
        db.session.commit()
        with self.assertRaisesRegex(FinanceValidationError, "does not belong to the academic year"):
            create_fee_schedule(
                school_id=self.school.id,
                fee_item_id=self.fee.id,
                academic_year_id=first_year.id,
                academic_year_class_id=second_class.id,
                amount="90.00",
            )

    def test_one_payment_can_allocate_many_invoices_and_arrears_use_remaining_balance(self):
        first_invoice = self.issue_invoice(amount="100.00", key="first-invoice")
        second_invoice = self.issue_invoice(amount="50.00", key="second-invoice")
        db.session.commit()
        record_student_payment(
            school_id=self.school.id,
            period_id=self.period.id,
            student_id=self.student.id,
            deposit_account_id=self.cash.id,
            payment_date=date(2026, 9, 5),
            currency="USD",
            amount="60.00",
            method="cash",
            allocations=[
                {"invoice_id": first_invoice.id, "amount": "20.00"},
                {"invoice_id": second_invoice.id, "amount": "40.00"},
            ],
            received_by_id=self.user.id,
        )
        db.session.commit()
        self.assertEqual(invoice_balance(db.session.get(FinanceInvoice, first_invoice.id)), Decimal("80.00"))
        self.assertEqual(invoice_balance(db.session.get(FinanceInvoice, second_invoice.id)), Decimal("10.00"))
        arrears = school_arrears(school_id=self.school.id, as_of=date(2026, 10, 1))
        self.assertEqual(len(arrears), 1)
        self.assertEqual(arrears[0]["balance"], Decimal("90.00"))
        self.assertEqual(arrears[0]["invoice_count"], 2)

    def test_dashboard_outstanding_uses_net_balance_not_invoice_face_value(self):
        invoice = self.issue_invoice()
        db.session.commit()
        post_invoice_adjustment(
            school_id=self.school.id,
            invoice_id=invoice.id,
            adjustment_account_id=self.tuition.id,
            adjustment_date=date(2026, 9, 2),
            kind="discount",
            reason="Approved discount",
            amount="10.00",
            approved_by_id=self.user.id,
        )
        record_student_payment(
            school_id=self.school.id,
            period_id=self.period.id,
            student_id=self.student.id,
            deposit_account_id=self.cash.id,
            payment_date=date(2026, 9, 3),
            currency="USD",
            amount="20.00",
            method="cash",
            allocations=[{"invoice_id": invoice.id, "amount": "20.00"}],
            received_by_id=self.user.id,
        )
        db.session.commit()
        self.assertEqual(school_outstanding_balance(school_id=self.school.id), Decimal("70.00"))

    def test_student_finance_rejects_currency_outside_the_school_setting(self):
        with self.assertRaisesRegex(FinanceValidationError, "configured currency"):
            issue_student_invoice(
                school_id=self.school.id,
                period_id=self.period.id,
                student_id=self.student.id,
                issued_date=date(2026, 9, 1),
                due_date=None,
                currency="EUR",
                description="Unsupported currency",
                lines=[{"fee_item_id": self.fee.id, "unit_amount": "10.00"}],
                issued_by_id=self.user.id,
            )

    def test_full_credit_note_marks_invoice_credited_not_paid(self):
        invoice = self.issue_invoice()
        db.session.commit()
        post_invoice_adjustment(
            school_id=self.school.id,
            invoice_id=invoice.id,
            adjustment_account_id=self.tuition.id,
            adjustment_date=date(2026, 9, 2),
            kind="credit_note",
            reason="Approved cancellation",
            amount="100.00",
            approved_by_id=self.user.id,
        )
        db.session.commit()
        self.assertEqual(db.session.get(FinanceInvoice, invoice.id).status, "credited")
        self.assertEqual(invoice_balance(db.session.get(FinanceInvoice, invoice.id)), Decimal("0.00"))

    def test_refund_reopens_the_original_invoice_and_preserves_audit_history(self):
        invoice = self.issue_invoice()
        db.session.commit()
        payment = record_student_payment(
            school_id=self.school.id,
            period_id=self.period.id,
            student_id=self.student.id,
            deposit_account_id=self.cash.id,
            payment_date=date(2026, 9, 2),
            currency="USD",
            amount="100.00",
            method="cash",
            allocations=[{"invoice_id": invoice.id, "amount": "100.00"}],
            received_by_id=self.user.id,
        )
        db.session.commit()

        first_refund = refund_student_payment(
            school_id=self.school.id,
            payment_id=payment.id,
            refund_account_id=self.cash.id,
            refund_date=date(2026, 9, 3),
            amount="40.00",
            reason="Approved duplicate receipt return",
            approved_by_id=self.user.id,
        )
        db.session.commit()
        reopened = db.session.get(FinanceInvoice, invoice.id)
        self.assertEqual(first_refund.amount, Decimal("40.00"))
        self.assertEqual(invoice_balance(reopened), Decimal("40.00"))
        self.assertEqual(reopened.status, "partially_paid")
        statement = student_finance_statement(school_id=self.school.id, student_id=self.student.id)
        self.assertEqual(statement["total_received"], Decimal("60.00"))
        self.assertEqual(statement["total_refunded"], Decimal("40.00"))
        self.assertEqual(statement["balance"], Decimal("40.00"))

        with self.assertRaisesRegex(FinanceValidationError, "remaining value"):
            refund_student_payment(
                school_id=self.school.id,
                payment_id=payment.id,
                refund_account_id=self.cash.id,
                refund_date=date(2026, 9, 4),
                amount="61.00",
                reason="Would exceed the receipt",
                approved_by_id=self.user.id,
            )

        refund_student_payment(
            school_id=self.school.id,
            payment_id=payment.id,
            refund_account_id=self.cash.id,
            refund_date=date(2026, 9, 4),
            amount="60.00",
            reason="Approved full refund",
            approved_by_id=self.user.id,
        )
        db.session.commit()
        self.assertEqual(db.session.get(FinancePayment, payment.id).status, "refunded")
        self.assertEqual(invoice_balance(db.session.get(FinanceInvoice, invoice.id)), Decimal("100.00"))
        statement = student_finance_statement(school_id=self.school.id, student_id=self.student.id)
        self.assertEqual(statement["total_received"], Decimal("0.00"))
        self.assertEqual(statement["total_refunded"], Decimal("100.00"))
        self.assertEqual(statement["balance"], Decimal("100.00"))
        self.assertEqual(FinanceJournal.query.count(), 4)


if __name__ == "__main__":
    unittest.main()
