# SSN Phase 4: Student Result Portal

Phase 4 adds an SSN-only result view without changing the existing Taysiir student portal behavior.

## Entry points

- `GET /ssn/student-result/<SSN school ID>` opens the SSN result portal.
- `GET /ssn/student-result/<SSN school ID>/api` returns the same SSN-scoped result data as JSON.
- `GET /ssn/student-result/<SSN school ID>/pdf` downloads the SSN result summary as PDF.
- The existing `/result` entry accepts an SSN school ID such as `SSN-SOS-0001` and redirects to the SSN-only view. Legacy Taysiir student IDs continue through the existing path.

## Visibility rules

- Only SSN result rows in `locked`, `absent_locked`, or `withheld_locked` status are visible to the student.
- Draft, review, and approved rows remain hidden until the administrator completes `Publish & Lock`.
- The portal shows SSN subjects, points, maximum score, percentage, grade, totals, average, overall grade, and the same-class top 10 list.
- Anshax and Xaadirin are intentionally not included in the SSN result view.

## Data isolation

- The SSN school-facing ID resolves through `SsnExamCandidate`; it does not change the legacy `find_student_by_code` behavior.
- The page requires an existing `SsnCandidateCoreMap` before a student identity or protected core photo is exposed.
- Grade labels use the linked core exam grade scale, while result rows remain in `SsnCandidateResult` until the existing SSN publish bridge writes the official core result.
- No legacy result, behavior, attendance, or portal data is changed by this phase.

## Verification

`test_ssn_phase4_student_portal.py` covers route registration, locked-only visibility, removal of Anshax/Xaadirin from the SSN template, and preservation of the legacy result route.
