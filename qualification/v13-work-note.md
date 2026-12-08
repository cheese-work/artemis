# V13 test-first outcome and verification record

## Intended outcome

The H2 contract measures each required adjacent-stage handover in the frozen Ready → Running → Complete → rerun lifecycle. It excludes unrelated dwell inside a stage, keeps boundary-crossing host lifetimes observable, and returns inconclusive when required boundary evidence is missing. The v12 union-gap measurement remains the behavior under test.

Regression tests must fail on the v12 boundary omission and on the demonstrated `v12_gap_min` mutation for the intended reason and measurement, then pass on the fixed candidate.

## Check

1. Add tests against the committed v12 adapter for Ready→Running and Complete→rerun boundary handovers, including an overrun diagnostic and a missing-evidence case.
2. Add a 50/400 ms union-gap case that asserts `h2_transition_window_overrun`, `measured_ms=400`, `maximum_ms=350`, and `clock_uncertainty_ms=0`.
3. Update the journey contract and receipt binding; keep adapter edits limited to behavior demonstrated by the tests.
4. Run the focused v13 regression script, the complete v13 regression script, scoped formatting/lint, and `git diff --check`.
5. Recompute all four artifact hashes from committed Git blobs and inspect exact-head PR checks once.

## Pass/fail criteria

Pass when the test-only v13 revision fails on v12 specifically with the expected reason and retained measurement for each demonstrated defect, and the fixed v13 revision passes all requested local checks. Missing required boundary evidence must not produce PASS. An out-of-bound measurement must remain exit 2 with its actual value.

Fail when a test passes due only to digest/schema rejection, an unrelated guard, or a converted crash; when transition evidence is omitted by endpoint stage tags; or when the intended measured gap is not asserted.

## Evidence to retain

Retain the exact test-only Git revision and outputs, the fixed regression output, the revision-bound mutant disposition matrix, the four committed-blob hashes, exact local check results, and one exact-head CI read. Historical pre-v8 behavior red remains unavailable; direct-release red remains inherited from v11.
