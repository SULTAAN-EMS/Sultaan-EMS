# SSN Phase 3: Core Module Adapters

Phase 3 connects an SSN joint-exam candidate snapshot to the existing Sultan EMS
operations without widening the candidate population or changing the legacy
Taysiir path.

## Explicit flow

1. Create or import the SSN candidate snapshots.
2. Link the SSN exam to one active core `Exam`.
3. Run **Diyaari core roster**. This is the explicit projection step:
   copied candidates reuse their source `Student`; external candidates receive
   an SSN-prefixed core identity after an unambiguous level/class match.
4. The mapping is recorded in `SsnCandidateCoreMap`.
5. Open the existing modules from the SSN exam page with `ssn_exam_id`:
   - Seat Mixer
   - Hall Attendance and Hall Roster
   - Result Entry
   - Admission Cards / QR registry

## Result Entry boundary

When `ssn_exam_id` is present, Result Entry filters the existing year/class
enrollment query by the mapped core student IDs. The same boundary is enforced
for:

- page rendering;
- single-cell autosave;
- bulk save;
- Excel result import; and
- generated Excel templates.

An unmapped or unrelated student is rejected. An invalid SSN/core exam link is
rejected with a clear scope error. When `ssn_exam_id` is absent, the existing
Taysiir behavior is unchanged.

## Safety rules

- SSN is always opt-in through an explicit URL scope; it is never inferred from
  a normal Taysiir request.
- The shared modules continue to use their existing models and reports.
- Source-school students are copied as snapshots; they are not transferred out
  of their source school.
- The SSN mapping is the audit boundary for later seat, attendance, result and
  publication work.

## Not yet part of Phase 3

Student-portal publication of SSN-specific candidate results and the dedicated
blind-marking result workflow remain later phases. They should consume the same
SSN mapping rather than querying the full school roster.
