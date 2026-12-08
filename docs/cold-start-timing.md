# Host-side cold-start timing contract (`artemis cold-start`)

Versioned schema: `artemis.cold_start_timing.v1`.

## Purpose

Collects bounded, exact-serial Android cold-start measurements (`adb -s <serial> shell am start -W -S -n <component>`) on the host through `EndpointTransport`, bound to Artemis's `DeviceExecutionLock`, broker lease handoff validation, and `device_policy` lifecycle. Produces an integrity-checked JSON report and native `test_summary` assertions separate from any LLM prose.

## Executable CLI examples

### 1. Standalone 10-start measurement (baseline or fix)

```bash
artemis cold-start \
  --device-serial 2285349f38057ece \
  --locked-app com.aster.browser.private.vpn.adblock \
  --component com.aster.browser.private.vpn.adblock/com.fast.secure.superbrowser.adblock.videodownloader.onboarding.AsterSplashActivity \
  --runs 10 \
  --timeout 30 \
  --run-id che-11396-base-01 \
  --case-pin r2:<sha256> \
  --app-pin <apk-sha256> \
  --require-lease-handoff \
  --output-dir ./artifacts/cold-start-base
```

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
  --run-id che-11396-base-01 \
  --timing-report ./artifacts/cold-start-base/cold_start_timing.json
```

`artemis run` requires both `--assertion-exit` and an explicit non-empty `--run-id` whenever `--timing-report` is passed. It verifies the report's canonical SHA-256, `serial`, `package`, required `run_id`, raw row parsing, and summary stats before folding its native `test_summary` into `native_assertion_exit_code()`.

## Report schema (`artemis.cold_start_timing.v1`)

Written atomically to `<output-dir>/cold_start_timing.json` alongside `<output-dir>/run_outcome.json`:

- `schema_version`: `"artemis.cold_start_timing.v1"`
- `operation`: `"am_start_cold_timing"`
- `recorded_at_utc`, `run_id`, `session_id`, `serial`, `endpoint_identity`, `package`, `component`
- `pins`: `{runner_version, runner_sha, case_pin, app_pin}`
- `parameters`: `{requested_runs, timeout_seconds, max_median_ms, max_p90_ms, require_lease_handoff}`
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
