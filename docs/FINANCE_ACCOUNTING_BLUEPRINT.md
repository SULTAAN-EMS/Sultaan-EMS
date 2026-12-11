# SULTAAN EMS - Finance and Full Accounting Blueprint

Status: Design foundation only. No finance schema or production behavior is implemented by this document.

Purpose: define a reliable, multi-school-ready accounting module before code is written.

## 1. Product Boundary

Finance is a separate financial domain. It must not reuse the behavior or attendance ledgers. The existing behavior and attendance ledgers calculate school activity points; the finance domain records money, obligations, ownership, approvals and accounting entries.

The module will have three layers:

1. School operations: fees, invoices, payments, receipts, discounts, scholarships, refunds, expenses and budgets.
2. Accounting engine: chart of accounts, journals, debit/credit postings, general ledger, period locks and reconciliations.
3. Reporting: student statements, cashbooks, arrears, income and expense, trial balance, income statement and balance sheet.

The first release may expose layer 1, but every saved financial transaction must be posted through the layer 2 engine from the beginning. A temporary fee table that is later converted into accounting is not acceptable.

## 2. Non-Negotiable Accounting Rules

- Every posted journal must balance: total debit equals total credit.
- Money uses Decimal/numeric values, never binary floating-point values.
- Every amount has a currency. The first currency can be USD or SOS, but currency cannot be implicit.
- A posted invoice, receipt, payment, journal or refund is never hard-deleted.
- Corrections use reversal, credit note, debit note or refund documents and preserve the original entry.
- A financial period can be locked. Locked periods cannot receive ordinary edits.
- Receipt numbers, invoice numbers and journal numbers are unique within the school and numbering scope.
- A transaction needs a source document, actor, school, timestamp, status and audit trail.
- A financial report must show its school, currency, academic year or fiscal period and filtering scope.
- A user may only read or mutate records belonging to the active school context, unless the user is a platform owner with an explicit cross-school permission.

## 3. Multi-School Foundation

The finance module is tenant-ready even before the whole product is converted to SaaS.

Required platform concepts:

- `School`/tenant: identity, slug, status, branding, timezone, default currency and fiscal-year policy.
- `SchoolDomain`: subdomain or verified custom domain mapped to one school.
- `SchoolMembership`: user, school, role, active state and permission overrides.
- `SchoolSetting`: school-scoped configuration, not a global setting row.
- `SchoolFileReference`: school-scoped receipt, invoice and attachment paths.

Every finance table must contain `school_id` and use composite uniqueness where appropriate. Examples: invoice number, receipt number, account code, student fee code and journal number are unique per school, not globally.

The existing Taysiir data must be assigned to the first school tenant during migration. The migration must produce counts before and after assignment and fail if any finance-related row remains without a school.

## 4. Core Master Data

### 4.1 Chart of Accounts

Each school receives a controlled chart of accounts. A platform template can seed a school, but the school may add accounts without changing the platform template.

Account groups:

- Assets: cash, bank, mobile-money balance, accounts receivable and equipment.
- Liabilities: supplier payable, refundable deposits and obligations.
- Equity/funds: opening balance and retained school fund.
- Income: tuition, registration, examination, transport, books, uniform and other services.
- Expenses: salaries, rent, utilities, supplies, repairs, transport and other operating costs.

Each account needs a code, name, type, normal side, parent account, active state and school. An account cannot be deleted after posting; it can only be archived.

### 4.2 Fee Catalog

Fee items need a code, name, revenue account, default amount, frequency, required/optional flag, effective dates and school. The fee catalog is separate from a student's actual invoice line so historical invoices never change when the catalog changes.

### 4.3 Financial Periods

The system needs fiscal periods independent of academic years. A period has start date, end date, status and locking actor. Academic years may be used as a reporting dimension, but they must not silently replace fiscal periods.

### 4.4 Cash and Bank Accounts

Every cash point, bank account and mobile-money account needs a code, account owner, currency, opening balance policy, active state and reconciliation status. Payment methods must map to a cash/bank ledger account.

## 5. Student Receivables

The student fee account is a sub-ledger, not a second source of truth. It links the student, school, enrollment, guardian/customer account and financial documents.

Required documents:

- Fee schedule: what a class, level or student is expected to pay.
- Invoice: an official amount due with due date and lines.
- Credit note: reduces an invoice without erasing history.
- Debit note: adds a justified amount to an existing account.
- Payment: money received through cash, bank or mobile money.
- Receipt: the human-readable evidence of a payment.
- Allocation: how one payment is applied to one or more invoices.
- Refund: money returned, with approval and original payment reference.
- Waiver/scholarship: a controlled reduction with reason, authority and period.

An invoice may be partially paid, fully paid, overdue, voided or credited. A receipt may be issued, voided or reversed. The user interface must clearly distinguish “amount charged”, “amount paid” and “balance remaining”.

### Standard postings

When an invoice is issued:

```text
Debit  Accounts Receivable - Student
Credit Tuition or service income
```

When a payment is received:

```text
Debit  Cash, bank or mobile-money account
Credit Accounts Receivable - Student
```

When a refund is approved:

```text
Debit  Refund/receivable adjustment account
Credit Cash, bank or mobile-money account
```

The exact account mapping must be configurable but must never be silently inferred from a label typed by a cashier.

## 6. Expenses and Purchases

The expense flow should be:

1. Expense request.
2. Approval according to amount and role.
3. Supplier bill or expense voucher.
4. Payment from cash/bank/mobile money.
5. Journal posting.
6. Attachment and audit record.

An expense may be draft, submitted, approved, rejected, paid, partially paid, voided or reversed. The system must separate the person requesting, approving and paying.

