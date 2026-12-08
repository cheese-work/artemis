# V14 test-first outcome and verification record

## Intended outcome

Required adjacent-stage handover gaps and overlap remain measurable when event endpoint tags skip or cross lifecycle boundaries. Unrelated dwell within a stage remains excluded. Nested host lifetimes are merged using the complete occupied union, independent of interval end ordering, and the stable fixture declares its measured gap accurately.

## Check

1. Add v14 regression cases for Ready-to-Complete and Running-to-rerun skipped-tag gaps, Ready-to-Running overlap, corrected stable-fixture declaration, and the three reported nested-lifetime mutations.
2. Run the tests against the v13 adapter and retain intended-behavior red evidence.
3. Make only demonstrated adapter changes, then run the full v14 adapter regression entry, scoped formatting/lint where configured, and `git diff --check`.
4. Record a revision-bound disposition for the reported Sonnet survivors. Preserve source reviewer severity differences and report untouched families as unresolved.
5. Recompute the four hashes from committed blobs and take one exact-head PR/check snapshot. Do not invoke runner commands or access devices/ADB.

## Pass/fail criteria

Pass the bounded slice when the new cases fail on v13 for the intended measurement/reason, pass on v14, preserve the 350 ms plus uncertainty bound and diagnostics, and the committed receipt pins the committed journey, adapter and regression files. Any survivor without intended-reason discrimination or justified equivalence remains explicitly unresolved.

Fail if required boundary evidence can still yield a complete exit 0 measurement with a zero declaration, nested valid evidence is rejected by the target mutants, a test fails only due to schema/digest/unrelated guards, or any device/runner execution is used as testcase evidence.

## Evidence to retain

Retain test-only revision/output, fixed regression output, v14 mutation disposition, four committed-blob hashes, exact local check names/results, and one PR/check snapshot. Historical pre-v8 behavior red remains unavailable; direct-release red remains inherited from v11.
