# SSN Phase 2: Setup, Subjects and Teacher Scope

## Purpose

Phase 2 adds the SSN-only bridge needed for teacher result submission. It reads
the existing Taysiir Setup and records the selected scope in SSN tables. It does
not rewrite the legacy teacher result assignments, subjects, classes, exams or
results.

## School and candidate boundary

- An SSN joint exam accepts an unlimited number of school memberships.
- Each membership has its own submission-only login and candidate scope.
- Manual entry and CSV/XLSX intake accept only the configured Form 4 / Grade 8
  SSN levels.
- Candidate data remains an SSN snapshot; Taysiir `Student` rows are never
  changed by intake.

## Core Setup subject sync

The admin uses **Sync Setup-ka** after linking the SSN exam to an official core
exam. The sync:

- reads active `AcademicYearSubject` offerings from the linked core academic
  year;
- keeps only `subject_kind=exam` offerings under the SSN levels;
- excludes behavior and attendance subjects;
- creates or reuses the SSN subject snapshot;
- records an explicit SSN-to-core offering map for every level offering.

The bridge is intentionally separate from `subjects`, `academic_year_subjects`
and legacy result tables. A future teacher or result adapter can therefore use
the exact mapped core subject without matching names at runtime.

## Teacher assignment

The admin can assign an active teacher to:

- one SSN school membership;
- one synced SSN subject;
- one Setup level;
- optionally one Setup class.

These assignments live in `ssn_teacher_assignments`. They are the SSN scope
that the next teacher-portal adapter will consume. Removing an assignment only
removes the SSN bridge row; it does not remove the teacher or any Taysiir
assignment.

## Verification boundary

1. Link an SSN exam to the official core exam.
2. Click **Sync Setup-ka** and confirm only exam subjects appear.
3. Confirm behavior/attendance is absent.
4. Create one SSN teacher assignment and confirm its school, level, class and
   subject are shown in the SSN page.
5. Check that legacy `teacher_result_assignments` counts remain unchanged.

The existing SSN QR result entry and admin review flow remain isolated. The
teacher portal adapter and student-portal publication adapter will consume the
same SSN assignment and subject bridges in the next phase.
