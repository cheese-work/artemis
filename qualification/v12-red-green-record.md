# E1a v12 red/green record

The test-only revision keeps the v11 adapter logic under the v12 schema name. It reproduces both targeted defects before the fix.

## Behavior red

Command: `python3 -I -c 'import runpy; t=runpy.run_path("tests/unit/config/test_sa004_e1a_candidate_v12.py", run_name="v12_red"); t["test_ready_to_rerun_host_spanning_handover_is_not_hidden_by_stage_tags"]()'`

Observed: assertion failed because the adapter returned exit 0, `native_status: passed`, `reason: complete_measurement`, and `E1A_H2_HOST_LIFETIME: rejected` for the hidden Ready-to-Rerun host. This is the targeted false PASS.

Command: `python3 -I -c 'import runpy; t=runpy.run_path("tests/unit/config/test_sa004_e1a_candidate_v12.py", run_name="v12_red"); t["test_gap_uses_adjacent_occupied_intervals_not_unrelated_closes"]()'`

Observed: assertion failed because the adapter returned `reason: h2_transition_window_declaration_mismatch`, `measured_ms: 175`, `declared_ms: 50`, `maximum_ms: 350`, and `clock_uncertainty_ms: 0`. The correct union gap is 50 ms. This is an over-conservative false inconclusive.

These outputs came from the test-only v12 candidate before the adapter fix. They are not schema-migration failures. The separate CTL_H2 contradiction regression expects native exit 1 and `complete_observation_assertion_failed` for the intended failed assertion.

## Fixed green

Pending: record the exact focused and complete regression outputs after the adapter correction, with the fix commit SHA.

## Limits

The historical pre-v8 behavior-red artifact remains unavailable. The v10 mutant campaigns (11/45 and 12/49 killed) and v11 campaign (26/94 killed, equivalents untriaged) are separate and do not establish v12 guard coverage. A v12 exhaustive mutation campaign is NOT-RUN; classify individual guards only when a targeted mutation and intended diagnostic are observed.
