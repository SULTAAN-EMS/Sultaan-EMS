# SSN Phase 3: Teacher Result Entry

Phase 3 adds an explicit SSN adapter inside the existing Teacher Portal. It does not repurpose or rewrite the legacy Taysiir result-entry workflow.

## Teacher scope

- The teacher must be signed in with an active teacher account.
- The page is available at `/teacher/ssn-result-entry`.
- Only active `ssn_teacher_assignments` owned by the current teacher are listed.
- Each assignment is limited to one SSN exam. It is not tied to a school, level, class, or fixed subject.
- The teacher scans a sticker QR or searches an SSN ID/name, then selects the subject for that candidate.
- Candidate school, level, class, and mother details are read-only display data from the SSN snapshot.
- Legacy `teacher_result_assignments`, `teacher_result_submissions`, `teacher_result_marks`, and `results` are not written by this adapter.

## Result workflow

1. The teacher selects an SSN exam assignment.
2. The teacher identifies one candidate by QR scan or manual SSN ID/name lookup.
3. The teacher selects the subject and enters a score, `Maqan`, or `La hakiyey`.
4. `Kaydi qabyo` stores an SSN-only row as `draft`, `absent_draft`, or `withheld_draft`.
5. `Gudbi Review` stores it as `submitted`, `absent_submitted`, or `withheld_submitted`.
6. A submitted row may be corrected and submitted again up to **5 times**. The current row is replaced with the latest version, while each previous value is recorded in `ssn_result_change_requests`.
7. The SSN admin review page shows only the latest candidate/subject row. Its `History` expander shows the previous points, new points, reason, and time.
8. The existing SSN admin review page can `Reject`, `Approve`, then `Publish & Lock`.
9. The existing SSN publish bridge is responsible for the later core Result/portal publication step.

## Isolation guarantees

- The teacher route establishes the SSN workspace only after the teacher explicitly opens the SSN URL.
- Normal `/teacher/result-entry` remains the legacy Taysiir page.
- SSN writes are confined to `ssn_candidate_results` and `ssn_audit_events`.
- Approved, published, and locked rows are read-only to the teacher.
- The maximum teacher submission count is five per candidate and subject; approved/locked rows remain protected.
- Teacher authorization is filtered by SSN exam assignment; the candidate's school never limits result entry.

## Admin review

The admin opens the SSN exam's `Review natiijooyinka` page. Submitted teacher rows appear there and follow the existing SSN state transition: submitted -> approved -> locked/published. The review page keeps the latest result visible and exposes prior teacher changes through `History`.
