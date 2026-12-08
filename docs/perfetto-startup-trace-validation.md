# App-Neutral Startup Perfetto Config, Provenance & Fail-Closed Validation (`v2`, CHE-11805)

Host-only Perfetto `TraceConfig` builder, PerfettoSQL `v2` renderer/parser, `trace_processor_shell` provenance contract, and fail-closed export bundle validator remediating findings `F1`–`F7` on `che-11395-startup-trace-v1`.

## Scope and Trust Boundaries

- **Host-only execution:** `artemis/runtime/startup_trace_validation/` and `/mnt/ssd2/multica-artifacts/che-11395-startup-trace-v2/` execute **zero** `adb` commands, **zero** `pm clear`, and **zero** device mutations.
- **No replacement for live per-operation lease enforcement (`F2`):** post-hoc JSON snapshots (`--lease-json`, `--inventory-json`, `--active-runs-json`, `--authority-json`, `--apk-identity-json`, `--pre-diagnostics-json`, `--post-diagnostics-json`) verify capture-time bindings and bounded freshness (`--max-age-seconds`, default `300 s`, clock-skew cap `5 s`) against an observed clock. They **never** replace live per-operation `ARTEMIS_DEVICE_LEASE_HANDOFF` / `DeviceExecutionLock.validate_handoff()` enforcement inside `artemis perfetto-startup` (`CHE-11780`), `artemis apk-identity` (`CHE-11783`), or `artemis device-diagnostics` (`CHE-11783`).
- **Synthetic vs. production boundary:** synthetic host fixtures (`--mode fixture-self-test` and `tests/run_self_tests.py`) stamp `"production_qualification_eligible": false` and `"evidence_origin": "host_synthetic_fixture"`. Default `--mode production` rejects any synthetic marker (`SYNTHETIC_EVIDENCE_FORBIDDEN_IN_PRODUCTION`). Synthetic fixtures never qualify a physical device or live runner.

---

## Genuine Producer Allocation Map (`F1` / `F2` / `F3`)

Every required validator input maps 1:1 to a genuine producer. Missing producers are never replaced with hand-made JSON; omitting any unproduced input causes `validate-export` to return `exit 2` with `"verdict": "BLOCKED"` and `"MISSING_PRODUCER_BLOCKED:<producer>"`.

