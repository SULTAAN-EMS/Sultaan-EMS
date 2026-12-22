# SSN Phase 0: Baseline and Rollback

Phase 0 protects the existing Taysiir workspace before the SSN multi-school
workspace is expanded.

## What Is Captured

- A copy of the local SQLite database.
- A source archive that excludes `.env`, credentials, databases, logs, caches,
  `.venv`, `tmp`, `output`, and previous backups.
- Git branch, commit and dirty-worktree state.
- All registered Flask routes.
- Database table inventory and row counts for core Taysiir and SSN tables.
- SHA-256 checksums for recovery files.

Run:

```powershell
python scripts/ssn_phase0_baseline.py
```

The generated snapshot is under `backups/ssn-phase0/<UTC timestamp>/` and is
ignored by Git.

## Regression Checks

```powershell
python -m unittest test_ssn_phase0_regression.py
```

The checks confirm that SSN tables are additive, core Student/Exam/Result
columns remain available, and the existing core routes remain registered.

## Rollback Rules

1. Stop the application before restoration.
2. Preserve the current database and worktree before attempting rollback.
3. Restore the baseline SQLite file only when the snapshot is confirmed. The local database backup is `instance/visual_review.db` inside the snapshot's `database/` folder.
4. Restore source files into a clean recovery checkout; do not overwrite
   unrelated user changes in the active worktree.
5. Run the Phase 0 regression checks and application smoke checks.
6. Re-enable the application only after the checks pass.

Production rollback will use a provider database backup/snapshot and a tagged
release, not the local SQLite copy. No production deployment is performed by
Phase 0.
