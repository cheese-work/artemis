# V16 red and fixed regression record

## Binding and test-first red

Baseline candidate: f52f4f5ce1617843514997160f80ad20ed0bf1a1. The baseline regression defined 51 test functions, but its standalone entry referenced 47. The AST coverage assertion failed with the exact omission: test_one_crossing_host_overlap_is_counted_in_both_host_orders, test_uncertainty_adjusted_gap_equality_passes_and_overrun_retains_measurement, test_uncertainty_adjusted_overlap_equality_passes_and_overrun_is_explained, and test_h2_unrelated_ready_stage_overlap_is_excluded_from_timing.

Test-only commit: `532d1c4c998bc88dd5cd3e401e735b77c4e9780e`. Regression blob SHA-256: `62fe23d48bc7534055d2d1e82b0e91a58c72782499f427075bdec913ccea2d24`. The baseline test-first red is the AST coverage assertion above. A scratch left-only host accumulation mutant then failed the intended overlap test with `h2_transition_hosts_incomplete`, where the test requires `h2_transition_overlap_overrun`; the correct adapter passes the same test. The source-only pinned production adapter behavior is unchanged; v16 formats its copied adapter to resolve the observed Python 3.12 Ruff failure.

## Fixed checks

The documented command python3 tests/unit/config/test_sa004_e1a_candidate_v16.py executes all 51 tests and prints E1a v16 adapter regression checks passed. The standalone dispatcher coverage assertion reports 51/51.

The four new checks also passed directly. They assert exact exit/reason/measurement for one crossing participant at 400/1900 ms in both close-order positions, gap and overlap equality/overrun at 340/341 ms with uncertainty 10, and same-stage dwell timing exclusion. The opposite-position fixture gives the peer a Running-only lifetime; only the tested host crosses Ready→Running.

The host-set exclusion finding remains UNRESOLVED. The timing fixture declares all observed hosts and does not discriminate an over-requirement mutation at the host-set guard. It is not counted as proof of that guard.

## CI diagnosis

The failed deterministic Python 3.12 job log identifies ruff format --check . as the cause: only qualification/tools/e1a_ledger_exit_v15.py:607 was unformatted. The aggregate Python 3.12 check failed because the deterministic matrix leg failed. The reverse Python lane passed. V16 formats the copied adapter; the new head CI result was not read in this slice.

No device, ADB, APK, runner import/help/CLI, Checker or E2E action occurred. Full mutation coverage and the other guard families remain NOT-RUN or unresolved as listed in v16-mutation-disposition.md.
