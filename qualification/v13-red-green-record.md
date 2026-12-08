# V13 boundary and union red/green record

## Test-only revision

The test-only revision is `90141c524ffa1e9edc182e9597cebceb0f6f442c` (8 Dec 2026). It contains the v13 regression cases with the pre-fix adapter. The full entry fails on the Ready→Running case. Isolated runs of both boundary cases return exit 0 with `complete_measurement` despite boundary gaps above 350 ms. The cases are `test_h2_ready_to_running_boundary_gap_is_measured` and `test_h2_complete_to_rerun_boundary_gap_is_measured`.

## Union-gap mutant red

The test-only adapter was changed in a scratch copy from `max(handover_windows)` to `min(handover_windows)`. `test_h2_largest_adjacent_union_gap_is_retained_not_minimum` fails with `h2_transition_window_declaration_mismatch`, `measured_ms=50`, `declared_ms=400`, `maximum_ms=350`, and `clock_uncertainty_ms=0`. This is the intended guard failure. The committed adapter reports the largest 400 ms gap and returns exit 2 with `h2_transition_window_overrun`.

## Fixed green

On the fixed v13 working tree, `python3 tests/unit/config/test_sa004_e1a_candidate_v13.py` prints `E1a v13 adapter regression checks passed`. The two boundary tests assert exit 2, the boundary overrun reason, the actual gap (4990 ms Ready-to-Running and 4900 ms Complete-to-rerun), the 350 ms maximum, and zero uncertainty. The stage-local dwell case excludes an unrelated 799 ms Ready gap and measures the 100 ms Complete-to-rerun boundary. The full entry also covers the honest and omitted host declarations.

The test-only and mutant red runs were device-free adapter tests. No runner, device, APK, ADB, native Checker, or journey execution occurred. Historical pre-v8 behavior red remains unavailable; direct-release red remains inherited from v11.
