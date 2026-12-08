# V16 red and fixed regression record

## Binding and test-first red

Baseline candidate: v15 commit `f52f4f5ce1617843514997160f80ad20ed0bf1a1`. The baseline regression defined 51 test functions, but its standalone entry referenced 47. Reviewers independently reproduced the AST coverage red and identified these omissions: `test_one_crossing_host_overlap_is_counted_in_both_host_orders`, `test_uncertainty_adjusted_gap_equality_passes_and_overrun_retains_measurement`, `test_uncertainty_adjusted_overlap_equality_passes_and_overrun_is_explained`, and `test_h2_unrelated_ready_stage_overlap_is_excluded_from_timing`.

Checkpoint commit `532d1c4c998bc88dd5cd3e401e735b77c4e9780e` is not test-only: it adds the v16 receipt, journey, adapter and regression. The red-before-fix AST result is independently reviewer-observed at v15 `f52f4f5ce1617843514997160f80ad20ed0bf1a1`; no separate test-only red commit is claimed. The v16 regression blob SHA-256 is `62fe23d48bc7534055d2d1e82b0e91a58c72782499f427075bdec913ccea2d24`. Reviewer scratch results distinguish literal mutations: `in_range_hosts.update((left_host,))` survives; dropping the left host is killed. Do not attribute the `h2_transition_hosts_incomplete` result for right-host-only/no-pair/left-crossing-only variants to the left-host-only mutant. The intended overlap diagnostic and measurement remain the regression's behavior assertions; the left-host-only survivor is unresolved.

## Fixed checks

The documented command `python3 tests/unit/config/test_sa004_e1a_candidate_v16.py` prints `E1a v16 adapter regression checks passed` and exits 0 in Sonnet's direct run; Sonnet reports all 51 checks passed. Sonnet-200k independently reports the standalone run and the four new checks. The reviewers report 51 definitions and 51 dispatched references on v16; attribute execution to those reviewer runs, not to the incorrectly named external attachment. The standalone dispatcher coverage assertion reports 51/51.

The four new checks assert exact exit/reason/measurement for one crossing participant at 400/1900 ms in the two end-ordered pair positions, gap and overlap equality/overrun at 340/341 ms with uncertainty 10, and same-stage dwell timing exclusion. The opposite-position fixture gives the peer a Running-only lifetime; only the tested host crosses Ready→Running. The second pair position supplies its expected behavior measurement but does not discriminate the necessary host-set contribution or boundary-loop guard. Do not claim that either pair position kills the right-crossing-only survivor.

The host-set exclusion finding remains UNRESOLVED. The timing fixture declares all observed hosts and does not discriminate an over-requirement mutation at the host-set guard. It is not counted as proof of that guard. Strict zero-overlap, accepted extra declared hosts, and the literal left-host-only accumulation survivor remain disclosed as unresolved where the disposition records them.

## CI diagnosis

The failed deterministic Python 3.12 job log identifies ruff format --check . as the cause: only qualification/tools/e1a_ledger_exit_v15.py:607 was unformatted. The aggregate Python 3.12 check failed because the deterministic matrix leg failed. The reverse Python lane passed. V16 formats the copied adapter; the new head CI result was not read in this slice.

No device, ADB, APK, runner import/help/CLI, Checker or E2E action occurred. Full mutation coverage and the other guard families remain NOT-RUN or unresolved as listed in v16-mutation-disposition.md.
