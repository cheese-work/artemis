## v10 test plan and retained evidence

Outcome: prevent false H2 support/rejection and incorrect release acceptance, preserve failed diagnostics, and ensure the v10 contract is discriminating against the reported v9 mutants. No device, runner, import, ADB, APK, Checker, or journey execution.

Checks: run the v10 regression entry, run `ruff format --check` and `ruff check` on the changed Python files. Exercise measured overrun and the H2 lifecycle/release cases by asserting the exact reason and diagnostic fields.

Pass criteria: complete stable ownership derives H2 rejected and exit 0; missing evidence stays exit 2; real 350 ms overruns stay exit 2 with measured value; complete explicit control contradictions exit 1; duplicate/stale release and malformed/boolean fields are rejected with the named reason; each mutation that removes a claimed guard makes its targeted regression fail. CI green is reported only after an exact-head read.

Observed red/green: the targeted 399 ms Running-to-Complete handover fixture initially returned `h2_transition_window_invalid` with `measured_ms: 0`, because its prior close just before Running was omitted. After changing pairing to use the latest preceding close for the declared pair, the same case returned exit 2 with `measured_ms: 399`, `maximum_ms: 350`, and `clock_uncertainty_ms: 0`. The exact fixture is `test_h2_overrun_preserves_measured_gap_and_uncertainty` in the regression file; the fix is in the v10 adapter's `prior_closes` selection.

Other observed green evidence: the regression entry passes and includes exact-reason checks for stale/duplicate release, identity mismatch, unbracketed stages, unknown H3 vocabulary, zero lifecycle checkpoints, unrelated-host masking and strict boolean/float overlap types. The retained pre-v8 behavior red was not recovered; earlier v9 schema-migration failures were not behavior evidence. No 23-mutant campaign was run, so the requested mutant-discrimination matrix is incomplete.

CI diagnosis from v9 run `47886152044`: deterministic Python failed `ruff format --check .` because two files were unformatted. The aggregate Python job failed its final `PYTHON_TEST_RESULT=success` assertion (`failure` was supplied); its available failed-step log did not show the earlier test failure, so its root cause remains unknown. v10 has scoped formatter/lint checks but no exact-head CI result yet.

Limits: pins and the device-free boundary are unchanged. Checker, journey, runner/import/help/CLI, ADB, device/APK, comparator/probe build and supervisor remain NOT-RUN. This record does not establish native execution, trace provenance, device admission, APK identity, qualification, or a production fix.
