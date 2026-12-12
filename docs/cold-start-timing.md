# Host-side cold-start timing contract (`artemis cold-start`)

Versioned schema: `artemis.cold_start_timing.v1`.

## Purpose

Collects bounded, exact-serial Android cold-start measurements (`adb -s <serial> shell am start -W -S -n <component>`) on the host through `EndpointTransport`, bound to Artemis's `DeviceExecutionLock`, broker lease handoff validation, and `device_policy` lifecycle. Produces an integrity-checked JSON report and native `test_summary` assertions separate from any LLM prose.

## Executable CLI examples

### 1. Standalone 10-start measurement (baseline or fix)

Baseline (no absolute ceiling):

```bash
artemis cold-start \
  --device-serial 2285349f38057ece \
  --locked-app com.aster.browser.private.vpn.adblock \
  --component com.aster.browser.private.vpn.adblock/com.fast.secure.superbrowser.adblock.videodownloader.onboarding.AsterSplashActivity \
  --runs 10 \
  --timeout 30 \
  --run-id che-11396-base-01 \
  --case-pin sha256:<case-sha256> \
  --app-pin sha256:<base-apk-sha256> \
  --state-pin s9-api28-clean-install \
  --require-lease-handoff \
  --output-dir ./artifacts/cold-start-base
```

Paired fix run bound to the verified baseline report (`max_median_ms = Decimal(base_median_ms) * Decimal(0.8)`):

```bash
artemis cold-start \
  --device-serial 2285349f38057ece \
  --locked-app com.aster.browser.private.vpn.adblock \
  --component com.aster.browser.private.vpn.adblock/com.fast.secure.superbrowser.adblock.videodownloader.onboarding.AsterSplashActivity \
  --runs 10 \
  --timeout 30 \
  --run-id che-11396-fix-01 \
  --case-pin sha256:<case-sha256> \
  --app-pin sha256:<fix-apk-sha256> \
  --state-pin s9-api28-clean-install \
  --baseline-report ./artifacts/cold-start-base/cold_start_timing.json \
  --baseline-sha256 <verified-base-report-sha256> \
  --baseline-app-pin sha256:<base-apk-sha256> \
  --max-median-ratio 0.8 \
  --require-lease-handoff \
  --output-dir ./artifacts/cold-start-fix
```

Before executing ADB, `artemis cold-start` verifies `--baseline-report` fail-closed (canonical SHA-256, raw rows, `status == "passed"`, matching `serial`, `endpoint_identity`, `package`, `component`, `requested_runs`, `units`, `median_method`, `p90_method`, `runner_sha`, `case_pin`, `state_pin`, optional `--baseline-sha256`/`--baseline-app-pin`, and distinct `run_id`), derives `max_median_ms` deterministically, binds `baseline_binding` under `report_sha256`, and evaluates the fix run through the existing native median assertion.

Machine-readable stdout lines:
- `ARTEMIS_TIMING_REPORT=<path>/cold_start_timing.json`
- `ARTEMIS_TIMING_SHA256=<sha256>`
- `ARTEMIS_ASSERTION_EXIT=<0|1|2>`

### 2. Negative control (deliberate assertion failure -> exit 1)

```bash
artemis cold-start \
  --device-serial 2285349f38057ece \
  --locked-app com.aster.browser.private.vpn.adblock \
  --component com.aster.browser.private.vpn.adblock/com.fast.secure.superbrowser.adblock.videodownloader.onboarding.AsterSplashActivity \
  --runs 10 \
  --max-median-ms 1 \
  --output-dir ./artifacts/cold-start-neg-control
```

All 10 rows are measured, `summary.status` is `"failed"`, and exit code is `1` (`EXIT_ASSERTION_FAIL`). Missing/unreadable/tampered reports or denied authorization exit `2` (`EXIT_INCONCLUSIVE`).

### 3. Combined UI + verified timing report gate

```bash
artemis run "<case goal with - assert: / - verify:>" \
  --standalone \
  --profile pro \
  --assertion-exit \
  --device-serial 2285349f38057ece \
  --locked-app com.aster.browser.private.vpn.adblock \
  --run-id che-11396-fix-01 \
  --timing-report ./artifacts/cold-start-fix/cold_start_timing.json \
  --timing-component com.aster.browser.private.vpn.adblock/com.fast.secure.superbrowser.adblock.videodownloader.onboarding.AsterSplashActivity \
  --timing-endpoint tcp:127.0.0.1:5037 \
  --timing-runner-sha <pinned-runner-sha> \
  --timing-case-pin sha256:<case-sha256> \
  --timing-app-pin sha256:<fix-apk-sha256> \
  --timing-state-pin s9-api28-clean-install \
  --timing-sha256 <fix-report-sha256> \
  --timing-runs 10 \
  --timing-baseline-report ./artifacts/cold-start-base/cold_start_timing.json \
  --timing-baseline-sha256 <base-report-sha256> \
  --timing-baseline-app-pin sha256:<base-apk-sha256> \
  --timing-max-median-ratio 0.8
```

