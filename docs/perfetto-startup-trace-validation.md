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
| `--apk-identity-json`, `--pre-diagnostics-json`, `--post-diagnostics-json` (or `--device-state-json` bundle) | `artemis apk-identity` (`artemis.apk_identity.v1`) and `artemis device-diagnostics` (`artemis.device_diagnostics.v1`) (`CHE-11783`, PR #364, candidate pending cross-lab review) | Verbatim canonical `report_sha256`, `mutated_device_state == false`, `lease_binding` (`handoff_verified == true`, `phase == "work"`, `lease_id`, `issue_id`, `agent_id`, `lease_run_id`), `recorded_at_utc` freshness and pre/post capture bracketing, pulled `base_sha256` & `signer_sha256s`, `Awake` + screen `ON`, battery `>= 30%`, temperature `[5, 38] C`, unthrottled thermal status, and zero locale/dexopt/`>5 C` drift. |
| `--lease-json` (and optional `--inventory-json`) | DLP-1 broker `/home/congvc/.local/bin/device-lease status` / `device-lease inventory` (`3db7d90b78ddca84de5b2f043f96d278e1289ef4`), or live `collect-live-authority` | Mandatory positive `state == "active"` and `access_phase == "work"` (missing keys fail closed), `<= 5 s` live freshness vs. UTC & monotonic clocks, `holder`, `run_id`, unrestricted `devices`, and `binding` (`issue_id`, `agent_id`, `run_id`). **Broker `grants[]` correction:** `broker.py:_view` returns committed acquisition-time `grants[]` only; pool removal stops new admission while an active lease remains bounded by expiry and fencing, so `status`/`inventory` alone **never** prove an unrevoked issue-specific operator window. |
| `--active-runs-json` (or live re-fetch) | `"$MULTICA_CLI_PATH" issue runs <issue-id> --active --output json` | `<= 5 s` live freshness vs. UTC & monotonic clocks (zero future tolerance), matching `id == executor_run_id`, `issue_id`, `agent_id == executor_agent_id`, `status == "running"`, `completed_at == null`. |
| `--admission-root-id`, `--expected-admission-body-sha256` (emits traceable `--admission-json`; `--operator-window-json` is `fixture-self-test` only) | Sol (`5cd75ce5-d323-4004-9779-7e2ccf16bde4`) dedicated Multica authority root (`che11395.device_admission.v1`) fetched **live** via `"$MULTICA_CLI_PATH" issue comment list <issue-id> --thread <root-id> --tail 1 --output json` + live authenticated operator-window exporter | **Never accepts supplied `--authority-json` or `--operator-window-json` files as self-authorizing in `--mode production`** (`SUPPLIED_AUTHORITY_JSON_NOT_SELF_AUTHORIZING_IN_PRODUCTION` / `SUPPLIED_OPERATOR_WINDOW_JSON_NOT_SELF_AUTHORIZING_IN_PRODUCTION`). Rejects duplicate JSON keys, unknown schemas, wrong author, `revision != 1`, deleted records, any reply in the dedicated authority thread, wildcard `allowed_operations`, copied pool refs (`CHE-9610` / DM `01a20ddf-4deb-7e62-8494-9f286b0f8aaf`) in `operator_readback`, missing `"Observed at <RFC3339>."` stderr timestamps, collection `> 5 s`, backward monotonic/wall clocks, and future or `> 5 s` stale observations. |
| `perfetto_startup_trace.json` `structured_authority_checks[]` | Per-operation runner structured-authority hook (`artemis.runner_authority_hook.v1`) | Requires live `che11395.device_admission.v1` + broker handoff verification before every device stage (`preflight`, `perfetto_start`, `am_start_launch`, `perfetto_stop_pull`, `device_cleanup`) plus post-export live re-fetch in `validate-export` to catch mid-run revocation (`MID_RUN_AUTHORITY_REVOKED_BETWEEN_OPERATIONS`). |
| `--config-pb`, `sql/top5_pre_first_frame_slices_v2.sql.tmpl`, `trace_processor_shell` | Package `v2` + `TRACE_PROCESSOR_PROVENANCE.json` | Trusted SHA-256, byte-size, no-symlink, single-hardlink, and wire-level privacy/DISCARD policy checks enforced inside `validate-export` **before** any subprocess execution (`F1`). |

### Verified External `BLOCKED` Gaps (Fail Closed, Never Fabricated)

1. **Authenticated operator-window exporter (`MISSING_PRODUCER_BLOCKED:authenticated_operator_window_exporter`):** neither `device-lease` (`3db7d90b78ddca84de5b2f043f96d278e1289ef4`) nor `cheese-work/artemis` (`bed40ba43f01aa137e09907760320f44cddbd385`) currently exports live unrevoked issue-specific operator window state (`window_id`, `operator_id`, `not_before`, `expires_at`, `revoked`). Never pass operator credentials to executors; in `--mode production`, caller-supplied `--operator-window-json` files are rejected (`SUPPLIED_OPERATOR_WINDOW_JSON_NOT_SELF_AUTHORIZING_IN_PRODUCTION`) and validation stays fail-closed `BLOCKED` until an independently reviewed exporter producer exists.
2. **Runner per-operation structured-authority hook (`MISSING_PRODUCER_BLOCKED:runner_per_operation_structured_authority_hook`):** `cheese-work/artemis` (`bed40ba4` and PR #363 `f2a150e6`) currently re-validates only `DeviceExecutionLock.validate_handoff()` without re-fetching `che11395.device_admission.v1` before each device operation (`VERIFIED_RUNNER_AUTHORITY_HOOK_SHAS` is empty). In `--mode production`, validation stays unconditionally `BLOCKED` and any caller-added `structured_authority_checks[]` on an unverified runner SHA are rejected as `UNTRUSTED_OR_FABRICATED_RUNNER_AUTHORITY_HOOK_ENTRIES` (plus capture-window timestamp bounds checks).

---

## Cold-Start Proof, Flutter First-Frame Boundary & Disjoint Attribution (`F4` / `F5`)

1. **Positive Cold-Start Proof:** `top5_pre_first_frame_slices_v2.sql.tmpl` requires an `android_startups` row for `<package>` with non-null `startup_type` equal to `'cold'` (`INVALID_MISSING_ANDROID_STARTUPS_COLD_PROOF` if missing or `NULL`; `INVALID_NON_COLD_STARTUP_TYPE` if `'warm'`/`'hot'`) **plus** a positive `bindApplication` slice on the target main thread.
2. **Flutter Engine First-Frame Boundary (`--ui-framework flutter`, default):**
   - Requires target-process Flutter engine threads (`%1.ui` and `%1.raster`/`%1.gpu`; otherwise `BLOCKED_MISSING_FLUTTER_ENGINE_THREADS`).
   - Requires a post-lifecycle Flutter engine raster frame-draw slice on `%1.raster` (closed allow-list: `GPURasterizer::Draw`, `Rasterizer::Draw`, `Rasterizer::DoDraw`, `Rasterizer::DrawToSurface`, `Rasterizer::DrawToSurfaces`, `PipelineConsume`) causally paired with a preceding post-lifecycle Flutter engine UI frame-build slice on `%1.ui` (closed allow-list: `VsyncProcessCallback`, `Animator::BeginFrame`, `Animator::Render`, `Animator::Draw`, `Engine::BeginFrame`, `SceneBuilder::build`). Generic buffer/EGL slices (`queueBuffer*`, `*BLASTBufferQueue*`, `eglSwapBuffers*`), non-frame UI slices, and raw `sched_slice` CPU wakeups never qualify as a Flutter frame.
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
  - **Closed wire-level allow-list (`F7` / `C1`):** device-wide `android.log` (`LID_DEFAULT`/`LID_EVENTS`/`LID_SYSTEM`), `scan_all_processes_on_start`, extra `ftrace_events` or `atrace_categories` outside `FTRACE_EVENTS` / `ATRACE_CATEGORIES`, and any unknown protobuf field at any nesting depth are rejected by `verify_trace_config_pb_bytes()` before execution. Any broader capture requires a concrete purpose and separate scoped admission from `x99-codex-sol` before execution.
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

# 4. Collect live Sol che11395.device_admission.v1 root, active runs, and lease status within <= 5s
# (Note: stays fail-closed BLOCKED in --mode production until a verified operator-window exporter exists;
#  caller-supplied --operator-window-json is accepted only in --mode fixture-self-test)
python3 -B startup_trace_tool.py collect-live-authority \
  --mode production \
  --issue-id 01a24a83-a05b-7215-8a2a-6d3904ea8e2e \
  --issue-key CHE-11395 \
  --admission-root-id <sol-admission-root-comment-uuid> \
  --expected-admission-body-sha256 <pinned-64hex-body-sha256> \
  --serial <admitted-serial> \
  --executor-agent-id <executor-agent-uuid> \
  --executor-run-id <executor-run-uuid> \
  --window-id <admitted-window-id> \
  --lease-id <dlp1-lease-id> \
  --required-operation perfetto_startup_trace \
  --expected-runner-sha <pinned-artemis-40hex-sha> \
  --expected-apk-sha256 04dfab56a8363906990aaed695ddd5238ce11f31fe1d1f0684b2bd726d642afc \
  --expected-signer-sha256 055049165d06dbea4fc8c728de0093b14ec1217265636d20dcf89f8e23161ec0 \
  --expected-config-sha256 <pinned-config-pb-64hex-sha256> \
  --admission-json <output-dir>/live_authority_receipt.json

# 5. Fail-closed end-to-end export validation (pins checked BEFORE trace_processor_shell; re-fetches live authority;
#    stays fail-closed BLOCKED in --mode production until verified operator-window exporter and runner hook exist)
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
  --lease-id <dlp1-lease-id> \
  --admission-root-id <sol-admission-root-comment-uuid> \
  --expected-admission-body-sha256 <pinned-64hex-body-sha256> \
  --admission-json <output-dir>/post_export_authority_receipt.json \
  --expected-apk-sha256 04dfab56a8363906990aaed695ddd5238ce11f31fe1d1f0684b2bd726d642afc \
  --expected-signer-sha256 055049165d06dbea4fc8c728de0093b14ec1217265636d20dcf89f8e23161ec0 \
  --expected-runner-sha <pinned-artemis-40hex-sha> \
  --expected-config-sha256 <pinned-config-pb-64hex-sha256> \
  --trace <output-dir>/startup.pftrace \
  --config-pb ./configs/sa056-startup-trace-config-v2.pb \
  --export-receipt <output-dir>/perfetto_startup_trace.json \
  --apk-identity-json <output-dir>/apk_identity.json \
  --pre-diagnostics-json <output-dir>/pre/device_diagnostics.json \
  --post-diagnostics-json <output-dir>/post/device_diagnostics.json \
  --out-report <output-dir>/trace_validation_report.json
```

