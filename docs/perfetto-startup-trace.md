# Host-side lease-bound Perfetto startup trace contract (`artemis perfetto-startup`)

Versioned schema: `artemis.perfetto_startup_trace.v1`.

## Purpose

Runs a synchronized, exact-serial Perfetto startup capture on the host through `EndpointTransport`, bound to Artemis's `DeviceExecutionLock`, broker lease handoff (`ARTEMIS_DEVICE_LEASE_HANDOFF`), and `device_policy` lifecycle. Prevents raw-ADB bypass, enforces mid-flight lease expiry/revocation checks with zero post-revocation ADB mutations, cleans up the owned device trace file, and exports an integrity-checked `.pftrace` + JSON manifest for downstream trace analysis.

## Five-stage synchronized lifecycle

1. **Preflight:** revalidates `validate_handoff()` before each command and verifies `getprop init.svc.traced == running`, `getprop init.svc.traced_probes == running`, and `perfetto --version` exit `0`.
2. **Capture start & ready barrier:** revalidates `validate_handoff()` before pre-cleaning any stale owned device path `/data/misc/perfetto-traces/artemis_<safe_token>.pftrace` and before spawning `perfetto [--txt] -c - -o <device_trace_path>` via `EndpointTransport.popen`, streams the immutable host config bytes (SHA-256 hashed before ADB) to `stdin`, and waits boundedly (`--ready-timeout`) for Perfetto's readiness line (`Configured tracing session <id>` or `Connected to the Perfetto traced service`) while re-checking `validate_handoff()` and early exit. Optional `--warmup` settle also re-checks `validate_handoff()` and early exit on each tick.
3. **Synchronized launch:** confirms the lease is valid and Perfetto is active before launch, records `launch.started_at_utc`, executes `am start -W -S -n <component>` via `EndpointTransport.run`, fails closed if Perfetto exited while `am start` was running (even with exit code `0`), strictly parses `TotalTime` (`Status: ok`, `LaunchState: COLD`, single positive integer ms), and revalidates `validate_handoff()` before capturing `post_launch_pid` via `pidof -s <package>` for launch-to-trace correlation.
4. **Stop:** waits boundedly (`--stop-timeout`) for Perfetto to flush and exit `0`, re-checking `validate_handoff()` on every wait tick. If the lease expires or is revoked at any point (including during a failing command), the runner terminates the local host process immediately, skips failure-cleanup ADB commands when `validate_handoff()` is false (**zero post-revocation ADB commands**), clears stale host outputs, releases the lock, and exits `2`.
5. **Export & verified device cleanup:** revalidates `validate_handoff()` before each operation — pulling `<device_trace_path>` to `<output-dir>/startup.pftrace`, verifying non-empty bytes, removing `<device_trace_path>`, and verifying absence (`ls` returns nonzero) — then atomically writes `<output-dir>/startup.pftrace.sha256`, `perfetto_startup_trace.json`, and `run_outcome.json`.

## Executable CLI example

```bash
artemis perfetto-startup \
  --device-serial 52005dc458d6550f \
  --locked-app com.dating.swipe.random.match.livestream \
  --component com.dating.swipe.random.match.livestream/com.example.orange_ui.MainActivity \
  --config ./configs/sa056-startup-trace.pb \
  --run-id che11395-base-trace-01 \
  --case-pin sha256:<testcase-sha256> \
  --app-pin <apk-sha256> \
  --require-lease-handoff \
  --output-dir ./artifacts/che11395/base-perfetto
```

Machine-readable stdout lines:
- `ARTEMIS_PERFETTO_MANIFEST=<path>/perfetto_startup_trace.json`
- `ARTEMIS_PERFETTO_MANIFEST_SHA256=<sha256>`
- `ARTEMIS_PERFETTO_TRACE=<path>/startup.pftrace`
- `ARTEMIS_PERFETTO_TRACE_SHA256=<sha256>`
- `ARTEMIS_ASSERTION_EXIT=<0|1|2>`

## Downstream validator handoff (`artemis.perfetto_startup_trace.v1`)

Downstream analysis tooling (e.g., `trace_processor_shell` first-frame and top-five pre-first-frame slice queries) consumes:
- `<output-dir>/startup.pftrace` and `<output-dir>/startup.pftrace.sha256`
- `<output-dir>/perfetto_startup_trace.json` verified via `verify_perfetto_startup_trace_report(manifest_path, serial=..., package=..., run_id=..., component=..., expected_config_sha256=...)`
- Launch-to-trace correlation fields: `package`, `component`, `config.sha256`, `perfetto.session_id`, `lifecycle.{capture_started_at_utc,capture_ready_at_utc,launch_started_at_utc,launch_completed_at_utc,capture_stopped_at_utc,exported_at_utc}`, `launch.{total_time_ms,post_launch_pid,stdout,stderr,exit_code}`, `export.{trace_filename,trace_sha256,size_bytes}`, and `device_cleanup.verified_absent`.

## Known limits

- Runner-side synchronization and export only: does not run `trace_processor_shell` SQL queries, does not install/uninstall APKs, does not run `pm clear`, and does not widen restricted-device `device_policy` allowlists.
- Host unit tests use injected transport/lock/process doubles and do not qualify any physical device or satisfy app acceptance.
- Requires independent different-lab review, merge, and explicit runner repinning before testcase execution.