`artemis run` requires both `--assertion-exit` and an explicit non-empty `--run-id` whenever `--timing-report` is passed, and rejects any `--timing-*` expectation flag without `--timing-report`. It verifies canonical SHA-256, `units`, `median_method`, `p90_method`, `serial`, `package`, `run_id`, raw rows, summary stats, every caller-supplied expected identity pin (`component`, `endpoint_identity`, `runner_sha`, `case_pin`, `app_pin`, `state_pin`, `report_sha256`, `requested_runs`, thresholds), and paired `baseline_binding` against the verified baseline report before folding native `test_summary` into `native_assertion_exit_code()`. Any missing, tampered, substituted, or mismatched field fails closed (`EXIT_INCONCLUSIVE = 2`).

## Report schema (`artemis.cold_start_timing.v1`)

Written atomically to `<output-dir>/cold_start_timing.json` alongside `<output-dir>/run_outcome.json`:

- `schema_version`: `"artemis.cold_start_timing.v1"`
- `operation`: `"am_start_cold_timing"`
- `recorded_at_utc`, `run_id`, `session_id`, `serial`, `endpoint_identity`, `package`, `component`
- `pins`: `{runner_version, runner_sha, case_pin, app_pin, state_pin}`
- `parameters`: `{requested_runs, timeout_seconds, max_median_ms, max_p90_ms, require_lease_handoff}`
- `baseline_binding` (present when `--baseline-report` is bound): `{baseline_report_sha256, baseline_run_id, baseline_app_pin, baseline_median_ms, max_median_ratio, derived_max_median_ms, units, median_method, p90_method, requested_runs}`
- `units`: `"ms"`
- `median_method`: `"standard_midpoint"` (exact middle value for odd `n`, arithmetic midpoint `(s[n/2 - 1] + s[n/2]) / 2.0` for even `n`)
- `p90_method`: `"nearest_rank"` (`sorted_values[ceil(0.90 * n) - 1]`; for `n = 10`, the 9th smallest value)
- `rows[]`: `{row_index, command, exit_code, timed_out, stdout, stderr, total_time_ms, valid, failure_reason}`
- `summary`: `{status, requested_runs, collected_rows, valid_rows, failed_rows, min_ms, max_ms, median_ms, p90_ms}` (stats are `null` unless `valid_rows == requested_runs` and `failed_rows == 0`; values are never invented for failed rows)
- `assertions[]`: deterministic machine assertions
- `test_summary`: native assertion summary consumed by `native_assertion_exit_code()`
- `report_sha256`: SHA-256 of canonical sorted-key JSON excluding `report_sha256`

## Authorization, reset, and known limits

- **Authorization & lease:** acquires `DeviceExecutionLock(blocking=False)` scoped to `endpoint.identity`. When `ARTEMIS_DEVICE_LEASE_HANDOFF` is active (or `--require-lease-handoff` is set), missing or stale broker handoffs fail closed before every row. Always releases the lock and runs `device_policy.finish_run` in `finally`.
- **Stale-artifact protection:** each `artemis cold-start` invocation clears any prior `cold_start_timing.json` and `run_outcome.json` in `--output-dir` before validation, authorization, and execution (and on cleanup failure), so a denied or failed attempt cannot leave a previous passing report in a reused output directory.
- **Restricted devices:** `device_policy.activate_for_run` runs without widening the restricted allowlist for `-S`. Restricted serials fail closed with `device_policy_denied` and emit `command_receipt.json` before spawning ADB.
- **No shell fragments:** `serial`, `package`, and `<package>/<fully.qualified.Activity>` are strictly validated (leading-dot activity shorthands and shell metacharacters are rejected) and passed as an argv list to `EndpointTransport.run`.
- **Known limits:**
  - Host-side `am start -W -S` timing only; does not install/uninstall APKs, clear app data, capture Perfetto traces, or take first-screen screenshots (those remain governed by the reviewed testcase and admission scope).
  - Host unit tests use test doubles and do not qualify any physical device or satisfy app acceptance.
  - Consumers (e.g., CHE-11396) must explicitly repin to the merged/deployed runner revision; prior pins do not gain this subcommand retroactively.
