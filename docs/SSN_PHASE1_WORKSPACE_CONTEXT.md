# SSN Phase 1: Workspace Context

## What is now in place

- The administrator session has an explicit workspace choice:
  - `Taysiir International Schools` (`taysiir`)
  - `SSN · Midowga Imtixaanka Dhexe` (`ssn`)
- Taysiir remains the default when no workspace has been selected.
- The selector is shown in the shared admin sidebar and is available only to
  administrator roles.
- Switching to SSN opens `/admin/ssn-exams/`; switching back opens the normal
  admin dashboard.
- Invalid workspace values fall back to Taysiir.
- Only administrator roles can switch workspaces.
- A fresh administrator or teacher login starts in Taysiir; the previous
  browser session cannot silently carry SSN context into a legacy portal.
- Legacy admin pages redirect back to the SSN module while SSN is active;
  switching back to Taysiir is required before opening them.

## Safety boundary

This phase changes only the request/session context and shared navigation. It
does not rewrite Taysiir rows, does not copy students, and does not make legacy
modules read SSN data automatically. Each reused module must receive an
explicit SSN adapter and candidate scope in a later phase.

## Verification

```text
python -m unittest -v test_workspace_context.py test_ssn_phase0_regression.py
8 tests passed
```

## Rollback

Remove the workspace switch route, helper, sidebar block, permission mapping and
Phase 1 test. No database rollback is required because this phase adds no
database table or row.
