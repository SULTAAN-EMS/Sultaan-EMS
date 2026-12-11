"""Regression tests for the first full-accounting foundation."""

import unittest
from datetime import date
from decimal import Decimal

from app import create_app, db
from app.finance_accounting import FinanceValidationError, JournalLineInput, assert_journal_balanced, post_journal
from app.models import FinanceAccount, FinancePeriod, School, User


class FinanceTestConfig:
    TESTING = True
    SECRET_KEY = "finance-foundation-test"
    WTF_CSRF_ENABLED = False
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_TRACK_MODIFICATIONS = False


class FinanceAccountingFoundationTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app(FinanceTestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.session.remove()
        db.drop_all()
        db.create_all()

        self.user = User(
            username="finance-test-admin",
            full_name="Finance Test Admin",
            role="super_admin",
            is_active=True,
        )
        self.user.set_password("finance-test-password")
        self.school = School(
            name="Finance Test School",
            slug="finance-test-school",
            code="FTS",
            default_currency="USD",
            is_active=True,
        )
        self.other_school = School(
            name="Other School",
            slug="other-school",
            code="OTH",
            default_currency="USD",
            is_active=True,
        )
        db.session.add_all([self.user, self.school, self.other_school])
        db.session.flush()
        self.period = FinancePeriod(
            school_id=self.school.id,
            name="2026 Fiscal Year",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            status="open",
        )
        self.cash = FinanceAccount(
            school_id=self.school.id,
            code="1100",
            name="Cash",
            account_type="asset",
            normal_side="debit",
        )
        self.income = FinanceAccount(
            school_id=self.school.id,
            code="4100",
            name="Tuition income",
            account_type="income",
            normal_side="credit",
        )
        db.session.add_all([self.period, self.cash, self.income])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        self.ctx.pop()

    def test_balanced_journal_posts_and_reports_totals(self):
        journal = post_journal(
            school_id=self.school.id,
            period_id=self.period.id,
            entry_date=date(2026, 9, 1),
            currency="usd",
            description="Tuition collection",
            source_type="test_payment",
            source_id=1,
            posted_by_id=self.user.id,
            lines=[
                JournalLineInput(account_id=self.cash.id, debit=Decimal("50.00")),
                JournalLineInput(account_id=self.income.id, credit=Decimal("50.00")),
            ],
        )
        totals = assert_journal_balanced(journal)
        db.session.commit()

        self.assertEqual(journal.status, "posted")
        self.assertEqual(totals["debit"], Decimal("50.00"))
        self.assertEqual(totals["credit"], Decimal("50.00"))
        self.assertEqual(journal.currency, "USD")
        self.assertEqual(len(journal.lines), 2)

    def test_unbalanced_journal_is_rejected_before_insert(self):
        with self.assertRaisesRegex(FinanceValidationError, "not balanced"):
            post_journal(
                school_id=self.school.id,
                period_id=self.period.id,
                entry_date=date(2026, 9, 1),
                currency="USD",
                description="Bad journal",
                source_type="test",
                lines=[
                    {"account_id": self.cash.id, "debit": "50.00"},
                    {"account_id": self.income.id, "credit": "49.99"},
                ],
            )
        self.assertEqual(FinancePeriod.query.count(), 1)
        from app.models import FinanceJournal
        self.assertEqual(FinanceJournal.query.count(), 0)

    def test_closed_period_is_rejected(self):
        self.period.status = "locked"
        db.session.commit()
        with self.assertRaisesRegex(FinanceValidationError, "not open"):
            post_journal(
                school_id=self.school.id,
                period_id=self.period.id,
                entry_date=date(2026, 9, 1),
                currency="USD",
                description="Locked period attempt",
                source_type="test",
                lines=[
                    {"account_id": self.cash.id, "debit": 50},
                    {"account_id": self.income.id, "credit": 50},
                ],
            )

    def test_account_from_another_school_is_rejected(self):
        other_account = FinanceAccount(
            school_id=self.other_school.id,
            code="1100",
            name="Other cash",
            account_type="asset",
            normal_side="debit",
        )
        db.session.add(other_account)
        db.session.commit()
        with self.assertRaisesRegex(FinanceValidationError, "belong to the active school"):
            post_journal(
                school_id=self.school.id,
                period_id=self.period.id,
                entry_date=date(2026, 9, 1),
                currency="USD",
                description="Cross-school attempt",
                source_type="test",
                lines=[
                    {"account_id": other_account.id, "debit": 50},
                    {"account_id": self.income.id, "credit": 50},
                ],
            )


if __name__ == "__main__":
    unittest.main()