## 7. Accounting Engine

The accounting engine should have these immutable concepts:

- Journal: date, period, source type, source id, description, currency, status, actor and school.
- Journal line: account, debit, credit, student/customer dimension, cost center and note.
- Posting batch: groups related journal entries created by one business operation.
- Reversal: a linked opposite journal, never an overwritten original.
- Opening balance: an approved, separately identified starting journal.
- Exchange-rate snapshot: required if more than one currency is used.

The posting service must validate balance, period status, school ownership, currency, account activity and source-document state inside one database transaction. Failed postings must roll back fully; partial financial postings are not allowed.

## 8. Roles and Separation of Duties

Recommended roles:

- Platform Owner: manages schools, plans and platform-level access.
- School Owner: manages school finance settings and high-level approvals.
- Finance Manager: manages accounts, invoices, expenses, reports and approvals.
- Cashier: receives payments and prints receipts; cannot change posted amounts.
- Accountant: posts adjustments, reconciles accounts and closes periods.
- Auditor: read-only access to reports and audit history.
- School Admin: limited operational finance access if explicitly granted.

Sensitive actions need stronger controls: void receipt, refund, waive fee, edit account mapping, post manual journal, reopen period and close period. Every such action requires a reason and is written to the audit log.

## 9. Reports

Operational reports:

- Daily cashier collection.
- Receipt register.
- Student statement.
- Class and level arrears.
- Invoice aging.
- Discounts and scholarships.
- Refunds and voided receipts.
- Income by fee type, date and payment method.
- Expense register and supplier balances.
- Budget versus actual.

Accounting reports:

- Journal register.
- General ledger.
- Trial balance.
- Income statement.
- Balance sheet.
- Cash and bank movement.
- Accounts receivable control total.
- Period closing report.

Every report must reconcile to the ledger. For example, student balances must reconcile to the accounts-receivable control account; otherwise the report must show an explicit error rather than silently display a number.

## 10. Integrations with Existing SULTAAN EMS

Finance should integrate with, but not corrupt, these domains:

- Student and year-aware enrollment: determines the fee context.
- Academic year and class: supplies fee schedules and reporting dimensions.
- Results and examinations: optional examination-fee trigger only when explicitly configured.
- Transport, books and library: optional billable services.
- Teacher/staff module: payroll is a separate future scope and must not be mixed with student receivables.
- Portal: student/guardian can view invoices, payments, receipts and balance; payment action is optional and must be permissioned.
- PDF/report system: receipts and statements need a stable, versioned design.

Attendance, behavior points and result marks must never be treated as money or posted to the finance ledger automatically.

## 11. Safety, Privacy and Operations

- Use PostgreSQL/MySQL transactions for every posting.
- Add database constraints for non-negative amounts, debit/credit exclusivity and valid currencies.
- Add indexes on school, period, document date, student, account and status.
- Use idempotency keys for payment callbacks and bulk invoice generation.
- Store uploaded receipts under a school-specific path.
- Back up the database and files, and test restoration regularly.
- Monitor failed payment callbacks, unbalanced journals, slow reports and database locks.
- Never expose bank details, payment secrets or sensitive audit data to public student routes.
- Use a read-only audit history for all financial changes.

## 12. Delivery Phases

### Phase 0 - Policy and accounting sign-off

Confirm currency, fiscal year, accounting basis, fee rules, tax treatment, refund rules, approval thresholds, opening balances, payment methods and the chart-of-accounts template with a qualified finance person.

### Phase 1 - Foundation

Add school tenant context, finance permissions, financial periods, chart of accounts, cash/bank accounts, audit primitives and the balanced journal/posting service.

### Phase 2 - Student finance

Add fee catalog, schedules, invoices, discounts, scholarships, payments, allocations, receipts, statements and arrears.

### Phase 3 - Expenses and controls

Add suppliers, expense requests, approvals, vouchers, payments, budgets and reconciliation.

### Phase 4 - Accounting reports

Add general ledger, trial balance, income statement, balance sheet and period close/reopen controls.

### Phase 5 - Pilot and migration

Load opening balances for Taysiir, reconcile them against external records, run a parallel period, fix discrepancies and only then enable finance for additional schools.

## 13. Acceptance Criteria Before Production

- A complete invoice/payment/refund flow produces balanced journals.
- Two schools can use the same account code and invoice number without collision.
- A user from School A cannot read, edit, export or download School B financial data.
- A posted receipt cannot be deleted or edited directly.
- A void or refund preserves the original document and creates a balancing correction.
- Locked periods reject ordinary writes.
- Student statement, receivable control account and general ledger reconcile.
- Payment retries do not create duplicate receipts.
- Backup restore succeeds in a clean environment.
- PDF and Excel exports show the school, currency, period and report scope.
- All financial mutations appear in the audit log with actor, reason and timestamp.

## 14. Decisions Required Before Coding

The following decisions must be recorded in the finance policy before implementation:

- First supported currency: USD, SOS or both.
- Cash-basis, accrual-basis or a controlled hybrid for school operations.
- Fiscal year dates and period-close authority.
- Whether tax/VAT is in scope.
- Whether guardians receive one family account for multiple students.
- Fee frequency: monthly, termly, annual or mixed.
- Which payment channels are available at launch.
- Whether online payments are launch scope or a later phase.
- Whether payroll is excluded from the first finance release.
- Opening-balance date and the external records used for reconciliation.

## Recommendation

Build the accounting engine and tenant boundary first, then student fees and receipts, then expenses and reports. Do not start by building attractive invoice screens without the posting engine underneath them. The engine is the part that protects the school's money and makes every later report trustworthy.