| Validator Flag(s) | Genuine Producer & Schema | Enforced Checks in `v2` |
| --- | --- | --- |
| `--trace`, `--export-receipt` | `artemis perfetto-startup` (`CHE-11780`, PR #363 `f2a150e6d2bc74650e0c2199a076ff4009e44846`), schema `artemis.perfetto_startup_trace.v1` + `startup.pftrace` + `startup.pftrace.sha256` | Canonical `report_sha256`, `pins.runner_sha`, `config.sha256`, monotonic UTC lifecycle, `max_age` freshness, `COLD` `TotalTime`, `device_cleanup.verified_absent`, and `launch.post_launch_pid == trace.pid`. |
| `--apk-identity-json`, `--pre-diagnostics-json`, `--post-diagnostics-json` (or `--device-state-json` bundle) | `artemis apk-identity` (`artemis.apk_identity.v1`) and `artemis device-diagnostics` (`artemis.device_diagnostics.v1`) (`CHE-11783`, PR #364 `49c8f44690c3058211ef63f2a2d759bdab4a654c`) | Verbatim canonical `report_sha256`, `mutated_device_state == false`, `lease_binding` (`handoff_verified == true`, `phase == "work"`, `lease_id`, `issue_id`, `agent_id`, `lease_run_id`), `recorded_at_utc` freshness and pre/post capture bracketing, pulled `base_sha256` & `signer_sha256s`, `Awake` + screen `ON`, battery `>= 30%`, temperature `[5, 38] C`, unthrottled thermal status, and zero locale/dexopt/`>5 C` drift. |
| `--lease-json` (and optional `--inventory-json`) | DLP-1 broker `/home/congvc/.local/bin/device-lease status` / `device-lease inventory` (`3db7d90b78ddca84de5b2f043f96d278e1289ef4`), or `startup_trace_tool.py collect-host-snapshots` | Mandatory positive `state == "active"` and `access_phase == "work"` (missing keys fail closed), `max_age` freshness vs. observed clock, `holder`, `run_id`, unrestricted `devices`, `binding` (`issue_id`, `agent_id`, `run_id`), and `grants` (`reference == window_id`, covering capture and current clock). |
| `--active-runs-json` | `"$MULTICA_CLI_PATH" issue runs <issue-id> --active --output json`, or `startup_trace_tool.py collect-host-snapshots` | `max_age` freshness vs. observed clock, matching `id == executor_run_id`, `issue_id`, `agent_id == executor_agent_id`, `status == "running"`, `completed_at == null`. |
| `--authority-json` | Android device squad leader (`x99-codex-sol`) structured admission/revocation record (`artemis.android_device_authority.v1`) | Zero prose keyword regex matching. Requires `authority_agent_id == 5cd75ce5-d323-4004-9779-7e2ccf16bde4`, `status == "ADMITTED"`, `revoked == false`, `revoked_at_utc == null`, `observed_at_utc` within `max_age`, and exact `issue_id`, `issue_key`, `serial`, `executor_agent_id`, `executor_run_id`, `window_id`, `lease_id`, and window bounds. Remains explicitly **BLOCKED** (`MISSING_PRODUCER_BLOCKED:structured_admission_authority`) until Sol emits/approves a structured producer. |
| `--config-pb`, `sql/top5_pre_first_frame_slices_v2.sql.tmpl`, `trace_processor_shell` | Package `v2` + `TRACE_PROCESSOR_PROVENANCE.json` | Trusted SHA-256, byte-size, no-symlink, single-hardlink, and wire-level privacy/DISCARD policy checks enforced inside `validate-export` **before** any subprocess execution (`F1`). |

---

## Cold-Start Proof, Flutter First-Frame Boundary & Disjoint Attribution (`F4` / `F5`)

1. **Positive Cold-Start Proof:** `top5_pre_first_frame_slices_v2.sql.tmpl` requires an `android_startups` row for `<package>` with non-null `startup_type` equal to `'cold'` (`INVALID_MISSING_ANDROID_STARTUPS_COLD_PROOF` if missing or `NULL`; `INVALID_NON_COLD_STARTUP_TYPE` if `'warm'`/`'hot'`) **plus** a positive `bindApplication` slice on the target main thread.
2. **Flutter Engine First-Frame Boundary (`--ui-framework flutter`, default):**
   - Requires target-process Flutter engine threads (`%1.ui` and `%1.raster`/`%1.gpu`; otherwise `BLOCKED_MISSING_FLUTTER_ENGINE_THREADS`).
   - Requires a post-lifecycle Flutter raster frame-draw / buffer-queue slice on `%1.raster` (`*Rasterizer*Draw*`, `*GPURasterizer*`, `PipelineConsume*`, `queueBuffer*`, `*BLASTBufferQueue*`, `eglSwapBuffers*`) paired with preceding `%1.ui` frame execution (`slice` or `sched_slice`).
   - Native Android splash or window `Choreographer#doFrame` + `RenderThread` `DrawFrame` passes without `%1.raster` Flutter frame rendering **cannot** end the window early or pass falsely: if the release trace lacks an observable Flutter raster boundary, the validator fails closed with `"verdict": "BLOCKED"` (`BLOCKED_MISSING_FLUTTER_FIRST_FRAME_BOUNDARY`) without modifying the baseline APK.
3. **Disjoint Exclusive Self-Time Attribution (`F5`):**
   - For every clamped main-thread slice `s` overlapping `(W_start, W_end)`, `exclusive_dur_ns(s) = max(0, clamped_dur_ns(s) - sum(clamped_dur_ns(c) for direct children c where c.parent_id == s.id))`.
   - Exclusive self-times across all depths (`0, 1, 2, ...`) partition traced main-thread busy time disjointly (`sum <= W_end - W_start`).
   - Emits `top_exclusive_slices` (all depths by `exclusive_dur_ns`), `top_nested_slices` (`depth >= 1` by `exclusive_dur_ns`), and `top_root_slices` (`depth == 0` handler envelopes). `attribution_accounting` verifies disjointness bounds and never adds root wall envelopes to nested slices.

---

## Narrow Environment Guard (`F6`) & Evidence Privacy, Access, and Retention (`F7`)

- **Narrow Environment Guard (`F6`):** blocks only package-specific test/override controls (`ARTEMIS_STARTUP_TRACE_SELFTEST_*`, `ARTEMIS_STARTUP_TRACE_OVERRIDE_*`, `CHE11395_SELFTEST_*`, `CHE11395_TRACE_OVERRIDE_*`, `CHE11395_SELFTEST_MODE`, `CHE11395_CAPTURE_EPOCH_OVERRIDE`, `ARTEMIS_STARTUP_TRACE_CLOCK_OVERRIDE`, `ARTEMIS_STARTUP_TRACE_PIN_OVERRIDE`, `MULTICA_CLI_BIN`). Unrelated agent/harness variables (e.g., `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`) never trigger false blocks.
- **Minimum Target/Process Metadata (`F7`):**
  - Default `build-config` enables **only** `linux.ftrace` (`sched_switch`, `sched_waking`, `task_newtask`, `task_rename`; standard Android framework `atrace_categories`; `atrace_apps: ["<exact-package>"]`) and `linux.process_stats` (`record_thread_names: true` on-demand only).
  - **Excluded by default:** device-wide `android.log` (`LID_DEFAULT`/`LID_EVENTS`/`LID_SYSTEM`) and `scan_all_processes_on_start`. Wire verifier `verify_trace_config_pb_bytes()` rejects any `.pb` containing `android.log` or `scan_all_processes_on_start` before execution. Any broader capture requires a concrete purpose and separate scoped admission from `x99-codex-sol` before execution.
  - Zero logcat message strings (`displayed_log_msg`) are queried or copied into reports.
- **Evidence Access & Retention / Cleanup:**
  - Host validation reports and collected host snapshots are written atomically with owner-only modes (`0700` directories, `0600` files) under the workspace runtime UID and are never published to public endpoints.
  - Device trace files (`/data/misc/perfetto-traces/artemis_<token>.pftrace`) are deleted and verified absent (`ls` non-zero) by `artemis perfetto-startup` before manifest emission; revoked or failed runs clear partial host outputs.
  - Temporary rendered `.sql` files and download `.tmp` files are unlinked in `finally` blocks; task-local virtualenvs and scratch artifacts are removed during the Task Disk Cleanup Pass.

---

## Supported CLI Entrypoints (`startup_trace_tool.py`)

```bash
# 1. Generate deterministic privacy-safe DISCARD Perfetto TraceConfig (.pb + .pbtxt + .meta.json)
python3 -B startup_trace_tool.py build-config \
  --package com.dating.swipe.random.match.livestream \
  --duration-ms 20000 \
  --buffer0-kb 65536 \
  --buffer1-kb 8192 \
  --out-pb ./configs/sa056-startup-trace-config-v2.pb \
  --out-pbtxt ./configs/sa056-startup-trace-config-v2.pbtxt \
  --out-meta ./configs/sa056-startup-trace-config-v2.meta.json

# 2. Render app-neutral PerfettoSQL v2 for an exact package/component
python3 -B startup_trace_tool.py render-sql \
  --package com.dating.swipe.random.match.livestream \
  --component com.dating.swipe.random.match.livestream/com.example.orange_ui.MainActivity \
  --ui-framework flutter \
  --out-sql ./configs/sa056_top5_pre_first_frame_slices_v2.sql

# 3. Verify or fetch pinned Perfetto v59.1 trace_processor_shell against TRACE_PROCESSOR_PROVENANCE.json
python3 -B startup_trace_tool.py verify-trace-processor --bin ./trace_processor_shell
python3 -B startup_trace_tool.py fetch-trace-processor --out ./trace_processor_shell
python3 -B startup_trace_tool.py self-check-pins --require-trace-processor

# 4. Collect live DLP-1 device-lease status and Multica active-runs snapshots (no hand-made JSON)
python3 -B startup_trace_tool.py collect-host-snapshots \
  --issue-id 01a24a83-a05b-7215-8a2a-6d3904ea8e2e \
  --lease-id <dlp1-lease-id> \
  --executor-agent-id <executor-agent-uuid> \
  --executor-run-id <executor-run-uuid> \
  --out-dir <output-dir>/host_snapshots

# 5. Fail-closed end-to-end export validation (pins checked BEFORE trace_processor_shell executes)
python3 -B startup_trace_tool.py validate-export \
  --mode production \
  --ui-framework flutter \
  --max-age-seconds 300 \
  --issue-id 01a24a83-a05b-7215-8a2a-6d3904ea8e2e \
  --issue-key CHE-11395 \
  --serial <admitted-serial> \
  --package com.dating.swipe.random.match.livestream \
  --component com.dating.swipe.random.match.livestream/com.example.orange_ui.MainActivity \
  --executor-agent-id <executor-agent-uuid> \
  --executor-run-id <executor-run-uuid> \
  --window-id <admitted-window-id> \
  --expected-apk-sha256 04dfab56a8363906990aaed695ddd5238ce11f31fe1d1f0684b2bd726d642afc \
  --expected-signer-sha256 055049165d06dbea4fc8c728de0093b14ec1217265636d20dcf89f8e23161ec0 \
  --expected-runner-sha <pinned-artemis-40hex-sha> \
  --expected-config-sha256 <pinned-config-pb-64hex-sha256> \
  --trace <output-dir>/startup.pftrace \
  --config-pb ./configs/sa056-startup-trace-config-v2.pb \
  --export-receipt <output-dir>/perfetto_startup_trace.json \
  --lease-json <output-dir>/host_snapshots/live_lease_status.json \
  --active-runs-json <output-dir>/host_snapshots/live_active_runs.json \
  --authority-json <output-dir>/sol_structured_authority.json \
  --apk-identity-json <output-dir>/apk_identity.json \
  --pre-diagnostics-json <output-dir>/pre/device_diagnostics.json \
  --post-diagnostics-json <output-dir>/post/device_diagnostics.json \
  --out-report <output-dir>/trace_validation_report.json
```

