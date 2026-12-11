"""Smoke tests for the guarded internal student-finance admin page."""

import unittest
from datetime import date
from decimal import Decimal

from app import create_app, db
from app.finance_accounting import configure_student_finance_posting, issue_student_invoice, record_student_payment
from app.models import AcademicYear, FinanceAccount, FinanceAuditEvent, FinanceFeeItem, FinanceFeeSchedule, FinanceInvoiceLine, FinanceJournalLine, FinancePayment, FinancePaymentRefund, FinancePeriod, FinancePostingProfile, School, Student, User


class FinanceRoutesTestConfig:
    TESTING = True
    SECRET_KEY = "finance-routes-test"
    WTF_CSRF_ENABLED = False
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_TRACK_MODIFICATIONS = False


class FinanceRouteTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(FinanceRoutesTestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()
        self.user = User(username="finance-route-admin", full_name="Finance Route Admin", role="super_admin", is_active=True)
        self.user.set_password("finance-route-password")
        self.school = School(name="Route School", slug="route-school", code="RTS", default_currency="USD")
        db.session.add_all([self.user, self.school])
        db.session.commit()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def _login(self):
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.user.id)
            session["_fresh"] = True

    def test_dashboard_is_visible_to_authorized_admin(self):
        self._login()
        response = self.client.get("/admin/finance/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Maaliyadda Ardayda".encode(), response.data)
        self.assertIn("Xisaab-koobka ardayga".encode(), response.data)
        self.assertIn("Akoonnada xisaabta".encode(), response.data)
        self.assertIn("Habraaca maaliyadda".encode(), response.data)
        self.assertIn("Xilli furan ma jiro".encode(), response.data)
        self.assertIn(b"finance-fee-schedules", response.data)
        self.assertIn("Deji akoon firfircoon oo deynta ardayda lagu qoro.".encode(), response.data)
        self.assertIn("Waa la heli karaa.".encode(), response.data)
        self.assertIn("La isticmaalay. Dooro koodh kale.".encode(), response.data)

    def test_dashboard_requires_login(self):
        response = self.client.get("/admin/finance/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login", response.headers["Location"])

    def test_duplicate_account_code_returns_a_flash_instead_of_a_server_error(self):
        self._login()
        account = FinanceAccount(
            school_id=self.school.id,
            code="1100",
            name="Existing cash",
            account_type="asset",
            normal_side="debit",
        )
        db.session.add(account)
        db.session.commit()
        response = self.client.post("/admin/finance/configuration", data={
            "action": "account",
            "code": "1100",
            "name": "Duplicate cash",
            "account_type": "asset",
            "normal_side": "debit",
            "is_posting": "on",
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Koodhkan akoontigu hore ayuu uga diiwaangashan yahay dugsigan.".encode(), response.data)
        self.assertEqual(FinanceAccount.query.filter_by(school_id=self.school.id, code="1100").count(), 1)

    def test_unused_account_can_be_deleted(self):
        self._login()
        account = FinanceAccount(
            school_id=self.school.id,
            code="1999",
            name="Unused test account",
            account_type="asset",
            normal_side="debit",
        )
        db.session.add(account)
        db.session.commit()
        response = self.client.post("/admin/finance/configuration", data={
            "action": "remove_account",
            "account_id": account.id,
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(db.session.get(FinanceAccount, account.id))
        self.assertIn("Akoontiga aan weli la adeegsan waa la tirtiray.".encode(), response.data)

    def test_active_fee_item_explains_why_revenue_account_cannot_be_deleted(self):
        self._login()
        account = FinanceAccount(
            school_id=self.school.id,
            code="4100",
            name="Test revenue",
            account_type="income",
            normal_side="credit",
        )
        db.session.add(account)
        db.session.flush()
        fee = FinanceFeeItem(
            school_id=self.school.id,
            code="TEST-FEE",
            name="Kharash tijaabo",
            revenue_account_id=account.id,
            default_amount=Decimal("10.00"),
        )
        db.session.add(fee)
        db.session.commit()

        response = self.client.post("/admin/finance/configuration", data={
            "action": "remove_account",
            "account_id": account.id,
        }, follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(db.session.get(FinanceAccount, account.id).is_active)
        self.assertIn("Noocyadan kharashka firfircoon ayaa adeegsanaya: Kharash tijaabo.".encode(), response.data)

    def test_active_fee_schedule_explains_why_fee_item_cannot_be_removed(self):
        self._login()
        year = AcademicYear(name="2026-2027")
        account = FinanceAccount(
            school_id=self.school.id,
            code="4100",
            name="Test revenue",
            account_type="income",
            normal_side="credit",
        )
        db.session.add_all([year, account])
        db.session.flush()
        fee = FinanceFeeItem(
            school_id=self.school.id,
            code="TEST-FEE",
            name="Kharash tijaabo",
            revenue_account_id=account.id,
            default_amount=Decimal("10.00"),
        )
        db.session.add(fee)
        db.session.flush()
        db.session.add(FinanceFeeSchedule(
            school_id=self.school.id,
            fee_item_id=fee.id,
            academic_year_id=year.id,
            amount=Decimal("10.00"),
            is_active=True,
        ))
        db.session.commit()

        response = self.client.post("/admin/finance/configuration", data={
            "action": "remove_fee_item",
            "fee_item_id": fee.id,
        }, follow_redirects=True)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(db.session.get(FinanceFeeItem, fee.id).is_active)
        self.assertIn("1 jadwal firfircoon".encode(), response.data)
        self.assertIn("Jadwalka kharashka fasallada".encode(), response.data)

    def test_hard_delete_fee_item_shows_confirmation_and_removes_only_setup(self):
        self._login()
        year = AcademicYear(name="2026-2027")
        revenue = FinanceAccount(
            school_id=self.school.id,
            code="4100",
            name="Tuition revenue",
            account_type="income",
            normal_side="credit",
        )
        db.session.add_all([year, revenue])
        db.session.flush()
        fee = FinanceFeeItem(
            school_id=self.school.id,
            code="UNUSED-FEE",
            name="Unused fee",
            revenue_account_id=revenue.id,
            default_amount=Decimal("10.00"),
        )
        db.session.add(fee)
        db.session.flush()
        schedule = FinanceFeeSchedule(
            school_id=self.school.id,
            fee_item_id=fee.id,
            academic_year_id=year.id,
            amount=Decimal("10.00"),
        )
        db.session.add(schedule)
        db.session.commit()

        preview = self.client.get("/admin/finance/")
        self.assertEqual(preview.status_code, 200)
        self.assertIn("Tirtir dejinta si joogto ah".encode(), preview.data)
        self.assertIn("TIRTIR UNUSED-FEE".encode(), preview.data)
        self.assertIn("1 jadwal oo dejin ah".encode(), preview.data)

        wrong_confirmation = self.client.post("/admin/finance/configuration", data={
            "action": "hard_delete_fee_item",
            "fee_item_id": fee.id,
            "confirm_text": "TIRTIR WRONG-CODE",
            "delete_reason": "Koodh khaldan ayaa la sameeyey",
        }, follow_redirects=True)
        self.assertEqual(wrong_confirmation.status_code, 200)
        self.assertIsNotNone(db.session.get(FinanceFeeItem, fee.id))
        self.assertIn("Xaqiijintu sax ma aha".encode(), wrong_confirmation.data)

        response = self.client.post("/admin/finance/configuration", data={
            "action": "hard_delete_fee_item",
            "fee_item_id": fee.id,
            "confirm_text": "TIRTIR UNUSED-FEE",
            "delete_reason": "Koodh khaldan ayaa la sameeyey",
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(db.session.get(FinanceFeeItem, fee.id))
        self.assertIsNone(db.session.get(FinanceFeeSchedule, schedule.id))
        audit = FinanceAuditEvent.query.filter_by(
            entity_type="fee_item",
            entity_id=fee.id,
            event_type="hard_deleted_setup",
        ).one()
        self.assertIn("Koodh khaldan", audit.details_json)
        self.assertIn("Biillo ama diiwaanno xisaabeed lama tirtirin.".encode(), response.data)

    def test_hard_delete_account_removes_linked_unposted_setup(self):
        self._login()
        year = AcademicYear(name="2026-2027")
        account = FinanceAccount(
            school_id=self.school.id,
            code="4199",
            name="Unused revenue account",
            account_type="income",
            normal_side="credit",
        )
        db.session.add_all([year, account])
        db.session.flush()
        fee = FinanceFeeItem(
            school_id=self.school.id,
            code="LINKED-FEE",
            name="Linked unused fee",
            revenue_account_id=account.id,
            default_amount=Decimal("10.00"),
        )
        db.session.add(fee)
        db.session.flush()
        schedule = FinanceFeeSchedule(
            school_id=self.school.id,
            fee_item_id=fee.id,
            academic_year_id=year.id,
            amount=Decimal("10.00"),
        )
        db.session.add(schedule)
        db.session.commit()

        preview = self.client.get("/admin/finance/")
        self.assertEqual(preview.status_code, 200)
        self.assertIn("TIRTIR 4199".encode(), preview.data)
        self.assertIn("LINKED-FEE".encode(), preview.data)
        self.assertIn("1 jadwal oo dejin ah ayaa lala tirtirayaa".encode(), preview.data)

        response = self.client.post("/admin/finance/configuration", data={
            "action": "hard_delete_account",
            "account_id": account.id,
            "confirm_text": "TIRTIR 4199",
            "delete_reason": "Akoon tijaabo ah oo aan loo baahnayn",
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(db.session.get(FinanceAccount, account.id))
        self.assertIsNone(db.session.get(FinanceFeeItem, fee.id))
        self.assertIsNone(db.session.get(FinanceFeeSchedule, schedule.id))
        self.assertIn("1 nooc kharash, 1 jadwal".encode(), response.data)

    def test_hard_delete_posted_fee_item_is_blocked_and_preserves_history(self):
        student = Student(student_code="HARD-DELETE-001", full_name="History Student", is_active=True)
        period = FinancePeriod(
            school_id=self.school.id,
            name="Delete Guard Period",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            status="open",
        )
        receivable = FinanceAccount(school_id=self.school.id, code="1200", name="Receivable", account_type="asset", normal_side="debit")
        revenue = FinanceAccount(school_id=self.school.id, code="4100", name="Tuition", account_type="income", normal_side="credit")
        db.session.add_all([student, period, receivable, revenue])
        db.session.flush()
        from app.finance_accounting import configure_student_finance_posting, issue_student_invoice
        configure_student_finance_posting(
            school_id=self.school.id,
            student_receivable_account_id=receivable.id,
            updated_by_id=self.user.id,
        )
        fee = FinanceFeeItem(
            school_id=self.school.id,
            code="POSTED-FEE",
            name="Posted fee",
            revenue_account_id=revenue.id,
            default_amount=Decimal("25.00"),
        )
        db.session.add(fee)
        db.session.flush()
        invoice = issue_student_invoice(
            school_id=self.school.id,
            period_id=period.id,
            student_id=student.id,
            issued_date=date(2026, 9, 1),
            due_date=None,
            currency="USD",
            description="Posted fee deletion guard",
            lines=[{"fee_item_id": fee.id, "unit_amount": "25.00"}],
            issued_by_id=self.user.id,
        )
        db.session.commit()
        self._login()

        response = self.client.post("/admin/finance/configuration", data={
            "action": "hard_delete_fee_item",
            "fee_item_id": fee.id,
            "confirm_text": "TIRTIR POSTED-FEE",
            "delete_reason": "Tijaabinta ilaalinta taariikhda",
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(db.session.get(FinanceFeeItem, fee.id))
        self.assertIsNotNone(db.session.get(FinanceInvoiceLine, invoice.lines[0].id))
        self.assertIn("1 saf biil ayaa ku xiran".encode(), response.data)

    def test_hard_delete_requires_finance_approval_permission(self):
        self.user.role = "admin"
        self.user.set_permissions(["finance.view", "finance.manage"])
        fee = FinanceFeeItem(
            school_id=self.school.id,
            code="NO-APPROVE",
            name="Approval-protected fee",
            revenue_account_id=None,
            default_amount=Decimal("10.00"),
        )
        account = FinanceAccount(
            school_id=self.school.id,
            code="4198",
            name="Protected revenue",
            account_type="income",
            normal_side="credit",
        )
        db.session.add(account)
        db.session.flush()
        fee.revenue_account_id = account.id
        db.session.add(fee)
        db.session.commit()
        self._login()

        response = self.client.post("/admin/finance/configuration", data={
            "action": "hard_delete_fee_item",
            "fee_item_id": fee.id,
            "confirm_text": "TIRTIR NO-APPROVE",
            "delete_reason": "Tijaabinta oggolaanshaha",
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(db.session.get(FinanceFeeItem, fee.id))
        self.assertIn("oggolaanshaha ansixinta maaliyadda".encode(), response.data)

    def test_hard_delete_account_preserves_directly_linked_receipts(self):
        self._login()
        student = Student(student_code="ACCOUNT-RECEIPT-001", full_name="Receipt Link Student", is_active=True)
        period = FinancePeriod(
            school_id=self.school.id,
            name="Receipt Link Period",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            status="open",
        )
        account = FinanceAccount(
            school_id=self.school.id,
            code="1108",
            name="Receipt-linked cash",
            account_type="asset",
            normal_side="debit",
        )
        db.session.add_all([student, period, account])
        db.session.flush()
        payment = FinancePayment(
            school_id=self.school.id,
            student_id=student.id,
            period_id=period.id,
            deposit_account_id=account.id,
            payment_number="PAY-DELETE-GUARD",
            receipt_number="RCT-DELETE-GUARD",
            payment_date=date(2026, 9, 1),
            currency="USD",
            amount=Decimal("10.00"),
            method="cash",
            received_by_id=self.user.id,
        )
        db.session.add(payment)
        db.session.commit()

        response = self.client.post("/admin/finance/configuration", data={
            "action": "hard_delete_account",
            "account_id": account.id,
            "confirm_text": "TIRTIR 1108",
            "delete_reason": "Tijaabinta ilaalinta rasiidka",
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(db.session.get(FinanceAccount, account.id))
        self.assertIsNotNone(db.session.get(FinancePayment, payment.id))
        self.assertIn("1 lacag-bixin ayaa akoontiga ku xiran".encode(), response.data)

    def test_receipt_renders_for_a_posted_payment(self):
        student = Student(student_code="RECEIPT-001", full_name="Receipt Student", is_active=True)
        period = FinancePeriod(
            school_id=self.school.id,
            name="Receipt Period",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            status="open",
        )
        cash = FinanceAccount(school_id=self.school.id, code="1100", name="Cash", account_type="asset", normal_side="debit")
        receivable = FinanceAccount(school_id=self.school.id, code="1200", name="Receivable", account_type="asset", normal_side="debit")
        tuition = FinanceAccount(school_id=self.school.id, code="4100", name="Tuition", account_type="income", normal_side="credit")
        db.session.add_all([student, period, cash, receivable, tuition])
        db.session.flush()
        configure_student_finance_posting(
            school_id=self.school.id,
            student_receivable_account_id=receivable.id,
            updated_by_id=self.user.id,
        )
        fee = FinanceFeeItem(
            school_id=self.school.id,
            code="TUITION",
            name="Tuition",
            revenue_account_id=tuition.id,
            default_amount=Decimal("25.00"),
        )
        db.session.add(fee)
        db.session.flush()
        invoice = issue_student_invoice(
            school_id=self.school.id,
            period_id=period.id,
            student_id=student.id,
            issued_date=date(2026, 9, 1),
            due_date=None,
            currency="USD",
            description="Receipt test invoice",
            lines=[{"fee_item_id": fee.id, "unit_amount": "25.00"}],
            issued_by_id=self.user.id,
        )
        payment = record_student_payment(
            school_id=self.school.id,
            period_id=period.id,
            student_id=student.id,
            deposit_account_id=cash.id,
            payment_date=date(2026, 9, 2),
            currency="USD",
            amount="25.00",
            method="cash",
            allocations=[{"invoice_id": invoice.id, "amount": "25.00"}],
            received_by_id=self.user.id,
        )
        db.session.commit()
        self._login()
        response = self.client.get(f"/admin/finance/receipts/{payment.id}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(payment.receipt_number.encode(), response.data)
        self.assertIn(b"Receipt Student", response.data)
        self.assertIn("Rasiidka rasmiga ah ee lacag-bixinta ardayga".encode(), response.data)
        self.assertIn("Lambarka rasiidka".encode(), response.data)
        self.assertNotIn(b"Receipt number", response.data)

        response = self.client.post("/admin/finance/refunds", data={
            "student_id": student.id,
            "payment_id": payment.id,
            "refund_account_id": cash.id,
            "refund_date": "2026-09-03",
            "amount": "5.00",
            "reason": "Route refund test",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(FinancePaymentRefund.query.count(), 1)
        response = self.client.get(f"/admin/finance/?student_id={student.id}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Route refund test", response.data)

        response = self.client.post("/admin/finance/configuration", data={
            "action": "remove_fee_item",
            "fee_item_id": fee.id,
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(db.session.get(FinanceFeeItem, fee.id).is_active)

        response = self.client.post("/admin/finance/configuration", data={
            "action": "remove_account",
            "account_id": tuition.id,
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(db.session.get(FinanceAccount, tuition.id).is_active)
        self.assertGreater(FinanceJournalLine.query.filter_by(account_id=tuition.id).count(), 0)


if __name__ == "__main__":
    unittest.main()
