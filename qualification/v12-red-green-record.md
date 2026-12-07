# E1a v12 red/green record

Test-only revision: `918f094f4bdc0daaabac782e3ee9490f6e1f5436`. It keeps the v11 adapter logic under the v12 schema name and reproduces both targeted defects before the fix.

## Behavior red

Command: `python3 -I -c 'import runpy; t=runpy.run_path("tests/unit/config/test_sa004_e1a_candidate_v12.py", run_name="v12_red"); t["test_ready_to_rerun_host_spanning_handover_is_not_hidden_by_stage_tags"]()'`

Observed: assertion failed because the adapter returned exit 0, `native_status: passed`, `reason: complete_measurement`, and `E1A_H2_HOST_LIFETIME: rejected` for the hidden Ready-to-Rerun host. This is the targeted false PASS.

Command: `python3 -I -c 'import runpy; t=runpy.run_path("tests/unit/config/test_sa004_e1a_candidate_v12.py", run_name="v12_red"); t["test_gap_uses_adjacent_occupied_intervals_not_unrelated_closes"]()'`

Observed: assertion failed because the adapter returned `reason: h2_transition_window_declaration_mismatch`, `measured_ms: 175`, `declared_ms: 50`, `maximum_ms: 350`, and `clock_uncertainty_ms: 0`. The correct union gap is 50 ms. This is an over-conservative false inconclusive.

These outputs came from the test-only v12 candidate before the adapter fix. They are not schema-migration failures. The separate CTL_H2 contradiction regression expects native exit 1 and `complete_observation_assertion_failed` for the intended failed assertion.

## Fixed green

Focused command: the three targeted tests for spanning-host omission, occupied-union gap pairing, and CTL_H2 contradiction completed with exit 0.

Complete regression command: `python3 -I tests/unit/config/test_sa004_e1a_candidate_v12.py`

Observed output: `E1a v12 adapter regression checks passed` (exit 0).

Ruff: `uv run ruff format --check .` reported all 1,102 files formatted; `uv run ruff check qualification/tools/e1a_ledger_exit_v12.py tests/unit/config/test_sa004_e1a_candidate_v12.py` passed. `git diff --check` passed after formatting.

## Limits

The historical pre-v8 behavior-red artifact remains unavailable. The v10 mutant campaigns (11/45 and 12/49 killed) and v11 campaign (26/94 killed, equivalents untriaged) are separate and do not establish v12 guard coverage. A v12 exhaustive mutation campaign is NOT-RUN; classify individual guards only when a targeted mutation and intended diagnostic are observed.
